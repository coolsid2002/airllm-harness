"""Extra screen oracles plugged into bugscout: layout problems and the app spec's forbidden text.

bugscout's explorer and judge both call `check_screen` from their own module namespace, so
installing a wrapper there means the new rules are found during exploration AND re-checked by the
judge on replay (nothing is reported unless it shows up twice), with no fork of bugscout.
"""

from __future__ import annotations

from contextlib import contextmanager

import bugscout.explorer
import bugscout.judge
from bugscout.oracles import RawFinding, check_screen as bugscout_check_screen

from ..android.droid import layout_issues
from .spec import AppSpec

LAYOUT_SEVERITY = {"overlapping_controls": "medium", "offscreen_control": "medium", "truncated_text": "low"}
LAYOUT_TITLES = {"overlapping_controls": "Tappable controls overlap",
                 "offscreen_control": "A control sticks out past the screen edge",
                 "truncated_text": "Text is cut off"}


def _items(screen, package: str) -> list[dict]:
    return [{"bounds": (e.bounds.x1, e.bounds.y1, e.bounds.x2, e.bounds.y2), "text": e.text,
             "clickable": e.clickable or e.checkable, "editable": e.editable,
             "label": e.label or e.desc or e.res_id.rsplit("/", 1)[-1]}
            for e in screen.elements if (e.pkg or package) == package]


def layout_findings(screen, package: str) -> list[RawFinding]:
    out = []
    for rule, detail, labels in layout_issues(_items(screen, package), screen.width or 1080):
        out.append(RawFinding(rule=rule, severity=LAYOUT_SEVERITY[rule], title=LAYOUT_TITLES[rule], detail=detail,
                              signature=f"{rule}|{screen.activity}|{'|'.join(sorted(labels))}", kind="screen",
                              elements=labels))
    return out


def spec_findings(screen, package: str, spec: AppSpec) -> list[RawFinding]:
    texts = [e.text for e in screen.elements if (e.pkg or package) == package] + \
            [e.desc for e in screen.elements if (e.pkg or package) == package]
    return [RawFinding(rule="forbidden_text", severity="high", title="Text the spec forbids is on screen",
                       detail=f'"{text[:80]}" matches /{pattern}/',
                       signature=f"forbidden_text|{screen.activity}|{pattern}|{text[:40]}", kind="screen",
                       elements=[text[:80]])
            for pattern, text in spec.forbidden_hits(texts)]


def combined_check(spec: AppSpec):
    def check(screen, cfg, density, seen):
        raws = bugscout_check_screen(screen, cfg, density, seen)
        if screen.package == cfg.package:
            raws += layout_findings(screen, cfg.package) + spec_findings(screen, cfg.package, spec)
        return raws
    return check


@contextmanager
def installed(spec: AppSpec):
    """Use the combined oracle in bugscout's explorer and judge for the duration of a run."""
    check = combined_check(spec)
    saved = bugscout.explorer.check_screen, bugscout.judge.check_screen
    bugscout.explorer.check_screen = bugscout.judge.check_screen = check
    try:
        yield check
    finally:
        bugscout.explorer.check_screen, bugscout.judge.check_screen = saved
