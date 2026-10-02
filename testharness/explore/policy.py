"""Hybrid action picker: the heuristic for breadth, the local model where judgment matters.

On Clock, a 7B model choosing every action reached fewer distinct screens than bugscout's free
heuristic (10 vs 13 in 60 actions): breadth comes from the app map and the untried-controls rule,
which the heuristic already follows. A model helps where a sensible choice changes the outcome:
forms, logins and multi-field setups. So the model is consulted only on screens with text fields.
"""

from __future__ import annotations

from bugscout.actions import Action
from bugscout.policy import HeuristicPolicy, LLMPolicy
from bugscout.ui import Screen


def needs_judgment(screen: Screen, pending: list[Action]) -> bool:
    """A form: text fields still to fill, or fields filled and a choice of what to submit."""
    if any(a.kind == "type" for a in pending):
        return True
    return any(e.editable for e in screen.actionable) and len(pending) > 1


class HybridPolicy:
    def __init__(self, cfg, llm):
        self.heuristic = HeuristicPolicy(cfg)
        self.model = LLMPolicy(cfg, llm, fallback=self.heuristic)
        self.model_choices = 0
        self.heuristic_choices = 0

    @property
    def fallbacks_used(self) -> int:
        return self.model.fallbacks_used

    def choose(self, screen: Screen, pending: list[Action], history: list[str]) -> Action:
        if needs_judgment(screen, pending):
            self.model_choices += 1
            return self.model.choose(screen, pending, history)
        self.heuristic_choices += 1
        return self.heuristic.choose(screen, pending, history)
