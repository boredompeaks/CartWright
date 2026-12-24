"""Cart ownership and the sign-in merge.

This is the single place that decides which cart a request owns: an
authenticated request owns the one account cart, an anonymous one owns the
session-keyed cart; ``merge_session_cart_into_user_cart`` is the only bridge
between the two, run once at sign-in.
"""

import logging
from collections import Counter
from functools import partial

from django.conf import settings
from django.contrib.sessions.backends.base import CreateError
from django.core.signing import BadSignature, Signer
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import Q
from django.utils.crypto import get_random_string
from rest_framework.exceptions import NotFound

from common.authentication import GUEST_ID_COOKIE
from orders.models import Order
from orders.state import PAYMENT_METHOD_COD
from products.models import Product

from .models import Cart, CartItem, SaleCleanup

logger = logging.getLogger(__name__)

# The guest identity a read may issue before any session row exists. Signed so
# a client cannot choose the key its session will later use; random so two
# browsers never collide.
_GUEST_ID_SIGNER = Signer(salt="cart.guest-id")


def guest_id(request):
    """The browser's signed guest id, or ``None`` when it presents none."""
    raw = request.COOKIES.get(GUEST_ID_COOKIE)
    if not raw:
        return None
    try:
        return _GUEST_ID_SIGNER.unsign(raw)
    except BadSignature:
        return None


def issue_guest_id(request, response):
    """Give a session-less reader the identity its first mutations share.

    The boot GET writes no row, so without this cookie two concurrent first
    mutations would each mint a session and a cart and the browser would keep
    only one. The cookie is not a session: the row is still created by the
    first mutation, atomically under this key.
    """
    if (
        request.user.is_authenticated
        or request.session.session_key is not None
        or guest_id(request) is not None
    ):
        return
    response.set_cookie(
        GUEST_ID_COOKIE,
        _GUEST_ID_SIGNER.sign(get_random_string(32)),
        httponly=True,
        # The session cookie's own policy: secure=not DEBUG ignores an
        # explicit SESSION_COOKIE_SECURE override and the browser then drops
        # the guest cookie over HTTP, silently re-minting the identity.
        secure=settings.SESSION_COOKIE_SECURE,
        samesite=settings.SESSION_COOKIE_SAMESITE,
    )


def resolve_cart(request, create=True):
    """The cart this request owns, or None when ``create=False``.

    ``create=False`` is for every read path: the cart GET (the SPA's boot
    call) and validations whose "no cart" is a documented 404 must not mint
    rows; only a mutation takes the default.
    """
    if request.user.is_authenticated:
        if not create:
            return Cart.objects.filter(user=request.user).first()
        # get_or_create retries the IntegrityError a concurrent first request
        # raises; the partial unique constraint picks the winner.
        cart, _created = Cart.objects.get_or_create(user=request.user)
        return cart

    session = request.session
    session_key = session.session_key or guest_id(request)
    if session_key is None:
        if not create:
            return None
        # No identity to share (a client that never saw the boot GET): mint
        # one. Two concurrent such requests cannot be told apart and stay two
        # guests; issuing the guest id above is what closes that window.
        session.create()
        session_key = session.session_key
    elif create and session.session_key is None:
        # A read issued this identity: insert its session row if absent. A
        # concurrent request loses the primary-key race and keeps the winner's
        # row, so both end on the one cart the unique session_id owns.
        session._session_key = session_key
        try:
            session.save(must_create=True)
        except CreateError:
            # Lost the insert race: the winner's row is authoritative. Reload
            # it so the response-time save cannot overwrite it with this
            # request's empty cache.
            session.update(session.load())
        # The browser does not hold this key yet; the middleware must send it.
        session.modified = True

    if not create:
        return Cart.objects.filter(session_id=session_key).first()
    cart, _created = Cart.objects.get_or_create(session_id=session_key)
    return cart


def lock_cart(cart):
    """Lock ``cart``'s row before its lines, or 404 if it changed owner.

    Every line writer takes this lock, so none can interleave with the sign-in
    merge, which may adopt or delete a guest cart while the writer waits.
    """
    locked = (
        Cart.objects.select_for_update()
        .filter(pk=cart.pk, user_id=cart.user_id, session_id=cart.session_id)
        .first()
    )
    if locked is None:
        raise NotFound("Cart not found")
    return locked


