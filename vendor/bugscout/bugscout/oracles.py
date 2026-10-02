"""Oracles decide what counts as a bug when nobody gave us a spec.

The bar for v0 is precision, not recall: every rule here should be something
a developer would look at and say "yes, that's broken". Anything fuzzier
belongs behind the LLM visual oracle, which is opt-in and clearly labelled.
"""
from __future__ import annotations

import io
import re
from collections import Counter
from dataclasses import dataclass, field

from .config import Config
from .ui import Element, Screen, short_class, short_id

SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}


@dataclass
class RawFinding:
    rule: str
    severity: str
    title: str
    detail: str
    signature: str                 # dedup + "is it the same bug?" on replay
    kind: str                      # "event" (caused by an action) or "screen" (visible state)
    uid: str = ""                  # unique id of the log event, to avoid double counting
    elements: list[str] = field(default_factory=list)


# ==========================================================================
# Event oracles: read logcat after every action
# ==========================================================================
_LINE_RE = re.compile(
    r"^(\d\d-\d\d \d\d:\d\d:\d\d\.\d+)\s+(\d+)\s+(\d+)\s+([VDIWEF])\s+(.*?)\s*:\s(.*)$"
)
_EXC_RE = re.compile(r"^(?:Caused by: )?([\w.$]+(?:Exception|Error|Throwable)[\w.$]*)(?::\s*(.*))?$")
_FRAME_RE = re.compile(r"^\s*at\s+([\w.$<>]+)\(([^)]*)\)")


def parse_logcat(text: str, package: str) -> list[RawFinding]:
    rows = []
    for line in text.splitlines():
        m = _LINE_RE.match(line)
        if m:
            rows.append(m.groups())  # ts, pid, tid, level, tag, msg
    findings: list[RawFinding] = []
    findings += _java_crashes(rows, package)
    findings += _native_crashes(rows, package)
    findings += _anrs(rows, package)
    return findings


def _java_crashes(rows, package: str) -> list[RawFinding]:
    out = []
    i = 0
    while i < len(rows):
        ts, pid, _tid, _lvl, tag, msg = rows[i]
        if tag == "AndroidRuntime" and msg.startswith("FATAL EXCEPTION"):
            block = [msg]
            j = i + 1
            while j < len(rows) and rows[j][4] == "AndroidRuntime" and rows[j][1] == pid and len(block) < 80:
                if rows[j][5].startswith("FATAL EXCEPTION"):
                    break
                if rows[j][5] != block[-1]:          # some devices log each line twice
                    block.append(rows[j][5])
                j += 1
            i = j
            if not any(f"Process: {package}" in b for b in block):
                continue
            exc_type = "UnknownException"
            for b in block:
                m = _EXC_RE.match(b.strip())
                if m:  # keep overwriting: the last "Caused by" is the root cause
                    exc_type = m.group(1)
            frames = [m.group(1) + "(" + m.group(2) + ")" for b in block if (m := _FRAME_RE.match(b))]
            prefix = ".".join(package.split(".")[:2])
            app_frame = next((f for f in frames if f.startswith(prefix)), frames[0] if frames else "")
            out.append(RawFinding(
                rule="crash", severity="critical", kind="event",
                title=f"App crashes with {short_class(exc_type)}",
                detail="\n".join(block[:40]),
                signature=f"crash|{exc_type}|{app_frame}",
                uid=f"{ts}|{pid}|java",
            ))
        else:
            i += 1
    return out


def _native_crashes(rows, package: str) -> list[RawFinding]:
    out = []
    for i, (ts, pid, _tid, _lvl, tag, msg) in enumerate(rows):
        if tag == "DEBUG" and f">>> {package} <<<" in msg:
            block = [r[5] for r in rows[i:i + 40] if r[4] == "DEBUG"]
            sig = next((re.search(r"signal \d+ \((\w+)\)", b) for b in block if "signal " in b), None)
            frame = next((b for b in block if re.match(r"\s*#00\s", b)), "")
            lib = re.search(r"(/\S+\.so)", frame)
            signal = sig.group(1) if sig else "SIGNAL"
            out.append(RawFinding(
                rule="crash", severity="critical", kind="event",
                title=f"App crashes in native code ({signal})",
                detail="\n".join(block[:30]),
                signature=f"crash|native|{signal}|{lib.group(1) if lib else ''}",
                uid=f"{ts}|{pid}|native",
            ))
    return out


