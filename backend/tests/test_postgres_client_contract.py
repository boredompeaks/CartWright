"""Contract pin: the release image can run the PostgreSQL backup tools.

``backup_db`` shells out to ``pg_dump`` and the restore drill to
``pg_restore``/``createdb``/``dropdb``/``psql``, so the image must ship the
PostgreSQL client. ``pg_dump`` refuses a server newer than itself, which makes
the client MAJOR the invariant: it must be the release database's major
(PostgreSQL 18 on the deploy host) and must never be older than any server the
repository pins for dev/CI. The release server is a host fact, not a
repository pin; the servers this repository does pin are read from every
location that pins one. The exact package version is pinned in the Dockerfile
like every other dependency in this repository.
"""

import json
import re
from pathlib import Path

from django.test import SimpleTestCase

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"

# Hand-written literals (deployment-contract style): the release database is
# PostgreSQL 18, the client is the PGDG package, and this exact version is
# the pin the Dockerfile must install. Never derived from the file under
# test - a silent bump or a dropped pin has to fail here.
CLIENT_MAJOR = 18
CLIENT_PACKAGE = "postgresql-client-18"
CLIENT_VERSION = "18.7-1.pgdg13+5"
PGDG_SUITE = "trixie-pgdg"

# Every client binary the backup/restore code resolves through PATH.
REQUIRED_BINARIES = ("pg_dump", "pg_restore", "psql", "createdb", "dropdb")

# Every location that pins a PostgreSQL server image: both compose files, the
# CI service, and the pg gate's certified baseline.
SERVER_PIN_FILES = (
    "docker-compose.yml",
    "docker-compose.test.yml",
    ".github/workflows/backend-tests.yml",
    "scripts/pg_baseline.json",
)

INSTALL = re.compile(r"apt-get install\b")
POSTGRES_IMAGE = re.compile(r"postgres:(\d+)")


def read(relative_path):
    path = REPO_ROOT / relative_path
    assert path.is_file(), f"{relative_path} is missing from the repository"
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def logical_lines(text):
    """Dockerfile lines with ``\\`` continuations joined, as the builder sees them."""
    joined, buffer = [], ""
    for raw in text.splitlines():
        line = raw.rstrip()
        if line.endswith("\\"):
            buffer += line[:-1] + " "
            continue
        joined.append((buffer + line).strip())
        buffer = ""
    if buffer:
        joined.append(buffer.strip())
    return joined


def client_pin(text):
    """The ``name=version`` pin the Dockerfile installs, or None."""
    for line in logical_lines(text):
        if INSTALL.search(line) and CLIENT_PACKAGE in line:
            match = re.search(rf"{CLIENT_PACKAGE}=([^\s\"']+)", line)
            if match:
                return match.group(1)
    return None


def installed_packages(layer):
    match = INSTALL.search(layer)
    if not match:
        return []
    return [
        token.strip("\"'")
        for token in layer[match.end() :].split()
        if not token.startswith("-")
    ]


def client_contract_problems(text):
    """Everything wrong with the image's PostgreSQL client pin, as strings."""
    problems = []
    layers = [line for line in logical_lines(text) if INSTALL.search(line)]
    client_layers = [line for line in layers if CLIENT_PACKAGE in line]
    if len(client_layers) != 1:
        return [f"expected exactly one {CLIENT_PACKAGE} install, got {client_layers}"]
    layer = client_layers[0]
    pin = client_pin(text)
    if pin is None:
        problems.append(f"{CLIENT_PACKAGE} is installed without an exact pin")
    elif pin != CLIENT_VERSION:
        problems.append(f"client pin drifted: expected {CLIENT_VERSION}, got {pin}")
    else:
        major = int(pin.split(".")[0])
        if major != CLIENT_MAJOR:
            problems.append(f"client major {major} != {CLIENT_MAJOR}")
    if "--no-install-recommends" not in layer:
        problems.append("the client install does not pass --no-install-recommends")
    for package in installed_packages(layer):
        name = package.split("=", 1)[0]
        if name == "postgresql" or re.fullmatch(r"postgresql-\d+", name):
            problems.append(f"the image installs a PostgreSQL server package: {name}")
    if "rm -rf /var/lib/apt/lists/*" not in layer:
        problems.append("the apt lists are not removed in the same layer")
    if PGDG_SUITE not in text:
        problems.append(f"the PGDG {PGDG_SUITE} source is not configured")
    if "signed-by=" not in text:
        problems.append("the PGDG source is not key-verified")
    return problems