def _lock_lines(*conditions, **filters):
    """Lock the matching lines, id-ascending."""
    return list(
        CartItem.objects.select_for_update()
        .filter(*conditions, **filters)
        .order_by("pk")
    )


def _units_taken(lines, sold):
    """Units each line of one cart gives up to ``sold``, keyed by line id.

    Exact variants first; then an unnamed line or sale stands for any variant
    of its product, as checkout resolves it.
    """
    owed = dict(sold)
    taken: Counter[int] = Counter()
    for exact_only in (True, False):
        for line in lines:
            for key, units in owed.items():
                product_id, variant_id = key
                if product_id != line.product_id:
                    continue
                if variant_id != line.variant_id and (
                    exact_only or None not in (variant_id, line.variant_id)
                ):
                    continue
                take = min(units, line.quantity - taken[line.pk])
                owed[key] -= take
                taken[line.pk] += take
    return taken


def consume_sold_lines(order, *, session_key=None):
    """Take ``order``'s units out of its cart once this transaction commits.

    Call once, in the transaction that records the sale. No cart line is locked
    there, so nothing that holds one can fail or stall the capture.
    """
    owners = Q(order=order)
    if session_key:
        owners |= Q(session_id=session_key)
    job = SaleCleanup.objects.create(
        order=order,
        cart_ids=list(Cart.objects.filter(owners).values_list("pk", flat=True)),
    )
    transaction.on_commit(partial(run_sale_cleanup, job.pk), robust=True)


def run_sale_cleanup(job_id):
    """Apply one pending cleanup; deleting its row makes it happen once."""
    with transaction.atomic():
        job = (
            SaleCleanup.objects.select_for_update(skip_locked=True)
            .filter(pk=job_id)
            .first()
        )
        if job is None:
            return
        _consume_sold_lines(job)
        job.delete()


def drain_sale_cleanups():
    """Retry every cleanup its own request could not finish."""
    for job_id in list(SaleCleanup.objects.values_list("pk", flat=True)):
        try:
            run_sale_cleanup(job_id)
        except DatabaseError:
            logger.warning("Sale cleanup %s still pending", job_id, exc_info=True)


def _consume_sold_lines(job):
    """Take the order's units out of its carts.

    Lines created after the capture are never touched.
    """
    order = job.order
    sold: Counter[tuple[int, int | None]] = Counter()
    for item in order.items.all().order_by("pk"):
        sold[(item.product_id, item.variant_id)] += item.quantity
    linked = Cart.objects.filter(Q(order=order) | Q(pk__in=job.cart_ids))
    owned = Cart.objects.none()
    if order.user_id and order.payment_method != PAYMENT_METHOD_COD:
        # A later checkout relinks the account cart; what it held when this
        # order was placed is still what was paid for.
        owned = Cart.objects.filter(user=order.user_id)
    # The cart lock every line writer takes: a merge moving these lines ends
    # first, and the line query below sees where they went.
    list((linked | owned).select_for_update().order_by("pk"))
    lines = _lock_lines(
        Q(cart_id__in=linked.values("pk"))
        | Q(cart_id__in=owned.values("pk"), created_at__lte=order.created_at),
        created_at__lte=job.created_at,
        product_id__in=[product_id for product_id, _ in sold if product_id],
    )
    for cart_id in {line.cart_id for line in lines}:
        cart_lines = [line for line in lines if line.cart_id == cart_id]
        taken = _units_taken(cart_lines, sold)
        for line in cart_lines:
            if not taken[line.pk]:
                continue
            if taken[line.pk] == line.quantity:
                line.delete()
                continue
            line.quantity -= taken[line.pk]
            line.save(update_fields=["quantity"])


def _lock_merge_rows(source, target):
    """Lock what the merge's writes reference, before it writes any line.

    Order and product come first in the lock order: a product or variant delete,
    or a SKU edit, holds the product row and then needs these lines or the key
    this merge references.
    """
    if source.order_id:
        Order.objects.select_for_update(no_key=True).filter(pk=source.order_id).first()
    lines = CartItem.objects.filter(cart_id__in=[source.pk, target.pk])
    list(
        Product.objects.select_for_update(no_key=True)
        .filter(pk__in=lines.values("product_id"))
        .order_by("pk")
    )


