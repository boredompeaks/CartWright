"""Steps run inside the backend container: ``manage.py shell < inside.py``.

GATE_STEP names the step, GATE_IN is its JSON input, and the result is printed
on one ``GATE_JSON:`` line. Only the payment gateway is faked. The same file
runs on the old and the new release.
"""

import io
import json
import os
import traceback
import uuid
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.core.management import call_command, get_commands
from django.db import connection, transaction
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from PIL import Image
from rest_framework.test import APIClient

from accounts.models import TOTPDevice
from accounts.tokens import email_verification_token_generator
from common import totp
from common.roles import sync_role_groups
from orders import provider
from orders.models import Coupon, Order
from products.models import Product, ProductVariant
from tax.models import TaxPolicy, TaxRate

PASSWORD = "Gate-Pass-9431!x"
BUYER = {
    "full_name": "A Buyer",
    "phone": "9876543210",
    "address": "1 Road",
    "city": "Pune",
    "state": "Maharashtra",
    "pincode": "411001",
}
# Tables whose rows must survive every upgrade, rollback and restore.
FACT_TABLES = [
    "auth_user",
    "auth_user_groups",
    "accounts_totpdevice",
    "cart_cart",
    "cart_cartitem",
    "orders_coupon",
    "orders_order",
    "orders_orderitem",
    "orders_ordertaxline",
    "orders_refund",
    "products_products",
    "products_productvariant",
    "products_stockreservation",
    "products_stockmovement",
    "shipping_shippingmethod",
    "shipping_shippingrate",
    "tax_taxpolicy",
    "tax_taxrate",
]
# Columns that move on their own (logins, sweeps, derived catalogue caches).
VOLATILE = {
    "last_login",
    "updated_at",
    "last_used_counter",
    "trusted_until",
    "has_variants",
    "has_active_variants",
    "variant_min_price",
}


class FakeGateway:
    intents = {}

    def verify_payment_signature(self, payload):
        return None

    def create_order_intent(self, amount_minor, currency, receipt):
        gateway_id = f"order_{uuid.uuid4().hex[:14]}"
        self.intents[gateway_id] = (amount_minor, currency)
        return gateway_id

    def fetch_order_intent_by_receipt(self, receipt, amount_minor, currency):
        return None

    def fetch_payment_record(self, payment_id):
        gateway_id = payment_id.removeprefix("pay_")
        amount, currency = self.intents[gateway_id]
        return provider.PaymentRecord(
            id=payment_id,
            gateway_order_id=gateway_id,
            amount_minor=amount,
            currency=currency,
            status="captured",
            raw={},
        )

    def create_refund(self, payment_id, amount_minor, idempotency_key):
        return f"rfnd_{uuid.uuid4().hex[:14]}"

    def verify_webhook_signature(self, raw_body, signature):
        return False


provider._adapter_cache[settings.PAYMENT_PROVIDER_ADAPTER] = FakeGateway()


def api():
    return APIClient(HTTP_HOST="localhost")


def call(client, method, path, expect=(200, 201), data=None, **headers):
    response = getattr(client, method)(
        f"/api/v1/{path}", data, format="json", **headers
    )
    assert response.status_code in expect, (
        f"{method.upper()} {path} -> {response.status_code} {response.content[:400]!r}"
    )
    return response


def key():
    return {"HTTP_IDEMPOTENCY_KEY": uuid.uuid4().hex}


def png(color):
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buffer, "PNG")
    return buffer.getvalue()


def totp_code(username):
    device = TOTPDevice.objects.get(user__username=username)
    # The replay watermark would otherwise make two sign-ins wait 30 s apart.
    TOTPDevice.objects.filter(pk=device.pk).update(last_used_counter=None)
    return totp.totp(device.secret, totp.now())


def staff_client(username, password):
    client = api()
    data = {"username": username, "password": password, "totp": totp_code(username)}
    access = call(client, "post", "account/login/", data=data).json()["access"]
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
    return client


def customer_client(username, client=None):
    client = client or api()
    data = {"username": username, "password": PASSWORD}
    access = call(client, "post", "account/storefront/login/", data=data).json()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {access['access']}")
    return client


def add_to_cart(client, lines):
    call(client, "get", "store/cart/")
    for product, variant, quantity in lines:
        body = {"product_id": product, "quantity": quantity}
        if variant:
            body["variant_id"] = variant
        call(client, "post", "store/cart/", data=body)


