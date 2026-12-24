"""The media probe under parallel calls, and the connection budget on health."""

import os
import signal
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import Group, User
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APITestCase

from common.connection_budget import Budget
from common.roles import ROLE_FINANCE
from ops import services

BACKEND = Path(__file__).resolve().parent.parent

# Probes from four threads and prints how many calls failed; "forever" loops
# until the process is killed.
PROBE = """
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import django
django.setup()
from django.conf import settings
from ops.services import _media_writable

settings.MEDIA_ROOT = Path(sys.argv[1])
_media_writable()
print("ready", flush=True)

def run(_):
    if sys.argv[2] == "forever":
        while True:
            _media_writable()
    return sum(not _media_writable() for _ in range(int(sys.argv[2])))

with ThreadPoolExecutor(4) as pool:
    print(sum(pool.map(run, range(4))))
"""


class MediaProbeTests(SimpleTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.media = Path(temporary.name)

    def probe(self, rounds, **options):
        env = {**os.environ, "DJANGO_SETTINGS_MODULE": "config.settings"}
        process = subprocess.Popen(
            [sys.executable, "-c", PROBE, str(self.media), rounds],
            cwd=BACKEND,
            env=env,
            stdout=subprocess.PIPE,
            text=True,
            **options,
        )
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process

    def test_parallel_probes_across_processes_and_threads_all_succeed(self):
        processes = [self.probe("300") for _ in range(3)]
        for process in processes:
            output, _ = process.communicate(timeout=60)
            self.assertEqual(output.split(), ["ready", "0"])
        self.assertEqual(list(self.media.iterdir()), [])

    def test_a_killed_process_leaves_no_probe_file(self):
        process = self.probe("forever")
        self.assertEqual(process.stdout.readline(), "ready\n")
        process.send_signal(signal.SIGKILL)
        process.wait(10)
        self.assertEqual(list(self.media.iterdir()), [])

    def test_a_directory_that_takes_no_bytes_is_not_writable(self):
        # A zero file size limit refuses the write as a full volume would.
        code = (
            "import resource, sys\n"
            "resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))\n"
            "exec(sys.argv[3])\n"
        )
        env = {**os.environ, "DJANGO_SETTINGS_MODULE": "config.settings"}
        output = subprocess.run(
            [sys.executable, "-c", code, str(self.media), "1", PROBE],
            cwd=BACKEND,
            env=env,
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout
        self.assertEqual(output.split(), ["ready", "4"])
        self.assertEqual(list(self.media.iterdir()), [])

    def test_a_read_only_directory_is_not_writable(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores permissions")
        self.media.chmod(0o500)
        self.addCleanup(self.media.chmod, 0o700)
        with override_settings(MEDIA_ROOT=self.media):
            self.assertFalse(services._media_writable())


class ConnectionBudgetHealthTests(APITestCase):
    def setUp(self):
        services.start_budget_lookup.cache_clear()
        self.addCleanup(services.start_budget_lookup.cache_clear)
        self.release = threading.Event()
        self.addCleanup(self.release.set)
        reader = User.objects.create_user("reader", is_staff=True)
        reader.groups.add(Group.objects.get_or_create(name=ROLE_FINANCE)[0])
        self.client.force_authenticate(reader)

    def slow_budget(self):
        self.release.wait(30)
        return Budget(2, 4, 3, available=90, per_release=40)

    def detail(self):
        response = self.client.get("/api/v1/admin/health/")
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["connection_budget"]

    def test_the_detail_never_waits_for_the_budget(self):
        with mock.patch.object(services, "current_budget", self.slow_budget):
            self.assertIsNone(self.detail())
            self.assertFalse(services.budget_future().done())
            self.release.set()
            services.budget_future().result(10)
            self.assertEqual(
                self.detail(),
                {"available": 90, "per_release": 40, "connections": 11},
            )

    def test_simultaneous_first_calls_start_one_lookup(self):
        calls, start = [], threading.Barrier(8)

        def lookup():
            calls.append(1)
            return Budget(2, 4, 2)

        def ask(_):
            start.wait(10)
            return services.budget_future()

        switching = sys.getswitchinterval()
        self.addCleanup(sys.setswitchinterval, switching)
        sys.setswitchinterval(1e-6)
        with mock.patch.object(services, "current_budget", lookup):
            for _ in range(50):
                services.start_budget_lookup.cache_clear()
                calls.clear()
                with ThreadPoolExecutor(8) as pool:
                    for future in set(pool.map(ask, range(8))):
                        future.result(10)
                self.assertEqual(len(calls), 1)

    def test_an_unknown_budget_is_reported_as_unknown(self):
        unknown = Budget(2, 4, 2)
        with mock.patch.object(services, "current_budget", return_value=unknown):
            services.budget_future().result(10)
            self.assertEqual(
                self.detail(),
                {"available": None, "per_release": None, "connections": 10},
            )

    def test_the_public_body_does_not_carry_it(self):
        response = self.client.get("/health/")
        self.assertNotIn("connection_budget", response.content.decode())
