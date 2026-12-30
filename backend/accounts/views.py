import hashlib
import logging
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import SESSION_KEY, authenticate
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.core.signing import BadSignature, TimestampSigner
from django.db import IntegrityError, transaction
from django.db.models import Prefetch, Q, prefetch_related_objects
from django.utils import timezone
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers, status, viewsets
from rest_framework.decorators import (
    api_view,
    permission_classes,
    throttle_classes,
    throttle_scope,
)
from rest_framework.exceptions import (
    AuthenticationFailed,
    NotFound,
    PermissionDenied,
    Throttled,
)
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import AllowAny, BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle, SimpleRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.settings import api_settings as jwt_api_settings
from rest_framework_simplejwt.token_blacklist.models import (
    OutstandingToken,
)
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from cart.services import merge_session_cart_into_user_cart
from common import notifications, qr, totp
from common.models import AuditEvent
from common.permissions import may_enroll_mfa
from config.openapi import ERROR_ENVELOPE_REF
from ops import alerts
from orders.locking import lock_user
from products.models import Product, ProductImage, ProductVariant

from . import mfa_enrollment, mfa_trust
from .login_backoff import AccountLoginBackoff, submitted_username
from .mfa_messages import MFA_APP_CODE_NEEDED
from .models import (
    MFA_CODE_INVALID,
    MFA_ENROLLMENT_REQUIRED,
    Address,
    FactorGeneration,
    MFAEnrollmentToken,
    RecoveryCode,
    TOTPDevice,
    WishlistItem,
)
from .serializers import (
    AddressSerializer,
    MFATokenObtainPairSerializer,
    RegisterSerializer,
    StorefrontTokenObtainPairSerializer,
    WishlistAddSerializer,
    WishlistItemSerializer,
)
from .services import (
    AccountAlreadyErased,
    UnsafeErasureReason,
    erase_account,
)
from .sessions import (
    GENERATION_SESSION_KEY,
    blacklist_user_refresh_tokens,
)
from .tokens import (
    email_verification_token_generator,
    password_reset_token_generator,
)
from .verification import activate_by_link, awaiting_verification

logger = logging.getLogger(__name__)

_MESSAGE_RESPONSE = inline_serializer(
    name="MessageResponse",
    fields={"message": serializers.CharField()},
)
_ENABLED_RESPONSE = inline_serializer(
    name="MfaEnabledResponse",
    fields={"enabled": serializers.BooleanField()},
)
_EMAIL_REQUEST = inline_serializer(
    name="AccountEmailRequest",
    fields={
        "email": serializers.EmailField(
            required=False,
            help_text="Looked up case-insensitively; the uniform response "
            "does not reveal whether an account exists.",
        )
    },
)
_UID_TOKEN_REQUEST = inline_serializer(
    name="UidTokenRequest",
    fields={
        "uid": serializers.CharField(),
        "token": serializers.CharField(),
    },
)


def _lock_user_addresses(user):
    """Lock the owner row before address rows so default-flag writes are race-
    and deadlock-free. Caller must be in a transaction.
    """
    # The first default has no row to lock.
    User.objects.select_for_update().get(pk=user.pk)
    return Address.objects.select_for_update().filter(user=user, is_default=True)


class AddressViewSet(viewsets.ModelViewSet):
    """CRUD for the caller's saved addresses.

    The queryset is the authorization boundary: filtering by ``request.user``
    turns a foreign id into the repo's uniform 404 rather than a 403, so the
    endpoint reveals nothing about addresses the caller does not own.
    """

    serializer_class = AddressSerializer
    permission_classes = [IsAuthenticated]
    throttle_scope = "auth"

    def get_queryset(self):
        return Address.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        if serializer.validated_data.get("is_default"):
            with transaction.atomic():
                _lock_user_addresses(self.request.user).update(is_default=False)
                serializer.save(user=self.request.user)
        else:
            serializer.save(user=self.request.user)

    def perform_update(self, serializer):
        if serializer.validated_data.get("is_default"):
            with transaction.atomic():
                _lock_user_addresses(self.request.user).exclude(
                    pk=serializer.instance.pk
                ).update(is_default=False)
                serializer.save()
        else:
            serializer.save()


def _wishlist_queryset():
    """Wishlist rows with all variants prefetched in catalogue position,id order;
    the payload order depends on it and the serializer needs inactive variants too.
    """
    return WishlistItem.objects.select_related("product").prefetch_related(
        Prefetch(
            "product__variants",
            queryset=ProductVariant.objects.order_by("position", "id"),
        ),
        Prefetch(
            "product__images",
            queryset=ProductImage.objects.order_by("position", "id"),
        ),
    )


class WishlistViewSet(viewsets.ModelViewSet):
    """The caller's wishlist (F8, auth-only v1): add, paginated list, remove.

    Product-scoped (see ``WishlistItem``). Guests get 401 — there is no guest
    wishlist and no merge-on-login. The queryset is always scoped to
    ``request.user``, so a foreign or absent entry is a uniform 404. Pins:
    first add 201, duplicate add idempotent 200 with the same entry, removing
    an absent entry 404. A delisted product's row is retained but excluded
    from the list; its owner can still remove it. Unknown and delisted
    products both answer the uniform ``NotFound`` on add. Visibility mirrors
    the catalogue: a product whose variants are all inactive is not shown
    to shoppers there, so it is neither addable nor listed here (a legacy
    variant-less product stays visible, as in the catalogue).
    """

    serializer_class = WishlistItemSerializer
    permission_classes = [IsAuthenticated]
    throttle_scope = "auth"

    def get_queryset(self):
        queryset = _wishlist_queryset().filter(user=self.request.user)
        if self.action == "list":
            queryset = (
                queryset.filter(product__is_active=True)
                .filter(
                    Q(product__variants__isnull=True)
                    | Q(product__variants__is_active=True)
                )
                .distinct()
            )
        return queryset

    def get_serializer_class(self):
        if self.action == "create":
            return WishlistAddSerializer
        return WishlistItemSerializer

    def list(self, request, *args, **kwargs):
        # Meta ordering (added_at, id) gives the paginator a total order.
        paginator = Paginator(self.get_queryset(), settings.PRODUCTS_PAGE_SIZE)
        page = paginator.get_page(request.query_params.get("page", 1))
        serializer = WishlistItemSerializer(page.object_list, many=True)
        return Response(
            {
                "count": paginator.count,
                "total_pages": paginator.num_pages,
                "current_page": page.number,
                "next_page": page.has_next(),
                "previous_page": page.has_previous(),
                "results": serializer.data,
            }
        )

    def create(self, request, *args, **kwargs):
        serializer = WishlistAddSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        product = (
            Product.objects.filter(
                pk=serializer.validated_data["product_id"], is_active=True
            )
            .filter(Q(variants__isnull=True) | Q(variants__is_active=True))
            .distinct()
            .first()
        )
        if product is None:
            raise NotFound("Product not found.")
        existing = (
            _wishlist_queryset().filter(user=request.user, product=product).first()
        )
        if existing is not None:
            return Response(
                WishlistItemSerializer(existing).data,
                status=status.HTTP_200_OK,
            )
        try:
            with transaction.atomic():
                item = WishlistItem.objects.create(user=request.user, product=product)
        except IntegrityError:
            # A concurrent add won the unique constraint; return its row idempotently.
            item = _wishlist_queryset().get(user=request.user, product=product)
            return Response(
                WishlistItemSerializer(item).data,
                status=status.HTTP_200_OK,
            )
        # Re-read through the ordered prefetch so the 201 payload matches list order.
        item = _wishlist_queryset().get(pk=item.pk)
        return Response(
            WishlistItemSerializer(item).data,
            status=status.HTTP_201_CREATED,
        )


