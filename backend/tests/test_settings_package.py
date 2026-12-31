"""config.settings must expose every setting its modules define."""

import importlib
import pkgutil
import sys
from pathlib import Path

from django.test import SimpleTestCase

import config.settings as config_settings

MODULES = [m.name for m in pkgutil.iter_modules(config_settings.__path__)]


class SettingsPackageTests(SimpleTestCase):
    def test_no_stray_settings_file_sits_next_to_the_package(self):
        # Python would import the package and silently ignore the file.
        stray = Path(config_settings.__path__[0]).with_suffix(".py")
        self.assertFalse(stray.exists(), f"move {stray} into config/settings/")

    def test_every_module_is_imported_by_the_package(self):
        for name in MODULES:
            with self.subTest(module=name):
                imported = f"config.settings.{name}" in sys.modules
                self.assertTrue(imported, "add it to config/settings/__init__.py")

    def test_every_setting_is_exported_with_the_same_value(self):
        missing = object()
        for module_name in MODULES:
            module = importlib.import_module(f"config.settings.{module_name}")
            for name, value in vars(module).items():
                # Django reads upper-case names, underscored ones included;
                # lower-case underscored names are a module's own business.
                if name.startswith("__") or (
                    name.startswith("_") and not name.isupper()
                ):
                    continue
                with self.subTest(module=module_name, name=name):
                    self.assertIs(getattr(config_settings, name, missing), value)
