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


def layout_issues(items: list[dict], screen_width: int) -> list[tuple[str, str, list[str]]]:
    """Deterministic layout problems on one screen. `items`: dicts with bounds (x1, y1, x2, y2),
    text, clickable, editable and label. Returns (rule, detail, labels) tuples:
      overlapping_controls  two tappable controls cover each other (one tap could hit either)
      offscreen_control     a tappable control sticks out past the screen edge
      truncated_text        visible text cut off with an ellipsis
    """
    out = []
    taps = [i for i in items if i["clickable"] and i["bounds"][2] > i["bounds"][0] and i["bounds"][3] > i["bounds"][1]]

    def area(b):
        return max(0, b[2] - b[0]) * max(0, b[3] - b[1])

    def contains(a, b):
        return a[0] <= b[0] and a[1] <= b[1] and a[2] >= b[2] and a[3] >= b[3]

    for n, a in enumerate(taps):
        for b in taps[n + 1:]:
            A, B = a["bounds"], b["bounds"]
            if contains(A, B) or contains(B, A):
                continue                       # nested: a row and the button inside it
            ix = max(0, min(A[2], B[2]) - max(A[0], B[0])) * max(0, min(A[3], B[3]) - max(A[1], B[1]))
            if ix and ix / max(1, min(area(A), area(B))) > 0.3:
                out.append(("overlapping_controls", f'"{a["label"]}" and "{b["label"]}" overlap', [a["label"], b["label"]]))
    for i in taps:
        x1, _, x2, _ = i["bounds"]
        if x1 < -4 or x2 > screen_width + 4:
            out.append(("offscreen_control", f'"{i["label"]}" extends past the screen edge', [i["label"]]))
    for i in items:
        t = (i["text"] or "").rstrip()
        if not i["editable"] and len(t) > 3 and (t.endswith("\u2026") or t.endswith("...")):
            out.append(("truncated_text", f'text cut off: "{t[:60]}"', [t[:60]]))
    return out


def is_interesting(e: Element) -> bool:
    x1, y1, x2, y2 = e.bounds
    return (x2 > x1 and y2 > y1) and bool(e.text or e.desc or e.clickable or e.resource_id.endswith(("edit", "input")))


HELPER_PACKAGE = "com.artemis.helper"
HELPER_DEVICE_PORT = 18888


class _HelperReader:
    """Reads the screen through the Artemis accessibility helper (installed on the device by
    `artemis helper install`): ~0.05 s per read instead of ~2 s for `uiautomator dump`, and it
    also works on screens that never go idle (timers, video, animations). It shares Artemis'
    session token file, so both can use the helper at the same time."""

    def __init__(self, device: "Device"):
        self.device = device
        self.port: int | None = None
        self.token_pushed = False

    @staticmethod
    def token() -> str:
        import secrets
        import tempfile
        path = os.path.join(tempfile.gettempdir(), "artemis", "helper-token", "session.token")
        try:
            text = open(path).read().strip()
            if re.fullmatch(r"[0-9a-f]{32,128}", text):
                return text
        except OSError:
            pass
        token = secrets.token_hex(24)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(token)
        return token

    def _port(self) -> int:
        if self.port:
            return self.port
        serial = self.device.serial_number()
        listing = subprocess.run([self.device.adb, "forward", "--list"], capture_output=True, text=True, timeout=10).stdout
        for line in listing.splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[0] == serial and parts[2] == f"tcp:{HELPER_DEVICE_PORT}":
                self.port = int(parts[1].removeprefix("tcp:"))
                return self.port
        out = subprocess.run(self.device._cmd("forward", "tcp:0", f"tcp:{HELPER_DEVICE_PORT}"),
                             capture_output=True, text=True, timeout=10).stdout.strip()
        self.port = int(out)
        return self.port

    def _push_token(self) -> None:
        subprocess.run(self.device._cmd("shell", "am", "broadcast", "-n", f"{HELPER_PACKAGE}/.TokenReceiver",
                                        "-a", f"{HELPER_PACKAGE}.SET_TOKEN", "--es", "token", self.token()),
                       capture_output=True, timeout=15)
        self.token_pushed = True

    def dump_xml(self) -> str:
        import urllib.error
        import urllib.request
        for attempt in range(2):
            req = urllib.request.Request(f"http://127.0.0.1:{self._port()}/dump_xml",
                                         headers={"X-Artemis-Token": self.token()})
            try:
                return urllib.request.urlopen(req, timeout=8).read().decode("utf-8")
            except urllib.error.HTTPError as e:
                if e.code == 401 and attempt == 0:  # helper restarted or never got the token
                    self._push_token()
                    continue
                raise
        raise RuntimeError("helper rejected the session token")


