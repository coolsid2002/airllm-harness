"""Turn a uiautomator XML dump into something an agent can reason about.

Two ideas carry most of the weight here:

* Element key: a stable name for a control ("Button|btn_save|save") so an
  action recorded during exploration can be found again during replay, even
  if the control moved.
* Screen signature: a hash of a screen's *structure* with dynamic content
  stripped out, so "article 17" and "article 42" count as the same screen and
  the explorer does not wander a feed forever.
"""
from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field

_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_WS_RE = re.compile(r"\s+")
_DIGIT_RE = re.compile(r"\d")

EDITABLE_HINTS = ("EditText", "AutoCompleteTextView", "TextInputEditText")


@dataclass(frozen=True)
class Bounds:
    x1: int = 0
    y1: int = 0
    x2: int = 0
    y2: int = 0

    @property
    def width(self) -> int:
        return max(0, self.x2 - self.x1)

    @property
    def height(self) -> int:
        return max(0, self.y2 - self.y1)

    @property
    def area(self) -> int:
        return self.width * self.height

    @property
    def center(self) -> tuple[int, int]:
        return (self.x1 + self.x2) // 2, (self.y1 + self.y2) // 2

    def contains(self, x: int, y: int) -> bool:
        return self.x1 <= x < self.x2 and self.y1 <= y < self.y2

    def clipped(self, w: int, h: int) -> "Bounds":
        return Bounds(max(0, self.x1), max(0, self.y1), min(w, self.x2), min(h, self.y2))

    @classmethod
    def parse(cls, raw: str | None) -> "Bounds":
        m = _BOUNDS_RE.match(raw or "")
        if not m:
            return cls()
        return cls(*(int(g) for g in m.groups()))


def short_class(cls: str) -> str:
    return cls.rsplit(".", 1)[-1] if cls else ""


def norm_label(text: str, limit: int = 40) -> str:
    """Lowercase, mask digits, squeeze whitespace. 'Cart (2)' == 'Cart (3)'."""
    text = _WS_RE.sub(" ", text or "").strip().lower()
    return _DIGIT_RE.sub("#", text)[:limit]


def short_id(res_id: str) -> str:
    """'com.app:id/btn_save' -> 'btn_save'."""
    return res_id.rsplit("/", 1)[-1] if res_id else ""


@dataclass
class Element:
    idx: int
    cls: str
    text: str
    desc: str
    res_id: str
    pkg: str
    bounds: Bounds
    clickable: bool = False
    long_clickable: bool = False
    scrollable: bool = False
    checkable: bool = False
    checked: bool = False
    enabled: bool = True
    password: bool = False
    focused: bool = False
    depth: int = 0
    in_list: bool = False
    label: str = ""      # own text/description, else gathered from children
    key: str = ""
    ordinal: int = 0
    group: str = ""      # for rows inside a scroll container: "Class|res_id"
    row: int = 0         # position within that group, top to bottom

    @property
    def editable(self) -> bool:
        return any(h in self.cls for h in EDITABLE_HINTS)

    @property
    def tappable(self) -> bool:
        return (self.clickable or self.checkable) and not self.editable

    @property
    def actionable(self) -> bool:
        return self.enabled and (self.clickable or self.checkable or self.scrollable or self.editable)


@dataclass
class Screen:
    package: str
    activity: str
    width: int
    height: int
    elements: list[Element] = field(default_factory=list)     # every node
    actionable: list[Element] = field(default_factory=list)   # target-app controls only
    title: str = ""
    signature: str = ""

    def texts(self, package: str | None = None) -> list[Element]:
        """Elements that show text to the user."""
        return [
            e for e in self.elements
            if (e.text or e.desc) and (package is None or e.pkg == package)
        ]

    def find(self, key: str, ordinal: int = 0, group: str = "", row: int = 0) -> Element | None:
        """Locate a control by key. Falls back gracefully when the UI shifted."""
        same = [e for e in self.actionable if e.key == key]
        if same:
            for e in same:
                if e.ordinal == ordinal:
                    return e
            return same[0]
        if group:
            # A list row whose text changed (news feed, inbox): use its position.
            rows = [e for e in self.actionable if e.in_list and e.group == group]
            return rows[min(row, len(rows) - 1)] if rows else None
        # Same widget class + resource id, label changed (dynamic text).
        parts = key.split("|", 2)
        if len(parts) == 3 and parts[1]:
            loose = [
                e for e in self.actionable
                if short_class(e.cls) == parts[0] and short_id(e.res_id) == parts[1]
            ]
            if loose:
                return loose[min(ordinal, len(loose) - 1)]
        return None


def _bool(node: ET.Element, name: str) -> bool:
    return node.get(name, "false") == "true"


def _gather_label(node: ET.Element, limit: int = 3) -> str:
    """Text for a clickable container usually lives in its children."""
    found: list[str] = []
    for child in node.iter("node"):
        if child is node:
            continue
        t = (child.get("text") or child.get("content-desc") or "").strip()
        if t:
            found.append(t)
            if len(found) >= limit:
                break
    return " / ".join(found)[:80]


