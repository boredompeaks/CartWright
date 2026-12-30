"""Effective CPU capacity from the environment, never a hardcoded box."""

import contextlib
import os
from pathlib import Path

CGROUP_V2_CPU_MAX = Path("/sys/fs/cgroup/cpu.max")
CGROUP_V1_QUOTA = Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
CGROUP_V1_PERIOD = Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us")


def read_cgroup_cpu_limit():
    """Cores allowed by the cgroup (v2 first, then v1), or None if unset."""
    try:
        quota, period = CGROUP_V2_CPU_MAX.read_text(encoding="utf-8").split()[:2]
        if quota != "max" and int(period) > 0:
            return int(quota) / int(period)
    except (OSError, ValueError, IndexError):
        pass
    try:
        quota_us = int(CGROUP_V1_QUOTA.read_text(encoding="utf-8").strip())
        period_us = int(CGROUP_V1_PERIOD.read_text(encoding="utf-8").strip())
        if quota_us > 0 and period_us > 0:
            return quota_us / period_us
    except (OSError, ValueError):
        pass
    return None


def detect_cpu_cores(host_cores=None, cgroup_limit=None):
    """Effective cores: the cgroup quota when it binds, else the host count.

    A fractional quota is returned as such; callers round their own counts.
    """
    if host_cores is None:
        host_cores = os.cpu_count() or 1
    if cgroup_limit is None:
        cgroup_limit = read_cgroup_cpu_limit()
    host_cores = max(1, int(host_cores))
    if not cgroup_limit or cgroup_limit <= 0 or cgroup_limit >= host_cores:
        return host_cores
    cores = float(cgroup_limit)
    return int(cores) if cores.is_integer() else cores


CGROUP_V2_MEMORY_MAX = Path("/sys/fs/cgroup/memory.max")
CGROUP_V1_MEMORY_LIMIT = Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")
MEMINFO = Path("/proc/meminfo")


def detect_memory_mb():
    """MB allowed by the cgroup or the host, whichever is lower; None if unknown."""
    limits = []
    for path in (CGROUP_V2_MEMORY_MAX, CGROUP_V1_MEMORY_LIMIT):
        with contextlib.suppress(OSError, ValueError):  # v2 says "max"
            limits.append(int(path.read_text(encoding="utf-8").strip()) // 2**20)
    try:
        for line in MEMINFO.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                limits.append(int(line.split()[1]) // 1024)
    except (OSError, ValueError, IndexError):
        pass
    return min(limits, default=None)