def checkout(client, email=None, **extra):
    body = {**BUYER, **extra}
    if email:
        body["guest_email"] = email
    return call(client, "post", "store/orders/checkout/", data=body, **key()).json()


def pay(client, order_id, guest_token=None):
    headers = {"HTTP_X_GUEST_ORDER_TOKEN": guest_token} if guest_token else {}
    intent = call(
        client,
        "post",
        "store/orders/payment/",
        data={"order_id": order_id},
        **key(),
        **headers,
    ).json()
    gateway_id = intent["razorpay_order_id"]
    call(
        client,
        "post",
        "store/orders/payment/verify/",
        data={
            "order_id": order_id,
            "razorpay_order_id": gateway_id,
            "razorpay_payment_id": f"pay_{gateway_id}",
            "razorpay_signature": "gate",
        },
        **headers,
    )


def register(username):
    call(
        api(),
        "post",
        "account/register/",
        data={
            "username": username,
            "email": f"{username}@example.com",
            "password": PASSWORD,
        },
    )
    return User.objects.get(username=username)


def verification_link(user):
    return {
        "uid": urlsafe_base64_encode(force_bytes(user.pk)),
        "token": email_verification_token_generator.make_token(user),
    }


def verify(user):
    call(api(), "post", "account/verify-email/", data=verification_link(user))


def make_staff(username, role):
    user = User.objects.create_user(
        username, f"{username}@example.com", PASSWORD, is_staff=True
    )
    user.groups.add(sync_role_groups()[role])
    credentials = {"username": username, "password": PASSWORD}
    secret = call(api(), "post", "account/mfa/setup/", data=credentials).json()[
        "secret"
    ]
    code = totp.totp(secret, totp.now())
    call(api(), "post", "account/mfa/confirm/", data={**credentials, "code": code})
    return secret


def make_product(slug, price, stock, variants=(), color="red"):
    product = Product(
        name=slug.replace("-", " ").title(),
        description="Release gate data",
        price=Decimal(price),
        stock=stock,
        size=50,
        category="floral",
        tax_code="standard",
        hsn_code="33049910",
    )
    product.image = ContentFile(png(color), name=f"{slug}.png")
    product.save()
    ids = []
    for name, variant_price, variant_stock, active in variants:
        ids.append(
            ProductVariant.objects.create(
                product=product,
                name=name,
                price=Decimal(variant_price) if variant_price else None,
                stock=variant_stock,
                is_active=active,
            ).pk
        )
    return {"id": product.pk, "slug": product.slug, "variants": ids}


def make_tax_policy():
    policy = TaxPolicy(
        regime="IN-GST",
        code="gate-gst",
        version="1",
        currency="INR",
        inclusive=False,
        place_of_supply="IN-MH",
        effective_from=timezone.localdate() - timedelta(days=2),
    )
    policy.full_clean()
    policy.save()
    for kind in ("cgst", "sgst"):
        TaxRate.objects.create(
            policy=policy,
            tax_kind=kind,
            rate=Decimal(9),
            jurisdiction="IN",
            applies_to=["merchandise", "shipping"],
        )


def add_gallery_photos(product_id, variant_id):
    """New releases only: a gallery photo and a variant photo."""
    from products.models import ProductImage

    image = ProductImage(product_id=product_id, position=1)
    image.image = ContentFile(png("green"), name=f"gallery-{product_id}.png")
    image.save()
    variant = ProductVariant.objects.get(pk=variant_id)
    variant.image = image
    variant.save(update_fields=["image"])


