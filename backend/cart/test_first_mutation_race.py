"""One browser's concurrent first cart mutations converge on one cart.

A cookie-less browser firing two mutations at once used to mint two
``django_session`` rows and two carts; the browser keeps one ``sessionid`` and
the other cart is orphaned (its line never shows again). The boot GET now
issues the signed guest identity both requests present, and the first mutation
inserts the session row atomically (insert-if-absent) under it, so the unique
``Cart.session_id`` settles the race on one cart.
"""

import threading

from django.conf import settings
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings, tag
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from cart.models import Cart
from cart.services import _GUEST_ID_SIGNER
from products.models import Product

# The cookie name is part of the browser-visible contract; pinned literally so
# a rename here (or in the service) is caught, and so this module imports on
# the base commit and fails on the race, not on a missing symbol.
GUEST_ID_COOKIE = "cart_guest"


def browser_clients(count):
    """``count`` tabs of one browser: the boot GET's cookie jar, copied.

    Each tab gets its own client (the test client is not thread-safe) but they
    carry identical cookies, which is what one browser means to the server.
    """
    boot = APIClient()
    response = boot.get("/api/v1/store/cart/")
    assert response.status_code == 200, response.data
    clients = []
    for _ in range(count):
        client = APIClient()
        for name, morsel in boot.cookies.items():
            client.cookies[name] = morsel.value
        clients.append(client)
    return clients


