"""Cart ownership and the sign-in merge.

This is the single place that decides which cart a request owns: an
authenticated request owns the one account cart, an anonymous one owns the
session-keyed cart; ``merge_session_cart_into_user_cart`` is the only bridge
between the two. It runs at sign-in and, when a lock kept it from finishing
there, on the account's next cart request. Until then the cart is reserved
(``PendingMerge``): no anonymous request or other account can use it.
"""

import logging
from collections import Counter
from functools import partial

from django.conf import settings
from django.contrib.sessions.backends.base import CreateError
from django.core.signing import BadSignature, Signer
from django.db import (
    DatabaseError,
    IntegrityError,
    OperationalError,
    connection,
    transaction,
)
from django.db.models import Exists, F, OuterRef, Q
from django.db.models.functions import Greatest, Least
from django.utils.crypto import get_random_string
from rest_framework.exceptions import NotFound

from common.authentication import GUEST_ID_COOKIE
from orders.models import Order, OrderItem
from products.models import Product, ProductVariant

from .models import Cart, CartClaim, CartItem, PendingMerge, SaleCleanup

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

    A browser whose guest key names a reserved cart gets a new identity.
    """
    if request.user.is_authenticated:
        if not create:
            return Cart.objects.filter(user=request.user).first()
        # get_or_create retries the IntegrityError a concurrent first request
        # raises; the partial unique constraint picks the winner.
        cart, _created = Cart.objects.get_or_create(user=request.user)
        return cart

    cart = _guest_cart(request, create)
    if cart is not None and getattr(cart, "reserved", False):
        request.session.flush()
        request.COOKIES.pop(GUEST_ID_COOKIE, None)
        cart = _guest_cart(request, create)
    return cart


def _reserved(**exclude):
    """Annotation: the cart waits to be merged into an account."""
    pending = PendingMerge.objects.filter(cart_id=OuterRef("pk"))
    return Exists(pending.exclude(**exclude))


def _guest_cart(request, create):
    """The cart under this browser's guest key, annotated ``reserved``."""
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

    carts = Cart.objects.annotate(reserved=_reserved())
    if not create:
        return carts.filter(session_id=session_key).first()
    cart, _created = carts.get_or_create(session_id=session_key)
    return cart


def _lock_guest_key(cart_id):
    """Serialise reserving a guest cart with writing to it, until commit.

    An advisory lock, because a reservation is made exactly when the cart's row
    may be busy. Always taken before the row.
    """
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s)::bigint)",
                [f"guest-cart:{cart_id}"],
            )


def locked_cart(cart):
    """Lock ``cart``'s row, or None if it changed owner or was reserved."""
    carts = Cart.objects.select_for_update().filter(
        pk=cart.pk, user_id=cart.user_id, session_id=cart.session_id
    )
    if cart.user_id is not None:
        return carts.first()
    _lock_guest_key(cart.pk)
    locked = carts.annotate(reserved=_reserved()).first()
    return None if locked is None or locked.reserved else locked


def lock_cart(cart):
    """Lock ``cart``'s row before its lines, or 404 if it is no longer ours.

    Every line writer takes this lock, so none can interleave with the sign-in
    merge, which may adopt or delete a guest cart while the writer waits.
    """
    locked = locked_cart(cart)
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


def claim_cart_lines(order, lines, *, taken=False):
    """Record the units of ``lines`` that ``order`` is being placed with.

    ``taken`` marks them as already out of the cart. The caller holds the cart
    lock, so the quantities cannot move.
    """
    CartClaim.objects.bulk_create(
        CartClaim(order=order, line_id=line.pk, stop=0 if taken else line.quantity)
        for line in lines
    )


def cap_claims(line_id, quantity):
    """The line shrank to ``quantity``: claimed units above it are gone."""
    CartClaim.objects.filter(line_id=line_id).update(
        start=Least(F("start"), quantity), stop=Least(F("stop"), quantity)
    )


def release_claims(line_id):
    """The line now buys something else; no order's units are left in it."""
    cap_claims(line_id, 0)


def release_other_variant_claims(line_id, variant):
    """A legacy line now names ``variant``: orders that bought another let go."""
    bought = OrderItem.objects.filter(
        order_id=OuterRef("order_id"),
        product_id=variant.product_id,
        variant__isnull=False,
    )
    CartClaim.objects.filter(
        Exists(bought), ~Exists(bought.filter(variant=variant)), line_id=line_id
    ).update(start=0, stop=0)


def _move_claims(source_line_id, line_id, base, quantity):
    """Restack one merged line's claims above the ``base`` units of ``line_id``."""
    CartClaim.objects.filter(line_id=source_line_id).update(
        line_id=line_id,
        start=Least(F("start") + base, quantity),
        stop=Least(F("stop") + base, quantity),
    )


