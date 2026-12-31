"""``admin/keys/``: staff API keys over the API, for a signed-in person only.

A key is refused here like anywhere else that declares no scope, so it can never
make or revoke keys. Creating one never takes an Idempotency-Key: a remembered
answer would keep the secret.
"""

from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_variables
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers, status
from rest_framework.permissions import IsAdminUser
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.authentication import JWTAuthentication

from accounts import api_docs
from accounts.api_keys import (
    DEFAULT_LIFETIME_DAYS,
    MAX_LIFETIME_DAYS,
    KeyRefused,
    create_key_with_code,
    revoke_key,
    visible_keys,
)
from accounts.models import ApiKey
from common.errors import error_response
from common.roles import KEY_SCOPE_NOTES, KEY_SCOPES
from config.openapi import ERROR_ENVELOPE_REF


class ApiKeySerializer(serializers.ModelSerializer):
    owner = serializers.CharField(source="user.username", read_only=True)
    # Blank on a key from 1.0.0.
    mode = serializers.ChoiceField(
        choices=ApiKey.Mode.choices, allow_blank=True, read_only=True
    )
    scopes = serializers.SerializerMethodField()

    class Meta:
        model = ApiKey
        fields = [
            "id",
            "name",
            "prefix",
            "owner",
            "mode",
            "scopes",
            "refund_limit",
            "refund_daily_limit",
            "refund_currency",
            "created_at",
            "expires_at",
            "last_used_at",
            "revoked_at",
        ]
        read_only_fields = fields

    def get_scopes(self, key) -> list[str]:
        return sorted(key.granted_scopes)


class ApiKeyCreateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=60)
    days = serializers.IntegerField(
        min_value=1, max_value=MAX_LIFETIME_DAYS, default=DEFAULT_LIFETIME_DAYS
    )
    scopes = serializers.ListField(
        child=serializers.CharField(),
        allow_empty=False,
        max_length=len(KEY_SCOPES),
        help_text="Any of: "
        + ", ".join(sorted(KEY_SCOPES))
        + ". "
        + " ".join(f"{scope} {note}." for scope, note in KEY_SCOPE_NOTES.items()),
    )
    refund_limit = serializers.DecimalField(
        max_digits=10, decimal_places=2, allow_null=True, default=None
    )
    refund_daily_limit = serializers.DecimalField(
        max_digits=10,
        decimal_places=2,
        allow_null=True,
        default=None,
        help_text="Per 24 hours. Both limits are required with refunds.create.",
    )
    # Room for a recovery code, so that it is refused by name, not by length.
    code = serializers.CharField(
        max_length=32, help_text="A fresh code from your authenticator app."
    )


_CREATED = inline_serializer(
    name="ApiKeyCreated",
    fields={
        "key": serializers.CharField(help_text="Shown once and never again."),
        "api_key": ApiKeySerializer(),
    },
)


class _StaffKeyView(APIView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAdminUser]
    throttle_scope = "auth"


@method_decorator(never_cache, name="dispatch")
class ApiKeyListView(_StaffKeyView):
    @api_docs.api_key_list
    @extend_schema(
        responses={
            200: ApiKeySerializer(many=True),
            401: ERROR_ENVELOPE_REF,
            403: ERROR_ENVELOPE_REF,
        }
    )
    def get(self, request):
        return Response(ApiKeySerializer(visible_keys(request.user), many=True).data)

    @api_docs.api_key_create
    @extend_schema(
        request=ApiKeyCreateSerializer,
        responses={
            201: _CREATED,
            400: ERROR_ENVELOPE_REF,
            401: ERROR_ENVELOPE_REF,
            403: ERROR_ENVELOPE_REF,
        },
    )
    @method_decorator(sensitive_variables("fields", "secret"))
    def post(self, request):
        body = ApiKeyCreateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        fields = body.validated_data
        try:
            key, secret = create_key_with_code(request.user, **fields)
        except KeyRefused as refused:
            if refused.code:
                return error_response(
                    refused.code, refused.message, status.HTTP_400_BAD_REQUEST
                )
            return Response(
                {"error": refused.message}, status=status.HTTP_400_BAD_REQUEST
            )
        return Response(
            {"key": secret, "api_key": ApiKeySerializer(key).data},
            status=status.HTTP_201_CREATED,
        )


@method_decorator(never_cache, name="dispatch")
class ApiKeyRevokeView(_StaffKeyView):
    @api_docs.api_key_revoke
    @extend_schema(
        request=None,
        responses={
            200: ApiKeySerializer,
            401: ERROR_ENVELOPE_REF,
            403: ERROR_ENVELOPE_REF,
            404: ERROR_ENVELOPE_REF,
        },
    )
    def post(self, request, pk):
        key = get_object_or_404(visible_keys(request.user), pk=pk)
        revoke_key(key, request.user)
        key.refresh_from_db()
        return Response(ApiKeySerializer(key).data)
