"""Everything the explorer and the judge both do to a device.

Keeping this shared is what makes replay trustworthy: the judge handles
permission prompts, stray apps and keyboards in exactly the same way the
explorer did, so a recorded path means the same thing both times.
"""
from __future__ import annotations

import io
import os
import time
from dataclasses import dataclass

from .actions import Action
from .config import Config
from .device import PERMISSION_PACKAGES, Device, UiDumpError
from .oracles import RawFinding, parse_logcat
from .ui import Screen, parse_screen

_ALLOW_IDS = ("permission_allow_foreground_only_button", "permission_allow_button",
              "permission_allow_one_time_button")
_ALLOW_TEXT = ("while using the app", "allow", "only this time")


@dataclass
class Observation:
    screen: Screen
    png: bytes
    shot: str          # path of the saved thumbnail, relative to the run dir
    jpeg: bytes


class Session:
    def __init__(self, device: Device, cfg: Config, run_dir: str, sleep=time.sleep):
        self.device = device
        self.cfg = cfg
        self.run_dir = run_dir
        self.sleep = sleep
        self.shots_dir = os.path.join(run_dir, "shots")
        os.makedirs(self.shots_dir, exist_ok=True)
        self._shot_n = 0
        self._seen_events: set[str] = set()
        self.resets = 0
        self.actions_done = 0

    # -- lifecycle ----------------------------------------------------------
    def reset(self) -> None:
        """Back to a factory-fresh app: every recorded path starts from here."""
        pkg = self.cfg.package
        self.device.stop(pkg)
        self.device.clear(pkg)
        self.device.grant_all_permissions(pkg)
        self.device.logcat_clear()
        self.device.launch(pkg)
        self.resets += 1
        self.sleep(self.cfg.settle_s * 2.5)
        self.ensure_in_app()

    # -- looking ------------------------------------------------------------
    def observe(self, tag: str = "") -> Observation:
        package, activity = self.device.foreground()
        try:
            xml = self.device.dump_ui()
        except UiDumpError:
            xml = "<hierarchy/>"   # animation or video playing; pixels still tell us something
        screen = parse_screen(xml, package=package, activity=activity,
                              target_package=self.cfg.package,
                              screen_size=self.device.screen_size())
        png = self.device.screenshot()
        shot, jpeg = self._save_thumb(png, tag)
        return Observation(screen, png, shot, jpeg)

    def _save_thumb(self, png: bytes, tag: str) -> tuple[str, bytes]:
        from PIL import Image
        self._shot_n += 1
        name = f"{self._shot_n:04d}{'_' + tag if tag else ''}.jpg"
        img = Image.open(io.BytesIO(png)).convert("RGB")
        if img.width > 540:
            img = img.resize((540, int(img.height * 540 / img.width)))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=78)
        data = buf.getvalue()
        with open(os.path.join(self.shots_dir, name), "wb") as fh:
            fh.write(data)
        return os.path.join("shots", name), data

    # -- acting -------------------------------------------------------------
    def perform(self, action: Action, screen: Screen) -> bool:
        """Execute `action` on the current screen. False if its control is gone."""
        d = self.device
        if action.kind == "back":
            d.press("back")
        else:
            el = screen.find(action.key, action.ordinal, action.group, action.row)
            if el is None:
                return False
            x, y = el.bounds.clipped(screen.width, screen.height).center
            action.x, action.y = x, y
            if action.kind == "tap":
                d.tap(x, y)
            elif action.kind == "type":
                d.tap(x, y)
                self.sleep(0.4)
                d.type_text(action.text)
                self.sleep(0.3)
                d.hide_keyboard()
            elif action.kind == "scroll":
                b = el.bounds.clipped(screen.width, screen.height)
                top, bottom = b.y1 + int(b.height * 0.25), b.y1 + int(b.height * 0.75)
                if action.direction == "up":
                    top, bottom = bottom, top
                d.swipe(x, bottom, x, top, 350)
            else:
                return False
        self.actions_done += 1
        self.sleep(self.cfg.settle_s)
        return True

    def poll_events(self) -> list[RawFinding]:
        """Crashes and ANRs for our package since the last poll."""
        fresh = []
        for f in parse_logcat(self.device.logcat_errors(), self.cfg.package):
            if f.uid and f.uid in self._seen_events:
                continue
            self._seen_events.add(f.uid)
            fresh.append(f)
        return fresh

    def ensure_in_app(self) -> bool:
        """Deal with permission prompts, system dialogs and stray apps."""
        pkg = self.cfg.package
        for attempt in range(5):
            current, _ = self.device.foreground()
            if current == pkg:
                return True
            if current in PERMISSION_PACKAGES:
                if not self._tap_allow():
                    self.device.press("back")
            elif attempt < 2 and current:
                self.device.press("back")      # browser, share sheet, crash dialog...
            else:
                self.device.launch(pkg)
            self.sleep(self.cfg.settle_s)
        return self.device.foreground()[0] == pkg

    def _tap_allow(self) -> bool:
        try:
            screen = parse_screen(self.device.dump_ui(), target_package=None,
                                  screen_size=self.device.screen_size())
        except UiDumpError:
            return False
        buttons = [e for e in screen.elements if e.clickable and e.enabled]
        for wanted in _ALLOW_IDS:
            for e in buttons:
                if e.res_id.endswith(wanted):
                    self.device.tap(*e.bounds.center)
                    return True
        for wanted in _ALLOW_TEXT:
            for e in buttons:
                if e.text.strip().lower() == wanted:
                    self.device.tap(*e.bounds.center)
                    return True
        return False
