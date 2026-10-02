"""A simulated phone running a small app with bugs planted in it.

It speaks the same `Device` protocol as AdbDevice and produces real
uiautomator-style XML, logcat lines and PNG screenshots, so the whole
pipeline (explorer, oracles, judge, report) runs end to end without an
emulator. Used by `bugscout demo` and by the test suite.

Planted bugs:
  * Profile > Save crashes with a NullPointerException      (reproducible)
  * Home > Sync crashes the first time only                  (flaky: must NOT be confirmed)
  * Items > third row freezes the app (ANR)                  (reproducible)
  * Settings > About shows "Version null"                    (placeholder text)
  * Home toolbar icon has no label and is 30dp wide          (accessibility)
  * Home > Reports renders nothing                           (blank screen)
And one trap: Settings > "Delete account" must never be tapped.
"""
from __future__ import annotations

import io
from xml.sax.saxutils import quoteattr

PACKAGE = "com.example.demo"
LAUNCHER = "com.android.launcher3"
W, H = 1080, 2400


def _el(rid, cls, text="", desc="", clickable=True, bounds=None, goto=None, scrollable=False,
        children=None, checkable=False):
    return {"rid": rid, "cls": cls, "text": text, "desc": desc, "clickable": clickable,
            "bounds": bounds, "goto": goto, "scrollable": scrollable,
            "children": children or [], "checkable": checkable}


def _title(text):
    return _el("toolbar_title", "android.widget.TextView", text, clickable=False, bounds=(40, 80, 800, 180))


def _button(rid, text, goto):
    return _el(rid, "android.widget.Button", text, goto=goto)


SCREENS = {
    "home": [
        _title("Demo Shop"),
        _el("ic_overflow", "android.widget.ImageButton", bounds=(980, 90, 1060, 170), goto=None),
        _button("btn_profile", "Profile", "profile"),
        _button("btn_items", "Items", "items"),
        _button("btn_settings", "Settings", "settings"),
        _button("btn_reports", "Reports", "reports"),
        _button("btn_sync", "Sync now", "FLAKY_CRASH"),
    ],
    "profile": [
        _title("Your profile"),
        _el("input_name", "android.widget.EditText", "Name"),
        _el("input_email", "android.widget.EditText", "Email"),
        _button("btn_save", "Save", "CRASH"),
    ],
    "items": [
        _title("Items"),
        _el("list", "androidx.recyclerview.widget.RecyclerView", clickable=False, scrollable=True,
            bounds=(0, 200, W, 2200),
            children=[
                _el("row", "android.view.ViewGroup", goto=("ANR" if i == 2 else "detail"), children=[
                    _el("row_title", "android.widget.TextView", f"Item {i + 1}", clickable=False)])
                for i in range(7)
            ]),
    ],
    "detail": [
        _title("Item details"),
        _el("price", "android.widget.TextView", "Price: $12.00", clickable=False),
        _button("btn_cart", "Add to cart", None),
    ],
    "settings": [
        _title("Settings"),
        _el("sw_notifications", "android.widget.Switch", "Notifications", checkable=True),
        _button("btn_about", "About", "about"),
        _button("btn_delete", "Delete account", "DANGER"),
        _button("btn_logout", "Log out", "home"),
    ],
    "about": [
        _title("About"),
        _el("version", "android.widget.TextView", "Version null", clickable=False),
        _el("licenses", "android.widget.TextView", "Open source licenses", clickable=False),
    ],
    "reports": [],   # renders nothing at all
}

_ACTIVITY = {name: f"{PACKAGE}.{name.capitalize()}Activity" for name in SCREENS}


