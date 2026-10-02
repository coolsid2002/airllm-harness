"""Performance pass: what a manual tester notices as "it feels slow".

  cold start   force-stop and launch 3 times; median time to first frame (am start -W TotalTime)
  jank         scroll the main screen and the screens with lists; share of janky frames (gfxinfo)
  memory       PSS after exploration (dumpsys meminfo)

Emulator numbers are slower than a recent phone, so thresholds are generous and every finding says
it was measured on this device. A finding needs two measurements over the threshold.
"""

from __future__ import annotations

import statistics

from bugscout.explorer import Finding

COLD_START_MS = 2500
JANK_PCT = 25.0
MIN_FRAMES = 30
MEMORY_MB = 400.0


def measure(device, package: str, scroll_rounds: int = 3) -> dict:
    d = device.droid
    starts = [d.cold_start_ms(package) for _ in range(3)]
    d.reset_frame_stats(package)
    for _ in range(scroll_rounds):
        d.scroll_down()
        d.scroll_up()
    frames = d.frame_stats(package)
    return {"cold_start_ms": [s for s in starts if s >= 0], "cold_start_median_ms": statistics.median(starts),
            "frames": frames, "memory_mb": d.memory_mb(package)}


def findings_from(first: dict, second: dict, device_name: str) -> list[Finding]:
    out = []

    def add(rule: str, severity: str, title: str, detail: str):
        out.append(Finding(id=f"P{len(out) + 1:02d}", rule=f"performance:{rule}", severity=severity, title=title,
                           detail=f"{detail} (measured on {device_name})", signature=f"performance|{rule}",
                           kind="performance", screen_sig="", trace=[], step=0, status="confirmed"))

    if min(first["cold_start_median_ms"], second["cold_start_median_ms"]) > COLD_START_MS:
        add("cold_start", "medium", "Slow cold start",
            f"median {first['cold_start_median_ms']:.0f} ms and {second['cold_start_median_ms']:.0f} ms "
            f"to first frame (limit {COLD_START_MS} ms)")
    f1, f2 = first["frames"], second["frames"]
    if f1["frames"] >= MIN_FRAMES and f2["frames"] >= MIN_FRAMES and min(f1["janky_pct"], f2["janky_pct"]) > JANK_PCT:
        add("jank", "medium", "Janky scrolling",
            f"{f1['janky_pct']}% and {f2['janky_pct']}% of frames janky while scrolling (limit {JANK_PCT}%)")
    if min(first["memory_mb"], second["memory_mb"]) > MEMORY_MB:
        add("memory", "low", "High memory use", f"{first['memory_mb']} MB PSS (limit {MEMORY_MB} MB)")
    return out


def run(device, package: str, device_name: str) -> tuple[list[Finding], dict]:
    first, second = measure(device, package), measure(device, package)
    return findings_from(first, second, device_name), {"first": first, "second": second}