# pytest (mutmut) leaves admission control on, which sheds the second request.
@tag("cart")
@override_settings(ADMISSION_ENABLED=False)
class ConcurrentFirstMutationTests(TransactionTestCase):
    """TransactionTestCase: both requests need real commits and row locks."""

    def setUp(self):
        self.product = Product.objects.create(
            name="Race Rose",
            description="A fragrance two requests want at once.",
            price="10.00",
            size=50,
            stock=5,
            category="Floral",
        )
        self.product.variants.create(name="Default", price="10.00", stock=5)

    def test_concurrent_first_mutations_share_one_session_and_cart(self):
        if connection.vendor != "postgresql":
            self.skipTest(
                "two real connections and row locks; sqlite serialises writers"
            )

        clients = browser_clients(2)
        barrier = threading.Barrier(len(clients))
        results = {}
        results_lock = threading.Lock()

        def worker(index, client):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                response = client.post(
                    "/api/v1/store/cart/",
                    {"product_id": self.product.id, "quantity": 1},
                    format="json",
                )
                entry = (
                    response.status_code,
                    response.data.get("id"),
                    client.cookies[settings.SESSION_COOKIE_NAME].value
                    if settings.SESSION_COOKIE_NAME in client.cookies
                    else None,
                )
            except Exception as exc:  # noqa: BLE001 - surfaced in the assertion below
                entry = ("error", repr(exc), None)
            finally:
                connection.close()
            with results_lock:
                results[index] = entry

        threads = [
            threading.Thread(target=worker, args=(index, client))
            for index, client in enumerate(clients)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        self.assertFalse(
            [thread for thread in threads if thread.is_alive()],
            "a concurrent cart thread hung",
        )

        self.assertEqual({entry[0] for entry in results.values()}, {201}, results)
        # No orphan: one cart and one session row survive the race, and both
        # requests answer with that cart id and keep that session cookie.
        self.assertEqual(Cart.objects.count(), 1, results)
        self.assertEqual(Session.objects.count(), 1, results)
        cart = Cart.objects.get()
        self.assertEqual(cart.session_id, Session.objects.get().session_key)
        self.assertEqual({entry[1] for entry in results.values()}, {cart.id}, results)
        self.assertEqual(
            {entry[2] for entry in results.values()}, {cart.session_id}, results
        )


@tag("cart")
class GuestIdentityCookieTests(TransactionTestCase):
    """The boot GET issues the identity; the first mutation is what owns it."""

    def test_boot_get_issues_the_guest_identity_without_writing(self):
        client = APIClient()

        response = client.get("/api/v1/store/cart/")

        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data["id"])
        self.assertIn(GUEST_ID_COOKIE, client.cookies)
        self.assertNotIn(settings.SESSION_COOKIE_NAME, client.cookies)
        self.assertEqual(Cart.objects.count(), 0)
        self.assertEqual(Session.objects.count(), 0)

    def test_first_mutation_owns_the_issued_identity(self):
        client = APIClient()
        client.get("/api/v1/store/cart/")
        issued = client.cookies[GUEST_ID_COOKIE].value
        product = Product.objects.create(
            name="Rose",
            description="d",
            price="10.00",
            size=50,
            stock=5,
            category="Floral",
        )
        product.variants.create(name="Default", price="10.00", stock=5)

        response = client.post(
            "/api/v1/store/cart/",
            {"product_id": product.id, "quantity": 1},
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Cart.objects.count(), 1)
        self.assertEqual(Session.objects.count(), 1)
        self.assertEqual(client.cookies[GUEST_ID_COOKIE].value, issued)
        session_key = client.cookies[settings.SESSION_COOKIE_NAME].value
        self.assertEqual(Session.objects.get().session_key, session_key)
        self.assertEqual(Cart.objects.get().session_id, session_key)
        self.assertEqual(Cart.objects.get().id, response.data["id"])

    def test_read_with_guest_identity_writes_nothing(self):
        client = APIClient()
        client.get("/api/v1/store/cart/")

        with CaptureQueriesContext(connection) as ctx:
            response = client.get("/api/v1/store/cart/")

        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data["id"])
        writes = [
            query["sql"]
            for query in ctx.captured_queries
            if query["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        self.assertEqual(writes, [])
        self.assertEqual(Cart.objects.count(), 0)
        self.assertEqual(Session.objects.count(), 0)

    def test_identity_is_issued_once_per_browser(self):
        client = APIClient()
        client.get("/api/v1/store/cart/")
        issued = client.cookies[GUEST_ID_COOKIE].value

        second = client.get("/api/v1/store/cart/")

        self.assertEqual(client.cookies[GUEST_ID_COOKIE].value, issued)
        self.assertNotIn(GUEST_ID_COOKIE, second.cookies)

    def test_tampered_identity_cookie_is_replaced_not_trusted(self):
        client = APIClient()
        client.cookies[GUEST_ID_COOKIE] = "chosen-by-the-client"

        response = client.get("/api/v1/store/cart/")

        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn(GUEST_ID_COOKIE, response.cookies)
        self.assertNotEqual(
            response.cookies[GUEST_ID_COOKIE].value, "chosen-by-the-client"
        )

    def test_guest_cookie_secure_flag_follows_the_session_cookie_policy(self):
        """Divergent config: the browser drops a Secure cookie set over HTTP.

        ``secure=not DEBUG`` ignores an explicit ``SESSION_COOKIE_SECURE``
        override, so with DEBUG=false and the session cookie configured
        insecure the guest cookie was Secure while the session cookie was
        not: the browser stored but never replayed it, silently re-minting
        the identity on every request. Both directions pin the setting, not
        DEBUG, as the source.
        """
        cases = (
            {"DEBUG": False, "SESSION_COOKIE_SECURE": False},
            {"DEBUG": True, "SESSION_COOKIE_SECURE": True},
        )
        for overrides in cases:
            with self.subTest(**overrides), override_settings(**overrides):
                client = APIClient()
                response = client.get("/api/v1/store/cart/")
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(
                    bool(response.cookies[GUEST_ID_COOKIE]["secure"]),
                    overrides["SESSION_COOKIE_SECURE"],
                )

    def test_lost_session_insert_keeps_the_winner_s_data(self):
        """A CreateError loser must not save its empty cache over the row.

        The guest cookie names a session another request already inserted
        (the winner may hold data, e.g. the guest checkout token). The loser
        used to leave ``modified=True`` with an empty in-memory session, so
        the response-time save force-updated the winner's row to ``{}``.
        """
        winner = SessionStore()
        winner["guest_order"] = 7
        winner.save()
        winner_key = winner.session_key
        client = APIClient()
        client.cookies[GUEST_ID_COOKIE] = _GUEST_ID_SIGNER.sign(winner_key)
        product = Product.objects.create(
            name="Rose",
            description="d",
            price="10.00",
            size=50,
            stock=5,
            category="Floral",
        )
        product.variants.create(name="Default", price="10.00", stock=5)

        response = client.post(
            "/api/v1/store/cart/",
            {"product_id": product.id, "quantity": 1},
            format="json",
        )

        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(SessionStore(session_key=winner_key).get("guest_order"), 7)
        self.assertEqual(Cart.objects.get().session_id, winner_key)
        self.assertEqual(client.cookies[settings.SESSION_COOKIE_NAME].value, winner_key)
