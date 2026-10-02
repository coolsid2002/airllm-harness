"""Test charters: what a manual tester decides to try, derived from the app map.

A charter is one focused testing session ("try bad input on the Add item form", "check that a
setting survives a restart"). Most come from a fixed catalogue of techniques that manual testers
apply to every app, generated deterministically from the explorer's map at no model cost:

  input_partitions  fill a form with one class of value (valid, empty, whitespace, very long,
                    special characters, numeric boundaries) and submit: no crash, no forbidden or
                    cut-off text, and for valid input, *some* visible response
  persistence       create something with a unique value, restart the app: is it still there?
  double_submit     tap submit twice quickly: is the item created twice?
  toggle_state      flip a switch, leave the screen and come back, then restart: did it stick?
  back_navigation   press back on a screen: do we land where we came from, inside the app?

Feature charters come from the local model, which reads the map the way a tester reads a new
app and proposes goals only someone who understands the domain would think of ("an alarm added
for 7:00 shows up in the list"). Those are executed step by step with the model stating what it
expects after every action (see session.py).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace

from bugscout.actions import Action, classify

SUBMIT = re.compile(r"\b(save|add|create|submit|ok|done|next|continue|search|go|log ?in|sign ?in|sign ?up|"
                    r"register|apply|confirm|update|set|start|finish)\b", re.I)
TOGGLE_CLASSES = ("Switch", "SwitchCompat", "SwitchMaterial", "CheckBox", "MaterialCheckBox", "ToggleButton")
NUMERIC = re.compile(r"(amount|price|qty|quantity|number|count|age|phone|zip|pin|code|year|month|day|hour|"
                     r"minute|weight|height|total|percent|\bno\b)", re.I)
EMAIL = re.compile(r"(e-?mail|user ?name|login)", re.I)
PASSWORD = re.compile(r"pass(word|code)?", re.I)

# Unique, letters-only values (exported tests assert on them; text with digits is treated as
# dynamic and never asserted on).
TOKENS = ("Qakestrel", "Qamarlin", "Qaheron", "Qaotter", "Qalynx", "Qabison", "Qafalcon", "Qaraven",
          "Qagecko", "Qapuffin", "Qaibex", "Qacondor")

PARTITIONS = ("valid", "empty", "whitespace", "long", "special", "numeric_boundary")


@dataclass
class Charter:
    key: str                     # identity across runs: technique|screen|detail
    technique: str
    title: str
    screen: str                  # graph signature where the session starts
    path: list[Action]           # shortest route there from a fresh launch
    priority: float = 0.0
    goal: str = ""               # feature charters: what to achieve, in the model's words
    expect: str = ""             # feature charters: what should be true at the end
    params: dict = field(default_factory=dict)


def _kind(action: Action) -> str:
    return action.key.split("|", 1)[0] if action.key else ""


def _rid(action: Action) -> str:
    return action.key.split("|", 2)[1] if action.key.count("|") >= 2 else ""


def _hint(action: Action) -> str:
    return f"{action.label} {_rid(action)}"


def is_toggle(action: Action) -> bool:
    return action.kind == "tap" and _kind(action).endswith(TOGGLE_CLASSES)


def value_for(field_action: Action, partition: str, token: str, credentials: dict) -> str:
    """The text a tester would type into this field for this class of input."""
    hint = _hint(field_action)
    numeric = bool(NUMERIC.search(hint))
    if partition == "valid":
        if PASSWORD.search(hint) or field_action.secret:
            return credentials.get("password", "Testpass!23")
        if EMAIL.search(hint):
            return credentials.get("email") or credentials.get("username") or "qa@example.com"
        return "42" if numeric else token
    if partition == "empty":
        return ""
    if partition == "whitespace":
        return "   "
    if partition == "long":
        return ("9" if numeric else "Lorem ipsum dolor sit amet ") * (30 if numeric else 12)
    if partition == "special":
        return "<b>'\";--%&*</b>"
    if partition == "numeric_boundary":
        return "-1" if numeric else "0"
    raise ValueError(partition)


def forms(graph, cfg) -> list[tuple[str, list[Action], Action | None]]:
    """(screen, editable fields, submit control or None) for every screen with text fields."""
    out = []
    for sig, cands in graph.candidates.items():
        fields = [a for a in cands.values() if a.kind == "type"]
        if not fields:
            continue
        taps = [a for a in cands.values() if a.kind == "tap" and not is_toggle(a) and SUBMIT.search(_hint(a))]
        safe = [a for a in taps if classify(a, cfg) == "ok"]
        out.append((sig, fields, safe[0] if safe else None))
    return out


def _name(graph, sig: str) -> str:
    info = graph.screens.get(sig)
    if not info:
        return "?"
    return info.title or info.activity.rsplit(".", 1)[-1]


def deterministic(graph, cfg, credentials: dict) -> list[Charter]:
    out: list[Charter] = []
    tokens = iter(TOKENS * 4)
    for sig, fields, submit in forms(graph, cfg):
        path = graph.shortest_path(sig)
        if path is None:
            continue
        name = _name(graph, sig)
        partitions = PARTITIONS if any(NUMERIC.search(_hint(f)) for f in fields) else PARTITIONS[:-1]
        for p in partitions:
            token = next(tokens)
            out.append(Charter(
                key=f"input_partitions|{name}|{p}", technique="input_partitions",
                title=f"{p.replace('_', ' ')} input on {name}", screen=sig, path=path,
                params={"partition": p, "token": token, "fields": fields, "submit": submit,
                        "values": [value_for(f, p, token, credentials) for f in fields]}))
        if submit is not None:
            token = next(tokens)
            values = [value_for(f, "valid", token, credentials) for f in fields]
            if token in values:                       # only when our unique value is what gets saved
                out.append(Charter(key=f"persistence|{name}", technique="persistence",
                                   title=f"What is saved on {name} survives a restart", screen=sig, path=path,
                                   params={"token": token, "fields": fields, "submit": submit, "values": values}))
                token2 = next(tokens)
                out.append(Charter(key=f"double_submit|{name}", technique="double_submit",
                                   title=f"Double-tapping {submit.label or 'submit'} on {name} saves once",
                                   screen=sig, path=path,
                                   params={"token": token2, "fields": fields, "submit": submit,
                                           "values": [value_for(f, "valid", token2, credentials) for f in fields]}))
    for sig, cands in graph.candidates.items():
        path = graph.shortest_path(sig)
        if path is None:
            continue
        name = _name(graph, sig)
        for a in cands.values():
            if is_toggle(a) and classify(a, cfg) == "ok":
                out.append(Charter(key=f"toggle_state|{name}|{a.label}", technique="toggle_state",
                                   title=f'"{a.label}" on {name} keeps its state', screen=sig, path=path,
                                   params={"toggle": a}))
        if path:
            out.append(Charter(key=f"back_navigation|{name}", technique="back_navigation",
                               title=f"Back from {name} returns to the previous screen", screen=sig, path=path))
    return out


# ── feature charters from the local model ───────────────────────────────────────────────
CHARTER_TOOL = {
    "name": "propose_charters",
    "description": "Feature test ideas for this app",
    "input_schema": {
        "type": "object",
        "properties": {"charters": {"type": "array", "description":
                                    'list of {"screen": <screen number>, "goal": "<what to do, in one sentence>", '
                                    '"expect": "<what must be true afterwards, observable on screen>", '
                                    '"expect_visible": ["<exact text that will be on screen afterwards>"]}'}},
        "required": ["charters"],
    },
}

CHARTER_SYSTEM = (
    "You are an experienced manual QA tester seeing this Android app for the first time. From the map "
    "of its screens, propose the feature tests a careful tester would run: real user tasks (create, "
    "edit, search, filter, undo, cancel half-way) whose result is visible on screen. Skip anything that "
    "pays, deletes accounts or messages people. Each expectation must be something you could see on "
    "the screen, not an internal state."
)


def describe_map(graph, limit: int = 18) -> tuple[str, list[str]]:
    """Compact map for the model: numbered screens with their controls. Returns (text, signatures)."""
    sigs = sorted(graph.screens, key=lambda s: graph.screens[s].first_step)[:limit]
    lines = []
    for n, sig in enumerate(sigs, 1):
        controls = [a.describe() for a in graph.candidates.get(sig, {}).values() if a.kind in ("tap", "type")][:12]
        lines.append(f"{n}. {_name(graph, sig)}: " + "; ".join(controls))
    return "\n".join(lines), sigs


def from_model(graph, llm, max_charters: int = 8) -> list[Charter]:
    text, sigs = describe_map(graph)
    try:
        answer = llm.call_tool("local-coder", CHARTER_SYSTEM, f"App map:\n{text}\n\nPropose up to "
                               f"{max_charters} feature tests.", CHARTER_TOOL, max_tokens=600)
    except Exception:  # noqa: BLE001 - no model, no feature charters; the catalogue still runs
        return []
    out = []
    for item in (answer.get("charters") or [])[:max_charters]:
        if not isinstance(item, dict):
            continue
        try:
            sig = sigs[int(item.get("screen", 0)) - 1]
        except (ValueError, IndexError):
            continue
        goal, expect = str(item.get("goal", "")).strip(), str(item.get("expect", "")).strip()
        path = graph.shortest_path(sig)
        if not goal or path is None:
            continue
        texts = item.get("expect_visible")
        texts = [texts] if isinstance(texts, str) else texts if isinstance(texts, list) else []
        texts = [str(t).strip()[:60] for t in texts if str(t).strip()] + re.findall(r'"([^"]{2,60})"', expect)
        out.append(Charter(key=f"feature|{_name(graph, sig)}|{goal[:60].lower()}", technique="feature",
                           title=goal[:100], screen=sig, path=path, goal=goal, expect=expect,
                           params={"expect_visible": list(dict.fromkeys(texts))[:3]}))
    return out


def prioritise(charters: list[Charter], graph, notebook) -> list[Charter]:
    """Risk-based order, like a tester with limited time: new screens first, then places that had
    bugs before, then charters that failed last time, then what has not run for longest."""
    for c in charters:
        title = _name(graph, c.screen)
        score = 0.0
        if notebook.is_new_screen(c.screen, title):
            score += 4
        score += 2 * notebook.bugs_on(title)
        last = notebook.last_result(c.key)
        if last in ("fail", "suspect"):
            score += 3
        elif last is None:
            score += 1.5
        score += {"feature": 1.0, "persistence": 1.2, "input_partitions": 0.8, "toggle_state": 0.8,
                  "double_submit": 0.6, "back_navigation": 0.3}.get(c.technique, 0)
        score -= 0.05 * len(c.path)                 # cheaper sessions first among equals
        c.priority = round(score, 2)
    return sorted(charters, key=lambda c: -c.priority)


def with_text(action: Action, text: str) -> Action:
    return replace(action, text=text)