# Self-service erasure and export: subject comes only from request.user;
# no body or query value can select another account, and there is no bulk/staff variant.

_ERASURE_REFUSED = "Account erasure refused."


def _erasure_reason(request):
    # Non-object body or non-string reason means no reason, never a 500.
    payload = request.data if isinstance(request.data, dict) else {}
    reason = payload.get("reason", "")
    return reason if isinstance(reason, str) else ""


class _SelfServiceAccountView(APIView):
    """Shared auth and throttle posture for the self-service account routes."""

    permission_classes = [IsAuthenticated]
    throttle_scope = "auth"


class AccountEraseView(_SelfServiceAccountView):
    """POST /api/v1/account/account/erase/ — tombstone the CALLER in place.

    ``IsAuthenticated`` plus ``request.user`` is the whole authorization
    boundary: ``user``/``id`` fields in the body are ignored, and no query
    parameter can redirect the operation. ``auth``-throttled at the project
    default of 10/min (``THROTTLE_AUTH_RATE``), like the other account routes.

    Responses: 200 when erased; 409 when the caller is already erased; 400 when
    the service refuses the reason as identity-bearing. Both refusals carry the
    same constant, non-identifying body.

    The device row is deleted inside the same transaction as the service call:
    a TOTP secret is a credential and must not outlive the erased identity. The
    service is shared with staff tooling and is intentionally unchanged, so the
    request surface owns this extra deletion.
    """

    @extend_schema(
        request=inline_serializer(
            name="AccountEraseRequest",
            fields={
                "reason": serializers.CharField(
                    required=False,
                    allow_blank=True,
                    help_text="Optional reason; identity-bearing reasons are "
                    "refused (400). Body user/id fields are ignored.",
                )
            },
        ),
        responses={
            200: _MESSAGE_RESPONSE,
            400: ERROR_ENVELOPE_REF,
            401: ERROR_ENVELOPE_REF,
            409: ERROR_ENVELOPE_REF,
        },
    )
    def post(self, request):
        try:
            with transaction.atomic():
                erase_account(
                    request.user,
                    actor=request.user,
                    reason=_erasure_reason(request),
                )
                TOTPDevice.objects.filter(user_id=request.user.pk).delete()
                RecoveryCode.objects.filter(user_id=request.user.pk).delete()
        except AccountAlreadyErased:
            return Response(
                {"error": _ERASURE_REFUSED}, status=status.HTTP_409_CONFLICT
            )
        except UnsafeErasureReason:
            return Response(
                {"error": _ERASURE_REFUSED}, status=status.HTTP_400_BAD_REQUEST
            )
        return Response({"message": "Account erased."})


def _export_tax(order):
    return {
        "tax_amount": str(order.tax_amount),
        "tax_inclusive": order.tax_inclusive,
        "tax_components": [
            {"tax_kind": c.tax_kind, "rate": c.rate, "amount": str(c.amount)}
            for c in order.tax_components()
        ],
    }


def _export_order(order):
    # Only customer-facing fields: no Order pk, gateway references, or staff
    # actor/decider ids; money stays a decimal string.
    taxed = bool(order.tax_amount)
    return {
        "order_number": order.order_number,
        "status": order.status,
        "payment_status": order.payment_status,
        "fulfilment_status": order.fulfilment_status,
        "full_name": order.full_name,
        "phone": order.phone,
        "address": order.address,
        "city": order.city,
        "state": order.state,
        "pincode": order.pincode,
        "currency": order.currency,
        "discount_amount": str(order.discount_amount),
        "shipping_amount": str(order.shipping_amount),
        "total_amount": str(order.total_amount),
        **(_export_tax(order) if taxed else {}),
        "created_at": order.created_at.isoformat(),
        "items": [
            {
                "product_name": item.product_name,
                "sku": item.sku,
                "variant_name": item.variant_name,
                "price": str(item.price),
                "quantity": item.quantity,
                "subtotal": str(item.subtotal),
                "currency": item.currency,
                **({"tax_amount": str(item.tax_amount)} if taxed else {}),
            }
            for item in order.items.all()
        ],
        "refunds": [
            {
                "amount": str(refund.amount),
                "kind": refund.kind,
                "status": refund.status,
                "created_at": refund.created_at.isoformat(),
                # The share of ``amount`` that is returned tax.
                **({"tax_amount": str(refund.tax_amount)} if refund.tax_amount else {}),
            }
            for refund in order.refunds.all()
        ],
        "returns": [
            {
                "status": return_request.status,
                "reason_code": return_request.reason_code,
                "created_at": return_request.created_at.isoformat(),
            }
            for return_request in order.return_requests.all()
        ],
    }