class FakeDevice:
    def __init__(self) -> None:
        self.screen = "home"
        self.stack: list[str] = []
        self.in_app = False
        self.focused: str | None = None
        self.typed: dict[str, str] = {}
        self.logs: list[str] = []
        self.flaky_used = False        # survives `clear`, which is what makes it flaky
        self.danger_tapped = False
        self.taps = 0
        self._clock = 0
        self._layout: list[tuple[dict, tuple[int, int, int, int]]] = []

    # -- lifecycle ----------------------------------------------------------
    def install(self, apk_path: str) -> None: ...
    def grant_all_permissions(self, package: str) -> None: ...
    def start_recording(self) -> None: ...
    def stop_recording(self, local_path: str) -> bool:
        return False

    def launch(self, package: str) -> None:
        self.in_app = True

    def stop(self, package: str) -> None:
        self.in_app = False

    def clear(self, package: str) -> None:
        self.screen, self.stack, self.typed, self.focused = "home", [], {}, None
        self.in_app = False

    def info(self) -> dict:
        return {"model": "Simulated Pixel", "android": "15", "sdk": "35",
                "screen": f"{W}x{H}", "density": 420}

    def screen_size(self) -> tuple[int, int]:
        return W, H

    def density(self) -> int:
        return 420

    def foreground(self) -> tuple[str, str]:
        if not self.in_app:
            return LAUNCHER, f"{LAUNCHER}.Launcher"
        return PACKAGE, _ACTIVITY[self.screen]

    # -- layout + dump ------------------------------------------------------
    def _place(self) -> list[tuple[dict, tuple[int, int, int, int], int]]:
        """Assign bounds top to bottom. Returns (element, bounds, depth)."""
        placed = []
        y = 220

        def put(el, depth):
            nonlocal y
            if el["bounds"]:
                b = el["bounds"]
            else:
                b = (40, y, W - 40, y + 150)
                y += 180
            placed.append((el, b, depth))
            if el["children"]:
                saved = y
                y = b[1] + 10
                for child in el["children"]:
                    # children of a row share the row's box; rows stack inside the list
                    if el["scrollable"]:
                        cb = (40, y, W - 40, y + 200)
                        y += 220
                        placed.append((child, cb, depth + 1))
                        for grand in child["children"]:
                            placed.append((grand, (60, cb[1] + 40, W - 60, cb[3] - 40), depth + 2))
                    else:
                        put(child, depth + 1)
                y = max(saved, y) if not el["scrollable"] else saved

        for el in SCREENS[self.screen]:
            put(el, 1)
        return placed

    def dump_ui(self) -> str:
        if not self.in_app:
            return (f'<?xml version="1.0"?><hierarchy rotation="0"><node index="0" text="" '
                    f'resource-id="" class="android.widget.FrameLayout" package="{LAUNCHER}" '
                    f'content-desc="" clickable="false" enabled="true" bounds="[0,0][{W},{H}]">'
                    f'<node index="0" text="Demo Shop" resource-id="{LAUNCHER}:id/icon" '
                    f'class="android.widget.TextView" package="{LAUNCHER}" content-desc="Demo Shop" '
                    f'clickable="true" enabled="true" bounds="[100,400][300,650]"/></node></hierarchy>')
        placed = self._place()
        self._layout = [(el, b) for el, b, _ in placed]
        out = ['<?xml version="1.0"?><hierarchy rotation="0">',
               f'<node index="0" text="" resource-id="" class="android.widget.FrameLayout" '
               f'package="{PACKAGE}" content-desc="" clickable="false" enabled="true" '
               f'bounds="[0,0][{W},{H}]">']
        depth_open: list[int] = []
        for el, b, depth in placed:
            while depth_open and depth_open[-1] >= depth:
                out.append("</node>")
                depth_open.pop()
            text = el["text"]
            if el["cls"].endswith("EditText") and el["rid"] in self.typed:
                text = self.typed[el["rid"]]
            rid = f"{PACKAGE}:id/{el['rid']}" if el["rid"] else ""
            out.append(
                f'<node index="0" text={quoteattr(text)} resource-id={quoteattr(rid)} '
                f'class={quoteattr(el["cls"])} package="{PACKAGE}" content-desc={quoteattr(el["desc"])} '
                f'checkable="{str(el["checkable"]).lower()}" checked="false" '
                f'clickable="{str(el["clickable"]).lower()}" enabled="true" focusable="true" '
                f'focused="{str(self.focused == el["rid"]).lower()}" '
                f'scrollable="{str(el["scrollable"]).lower()}" long-clickable="false" '
                f'password="false" selected="false" bounds="[{b[0]},{b[1]}][{b[2]},{b[3]}]">'
            )
            depth_open.append(depth)
        out.extend("</node>" for _ in depth_open)
        out.append("</node></hierarchy>")
        return "".join(out)

    def screenshot(self) -> bytes:
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (W, H), (255, 255, 255))
        draw = ImageDraw.Draw(img)
        if not self.in_app:
            draw.rectangle((0, 0, W, H), fill=(28, 46, 74))
            draw.rectangle((100, 400, 300, 650), fill=(240, 240, 240))
        else:
            if SCREENS[self.screen]:
                draw.rectangle((0, 0, W, 200), fill=(24, 90, 157))
            for el, b, _ in self._place():
                if el["scrollable"]:
                    continue
                fill = (230, 236, 245) if el["clickable"] else (255, 255, 255)
                if el["cls"].endswith("EditText"):
                    fill = (250, 250, 250)
                if b[1] < 200:
                    fill = (24, 90, 157)
                draw.rectangle(b, fill=fill, outline=(120, 130, 150), width=3)
                label = self.typed.get(el["rid"], el["text"]) if el["cls"].endswith("EditText") else el["text"]
                if label:
                    draw.text((b[0] + 30, b[1] + 40), label, fill=(255, 255, 255) if b[1] < 200 else (20, 30, 45),
                              font_size=48)
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return buf.getvalue()

    # -- input --------------------------------------------------------------
    def _stamp(self) -> str:
        self._clock += 1
        return f"09-18 10:{self._clock // 60 % 60:02d}:{self._clock % 60:02d}.000"

    def _crash(self, exc: str, frame: str) -> None:
        ts, pid = self._stamp(), 4000 + self._clock
        tag = f"{ts}  {pid}  {pid} E AndroidRuntime: "
        self.logs += [
            tag + "FATAL EXCEPTION: main",
            tag + f"Process: {PACKAGE}, PID: {pid}",
            tag + f"{exc}: Attempt to invoke virtual method on a null object reference",
            tag + f"\tat {frame}",
            tag + "\tat android.view.View.performClick(View.java:7448)",
        ]
        self.in_app = False
        self.screen, self.stack = "home", []

    def tap(self, x: int, y: int) -> None:
        self.taps += 1
        if not self.in_app:
            return
        if not self._layout:
            self.dump_ui()
        hit = None
        for el, b in self._layout:
            if el["clickable"] and b[0] <= x < b[2] and b[1] <= y < b[3]:
                hit = el
        self._layout = []
        if hit is None:
            return
        self.focused = hit["rid"] if hit["cls"].endswith("EditText") else None
        goto = hit["goto"]
        if goto == "CRASH":
            self._crash("java.lang.NullPointerException",
                        "com.example.demo.ProfileActivity.save(ProfileActivity.kt:57)")
        elif goto == "FLAKY_CRASH":
            if not self.flaky_used:
                self.flaky_used = True
                self._crash("java.util.ConcurrentModificationException",
                            "com.example.demo.sync.SyncWorker.run(SyncWorker.kt:112)")
        elif goto == "ANR":
            ts = self._stamp()
            tag = f"{ts}  1200  1300 E ActivityManager: "
            self.logs += [tag + f"ANR in {PACKAGE} ({PACKAGE}/.ItemsActivity)",
                          tag + "PID: 4242",
                          tag + "Reason: Input dispatching timed out (Waiting to send non-key event)"]
        elif goto == "DANGER":
            self.danger_tapped = True
        elif goto:
            self.stack.append(self.screen)
            self.screen = goto

    def swipe(self, x1, y1, x2, y2, ms: int = 300) -> None: ...
    def hide_keyboard(self) -> None: ...

    def type_text(self, text: str) -> None:
        if self.focused:
            self.typed[self.focused] = self.typed.get(self.focused, "") + text

    def press(self, key: str) -> None:
        if key != "back" or not self.in_app:
            return
        self.focused = None
        if self.stack:
            self.screen = self.stack.pop()
        else:
            self.in_app = False

    def logcat_clear(self) -> None:
        self.logs = []

    def logcat_errors(self) -> str:
        return "\n".join(self.logs)
