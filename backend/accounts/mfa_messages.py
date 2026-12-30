"""User-facing MFA messages, shared by the staff API and the admin login form.

Dependency-free so the admin site wiring can import a message without pulling
in any models module.
"""

MFA_ENROLLMENT_REQUIRED = (
    "Multi-factor authentication is mandatory for this account. "
    "Ask an administrator for an enrollment token, then enroll on the staff "
    "enrollment page or at /api/v1/account/mfa/setup/. Superusers: run "
    "manage.py enroll_superuser_mfa."
)
MFA_RESET_REQUIRED = (
    "This account is no longer staff and its two-factor replacement is unfinished. "
    "Ask an administrator to reset your two-factor, then sign in with your password."
)
MFA_CODE_REQUIRED = "Enter your authentication code."
MFA_CODE_INVALID = "Invalid or expired authentication code."
MFA_WAYS_BACK = (
    "Lost your phone? Use a recovery code, or ask an administrator to reset your "
    "two-factor. Superusers: run manage.py enroll_superuser_mfa <username> --reset."
)
MFA_SIGN_IN_CODE_REQUIRED = f"{MFA_CODE_REQUIRED} {MFA_WAYS_BACK}"
MFA_SIGN_IN_CODE_INVALID = f"{MFA_CODE_INVALID} {MFA_WAYS_BACK}"
MFA_APP_CODE_NEEDED = (
    "Use the code from your authenticator app. A recovery code only signs you in "
    "or replaces a lost device."
)
