"""The exploration loop: look, check oracles, pick something untried, act."""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from .actions import Action, candidate_actions, classify
from .config import Config
from .device import DeviceError
from .graph import CRASHED, OUT, ScreenGraph
from .oracles import (RawFinding, blank_finding, check_screen, looks_blank,
                      visual_check)
from .policy import Policy
from .session import Session


@dataclass
class Finding:
    id: str
    rule: str
    severity: str
    title: str
    detail: str
    signature: str
    kind: str                          # "event" or "screen"
    screen_sig: str                    # where the trigger happened / where it is visible
    trace: list[Action]                # actions since the last reset (incl. the trigger)
    step: int
    shot: str = ""
    elements: list[str] = field(default_factory=list)
    status: str = "unverified"         # confirmed | unconfirmed | unverified
    repro: list[Action] = field(default_factory=list)
    repro_shots: list[str] = field(default_factory=list)
    video: str = ""
    seen: int = 1

    def to_dict(self) -> dict:
        return {
            "id": self.id, "rule": self.rule, "severity": self.severity, "title": self.title,
            "detail": self.detail, "signature": self.signature, "status": self.status,
            "step": self.step, "seen": self.seen, "video": self.video,
            "repro_steps": [a.describe() for a in (self.repro or self.trace)],
            "repro_actions": [a.to_dict() for a in (self.repro or self.trace)],
        }


@dataclass
class ExplorationResult:
    findings: list[Finding]
    graph: ScreenGraph
    skipped: list[str]                 # actions blocked by guardrails, for the report
    steps: int
    duration_s: float
    stop_reason: str
    log: list[str]