class AccountExportView(_SelfServiceAccountView):
    """GET /api/v1/account/account/export/ — the CALLER's own data only.

    ``request.user`` scopes every query (profile, addresses, orders); no path
    or query value can select another account's rows. The projection carries
    no password hash, TOTP secret, token, staff flag or group membership, and
    no other user's rows. ``auth``-throttled at 10/min like the rest of the
    account API. Orders are read through the reverse relation, so this module
    gains no accounts-to-orders import edge.
    """

    @extend_schema(
        responses={
            200: {
                "type": "object",
                "properties": {
                    "profile": {
                        "type": "object",
                        "properties": {
                            "username": {"type": "string"},
                            "email": {"type": "string"},
                            "first_name": {"type": "string"},
                            "last_name": {"type": "string"},
                            "date_joined": {
                                "type": "string",
                                "format": "date-time",
                            },
                        },
                    },
                    "addresses": {
                        "type": "array",
                        "items": {"$ref": "#/components/schemas/Address"},
                    },
                    "orders": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "order_number": {"type": "string"},
                                "status": {
                                    "allOf": [
                                        {"$ref": "#/components/schemas/OrderStatusEnum"}
                                    ]
                                },
                                "payment_status": {
                                    "allOf": [
                                        {
                                            "$ref": "#/components/schemas/PaymentStatusEnum"
                                        }
                                    ]
                                },
                                "fulfilment_status": {
                                    "allOf": [
                                        {
                                            "$ref": "#/components/schemas/FulfilmentStatusEnum"
                                        }
                                    ]
                                },
                                "full_name": {"type": "string"},
                                "phone": {"type": "string"},
                                "address": {"type": "string"},
                                "city": {"type": "string"},
                                "state": {"type": "string"},
                                "pincode": {"type": "string"},
                                "currency": {"type": "string"},
                                "discount_amount": {"type": "string"},
                                "shipping_amount": {"type": "string"},
                                "total_amount": {"type": "string"},
                                # The tax keys appear only on a taxed order.
                                "tax_amount": {"type": "string"},
                                "tax_inclusive": {"type": "boolean"},
                                "tax_components": {
                                    "type": "array",
                                    "items": {
                                        "$ref": "#/components/schemas/TaxComponent"
                                    },
                                },
                                "created_at": {
                                    "type": "string",
                                    "format": "date-time",
                                },
                                "items": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "product_name": {"type": "string"},
                                            "sku": {"type": "string"},
                                            "variant_name": {"type": "string"},
                                            "price": {"type": "string"},
                                            "quantity": {"type": "integer"},
                                            "subtotal": {"type": "string"},
                                            "currency": {"type": "string"},
                                            "tax_amount": {"type": "string"},
                                        },
                                    },
                                },
                                "refunds": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "amount": {"type": "string"},
                                            "tax_amount": {"type": "string"},
                                            "kind": {
                                                "allOf": [
                                                    {
                                                        "$ref": "#/components/schemas/RefundKindEnum"
                                                    }
                                                ]
                                            },
                                            "status": {
                                                "allOf": [
                                                    {
                                                        "$ref": "#/components/schemas/RefundStatusEnum"
                                                    }
                                                ]
                                            },
                                            "created_at": {
                                                "type": "string",
                                                "format": "date-time",
                                            },
                                        },
                                    },
                                },
                                "returns": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "status": {
                                                "allOf": [
                                                    {
                                                        "$ref": "#/components/schemas/ReturnRequestStatusEnum"
                                                    }
                                                ]
                                            },
                                            "reason_code": {
                                                "allOf": [
                                                    {
                                                        "$ref": "#/components/schemas/ReturnRequestReasonCodeEnum"
                                                    }
                                                ]
                                            },
                                            "created_at": {
                                                "type": "string",
                                                "format": "date-time",
                                            },
                                        },
                                    },
                                },
                            },
                        },
                    },
                },
            },
            401: ERROR_ENVELOPE_REF,
        },
    )
    def get(self, request):
        user = request.user
        orders = list(
            user.orders.prefetch_related(
                "items", "refunds", "return_requests"
            ).order_by("-created_at", "-id")
        )
        prefetch_related_objects([o for o in orders if o.tax_amount], "tax_lines")
        return Response(
            {
                # After erasure these are tombstone values, never the old identity.
                "profile": {
                    "username": user.username,
                    "email": user.email,
                    "first_name": user.first_name,
                    "last_name": user.last_name,
                    "date_joined": user.date_joined.isoformat(),
                },
                "addresses": AddressSerializer(user.addresses.all(), many=True).data,
                "orders": [_export_order(order) for order in orders],
            }
        )


class LoginView(TokenObtainPairView):
    """JWT login behind the 'auth' throttle scope — the STAFF door.

    Uses the MFA-aware serializer, keeps the refresh token out of the JSON body
    and in an HttpOnly cookie, and audits both successful and rejected attempts;
    throttling bounds credential stuffing.
    """

    # Public: a login door cannot require the credential it issues.
    permission_classes = [AllowAny]
    throttle_scope = "auth"
    serializer_class = MFATokenObtainPairSerializer

    def post(self, request, *args, **kwargs):
        # Per-account backoff before credential check: blocked attempts are not
        # audited or counted; the cap stops an attacker locking a victim out forever.
        backoff = AccountLoginBackoff()
        username = submitted_username(request.data)
        retry_after = backoff.retry_after(username)
        if retry_after > 0:
            raise Throttled(retry_after)
        try:
            response = super().post(request, *args, **kwargs)
        except (AuthenticationFailed, DRFValidationError, PermissionDenied) as exc:
            # Enrollment follows a proven password; only genuine failures feed
            # the backoff bucket. The refusal is still audited below.
            details = exc.detail if isinstance(exc, DRFValidationError) else {}
            if not (
                isinstance(details, dict)
                and details.get("totp") == [MFA_ENROLLMENT_REQUIRED]
            ):
                backoff.record_failure(username)
            self._record_login(request, succeeded=False)
            raise
        backoff.record_success(username)
        self._record_login(request, succeeded=True)
        # The guest basket follows the signed-in account; none mints nothing.
        user = self._logged_in_user(request)
        if user is not None:
            cart = merge_session_cart_into_user_cart(request, user)
            if cart is not None:
                response.data["cart_id"] = cart.pk
        return _set_refresh_cookie(response)

    @staticmethod
    def _logged_in_user(request):
        # The username lookup is safe: the serializer already validated that exact name.
        payload = request.data if isinstance(request.data, dict) else {}
        username = str(payload.get("username", "") or "")
        return User.objects.filter(username=username).first()

    @staticmethod
    def _record_login(request, succeeded):
        # request.data may be a non-dict JSON body.
        payload = request.data if isinstance(request.data, dict) else {}
        username = str(payload.get("username", "") or "")
        AuditEvent.record(
            AuditEvent.EventType.AUTH_LOGIN
            if succeeded
            else AuditEvent.EventType.AUTH_LOGIN_FAILED,
            actor=User.objects.filter(username=username).first(),
            detail={"username": username},
        )


class StorefrontLoginView(LoginView):
    """POST /api/v1/account/storefront/login/ — the CUSTOMER door.

    Inherited wholesale from LoginView, so the throttle, audit trail and HttpOnly
    refresh cookie are the same code; only the serializer differs — no ``totp``
    field, and privileged accounts are refused rather than authenticated without
    the factor.
    """

    # Public: same credential-free customer door.
    permission_classes = [AllowAny]
    serializer_class = StorefrontTokenObtainPairSerializer


def _set_refresh_cookie(response):
    """Move the refresh token from JSON into the HttpOnly cookie, since JSON is
    readable by injected script; max-age matches the token lifetime."""
    token = response.data.get("refresh")
    if token:
        response.set_cookie(
            settings.JWT_REFRESH_COOKIE_NAME,
            token,
            max_age=int(settings.SIMPLE_JWT["REFRESH_TOKEN_LIFETIME"].total_seconds()),
            httponly=True,
            secure=not settings.DEBUG,
            samesite=settings.JWT_REFRESH_COOKIE_SAMESITE,
            path=settings.JWT_REFRESH_COOKIE_PATH,
        )
        del response.data["refresh"]
    return response


def _clear_refresh_cookie(response):
    """Expire the refresh cookie; name and path must match _set_refresh_cookie."""
    response.set_cookie(
        settings.JWT_REFRESH_COOKIE_NAME,
        "",
        max_age=0,
        expires=0,
        httponly=True,
        secure=not settings.DEBUG,
        samesite=settings.JWT_REFRESH_COOKIE_SAMESITE,
        path=settings.JWT_REFRESH_COOKIE_PATH,
    )
    return response


