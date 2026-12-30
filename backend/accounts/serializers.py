from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer

from products.serializers import ProductSerializer

from . import mfa_trust
from .mfa_messages import MFA_SIGN_IN_CODE_INVALID, MFA_SIGN_IN_CODE_REQUIRED
from .mfa_policy import factor_applies, sign_in_factor
from .models import (
    MFA_ENROLLMENT_REQUIRED,
    Address,
    FactorGeneration,
    PendingEmailVerification,
    WishlistItem,
)

# Raised only by the storefront serializer, so it lives beside its single raiser.
MFA_STAFF_LOGIN_REQUIRED = (
    "This account signs in with multi-factor authentication. Use the staff "
    "sign-in page, which asks for the code."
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

        with transaction.atomic():
            user = User.objects.create_user(
                username=validated_data["username"],
                email=validated_data["email"],
                password=validated_data["password"],
                is_active=False,
            )
            PendingEmailVerification.objects.create(user=user)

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

    Users :func:`common.permissions.requires_mfa` names must send a valid
    ``totp`` code in the login body; everyone else is unaffected. The check runs
    after the password is accepted, so a failure is audited as
    AUTH_LOGIN_FAILED and mints no tokens. A required user with no confirmed
    device is blocked, with the enrollment path in the message. A trusted device
    (:func:`accounts.mfa_trust.is_trusted_device`) skips the challenge.
    """

    # Optional at the field level so non-privileged logins stay byte-compatible;
    # enforcement adds the requirement in validate().
    totp = serializers.CharField(required=False)

    @classmethod
    def get_token(cls, user):
        # Only reaches a caller whose validate() below accepted the factor.
        token = super().get_token(user)
        # Read first, so a factor turned off meanwhile leaves the number stale.
        generation = FactorGeneration.of(user)
        if factor_applies(user):
            token["mfa_generation"] = generation
        return token

    def validate(self, attrs):
        data = super().validate(attrs)
        code_required, device = sign_in_factor(self.user)
        if code_required:
            if device is None:
                raise serializers.ValidationError({"totp": [MFA_ENROLLMENT_REQUIRED]})
            if not mfa_trust.is_trusted_device(
                self.context["request"], self.user, device
            ):
                code = attrs.get("totp")
                if not code:
                    raise serializers.ValidationError(
                        {"totp": [MFA_SIGN_IN_CODE_REQUIRED]}
                    )
                if device.consume_code(code, allow_recovery=True) is None:
                    raise serializers.ValidationError(
                        {"totp": [MFA_SIGN_IN_CODE_INVALID]}
                    )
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
        code_required, _ = sign_in_factor(self.user)
        if code_required:
            raise PermissionDenied(MFA_STAFF_LOGIN_REQUIRED)
        return data