def _anrs(rows, package: str) -> list[RawFinding]:
    out = []
    for i, (ts, pid, _tid, _lvl, tag, msg) in enumerate(rows):
        if tag == "ActivityManager" and msg.startswith(f"ANR in {package}"):
            block = [r[5] for r in rows[i:i + 8] if r[4] == "ActivityManager"]
            reason = next((b.split("Reason:", 1)[1].strip() for b in block if "Reason:" in b), "")
            activity = re.search(r"\(([^)]+)\)", msg)
            out.append(RawFinding(
                rule="anr", severity="high", kind="event",
                title="App stops responding (ANR)",
                detail="\n".join(block),
                signature=f"anr|{activity.group(1) if activity else ''}|{re.sub(r'[0-9]+', '#', reason)[:60]}",
                uid=f"{ts}|{pid}|anr",
            ))
    return out


# ==========================================================================
# Screen oracles: look at what is on screen right now
# ==========================================================================
_PLACEHOLDERS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"(?<![\w.])null(?![\w.])"), "the literal word 'null'"),
    (re.compile(r"\bundefined\b"), "the literal word 'undefined'"),
    (re.compile(r"\bNaN\b"), "'NaN' (a failed number calculation)"),
    (re.compile(r"\[object Object\]"), "'[object Object]'"),
    (re.compile(r"%(\d+\$)?[sd@]"), "an unfilled format placeholder"),
    (re.compile(r"\{\{\s*[\w.]+\s*\}\}|\$\{[\w.]+\}|(?<!\w)\{\d\}"), "an unfilled template placeholder"),
    (re.compile(r"lorem ipsum", re.I), "lorem ipsum filler text"),
    (re.compile(r"\b(?:java|kotlin|android|androidx)\.[\w.]+(?:Exception|Error)\b"), "a raw exception name"),
    (re.compile(r"@string/|\bR\.string\."), "a raw string resource key"),
    (re.compile(r"^(TextView|New Text|Hello World!|Hello blank fragment)$"), "default template text"),
]
_MAX_LABEL_LEN = 80   # only judge labels, not paragraphs of user content


def check_placeholders(screen: Screen, package: str) -> list[RawFinding]:
    hits: list[tuple[str, str]] = []
    for e in screen.texts(package):
        if e.editable:
            continue
        for value in (e.text, e.desc):
            if not value or len(value) > _MAX_LABEL_LEN:
                continue
            for pattern, what in _PLACEHOLDERS:
                if pattern.search(value):
                    hits.append((value, what))
                    break
    if not hits:
        return []
    value, what = hits[0]
    lines = [f'"{v}" contains {w}' for v, w in hits[:8]]
    return [RawFinding(
        rule="placeholder_text", severity="medium", kind="screen",
        title=f'Screen shows unfinished text: "{value[:50]}"',
        detail="\n".join(lines),
        signature="placeholder_text|" + "|".join(sorted({re.sub(r"[0-9]", "#", v)[:40] for v, _ in hits})),
        elements=[v for v, _ in hits],
    )]


def _describe(e: Element) -> str:
    rid = short_id(e.res_id)
    b = e.bounds
    return f"{short_class(e.cls)}{' #' + rid if rid else ''} at ({b.x1},{b.y1})-({b.x2},{b.y2})"


def check_accessibility(screen: Screen, cfg: Config, density: int, seen: set[str]) -> list[RawFinding]:
    """`seen` holds element keys already reported, so a toolbar icon that is on
    every screen is reported once, not forty times."""
    out: list[RawFinding] = []
    screen_area = max(1, screen.width * screen.height)
    min_px = cfg.min_touch_dp * density / 160.0

    unlabeled, tiny = [], []
    for e in screen.actionable:
        if not e.tappable:
            continue
        if not e.label and e.bounds.area < 0.4 * screen_area and f"unlabeled|{e.key}" not in seen:
            unlabeled.append(e)
        visible = e.bounds.clipped(screen.width, screen.height)
        if 0 < min(visible.width, visible.height) < min_px and visible == e.bounds \
                and f"tiny|{e.key}" not in seen:
            tiny.append(e)

    if unlabeled:
        for e in unlabeled:
            seen.add(f"unlabeled|{e.key}")
        out.append(RawFinding(
            rule="unlabeled_control", severity="low", kind="screen",
            title=f"{len(unlabeled)} tappable control(s) have no label for screen readers",
            detail="\n".join(_describe(e) for e in unlabeled[:10])
                   + "\nFix: set contentDescription (or a text label) on each.",
            signature="unlabeled_control|" + "|".join(sorted(f"{e.key}#{e.ordinal}" for e in unlabeled)),
            elements=[f"{e.key}#{e.ordinal}" for e in unlabeled],
        ))
    if tiny:
        for e in tiny:
            seen.add(f"tiny|{e.key}")
        out.append(RawFinding(
            rule="small_touch_target", severity="low", kind="screen",
            title=f"{len(tiny)} tap target(s) smaller than {cfg.min_touch_dp}dp",
            detail="\n".join(
                f"{_describe(e)} is {e.bounds.width * 160 // density}x{e.bounds.height * 160 // density}dp"
                for e in tiny[:10]
            ) + "\nAndroid's guideline is 48x48dp.",
            signature="small_touch_target|" + "|".join(sorted(f"{e.key}#{e.ordinal}" for e in tiny)),
            elements=[f"{e.key}#{e.ordinal}" for e in tiny],
        ))
    return out