def parse_screen(
    xml: str,
    package: str = "",
    activity: str = "",
    target_package: str | None = None,
    screen_size: tuple[int, int] | None = None,
) -> Screen:
    """Parse a uiautomator dump.

    `package` is what the device says is in the foreground. `target_package`
    limits `actionable` to the app under test; pass None to keep everything
    (used for system dialogs such as permission prompts).
    """
    try:
        root = ET.fromstring(xml.encode("utf-8") if isinstance(xml, str) else xml)
    except ET.ParseError:
        root = ET.Element("hierarchy")

    elements: list[Element] = []

    def walk(node: ET.Element, depth: int, in_list: bool) -> None:
        if node.tag == "node":
            own = (node.get("text") or "").strip()
            desc = (node.get("content-desc") or "").strip()
            el = Element(
                idx=len(elements),
                cls=node.get("class", ""),
                text=own,
                desc=desc,
                res_id=node.get("resource-id", ""),
                pkg=node.get("package", ""),
                bounds=Bounds.parse(node.get("bounds")),
                clickable=_bool(node, "clickable"),
                long_clickable=_bool(node, "long-clickable"),
                scrollable=_bool(node, "scrollable"),
                checkable=_bool(node, "checkable"),
                checked=_bool(node, "checked"),
                enabled=node.get("enabled", "true") == "true",
                password=_bool(node, "password"),
                focused=_bool(node, "focused"),
                depth=depth,
                in_list=in_list,
            )
            el.label = own or desc
            if not el.label and (el.clickable or el.checkable):
                el.label = _gather_label(node)
            elements.append(el)
            in_list = in_list or el.scrollable
        for child in node:
            walk(child, depth + 1, in_list)

    walk(root, 0, False)

    if screen_size:
        width, height = screen_size
    else:
        width = max((e.bounds.x2 for e in elements), default=0)
        height = max((e.bounds.y2 for e in elements), default=0)

    # Keys. A text field's content is whatever was typed, so it is keyed
    # without a label. Rows inside scroll containers keep their label but also
    # remember their position, which is the fallback when content changes.
    counts: dict[str, int] = {}
    rows: dict[str, int] = {}
    for e in elements:
        label = "" if e.editable else norm_label(e.label)
        e.key = f"{short_class(e.cls)}|{short_id(e.res_id)}|{label}"
        if e.actionable:
            e.ordinal = counts.get(e.key, 0)
            counts[e.key] = e.ordinal + 1
            if e.in_list:
                e.group = f"{short_class(e.cls)}|{short_id(e.res_id)}"
                e.row = rows.get(e.group, 0)
                rows[e.group] = e.row + 1

    actionable = [
        e for e in elements
        if e.actionable
        and e.bounds.clipped(width, height).area > 0
        and (target_package is None or e.pkg == target_package)
    ]

    screen = Screen(
        package=package,
        activity=activity,
        width=width,
        height=height,
        elements=elements,
        actionable=actionable,
    )
    screen.title = _find_title(screen, target_package)
    screen.signature = _signature(screen)
    return screen


def _find_title(screen: Screen, target_package: str | None) -> str:
    """Best guess at the toolbar title: top-most static text near the top."""
    limit = screen.height * 0.18
    best: Element | None = None
    for e in screen.elements:
        if not e.text or e.in_list or e.editable:
            continue
        if target_package is not None and e.pkg != target_package:
            continue
        if e.bounds.y1 > limit or e.bounds.area == 0:
            continue
        if best is None or e.bounds.y1 < best.bounds.y1:
            best = e
    return best.text if best else ""


def _signature(screen: Screen) -> str:
    entries = {f"A:{screen.activity}", f"T:{norm_label(screen.title)}"}
    for e in screen.actionable:
        if e.in_list:
            entries.add(f"L:{short_class(e.cls)}:{short_id(e.res_id)}")
        else:
            entries.add(f"E:{e.key}")
    digest = hashlib.sha1("\n".join(sorted(entries)).encode("utf-8")).hexdigest()
    return digest[:12]


def describe(screen: Screen, limit: int = 60) -> str:
    """Compact, numbered description of a screen for an LLM prompt."""
    lines = [f"Activity: {screen.activity or '?'}", f"Title: {screen.title or '?'}", "Controls:"]
    for i, e in enumerate(screen.actionable[:limit]):
        kinds = []
        if e.editable:
            kinds.append("text field" + (" (password)" if e.password else ""))
        if e.tappable:
            kinds.append("tappable")
        if e.checkable:
            kinds.append("checked" if e.checked else "unchecked")
        if e.scrollable:
            kinds.append("scrollable")
        shown = e.label or e.text or e.desc or "(no label)"
        rid = short_id(e.res_id)
        lines.append(
            f"[{i}] {short_class(e.cls)} \"{shown[:60]}\""
            + (f" id={rid}" if rid else "")
            + (" in-list" if e.in_list else "")
            + f" <{', '.join(kinds)}>"
        )
    static = [e.text for e in screen.elements if e.text and not e.actionable][:25]
    if static:
        lines.append("Other visible text: " + " | ".join(t[:50] for t in static))
    return "\n".join(lines)