def _close_gap(line_id, start, stop):
    """Units ``[start, stop)`` left the line; the claims above slide down."""
    CartClaim.objects.filter(line_id=line_id).update(
        start=F("start") - Greatest(Least(F("start"), stop) - start, 0),
        stop=F("stop") - Greatest(Least(F("stop"), stop) - start, 0),
    )


def _bound_lock_wait(milliseconds):
    """Cap each lock wait for the rest of this transaction."""
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('lock_timeout', %s, true)", [f"{milliseconds}ms"]
            )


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
    # The request only tries briefly; a busy line is left to the beat drain.
    transaction.on_commit(
        partial(run_sale_cleanup, job.pk, lock_wait_ms=settings.CART_LOCK_WAIT_MS),
        robust=True,
    )


class _CartMoved(DatabaseError):
    """A merge moved a claimed line to a cart this cleanup had not locked."""


def run_sale_cleanup(job_id, *, lock_wait_ms=None):
    """Apply one pending cleanup; deleting its row makes it happen once."""
    try:
        _apply_sale_cleanup(job_id, lock_wait_ms)
    except _CartMoved:
        # Rolled back whole; a fresh read locks the cart the lines went to.
        _apply_sale_cleanup(job_id, lock_wait_ms)


def _apply_sale_cleanup(job_id, lock_wait_ms):
    with transaction.atomic():
        if lock_wait_ms is not None:
            _bound_lock_wait(lock_wait_ms)
        job = (
            SaleCleanup.objects.select_for_update(skip_locked=True)
            .filter(pk=job_id)
            .first()
        )
        if job is None:
            return
        claims = CartClaim.objects.filter(order=job.order_id)
        if claims.exists():
            _consume_claims(claims)
        else:
            _consume_unrecorded(job)
        job.delete()


def drain_sale_cleanups():
    """Retry every cleanup its own request could not finish."""
    for job_id in list(SaleCleanup.objects.values_list("pk", flat=True)):
        try:
            run_sale_cleanup(job_id)
        except DatabaseError:
            logger.warning("Sale cleanup %s still pending", job_id, exc_info=True)


def _consume_claims(claims):
    """Take the units still claimed out of the lines that hold them now."""
    line_ids = claims.filter(stop__gt=F("start")).values("line_id")
    claimed = CartItem.objects.filter(pk__in=line_ids)
    # The cart lock every line writer takes: a merge moving these lines ends
    # first, and the reads below see where they went.
    locked = {
        cart.pk
        for cart in Cart.objects.select_for_update()
        .filter(pk__in=claimed.values("cart_id"))
        .order_by("pk")
    }
    lines = {line.pk: line for line in _lock_lines(pk__in=line_ids)}
    if any(line.cart_id not in locked for line in lines.values()):
        raise _CartMoved
    for claim_id in list(claims.order_by("pk").values_list("pk", flat=True)):
        # Read one at a time: closing a gap moves the line's other claims.
        claim = claims.get(pk=claim_id)
        line = lines.get(claim.line_id)
        if line is None:
            continue
        start = min(claim.start, line.quantity)
        stop = min(claim.stop, line.quantity)
        if stop == start:
            continue
        line.quantity -= stop - start
        if line.quantity:
            line.save(update_fields=["quantity"])
        else:
            del lines[claim.line_id]
            line.delete()
        _close_gap(claim.line_id, start, stop)
    claims.delete()


