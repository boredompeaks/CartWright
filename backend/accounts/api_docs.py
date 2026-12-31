"""Published text for the account and sign-in operations."""

from drf_spectacular.utils import inline_serializer
from rest_framework import serializers

from config.api_docs import operation
from config.api_tags import ADMIN_SIGN_IN, STORE_ACCOUNT, STORE_CATALOGUE
from config.openapi import ERROR_ENVELOPE_REF

_ACCESS = {"access": "eyJhbGciOiJIUzI1NiJ9.example.access-token", "cart_id": 41}
_ADDRESS = {
    "label": "Home",
    "line1": "12 Example Street",
    "city": "Bengaluru",
    "state": "Karnataka",
    "postal_code": "560001",
    "country": "India",
    "phone": "9000000000",
    "is_default": True,
}
_SIGNED_IN = inline_serializer(
    name="SignInResponse",
    fields={
        "access": serializers.CharField(),
        "cart_id": serializers.IntegerField(required=False),
    },
)
_SIGN_IN_BUSY = "The account is busy. Retry after `Retry-After`."
_EMAIL = {"email": "asha@example.com"}
_CODE = {"code": "123456"}
_THROTTLED = "Too many attempts. Wait for the `Retry-After` time."
_MAIL_DOWN = "The email could not be sent. Try again later."
_SIGNED_OUT = "Send a valid access token."
_NOT_STAFF = "Send a token for staff, or for an account with two-factor on."
_FIRST_DEVICE = {
    "username": "staff_example",
    "password": "correct-horse-battery-example",
    "enrollment_token": "example-enrollment-token",
}
_RECOVERY_CODES = ["0a1b2-c3d4e-5f607-18293", "4a5b6-c7d8e-9f001-12233"]

