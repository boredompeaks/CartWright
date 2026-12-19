"""Read endpoints never write.

The bench post-mortem attributed 59% of all row writes to session/cart churn:
every cookie-less ``GET /store/cart/`` minted a ``django_session`` row (and the
response cycle updated it again) plus a ``cart_cart`` row. These pins capture
the SQL of the hot read paths and assert the write list is literally empty.
"""

from django.conf import settings
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.db import connection
from django.http import HttpResponse
from django.test import RequestFactory
from django.test.utils import CaptureQueriesContext

from cart.models import Cart
from common.middleware import ResilientSessionMiddleware
from common.testing import ApiTestCase

WRITE_PREFIXES = ("INSERT", "UPDATE", "DELETE")


def captured_writes(ctx):
    return [
        query["sql"]
        for query in ctx.captured_queries
        if query["sql"].lstrip().upper().startswith(WRITE_PREFIXES)
    ]


class ReadPathWriteTests(ApiTestCase):
    def _capture(self, call):
        with CaptureQueriesContext(connection) as ctx:
            response = call()
        return response, ctx

    def _assert_no_writes(self, call):
        response, ctx = self._capture(call)
        self.assertEqual(captured_writes(ctx), [])
        return response, ctx

    def test_empty_cart_get_writes_nothing(self):
        response, ctx = self._assert_no_writes(
            lambda: self.client.get("/api/v1/store/cart/")
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            response.data,
            {
                "id": None,
                "items": [],
                "coupon_code": None,
                "created_at": None,
                "updated_at": None,
            },
        )
        self.assertEqual(len(ctx.captured_queries), 0)
        self.assertEqual(Cart.objects.count(), 0)
        self.assertEqual(Session.objects.count(), 0)
        # The boot GET still issues the CSRF cookie the SPA's first mutation needs.
        self.assertIn(settings.CSRF_COOKIE_NAME, response.cookies)

        # Control: the same capture does see writes once a real mutation runs,
        # so the empty list above is not a blind pin.
        product = self.make_product(stock=3)
        added, mutation = self._capture(
            lambda: self.client.post(
                "/api/v1/store/cart/",
                {"product_id": product.id, "quantity": 1},
                format="json",
            )
        )
        self.assertEqual(added.status_code, 201, added.data)
        self.assertNotEqual(captured_writes(mutation), [])

    def test_existing_cart_get_writes_nothing(self):
        product = self.make_product(stock=3)
        seeded = self.seed_session_cart([(product, 2)])
        # Non-empty session data, so SESSION_SAVE_EVERY_REQUEST=True would
        # show up as a write here instead of passing silently.
        session = self.client.session
        session["probe"] = "1"
        session.save()
        sessions_before = list(
            Session.objects.values_list("session_key", "session_data", "expire_date")
        )

        response, ctx = self._assert_no_writes(
            lambda: self.client.get("/api/v1/store/cart/")
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["id"], seeded["id"])
        self.assertEqual(len(response.data["items"]), 1)
        self.assertEqual(response.data["items"][0]["quantity"], 2)
        # A real read happened (session + cart + items), not a short-circuit.
        self.assertNotEqual(len(ctx.captured_queries), 0)
        self.assertEqual(
            list(
                Session.objects.values_list(
                    "session_key", "session_data", "expire_date"
                )
            ),
            sessions_before,
        )

    def test_authenticated_cart_get_writes_nothing(self):
        product = self.make_product(stock=3)
        self.make_user("buyer")
        self.api_login("buyer")
        self.client.post(
            "/api/v1/store/cart/",
            {"product_id": product.id, "quantity": 1},
            format="json",
        )

        response, _ = self._assert_no_writes(
            lambda: self.client.get("/api/v1/store/cart/")
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data["items"]), 1)

    def test_product_detail_get_writes_nothing(self):
        product = self.make_product(stock=3)

        response, _ = self._assert_no_writes(
            lambda: self.client.get(f"/api/v1/store/products/{product.slug}/")
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["id"], product.id)

    def test_catalogue_list_get_writes_nothing(self):
        self.make_product(stock=3)

        response, _ = self._assert_no_writes(
            lambda: self.client.get("/api/v1/store/products/")
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data["results"]), 1)

    def test_session_is_saved_only_when_modified(self):
        request = RequestFactory().get("/")
        request.session = SessionStore()
        request.session.create()
        # Non-empty data with a clean modified flag: only SESSION_SAVE_EVERY_REQUEST
        # (or a stray save) could write it.
        request.session["probe"] = "unmodified"
        request.session.modified = False
        middleware = ResilientSessionMiddleware(lambda _request: HttpResponse())
        response = HttpResponse()

        with CaptureQueriesContext(connection) as ctx:
            middleware.process_response(request, response)
        self.assertEqual(captured_writes(ctx), [])

        request.session["probe"] = "modified"
        with CaptureQueriesContext(connection) as ctx:
            middleware.process_response(request, HttpResponse())
        writes = captured_writes(ctx)
        self.assertTrue(any('"django_session"' in sql for sql in writes), writes)