def _refresh_origin_is_trusted(request):
    """Origin gate for cookie refresh: SameSite is registered-domain scoped and
    DRF views are csrf_exempt, so check Origin explicitly; absent Origin is allowed.
    """
    origin = request.META.get("HTTP_ORIGIN")
    if origin is None:
        return True
    allowed = {entry.lower() for entry in settings.CSRF_TRUSTED_ORIGINS}
    allowed.update(entry.lower() for entry in settings.CORS_ALLOWED_ORIGINS)
    allowed.add(f"{request.scheme}://{request.get_host()}".lower())
    return origin.lower() in allowed


def _legacy_body_refresh_allowed():
    """Whether the legacy body refresh carrier is inside its dual-accept window.
    Read per call so a deployment or test can move the window without a restart.
    """
    # Keeping the window open leaves a token carrier that XSS can read.
    if not settings.JWT_REFRESH_BODY_ACCEPT_ENABLED:
        return False
    deadline = settings.JWT_REFRESH_BODY_ACCEPT_START + timedelta(
        days=settings.JWT_REFRESH_BODY_ACCEPT_DAYS
    )
    return timezone.now().date() < deadline


def _resolve_refresh_carrier(request, body):
    """Return the raw refresh token from the active carrier, or None.
    Body wins during the legacy window; after it cookie wins and body-only is refused.
    """
    if body is None:
        return None
    cookie = request.COOKIES.get(settings.JWT_REFRESH_COOKIE_NAME)
    presented = body.get("refresh")
    if not presented:
        if cookie and type(body) is dict:
            body["refresh"] = cookie
            return cookie
        return None
    if _legacy_body_refresh_allowed():
        return presented
    if cookie and type(body) is dict:
        body["refresh"] = cookie
        return cookie
    raise DRFValidationError(
        {"refresh": ["Legacy body refresh tokens are no longer accepted."]}
    )


def _lock_presented_refresh(raw):
    """Lock the presented token's row to serialize concurrent rotations; simplejwt's
    check-then-blacklist is not atomic. Only verified tokens lock; FOR UPDATE needs PostgreSQL.
    """
    # A forged jti must not lock a stranger's row.
    if not raw:
        return
    try:
        claims = RefreshToken(raw)
    except TokenError:
        return
    jti = claims.get(jwt_api_settings.JTI_CLAIM)
    if jti:
        OutstandingToken.objects.select_for_update().filter(jti=jti).first()


def _record_throttled_refusal(request, view):
    """Record one bounded AUTH_THROTTLED row for an auth-scope 429 without credentials,
    username, email, or IP; cache.add dedupes per actor key and failures never change the 429.
    """
    # Never emit AUTH_LOGIN_FAILED here; it would inflate that metric.
    try:
        # The only caller is RefreshView, whose throttle_scope is always set.
        scope = view.throttle_scope
        throttle = ScopedRateThrottle()
        throttle.scope = scope
        actor_key = throttle.get_cache_key(request, view)
        if actor_key is None:
            return
        _, window = throttle.parse_rate(throttle.get_rate())
        if not cache.add(f"audit_{actor_key}", 1, window):
            return
        AuditEvent.record(
            AuditEvent.EventType.AUTH_THROTTLED,
            detail={"reason": "throttled", "scope": scope},
        )
    except Exception:
        # Log line names no request value either.
        logger.exception("Throttled auth refusal audit write failed")


class RefreshView(TokenRefreshView):
    """JWT refresh behind the 'auth' throttle scope.

    The refresh token is read from the HttpOnly cookie (a body token still works
    while the dual-accept window is open), rotation runs in one transaction under
    the presented token's row lock, and a rejected refresh sweeps the cookie so a
    dead token cannot pin the browser into retrying it.
    """

    # Public: a caller whose access token expired has no credential to present.
    permission_classes = [AllowAny]
    throttle_scope = "auth"

    def post(self, request, *args, **kwargs):
        if not _refresh_origin_is_trusted(request):
            # 403 before reading the body so a cross-origin probe cannot sweep
            # or mint from the victim's cookie.
            raise PermissionDenied("Cross-origin refresh requests are not allowed.")
        raw = _resolve_refresh_carrier(
            request, request.data if isinstance(request.data, dict) else None
        )
        with transaction.atomic():
            _lock_presented_refresh(raw)
            response = super().post(request, *args, **kwargs)
        return _set_refresh_cookie(response)

    def handle_exception(self, exc):
        # super().post signals rejection by raising. Only 401 sweeps the cookie;
        # 429 is not a token verdict (parallel tabs share one budget).
        response = super().handle_exception(exc)
        if response.status_code == 401:
            response = _clear_refresh_cookie(response)
        return response

    def throttled(self, request, wait):
        # Record the refusal; audit failure cannot replace the 429.
        _record_throttled_refusal(request, self)
        super().throttled(request, wait)


