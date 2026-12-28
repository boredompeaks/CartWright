"""Properties of the env parsers every settings module is built on."""

import os
import string
from decimal import Decimal
from unittest import mock

from django.test import SimpleTestCase
from hypothesis import given, settings
from hypothesis import strategies as st

import config.settings as config_settings

# What an environment variable can hold: no NUL, no lone surrogates.
env_text = st.text(
    st.characters(blacklist_categories=("Cs",), blacklist_characters="\0"),
    max_size=40,
)
word = st.text(string.ascii_letters + string.digits, min_size=1, max_size=12)
reproducible = settings(derandomize=True, deadline=None, database=None)


def with_env(value):
    return mock.patch.dict(os.environ, {"PROPERTY_PROBE": value})


class EnvParserPropertyTests(SimpleTestCase):
    @reproducible
    @given(st.integers(), st.integers())
    def test_int_round_trips(self, value, default):
        with with_env(str(value)):
            self.assertEqual(config_settings._env_int("PROPERTY_PROBE", default), value)

    @reproducible
    @given(env_text, st.integers(min_value=1, max_value=10**6))
    def test_positive_int_is_always_positive(self, raw, default):
        with with_env(raw):
            self.assertGreaterEqual(
                config_settings._env_positive_int("PROPERTY_PROBE", default), 1
            )

    @reproducible
    @given(env_text, st.booleans())
    def test_bool_is_true_only_for_the_documented_words(self, raw, default):
        with with_env(raw):
            self.assertIs(
                config_settings._env_bool("PROPERTY_PROBE", default),
                raw.strip().lower() in {"1", "true", "yes", "on"},
            )

    @reproducible
    @given(st.lists(word), st.sampled_from(["", " ", "  "]))
    def test_host_list_drops_padding_and_blanks(self, hosts, pad):
        raw = ",".join(f"{pad}{host}{pad},{pad}" for host in hosts)
        self.assertEqual(config_settings._host_list(raw), hosts)

    @reproducible
    @given(env_text)
    def test_money_is_the_default_or_a_storable_amount(self, raw):
        with with_env(raw):
            value = config_settings._env_money("PROPERTY_PROBE")
        if value is not None:
            self.assertTrue(value.is_finite())
            self.assertTrue(Decimal("0") <= value <= config_settings._MONEY_MAX)
            self.assertEqual(value.as_tuple().exponent, -2)

    @reproducible
    @given(env_text)
    def test_dimensions_are_always_three_positive_ints(self, raw):
        with with_env(raw):
            values = config_settings._env_dimensions_cm("PROPERTY_PROBE", (1, 2, 3))
        self.assertEqual(len(values), 3)
        self.assertTrue(all(isinstance(v, int) and v > 0 for v in values))

    @reproducible
    @given(env_text)
    def test_database_url_parsing_never_raises(self, raw):
        entry, resolved, reason = config_settings._parse_database_url(raw)
        self.assertIn("ENGINE", entry)
        self.assertEqual(resolved, reason == "")

    @reproducible
    @given(word, st.sampled_from(["mysql", "postgres"]))
    def test_database_url_reason_never_carries_the_password(self, secret, scheme):
        password = f"pw-{secret}-pw"
        _, _, reason = config_settings._parse_database_url(
            f"{scheme}://user:{password}@host:bad-port/db"
        )
        self.assertNotIn(password, reason)