def seed(data):
    make_tax_policy()
    now = timezone.now()
    Coupon.objects.create(
        code="SAVE10",
        discount_type="percentage",
        discount_value=Decimal("10"),
        valid_from=now - timedelta(days=1),
        valid_until=now + timedelta(days=30),
        usage_limit=50,
    )
    products = {
        "plain": make_product("plain-attar", "450.00", 30),
        "single": make_product(
            "single-oud",
            "999.00",
            0,
            [("50 ml", "1200.00", 25, True)],
            color="blue",
        ),
        "multi": make_product(
            "multi-rose",
            "500.00",
            0,
            [
                ("10 ml", "300.00", 20, True),
                ("50 ml", "900.00", 15, True),
                ("100 ml", "1600.00", 4, False),
            ],
            color="yellow",
        ),
        # Kept free of stock movements, so only its photo refers to it.
        "doomed": make_product("doomed-musk", "100.00", 1, color="black"),
    }
    # The new release sells variants only; its admin cannot save a product
    # without one.
    if "backfill_variants" in get_commands():
        call_command("backfill_variants")
    plain, single, multi = (products[n] for n in ("plain", "single", "multi"))

    superuser = data["superuser"]
    staff = {
        role: make_staff(f"staff_{role}", role)
        for role in ("support", "inventory", "finance", "admin")
    }
    inventory = staff_client("staff_inventory", PASSWORD)
    for product, variant, delta in (
        (plain["id"], None, 7),
        (multi["id"], multi["variants"][0], 5),
        (single["id"], single["variants"][0], -2),
    ):
        body = {"product_id": product, "delta": delta, "reason": "restock"}
        if delta < 0:
            body["reason"] = "correction"
        if variant:
            body["variant_id"] = variant
        call(inventory, "post", "admin/inventory/adjustments/", data=body)

    for name in ("shopper", "shopper2", "deactivated"):
        verify(register(name))
    register("unverified")
    deactivated = User.objects.get(username="deactivated")
    deactivated.is_active = False
    deactivated.save()

    lines = {
        "paid": [(multi["id"], multi["variants"][1], 2)],
        "unpaid": [(plain["id"], None, 3)],
        "cod": [(single["id"], single["variants"][0], 1)],
        "refunded": [(multi["id"], multi["variants"][0], 2)],
        "partial": [(plain["id"], None, 2)],
    }
    orders = {}
    for name, cart in lines.items():
        client = api()
        add_to_cart(client, cart)
        extra = {"payment_method": "cod"} if name == "cod" else {}
        order = checkout(client, f"{name}@example.com", **extra)
        orders[name] = {"id": order["id"], "token": order["guest_token"]}
        if name in ("paid", "refunded", "partial"):
            pay(client, order["id"], order["guest_token"])

    account = customer_client("shopper")
    add_to_cart(account, [(multi["id"], multi["variants"][1], 1)])
    order = checkout(account, coupon_code="SAVE10")
    pay(account, order["id"])
    orders["account"] = {"id": order["id"]}

    finance = staff_client("staff_finance", PASSWORD)
    for name, amount in (("refunded", None), ("partial", "100.00")):
        order_id = orders[name]["id"]
        total = str(Order.objects.get(pk=order_id).total_amount)
        call(
            finance,
            "post",
            f"admin/orders/{order_id}/refund/",
            data={"amount": amount or total, "reason": "gate"},
            **key(),
        )

    carts = {}
    guest = api()
    add_to_cart(guest, [(plain["id"], None, 1), (multi["id"], multi["variants"][0], 1)])
    carts["guest"] = guest.cookies["sessionid"].value
    add_to_cart(customer_client("shopper2"), [(single["id"], single["variants"][0], 2)])

    return {
        "products": products,
        "orders": orders,
        "carts": carts,
        "staff": staff,
        "password": PASSWORD,
        "superuser": superuser,
    }


def rows(table):
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT * FROM "{table}" ORDER BY 1')
        names = [column[0] for column in cursor.description]
        return [
            {
                name: None if value is None else str(value)
                for name, value in zip(names, row)
                if name not in VOLATILE
            }
            for row in cursor.fetchall()
        ]


def facts(data):
    counts = {}
    with connection.cursor() as cursor:
        for table in sorted(connection.introspection.table_names()):
            cursor.execute(f'SELECT count(*) FROM "{table}"')
            counts[table] = cursor.fetchone()[0]
    return {"tables": {name: rows(name) for name in FACT_TABLES}, "counts": counts}


def attempt(results, name, action):
    try:
        action()
        results[name] = "ok"
    except Exception as error:
        traceback.print_exc()
        results[name] = f"{type(error).__name__}: {error}"[:400]