def _merge_items(source, target):
    """Fold ``source``'s lines into ``target``, one line per product.

    Quantities sum, capped at current stock; the cap is advisory (capture
    re-checks the sum), and a line capped to zero is dropped rather than stored.
    Post-flip the cap is the bought variant's stock when the line names
    one (falling back to the target line's variant, then the aggregate).
    Distinct variants never merge: only a legacy target line adopts a
    named variant, and a legacy source folds into a sole existing line.
    Returns whether any target line was created, changed or deleted.
    """
    changed = False
    for item in source.items.select_related("product", "variant"):
        existing = CartItem.objects.filter(
            cart=target, product=item.product, variant=item.variant
        ).first()
        if existing is None and item.variant_id is not None:
            existing = CartItem.objects.filter(
                cart=target, product=item.product, variant__isnull=True
            ).first()
        if existing is None and item.variant_id is None:
            siblings = CartItem.objects.filter(cart=target, product=item.product)
            if siblings.count() == 1:
                existing = siblings.first()
        wanted = item.quantity + (existing.quantity if existing else 0)
        if existing is not None and existing.variant_id is not None:
            cap = existing.variant.stock
        elif item.variant_id is not None:
            cap = item.variant.stock
        else:
            cap = item.product.sellable_stock()
        quantity = min(wanted, cap)
        if quantity <= 0:
            if existing is not None:
                existing.delete()
                changed = True
            continue
        if existing is None:
            CartItem.objects.create(
                cart=target,
                product=item.product,
                variant=item.variant,
                quantity=quantity,
                created_at=item.created_at,
            )
            changed = True
            continue
        fields = []
        if existing.variant_id is None and item.variant_id is not None:
            existing.variant = item.variant
            fields.append("variant")
        if existing.quantity != quantity:
            existing.quantity = quantity
            fields.append("quantity")
        if not fields:
            continue
        existing.save(update_fields=fields)
        changed = True
    return changed


def _is_active_cart_conflict(exc):
    """True only for the one-account-cart unique constraint."""
    message = str(exc)
    return "unique_active_cart_per_user" in message or (
        "UNIQUE constraint failed: cart_cart.user_id" in message
    )


def merge_session_cart_into_user_cart(request, user):
    """Move this browser's guest cart into ``user``'s account cart.

    Called immediately after login/registration: the guest cart is adopted in
    place (session key cleared) when the account has none, otherwise its lines
    merge and the target coupon wins. Runs in one transaction with both carts
    locked, so a second tab cannot merge the same rows twice.
    """
    with transaction.atomic():
        source = None
        session_key = request.session.session_key
        if session_key:
            # user__isnull=True: a cart already stamped with an account is not
            # this request's guest basket, whatever its session key says.
            source = (
                Cart.objects.select_for_update()
                .filter(session_id=session_key, user__isnull=True)
                .first()
            )

        if source is None:
            return Cart.objects.filter(user=user).first()

        target = Cart.objects.select_for_update().filter(user=user).first()
        while target is None:
            # ADOPT: the guest row becomes the account cart with its rows
            # intact. The partial unique constraint arbitrates a concurrent
            # adopt or first mutation; this savepoint turns that collision
            # into the merge path below instead of a failed request.
            try:
                with transaction.atomic():
                    source.user = user
                    source.session_id = None
                    source.save(update_fields=["user", "session_id", "updated_at"])
                    return source
            except IntegrityError as exc:
                if not _is_active_cart_conflict(exc):
                    raise
                # The constraint named the winner; lock it. A winner deleted
                # before this lock leaves the next pass to adopt instead.
                target = Cart.objects.select_for_update().filter(user=user).first()

        _lock_merge_rows(source, target)
        items_changed = _merge_items(source, target)
        if target.coupon_id is None and source.coupon_id is not None:
            # An explicit account coupon is never overwritten by a pre-login one.
            target.coupon = source.coupon
            target.save(update_fields=["coupon", "updated_at"])
        elif items_changed:
            target.save(update_fields=["updated_at"])
        order_id = source.order_id
        # A guest order, and an account COD order until collected, are only
        # found through this link; other account orders are found by owner.
        adopt_link = order_id is not None and (
            target.order_id is None
            or (
                target.order.user_id is not None
                and target.order.payment_status != "cod_pending"
            )
        )
        source.delete()
        if adopt_link:
            target.order_id = order_id
            target.save(update_fields=["order", "updated_at"])
        return target