class LogoutView(APIView):
    """Secure logout: blacklist the presented refresh token.

    POST /api/v1/account/logout/ with a valid access token blacklists the refresh
    token and clears its HttpOnly cookie, so a stolen token can no longer mint
    access tokens. The cookie is the browser source; an explicit body token works
    for non-browser clients. Authentication is required and 'auth'-throttled.
    """

    permission_classes = [IsAuthenticated]
    throttle_scope = "auth"

    @extend_schema(
        request=inline_serializer(
            name="LogoutRequest",
            fields={
                "refresh": serializers.CharField(
                    required=False,
                    help_text="Refresh token for non-browser clients; the "
                    "HttpOnly cookie is the browser source.",
                )
            },
        ),
        parameters=[
            OpenApiParameter(
                name=settings.JWT_REFRESH_COOKIE_NAME,
                type=str,
                location=OpenApiParameter.COOKIE,
                required=False,
                description="HttpOnly refresh-token cookie (browser source).",
            )
        ],
        responses={
            200: _MESSAGE_RESPONSE,
            400: ERROR_ENVELOPE_REF,
            401: ERROR_ENVELOPE_REF,
        },
    )
    def post(self, request):
        raw = request.COOKIES.get(settings.JWT_REFRESH_COOKIE_NAME)
        if not raw and isinstance(request.data, dict):
            raw = request.data.get("refresh")
        if not isinstance(raw, str) or not raw:
            # Nothing presented; no cookie can exist to sweep either.
            raise DRFValidationError({"refresh": ["This field is required."]})
        try:
            # RefreshToken() verifies signature and expiry before recording.
            token = RefreshToken(raw)
        except TokenError:
            # Clear a dead cookie while rejecting so the browser does not retry it.
            return _clear_refresh_cookie(
                Response(
                    {"refresh": ["Invalid or expired token."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            )
        token.blacklist()
        return _clear_refresh_cookie(Response({"message": "Logged out."}))


def _encoded_user_id(user):
    return urlsafe_base64_encode(force_bytes(user.pk))


def _get_user(uid):
    # Guard empty uid: decode(None) raises AttributeError (500), not the documented 400.
    if not uid:
        return None
    try:
        return User.objects.get(pk=force_str(urlsafe_base64_decode(uid)))
    except (TypeError, ValueError, OverflowError, User.DoesNotExist):
        return None


def _send_verification_email(user):
    uid = _encoded_user_id(user)
    token = email_verification_token_generator.make_token(user)
    notifications.send_email(
        "verification_email",
        {
            "base_url": f"{settings.FRONTEND_URL}/verify-email",
            "uid": uid,
            "token": token,
        },
        "Verify your Cartwright email",
        user.email,
    )


# Signed access challenge literals are fixed, not settings: the owner-side edge
# gate must reproduce them exactly; only ACCOUNT_CHALLENGE_* settings vary.
CHALLENGE_SALT = "accounts.access-challenge"
CHALLENGE_VALUE = "accounts-access"
CHALLENGE_REFUSAL = "Access challenge required."
# Both probe outcomes differ only in the boolean, never in shape or length.
_PROBE_MESSAGE = "Username availability checked."
_PROBE_REPLAY_PREFIX = "accounts.username-probe.challenge"


def _enforce_access_challenge(request):
    """Optional signed-challenge hook: disabled when secret is unset; otherwise
    requires a fresh valid TimestampSigner token with CHALLENGE_SALT/CHALLENGE_VALUE.
    """
    # Runs after DRF throttling, so token guessing is bounded; missing, forged
    # and stale tokens get the same refusal.
    secret = settings.ACCOUNT_CHALLENGE_SECRET
    if not secret:
        return
    token = request.query_params.get("challenge")
    if token is None and isinstance(request.data, dict):
        token = request.data.get("challenge")
    if not token or not isinstance(token, str):
        raise PermissionDenied(CHALLENGE_REFUSAL)
    max_age = settings.ACCOUNT_CHALLENGE_MAX_AGE
    try:
        # SignatureExpired subclasses BadSignature, so one catch covers both.
        payload = TimestampSigner(key=secret, salt=CHALLENGE_SALT).unsign(
            token, max_age=max_age if max_age > 0 else None
        )
    except BadSignature:
        raise PermissionDenied(CHALLENGE_REFUSAL) from None
    if payload != CHALLENGE_VALUE:
        raise PermissionDenied(CHALLENGE_REFUSAL)


def _probe_challenge_ttl():
    # Zero window disables age check, not single-use, so replay key must outlive token.
    max_age = settings.ACCOUNT_CHALLENGE_MAX_AGE
    return max_age if max_age > 0 else None


def _enforce_probe_challenge(request):
    """Fail-closed username-probe gate: unset secret refuses every call.
    Admitted tokens are single-use for this endpoint via the scoped replay record.
    """
    if not settings.ACCOUNT_CHALLENGE_SECRET:
        raise PermissionDenied(CHALLENGE_REFUSAL)
    _enforce_access_challenge(request)
    token = request.query_params.get("challenge")
    if token is None and isinstance(request.data, dict):
        token = request.data.get("challenge")
    digest = hashlib.sha256(token.encode()).hexdigest()
    if cache.add(f"{_PROBE_REPLAY_PREFIX}.{digest}", 1, timeout=_probe_challenge_ttl()):
        return
    raise PermissionDenied(CHALLENGE_REFUSAL)


class _UsernameProbeHardThrottle(SimpleRateThrottle):
    """Extra per-IP 3/min cap on top of the username-probe scope; challenge
    issuance is outside this service, so minting cannot be throttled here.
    """

    scope = "username-probe-hard"
    rate = "3/min"

    def get_cache_key(self, request, view):
        return self.cache_format % {
            "scope": self.scope,
            "ident": self.get_ident(request),
        }


@extend_schema(
    request=RegisterSerializer,
    responses={
        201: inline_serializer(
            name="RegisterResponse",
            fields={
                "message": serializers.CharField(),
                "user": inline_serializer(
                    name="RegisterResponseUser",
                    fields={
                        "username": serializers.CharField(),
                        "email": serializers.EmailField(),
                    },
                ),
                "cart_id": serializers.IntegerField(
                    required=False,
                    help_text="Present only when a guest basket merged.",
                ),
            },
        ),
        400: ERROR_ENVELOPE_REF,
        403: ERROR_ENVELOPE_REF,
        503: ERROR_ENVELOPE_REF,
    },
)
@api_view(["POST"])
# Public: the account does not exist yet, so there is no credential to present.
@permission_classes([AllowAny])
@throttle_scope("register")
def register(request):
    """POST /api/v1/account/register/ — the access gate.

    Throttled on its own ``register`` scope and gated by the signed-challenge
    hook when configured. The response carries no numeric ``user.id``: an
    auto-incrementing id in an anonymous response leaks sign-up ordering.
    """
    _enforce_access_challenge(request)

    serializer = RegisterSerializer(data=request.data)

    if serializer.is_valid():
        # Account creation and audit row commit together.
        with transaction.atomic():
            user = serializer.save()
            AuditEvent.record(
                AuditEvent.EventType.AUTH_REGISTERED,
                actor=user,
                detail={"username": user.username},
            )

        # Guest basket follows the new account; none mints nothing.
        cart = merge_session_cart_into_user_cart(request, user)
        body = {
            "message": "User registered. Check your email to verify the account.",
            "user": {
                "username": user.username,
                "email": user.email,
            },
        }
        if cart is not None:
            body["cart_id"] = cart.pk

        try:
            _send_verification_email(user)
        except Exception:
            return Response(
                {
                    "error": "Account created, but verification email could not be sent. Check SMTP settings.",
                    **({"cart_id": cart.pk} if cart is not None else {}),
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response(body, status=status.HTTP_201_CREATED)

    return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


@extend_schema(
    parameters=[
        OpenApiParameter(
            name="username",
            type=str,
            location=OpenApiParameter.QUERY,
            required=False,
        ),
        OpenApiParameter(
            name="challenge",
            type=str,
            location=OpenApiParameter.QUERY,
            required=False,
            description="Fresh single-use signed challenge token; the probe "
            "fails closed without ACCOUNT_CHALLENGE_SECRET configured.",
        ),
    ],
    responses={
        200: inline_serializer(
            name="UsernameAvailableResponse",
            fields={
                "available": serializers.BooleanField(),
                "message": serializers.CharField(),
            },
        ),
        403: ERROR_ENVELOPE_REF,
    },
)
@api_view(["GET"])
# Public: availability is asked before the account exists.
@permission_classes([AllowAny])
@throttle_scope("username-probe")
@throttle_classes([ScopedRateThrottle, _UsernameProbeHardThrottle])
def username_available(request):
    """The username probe behind a server-issued challenge. task: T-20261119-008

    The route stays public because the caller has no account yet, but only a
    fresh, unspent token earns the truthful boolean. The message and keys stay
    constant on both outcomes, so the body differs in that value only. A
    missing, foreign, stale or replayed token is refused identically, and an
    unset secret fails closed. The 'username-probe' scope (5/min) plus a hard
    3/min layer bound volume while issuance lives outside this service.
    """
    _enforce_probe_challenge(request)
    username = request.query_params.get("username", "").strip()

    if len(username) < 3:
        return Response(
            {"available": False, "message": "Username must be at least 3 characters."}
        )

    # One lookup feeds both answers so neither side short-circuits.
    exists = User.objects.filter(username__iexact=username).exists()
    return Response({"available": not exists, "message": _PROBE_MESSAGE})


# Token-carrying account mutations use the 'auth' budget; token entropy bounds them.
@extend_schema(
    request=_UID_TOKEN_REQUEST,
    responses={200: _MESSAGE_RESPONSE, 400: ERROR_ENVELOPE_REF},
)
@api_view(["POST"])
# Public: the emailed code is the credential this endpoint presents.
@permission_classes([AllowAny])
@throttle_scope("auth")
def verify_email(request):
    # Non-object JSON bodies route to the invalid-link 400, never a 500.
    payload = request.data if isinstance(request.data, dict) else {}
    user = _get_user(payload.get("uid"))
    if user is None or not activate_by_link(user, payload.get("token", "")):
        return Response(
            {"error": "This verification link is invalid or expired."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    return Response({"message": "Email verified. You can now log in."})


# Recovery endpoints send mail, so the tighter 'recovery' scope bounds mail-bomb volume.
@extend_schema(
    request=_EMAIL_REQUEST,
    responses={
        200: _MESSAGE_RESPONSE,
        503: ERROR_ENVELOPE_REF,
    },
)
@api_view(["POST"])
# Public: recovery for a caller who cannot sign in yet.
@permission_classes([AllowAny])
@throttle_scope("recovery")
def resend_verification(request):
    payload = request.data if isinstance(request.data, dict) else {}
    email = payload.get("email", "").strip()
    user = awaiting_verification().filter(email__iexact=email).first()
    if user:
        try:
            _send_verification_email(user)
        except Exception:
            return Response(
                {"error": "Verification email could not be sent. Check SMTP settings."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
    return Response(
        {
            "message": "If an unverified account exists, a verification email has been sent."
        }
    )


@extend_schema(
    request=_EMAIL_REQUEST,
    responses={
        200: _MESSAGE_RESPONSE,
        503: ERROR_ENVELOPE_REF,
    },
)
@api_view(["POST"])
# Public: recovery starts from a caller with no usable credential.
@permission_classes([AllowAny])
@throttle_scope("recovery")
def forgot_username(request):
    payload = request.data if isinstance(request.data, dict) else {}
    email = payload.get("email", "").strip()
    user = User.objects.filter(email__iexact=email).first()
    if user:
        try:
            notifications.send_email(
                "username_reminder",
                {"username": user.username},
                "Your Cartwright username",
                user.email,
            )
        except Exception:
            return Response(
                {"error": "Username email could not be sent. Check SMTP settings."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
    return Response(
        {"message": "If an account exists for this email, the username has been sent."}
    )


@extend_schema(
    request=_EMAIL_REQUEST,
    responses={
        200: _MESSAGE_RESPONSE,
        503: ERROR_ENVELOPE_REF,
    },
)
@api_view(["POST"])
# Public: the reset flow starts from a caller who cannot sign in.
@permission_classes([AllowAny])
@throttle_scope("recovery")
def request_password_reset(request):
    payload = request.data if isinstance(request.data, dict) else {}
    email = payload.get("email", "").strip()
    user = User.objects.filter(email__iexact=email, is_active=True).first()
    if user:
        uid = _encoded_user_id(user)
        token = password_reset_token_generator.make_token(user)
        try:
            notifications.send_email(
                "password_reset",
                {
                    "base_url": f"{settings.FRONTEND_URL}/reset-password",
                    "uid": uid,
                    "token": token,
                },
                "Reset your Cartwright password",
                user.email,
            )
        except Exception:
            return Response(
                {
                    "error": "Password-reset email could not be sent. Check SMTP settings."
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
    return Response(
        {
            "message": "If an active account exists for this email, a password-reset link has been sent."
        }
    )


@extend_schema(
    request=inline_serializer(
        name="ResetPasswordRequest",
        fields={
            "uid": serializers.CharField(),
            "token": serializers.CharField(),
            "password": serializers.CharField(),
        },
    ),
    responses={200: _MESSAGE_RESPONSE, 400: ERROR_ENVELOPE_REF},
)
@api_view(["POST"])
# Public: the single-use reset token is the credential being presented.
@permission_classes([AllowAny])
@throttle_scope("auth")
def reset_password(request):
    payload = request.data if isinstance(request.data, dict) else {}
    user = _get_user(payload.get("uid"))
    token = payload.get("token", "")
    password = payload.get("password", "")
    if (
        user is None
        or not user.is_active
        or not password_reset_token_generator.check_token(user, token)
    ):
        return Response(
            {"error": "This password-reset link is invalid or expired."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        validate_password(password, user)
    except ValidationError as error:
        return Response(
            {"password": list(error.messages)}, status=status.HTTP_400_BAD_REQUEST
        )
    # Credential change and audit row commit together; the one-time token is not stored.
    with transaction.atomic():
        user.set_password(password)
        user.save(update_fields=["password"])
        # Blacklist all sessions in the same transaction so old sessions cannot
        # outlive new credentials.
        blacklist_user_refresh_tokens(user)
        AuditEvent.record(
            AuditEvent.EventType.AUTH_PASSWORD_RESET,
            actor=user,
            detail={"username": user.username},
        )
        # Security alert in the same transaction; log-only on failure so an alert
        # outage cannot undo the reset, and the inbox is omitted deliberately.
        alerts.notify_security_change(
            f"Password reset completed for user {user.username} (id {user.pk})."
        )
    return Response({"message": "Password reset successfully. You can now log in."})


# TOTP enrollment and self-service: routes are gated and 'auth'-throttled;
# secrets leave the server only in the setup response and are never logged.


class CanManageMfa(BasePermission):
    """Staff, plus anyone who still holds a device and so is asked for it.
    Denials raise PermissionDenied so guests get uniform 403, not 401.
    """

    message = "Multi-factor authentication is for staff accounts."

    def has_permission(self, request, view):
        user = request.user
        if may_enroll_mfa(user) or (
            user.is_authenticated and TOTPDevice.active_for(user) is not None
        ):
            return True
        raise PermissionDenied(self.message)


def _body_value(request, key):
    # request.data may be non-dict JSON (a list body has no .get).
    payload = request.data if isinstance(request.data, dict) else {}
    return payload.get(key)


# A staff admin who can reset that account's password could otherwise attach a
# device they control; an authenticated superuser session keeps the normal path.
MFA_SUPERUSER_BOOTSTRAP_REFUSED = (
    "Superuser accounts cannot be enrolled with a password alone."
)


def _authorize_enrollment(request):
    """Shared setup/confirm gate: eligible JWT caller, or username and
    password while no device is active. Returns (user, error_response)."""
    user = request.user
    if not user.is_authenticated:
        payload = request.data if isinstance(request.data, dict) else {}
        # Same backoff gate as LoginView before credential check; blocked
        # attempts are not counted.
        backoff = AccountLoginBackoff()
        username = submitted_username(request.data)
        retry_after = backoff.retry_after(username)
        if retry_after > 0:
            raise Throttled(retry_after)
        user = authenticate(
            request=request,
            username=str(payload.get("username", "") or ""),
            password=str(payload.get("password", "") or ""),
        )
        if user is None:
            backoff.record_failure(username)
            # Uniform rejection: no signal whether username, password, or both
            # were wrong.
            return None, Response(
                {"error": "Invalid credentials."},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        # No backoff reset here: password-only proof must not clear the lockout
        # that also bounds TOTP guessing.
        if TOTPDevice.active_for(user) is not None:
            # Credentials alone must never reach an account with an active device.
            return None, _refusal(mfa_enrollment.ALREADY_ENROLLED)
        if user.is_superuser:
            # Gate before any device row is touched: no secret or pending device
            # for the trust anchor.
            return None, Response(
                {"error": MFA_SUPERUSER_BOOTSTRAP_REFUSED},
                status=status.HTTP_403_FORBIDDEN,
            )
    if not may_enroll_mfa(user):
        return None, Response(
            {"error": CanManageMfa.message},
            status=status.HTTP_403_FORBIDDEN,
        )
    return user, None


def _refusal(message):
    return Response({"error": message}, status=status.HTTP_403_FORBIDDEN)


def _enrollment_refusal(refused):
    # Fixed text per type: nothing read off an exception reaches the client.
    if isinstance(refused, mfa_enrollment.CodeRefused):
        return Response(
            {"code": [MFA_CODE_INVALID]}, status=status.HTTP_400_BAD_REQUEST
        )
    if isinstance(refused, mfa_enrollment.TokenRefused):
        return _refusal(mfa_enrollment.TOKEN_REFUSED)
    return _refusal(mfa_enrollment.ALREADY_ENROLLED)


def _session_generation(request):
    # Set only on tokens issued after this session passed the factor.
    claims = request.auth if request.user.is_authenticated else None
    return claims.get("mfa_generation") if hasattr(claims, "get") else None


def _app_code_refusal(code):
    """A recovery code is not a guess at the app code, so it must not count."""
    if code is None or not RecoveryCode.looks_like(code):
        return None
    return Response({"code": [MFA_APP_CODE_NEEDED]}, status=status.HTTP_400_BAD_REQUEST)


def _keep_signed_in(request, user, replacing=False):
    """Call before the factor changes, and the result on the response after it.

    The change ends every sign-in; this carries the caller's own one over.
    Both calls belong in the transaction that makes the change.
    """
    # A password reset either committed before the checks below or waits for us.
    lock_user(user)
    own_session = request.session.get(SESSION_KEY) == str(user.pk)
    try:
        raw = request.COOKIES.get(settings.JWT_REFRESH_COOKIE_NAME)
        claimed = RefreshToken(raw)[jwt_api_settings.USER_ID_CLAIM] if raw else None
    except (TokenError, KeyError):
        claimed = None
    own_refresh = str(claimed) == str(user.pk)

    def carry(response):
        if own_session:
            request.session[GENERATION_SESSION_KEY] = FactorGeneration.of(user)
        if own_refresh:
            token = MFATokenObtainPairSerializer.get_token(user)
            if replacing:
                # The old device was proven, so the new secret may be re-read
                # even by someone nothing requires to have one.
                token["mfa_generation"] = FactorGeneration.of(user)
            response.data["refresh"] = str(token)
            _set_refresh_cookie(response)
        return response

    return carry


class MFAStatusView(APIView):
    """GET /api/v1/account/mfa/status/ — {enabled} only, never the secret."""

    permission_classes = [CanManageMfa]
    # URLConf wiring guard requires a scope; 'auth' matches sibling MFA endpoints.
    throttle_scope = "auth"

    @extend_schema(responses={200: _ENABLED_RESPONSE, 403: ERROR_ENVELOPE_REF})
    def get(self, request):
        return Response({"enabled": TOTPDevice.active_for(request.user) is not None})


class MFASetupView(APIView):
    """Start enrolling an authenticator. The secret is returned only here.

    Send username, password and the enrollment token an administrator issued,
    or a signed-in session with a current `code` to replace a device.

    Replacing turns the old device off and ends every other sign-in at once. A
    refresh cookie sent with the request is replaced: to get the secret again,
    call token/refresh, then this endpoint without a `code`.
    """

    # Public: unconfirmed device holds no JWT; _authorize_enrollment is the
    # credential gate.
    permission_classes = [AllowAny]
    throttle_scope = "auth"

    @extend_schema(
        request=inline_serializer(
            name="MfaSetupRequest",
            fields={
                "username": serializers.CharField(
                    required=False, help_text="Only when not signed in."
                ),
                "password": serializers.CharField(required=False),
                "enrollment_token": serializers.CharField(
                    required=False, help_text="Required to enroll a first device."
                ),
                "code": serializers.CharField(
                    required=False,
                    help_text="TOTP or recovery code, to replace an enabled device.",
                ),
            },
        ),
        responses={
            200: inline_serializer(
                name="MfaSetupResponse",
                fields={
                    "secret": serializers.CharField(),
                    "otpauth_uri": serializers.CharField(),
                    "qr_data_uri": serializers.CharField(),
                },
            ),
            400: ERROR_ENVELOPE_REF,
            401: ERROR_ENVELOPE_REF,
            403: ERROR_ENVELOPE_REF,
        },
    )
    def post(self, request):
        user, error = _authorize_enrollment(request)
        if error is not None:
            return error
        current = TOTPDevice.objects.filter(user=user).first()
        if (
            current is not None
            and current.enabled
            and current.consume_code(_body_value(request, "code"), allow_recovery=True)
            is None
        ):
            return Response(
                {"code": [MFA_CODE_INVALID]}, status=status.HTTP_400_BAD_REQUEST
            )
        replacing = current is not None and current.enabled
        try:
            with transaction.atomic():
                carry = (
                    _keep_signed_in(request, user, replacing=True)
                    if replacing
                    else None
                )
                device = mfa_enrollment.begin_enrollment(
                    user,
                    current,
                    _body_value(request, "enrollment_token"),
                    _session_generation(request),
                )
                uri = totp.otpauth_uri(device.secret, user.username)
                response = Response(
                    {
                        "secret": device.secret,
                        "otpauth_uri": uri,
                        "qr_data_uri": qr.qr_data_uri(uri),
                    }
                )
                return carry(response) if carry else response
        except mfa_enrollment.Refused as refused:
            return _enrollment_refusal(refused)


class MFAConfirmView(APIView):
    """Finish enrolling with a code from the new device.

    Returns recovery codes, shown only here; each replaces one TOTP code.
    """

    # Public: a pending device cannot hold a JWT yet, so enrollment proof is
    # the credential.
    permission_classes = [AllowAny]
    throttle_scope = "auth"

    @extend_schema(
        request=inline_serializer(
            name="MfaConfirmRequest",
            fields={
                "username": serializers.CharField(
                    required=False, help_text="Only when not signed in."
                ),
                "password": serializers.CharField(required=False),
                "enrollment_token": serializers.CharField(
                    required=False, help_text="Required when not signed in."
                ),
                "code": serializers.CharField(),
            },
        ),
        responses={
            200: inline_serializer(
                name="MfaConfirmResponse",
                fields={
                    "enabled": serializers.BooleanField(),
                    "recovery_codes": serializers.ListField(
                        child=serializers.CharField()
                    ),
                },
            ),
            400: ERROR_ENVELOPE_REF,
            401: ERROR_ENVELOPE_REF,
            403: ERROR_ENVELOPE_REF,
        },
    )
    def post(self, request):
        user, error = _authorize_enrollment(request)
        if error is not None:
            return error
        token_required = not request.user.is_authenticated
        token = _body_value(request, "enrollment_token")
        # Checked before the code, so a caller without it cannot spend attempts.
        if token_required and not MFAEnrollmentToken.is_live(user, token):
            return _refusal(mfa_enrollment.TOKEN_REFUSED)
        device = TOTPDevice.objects.filter(
            user=user, enabled=False, confirmed_at__isnull=True
        ).first()
        if device is None:
            return Response(
                {"code": ["No pending MFA enrollment. Request a setup first."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        code = _body_value(request, "code")
        if refusal := _app_code_refusal(code):
            return refusal
        if device.consume_code(code) is None:
            return Response(
                {"code": [MFA_CODE_INVALID]}, status=status.HTTP_400_BAD_REQUEST
            )
        try:
            # One transaction: a reset cannot slip between the change and the
            # reissued sign-in, and be outlived by it.
            with transaction.atomic():
                carry = _keep_signed_in(request, user)
                codes = mfa_enrollment.finish_enrollment(
                    user, device, token, token_required
                )
                return carry(Response({"enabled": True, "recovery_codes": codes}))
        except mfa_enrollment.Refused as refused:
            return _enrollment_refusal(refused)


class MFADisableView(APIView):
    """POST /api/v1/account/mfa/disable/ {code} — turn MFA off.

    Disabling requires a valid code from the enabled device, so a stolen session
    or password alone cannot strip the factor. The row survives (enrollment
    history) but the secret is dead for verification; re-enrollment mints a new one.

    Other sign-ins end. A refresh cookie sent with this request is replaced:
    call token/refresh, then mfa/setup to enroll again. A Bearer-only client
    cannot, so it needs an enrollment token from an administrator.
    """

    permission_classes = [CanManageMfa]
    throttle_scope = "auth"

    @extend_schema(
        request=inline_serializer(
            name="MfaCodeRequest",
            fields={"code": serializers.CharField()},
        ),
        responses={
            200: _ENABLED_RESPONSE,
            400: ERROR_ENVELOPE_REF,
            403: ERROR_ENVELOPE_REF,
        },
    )
    def post(self, request):
        device = TOTPDevice.objects.filter(
            user=request.user, enabled=True, confirmed_at__isnull=False
        ).first()
        if device is None:
            return Response(
                {"code": ["Multi-factor authentication is not enabled."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        code = _body_value(request, "code")
        if refusal := _app_code_refusal(code):
            return refusal
        if device.consume_code(code) is None:
            return Response(
                {"code": [MFA_CODE_INVALID]}, status=status.HTTP_400_BAD_REQUEST
            )
        try:
            with transaction.atomic():
                carry = _keep_signed_in(request, request.user)
                mfa_enrollment.disable_device(request.user, device)
                return carry(Response({"enabled": False}))
        except mfa_enrollment.Refused as refused:
            return _enrollment_refusal(refused)


class MFARecoveryCodesView(APIView):
    """Replace your recovery codes; the old ones stop working.

    Needs a current TOTP code. The new codes are returned only here.
    """

    permission_classes = [CanManageMfa]
    throttle_scope = "auth"

    @extend_schema(
        request=inline_serializer(
            name="MfaRecoveryCodesRequest",
            fields={"code": serializers.CharField()},
        ),
        responses={
            200: inline_serializer(
                name="MfaRecoveryCodesResponse",
                fields={
                    "recovery_codes": serializers.ListField(
                        child=serializers.CharField()
                    )
                },
            ),
            400: ERROR_ENVELOPE_REF,
            403: ERROR_ENVELOPE_REF,
        },
    )
    def post(self, request):
        device = TOTPDevice.active_for(request.user)
        if device is None:
            return Response(
                {"code": ["Multi-factor authentication is not enabled."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        code = _body_value(request, "code")
        if refusal := _app_code_refusal(code):
            return refusal
        if device.consume_code(code) is None:
            return Response(
                {"code": [MFA_CODE_INVALID]}, status=status.HTTP_400_BAD_REQUEST
            )
        try:
            codes = mfa_enrollment.regenerate_recovery_codes(request.user, device)
        except mfa_enrollment.Refused as refused:
            return _enrollment_refusal(refused)
        return Response({"recovery_codes": codes})


class MFATrustDeviceView(APIView):
    """POST /api/v1/account/mfa/trust/ {code} — trust THIS device for N days.

    SPEC-20-8: the opt-in half of "trust this device for 30 days". It is
    never reached implicitly — the enrolled user asks for it, from a
    session that already holds a JWT (which itself required the factor), and
    this call re-proves the factor with a FRESH code. That second proof is
    deliberate: a stolen session must not be able to convert itself into
    thirty days of challenge-free logins, and the fresh code goes through
    the same ``TOTPDevice.consume_code`` as every other code, so
    granting trust spends a one-time code exactly once.

    Gated and throttled exactly like its siblings (CanManageMfa, 'auth'),
    and it can only ever write to the caller's own device row.
    """

    permission_classes = [CanManageMfa]
    throttle_scope = "auth"

    @extend_schema(
        request=inline_serializer(
            name="MfaTrustRequest",
            fields={"code": serializers.CharField()},
        ),
        responses={
            200: inline_serializer(
                name="MfaTrustResponse",
                fields={
                    "trusted": serializers.BooleanField(),
                    "trusted_until": serializers.DateTimeField(),
                    "trust_days": serializers.IntegerField(),
                },
            ),
            400: ERROR_ENVELOPE_REF,
            403: ERROR_ENVELOPE_REF,
        },
    )
    def post(self, request):
        generation = FactorGeneration.of(request.user)
        device = TOTPDevice.active_for(request.user)
        if device is None:
            return Response(
                {"code": ["Multi-factor authentication is not enabled."]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        code = _body_value(request, "code")
        if refusal := _app_code_refusal(code):
            return refusal
        if device.consume_code(code) is None:
            return Response(
                {"code": [MFA_CODE_INVALID]}, status=status.HTTP_400_BAD_REQUEST
            )
        try:
            with transaction.atomic():
                _, live = mfa_enrollment.lock_live_device(request.user, device)
                deadline = mfa_trust.grant_trust(live)
        except mfa_enrollment.Refused as refused:
            return _enrollment_refusal(refused)
        response = Response(
            {
                "trusted": True,
                "trusted_until": deadline,
                "trust_days": settings.MFA_TRUST_DAYS,
            }
        )
        return mfa_trust.bind_trust_cookie(response, request.user, live, generation)
