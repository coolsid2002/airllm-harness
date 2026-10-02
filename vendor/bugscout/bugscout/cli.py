"""Command line: `bugscout run app.apk`, `bugscout demo`, `bugscout bench bench.json`."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time

from .config import Config
from .explorer import Explorer, Finding
from .judge import Judge
from .policy import HeuristicPolicy, LLMPolicy
from .report import write_report
from .session import Session


def run_pipeline(device, cfg: Config, llm=None, sleep=time.sleep, quiet: bool = False):
    """Explore, judge, report. Returns (findings, exploration result, report path)."""
    say = (lambda *_: None) if quiet else (lambda *a: print(*a, flush=True))
    os.makedirs(cfg.out_dir, exist_ok=True)
    session = Session(device, cfg, cfg.out_dir, sleep=sleep)
    density = device.density()

    policy = LLMPolicy(cfg, llm) if (cfg.policy == "llm" and llm is not None) else HeuristicPolicy(cfg)
    say(f"Exploring {cfg.package} for up to {cfg.max_steps} actions ({type(policy).__name__})...")
    explorer = Explorer(session, policy, cfg, llm=llm, density=density)
    result = explorer.run()
    say(f"  {len(result.graph.screens)} screens, {result.steps} actions, "
        f"{len(result.findings)} candidate finding(s). Stopped: {result.stop_reason}.")

    say("Reproducing each finding from a clean install...")
    judge = Judge(session, result.graph, cfg, llm=llm, density=density)
    findings = judge.verify_all(result.findings)
    for line in judge.log:
        say("  " + line)

    path = write_report(result, findings, cfg, cfg.out_dir, device.info(),
                        usage=getattr(llm, "usage", None), judge_log=judge.log)
    confirmed = sum(1 for f in findings if f.status == "confirmed")
    say(f"Done: {confirmed} confirmed bug(s). Report: {path}")
    return findings, result, path


def _make_llm(args, cfg: Config):
    if cfg.policy != "llm" and not cfg.visual_oracle:
        return None
    from .llm import AnthropicLLM
    return AnthropicLLM()


def _cfg_from_args(args) -> Config:
    cfg = Config(
        package=getattr(args, "package", "") or "",
        out_dir=args.out, max_steps=args.steps, policy=args.policy, seed=args.seed,
        sandbox=args.sandbox, visual_oracle=args.visual_oracle, record_video=not args.no_video,
    )
    if getattr(args, "creds", None):
        with open(args.creds, encoding="utf-8") as fh:
            cfg.credentials = json.load(fh)
    return cfg


def cmd_run(args) -> int:
    from .device import AdbDevice, DeviceError, package_from_apk
    cfg = _cfg_from_args(args)
    device = AdbDevice(serial=args.serial)
    try:
        device.check_connected()
        device.prepare()
        if args.apk:
            before = device.third_party_packages()
            print(f"Installing {args.apk}...")
            device.install(args.apk)
            if not cfg.package:
                cfg.package = package_from_apk(args.apk) or ""
            if not cfg.package:
                added = device.third_party_packages() - before
                if len(added) == 1:
                    cfg.package = added.pop()
        if not cfg.package:
            print("Could not work out the package name. Pass it with --package com.your.app",
                  file=sys.stderr)
            return 2
        run_pipeline(device, cfg, llm=_make_llm(args, cfg))
    except DeviceError as exc:
        print(f"Device problem: {exc}", file=sys.stderr)
        return 1
    return 0


def cmd_demo(args) -> int:
    from .fake_device import PACKAGE, FakeDevice
    cfg = _cfg_from_args(args)
    cfg.package, cfg.settle_s, cfg.record_video = PACKAGE, 0.0, False
    run_pipeline(FakeDevice(), cfg, llm=_make_llm(args, cfg), sleep=lambda _s: None)
    return 0


def score(findings: list[Finding], expected: list[dict]) -> dict:
    """Match confirmed findings against planted bugs.

    expected: [{"name": "...", "rule": "crash", "match": "regex over title+signature+detail"}]
    """
    confirmed = [f for f in findings if f.status == "confirmed"]
    hit_names, matched_ids = set(), set()
    for exp in expected:
        pattern = re.compile(exp.get("match", ""), re.I | re.S)
        for f in confirmed:
            if f.rule == exp.get("rule", f.rule) and pattern.search(f"{f.title}\n{f.signature}\n{f.detail}"):
                hit_names.add(exp["name"])
                matched_ids.add(f.id)
    extra = [f for f in confirmed if f.id not in matched_ids]
    return {
        "found": sorted(hit_names),
        "missed": sorted(e["name"] for e in expected if e["name"] not in hit_names),
        "unexpected": [f"{f.id} {f.title}" for f in extra],   # review by hand: real bug or false alarm?
        "recall": len(hit_names) / len(expected) if expected else None,
        "precision_lower_bound": len(matched_ids) / len(confirmed) if confirmed else None,
    }


def cmd_bench(args) -> int:
    """bench.json: {"apps": [{"apk": "...", "package": "...", "expected": [...]}]}"""
    from .device import AdbDevice
    with open(args.bench, encoding="utf-8") as fh:
        spec = json.load(fh)
    rows = []
    for app in spec["apps"]:
        cfg = _cfg_from_args(args)
        cfg.package = app["package"]
        cfg.out_dir = os.path.join(args.out, app["package"])
        device = AdbDevice(serial=args.serial)
        device.check_connected()
        device.prepare()
        if app.get("apk"):
            device.install(app["apk"])
        findings, result, _ = run_pipeline(device, cfg, llm=_make_llm(args, cfg))
        row = {"package": app["package"], "screens": len(result.graph.screens),
               "steps": result.steps, **score(findings, app.get("expected", []))}
        rows.append(row)
        print(json.dumps(row, indent=2))
    with open(os.path.join(args.out, "bench_results.json"), "w", encoding="utf-8") as fh:
        json.dump(rows, fh, indent=2)
    total_exp = sum(len(r["found"]) + len(r["missed"]) for r in rows)
    total_hit = sum(len(r["found"]) for r in rows)
    print(f"\nOverall recall: {total_hit}/{total_exp}. "
          f"Unexpected findings to review by hand: {sum(len(r['unexpected']) for r in rows)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bugscout", description="Autonomous Android app bug hunter.")
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p):
        p.add_argument("--out", default="bugscout_out", help="output folder")
        p.add_argument("--steps", type=int, default=150, help="exploration budget in actions")
        p.add_argument("--policy", choices=["heuristic", "llm"], default="heuristic")
        p.add_argument("--seed", type=int, default=0)
        p.add_argument("--sandbox", action="store_true",
                       help="disposable account: allow buy/delete/send style actions")
        p.add_argument("--visual-oracle", action="store_true",
                       help="let the strong model review each new screen (costs tokens)")
        p.add_argument("--no-video", action="store_true")
        p.add_argument("--creds", help="JSON file with test credentials, e.g. {\"email\":..., \"password\":...}")
        p.add_argument("--serial", help="adb serial, if more than one device is attached")

    p_run = sub.add_parser("run", help="test an APK (or an installed package) on a device/emulator")
    p_run.add_argument("apk", nargs="?", help="path to the APK; omit to test an installed app")
    p_run.add_argument("--package", help="package name, e.g. com.example.app")
    common(p_run)
    p_run.set_defaults(func=cmd_run)

    p_demo = sub.add_parser("demo", help="run the whole pipeline against a simulated app, no emulator needed")
    common(p_demo)
    p_demo.set_defaults(func=cmd_demo)

    p_bench = sub.add_parser("bench", help="run a benchmark file and score recall against planted bugs")
    p_bench.add_argument("bench")
    common(p_bench)
    p_bench.set_defaults(func=cmd_bench)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