def looks_blank(png: bytes, screen: Screen, package: str) -> bool:
    """True when the app area is one flat colour and the UI tree shows no text.

    Both conditions matter: games and Flutter canvases have empty trees but
    busy pixels, and loading screens have flat pixels only briefly (the caller
    re-checks after a pause)."""
    if screen.texts(package):
        return False
    try:
        from PIL import Image
        img = Image.open(io.BytesIO(png)).convert("RGB")
    except Exception:
        return False
    w, h = img.size
    img = img.crop((0, int(h * 0.06), w, int(h * 0.92))).resize((48, 48))
    pixels = list(img.getdata()) if not hasattr(img, "get_flattened_data") else list(img.get_flattened_data())
    buckets = Counter((r >> 3, g >> 3, b >> 3) for r, g, b in pixels)
    return buckets.most_common(1)[0][1] / len(pixels) >= 0.985


def blank_finding(screen: Screen) -> RawFinding:
    return RawFinding(
        rule="blank_screen", severity="high", kind="screen",
        title=f"Screen stays blank ({short_class(screen.activity) or 'unknown activity'})",
        detail="The app area is a single flat colour and exposes no text, even after waiting.",
        signature=f"blank_screen|{screen.activity}",
    )


def check_screen(screen: Screen, cfg: Config, density: int, seen: set[str]) -> list[RawFinding]:
    return check_placeholders(screen, cfg.package) + check_accessibility(screen, cfg, density, seen)


# ==========================================================================
# Optional LLM visual oracle
# ==========================================================================
VISUAL_TOOL = {
    "name": "report_issues",
    "description": "Report objectively broken things visible in this app screenshot.",
    "input_schema": {
        "type": "object",
        "properties": {
            "issues": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "category": {
                            "type": "string",
                            "enum": ["error_state", "overlap_or_clipping", "broken_image",
                                     "untranslated_or_placeholder", "other_defect"],
                        },
                        "description": {"type": "string"},
                        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                    },
                    "required": ["category", "description", "confidence"],
                },
            }
        },
        "required": ["issues"],
    },
}

VISUAL_SYSTEM = (
    "You are a meticulous mobile QA engineer reviewing one screenshot of an Android app. "
    "Report only defects a developer would agree are bugs: error messages that indicate a failure, "
    "text that overlaps or is cut off mid-word, broken or missing images, raw keys or placeholder "
    "text shown to users. Do not report design opinions, empty states that are clearly intentional, "
    "loading indicators, or ads. If nothing is clearly broken, return an empty list. "
    "Be conservative: a false alarm costs more than a miss."
)


def visual_check(llm, screen: Screen, jpeg: bytes, cfg: Config) -> list[RawFinding]:
    from .ui import describe
    try:
        result = llm.call_tool(
            model=cfg.strong_model, system=VISUAL_SYSTEM,
            text="UI tree summary:\n" + describe(screen, limit=30),
            tool=VISUAL_TOOL, image=jpeg, image_type="image/jpeg",
        )
    except Exception:
        return []
    out = []
    for issue in (result or {}).get("issues", []):
        try:
            conf = float(issue.get("confidence", 0))
        except (TypeError, ValueError):
            continue
        if conf < cfg.visual_min_confidence:
            continue
        cat = str(issue.get("category", "other_defect"))
        out.append(RawFinding(
            rule="visual", severity="medium", kind="screen",
            title="Looks broken: " + str(issue.get("description", ""))[:90],
            detail=f"AI visual review ({cat}, confidence {conf:.2f}): {issue.get('description', '')}",
            signature=f"visual|{cat}|{screen.signature}",
        ))
    return out