def repo_server_majors():
    """Server majors pinned per repository location, keyed by path.

    All four locations are read: docker-compose.yml, docker-compose.test.yml,
    the CI service in backend-tests.yml, and the pg gate's certified baseline
    image. The baseline is JSON, so its image string is extracted first.
    """
    pinned = {}
    for relative_path in SERVER_PIN_FILES:
        text = read(relative_path)
        if relative_path.endswith(".json"):
            text = json.loads(text)["postgres_image"]
        pinned[relative_path] = {int(major) for major in POSTGRES_IMAGE.findall(text)}
    return pinned


class PostgresClientContractTests(SimpleTestCase):
    def setUp(self):
        self.text = read("backend/Dockerfile")

    def test_image_installs_the_pinned_client(self):
        self.assertEqual(client_contract_problems(self.text), [])
        self.assertEqual(client_pin(self.text), CLIENT_VERSION)

    def test_client_major_covers_every_pinned_server(self):
        # pg_dump refuses a server newer than itself. The client major is the
        # release database's (18, a deployment fact); the repository only pins
        # the dev/CI servers, and this client must never be older than any.
        client_major = int(CLIENT_VERSION.split(".")[0])
        self.assertEqual(client_major, CLIENT_MAJOR)
        self.assertEqual(CLIENT_PACKAGE, f"postgresql-client-{CLIENT_MAJOR}")
        pinned = repo_server_majors()
        self.assertEqual(set(pinned), set(SERVER_PIN_FILES))
        for relative_path, majors in pinned.items():
            with self.subTest(source=relative_path):
                self.assertTrue(
                    majors, f"no PostgreSQL server image parsed from {relative_path}"
                )
                for major in majors:
                    self.assertGreaterEqual(client_major, major)

    def test_pinned_client_carries_every_binary_the_backup_code_shells_out_to(self):
        code = read("backend/ops/backup_artifact.py") + read(
            "backend/ops/management/commands/backup_db.py"
        )
        for binary in REQUIRED_BINARIES:
            with self.subTest(binary=binary):
                self.assertIn(f'"{binary}"', code)

    def test_sabotage_unpinned_client_is_detected(self):
        problems = client_contract_problems(self.text.replace(f"={CLIENT_VERSION}", ""))
        self.assertTrue(any("without an exact pin" in p for p in problems), problems)

    def test_sabotage_older_client_major_is_detected(self):
        problems = client_contract_problems(
            self.text.replace(CLIENT_PACKAGE, "postgresql-client-17").replace(
                CLIENT_VERSION, "17.9-1.pgdg13+1"
            )
        )
        self.assertTrue(problems)

    def test_sabotage_version_drift_is_detected(self):
        problems = client_contract_problems(
            self.text.replace(CLIENT_VERSION, "18.6-1.pgdg13+1")
        )
        self.assertTrue(any("pin drifted" in p for p in problems), problems)

    def test_sabotage_server_package_is_detected(self):
        pin = f"{CLIENT_PACKAGE}={CLIENT_VERSION}"
        # Any server package, not only the release major's: the pin here is 17.
        problems = client_contract_problems(
            self.text.replace(pin, f"{pin} postgresql-17")
        )
        self.assertTrue(any("server package" in p for p in problems), problems)

    def test_sabotage_recommends_and_uncleaned_lists_are_detected(self):
        for old, new, expected in (
            ("--no-install-recommends ", "", "no-install-recommends"),
            ("&& rm -rf /var/lib/apt/lists/*", "", "apt lists"),
        ):
            with self.subTest(problem=expected):
                problems = client_contract_problems(self.text.replace(old, new))
                self.assertTrue(any(expected in p for p in problems), problems)