class Explorer:
    def __init__(self, session: Session, policy: Policy, cfg: Config, llm=None, density: int = 420):
        self.s = session
        self.policy = policy
        self.cfg = cfg
        self.llm = llm
        self.density = density
        self.graph = ScreenGraph()
        self.findings: dict[str, Finding] = {}
        self.skipped: list[str] = []
        self.log: list[str] = []
        self._a11y_seen: set[str] = set()

    # -- findings -----------------------------------------------------------
    def _record(self, raw: RawFinding, screen_sig: str, trace: list[Action], step: int, shot: str) -> None:
        existing = self.findings.get(raw.signature)
        if existing:
            existing.seen += 1
            # Prefer the shortest way we have seen of getting there.
            if len(trace) < len(existing.trace):
                existing.trace, existing.screen_sig, existing.shot = list(trace), screen_sig, shot
            return
        fid = f"F{len(self.findings) + 1:02d}"
        self.findings[raw.signature] = Finding(
            id=fid, rule=raw.rule, severity=raw.severity, title=raw.title, detail=raw.detail,
            signature=raw.signature, kind=raw.kind, screen_sig=screen_sig, trace=list(trace),
            step=step, shot=shot, elements=list(raw.elements),
        )
        self.log.append(f"step {step}: FOUND [{raw.severity}] {raw.title}")

    def _screen_oracles(self, obs, trace: list[Action], step: int) -> None:
        screen = obs.screen
        raws = check_screen(screen, self.cfg, self.density, self._a11y_seen)
        if looks_blank(obs.png, screen, self.cfg.package):
            self.s.sleep(2.0)                      # give a slow load one more chance
            again = self.s.observe("blankcheck")
            if again.screen.signature == screen.signature and \
                    looks_blank(again.png, again.screen, self.cfg.package):
                raws.append(blank_finding(screen))
        if self.cfg.visual_oracle and self.llm is not None:
            raws += visual_check(self.llm, screen, obs.jpeg, self.cfg)
        for raw in raws:
            self._record(raw, screen.signature, trace, step, obs.shot)

    def _reset(self, step: int) -> None:
        """Fresh install state. A crash this early is a finding with zero steps."""
        self.s.reset()
        for raw in self.s.poll_events():
            raw.title += " on launch"
            self._record(raw, "", [], step, "")

    def _allowed_actions(self, screen, sig: str) -> list[Action]:
        """Candidates minus guardrail blocks, with a tap budget per list."""
        g, cfg = self.graph, self.cfg
        known = g.candidates.get(sig, {})
        spent: dict[str, int] = {}
        for aid in g.explored[sig]:
            a = known.get(aid)
            if a is not None and a.kind == "tap" and a.group:
                spent[a.group] = spent.get(a.group, 0) + 1

        allowed: list[Action] = []
        for a in candidate_actions(screen, cfg):
            if classify(a, cfg) == "block":
                if a.id not in g.explored[sig]:
                    g.mark_explored(sig, a.id)
                    self.skipped.append(f'{a.describe()} on "{screen.title or sig}"')
                continue
            if a.kind == "tap" and a.group and a.id not in g.explored[sig]:
                if spent.get(a.group, 0) >= cfg.list_samples:
                    continue            # this list has had its share
                spent[a.group] = spent.get(a.group, 0) + 1
            allowed.append(a)
        return allowed

    # -- main loop ----------------------------------------------------------
    def run(self) -> ExplorationResult:
        cfg, g, s = self.cfg, self.graph, self.s
        started = time.time()
        history: list[str] = []
        trace: list[Action] = []
        steps = nav_streak = stale_resets = lost = 0
        last: tuple[str, Action] | None = None     # edge waiting for its destination
        fresh = True
        stop_reason = "step budget used"

        self._reset(0)
        idle = errors = 0                          # loop turns without an action / device hiccups
        try:
            while steps < cfg.max_steps:
                idle += 1
                if idle > 12:
                    stop_reason = "the app would not stay in the foreground"
                    break
                try:
                    obs = s.observe()
                except DeviceError as exc:
                    errors += 1
                    self.log.append(f"step {steps}: device error: {exc}")
                    if errors > 5:
                        stop_reason = "too many device errors"
                        break
                    s.sleep(2.0)
                    continue
                screen = obs.screen

                if screen.package != cfg.package:
                    if last:
                        g.add_edge(last[0], last[1], OUT)
                        last = None
                    lost += 1
                    if lost > 3 or not s.ensure_in_app():
                        self.log.append(f"step {steps}: lost the app, resetting")
                        self._reset(steps)
                        trace, fresh, lost = [], True, 0
                    continue
                lost = 0

                sig = screen.signature
                is_new = g.add_screen(screen, obs.shot, steps)
                if fresh:
                    g.entry.add(sig)
                    fresh = False
                if last:
                    g.add_edge(last[0], last[1], sig)
                    last = None
                if is_new:
                    self.log.append(f"step {steps}: new screen {sig} "
                                    f"({screen.title or screen.activity.rsplit('.', 1)[-1]})")
                    self._screen_oracles(obs, trace, steps)

                allowed = self._allowed_actions(screen, sig)
                g.set_candidates(sig, allowed)
                pending = [a for a in allowed if a.id not in g.explored[sig]]
                if not pending:
                    # Candidates remembered from an earlier variant of this screen
                    # (rows that scrolled away, content that changed) are not
                    # reachable right now. Retire them so the frontier can empty.
                    for stale in g.pending(sig):
                        g.mark_explored(sig, stale.id)

                if pending:
                    action = self.policy.choose(screen, pending, history)
                    exploring = True
                    nav_streak = 0
                    stale_resets = 0
                else:
                    action = g.next_hop(sig)
                    exploring = False
                    nav_streak += 1
                    if action is None or nav_streak > cfg.max_nav_steps:
                        if g.frontier_reachable_from_entry() and stale_resets < cfg.max_resets_without_progress:
                            self.log.append(f"step {steps}: nothing new reachable from here, resetting")
                            stale_resets += 1
                            nav_streak = 0
                            self._reset(steps)
                            trace, fresh = [], True
                            continue
                        stop_reason = "nothing left to explore" if not g.frontier() else "remaining screens unreachable"
                        break

                if exploring:
                    g.mark_explored(sig, action.id)
                try:
                    done = s.perform(action, screen)
                except DeviceError as exc:
                    self.log.append(f"step {steps}: device error: {exc}")
                    errors += 1
                    done = False
                if not done:
                    if not exploring:
                        g.edges.get(sig, {}).pop(action.id, None)   # that route no longer exists
                    continue
                idle = 0
                steps += 1
                trace.append(action)
                history.append(f"{action.describe()} on \"{screen.title or sig}\"")
                self.log.append(f"step {steps}: {'' if exploring else '(nav) '}{action.describe()}")

                events = s.poll_events()
                if events:
                    for raw in events:
                        self._record(raw, sig, trace, steps, obs.shot)
                    g.add_edge(sig, action, CRASHED)
                    history[-1] += " -> APP CRASHED"
                    self._reset(steps)
                    trace, fresh = [], True
                    continue
                last = (sig, action)
        except KeyboardInterrupt:
            stop_reason = "stopped by you (Ctrl-C); reporting what was found so far"
        except DeviceError as exc:
            stop_reason = f"the device stopped responding ({exc})"

        return ExplorationResult(
            findings=list(self.findings.values()), graph=g, skipped=self.skipped, steps=steps,
            duration_s=time.time() - started, stop_reason=stop_reason, log=self.log,
        )
