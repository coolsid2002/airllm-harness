"""Policies pick the next untried action on a screen.

HeuristicPolicy costs nothing and is surprisingly effective at coverage.
LLMPolicy is better at forms, logins and "what would a user do here?", and
falls back to the heuristic whenever the model's answer is unusable.
"""
from __future__ import annotations

import random
import re
from typing import Protocol

from .actions import Action, classify
from .config import Config
from .ui import Screen, describe


class Policy(Protocol):
    def choose(self, screen: Screen, pending: list[Action], history: list[str]) -> Action: ...


# ---- test data -------------------------------------------------------------
_FIELD_RULES: list[tuple[str, str, str]] = [
    # (regex on label/id, credentials key, fallback value)
    (r"e-?mail", "email", "test.user@example.com"),
    (r"pass(word|code)?|pwd|pin\b", "password", "Passw0rd!23"),
    (r"user(name)?|login|account", "username", "testuser"),
    (r"phone|mobile|tel", "phone", "5551234567"),
    (r"first.?name", "first_name", "Alex"),
    (r"last.?name|surname", "last_name", "Tester"),
    (r"\bname\b|full.?name", "name", "Alex Tester"),
    (r"zip|postal", "zip", "94103"),
    (r"city", "city", "San Francisco"),
    (r"address|street", "address", "1 Market Street"),
    (r"url|website|link", "url", "https://example.com"),
    (r"age|amount|qty|quantity|number|count|price", "number", "42"),
    (r"date|birthday|dob", "date", "01/01/1990"),
    (r"search|query|find", "search", "test"),
]


def text_for(action: Action, cfg: Config) -> str:
    hay = f"{action.label} {action.key}".lower()
    if action.secret:
        return str(cfg.credentials.get("password", "Passw0rd!23"))
    for pattern, cred_key, fallback in _FIELD_RULES:
        if re.search(pattern, hay):
            return str(cfg.credentials.get(cred_key, fallback))
    return "test"


# ---- heuristic ---------------------------------------------------------------
class HeuristicPolicy:
    """Fill fields first, then tap static controls, then list rows, then scroll,
    then risky-but-allowed things (log out), and press back last."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.rng = random.Random(cfg.seed)

    def _rank(self, a: Action) -> int:
        if a.kind == "back":
            return 9
        if classify(a, self.cfg) == "defer":
            return 8
        if a.kind == "type":
            return 0
        if a.kind == "tap":
            return 2 if a.in_list else 1
        return 3  # scroll

    def choose(self, screen: Screen, pending: list[Action], history: list[str]) -> Action:
        best = min(self._rank(a) for a in pending)
        pool = [a for a in pending if self._rank(a) == best]
        # Fields top-to-bottom feels like a user; everything else gets shuffled
        # so different seeds explore in different orders.
        action = pool[0] if best == 0 else self.rng.choice(pool)
        if action.kind == "type" and not action.text:
            action.text = text_for(action, self.cfg)
        return action


# ---- LLM ---------------------------------------------------------------------
CHOOSE_TOOL = {
    "name": "choose_action",
    "description": "Choose the next untried action to explore the app.",
    "input_schema": {
        "type": "object",
        "properties": {
            "option": {"type": "integer", "description": "Number of the chosen option."},
            "text": {"type": "string", "description": "Text to type, if the option is a text field."},
            "reason": {"type": "string", "description": "One short sentence."},
        },
        "required": ["option", "reason"],
    },
}

EXPLORE_SYSTEM = (
    "You are an expert exploratory tester driving an Android app you have never seen. "
    "Your goal is coverage: reach as many distinct screens and features as possible, and "
    "exercise forms with realistic data so that hidden bugs surface. Prefer actions that are "
    "likely to open new screens. Fill in every field of a form before submitting it. "
    "Leave 'back' for when nothing else is promising. Never invent options: choose only from "
    "the numbered list you are given."
)


class LLMPolicy:
    def __init__(self, cfg: Config, llm, fallback: HeuristicPolicy | None = None):
        self.cfg = cfg
        self.llm = llm
        self.fallback = fallback or HeuristicPolicy(cfg)
        self.fallbacks_used = 0

    def choose(self, screen: Screen, pending: list[Action], history: list[str]) -> Action:
        if len(pending) == 1:
            return self.fallback.choose(screen, pending, history)
        options = "\n".join(f"({i}) {a.describe() if a.kind != 'type' else 'Type into ' + repr(a.label)}"
                            for i, a in enumerate(pending))
        creds = ""
        if self.cfg.credentials:
            creds = "\nTest account you may use: " + ", ".join(
                f"{k}={v}" for k, v in self.cfg.credentials.items())
        prompt = (
            f"Current screen\n{describe(screen)}\n\n"
            f"Recent actions (oldest first):\n" + ("\n".join(history[-8:]) or "(none yet)") + "\n\n"
            f"Untried options on this screen:\n{options}{creds}\n\n"
            "Pick one option."
        )
        try:
            answer = self.llm.call_tool(model=self.cfg.cheap_model, system=EXPLORE_SYSTEM,
                                        text=prompt, tool=CHOOSE_TOOL, max_tokens=300)
            index = int(answer.get("option", -1))
            if not 0 <= index < len(pending):
                raise ValueError(f"option {index} out of range")
        except Exception:
            self.fallbacks_used += 1
            return self.fallback.choose(screen, pending, history)
        action = pending[index]
        if action.kind == "type":
            typed = str(answer.get("text") or "").strip()
            action.text = typed[:120] if typed else text_for(action, self.cfg)
        return action
