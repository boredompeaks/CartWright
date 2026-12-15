from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer

from common import totp
from common.permissions import requires_mfa
from products.serializers import ProductSerializer

from . import mfa_trust
from .models import (
    MFA_CODE_INVALID,
    MFA_CODE_REQUIRED,
    MFA_ENROLLMENT_REQUIRED,
    Address,
    TOTPDevice,
    WishlistItem,
)

# Raised only by the storefront serializer, so it lives beside its single raiser.
MFA_STAFF_LOGIN_REQUIRED = (
    "This is a staff account. Staff sign in on the staff sign-in page, "
    "where multi-factor authentication is part of the login."
)


class RegisterSerializer(serializers.ModelSerializer):
    # Strength lives in AUTH_PASSWORD_VALIDATORS via validate_password (below) —
    # the same policy the reset path enforces, instead of a bare min_length.
    password = serializers.CharField(write_only=True)

    class Meta:
        model = User
        fields = [
            "username",
            "email",
            "password",
        ]

    def create(self, validated_data):

        user = User.objects.create_user(
            username=validated_data["username"],
            email=validated_data["email"],
            password=validated_data["password"],
            is_active=False,
        )

        return user

    def validate_username(self, value):
        if User.objects.filter(username__iexact=value).exists():
            raise serializers.ValidationError("This username is already taken.")
        return value

    def validate_email(self, value):
        if not value:
            raise serializers.ValidationError("Email is required.")
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError(
                "An account already uses this email address."
            )
        return value

    def validate(self, attrs):
        password = attrs.get("password")
        if password:
            # Same validate_password policy as reset. The account does not exist
            # yet, so build a transient user from the submitted attributes for
            # UserAttributeSimilarityValidator; errors go under `password`.
            candidate = User(
                username=attrs.get("username", ""), email=attrs.get("email", "")
            )
            try:
                validate_password(password, user=candidate)
            except ValidationError as error:
                raise serializers.ValidationError(
                    {"password": list(error.messages)}
                ) from error
        return attrs


class MFATokenObtainPairSerializer(TokenObtainPairSerializer):
    """Login serializer with mandatory TOTP for the MFA population (SPEC-17-05).

    BACKEND_REQUESTS.md defines no MFA contract, so the simpler
    single-request shape is used and declared: the population
    :func:`common.permissions.requires_mfa` names (PRISTINE-13b: superusers,
    ``staff.manage`` holders, and every role holding a capability that moves
    money, reaches customer PII or changes stock) must include a valid
    ``totp`` code in the login body; everyone else is untouched. Failures
    raise after ``super().validate()`` has accepted the password, so
    LoginView's existing rejection path audits them as AUTH_LOGIN_FAILED and
    no tokens are ever minted without the second factor. Rollout: a required
    user with no confirmed device is blocked at login (mandatory means
    mandatory) with the enrollment path named in the message.

    SPEC-20-8: the ONLY change to the rule above is the guard around it —
    a device the user explicitly trusted, whose TTL has not lapsed, and that
    this very request is coming from, skips the challenge. Everything inside
    that guard (require a code, verify, consume the replay counter) is
    byte-for-byte the pre-SPEC-20-8 code path, so an untrusted device cannot
    be made to skip a code, and trust can never make a code replayable.
    """

    # Optional at the field level so non-privileged logins stay byte-compatible;
    # enforcement adds the requirement in validate().
    totp = serializers.CharField(required=False)

    def validate(self, attrs):
        data = super().validate(attrs)
        if requires_mfa(self.user):
            device = TOTPDevice.active_for(self.user)
            if device is None:
                raise serializers.ValidationError({"totp": [MFA_ENROLLMENT_REQUIRED]})
            if not mfa_trust.is_trusted_device(
                self.context["request"], self.user, device
            ):
                code = attrs.get("totp")
                if not code:
                    raise serializers.ValidationError({"totp": [MFA_CODE_REQUIRED]})
                counter = totp.verify_code(
                    device.secret,
                    code,
                    at_time=totp.now(),
                    last_used_counter=device.last_used_counter,
                )
                if counter is None or not device.advance_watermark(counter):
                    raise serializers.ValidationError({"totp": [MFA_CODE_INVALID]})
        return data


class AddressSerializer(serializers.ModelSerializer):
    """Saved address, explicit fields and explicit caps.

    ``user`` is deliberately absent: the owner comes from the request, never from
    the body, and the declared ``max_length`` values keep absurd values a 400
    instead of a truncated column.
    """

    label = serializers.CharField(max_length=40, required=False, allow_blank=True)
    line1 = serializers.CharField(max_length=255)
    line2 = serializers.CharField(max_length=255, required=False, allow_blank=True)
    city = serializers.CharField(max_length=100)
    state = serializers.CharField(max_length=100, required=False, allow_blank=True)
    postal_code = serializers.CharField(max_length=20)
    country = serializers.CharField(max_length=100)
    phone = serializers.CharField(max_length=32, required=False, allow_blank=True)

    class Meta:
        model = Address
        fields = [
            "id",
            "label",
            "line1",
            "line2",
            "city",
            "state",
            "postal_code",
            "country",
            "phone",
            "is_default",
        ]
        read_only_fields = ["id"]


class WishlistItemSerializer(serializers.ModelSerializer):
    """A wishlist entry with the product in the catalogue's own shape."""

    product = ProductSerializer(read_only=True)

    class Meta:
        model = WishlistItem
        fields = ["id", "product", "added_at"]
        read_only_fields = ["id", "product", "added_at"]


class WishlistAddSerializer(serializers.Serializer):
    """Add body: ``product_id`` only; the owner never comes from the client."""

    product_id = serializers.IntegerField()


class StorefrontTokenObtainPairSerializer(TokenObtainPairSerializer):
    """Customer storefront login — no ``totp`` field at all.

    The storefront has no TOTP: R-17.9 binds the accounts that need the
    second factor, so a customer was being shown, and could post, an
    authentication-code field that no server check ever read. This door
    declares the parent's explicit ``username``/``password`` and nothing
    more, which makes ``totp`` a non-field in both directions: the storefront
    form cannot render it, and a body that includes it is ignored rather than
    half-honoured.

    An account :func:`common.permissions.requires_mfa` covers is REFUSED
    here instead of being authenticated. This serializer has no factor to
    demand, so letting one through would turn the customer door into a way
    around the very rule that made it necessary — the caller is pointed at
    the door that does enforce R-17.9. PRISTINE-13b: the refusal asks the
    same predicate the enforcing doors ask, so finance, support, inventory
    and marketing cannot slip through the shop door either. The answer
    reveals nothing the caller has not already proven with a correct
    password.
    """

    def validate(self, attrs):
        data = super().validate(attrs)
        if requires_mfa(self.user):
            raise PermissionDenied(MFA_STAFF_LOGIN_REQUIRED)
        return data
