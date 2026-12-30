from django.apps import AppConfig


class AccountsConfig(AppConfig):
    name = "accounts"

    def ready(self):
        from django.contrib.auth.models import User
        from django.contrib.auth.signals import user_logged_in
        from django.db.models.signals import post_save, pre_delete, pre_save

        # ``api_keys`` imports models, which do not exist at module import.
        from . import api_keys, sessions
        from .models import TOTPDevice

        user_logged_in.connect(sessions.remember_generation)
        pre_save.connect(api_keys.revoke_keys_before_user_save, sender=User)
        post_save.connect(api_keys.revoke_keys_after_user_save, sender=User)
        pre_save.connect(api_keys.revoke_keys_before_factor_save, sender=TOTPDevice)
        pre_delete.connect(api_keys.revoke_keys_before_factor_delete, sender=TOTPDevice)