register = operation(
    STORE_ACCOUNT,
    "Create a shopper account",
    "Registers a new shopper; anyone may call it. The account cannot sign in "
    "until the emailed verification link is used.",
    sends={
        "username": "asha_example",
        "email": "asha@example.com",
        "password": "correct-horse-battery-example",
    },
    errors={
        400: "Fix the fields listed in `details`.",
        403: "Send a fresh `challenge` signed by your store's front end.",
        503: "The account exists but the email failed. Call resend-verification.",
    },
)
verify_email = operation(
    STORE_ACCOUNT,
    "Verify an email address",
    "Activates an account using the `uid` and `token` from the emailed link. "
    "Anyone holding the link may call it.",
    sends={"uid": "MTI", "token": "example-verification-token"},
    errors={400: "The link is invalid or expired. Ask for a new one."},
)
resend_verification = operation(
    STORE_ACCOUNT,
    "Resend the verification email",
    "Sends a new verification link; anyone may call it. It answers 200 even "
    "when no unverified account has that address.",
    sends=_EMAIL,
    errors={503: _MAIL_DOWN},
)
forgot_username = operation(
    STORE_ACCOUNT,
    "Email a forgotten username",
    "Emails the username for an address; anyone may call it. It answers 200 "
    "even when no account has that address.",
    sends=_EMAIL,
    errors={503: _MAIL_DOWN},
)
request_password_reset = operation(
    STORE_ACCOUNT,
    "Request a password reset",
    "Emails a reset link; anyone may call it. It answers 200 even when no "
    "active account has that address.",
    sends=_EMAIL,
    errors={503: _MAIL_DOWN},
)
reset_password = operation(
    STORE_ACCOUNT,
    "Set a new password",
    "Completes a reset with the `uid` and `token` from the email. Success ends "
    "refresh tokens, admin sessions, API keys and any unused enrollment token; "
    "access tokens already issued work until they expire.",
    sends={
        "uid": "MTI",
        "token": "example-reset-token",
        "password": "correct-horse-battery-example",
    },
    errors={400: "The link expired, or the password is too weak (see `details`)."},
)
username_available = operation(
    STORE_ACCOUNT,
    "Check a username",
    "Says whether a username is free. It needs a single-use `challenge` token "
    "signed by your store's front end; this API does not issue one. Without a "
    "valid token the call is refused.",
    errors={403: "Get a new challenge token; each one works once."},
)
storefront_login = operation(
    STORE_ACCOUNT,
    "Sign in a shopper",
    "Returns an access token and sets the refresh token as an HttpOnly cookie. "
    "Accounts that have two-factor on, or whose role requires it, are refused "
    "and must use `account/login/`.",
    sends={"username": "asha_example", "password": "correct-horse-battery-example"},
    returns=_ACCESS,
    responses={
        200: _SIGNED_IN,
        401: ERROR_ENVELOPE_REF,
        403: ERROR_ENVELOPE_REF,
        409: ERROR_ENVELOPE_REF,
    },
    errors={409: _SIGN_IN_BUSY},
)
login = operation(
    ADMIN_SIGN_IN,
    "Sign in a staff member",
    "Returns an access token and sets the refresh token as an HttpOnly cookie. "
    "With two-factor on or required, also send an authenticator or recovery code "
    "as `totp`, unless this device is trusted. For a first device, get a token "
    "from an administrator, then call `account/mfa/setup/`; superusers enroll "
    "on the server.",
    sends={
        "username": "staff_example",
        "password": "correct-horse-battery-example",
        "totp": "123456",
    },
    returns=_ACCESS,
    responses={
        200: _SIGNED_IN,
        401: ERROR_ENVELOPE_REF,
        409: ERROR_ENVELOPE_REF,
    },
    errors={409: _SIGN_IN_BUSY},
)
refresh = operation(
    STORE_ACCOUNT,
    "Refresh the access token",
    "Uses the refresh cookie to return a new access token, for shoppers and "
    "staff. The refresh token rotates each time, so keep the new cookie.",
    sends={},
    # A cookie carries the token for browsers, so neither body has to.
    request=inline_serializer(
        name="TokenRefreshRequest",
        fields={"refresh": serializers.CharField(required=False)},
    ),
    responses={
        200: inline_serializer(
            name="TokenRefreshResponse",
            fields={
                "access": serializers.CharField(),
                "refresh": serializers.CharField(required=False),
            },
        ),
        401: ERROR_ENVELOPE_REF,
        403: ERROR_ENVELOPE_REF,
    },
)
logout = operation(
    STORE_ACCOUNT,
    "Sign out",
    "Revokes the refresh token and clears its cookie. You need a valid access "
    "token; clients without cookies send `refresh` in the body.",
    sends={"refresh": "eyJhbGciOiJIUzI1NiJ9.example.refresh-token"},
    errors={400: "The refresh token is missing or already invalid.", 401: _SIGNED_OUT},
)
erase = operation(
    STORE_ACCOUNT,
    "Delete my account",
    "Permanently erases the signed-in shopper's account. This cannot be undone, "
    "so confirm with the shopper first.",
    sends={"reason": "No longer needed"},
    errors={
        400: "Remove names or contact details from `reason`.",
        401: _SIGNED_OUT,
        409: "The account is already erased.",
    },
)
export = operation(
    STORE_ACCOUNT,
    "Export my data",
    "Returns the signed-in shopper's profile, addresses and orders. It only "
    "ever covers the caller's own data.",
    errors={401: _SIGNED_OUT},
)
address_list = operation(
    STORE_ACCOUNT,
    "List saved addresses",
    "Returns the signed-in shopper's addresses, default first.",
)
address_create = operation(
    STORE_ACCOUNT,
    "Add an address",
    "Saves an address for the signed-in shopper. Marking it default unsets the "
    "previous default.",
    sends=_ADDRESS,
)
address_retrieve = operation(
    STORE_ACCOUNT,
    "Get an address",
    "Returns one of the signed-in shopper's addresses. Another shopper's "
    "address answers 404.",
)
address_update = operation(
    STORE_ACCOUNT,
    "Replace an address",
    "Overwrites one of the signed-in shopper's addresses. Marking it default "
    "unsets the previous default.",
    sends=_ADDRESS,
)
address_partial_update = operation(
    STORE_ACCOUNT,
    "Edit an address",
    "Changes only the fields you send on one of the signed-in shopper's addresses.",
    sends={"is_default": True},
)
address_destroy = operation(
    STORE_ACCOUNT,
    "Delete an address",
    "Removes one of the signed-in shopper's addresses.",
)
wishlist_list = operation(
    STORE_CATALOGUE,
    "List my wishlist",
    "Returns the signed-in shopper's wishlist, paginated. Products no longer "
    "on sale are left out but not deleted.",
)
wishlist_create = operation(
    STORE_CATALOGUE,
    "Add to wishlist",
    "Saves a product for the signed-in shopper. Adding one that is already "
    "saved succeeds and returns the existing entry.",
    sends={"product_id": 7},
)
wishlist_destroy = operation(
    STORE_CATALOGUE,
    "Remove from wishlist",
    "Removes one of the signed-in shopper's wishlist entries, by entry `id`, "
    "not product id.",
)
_API_KEY = {
    "id": 3,
    "name": "Stock sync",
    "prefix": "cw_test_EXAMPLE1",
    "owner": "staff_example",
    "mode": "test",
    "scopes": ["orders.read", "refunds.create"],
    "refund_limit": "500.00",
    "refund_daily_limit": "2000.00",
    "refund_currency": "INR",
    "created_at": "2026-01-15T10:30:00Z",
    "expires_at": "2026-04-15T10:30:00Z",
    "last_used_at": None,
    "revoked_at": None,
}
_STAFF_TOKEN = "Send a staff access token. API keys are refused here."
_STAFF_ONLY = "Only staff can manage API keys."

