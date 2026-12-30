"""``manage.py api_keys create|list|revoke``: staff API keys from a shell."""

from decimal import Decimal, InvalidOperation

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError

from accounts.api_keys import (
    DEFAULT_LIFETIME_DAYS,
    KeyRefused,
    create_key_with_code,
    key_status,
    revoke_key,
)
from accounts.models import ApiKey
from common.roles import KEY_SCOPES


def _money(text):
    try:
        return Decimal(text)
    except InvalidOperation as error:
        raise ValueError(text) from error


class Command(BaseCommand):
    help = "Create, list or revoke staff API keys."

    def add_arguments(self, parser):
        actions = parser.add_subparsers(dest="action", required=True)
        create = actions.add_parser("create", help="Print a new key, once.")
        create.add_argument("username")
        create.add_argument("name", help="What will use the key.")
        create.add_argument(
            "--scope",
            action="append",
            required=True,
            choices=sorted(KEY_SCOPES),
            help="Repeat for each scope.",
        )
        create.add_argument("--days", type=int, default=DEFAULT_LIFETIME_DAYS)
        create.add_argument("--refund-limit", type=_money)
        create.add_argument("--refund-daily-limit", type=_money)
        create.add_argument(
            "--code", help="The user's authenticator code; asked for if left out."
        )
        listing = actions.add_parser("list", help="List keys, never their secrets.")
        listing.add_argument("--username")
        revoke = actions.add_parser("revoke", help="Revoke a key for good.")
        revoke.add_argument("id", type=int)

    def handle(self, *args, **options):
        getattr(self, f"_{options['action']}")(options)

    def _create(self, options):
        user = User.objects.filter(username=options["username"]).first()
        if user is None:
            raise CommandError(f"No user named {options['username']!r}.")
        name = options["name"]
        if len(name) > ApiKey._meta.get_field("name").max_length:
            raise CommandError("That name is too long.")
        code = options["code"] or self._ask_for_code()
        try:
            key, secret = create_key_with_code(
                user,
                code,
                name,
                options["days"],
                scopes=options["scope"],
                refund_limit=options["refund_limit"],
                refund_daily_limit=options["refund_daily_limit"],
            )
        except KeyRefused as refusal:
            raise CommandError(str(refusal)) from refusal
        self.stderr.write(f"Key {key.pk} created. It is shown only here:")
        self.stdout.write(secret)

    def _ask_for_code(self):
        # input()'s own prompt goes to stdout, which KEY=$(...) captures.
        self.stderr.write("Authenticator code: ", ending="", style_func=str)
        self.stderr.flush()
        try:
            return input().strip()
        except EOFError as error:
            raise CommandError("No authenticator code: pass --code.") from error

    def _list(self, options):
        keys = ApiKey.objects.select_related("user")
        if options["username"]:
            keys = keys.filter(user__username=options["username"])
        for key in keys:
            scopes = ",".join(sorted(key.granted_scopes))
            self.stdout.write(
                f"{key.pk}  {key.prefix}  {key.user.username}  {key.name}  "
                f"{scopes}  {key_status(key)}"
            )

    def _revoke(self, options):
        key = ApiKey.objects.filter(pk=options["id"]).first()
        if key is None:
            raise CommandError(f"No key {options['id']}.")
        revoke_key(key, None)
        self.stdout.write(f"Revoked {key}.")
