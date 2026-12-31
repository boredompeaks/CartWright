"""Properties of the env parsers every settings module is built on.

Each outcome has its own generator, so every branch is reached by construction.
"""

import os
import string
from decimal import Decimal
from unittest import mock

from django.test import SimpleTestCase
from hypothesis import example, given, settings
from hypothesis import strategies as st

import config.settings as config_settings

# What an environment variable can hold: no NUL, no lone surrogates.
env_text = st.text(
    st.characters(blacklist_categories=("Cs",), blacklist_characters="\0"),
    max_size=40,
)
word = st.text(string.ascii_letters + string.digits, min_size=1, max_size=12)
padding = st.sampled_from(["", " ", "  ", "\t"])
reproducible = settings(derandomize=True, deadline=None, database=None)

FALLBACK = Decimal("7.00")
MAX_CENTS = 9_999_999_999


def with_env(value):
    return mock.patch.dict(os.environ, {"PROPERTY_PROBE": value})


def rupees(cents):
    return f"{cents // 100}.{cents % 100:02d}"


class EnvScalarPropertyTests(SimpleTestCase):
    @reproducible
    @given(st.integers(), st.integers())
    def test_int_round_trips(self, value, default):
        with with_env(str(value)):
            self.assertEqual(config_settings._env_int("PROPERTY_PROBE", default), value)

    @reproducible
    @given(st.integers(min_value=1), padding)
    def test_positive_int_keeps_a_positive_value(self, value, pad):
        with with_env(f"{pad}{value}{pad}"):
            self.assertEqual(
                config_settings._env_positive_int("PROPERTY_PROBE", 9), value
            )

    @reproducible
    @given(st.integers(max_value=0))
    def test_positive_int_refuses_zero_and_below(self, value):
        with with_env(str(value)), self.assertLogs("config.settings", "WARNING"):
            self.assertEqual(config_settings._env_positive_int("PROPERTY_PROBE", 9), 9)

    @reproducible
    @given(st.booleans())
    def test_bool_falls_back_to_the_default_when_unset(self, default):
        with mock.patch.dict(os.environ):
            os.environ.pop("PROPERTY_PROBE", None)
            self.assertIs(config_settings._env_bool("PROPERTY_PROBE", default), default)

    @reproducible
    @given(st.sampled_from(["1", "true", "yes", "on"]), st.booleans(), padding)
    def test_bool_accepts_each_documented_word(self, word_, upper, pad):
        with with_env(pad + (word_.upper() if upper else word_) + pad):
            self.assertIs(config_settings._env_bool("PROPERTY_PROBE", False), True)

    @reproducible
    @given(env_text, st.booleans())
    def test_bool_is_true_only_for_the_documented_words(self, raw, default):
        with with_env(raw):
            self.assertIs(
                config_settings._env_bool("PROPERTY_PROBE", default),
                raw.strip().lower() in {"1", "true", "yes", "on"},
            )

    @reproducible
    @given(st.lists(word), padding)
    def test_host_list_drops_padding_and_blanks(self, hosts, pad):
        raw = ",".join(f"{pad}{host}{pad},{pad}" for host in hosts)
        self.assertEqual(config_settings._host_list(raw), hosts)


class EnvMoneyPropertyTests(SimpleTestCase):
    def read(self, raw):
        with with_env(raw):
            return config_settings._env_money("PROPERTY_PROBE", FALLBACK)

    def assert_refused(self, raw, reason):
        with self.assertLogs("config.settings", "WARNING") as logs:
            self.assertEqual(self.read(raw), FALLBACK)
        self.assertIn(reason, logs.output[0])

    @reproducible
    @given(st.integers(0, MAX_CENTS), padding)
    @example(0, "")
    @example(MAX_CENTS, "")
    def test_a_storable_amount_is_read_exactly(self, cents, pad):
        value = self.read(f"{pad}{rupees(cents)}{pad}")
        self.assertEqual(value, Decimal(cents).scaleb(-2))
        self.assertEqual(value.as_tuple().exponent, -2)

    @reproducible
    @given(st.integers(1, 10**15))
    def test_a_negative_amount_is_refused(self, cents):
        self.assert_refused(f"-{rupees(cents)}", "negative")

    @reproducible
    @given(st.integers(MAX_CENTS + 1, 10**15))
    @example(MAX_CENTS + 1)
    def test_an_amount_above_the_column_limit_is_refused(self, cents):
        self.assert_refused(rupees(cents), "above")

    @reproducible
    @given(
        st.sampled_from(["NaN", "sNaN", "Infinity", "inf"]),
        st.sampled_from(["", "-", "+"]),
    )
    def test_a_non_finite_amount_is_refused(self, word_, sign):
        self.assert_refused(sign + word_, "non-finite")

    @reproducible
    @given(st.integers(0, MAX_CENTS), st.sampled_from([",00", ".0.0", " INR", "x"]))
    def test_a_near_miss_is_refused(self, cents, suffix):
        self.assert_refused(rupees(cents) + suffix, "unparseable")


