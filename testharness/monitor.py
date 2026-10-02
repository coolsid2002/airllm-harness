"""Live CPU / GPU / memory view of a test session, and per-run usage recording. No sudo needed.

GPU utilization comes from the IOAccelerator performance counters (`ioreg`), the same source
Activity Monitor's GPU History uses. CPU and memory come from psutil, grouped by role so you
can see which part of the setup is doing the work.
"""

from __future__ import annotations

import ctypes
import json
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil

# (label, pattern matched against the process command line), first match wins
GROUPS = [
    ("emulator", re.compile(r"qemu-system")),
    ("vision model", re.compile(r"vlm_server\.py|mlx_vlm\.server")),
    ("local agent", re.compile(r"testharness(\.cli)?\b.*\brun\b|bin/testharness .*run")),
    ("artemis", re.compile(r"artemis\.main|mcp_server|artemis/\.venv")),
    ("mcp helpers", re.compile(r"testharness\.servers\.")),
    ("mirror", re.compile(r"\bscrcpy\b")),
]
_GPU_RE = re.compile(r'"(Device|Renderer) Utilization %"=(\d+)')
SHELLS = {"zsh", "bash", "sh", "fish", "dash"}


class _RusageV0(ctypes.Structure):
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [(n, ctypes.c_uint64) for n in (
        "user_time", "system_time", "pkg_idle_wkups", "interrupt_wkups", "pageins", "wired_size",
        "resident_size", "phys_footprint", "proc_start_abstime", "proc_exit_abstime")]


try:
    _libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
except OSError:
    _libproc = None


def footprint_mb(proc: psutil.Process) -> float:
    """Activity Monitor's "Memory" figure. Unlike RSS it includes GPU (Metal) allocations, which
    is where model weights live on Apple silicon."""
    if _libproc is not None:
        info = _RusageV0()
        if _libproc.proc_pid_rusage(proc.pid, 0, ctypes.byref(info)) == 0:
            return info.phys_footprint / 2**20
    return proc.memory_info().rss / 2**20


def gpu_utilization() -> dict[str, int]:
    try:
        out = subprocess.run(["ioreg", "-r", "-d", "1", "-c", "IOAccelerator"], capture_output=True,
                             text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return {k.lower(): int(v) for k, v in _GPU_RE.findall(out)}


class Sampler:
    """Keeps psutil Process objects between samples so per-process CPU % is measured over the interval."""

    def __init__(self):
        self._procs: dict[int, psutil.Process] = {}
        psutil.cpu_percent(None)

    def _group_of(self, proc: psutil.Process) -> str | None:
        try:
            if proc.name() in SHELLS:  # wrapper shells quote these commands; count the real process
                return None
            cmd = " ".join(proc.cmdline())
        except (psutil.Error, OSError):
            return None
        return next((label for label, pat in GROUPS if pat.search(cmd)), None)

    def sample(self) -> dict:
        groups = {label: {"cpu": 0.0, "mem_mb": 0.0, "n": 0} for label, _ in GROUPS}
        alive = set()
        for proc in psutil.process_iter(["pid"]):
            label = self._group_of(proc)
            if not label:
                continue
            pid = proc.pid
            alive.add(pid)
            p = self._procs.setdefault(pid, proc)
            try:
                cpu = p.cpu_percent(None)
                mem = footprint_mb(p)
            except (psutil.Error, OSError):
                continue
            g = groups[label]
            g["cpu"] += cpu
            g["mem_mb"] += mem
            g["n"] += 1
        for pid in list(self._procs):
            if pid not in alive:
                del self._procs[pid]
        vm = psutil.virtual_memory()
        gpu = gpu_utilization()
        return {
            "t": round(time.time(), 2),
            "gpu": gpu.get("device"),
            "gpu_renderer": gpu.get("renderer"),
            "cpu": psutil.cpu_percent(None),  # whole machine, 0-100
            "mem_used_gb": round((vm.total - vm.available) / 2**30, 2),
            "mem_total_gb": round(vm.total / 2**30, 1),
            "groups": {k: {"cpu": round(v["cpu"], 1), "mem_mb": round(v["mem_mb"])}
                       for k, v in groups.items() if v["n"]},
        }


class Recorder:
    """Background thread that appends a sample every `interval` seconds to a JSONL file."""

    def __init__(self, path: Path, interval: float = 2.0):
        self.path = path
        self.interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=5)

    def _loop(self):
        sampler = Sampler()
        with self.path.open("a") as f:
            while not self._stop.wait(self.interval):
                try:
                    f.write(json.dumps(sampler.sample()) + "\n")
                    f.flush()
                except Exception:  # noqa: BLE001 - monitoring must never break a run
                    pass


def _bar(pct: float | None, width: int) -> str:
    if pct is None:
        return "n/a".ljust(width)
    filled = int(round(width * max(0.0, min(pct, 100.0)) / 100))
    return "█" * filled + "░" * (width - filled)


def live(interval: float = 1.0, record: Path | None = None) -> None:
    """Redraw a usage panel every `interval` seconds until Ctrl-C."""
    sampler = Sampler()
    out = record.open("a") if record else None
    cores = psutil.cpu_count() or 1
    peak = {"gpu": 0, "cpu": 0.0}
    try:
        while True:
            time.sleep(interval)
            s = sampler.sample()
            if out:
                out.write(json.dumps(s) + "\n")
                out.flush()
            peak["gpu"] = max(peak["gpu"], s["gpu"] or 0)
            peak["cpu"] = max(peak["cpu"], s["cpu"])
            width = max(10, min(40, shutil.get_terminal_size((80, 20)).columns - 40))
            lines = [
                f"testharness monitor  ·  {time.strftime('%H:%M:%S')}  ·  Ctrl-C to quit",
                "",
                f"GPU  {_bar(s['gpu'], width)} {s['gpu'] if s['gpu'] is not None else '-':>3}%   peak {peak['gpu']}%",
                f"CPU  {_bar(s['cpu'], width)} {s['cpu']:>3.0f}%   peak {peak['cpu']:.0f}%  ({cores} cores)",
                f"RAM  {_bar(100 * s['mem_used_gb'] / s['mem_total_gb'], width)} "
                f"{s['mem_used_gb']:.1f} / {s['mem_total_gb']:.0f} GB",
                "",
                f"  {'process group':<14} {'CPU (of 1 core)':>16} {'memory':>10}",
            ]
            for label, _ in GROUPS:
                g = s["groups"].get(label)
                if g:
                    lines.append(f"  {label:<14} {g['cpu']:>15.0f}% {g['mem_mb'] / 1024:>8.1f} GB")
            if not s["groups"]:
                lines.append("  (nothing from the test setup is running)")
            lines += ["", "GPU work from the vision model and the local agent shows in the GPU bar, not as CPU."]
            sys.stdout.write("\033[H\033[2J" + "\n".join(lines) + "\n")
            sys.stdout.flush()
    except KeyboardInterrupt:
        print()
    finally:
        if out:
            out.close()
