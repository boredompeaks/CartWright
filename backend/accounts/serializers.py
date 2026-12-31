from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer

from common.error_codes import ErrorCode
from products.serializers import ProductSerializer

from . import mfa_trust
from .mfa_messages import (
    MFA_ENROLLMENT_REQUIRED,
    MFA_RESET_REQUIRED,
    MFA_SIGN_IN_CODE_INVALID,
    MFA_SIGN_IN_CODE_REQUIRED,
)
from .mfa_policy import factor_applies, no_device_message, sign_in_factor
from .models import (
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
    """Staff sign-in. With two-factor on or required, send `totp`, an
    authenticator or recovery code, unless the device is trusted."""

    # The TOTP check runs after the password, so a failure is audited and mints no
    # tokens. A required role with no confirmed device is blocked.

    # Optional at the field level so non-privileged logins stay byte-compatible;
    # enforcement adds the requirement in validate().
    totp = serializers.CharField(
        required=False,
        help_text="Authenticator or recovery code; each works once. After 5 wrong "
        "codes in a row, every code is refused for 15 minutes.",
    )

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
                message = no_device_message(self.user)
                raise serializers.ValidationError(
                    {"totp": [message]},
                    code=ErrorCode.MFA_REQUIRED
                    if message == MFA_ENROLLMENT_REQUIRED
                    else "invalid",
                )
            if not mfa_trust.is_trusted_device(
                self.context["request"], self.user, device
            ):
                code = attrs.get("totp")
                if not code:
                    raise serializers.ValidationError(
                        {"totp": [MFA_SIGN_IN_CODE_REQUIRED]},
                        code=ErrorCode.MFA_REQUIRED,
                    )
                if device.consume_code(code, allow_recovery=True) is None:
                    raise serializers.ValidationError(
                        {"totp": [MFA_SIGN_IN_CODE_INVALID]},
                        code=ErrorCode.MFA_CODE_INVALID,
                    )
        return data


class AddressSerializer(serializers.ModelSerializer):
    """A saved delivery address."""

    # `user` is deliberately absent (the owner comes from the request); max_length
    # keeps absurd values a 400 instead of a truncated column.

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
    """A saved product."""

    product = ProductSerializer(read_only=True)

    class Meta:
        model = WishlistItem
        fields = ["id", "product", "added_at"]
        read_only_fields = ["id", "product", "added_at"]


class WishlistAddSerializer(serializers.Serializer):
    """The product to save."""

    product_id = serializers.IntegerField()


class StorefrontTokenObtainPairSerializer(TokenObtainPairSerializer):
    """Shopper sign-in."""

    # No totp field, so an account that owes a code is refused here rather than
    # let in without it. The refusal reveals nothing a correct password has not.

    def validate(self, attrs):
        data = super().validate(attrs)
        code_required, device = sign_in_factor(self.user)
        if code_required:
            # The staff page cannot help someone only a reset can.
            if device is None and no_device_message(self.user) == MFA_RESET_REQUIRED:
                raise PermissionDenied(MFA_RESET_REQUIRED)
            raise PermissionDenied(
                MFA_STAFF_LOGIN_REQUIRED, code=ErrorCode.MFA_REQUIRED
            )
        return data
