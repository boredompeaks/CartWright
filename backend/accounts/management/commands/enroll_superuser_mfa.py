"""``manage.py enroll_superuser_mfa <username>``: out-of-band MFA for a superuser.

#109 closes the password-only MFA bootstrap for the Django superuser trust
anchor, because a staff admin who can reset a superuser's password would
otherwise attach a device they control. A superuser therefore enrolls out of
band: an operator with shell access runs this command, which mints an active
device and prints its secret and provisioning URI once. Shell access can
already create a superuser, so this adds no privilege; it is deliberately
restricted to superuser targets so it cannot become a general enrollment
backdoor.
"""

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from accounts.models import TOTPDevice
from common import totp


class Command(BaseCommand):
    help = (
        "Mint an active TOTP device for a Django superuser and print its "
        "secret and otpauth URI once. Out-of-band enrollment for the trust "
        "anchor (#109); refuses non-superusers and existing active devices."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "username",
            help="The superuser account to enroll.",
        )

    def handle(self, *args, **options):
        username = options["username"]
        user = User.objects.filter(username=username).first()
        if user is None:
            raise CommandError(f"[enroll_superuser_mfa] no user named {username!r}.")
        if not user.is_superuser:
            raise CommandError(
                f"[enroll_superuser_mfa] {username!r} is not a superuser; "
                "this command only enrolls the trust anchor."
            )
        with transaction.atomic():
            # Serialize enrollment: a concurrent run waits here, then sees
            # the active device the winner committed and refuses, instead of
            # overwriting its secret with one the first operator never saw.
            user = User.objects.select_for_update().get(pk=user.pk)
            if TOTPDevice.active_for(user) is not None:
                raise CommandError(
                    f"[enroll_superuser_mfa] {username!r} already has an active "
                    "device; refusing to replace it."
                )
            device, _ = TOTPDevice.objects.get_or_create(user=user)
            device.secret = totp.generate_secret()
            device.enabled = True
            device.confirmed_at = timezone.now()
            device.last_used_counter = None
            device.trusted_until = None
            device.save(
                update_fields=[
                    "secret",
                    "enabled",
                    "confirmed_at",
                    "last_used_counter",
                    "trusted_until",
                ]
            )
            uri = totp.otpauth_uri(device.secret, user.username)
            # Emit inside the transaction: if stdout fails, the device write
            # rolls back and a retry starts clean, rather than locking the
            # superuser out with a secret the operator never received.
            self.stdout.write(
                "[enroll_superuser_mfa] store this provisioning data now; "
                "it is not printed again"
            )
            self.stdout.write(f"  user: {username}")
            self.stdout.write(f"  secret: {device.secret}")
            self.stdout.write(f"  otpauth_uri: {uri}")