def new_flows(data):
    """What must work on data carried over from the old release."""
    from ops.models import InvoiceSettings
    from orders.models import Invoice

    results = {}
    orders = data["orders"]

    def held():
        order = orders["unpaid"]
        pay(api(), order["id"], order["token"])

    def guest_cart():
        client = api()
        client.cookies["sessionid"] = data["carts"]["guest"]
        order = checkout(client, "carried@example.com")
        pay(client, order["id"], order["guest_token"])

    def invoice():
        seller = InvoiceSettings.load()
        seller.name = "Gate Traders"
        seller.address = "2 Market Road, Pune"
        seller.gstin = "27ABCDE1234F1Z5"
        seller.save()
        order_id = orders["account"]["id"]
        admin = staff_client("staff_admin", PASSWORD)
        call(admin, "post", f"admin/orders/{order_id}/fulfill/")
        buyer = customer_client("shopper")
        pdf = call(buyer, "get", f"store/orders/{order_id}/invoice/", expect=(200,))
        assert pdf.content[:4] == b"%PDF", pdf.content[:80]
        printed = Invoice.objects.get(order_id=order_id).data["total"]
        charged = str(Order.objects.get(pk=order_id).total_amount)
        assert printed == charged, f"invoice total {printed} != order {charged}"
        finance = staff_client("staff_finance", PASSWORD)
        call(
            finance,
            "post",
            f"admin/orders/{order_id}/refund/",
            data={"amount": charged, "reason": "gate"},
            **key(),
        )
        note = call(buyer, "get", f"store/orders/{order_id}/credit-note/", (200,))
        assert note.content[:4] == b"%PDF", note.content[:80]

    attempt(results, "held order is paid", held)
    attempt(results, "carried guest cart checks out and is paid", guest_cart)
    attempt(results, "GST invoice and credit note on an old order", invoice)
    return results


def api_key(data):
    from accounts.api_keys import create_key

    _, secret = create_key(User.objects.get(username="staff_admin"), "gate")
    return {"secret": secret}


def photos(data):
    multi = data["products"]["multi"]
    add_gallery_photos(multi["id"], multi["variants"][0])
    return {}


def victims(data):
    """Accounts to delete from the old release during the rollback."""
    from accounts.api_keys import create_key, revoke_key
    from backoffice.models import StaffPreference

    verify(register("victim_plain"))
    register("victim_pending")
    make_staff("victim_key", "admin")
    create_key(User.objects.get(username="victim_key"), "victim")
    make_staff("victim_revoked", "admin")
    holder = User.objects.get(username="victim_revoked")
    revoke_key(create_key(holder, "victim")[0], holder)
    pref = User.objects.create_user("victim_pref", password=PASSWORD, is_staff=True)
    StaffPreference.objects.create(user=pref)
    return {}


def delete(model, **lookup):
    def action():
        with transaction.atomic():
            model.objects.get(**lookup).delete()

    return action


USER_VICTIMS = (
    "victim_pending",
    "victim_key",
    "victim_revoked",
    "victim_pref",
)


def old_writes(data):
    """Run on the old release: what an operator does while rolled back."""
    results = {}
    link = {}
    slug = data["products"]["doomed"]["slug"]

    def signup():
        link.update(verification_link(register("rollback_signup")))
        verify(register("rollback_off"))
        off = User.objects.get(username="rollback_off")
        off.is_active = False
        off.save()

    def alternative():
        for user in User.objects.filter(username__in=USER_VICTIMS):
            user.is_active = False
            user.save()
        product = Product.objects.get(slug=slug)
        product.is_active = False
        product.save()

    attempt(results, "sign-up", signup)
    attempt(
        results,
        "add a product",
        lambda: make_product("rollback-product", "111.00", 5, color="white"),
    )
    attempt(results, "delete victim_plain", delete(User, username="victim_plain"))
    for name in USER_VICTIMS:
        attempt(results, f"delete {name}", delete(User, username=name))
    attempt(results, "delete a product that has a photo", delete(Product, slug=slug))
    attempt(results, "deactivate or take off sale", alternative)
    return {"results": results, "link": link, "slug": slug, "password": PASSWORD}


def pending(data):
    from accounts.models import PendingEmailVerification

    names = PendingEmailVerification.objects.values_list("user__username", flat=True)
    return {"pending": sorted(names)}


def forward_deletes(data):
    results = {}
    for name in USER_VICTIMS:
        attempt(results, f"delete {name}", delete(User, username=name))
    attempt(
        results,
        "delete a product that has a photo",
        delete(Product, slug=data["slug"]),
    )
    return results


STEPS = {
    step.__name__: step
    for step in (
        seed,
        facts,
        new_flows,
        api_key,
        photos,
        victims,
        old_writes,
        pending,
        forward_deletes,
    )
}
output = STEPS[os.environ["GATE_STEP"]](json.loads(os.environ.get("GATE_IN") or "{}"))
print("GATE_JSON:" + json.dumps(output))
