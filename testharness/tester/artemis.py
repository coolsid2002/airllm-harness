"""Artemis as the tester's hands for feature tests.

A feature charter ("add an item called Milk; it shows in the list") needs understanding of the
app, which the local 7B text model choosing from numbered actions does poorly. Artemis (vendored
in vendor/artemis, Google's Android agent) is built for exactly this: an observe-act loop over the
screenshot plus the UI element list, targeting elements by index, chaining taps on transient UI,
compressing history, ~3-5 s per step. It runs in its own Python 3.12 venv, so the tester drives
its CLI (`python -m artemis run GOAL --profile flash --locked-app PKG`) and reads the run back from
its trace database.

Artemis records every action with the element it hit (text, resource id, class, bounds), so its
run can be turned into deterministic steps: dynamic locators first, its coordinates as a fallback
(Artemis' own "dynamic-first, coordinate-fallback" rule). session.py then replays those steps
from a clean reset without any model and checks the expected result by code. Artemis' own
"completed" is never taken as a pass: it is a model's judgment.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path

HARNESS_DIR = Path(__file__).resolve().parents[2]
# Same lookup as android/android.toml: $ARTEMIS_HOME, else ~/artemis (the Mac; bootstrap.sh links it to
# vendor/artemis in the cloud), else the vendored copy.
DEFAULT_HOME = Path(os.environ.get("ARTEMIS_HOME") or next(
    (p for p in (Path.home() / "artemis",) if (p / ".venv").exists()), HARNESS_DIR / "vendor" / "artemis")).expanduser()
# Actions that only make Artemis look or think: nothing to replay.
NO_OP = {"report_task_status", "wait_for_delay", "ask_explorer", "search_history", "replay_steps",
         "get_step_screenshot", "video_analyzer", "read_note", "list_notes", "save_note", "ocr"}


@dataclass
class ArtemisStep:
    """One recorded Artemis action, with enough about its target to find it again without a model."""
    action: str                      # click | long_press | input_text | press_key | swipe | wait_for_text | manage_app
    text: str = ""                   # the target's text; for input_text the typed text; for press_key the key
    rid: str = ""                    # the target's resource id, short form ("btn_save")
    cls: str = ""                    # the target's class, short form ("Button")
    point: tuple[int, int] | None = None     # where it acted, in Artemis' 0-1000 normalized space
    label: str = ""                  # the target's text, for input_text (whose `text` is what was typed)
    direction: str = ""              # swipe: up | down | left | right
    describe: str = ""               # Artemis' own description of a coordinate-only target


@dataclass
class ArtemisRun:
    session_id: str
    status: str                      # completed | failed | error (Artemis' own verdict, not a test result)
    explanation: str = ""
    steps: list[ArtemisStep] = field(default_factory=list)
    error: str = ""

    @property
    def actions(self) -> list[ArtemisStep]:
        return [s for s in self.steps if s.action not in NO_OP]


def _short(value: str | None) -> str:
    return (value or "").rsplit("/", 1)[-1].rsplit(".", 1)[-1]


def _point(action: dict) -> tuple[int, int] | None:
    for key in ("normalized_coordinates", "coordinates"):
        p = action.get(key)
        if isinstance(p, (list, tuple)) and len(p) == 2 and all(isinstance(v, (int, float)) for v in p):
            return int(p[0]), int(p[1])
    return None


def to_step(action: dict) -> ArtemisStep | None:
    """An Artemis `action_taken` record as an ArtemisStep (None for records without an action)."""
    if not isinstance(action, dict) or not action.get("action"):
        return None
    name, args = str(action["action"]), action.get("args") or {}
    target = {"text": action.get("target_text") or "", "rid": _short(action.get("target_resource_id")),
              "cls": _short(action.get("target_class")), "point": _point(action),
              "describe": action.get("target_description") or ""}
    if name == "input_text":
        return ArtemisStep(name, text=str(args.get("text", "")), rid=target["rid"], cls=target["cls"],
                           point=target["point"], label=target["text"], describe=target["describe"])
    if name == "press_key":
        return ArtemisStep(name, text=str(args.get("key", "BACK")).lower())
    if name == "swipe":
        return ArtemisStep(name, direction=str(args.get("direction", "")).lower(), point=target["point"])
    if name == "wait_for_text":
        return ArtemisStep(name, text=str(args.get("text", "")), direction=str(args.get("wait_state") or "appear"))
    if name == "manage_app":
        return ArtemisStep(name, text=str(args.get("action", "launch")))
    return ArtemisStep(name, **target)


def read_run(traces_dir: Path, session_id: str) -> ArtemisRun:
    """The run's steps and verdict from Artemis' trace database (`data_engine.db`)."""
    dbs = sorted(traces_dir.rglob("data_engine.db"))
    if not dbs:
        return ArtemisRun(session_id, "error", error=f"no Artemis trace database under {traces_dir}")
    steps, status, explanation = [], "", ""
    for db in dbs:
        with sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True) as conn:
            row = conn.execute("SELECT status FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
            status = status or (row[0] if row and row[0] else "")
            for (raw,) in conn.execute("SELECT action_taken FROM steps WHERE session_id = ? ORDER BY step_number",
                                       (session_id,)):
                try:
                    action = json.loads(raw) if raw else None
                except json.JSONDecodeError:
                    continue
                if isinstance(action, dict) and action.get("action") == "report_task_status":
                    args = action.get("args") or {}
                    status = str(args.get("status") or status)
                    explanation = str(args.get("explanation") or args.get("answer") or "")
                step = to_step(action)
                if step is not None:
                    steps.append(step)
    status = {"success": "completed", "running": "failed"}.get(status, status) or "failed"
    return ArtemisRun(session_id, status, explanation, steps)


class Artemis:
    """Runs Artemis tasks on the device the tester uses, through its CLI."""

    def __init__(self, home: Path = DEFAULT_HOME, serial: str | None = None, traces_dir: Path | None = None,
                 vlm_url: str | None = None, profile: str = "flash", timeout_s: int = 600):
        self.home, self.serial, self.profile, self.timeout_s = Path(home), serial, profile, timeout_s
        self.traces_dir = Path(traces_dir or self.home / "traces")
        self.vlm_url = (vlm_url or os.environ.get("ARTEMIS_VLM_URL") or "http://127.0.0.1:8090/v1").rstrip("/")
        self.python = self.home / ".venv" / "bin" / "python"

    def unavailable(self) -> str:
        """Why Artemis cannot run here ("" when it can). Cheap: no model call, no device action."""
        if not self.python.exists():
            return f"no Artemis venv at {self.python} (bash cloud/bootstrap.sh --artemis)"
        try:
            with urllib.request.urlopen(f"{self.vlm_url}/models", timeout=5):
                pass
        except Exception as e:  # noqa: BLE001 - any failure means no vision model to drive Artemis
            return f"no vision model at {self.vlm_url} ({type(e).__name__}); start android/start_vlm.sh"
        return ""

    def env(self, session_id: str) -> dict:
        """The same settings android/android.toml gives Artemis' MCP server: local models only."""
        config = HARNESS_DIR / "android" / "artemis.local.json"
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "ARTEMIS_SESSION_ID": session_id,
               "ARTEMIS_TRACES_DIR": str(self.traces_dir), "ARTEMIS_DESKTOP_NOTIFY": "false",
               "OPENAI_BASE_URL": self.vlm_url,
               "ARTEMIS_EXTENSIONS": str(HARNESS_DIR / "android" / "artemis_extensions.py")}
        if config.exists():
            env["ARTEMIS_ARTEMIS_JSONC"] = str(config)
        if self.serial:
            env["ANDROID_SERIAL"] = env["ADB_DEVICE_SERIAL"] = self.serial
        return env

    def run(self, goal: str, package: str, profile: str | None = None) -> ArtemisRun:
        """One Artemis task, blocking. Starts from whatever is on screen (the caller walked there)."""
        session_id = str(uuid.uuid4())
        self.traces_dir.mkdir(parents=True, exist_ok=True)
        cmd = [str(self.python), "-m", "artemis", "run", goal, "--profile", profile or self.profile,
               "--locked-app", package, "--traces-path", str(self.traces_dir)]
        log = self.traces_dir / f"{session_id}.log"
        try:
            with log.open("w") as out:
                proc = subprocess.run(cmd, cwd=self.home, env=self.env(session_id), stdout=out,
                                      stderr=subprocess.STDOUT, timeout=self.timeout_s)
        except subprocess.TimeoutExpired:
            return ArtemisRun(session_id, "error", error=f"Artemis did not finish in {self.timeout_s}s ({log})")
        except OSError as e:
            return ArtemisRun(session_id, "error", error=str(e))
        run = read_run(self.traces_dir, session_id)
        if proc.returncode != 0 and not run.steps:
            tail = log.read_text(errors="replace").strip().splitlines()[-1:] if log.exists() else []
            run.status, run.error = "error", f"exit {proc.returncode}: {' '.join(tail)[:200]} ({log})"
        return run
