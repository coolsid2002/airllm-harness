"""Device layer: a thin wrapper over plain `adb`.

It is deliberately dependency-free. Everything above this file talks to the
`Device` protocol, so you can later swap in uiautomator2, DroidRun's Portal
or a cloud device API without touching the explorer or the judge.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import time
from typing import Protocol

PERMISSION_PACKAGES = (
    "com.android.permissioncontroller",
    "com.google.android.permissioncontroller",
    "com.android.packageinstaller",
    "com.google.android.packageinstaller",
)

_KEYS = {"back": "KEYCODE_BACK", "home": "KEYCODE_HOME", "enter": "KEYCODE_ENTER"}


class DeviceError(RuntimeError):
    pass


class UiDumpError(DeviceError):
    pass


class Device(Protocol):
    def install(self, apk_path: str) -> None: ...
    def launch(self, package: str) -> None: ...
    def stop(self, package: str) -> None: ...
    def clear(self, package: str) -> None: ...
    def grant_all_permissions(self, package: str) -> None: ...
    def foreground(self) -> tuple[str, str]: ...          # (package, activity)
    def dump_ui(self) -> str: ...
    def screenshot(self) -> bytes: ...
    def screen_size(self) -> tuple[int, int]: ...
    def density(self) -> int: ...
    def tap(self, x: int, y: int) -> None: ...
    def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int = 300) -> None: ...
    def type_text(self, text: str) -> None: ...
    def press(self, key: str) -> None: ...
    def hide_keyboard(self) -> None: ...
    def logcat_clear(self) -> None: ...
    def logcat_errors(self) -> str: ...
    def start_recording(self) -> None: ...
    def stop_recording(self, local_path: str) -> bool: ...
    def info(self) -> dict: ...


class AdbDevice:
    REMOTE_XML = "/sdcard/bugscout_ui.xml"
    REMOTE_MP4 = "/sdcard/bugscout_rec.mp4"

    def __init__(self, serial: str | None = None, adb_path: str | None = None):
        self.adb = adb_path or shutil.which("adb") or "adb"
        self.serial = serial
        self._size: tuple[int, int] | None = None
        self._density: int | None = None
        self._rec: subprocess.Popen | None = None
        self._perms: dict[str, list[str]] = {}

    # -- plumbing -----------------------------------------------------------
    def _cmd(self, *args: str) -> list[str]:
        base = [self.adb]
        if self.serial:
            base += ["-s", self.serial]
        return base + list(args)

    def _run(self, *args: str, timeout: float = 30, binary: bool = False):
        try:
            proc = subprocess.run(self._cmd(*args), capture_output=True, timeout=timeout)
        except FileNotFoundError as exc:
            raise DeviceError(
                "adb not found. Install Android platform-tools and put adb on your PATH."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise DeviceError(f"adb {' '.join(args[:3])} timed out after {timeout}s") from exc
        if binary:
            return proc.stdout
        return (proc.stdout + proc.stderr).decode("utf-8", errors="replace")

    def shell(self, command: str, timeout: float = 30) -> str:
        return self._run("shell", command, timeout=timeout)

    def check_connected(self) -> None:
        out = self._run("get-state", timeout=10)
        if "device" not in out:
            raise DeviceError(
                "No device. Start an emulator (or plug in a phone with USB debugging) "
                f"and check `adb devices`. adb said: {out.strip()}"
            )

    def prepare(self) -> None:
        """Turn off animations: faster runs and far fewer failed UI dumps."""
        for name in ("window_animation_scale", "transition_animation_scale", "animator_duration_scale"):
            self.shell(f"settings put global {name} 0")

    # -- app lifecycle ------------------------------------------------------
    def install(self, apk_path: str) -> None:
        if not os.path.exists(apk_path):
            raise DeviceError(f"APK not found: {apk_path}")
        # -r replace, -g grant runtime permissions, -t allow test-only builds
        out = self._run("install", "-r", "-g", "-t", apk_path, timeout=300)
        if "Success" not in out:
            out = self._run("install", "-r", apk_path, timeout=300)   # very old devices lack -g/-t
        if "Success" not in out:
            raise DeviceError(f"Install failed: {out.strip()[-400:]}")

    def third_party_packages(self) -> set[str]:
        out = self.shell("pm list packages -3")
        return {line.split(":", 1)[1].strip() for line in out.splitlines() if line.startswith("package:")}

    def launch(self, package: str) -> None:
        self.shell(f"monkey -p {shlex.quote(package)} -c android.intent.category.LAUNCHER 1")

    def stop(self, package: str) -> None:
        self.shell(f"am force-stop {shlex.quote(package)}")

    def clear(self, package: str) -> None:
        self.shell(f"pm clear {shlex.quote(package)}")

    def grant_all_permissions(self, package: str) -> None:
        """`pm clear` revokes runtime permissions, so grant them back."""
        if package not in self._perms:
            out = self.shell(f"dumpsys package {shlex.quote(package)}", timeout=60)
            perms: list[str] = []
            capture = False
            for line in out.splitlines():
                stripped = line.strip()
                if stripped == "requested permissions:":
                    capture = True
                    continue
                if capture:
                    if stripped.endswith(":") or not stripped:
                        break
                    perms.append(stripped.split(":", 1)[0])
            self._perms[package] = [p for p in perms if p.startswith("android.permission.")]
        grants = "; ".join(f"pm grant {shlex.quote(package)} {shlex.quote(p)} 2>/dev/null"
                           for p in self._perms[package])
        if grants:
            self.shell(grants, timeout=60)   # non-runtime permissions refuse; that is fine

    # -- looking ------------------------------------------------------------
    _RESUMED_RE = re.compile(
        r"(?:mResumedActivity|topResumedActivity|ResumedActivity)[:=]\s*ActivityRecord\{\S+\s+\S+\s+([\w.]+)/([\w.$]+)"
    )
    _FOCUS_RE = re.compile(r"mCurrentFocus=Window\{\S+\s+\S+\s+([\w.]+)/([\w.$]+)")

    def foreground(self) -> tuple[str, str]:
        out = self.shell("dumpsys window | grep -E 'mCurrentFocus'")
        m = self._FOCUS_RE.search(out)
        if not m:
            out = self.shell("dumpsys activity activities | grep -E 'ResumedActivity'")
            m = self._RESUMED_RE.search(out)
        if not m:
            return "", ""
        package, activity = m.group(1), m.group(2)
        if activity.startswith("."):
            activity = package + activity
        return package, activity

    def dump_ui(self, retries: int = 3) -> str:
        last = ""
        for _ in range(retries):
            out = self.shell(f"uiautomator dump {self.REMOTE_XML}", timeout=25)
            if "dumped to" in out.lower():
                xml = self._run("exec-out", "cat", self.REMOTE_XML, timeout=20)
                if "<hierarchy" in xml:
                    return xml[xml.index("<?xml") if "<?xml" in xml else xml.index("<hierarchy"):]
            last = out
            time.sleep(0.7)  # usually "could not get idle state" while something animates
        raise UiDumpError(last.strip() or "uiautomator dump failed")

    def screenshot(self) -> bytes:
        data = self._run("exec-out", "screencap", "-p", timeout=20, binary=True)
        if not data.startswith(b"\x89PNG"):
            raise DeviceError("screencap did not return a PNG")
        return data

    def screen_size(self) -> tuple[int, int]:
        if self._size is None:
            found = re.findall(r"(\d+)x(\d+)", self.shell("wm size"))
            self._size = (int(found[-1][0]), int(found[-1][1])) if found else (1080, 1920)
        return self._size

    def density(self) -> int:
        if self._density is None:
            found = re.findall(r"density:\s*(\d+)", self.shell("wm density"))
            self._density = int(found[-1]) if found else 420
        return self._density

    # -- acting -------------------------------------------------------------
    def tap(self, x: int, y: int) -> None:
        self.shell(f"input tap {int(x)} {int(y)}")

    def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int = 300) -> None:
        self.shell(f"input swipe {int(x1)} {int(y1)} {int(x2)} {int(y2)} {int(ms)}")

    def type_text(self, text: str) -> None:
        # `input text` wants %s for spaces and only handles ASCII reliably.
        safe = text.encode("ascii", errors="ignore").decode("ascii").replace(" ", "%s")
        if safe:
            self.shell(f"input text {shlex.quote(safe)}")

    def press(self, key: str) -> None:
        self.shell(f"input keyevent {_KEYS.get(key, key)}")

    def hide_keyboard(self) -> None:
        out = self.shell("dumpsys input_method | grep -E 'mInputShown'")
        if "mInputShown=true" in out:
            self.press("back")  # with the keyboard up, back only closes the keyboard

    # -- evidence -----------------------------------------------------------
    def logcat_clear(self) -> None:
        self._run("logcat", "-b", "all", "-c", timeout=15)

    def logcat_errors(self) -> str:
        return self._run("logcat", "-d", "-v", "threadtime", "-b", "crash", "-b", "main",
                         "-b", "system", "*:E", timeout=30)

    def start_recording(self) -> None:
        self.stop_recording("")  # make sure nothing is left running
        self.shell(f"rm -f {self.REMOTE_MP4}")
        self._rec = subprocess.Popen(
            self._cmd("shell", "screenrecord", "--time-limit", "170", "--bit-rate", "2000000",
                      self.REMOTE_MP4),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        time.sleep(0.8)

    def stop_recording(self, local_path: str) -> bool:
        if self._rec is None:
            return False
        # SIGINT lets screenrecord finish writing the mp4; killing adb would corrupt it.
        self.shell("pkill -INT screenrecord || kill -2 $(pidof screenrecord)")
        try:
            self._rec.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self._rec.kill()
        self._rec = None
        if not local_path:
            return False
        time.sleep(1.0)
        self._run("pull", self.REMOTE_MP4, local_path, timeout=120)
        return os.path.exists(local_path) and os.path.getsize(local_path) > 1024

    def info(self) -> dict:
        def prop(name: str) -> str:
            return self.shell(f"getprop {name}").strip()
        w, h = self.screen_size()
        return {
            "model": prop("ro.product.model"),
            "android": prop("ro.build.version.release"),
            "sdk": prop("ro.build.version.sdk"),
            "screen": f"{w}x{h}",
            "density": self.density(),
        }


def package_from_apk(apk_path: str) -> str | None:
    """Ask aapt2/aapt for the package name, if the build-tools are around."""
    candidates = [shutil.which("aapt2"), shutil.which("aapt")]
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    if sdk:
        tools = os.path.join(sdk, "build-tools")
        if os.path.isdir(tools):
            for version in sorted(os.listdir(tools), reverse=True):
                for name in ("aapt2", "aapt", "aapt2.exe", "aapt.exe"):
                    path = os.path.join(tools, version, name)
                    if os.path.exists(path):
                        candidates.append(path)
    for tool in filter(None, candidates):
        try:
            out = subprocess.run([tool, "dump", "badging", apk_path], capture_output=True,
                                 timeout=60).stdout.decode("utf-8", errors="replace")
        except (OSError, subprocess.TimeoutExpired):
            continue
        m = re.search(r"package: name='([^']+)'", out)
        if m:
            return m.group(1)
    return None
