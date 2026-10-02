"""Coverage and the "still needs a person" checklist.

Coverage compares the activities the app declares in its manifest (read from the installed APK
with aapt2) with the ones exploration reached. Everything automation could not do or judge is
written to manual_checklist.md, so the run is honest about what it did NOT replace.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

ANDROID_NS_NAME = re.compile(r'A: http://schemas\.android\.com/apk/res/android:name\([^)]*\)="([^"]+)"')


def _aapt2() -> str | None:
    sdk = Path(os.environ.get("ANDROID_HOME", Path.home() / "Library/Android/sdk"))
    tools = sorted((sdk / "build-tools").glob("*/aapt2"))
    return str(tools[-1]) if tools else None


def declared_activities(serial: str | None, package: str) -> list[str]:
    """Activity class names from the installed APK's manifest ([] when it cannot be read)."""
    adb = ["adb"] + (["-s", serial] if serial else [])
    aapt2 = _aapt2()
    path = subprocess.run(adb + ["shell", "pm", "path", package], capture_output=True, text=True).stdout
    paths = [l.split(":", 1)[1].strip() for l in path.splitlines() if l.startswith("package:") and l.endswith(".apk")]
    # Installed apps: <dir>/base.apk plus split APKs. System apps: /product/app/<Name>/<Name>.apk.
    apk = next((p for p in paths if p.endswith("/base.apk")), paths[0] if paths else None)
    if not (aapt2 and apk):
        return []
    with tempfile.TemporaryDirectory() as tmp:
        local = os.path.join(tmp, "base.apk")
        if subprocess.run(adb + ["pull", apk, local], capture_output=True).returncode != 0:
            return []
        tree = subprocess.run([aapt2, "dump", "xmltree", "--file", "AndroidManifest.xml", local],
                              capture_output=True, text=True).stdout
    names, in_activity = [], False
    for line in tree.splitlines():
        stripped = line.strip()
        if stripped.startswith("E: "):
            in_activity = stripped.startswith(("E: activity ", "E: activity-alias "))
        elif in_activity and (m := ANDROID_NS_NAME.search(stripped)):
            name = m.group(1)
            names.append(package + name if name.startswith(".") else name)
            in_activity = False
    return sorted(set(names))


def report(package: str, graph, declared: list[str], skipped: list[str], findings, spec, perf_metrics: dict | None) -> dict:
    reached = sorted({info.activity for info in graph.screens.values() if info.activity})
    short = lambda a: a.rsplit(".", 1)[-1]
    reached_short = {short(a) for a in reached}
    unreached = [a for a in declared if short(a) not in reached_short]
    titles = {info.title for info in graph.screens.values() if info.title}
    missing = [t for t in spec.must_reach if t not in titles]
    no_controls = [info.title or short(info.activity) for sig, info in graph.screens.items()
                   if not [a for a in graph.candidates.get(sig, {}).values() if a.kind != "back"]]
    unconfirmed = [f"{f.title} ({f.rule})" for f in findings if f.status != "confirmed"]
    pct = round(100 * (len(declared) - len(unreached)) / len(declared)) if declared else None
    return {"declared_activities": len(declared), "reached_activities": len(reached),
            "activity_coverage_pct": pct, "unreached_activities": unreached, "screens": len(graph.screens),
            "must_reach_missing": missing, "screens_without_controls": no_controls,
            "skipped_for_safety": skipped, "unconfirmed_findings": unconfirmed, "performance": perf_metrics}


def checklist_markdown(package: str, cov: dict) -> str:
    def section(title: str, items: list[str], why: str) -> str:
        if not items:
            return f"## {title}\nNothing here.\n"
        return f"## {title}\n{why}\n\n" + "\n".join(f"- [ ] {i}" for i in items) + "\n"

    pct = f"{cov['activity_coverage_pct']}%" if cov["activity_coverage_pct"] is not None else "unknown"
    parts = [
        f"# Manual testing still needed: {package}\n",
        f"Automated exploration reached {cov['reached_activities']} of {cov['declared_activities']} declared "
        f"activities ({pct}) and {cov['screens']} screens. Everything below is what it could not do or judge.\n",
        section("Screens never reached", [a.rsplit('.', 1)[-1] for a in cov["unreached_activities"]],
                "Often behind a login, a deep link, a notification, or more steps than the run had. Test by hand, "
                "or add credentials / a must_reach entry to the app spec and run again."),
        section("Required screens the run did not reach", cov["must_reach_missing"],
                "Listed in the app spec's must_reach."),
        section("Not tested for safety", cov["skipped_for_safety"],
                "Buy, pay, delete, send and similar controls are never tapped unless --sandbox is given."),
        section("Screens with nothing to tap (canvas, game, video, web content)", cov["screens_without_controls"],
                "No accessible controls: check these visually."),
        section("Seen once, not confirmed", cov["unconfirmed_findings"],
                "Did not reproduce on replay: possibly flaky; worth a look."),
        "## Always a person's call\n"
        "- [ ] Visual design and UX: does it look and feel right?\n"
        "- [ ] Business rules not written in the app spec (prices, totals, permissions, data shown)\n"
        "- [ ] OTP, captcha, biometrics, payments and real-money flows\n"
        "- [ ] Other devices, OS versions, languages and right-to-left layouts\n",
    ]
    return "\n".join(parts)
