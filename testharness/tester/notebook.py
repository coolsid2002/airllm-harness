"""The tester's notebook: what it remembers about an app between runs.

A manual tester knows which screens are new in this build, where bugs were last time, and which
known bugs did not show up any more. Stored as <workspace>/notebook/<package>.json:

    screens   title -> first/last run seen
    bugs      signature -> title, severity, first/last seen, status (open | not_reproduced)
    charters  key -> last result (pass | fail | suspect | blocked) and when
    runs      one line per run
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Notebook:
    path: Path
    screens: dict = field(default_factory=dict)
    bugs: dict = field(default_factory=dict)
    charters: dict = field(default_factory=dict)
    runs: list = field(default_factory=list)

    @classmethod
    def load(cls, workspace: Path, package: str) -> "Notebook":
        path = workspace / "notebook" / f"{package}.json"
        if path.exists():
            data = json.loads(path.read_text())
            return cls(path, data.get("screens", {}), data.get("bugs", {}), data.get("charters", {}),
                       data.get("runs", []))
        return cls(path)

    @property
    def first_run(self) -> bool:
        return not self.runs

    def is_new_screen(self, sig: str, title: str) -> bool:
        return not self.first_run and title not in self.screens

    def bugs_on(self, title: str) -> int:
        return sum(1 for b in self.bugs.values() if b.get("screen") == title and b.get("status") == "open")

    def last_result(self, key: str) -> str | None:
        return (self.charters.get(key) or {}).get("result")

    def record(self, screen_titles: list[str], results: list, bugs: list, run_summary: dict) -> dict:
        """Update with this run. Returns {new_screens, new_bugs, still_open, not_reproduced}."""
        today = time.strftime("%Y-%m-%d %H:%M")
        new_screens = [t for t in screen_titles if t not in self.screens] if not self.first_run else []
        for t in screen_titles:
            self.screens.setdefault(t, {"first_seen": today})["last_seen"] = today
        for r in results:
            self.charters[r.charter.key] = {"result": r.status, "at": today}
        seen, new_bugs, still_open = set(), [], []
        for b in bugs:                                  # (signature, title, severity, screen)
            sig, title, severity, screen = b
            if sig in seen:                             # one bug found by several sessions counts once
                continue
            seen.add(sig)
            if sig in self.bugs and self.bugs[sig]["status"] == "open":
                still_open.append(title)
            else:
                new_bugs.append(title)
            entry = self.bugs.setdefault(sig, {"title": title, "severity": severity, "screen": screen,
                                               "first_seen": today})
            entry.update(status="open", last_seen=today)
        not_reproduced = []
        for sig, entry in self.bugs.items():
            # Only call it gone if this run actually reached the screen it was on.
            if sig not in seen and entry["status"] == "open" and entry.get("screen") in screen_titles:
                entry["status"] = "not_reproduced"
                not_reproduced.append(entry["title"])
        self.runs.append({"at": today, **run_summary})
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps({"screens": self.screens, "bugs": self.bugs, "charters": self.charters,
                                         "runs": self.runs[-50:]}, indent=1))
        return {"new_screens": new_screens, "new_bugs": new_bugs, "still_open": still_open,
                "not_reproduced": not_reproduced}
