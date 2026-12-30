"""Published text for the account and sign-in operations."""

from config.api_docs import operation
from config.api_tags import ADMIN_SIGN_IN, STORE_ACCOUNT, STORE_CATALOGUE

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
_EMAIL = {"email": "asha@example.com"}
_CODE = {"code": "123456"}
_THROTTLED = "Too many attempts. Wait for the `Retry-After` time."
_MAIL_DOWN = "The email could not be sent. Try again later."
_SIGNED_OUT = "Send a valid access token."
_NOT_STAFF = "Sign in as staff whose role uses two-factor authentication."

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
    "Completes a reset with the `uid` and `token` from the email. Success revokes "
    "all refresh tokens and API keys; access tokens already issued work until "
    "they expire.",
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
    "Staff whose role requires two-factor are refused and must use "
    "`account/login/`.",
    sends={"username": "asha_example", "password": "correct-horse-battery-example"},
    returns=_ACCESS,
)
login = operation(
    ADMIN_SIGN_IN,
    "Sign in a staff member",
    "Returns an access token and sets the refresh token as an HttpOnly cookie. "
    "Two-factor roles also send `totp`, unless this device is trusted; enrol "
    "first at `account/mfa/setup/`.",
    sends={
        "username": "staff_example",
        "password": "correct-horse-battery-example",
        "totp": "123456",
    },
    returns=_ACCESS,
)
refresh = operation(
    STORE_ACCOUNT,
    "Refresh the access token",
    "Uses the refresh cookie to return a new access token, for shoppers and "
    "staff. The refresh token rotates each time, so keep the new cookie.",
    sends={},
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
    returns={"key": "cw_test_example-secret-shown-once", "api_key": _API_KEY},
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
    "Says whether two-factor authentication is on for the signed-in staff member.",
    errors={403: _NOT_STAFF},
)
mfa_setup = operation(
    ADMIN_SIGN_IN,
    "Start two-factor setup",
    "Returns a new authenticator secret and QR code. If two-factor is on, send "
    "`code`; it is then off until you confirm, and your API keys are revoked. "
    "Without a device, non-superusers "
    "may send `username` and `password` instead of a token.",
    sends={"username": "staff_example", "password": "correct-horse-battery-example"},
    errors={
        400: "Send a current `code` to replace the active device.",
        401: "Check the credentials or token.",
        403: "This account cannot set up this way; see `error`.",
    },
)
mfa_confirm = operation(
    ADMIN_SIGN_IN,
    "Confirm two-factor setup",
    "Turns two-factor authentication on using a code from the authenticator "
    "app. It accepts the same credentials as setup.",
    sends=_CODE,
)
mfa_disable = operation(
    ADMIN_SIGN_IN,
    "Turn off two-factor",
    "Turns two-factor off with a current `code`, and revokes your API keys. "
    "Your role still requires it, so set it up again before signing out, or your "
    "next sign-in is refused.",
    sends=_CODE,
    errors={400: "The code is wrong, or two-factor is already off.", 403: _NOT_STAFF},
)
mfa_trust = operation(
    ADMIN_SIGN_IN,
    "Trust this device",
    "Skips the sign-in code on this device for a while. It needs a new code, "
    "and relies on the cookie set by this response.",
    sends=_CODE,
    errors={400: "The code is wrong, or two-factor is off.", 403: _NOT_STAFF},
)
