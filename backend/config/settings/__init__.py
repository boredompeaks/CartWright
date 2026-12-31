"""Django settings for the config project.

Every deployment-shaped value is env-driven, and non-development boots fail closed
when a required value is missing. One module per area; the import order below is
the order the boot guards run in, so a boot with several faults names the same
one first.

The star imports carry every public name. Django also reads upper-case names that
start with an underscore, so those are listed by hand, next to the helpers tests
use; tests/test_settings_package.py fails if a setting is left out.
"""

# ruff: noqa: F401, F403
# isort: off
from .env import *
from .env import (
    _host_list,
    _env_hosts,
    _env_bool,
    _env_int,
    _env_positive_int,
    _DOTTED_PATH,
    _env_dotted_path,
    _is_test_run,
    _env_dotted_path_list,
    _env_json_dict,
    _env_float,
)
from .core import *
from .core import (
    _DEVELOPMENT_SECRET_KEY,
    _PUBLISHED_MARKERS,
    _PUBLISHED_WORDS,
    _is_published,
    _allows_weak_secrets,
    _is_weak_secret_key,
    _WEAK_SECRETS_ALLOWED,
    _VALID_DEPLOY_ENVIRONMENTS,
    _deployment_environment,
)
from .applications import *
from .database import *
from .database import (
    _query_options,
    _parse_database_url,
    _database_from_url,
    _databases_from_url,
)
from .localization import *
from .localization import _LANGUAGE_TAG, _env_time_zone, _env_language_code
from .email import *
from .carriers import *
from .scheduling import *
from .scheduling import _interval_schedule, _beat_schedule
from .payments import *
from .files import *
from .files import _S3_MEDIA_BACKEND, _env_media_storage_options
from .accounts import *
from .accounts import _env_iso_date
from .caching import *
from .caching import (
    _REDIS_URL,
    _test_redis_location,
    _default_alert_cache_location,
    _default_cache_backend,
    _default_cache_location,
)
from .store import *
from .store import _MONEY_MAX, _env_money
from .shipping import *
from .shipping import _shipping_adapters_with_shiprocket, _env_dimensions_cm
from .currency import *
from .currency import _ISO_4217, _env_currency
from .admission import *
from .admission import _default_max_slots, _admission_class_limits
from .api import *
from .api import _version_from, _repo_version
from .security import *
from .security import _proxy_header_name, _proxy_header_value
from .credentials import *
from .credentials import (
    _TOTP_KEY_LABEL,
    _derive_development_totp_key,
    _totp_encryption_key,
)
from .observability import *
from .observability import (
    _VALID_LOG_LEVELS,
    _env_log_level,
    _build_logging,
    _init_error_tracking,
)
