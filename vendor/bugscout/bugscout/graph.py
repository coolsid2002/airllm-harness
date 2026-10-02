"""The app map: screens are nodes, actions are edges.

It answers three questions: what have I not tried on this screen, how do I
get to a screen that still has untried actions, and what is the shortest way
to reach a given screen from a fresh launch (for minimal repro steps).
"""
from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field

from .actions import Action
from .ui import Screen

OUT = "__out_of_app__"
CRASHED = "__crashed__"


@dataclass
class ScreenInfo:
    signature: str
    activity: str
    title: str
    first_step: int
    shot: str = ""
    visits: int = 0


@dataclass
class Edge:
    action: Action
    targets: Counter = field(default_factory=Counter)

    @property
    def likely_target(self) -> str:
        return self.targets.most_common(1)[0][0]


class ScreenGraph:
    def __init__(self) -> None:
        self.screens: dict[str, ScreenInfo] = {}
        self.candidates: dict[str, dict[str, Action]] = {}   # sig -> action id -> action
        self.explored: dict[str, set[str]] = {}
        self.edges: dict[str, dict[str, Edge]] = {}
        self.entry: set[str] = set()

    # -- recording ----------------------------------------------------------
    def add_screen(self, screen: Screen, shot: str, step: int) -> bool:
        sig = screen.signature
        new = sig not in self.screens
        if new:
            self.screens[sig] = ScreenInfo(sig, screen.activity, screen.title, step, shot)
            self.explored[sig] = set()
            self.edges[sig] = {}
        self.screens[sig].visits += 1
        return new

    def set_candidates(self, sig: str, actions: list[Action]) -> None:
        known = self.candidates.setdefault(sig, {})
        for a in actions:
            known.setdefault(a.id, a)

    def mark_explored(self, sig: str, action_id: str) -> None:
        self.explored.setdefault(sig, set()).add(action_id)

    def add_edge(self, src: str, action: Action, dst: str) -> None:
        edge = self.edges.setdefault(src, {}).setdefault(action.id, Edge(action))
        edge.action = action  # keep the latest typed text / coordinates
        edge.targets[dst] += 1

    # -- querying -----------------------------------------------------------
    def pending(self, sig: str) -> list[Action]:
        done = self.explored.get(sig, set())
        return [a for aid, a in self.candidates.get(sig, {}).items() if aid not in done]

    def frontier(self) -> set[str]:
        return {sig for sig in self.screens if self.pending(sig)}

    def _bfs(self, starts: set[str], goals: set[str]) -> list[Action] | None:
        queue = deque((s, []) for s in starts if s in self.screens)
        seen = set(starts)
        while queue:
            sig, path = queue.popleft()
            if sig in goals and (path or sig in starts):
                return path
            for edge in self.edges.get(sig, {}).values():
                nxt = edge.likely_target
                if nxt in (OUT, CRASHED) or nxt in seen or nxt not in self.screens:
                    continue
                seen.add(nxt)
                queue.append((nxt, path + [edge.action]))
        return None

    def next_hop(self, current: str) -> Action | None:
        """First step of the shortest known route to a screen with untried actions."""
        goals = self.frontier() - {current}
        if not goals:
            return None
        path = self._bfs({current}, goals)
        return path[0] if path else None

    def frontier_reachable_from_entry(self) -> bool:
        goals = self.frontier()
        return bool(goals) and self._bfs(set(self.entry), goals) is not None

    def shortest_path(self, target: str) -> list[Action] | None:
        """Fewest actions from a fresh launch to `target`. [] if it is the launch screen."""
        if target in self.entry:
            return []
        return self._bfs(set(self.entry), {target})

    def to_json(self) -> dict:
        return {
            "entry": sorted(self.entry),
            "screens": {
                s: {"activity": i.activity, "title": i.title, "first_step": i.first_step,
                    "visits": i.visits, "untried": len(self.pending(s))}
                for s, i in self.screens.items()
            },
            "edges": [
                {"from": src, "action": e.action.describe(), "to": dict(e.targets)}
                for src, edges in self.edges.items() for e in edges.values()
            ],
        }
