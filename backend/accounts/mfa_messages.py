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
MFA_CODE_REQUIRED = "Enter your authentication code."
MFA_CODE_INVALID = "Invalid or expired authentication code."