class EnvDimensionsPropertyTests(SimpleTestCase):
    DEFAULT = (1, 2, 3)

    def read(self, raw):
        with with_env(raw):
            return config_settings._env_dimensions_cm("PROPERTY_PROBE", self.DEFAULT)

    def assert_refused(self, raw):
        with self.assertLogs("config.settings", "WARNING"):
            self.assertEqual(self.read(raw), self.DEFAULT)

    @reproducible
    @given(
        st.tuples(*[st.integers(1, 10**6)] * 3),
        st.sampled_from("xX"),
        padding,
    )
    def test_three_positive_sides_are_read(self, sides, separator, pad):
        raw = separator.join(map(str, sides))
        self.assertEqual(self.read(f"{pad}{raw}{pad}"), sides)

    @reproducible
    @given(
        st.tuples(*[st.integers(1, 99)] * 3),
        st.integers(0, 2),
        st.integers(-99, 0),
    )
    @example((1, 1, 1), 0, 0)
    def test_a_side_of_zero_or_less_is_refused(self, sides, position, bad):
        values = [*sides]
        values[position] = bad
        self.assert_refused("x".join(map(str, values)))

    @reproducible
    @given(st.lists(st.integers(1, 99), min_size=1, max_size=5))
    def test_any_other_number_of_sides_is_refused(self, sides):
        if len(sides) == 3:
            sides = sides[:2]
        self.assert_refused("x".join(map(str, sides)))

    @reproducible
    @given(st.sampled_from(["", "a", "1.5", "cm"]))
    def test_a_side_that_is_not_a_whole_number_is_refused(self, side):
        self.assert_refused(f"10x{side}x10")


class DatabaseUrlPropertyTests(SimpleTestCase):
    @reproducible
    @given(
        st.sampled_from(["postgres", "postgresql"]),
        word,
        word,
        word,
        st.integers(1, 65535),
        word,
    )
    def test_a_postgres_url_is_read(self, scheme, user, password, host, port, name):
        entry, resolved, reason = config_settings._parse_database_url(
            f"{scheme}://{user}:{password}@{host}:{port}/{name}"
        )
        self.assertEqual((resolved, reason), (True, ""))
        self.assertEqual(
            entry,
            {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": name,
                "USER": user,
                "PASSWORD": password,
                "HOST": host.lower(),
                "PORT": str(port),
            },
        )

    @reproducible
    @given(st.sampled_from(["mysql", "postgre", "postgres+psycopg", "redis"]), word)
    def test_a_refused_url_is_never_quoted_in_the_reason(self, scheme, secret):
        password = f"pw-{secret}-pw"
        url = f"{scheme}://user:{password}@host:5432/db"
        entry, resolved, reason = config_settings._parse_database_url(url)
        self.assertEqual(entry["ENGINE"], "django.db.backends.sqlite3")
        self.assertFalse(resolved)
        self.assertEqual(
            reason,
            f"has unsupported scheme {scheme!r} "
            "(supported: postgres, postgresql, sqlite)",
        )
        self.assertNotIn(password, reason)

    @reproducible
    @given(
        st.sampled_from(
            [
                ("postgres://u:{}@host:bad-port/db", "not a parseable URL"),
                ("postgres://u:{}@[host/db", "not a parseable URL"),
                ("postgres://u:{}@host:5432/", "names no database"),
                ("sqlite://u:{}@host", "names no sqlite file"),
            ]
        ),
        word,
    )
    def test_a_malformed_url_says_why_without_the_password(self, case, secret):
        template, expected = case
        password = f"pw-{secret}-pw"
        _, resolved, reason = config_settings._parse_database_url(
            template.format(password)
        )
        self.assertFalse(resolved)
        self.assertIn(expected, reason)
        self.assertNotIn(password, reason)
