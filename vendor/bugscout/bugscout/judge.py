"""The judge: nothing is reported as a bug until it has been seen twice.

For each finding it resets the app, replays the path and checks whether the
same oracle fires again. It tries the shortest known route first, so the
repro steps in the report are as short as the app map allows, and falls back
to the exact path the explorer took.
"""
from __future__ import annotations

import os

from .actions import Action
from .config import Config
from .device import DeviceError
from .explorer import Finding
from .graph import ScreenGraph
from .oracles import (SEVERITY_ORDER, RawFinding, check_screen, looks_blank,
                      visual_check)
from .session import Session

_ELEMENT_RULES = {"unlabeled_control", "small_touch_target", "placeholder_text"}


def same_bug(finding: Finding, raw: RawFinding) -> bool:
    if finding.rule != raw.rule:
        return False
    if finding.rule in _ELEMENT_RULES:
        return bool(set(finding.elements) & set(raw.elements))
    return finding.signature == raw.signature


class Judge:
    def __init__(self, session: Session, graph: ScreenGraph, cfg: Config, llm=None, density: int = 420):
        self.s = session
        self.graph = graph
        self.cfg = cfg
        self.llm = llm
        self.density = density
        self.log: list[str] = []

    def verify_all(self, findings: list[Finding]) -> list[Finding]:
        ordered = sorted(findings, key=lambda f: (SEVERITY_ORDER.get(f.severity, 9), f.step))
        for n, finding in enumerate(ordered):
            if n >= self.cfg.max_verify:
                break
            try:
                self.verify(finding)
            except DeviceError as exc:
                self.log.append(f"{finding.id} could not be verified (device error: {exc})")
        return ordered

    # ----------------------------------------------------------------------
    def _paths(self, finding: Finding) -> list[list[Action]]:
        paths: list[list[Action]] = []
        short = self.graph.shortest_path(finding.screen_sig)
        if short is not None:
            trigger = finding.trace[-1:] if finding.kind == "event" else []
            paths.append(short + trigger)
        if [a.id for a in finding.trace] not in [[a.id for a in p] for p in paths]:
            paths.append(list(finding.trace))
        return paths

    def verify(self, finding: Finding) -> None:
        for path in self._paths(finding):
            video = ""
            if self.cfg.record_video:
                try:
                    self.s.device.start_recording()
                    video = os.path.join("videos", f"{finding.id}.mp4")
                    os.makedirs(os.path.join(self.s.run_dir, "videos"), exist_ok=True)
                except Exception:
                    video = ""
            ok, shots, performed = self._replay(path, finding)
            if video:
                try:
                    saved = self.s.device.stop_recording(os.path.join(self.s.run_dir, video))
                except Exception:
                    saved = False
                video = video if (saved and ok) else ""
            if ok:
                finding.status = "confirmed"
                finding.repro = path[:performed]   # a crash can fire before the path ends
                finding.repro_shots = shots
                finding.video = video
                self.log.append(f"{finding.id} confirmed in {len(path)} step(s): {finding.title}")
                return
        finding.status = "unconfirmed"
        self.log.append(f"{finding.id} did NOT reproduce: {finding.title}")

    def _replay(self, path: list[Action], finding: Finding) -> tuple[bool, list[str], int]:
        """Returns (reproduced, screenshots, number of actions performed)."""
        s = self.s
        shots: list[str] = []
        s.reset()
        for i, action in enumerate(path):
            obs = s.observe(f"{finding.id}_s{i + 1}")
            shots.append(obs.shot)
            if obs.screen.package != self.cfg.package and not s.ensure_in_app():
                return False, shots, i
            if not s.perform(action, obs.screen):
                return False, shots, i                   # the path no longer exists
            if any(same_bug(finding, raw) for raw in s.poll_events()):
                shots.append(s.observe(f"{finding.id}_after").shot)
                return True, shots, i + 1
            s.ensure_in_app()

        if finding.kind == "event":
            s.sleep(self.cfg.settle_s * 2)               # ANRs are reported late
            hit = any(same_bug(finding, raw) for raw in s.poll_events())
            if hit:
                shots.append(s.observe(f"{finding.id}_after").shot)
            return hit, shots, len(path)

        obs = s.observe(f"{finding.id}_final")
        shots.append(obs.shot)
        raws = check_screen(obs.screen, self.cfg, self.density, set())
        if finding.rule == "blank_screen":
            s.sleep(2.0)
            again = s.observe(f"{finding.id}_final2")
            return looks_blank(again.png, again.screen, self.cfg.package), shots, len(path)
        if finding.rule == "visual" and self.llm is not None:
            raws += visual_check(self.llm, obs.screen, obs.jpeg, self.cfg)
        return any(same_bug(finding, raw) for raw in raws), shots, len(path)
