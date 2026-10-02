"""Actions the agent can take, and the guardrails that stop it doing damage."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from .config import Config
from .ui import Element, Screen, short_id


@dataclass
class Action:
    kind: str                 # tap | type | scroll | back
    key: str = ""             # element key (see ui.py)
    ordinal: int = 0
    label: str = ""           # human-readable name of the control
    text: str = ""            # for "type"
    direction: str = ""       # for "scroll"
    in_list: bool = False
    group: str = ""           # list rows: "Class|res_id" (see ui.py)
    row: int = 0              # list rows: position, used when the row text changed
    secret: bool = False      # password field: mask the text in reports
    x: int = 0                # where it was when recorded (report only)
    y: int = 0

    @property
    def id(self) -> str:
        """Identity for 'have I tried this here?'. Typed text is not part of it."""
        if self.kind == "back":
            return "back"
        base = f"{self.kind}:{self.key}#{self.ordinal}"
        return base + (f":{self.direction}" if self.kind == "scroll" else "")

    def describe(self) -> str:
        rid = self.key.split("|", 2)[1] if self.key.count("|") >= 2 else ""
        name = self.label or rid or "control"
        if self.kind == "tap":
            return f'Tap "{name}"'
        if self.kind == "type":
            shown = "•" * len(self.text) if self.secret else self.text
            return f'Type "{shown}" into "{name}"'
        if self.kind == "scroll":
            return f'Scroll {self.direction or "down"} in "{name}"'
        if self.kind == "back":
            return "Press back"
        return self.kind

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Action":
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


def _from_element(kind: str, e: Element, **extra) -> Action:
    cx, cy = e.bounds.center
    label = e.label or e.desc or short_id(e.res_id)
    return Action(kind=kind, key=e.key, ordinal=e.ordinal, label=label[:60],
                  in_list=e.in_list, group=e.group, row=e.row, secret=e.password,
                  x=cx, y=cy, **extra)


def candidate_actions(screen: Screen, cfg: Config) -> list[Action]:
    """Everything worth trying on this screen, before guardrails and before
    the explorer's per-list budget (a feed with 200 rows is one behaviour)."""
    out: list[Action] = []
    for e in screen.actionable:
        if e.editable:
            out.append(_from_element("type", e))
        elif e.tappable:
            out.append(_from_element("tap", e))
        if e.scrollable:
            out.append(_from_element("scroll", e, direction="down"))
    out.append(Action(kind="back", label="back"))
    return out


# --------------------------------------------------------------------------
# Guardrails. Nobody is watching this agent, so it must not buy, delete or
# message anyone unless the operator said the account is disposable.
# --------------------------------------------------------------------------
_BLOCK = [
    r"\b(buy|purchase|pay|pay now|place order|order now|subscribe|upgrade|donate|tip)\b",
    r"\bconfirm (order|payment|purchase)\b",
    r"\b(delete|erase|wipe|deactivate|remove account|close account|factory reset|reset (all|data|app))\b",
    r"\b(send|post|publish|tweet|share|invite|call|dial|sms|message)\b",
]
_DEFER = [r"\b(log ?out|sign ?out|exit|quit)\b"]
_BLOCK_RE = [re.compile(p, re.I) for p in _BLOCK]
_DEFER_RE = [re.compile(p, re.I) for p in _DEFER]
_CAMEL_RE = re.compile(r"(?<=[a-z])(?=[A-Z])")


def _words(action: Action) -> str:
    rid = action.key.split("|", 2)[1] if action.key.count("|") >= 2 else ""
    rid = _CAMEL_RE.sub(" ", rid).replace("_", " ").replace("-", " ")
    return f"{action.label} {rid}"


def classify(action: Action, cfg: Config) -> str:
    """'ok', 'defer' (do it last) or 'block' (never, unless --sandbox)."""
    if action.kind not in ("tap",):
        return "ok"
    words = _words(action)
    if not cfg.sandbox and any(r.search(words) for r in _BLOCK_RE):
        return "block"
    if any(r.search(words) for r in _DEFER_RE):
        return "defer"
    return "ok"