class Device:
    def __init__(self, serial: str | None = None, adb: str = "adb", use_helper: bool | None = None):
        self.serial = serial or os.environ.get("ANDROID_SERIAL")
        self.adb = adb
        if use_helper is None:
            use_helper = os.environ.get("DROID_USE_HELPER", "1") != "0"
        self._helper = _HelperReader(self) if use_helper else None

    def serial_number(self) -> str:
        if not self.serial:
            self.serial = subprocess.run([self.adb, "get-serialno"], capture_output=True, text=True,
                                         timeout=10).stdout.strip()
        return self.serial

    # ── low level ──────────────────────────────────────────────────────────────────────
    def _cmd(self, *args: str) -> list[str]:
        return [self.adb, *(["-s", self.serial] if self.serial else []), *args]

    def shell(self, command: str, timeout: float = 30) -> str:
        proc = subprocess.run(self._cmd("shell", command), capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError(f"adb shell {command!r} failed: {proc.stderr.strip() or proc.stdout.strip()}")
        return proc.stdout

    def dump(self, retries: int = 3) -> list[Element]:
        if self._helper is not None:
            try:
                return parse_hierarchy(self._helper.dump_xml())
            except Exception:  # noqa: BLE001 - helper missing or unreachable: use uiautomator
                self._helper = None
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
            actual, wanted = actual.strip().casefold(), wanted.strip().casefold()
            return wanted in actual if contains else actual == wanted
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

    def search_web(self, query: str, package: str = "com.android.chrome") -> None:
        """Open the Google results page for exactly `query`. A fresh `_t` parameter makes every
        call a new navigation, so an offline search can never be answered from a cached tab."""
        from urllib.parse import quote_plus
        url = f"https://www.google.com/search?q={quote_plus(query)}&_t={time.time_ns()}"
        self.open_url(url, package)

    # ── app lifecycle ──────────────────────────────────────────────────────────────────
    def force_stop(self, package: str) -> None:
        """Like Settings > Force stop: kills the app and all its services, alarms are cancelled."""
        self.shell(f"am force-stop {package}")

    def kill_in_background(self, package: str) -> None:
        """Simulate the system killing a backgrounded app to reclaim memory (process death).
        Only works while the app is NOT in the foreground: call send_to_background() first."""
        self.shell(f"am kill {package}")

    def crash(self, package: str) -> None:
        """Make the app crash (Android 12+), to test crash recovery."""
        self.shell(f"am crash {package}")

    def pid(self, package: str) -> int | None:
        out = subprocess.run(self._cmd("shell", f"pidof {package}"), capture_output=True, text=True, timeout=15).stdout
        return int(out.split()[0]) if out.strip() else None

    def is_running(self, package: str) -> bool:
        return self.pid(package) is not None

    def wait_process(self, package: str, running: bool = True, timeout: float = 10) -> None:
        deadline = time.time() + timeout
        while self.is_running(package) != running:
            if time.time() > deadline:
                raise AssertionError(f"{package} is {'not ' if running else 'still '}running after {timeout}s")
            time.sleep(0.3)

    def send_to_background(self) -> None:
        self.press("home")
        time.sleep(0.5)

    def bring_to_foreground(self, package: str) -> None:
        """Return to the app's existing task (what tapping it in Recents does)."""
        self.launch(package)

    def services(self, package: str) -> list[dict]:
        """Running services of an app: [{"name": ".FooService", "foreground": bool}, ...]."""
        out = self.shell(f"dumpsys activity services {package}")
        found, current = [], None
        for line in out.splitlines():
            m = re.search(r"\* ServiceRecord\{\S+ u\d+ ([\w.]+)/([\w.$]+)\}", line)
            if m and m.group(1) == package:
                current = {"name": m.group(2), "foreground": False}
                found.append(current)
            elif current is not None and "isForeground=true" in line:
                current["foreground"] = True
        return found

    def wait_service(self, package: str, name: str = "", foreground: bool | None = None,
                     running: bool = True, timeout: float = 10) -> None:
        """Wait until a service whose name contains `name` is (or, running=False, is no longer)
        running; foreground=True also requires it to be a foreground service."""
        deadline = time.time() + timeout
        while True:
            match = [s for s in self.services(package) if name in s["name"]
                     and (foreground is None or s["foreground"] == foreground)]
            if bool(match) == running:
                return
            if time.time() > deadline:
                state = self.services(package)
                raise AssertionError(f"service {name or '(any)'} of {package} "
                                     f"{'never started' if running else 'still running'} within {timeout}s; "
                                     f"running services: {state}")
            time.sleep(0.5)

    # ── power and background limits ───────────────────────────────────────────────────
    def set_doze(self, enabled: bool) -> None:
        """Force the device into (or out of) Doze idle mode, as after a long time unplugged."""
        if enabled:
            self.shell("dumpsys battery unplug")
            self.shell("dumpsys deviceidle force-idle")
        else:
            self.shell("dumpsys deviceidle unforce")
            self.shell("dumpsys battery reset")

    def set_background_restricted(self, package: str, restricted: bool) -> None:
        """Settings > Battery > Restricted: the app may not run in the background."""
        self.shell(f"cmd appops set {package} RUN_ANY_IN_BACKGROUND {'ignore' if restricted else 'allow'}")

    def make_idle(self, package: str) -> None:
        """Apply Android's background execution limits now instead of after ~1 minute in the
        background: the system stops the app's background (non-foreground) services."""
        self.shell(f"am make-uid-idle {package}")

    def trim_memory(self, package: str, level: str = "RUNNING_CRITICAL") -> None:
        self.shell(f"am send-trim-memory {package} {level}")

    def reset_conditions(self, packages: tuple[str, ...] = ()) -> None:
        """Undo every condition a test may have set: network on, no Doze, no restrictions."""
        self.set_airplane_mode(False)
        self.set_doze(False)
        self.rotate(False)
        self.set_dark_mode(False)
        self.set_font_scale(1.0)
        for pkg in packages:
            self.set_background_restricted(pkg, False)
        self.wait_online()

    def hide_keyboard(self) -> None:
        self.shell("input keyevent 111")  # KEYCODE_ESCAPE closes the IME without leaving the screen

    def rotate(self, landscape: bool) -> None:
        """Fix the screen orientation (auto-rotate off). rotate(False) restores portrait."""
        self.shell("settings put system accelerometer_rotation 0")
        self.shell(f"settings put system user_rotation {1 if landscape else 0}")
        time.sleep(1.0)

    def current_activity(self) -> str:
        # `|| true`: during a transition no activity is resumed and grep exits 1; that means "none yet"
        out = self.shell("dumpsys activity activities | grep -E 'mResumedActivity|topResumedActivity' || true")
        m = re.search(r"([a-zA-Z0-9_.]+)/([a-zA-Z0-9_.$]+)", out)
        if not m:
            return ""
        pkg, act = m.groups()
        return pkg + act if act.startswith(".") else act

    def wait_activity(self, activity: str, timeout: float = 10) -> None:
        """Wait until the resumed activity's class name ends with `activity`."""
        deadline = time.time() + timeout
        while not self.current_activity().endswith(activity):
            if time.time() > deadline:
                raise AssertionError(f"activity {activity} not in front after {timeout}s "
                                     f"(front: {self.current_activity() or 'unknown'})")
            time.sleep(0.3)

    # ── display and permission conditions ─────────────────────────────────────────────
    def set_dark_mode(self, enabled: bool) -> None:
        self.shell(f"cmd uimode night {'yes' if enabled else 'no'}")
        time.sleep(0.8)

    def set_font_scale(self, scale: float) -> None:
        """Settings > Display > Font size. 1.0 is default; 1.3 is the common "Largest" setting."""
        self.shell(f"settings put system font_scale {scale}")
        time.sleep(0.8)

    def requested_permissions(self, package: str) -> list[str]:
        out = self.shell(f"dumpsys package {package}")
        block = out.split("requested permissions:", 1)[-1].split("install permissions:", 1)[0]
        return sorted(set(re.findall(r"(android\.permission\.[A-Z_]+)", block)))

    def grant_runtime_permissions(self, package: str) -> None:
        """Grant every runtime permission the app asks for, as bugscout's reset does, so a test
        starts without permission dialogs. Install-time permissions just fail to grant; ignored."""
        for perm in self.requested_permissions(package):
            subprocess.run(self._cmd("shell", "pm", "grant", package, perm), capture_output=True, timeout=15)

    def revoke_runtime_permissions(self, package: str) -> None:
        for perm in self.requested_permissions(package):
            subprocess.run(self._cmd("shell", "pm", "revoke", package, perm), capture_output=True, timeout=15)

    def answer_permission_prompt(self, allow: bool, timeout: float = 2) -> bool:
        """If a system permission dialog is showing, tap Allow or Don't allow. True if one was answered."""
        words = ("While using the app", "Allow", "Only this time") if allow else ("Don\u2019t allow", "Don't allow", "Deny")
        deadline = time.time() + timeout
        while time.time() < deadline:
            if "permissioncontroller" in self.current_package():
                for w in words:
                    if self.tap_if_present(text=w, timeout=0.5):
                        return True
            time.sleep(0.3)
        return False

    # ── performance ───────────────────────────────────────────────────────────────────
    def cold_start_ms(self, package: str) -> int:
        """Force-stop, then time a launch to the first frame (am start -W TotalTime)."""
        self.force_stop(package)
        comp = self.shell(f"cmd package resolve-activity --brief -c android.intent.category.LAUNCHER {package}")
        comp = comp.strip().splitlines()[-1]
        out = self.shell(f"am start -W -n {comp}")
        m = re.search(r"TotalTime:\s*(\d+)", out)
        return int(m.group(1)) if m else -1

    def reset_frame_stats(self, package: str) -> None:
        self.shell(f"dumpsys gfxinfo {package} reset")

    def frame_stats(self, package: str) -> dict:
        """Frames rendered and janky frames since the last reset (dumpsys gfxinfo)."""
        out = self.shell(f"dumpsys gfxinfo {package}")
        total = re.search(r"Total frames rendered:\s*(\d+)", out)
        janky = re.search(r"Janky frames:\s*(\d+)", out)
        t, j = (int(total.group(1)) if total else 0), (int(janky.group(1)) if janky else 0)
        return {"frames": t, "janky": j, "janky_pct": round(100 * j / t, 1) if t else 0.0}

    def memory_mb(self, package: str) -> float:
        out = self.shell(f"dumpsys meminfo {package}")
        m = re.search(r"TOTAL PSS:\s*(\d+)", out) or re.search(r"^\s*TOTAL\s+(\d+)", out, re.M)
        return round(int(m.group(1)) / 1024, 1) if m else 0.0

    def layout_problems(self, package: str | None = None) -> list[tuple[str, str, list[str]]]:
        """layout_issues() for the current screen (overlaps, off-screen controls, cut-off text)."""
        items = [{"bounds": e.bounds, "text": e.text, "clickable": e.clickable,
                  "editable": "EditText" in e.cls, "label": e.label()}
                 for e in self.dump() if not package or e.package == package]
        return layout_issues(items, self.screen_size()[0])

    # ── accessibility checks (same rules as bugscout's oracles) ───────────────────────
    def density(self) -> int:
        m = re.search(r"(\d+)\s*$", self.shell("wm density").strip())
        return int(m.group(1)) if m else 420

    def unlabeled_controls(self, package: str | None = None) -> list[Element]:
        """Tappable controls a screen reader cannot name: no text, no description, no labelled child."""
        els = self.dump()
        out = []
        for e in els:
            if not e.clickable or (package and e.package != package) or e.text.strip() or e.desc.strip():
                continue
            x1, y1, x2, y2 = e.bounds
            inner = [c for c in els if c is not e and x1 <= c.bounds[0] and y1 <= c.bounds[1]
                     and c.bounds[2] <= x2 and c.bounds[3] <= y2 and (c.text.strip() or c.desc.strip())]
            if not inner and x2 > x1 and y2 > y1:
                out.append(e)
        return out

    def small_targets(self, min_dp: int = 32, package: str | None = None) -> list[Element]:
        """Tappable controls smaller than `min_dp` in either dimension."""
        px = min_dp * self.density() / 160
        return [e for e in self.dump() if e.clickable and (not package or e.package == package)
                and e.bounds[2] > e.bounds[0] and e.bounds[3] > e.bounds[1]
                and min(e.bounds[2] - e.bounds[0], e.bounds[3] - e.bounds[1]) < px]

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
