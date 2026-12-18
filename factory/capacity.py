"""Optional Linux host checks before a runner starts another job."""
import shutil
from pathlib import Path


def available_mib():
    for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) // 1024
    raise ValueError("Missing MemAvailable")


def capacity(root, min_memory, min_disk):
    report = {"min_memory_mib": min_memory, "min_disk_mib": min_disk}
    reasons = []
    try:
        if (root / "pause").exists():
            reasons.append("maintenance")
        if min_memory:
            report["available_memory_mib"] = available_mib()
            if report["available_memory_mib"] < min_memory:
                reasons.append("memory")
        if min_disk:
            report["free_disk_mib"] = shutil.disk_usage(root).free // (1024 * 1024)
            if report["free_disk_mib"] < min_disk:
                reasons.append("disk")
    except (OSError, ValueError, IndexError):
        reasons.append("measurement_unavailable")
    return dict(report, ready=not reasons, reasons=reasons)
