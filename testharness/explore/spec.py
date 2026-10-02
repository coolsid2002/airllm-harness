"""App spec: what a person knows about the app that exploration cannot discover by itself.

    # app_spec.yaml
    forbidden_text:          # regexes that must never be visible (checked on every screen)
      - "\\bnull\\b"
      - "NaN"
      - "Something went wrong"
    must_reach:              # screen titles exploration must reach; misses go on the manual checklist
      - Settings
    credentials:             # test account used for login fields (disposable!)
      email: qa@example.com
      password: example-password
    flows:                   # acceptance flows written by a person; added to the plan as cases
      - title: Adding an item increases the count
        expected: Count goes from 0 to 1
        steps:
          - device.tap(text='Increment')
          - device.wait_for(text='Count: 1')
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass
class Flow:
    title: str
    steps: list[str]
    expected: str = ""


@dataclass
class AppSpec:
    forbidden_text: list[str] = field(default_factory=list)
    must_reach: list[str] = field(default_factory=list)
    credentials: dict = field(default_factory=dict)
    flows: list[Flow] = field(default_factory=list)

    def __post_init__(self):
        self._patterns = [re.compile(p, re.I) for p in self.forbidden_text]

    def forbidden_hits(self, texts: list[str]) -> list[tuple[str, str]]:
        """(pattern, text) for every visible text that matches a forbidden pattern."""
        return [(p.pattern, t) for t in texts for p in self._patterns if t and p.search(t)]


def load_spec(path: str | Path | None) -> AppSpec:
    if not path:
        return AppSpec()
    data = yaml.safe_load(Path(path).read_text()) or {}
    unknown = set(data) - {"forbidden_text", "must_reach", "credentials", "flows"}
    if unknown:
        raise ValueError(f"{path}: unknown keys {sorted(unknown)}")
    flows = [Flow(title=f["title"], steps=list(f["steps"]), expected=f.get("expected", "")) for f in data.get("flows", [])]
    return AppSpec(forbidden_text=list(data.get("forbidden_text", [])), must_reach=list(data.get("must_reach", [])),
                   credentials=dict(data.get("credentials", {})), flows=flows)
