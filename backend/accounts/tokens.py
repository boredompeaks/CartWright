"""Purpose-bound one-time tokens for account email flows.

Django's ``default_token_generator`` is one shared salted generator. Reusing it
for email verification and password reset means a token minted for one flow is
accepted by the other. Each flow owns a ``PasswordResetTokenGenerator``
subclass with a stable, namespaced ``key_salt``; the token format, expiry and
single-use behaviour stay Django's, so email links and templates are unchanged.

A new token flow adds another subclass and instance here rather than reusing
an existing purpose's salt.
"""

from django.contrib.auth.tokens import (
    PasswordResetTokenGenerator as DjangoPasswordResetTokenGenerator,
)


class EmailVerificationTokenGenerator(DjangoPasswordResetTokenGenerator):
    key_salt = "accounts.tokens.EmailVerificationTokenGenerator"


class PasswordResetTokenGenerator(DjangoPasswordResetTokenGenerator):
    key_salt = "accounts.tokens.PasswordResetTokenGenerator"


email_verification_token_generator = EmailVerificationTokenGenerator()
password_reset_token_generator = PasswordResetTokenGenerator()
