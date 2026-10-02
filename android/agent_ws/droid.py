"""droid.py — dependency-free Android UI test helper over adb (copied next to generated tests).

Locate elements dynamically (text / resource-id / content-desc) and fall back to the coordinates
verified during exploration when a dynamic lookup fails:

    def test_login(device):
        device.launch("com.example.app")
        device.tap(id="com.example.app:id/username", fallback=(540, 820))
        device.type_text("demo@example.com")
        device.tap(text="Sign in", fallback=(540, 1490))
        device.wait_for(text="Welcome", timeout=15)
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass

_BOUNDS = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")
KEYCODES = {"back": 4, "home": 3, "enter": 66, "tab": 61, "delete": 67, "menu": 82, "app_switch": 187}


@dataclass
class Element:
    text: str
    resource_id: str
    desc: str
    cls: str
    package: str
    bounds: tuple[int, int, int, int]
    clickable: bool
    enabled: bool
    focused: bool
    checked: bool

    @property
    def center(self) -> tuple[int, int]:
        x1, y1, x2, y2 = self.bounds
        return (x1 + x2) // 2, (y1 + y2) // 2

    def label(self) -> str:
        return self.text or self.desc or self.resource_id.rsplit("/", 1)[-1]

    def compact(self) -> str:
        """One short line per element: what a model needs to target it, nothing more."""
        parts = []
        if self.text:
            parts.append(f'text="{self.text[:60]}"')
        if self.desc and self.desc != self.text:
            parts.append(f'desc="{self.desc[:60]}"')
        if self.resource_id:
            parts.append(f"id={self.resource_id}")
        parts.append(self.cls.rsplit(".", 1)[-1])
        flags = [f for f, on in (("click", self.clickable), ("focused", self.focused), ("checked", self.checked),
                                 ("disabled", not self.enabled)) if on]
        x, y = self.center
        return " ".join(parts) + f" @({x},{y})" + (f" [{','.join(flags)}]" if flags else "")


def parse_hierarchy(xml: str) -> list[Element]:
    start = xml.find("<?xml")
    if start == -1:
        start = xml.find("<hierarchy")
    end = xml.rfind("</hierarchy>")
    if start == -1 or end == -1:
        raise RuntimeError(f"no UI hierarchy in uiautomator output: {xml[:200]!r}")
    root = ET.fromstring(xml[start:end + len("</hierarchy>")])
    out = []
    for node in root.iter("node"):
        m = _BOUNDS.match(node.get("bounds", ""))
        if not m:
            continue
        a = node.get
        out.append(Element(
            text=a("text", ""), resource_id=a("resource-id", ""), desc=a("content-desc", ""),
            cls=a("class", ""), package=a("package", ""), bounds=tuple(int(g) for g in m.groups()),
            clickable=a("clickable") == "true", enabled=a("enabled") != "false",
            focused=a("focused") == "true", checked=a("checked") == "true",
        ))
    return out


def is_interesting(e: Element) -> bool:
    x1, y1, x2, y2 = e.bounds
    return (x2 > x1 and y2 > y1) and bool(e.text or e.desc or e.clickable or e.resource_id.endswith(("edit", "input")))


class Device:
    def __init__(self, serial: str | None = None, adb: str = "adb"):
        self.serial = serial or os.environ.get("ANDROID_SERIAL")
        self.adb = adb

    # ── low level ──────────────────────────────────────────────────────────────────────
    def _cmd(self, *args: str) -> list[str]:
        return [self.adb, *(["-s", self.serial] if self.serial else []), *args]

    def shell(self, command: str, timeout: float = 30) -> str:
        proc = subprocess.run(self._cmd("shell", command), capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError(f"adb shell {command!r} failed: {proc.stderr.strip() or proc.stdout.strip()}")
        return proc.stdout

    def dump(self, retries: int = 3) -> list[Element]:
        last = None
        for _ in range(retries):
            proc = subprocess.run(self._cmd("exec-out", "uiautomator", "dump", "/dev/tty"),
                                  capture_output=True, text=True, timeout=30)
            if "</hierarchy>" in proc.stdout:
                return parse_hierarchy(proc.stdout)
            last = proc.stdout + proc.stderr  # usually "could not get idle state" mid-animation
            time.sleep(0.7)
        raise RuntimeError(f"uiautomator dump failed: {last.strip()[:300]}")

    def elements(self) -> list[Element]:
        return [e for e in self.dump() if is_interesting(e)]

    # ── finding ────────────────────────────────────────────────────────────────────────
    @staticmethod
    def _matches(e: Element, text, id, desc, contains) -> bool:
        def eq(actual: str, wanted: str) -> bool:
            return wanted.lower() in actual.lower() if contains else actual == wanted
        if id is not None and not (e.resource_id == id or e.resource_id.endswith("/" + id)):
            return False
        if text is not None and not eq(e.text, text):
            return False
        if desc is not None and not eq(e.desc, desc):
            return False
        return True

    def find(self, text: str | None = None, id: str | None = None, desc: str | None = None,
             contains: bool = False) -> Element | None:
        if text is None and id is None and desc is None:
            raise ValueError("give at least one of text=, id=, desc=")
        for e in self.dump():
            if self._matches(e, text, id, desc, contains):
                return e
        return None

    def wait_for(self, text: str | None = None, id: str | None = None, desc: str | None = None,
                 contains: bool = False, timeout: float = 10, interval: float = 0.2) -> Element:
        deadline = time.time() + timeout
        while True:
            e = self.find(text, id, desc, contains)
            if e:
                return e
            if time.time() > deadline:
                visible = ", ".join(sorted({x.label() for x in self.elements() if x.label()})[:25])
                raise AssertionError(f"timed out after {timeout}s waiting for text={text!r} id={id!r} "
                                     f"desc={desc!r}; visible: {visible}")
            time.sleep(interval)

    def wait_gone(self, text: str | None = None, id: str | None = None, desc: str | None = None,
                  contains: bool = False, timeout: float = 10) -> None:
        deadline = time.time() + timeout
        while self.find(text, id, desc, contains):
            if time.time() > deadline:
                raise AssertionError(f"still visible after {timeout}s: text={text!r} id={id!r} desc={desc!r}")
            time.sleep(0.5)

    def exists(self, text: str | None = None, id: str | None = None, desc: str | None = None,
               contains: bool = False) -> bool:
        return self.find(text, id, desc, contains) is not None

    # ── actions ────────────────────────────────────────────────────────────────────────
    def tap_xy(self, x: int, y: int) -> None:
        self.shell(f"input tap {x} {y}")

    def tap(self, text: str | None = None, id: str | None = None, desc: str | None = None,
            contains: bool = False, fallback: tuple[int, int] | None = None, timeout: float = 10) -> None:
        """Dynamic-first: wait for the element and tap its centre. Coordinate-fallback: if it never
        appears and `fallback` was given, tap those (exploration-verified) coordinates instead."""
        try:
            e = self.wait_for(text, id, desc, contains, timeout=timeout)
        except AssertionError:
            if fallback is None:
                raise
            self.tap_xy(*fallback)
            return
        self.tap_xy(*e.center)

    def tap_if_present(self, text: str | None = None, id: str | None = None, desc: str | None = None,
                       contains: bool = False, timeout: float = 3) -> bool:
        """For screens that only sometimes appear (first-run, sign-in, permission prompts): tap the
        element if it shows up within `timeout`, otherwise do nothing. Never uses coordinates."""
        try:
            e = self.wait_for(text, id, desc, contains, timeout=timeout)
        except AssertionError:
            return False
        self.tap_xy(*e.center)
        return True

    def text_of(self, text: str | None = None, id: str | None = None, desc: str | None = None,
                contains: bool = False, timeout: float = 10) -> str:
        """The current text of an element (e.g. Chrome's address bar: id="com.android.chrome:id/url_bar")."""
        return self.wait_for(text, id, desc, contains, timeout=timeout).text

    def submit_text(self, text: str) -> None:
        """Type into the focused field and press ENTER, so exactly this text is submitted.
        (Tapping an autocomplete row instead submits a different query.)"""
        self.type_text(text)
        self.press("enter")

    def long_press(self, x: int, y: int, ms: int = 800) -> None:
        self.shell(f"input swipe {x} {y} {x} {y} {ms}")

    def swipe(self, x1: int, y1: int, x2: int, y2: int, ms: int = 300) -> None:
        self.shell(f"input swipe {x1} {y1} {x2} {y2} {ms}")

    def scroll_down(self) -> None:
        w, h = self.screen_size()
        self.swipe(w // 2, int(h * 0.75), w // 2, int(h * 0.3))

    def scroll_up(self) -> None:
        w, h = self.screen_size()
        self.swipe(w // 2, int(h * 0.3), w // 2, int(h * 0.75))

    def type_text(self, text: str) -> None:
        """Type into the focused field. adb's `input text` needs spaces as %s and shell quoting."""
        for i, chunk in enumerate(text.split("\n")):
            if i:
                self.press("enter")
            if chunk:
                self.shell("input text " + shlex.quote(chunk.replace(" ", "%s")))

    def press(self, key: str | int) -> None:
        self.shell(f"input keyevent {KEYCODES.get(key, key) if isinstance(key, str) else key}")

    # ── apps ───────────────────────────────────────────────────────────────────────────
    def launch(self, package: str, activity: str | None = None, wait: float = 0.5) -> None:
        """Start an app at its launcher activity. (`monkey` is avoided: it exits non-zero on
        emulators without physical keys even when the launch worked.)"""
        if not activity:
            out = self.shell(f"cmd package resolve-activity --brief -c android.intent.category.LAUNCHER {package}")
            component = out.strip().splitlines()[-1] if out.strip() else ""
            if "/" not in component:
                raise RuntimeError(f"no launcher activity found for {package} (is it installed?)")
        else:
            component = f"{package}/{activity}"
        self.shell(f"am start -W -n {component}")
        time.sleep(wait)

    def stop(self, package: str) -> None:
        self.shell(f"am force-stop {package}")

    def clear_data(self, package: str) -> None:
        self.shell(f"pm clear {package}")

    def open_url(self, url: str, package: str | None = None) -> None:
        """Open a URL (or deep link) directly with a VIEW intent: one deterministic command
        instead of navigating there through the UI."""
        pkg = f" -p {package}" if package else ""
        self.shell(f"am start -W -a android.intent.action.VIEW -d {shlex.quote(url)}{pkg}")

    # ── network ────────────────────────────────────────────────────────────────────────
    def set_airplane_mode(self, enabled: bool) -> None:
        """Turn all radios (Wi-Fi and mobile data) off or on. No root needed (Android 11+)."""
        self.shell(f"cmd connectivity airplane-mode {'enable' if enabled else 'disable'}")

    def is_online(self, host: str = "8.8.8.8") -> bool:
        proc = subprocess.run(self._cmd("shell", f"ping -c 1 -W 2 {host} >/dev/null 2>&1 && echo up || echo down"),
                              capture_output=True, text=True, timeout=15)
        return proc.stdout.strip() == "up"

    def wait_online(self, timeout: float = 30) -> None:
        deadline = time.time() + timeout
        while not self.is_online():
            if time.time() > deadline:
                raise AssertionError(f"device still has no internet after {timeout}s")
            time.sleep(1)

    def wait_offline(self, timeout: float = 15) -> None:
        deadline = time.time() + timeout
        while self.is_online():
            if time.time() > deadline:
                raise AssertionError(f"device still online after {timeout}s")
            time.sleep(1)

    def current_package(self) -> str:
        out = self.shell("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'")
        m = re.search(r"([a-zA-Z0-9_.]+)/[a-zA-Z0-9_.$]+", out)
        return m.group(1) if m else ""

    def screen_size(self) -> tuple[int, int]:
        m = re.search(r"(\d+)x(\d+)", self.shell("wm size").splitlines()[-1])
        return int(m.group(1)), int(m.group(2))

    def screenshot(self, path: str) -> str:
        with open(path, "wb") as f:
            subprocess.run(self._cmd("exec-out", "screencap", "-p"), stdout=f, check=True, timeout=30)
        return path
