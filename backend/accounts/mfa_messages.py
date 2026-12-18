"""User-facing MFA messages, shared by the staff API and the admin login form.

Dependency-free so the admin site wiring can import a message without pulling
in any models module.
"""

MFA_ENROLLMENT_REQUIRED = (
    "Multi-factor authentication is mandatory for this account. "
    "Enroll a device at /api/v1/account/mfa/setup/ before signing in."
)
MFA_CODE_REQUIRED = "Enter your authentication code."
MFA_CODE_INVALID = "Invalid or expired authentication code."
