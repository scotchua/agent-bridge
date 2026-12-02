"""Conservative macOS resource sampling for the local queue runtime."""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import time
from typing import Callable

from .spool import ResourceSnapshot

CommandRunner = Callable[[list[str]], str]

# The operator's operating preference is intentionally aggressive: use the local
# machine first and tighten admission only after measured user-visible impact.
# Ten percent still leaves a hard memory-pressure stop, but does not reserve
# one fifth of unified memory before the worker may start.
MIN_MEMORY_FREE_PERCENT = 10.0


def system_runner(argv: list[str]) -> str:
    return subprocess.check_output(argv, text=True, stderr=subprocess.DEVNULL, timeout=2, shell=False)


def foundation_thermal_state() -> str:
    """Read NSProcessInfo.thermalState without compiling or third-party packages."""
    ctypes.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation")
    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    objc.objc_getClass.restype = ctypes.c_void_p
    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    objc.sel_registerName.restype = ctypes.c_void_p
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    send = objc.objc_msgSend
    send.restype = ctypes.c_void_p
    send.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    process = send(objc.objc_getClass(b"NSProcessInfo"), objc.sel_registerName(b"processInfo"))
    if not process:
        raise RuntimeError("NSProcessInfo unavailable")
    send.restype = ctypes.c_long
    return thermal_level_name(send(process, objc.sel_registerName(b"thermalState")))


def thermal_level_name(value: int) -> str:
    """Map NSProcessInfoThermalState to the admission vocabulary.

    Nominal (0) and fair (1) are both ``normal``: Apple defines fair as
    slightly elevated with no action needed, and a Mac doing ordinary work
    sits there for hours. Deferring on fair kept the local model idle while
    the machine was perfectly usable. Serious (2) and critical (3) defer.
    """
    if value in {0, 1}:
        return "normal"
    if value in {2, 3}:
        return "high"
    return "unknown"


class MacSampler:
    """Read only macOS status probes. Unknown data fails queue admission closed.

    macOS does not expose a stable, universal thermal-state command suitable for
    this service.  Supply a site-reviewed ``thermal_probe`` that returns
    ``normal`` only when it has fresh evidence; without one this sampler reports
    ``unknown``.  The foundation consequently defers bulk work (and conservatively
    interactive work) rather than pretending the device is cool.
    """

    def __init__(self, runner: CommandRunner = system_runner,
                 thermal_probe: Callable[[], str] | None = foundation_thermal_state,
                 cores_probe: Callable[[], int | None] = os.cpu_count,
                 clock: Callable[[], float] = time.time):
        self.runner, self.thermal_probe, self.cores_probe, self.clock = runner, thermal_probe, cores_probe, clock
        self.last_details: dict[str, object] = {}

    @staticmethod
    def _memory(text: str) -> str:
        match = re.search(r"memory\s+free\s+percentage:\s*(\d+(?:\.\d+)?)%", text, re.I)
        if not match:
            raise ValueError("memory_pressure output not recognized")
        return ("normal" if float(match.group(1)) >= MIN_MEMORY_FREE_PERCENT
                else "high")

    @staticmethod
    def _ac_power(text: str) -> bool:
        return bool(re.search(r"Now drawing from ['\"]AC Power['\"]", text))

    @staticmethod
    def _idle_seconds(text: str) -> float:
        match = re.search(r"[\"']?HIDIdleTime[\"']?\s*=\s*(\d+)", text)
        if not match:
            raise ValueError("ioreg output not recognized")
        return int(match.group(1)) / 1_000_000_000

    @staticmethod
    def _load(text: str) -> float:
        match = re.search(r"load averages?:\s*([0-9]+(?:\.[0-9]+)?)", text, re.I)
        if not match:
            raise ValueError("uptime output not recognized")
        return float(match.group(1))

    @staticmethod
    def _cpu_idle(text: str) -> float | None:
        """None on no match or on an unparseable captured number, never raises."""
        match = re.search(r"CPU usage:\s*[\d.]+%\s*user,\s*[\d.]+%\s*sys,\s*([\d.]+)%\s*idle", text, re.I)
        if not match:
            return None
        try:
            return float(match.group(1)) / 100.0
        except ValueError:
            return None

    def sample(self) -> ResourceSnapshot:
        memory = self.runner(["/usr/bin/memory_pressure", "-Q"])
        battery = self.runner(["/usr/bin/pmset", "-g", "batt"])
        idle = self.runner(["/usr/sbin/ioreg", "-c", "IOHIDSystem"])
        load = self.runner(["/usr/bin/uptime"])
        cores = self.cores_probe()
        thermal = self.thermal_probe() if self.thermal_probe else "unknown"
        if thermal not in {"normal", "high", "unknown"}:
            raise ValueError("thermal probe returned invalid state")
        self.last_details = {"load_1": self._load(load), "cpu_cores": int(cores or 0),
                             "thermal_source": "configured" if self.thermal_probe else "unavailable"}
        if self.last_details["cpu_cores"] <= 0:
            raise ValueError("invalid core count")
        # Best-effort secondary signal only: unlike the probes above, a failure here
        # must not fail the whole sample closed. It only ever widens admission (see
        # QueueCaps.min_cpu_idle_ratio), so losing it just falls back to the
        # load-ratio check that existed before it. Only the runner call (an
        # injected boundary with no fixed exception contract) is caught broadly;
        # _cpu_idle itself is provably exception-free, so a real bug there still
        # surfaces instead of being silently swallowed here.
        try:
            top_text = self.runner(["/usr/bin/top", "-l", "1", "-n", "0"])
        except Exception:
            top_text = None
        cpu_idle = self._cpu_idle(top_text) if top_text is not None else None
        return ResourceSnapshot(self.clock(), self._memory(memory), thermal,
                                self._ac_power(battery), self._idle_seconds(idle),
                                self.last_details["load_1"] / self.last_details["cpu_cores"],
                                cpu_idle)