def _consume_unrecorded(job):
    """Clean up an order placed before cart claims were recorded.

    Takes only lines that already existed when it was placed, and nothing from
    an account cart for a guest order: a merge may have mixed in other units.
    """
    try:
        order = job.order
    except Order.DoesNotExist:
        logger.warning("Sale cleanup of missing order %s dropped", job.order_id)
        return
    sold: Counter[tuple[int, int | None]] = Counter()
    for item in order.items.all().order_by("pk"):
        sold[(item.product_id, item.variant_id)] += item.quantity
    carts = Cart.objects.filter(Q(order=order) | Q(pk__in=job.cart_ids))
    if order.user_id is None:
        carts = carts.filter(user__isnull=True)
    else:
        carts = carts | Cart.objects.filter(user=order.user_id)
    list(carts.select_for_update().order_by("pk"))
    lines = _lock_lines(
        cart_id__in=carts.values("pk"),
        created_at__lte=order.created_at,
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
            cap_claims(line.pk, line.quantity)


def _key_share(model, ids):
    """Lock ``model`` rows id-ascending in the mode their FK checks take.

    Deletes and key updates conflict with it; checkout and capture, which hold
    these rows for stock, do not.
    """
    if connection.vendor != "postgresql":
        return
    table = connection.ops.quote_name(model._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT id FROM {table} WHERE id = ANY(%s) ORDER BY id FOR KEY SHARE",
            [sorted(ids)],
        )


def _lock_merge_rows(source, target):
    """Lock what the merge's writes reference, before it writes any line.

    Order, products and variants come first in the lock order: a product or
    variant delete, or a SKU edit, holds them and then needs these lines or the
    keys this merge references.
    """
    if source.order_id:
        Order.objects.select_for_update(no_key=True).filter(pk=source.order_id).first()
    refs = list(
        CartItem.objects.filter(cart_id__in=[source.pk, target.pk]).values_list(
            "product_id", "variant_id"
        )
    )
    _key_share(Product, {product for product, _ in refs})
    _key_share(ProductVariant, {variant for _, variant in refs if variant})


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
    claimed = set(
        CartClaim.objects.filter(
            line_id__in=CartItem.objects.filter(
                cart_id__in=[source.pk, target.pk]
            ).values("pk")
        ).values_list("line_id", flat=True)
    )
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
        base = existing.quantity if existing else 0
        wanted = item.quantity + base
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
            moved = CartItem.objects.create(
                cart=target,
                product=item.product,
                variant=item.variant,
                quantity=quantity,
                created_at=item.created_at,
            )
            if item.pk in claimed:
                _move_claims(item.pk, moved.pk, 0, quantity)
            changed = True
            continue
        if existing.pk in claimed:
            cap_claims(existing.pk, quantity)
        if item.pk in claimed:
            _move_claims(item.pk, existing.pk, base, quantity)
            claimed.add(existing.pk)
        if existing.pk in claimed and None in (existing.variant_id, item.variant_id):
            named = existing.variant or item.variant
            if named is not None:
                release_other_variant_claims(existing.pk, named)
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

    Called immediately after login/registration and never fails it: when a lock
    is not free within ``CART_LOCK_WAIT_MS`` the guest cart stays as it is,
    reserved for this account, and the browser drops the session naming it.
    """
    clear = complete_pending_merges(user)
    session_key = request.session.session_key
    if session_key:
        # user__isnull=True: a cart already stamped with an account is not
        # this request's guest basket, whatever its session key says.
        cart_id = (
            Cart.objects.filter(session_id=session_key, user__isnull=True)
            .values_list("pk", flat=True)
            .first()
        )
        # One wait per sign-in: behind a merge still waiting, do not try.
        if cart_id is not None and not (clear and _try_merge(cart_id, user)):
            _reserve(cart_id, user)
            request.session.cycle_key()
    return Cart.objects.filter(user=user).first()


def _reserve(cart_id, user):
    """Keep a guest cart for ``user``; the first reservation stands."""
    with transaction.atomic():
        _bound_lock_wait(settings.CART_LOCK_WAIT_MS)
        try:
            with transaction.atomic():
                _lock_guest_key(cart_id)
        except OperationalError:
            # A write that began before this sign-in is still running and counts
            # as before the reservation, which must not be lost.
            logger.warning("Cart %s reserved over a running write", cart_id)
        if Cart.objects.filter(pk=cart_id, user__isnull=True).exists():
            PendingMerge.objects.get_or_create(cart_id=cart_id, defaults={"user": user})


def complete_pending_merges(user):
    """Finish the merges a sign-in of ``user`` had to leave; False if one waits.

    Stops at the first that cannot run, so a request waits out one lock at most.
    """
    for cart_id in list(
        PendingMerge.objects.filter(user=user)
        .order_by("pk")
        .values_list("cart_id", flat=True)
    ):
        if not _try_merge(cart_id, user):
            return False
    return True


def _try_merge(cart_id, user):
    """Merge one guest cart, exactly once; False when it has to wait."""
    try:
        with transaction.atomic():
            _bound_lock_wait(settings.CART_LOCK_WAIT_MS)
            _lock_guest_key(cart_id)
            source = (
                Cart.objects.select_for_update()
                .annotate(reserved=_reserved(user_id=user.pk))
                .filter(pk=cart_id, user__isnull=True)
                .first()
            )
            if source is not None:
                if source.reserved:
                    return True  # Another account's: nothing for us to wait for.
                _merge_carts(source, user)
            PendingMerge.objects.filter(cart_id=cart_id, user=user).delete()
    except (OperationalError, IntegrityError) as exc:
        # A lock not free in time, or a row deleted under the merge. Any other
        # integrity error is a defect and must surface.
        if isinstance(exc, IntegrityError) and not _is_missing_reference(exc):
            raise
        logger.warning("Cart %s merge deferred", cart_id, exc_info=True)
        return False
    return True


def _is_missing_reference(exc):
    return getattr(exc.__cause__, "sqlstate", None) == "23503"


def _merge_carts(source, user):
    """Adopt ``source`` as the account cart, or fold it into the one there is.

    The guest row is adopted in place (session key cleared) when the account has
    no cart, otherwise its lines merge and the target coupon wins. The caller's
    transaction holds ``source``, so it cannot be merged twice.
    """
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
                return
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
