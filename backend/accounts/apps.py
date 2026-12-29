from django.apps import AppConfig


class AccountsConfig(AppConfig):
    name = "accounts"

    def ready(self):
        from django.contrib.auth.models import User
        from django.db.models.signals import post_save, pre_save

        # ``api_keys`` imports models, which do not exist at module import.
        from .api_keys import revoke_keys_on_password_change

        pre_save.connect(revoke_keys_on_password_change, sender=User)
        post_save.connect(revoke_keys_on_password_change, sender=User)
