"""On which computer something was measured. A number without that says little."""

import os
import platform
import subprocess
import sys
from pathlib import Path


def machine() -> str:
    """For example: Apple M4, 10 processors, macOS 26.2, Python 3.13.9"""
    system = f"macOS {platform.mac_ver()[0]}" if sys.platform == "darwin" else platform.system()
    python = f"Python {platform.python_version()}"
    return f"{processor()}, {os.cpu_count()} processors, {system}, {python}"


def processor() -> str:
    if sys.platform == "darwin":
        command = ["sysctl", "-n", "machdep.cpu.brand_string"]
        return subprocess.run(command, capture_output=True, text=True, check=True).stdout.strip()
    for line in Path("/proc/cpuinfo").read_text().splitlines():
        if line.startswith("model name"):
            return line.partition(":")[2].strip()
    return platform.machine()