api_key_list = operation(
    ADMIN_SIGN_IN,
    "List API keys",
    "Returns your keys, or everyone's with `staff.manage`, never their secrets. "
    "Sign in yourself; a key cannot list keys.",
    returns=_API_KEY,
    errors={401: _STAFF_TOKEN, 403: _STAFF_ONLY},
)
api_key_create = operation(
    ADMIN_SIGN_IN,
    "Create an API key",
    "Creates a key for yourself with scopes your roles allow, using a fresh "
    "authenticator `code`; a key cannot create keys. The secret is shown only "
    "once; if you lose the response, revoke that key and create another.",
    sends={
        "name": "Stock sync",
        "days": 90,
        "scopes": ["orders.read", "refunds.create"],
        "refund_limit": "500.00",
        "refund_daily_limit": "2000.00",
        "code": "123456",
    },
    returns={"key": "cw_test_EXAMPLE1-secret-shown-once", "api_key": _API_KEY},
    status=201,
    errors={
        400: "Fix what `error` or `details` names. Two-factor must be on, and "
        "each code works once.",
        401: _STAFF_TOKEN,
        403: _STAFF_ONLY,
    },
)
api_key_revoke = operation(
    ADMIN_SIGN_IN,
    "Revoke an API key",
    "Turns a key off at once and for good; repeating it is harmless. You can "
    "revoke your own keys, or anyone's with `staff.manage`.",
    returns={**_API_KEY, "revoked_at": "2026-02-01T09:00:00Z"},
    errors={401: _STAFF_TOKEN, 403: _STAFF_ONLY, 404: "No such key you can see."},
)
mfa_status = operation(
    ADMIN_SIGN_IN,
    "Check two-factor status",
    "Says whether two-factor authentication is on for the signed-in staff member, "
    "and whether a device replacement is still unfinished.",
    errors={403: _NOT_STAFF},
)
mfa_setup = operation(
    ADMIN_SIGN_IN,
    "Start two-factor setup",
    "Returns a new authenticator secret. A first device needs `username`, "
    "`password` and the administrator's `enrollment_token`; to replace one, sign "
    "in and send a current or recovery `code`. Replacing turns off the old device "
    "and your API keys at once. Other sign-ins cannot refresh, and new ones wait "
    "for confirm; issued access tokens work until expiry (15 minutes by default).",
    sends=_FIRST_DEVICE,
    errors={
        400: "Send a current or recovery `code` to replace the active device.",
        401: "Check the username and password, or the access token.",
        403: "See `error`. For a refused enrollment token, a client with a "
        "refresh cookie calls `token/refresh/` first and retries. Still refused: "
        "ask for a new token.",
    },
)
mfa_confirm = operation(
    ADMIN_SIGN_IN,
    "Confirm two-factor setup",
    "Turns two-factor on with a `code` from the new authenticator; send setup's "
    "credentials, or be signed in. No access token comes back: if signed out, "
    "sign in at `account/login/` with the next code. Other sign-ins can no longer "
    "refresh; issued access tokens work until expiry (15 minutes by default). "
    "After a 409, retry with a new code.",
    sends={**_FIRST_DEVICE, "code": "123456"},
    returns={"enabled": True, "recovery_codes": _RECOVERY_CODES},
    errors={
        400: "The code is wrong or already used, or no setup is pending.",
        401: "Check the username and password, or the access token.",
        403: "See `error`; it says what to do next.",
    },
)
mfa_recovery_codes = operation(
    ADMIN_SIGN_IN,
    "Replace recovery codes",
    "Returns new recovery codes, shown only once; the old ones stop working. "
    "Send a current `code` from the authenticator app, not a recovery code. "
    "After a 409, wait for a new code and retry.",
    sends=_CODE,
    returns={"recovery_codes": _RECOVERY_CODES},
    errors={400: "The code is wrong, or two-factor is off.", 403: _NOT_STAFF},
)
mfa_disable = operation(
    ADMIN_SIGN_IN,
    "Turn off two-factor",
    "Turns two-factor off with a current app `code`, ending your API keys at once. "
    "Other sign-ins cannot refresh; issued access tokens last until expiry (15 "
    "minutes by default). If your role requires it, `token/refresh/` then setup "
    "enrolls again; otherwise ask an administrator for a token. After a 409, "
    "retry with a new code.",
    sends=_CODE,
    errors={400: "The code is wrong, or two-factor is already off.", 403: _NOT_STAFF},
)
mfa_trust = operation(
    ADMIN_SIGN_IN,
    "Trust this device",
    "Skips the sign-in code on this device for `trust_days` days, using a cookie "
    "set by this response. It needs a new code from the authenticator app. "
    "Replacing, turning off or resetting two-factor ends the trust.",
    sends=_CODE,
    errors={400: "The code is wrong, or two-factor is off.", 403: _NOT_STAFF},
)
