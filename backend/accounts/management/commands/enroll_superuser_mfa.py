"""``manage.py enroll_superuser_mfa <username> [--reset]``: MFA for a superuser.

Superusers never enroll over the API, so a staff admin cannot attach a device to
one. Shell access can already create a superuser, so this adds no privilege; it
refuses every other account.
"""

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from accounts.mfa_enrollment import end_access, replace_recovery_codes
from accounts.models import FactorGeneration, TOTPDevice
from common import totp
from common.models import AuditEvent
from orders.locking import lock_user


class Command(BaseCommand):
    help = (
        "Enroll a Django superuser's authenticator and print the secret and "
        "recovery codes once. --reset replaces a lost device."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "username",
            help="The superuser account to enroll.",
        )
        parser.add_argument(
            "--reset",
            action="store_true",
            help="Replace a lost device; also revokes API keys and ends sign-ins "
            "(access tokens already issued work until they expire).",
        )

    def handle(self, *args, **options):
        username = options["username"]
        user = User.objects.filter(username=username).first()
        if user is None:
            raise CommandError(f"[enroll_superuser_mfa] no user named {username!r}.")
        if not user.is_superuser:
            raise CommandError(
                f"[enroll_superuser_mfa] {username!r} is not a superuser. Issue "
                "staff an enrollment token from their user page in the admin."
            )
        with transaction.atomic():
            # A concurrent run waits here, then sees the winner's device and
            # refuses instead of replacing a secret its operator just received.
            user = lock_user(user)
            if options["reset"]:
                end_access(user)
                AuditEvent.record(
                    "auth.mfa_reset",
                    detail={"target_id": user.pk, "target_username": username},
                )
            elif TOTPDevice.active_for(user) is not None:
                raise CommandError(
                    f"[enroll_superuser_mfa] {username!r} already has an active "
                    "device. If it is lost, run again with --reset."
                )
            device, _ = TOTPDevice.objects.get_or_create(user=user)
            device.secret = totp.generate_secret()
            device.enabled = True
            device.confirmed_at = timezone.now()
            device.last_used_counter = None
            device.trusted_until = None
            device.replacing = False
            device.save(
                update_fields=[
                    "secret",
                    "enabled",
                    "confirmed_at",
                    "last_used_counter",
                    "trusted_until",
                    "replacing",
                ]
            )
            codes = replace_recovery_codes(user)
            FactorGeneration.bump(user)
            uri = totp.otpauth_uri(device.secret, user.username)
            # Emit inside the transaction: if stdout fails, the write rolls back
            # and a retry starts clean.
            self.stdout.write(
                "[enroll_superuser_mfa] store this provisioning data now; "
                "it is not printed again"
            )
            self.stdout.write(f"  user: {username}")
            self.stdout.write(f"  secret: {device.secret}")
            self.stdout.write(f"  otpauth_uri: {uri}")
            self.stdout.write("  recovery codes (each works once):")
            for code in codes:
                self.stdout.write(f"    {code}")
