"""bugscout's Device protocol, backed by plain adb plus the harness's fast screen reader."""

from __future__ import annotations

from bugscout.device import AdbDevice, UiDumpError

from ..android.droid import Device as Droid
from ..android.droid import _HelperReader


class DroidDevice(AdbDevice):
    """AdbDevice with screen dumps through the Artemis accessibility helper (~0.05 s instead of
    ~2 s, and it works while the screen animates). Falls back to uiautomator when the helper is
    missing. `.droid` exposes the harness device library for scenario passes."""

    def __init__(self, serial: str | None = None, adb_path: str | None = None, use_helper: bool = True):
        super().__init__(serial=serial, adb_path=adb_path)
        self.droid = Droid(serial, use_helper=use_helper)
        self._reader = _HelperReader(self.droid) if use_helper else None
        self.helper_reads = 0
        self.fallback_reads = 0

    def launch(self, package: str) -> None:
        # bugscout launches with `monkey`, which on emulators without hardware keys exits 251
        # and does not start the app. Resolve the launcher activity and use `am start -W`.
        self.droid.launch(package, wait=0)

    def dump_ui(self) -> str:
        if self._reader is not None:
            try:
                xml = self._reader.dump_xml()
                if "<hierarchy" in xml:
                    self.helper_reads += 1
                    return xml
            except Exception:  # noqa: BLE001 - helper unavailable: keep exploring with uiautomator
                self._reader = None
        self.fallback_reads += 1
        try:
            return super().dump_ui()
        except UiDumpError:
            raise
