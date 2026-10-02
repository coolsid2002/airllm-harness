"""Write the deliverable: one self-contained HTML file a developer can open
offline or receive by email, plus machine-readable JSON next to it."""
from __future__ import annotations

import base64
import datetime as dt
import html
import json
import os

from .config import Config
from .explorer import ExplorationResult, Finding
from .oracles import SEVERITY_ORDER

RULE_NAMES = {
    "crash": "Crash",
    "anr": "App not responding",
    "blank_screen": "Blank screen",
    "placeholder_text": "Unfinished text",
    "visual": "Visual defect (AI review)",
    "unlabeled_control": "Accessibility: missing label",
    "small_touch_target": "Accessibility: small tap target",
}

CSS = """
:root{--bg:#F6F7F9;--surface:#FFFFFF;--ink:#15202B;--muted:#5A6876;--rule:#DCE1E7;
--critical:#B4232F;--high:#C85A0A;--medium:#8A6A00;--low:#2F6690;--ok:#1D6F4F;--mark:#E5484D}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#10161D;--surface:#18212B;
--ink:#E6EBF0;--muted:#9AA7B4;--rule:#2A3643;--critical:#F0717B;--high:#F29B55;--medium:#D9B84A;
--low:#7FB2D9;--ok:#5CC49A}}
:root[data-theme="dark"]{--bg:#10161D;--surface:#18212B;--ink:#E6EBF0;--muted:#9AA7B4;--rule:#2A3643;
--critical:#F0717B;--high:#F29B55;--medium:#D9B84A;--low:#7FB2D9;--ok:#5CC49A}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:16px/1.55 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}
main{max-width:940px;margin:0 auto;padding:48px 24px 96px}
h1{font-size:clamp(28px,5vw,40px);line-height:1.08;letter-spacing:-.02em;margin:0 0 10px;font-weight:700}
h2{font-size:22px;line-height:1.25;margin:0 0 6px;font-weight:650;letter-spacing:-.01em}
h3{font-size:15px;margin:22px 0 8px;font-weight:650}
p{margin:0 0 12px;max-width:68ch}
.muted{color:var(--muted)}
.lede{font-size:19px;line-height:1.45;max-width:60ch;margin-bottom:20px}
.tally{display:flex;flex-wrap:wrap;margin:0 0 8px;padding:0;list-style:none}
.tally li{margin:0 22px 8px 0}
.tally b{font-size:26px;font-weight:700;letter-spacing:-.02em;margin-right:6px}
.facts{display:flex;flex-wrap:wrap;margin:24px 0 0;padding:16px 0 0;border-top:1px solid var(--rule);font-size:14px}
.facts div{flex:1 1 190px;margin:0 24px 10px 0}
.facts dt{color:var(--muted)}.facts dd{margin:0}
section{margin-top:56px}
.bug{background:var(--surface);border-left:5px solid var(--sev);border-radius:0;padding:22px 24px 24px;margin:0 0 20px}
.bug.critical{--sev:var(--critical)}.bug.high{--sev:var(--high)}.bug.medium{--sev:var(--medium)}.bug.low{--sev:var(--low)}
.sev{color:var(--sev);font-weight:650}
.meta{font-size:14px;color:var(--muted);margin-bottom:4px}
.strip{display:flex;overflow-x:auto;padding:4px 2px 12px;margin:0;list-style:none;
scroll-snap-type:x proximity}
.strip li{flex:0 0 164px;margin-right:14px;scroll-snap-align:start;font-size:13.5px;line-height:1.35}
.frame{position:relative;border:1px solid var(--rule);border-radius:12px;overflow:hidden;background:var(--bg);margin-bottom:8px}
.frame img{display:block;width:100%;height:auto}
.dot{position:absolute;width:26px;height:26px;margin:-13px 0 0 -13px;border-radius:50%;
border:3px solid var(--mark);background:color-mix(in srgb,var(--mark) 25%,transparent)}
.n{font-weight:700;margin-right:4px}
.result .frame{border-color:var(--sev);border-width:2px}
pre{background:var(--bg);border:1px solid var(--rule);border-radius:6px;padding:12px 14px;margin:0;
overflow-x:auto;font:12.5px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;white-space:pre}
details{margin-top:14px}summary{cursor:pointer;font-weight:650}
summary:focus-visible,a:focus-visible{outline:2px solid var(--low);outline-offset:3px}
a{color:var(--low)}
.plain{padding-left:20px;margin:8px 0}.plain li{margin-bottom:4px}
.gallery{display:flex;flex-wrap:wrap;margin-top:14px}
.gallery figure{flex:0 0 120px;margin:0 14px 16px 0;font-size:12.5px;color:var(--muted)}
.empty{background:var(--surface);padding:20px 24px;border-left:5px solid var(--ok)}
@media (max-width:560px){main{padding:28px 16px 64px}.bug{padding:18px 16px}}
"""


def _img(run_dir: str, rel: str) -> str:
    path = os.path.join(run_dir, rel) if rel else ""
    if not path or not os.path.exists(path):
        return ""
    with open(path, "rb") as fh:
        return "data:image/jpeg;base64," + base64.b64encode(fh.read()).decode("ascii")


def _e(text) -> str:
    return html.escape(str(text), quote=True)


def _frame(src: str, caption: str, n: int | None, dot: tuple[float, float] | None, result=False) -> str:
    marker = ""
    if dot:
        marker = f'<span class="dot" style="left:{dot[0]:.1f}%;top:{dot[1]:.1f}%"></span>'
    image = f'<img src="{src}" alt="" loading="lazy">' if src else ""
    num = f'<span class="n">{n}.</span>' if n else ""
    return (f'<li{" class=result" if result else ""}><div class="frame">{image}{marker}</div>'
            f'{num}{_e(caption)}</li>')


def _bug(f: Finding, run_dir: str, size: tuple[int, int]) -> str:
    steps = f.repro if f.status == "confirmed" else f.trace
    frames = []
    for i, action in enumerate(steps):
        src = _img(run_dir, f.repro_shots[i]) if i < len(f.repro_shots) else ""
        dot = None
        if action.kind in ("tap", "type") and size[0] and size[1] and (action.x or action.y):
            dot = (100 * action.x / size[0], 100 * action.y / size[1])
        frames.append(_frame(src, action.describe(), i + 1, dot if src else None))
    result_src = _img(run_dir, f.repro_shots[len(steps)]) if len(f.repro_shots) > len(steps) else _img(run_dir, f.shot)
    frames.append(_frame(result_src, "Result: " + f.title, None, None, result=True))

    if f.status == "confirmed":
        n = len(steps)
        verdict = ("Visible on the first screen of a fresh install." if n == 0 else
                   f"Reproduced from a fresh install in {n} step{'s' if n != 1 else ''}.")
    else:
        verdict = "Seen once during exploration. It did not happen again on replay."
    video = f'<p><a href="{_e(f.video)}">Watch the reproduction video</a></p>' if f.video else ""
    return f"""
<article class="bug {_e(f.severity)}" id="{_e(f.id)}">
  <p class="meta">{_e(f.id)}, <span class="sev">{_e(f.severity)}</span>, {_e(RULE_NAMES.get(f.rule, f.rule))}</p>
  <h2>{_e(f.title)}</h2>
  <p class="muted">{verdict}</p>
  <h3>Steps to reproduce</h3>
  <ol class="strip">{''.join(frames)}</ol>
  {video}
  <h3>Evidence</h3>
  <pre>{_e(f.detail)}</pre>
</article>"""


def write_report(result: ExplorationResult, findings: list[Finding], cfg: Config, run_dir: str,
                 device_info: dict, usage=None, judge_log: list[str] | None = None) -> str:
    confirmed = [f for f in findings if f.status == "confirmed"]
    others = [f for f in findings if f.status != "confirmed"]
    confirmed.sort(key=lambda f: (SEVERITY_ORDER.get(f.severity, 9), f.step))
    size = tuple(int(v) for v in str(device_info.get("screen", "0x0")).split("x"))

    counts = {sev: sum(1 for f in confirmed if f.severity == sev) for sev in SEVERITY_ORDER}
    tally = "".join(
        f'<li><b style="color:var(--{sev})">{n}</b> {sev}</li>' for sev, n in counts.items() if n
    )
    if confirmed:
        lede = (f"{len(confirmed)} confirmed bug{'s' if len(confirmed) != 1 else ''} in "
                f"{_e(cfg.package)}. Each one was found by an autonomous agent, then reproduced a "
                "second time from a clean install before it was allowed into this report.")
    else:
        lede = (f"No confirmed bugs in {_e(cfg.package)} on this run. That is not proof of "
                "quality: check the coverage section to see how much of the app was reached.")

    mins = max(1, round(result.duration_s / 60))
    facts = {
        "Screens discovered": len(result.graph.screens),
        "Actions performed": result.steps,
        "Exploration stopped because": result.stop_reason,
        "Exploration time": f"{mins} min",
        "Device": f"{device_info.get('model', '?')}, Android {device_info.get('android', '?')}",
        "Explorer": "LLM-guided" if cfg.policy == "llm" else "Heuristic (no LLM)",
    }
    if usage is not None and usage.calls:
        facts["LLM usage"] = f"{usage.calls} calls, {usage.input_tokens:,} in / {usage.output_tokens:,} out tokens"
        cost = usage.cost(cfg.prices_per_mtok)
        if cost is not None:
            facts["Estimated LLM cost"] = f"${cost:.2f}"
    facts_html = "".join(f"<div><dt>{_e(k)}</dt><dd>{_e(v)}</dd></div>" for k, v in facts.items())

    bugs_html = "".join(_bug(f, run_dir, size) for f in confirmed) or (
        '<div class="empty"><p>Nothing reproduced twice. Try a longer run (--steps), test '
        'credentials (--creds) so the agent can get past login, or the LLM explorer (--policy llm).</p></div>')

    others_html = ""
    if others:
        others_html = (
            f'<section><h2>Seen once, not confirmed</h2><p class="muted">{len(others)} finding'
            f'{"s" if len(others) != 1 else ""} did not reproduce (or exceeded the verification budget). '
            'Often flaky behaviour or timing. Listed for completeness, not counted as bugs.</p>'
            '<details><summary>Show unconfirmed findings</summary>'
            + "".join(_bug(f, run_dir, size) for f in others) + "</details></section>")

    skipped_html = ""
    if result.skipped:
        items = "".join(f"<li>{_e(s)}</li>" for s in sorted(set(result.skipped)))
        skipped_html = (
            '<section><h2>Not tested, for safety</h2><p class="muted">The agent does not buy, delete, '
            'or send anything on a real account. Re-run with <code style="white-space:nowrap">--sandbox</code> on a disposable account to '
            f'include these.</p><ul class="plain">{items}</ul></section>')

    gallery = "".join(
        f'<figure><div class="frame"><img src="{_img(run_dir, info.shot)}" alt="" loading="lazy"></div>'
        f'<figcaption>{_e(info.title or info.activity.rsplit(".", 1)[-1] or sig)}</figcaption></figure>'
        for sig, info in result.graph.screens.items() if info.shot
    )
    log_lines = "\n".join(result.log + ["", "Judge:"] + (judge_log or []))

    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Bug report for {_e(cfg.package)}</title><style>{CSS}</style></head>
<body><main>
<header>
  <p class="muted">Autonomous test run, {dt.datetime.now().strftime('%d %B %Y, %H:%M')}</p>
  <h1>Bug report for {_e(cfg.package)}</h1>
  <p class="lede">{lede}</p>
  <ul class="tally">{tally}</ul>
  <dl class="facts">{facts_html}</dl>
</header>
<section><h2 style="margin-bottom:18px">Confirmed bugs</h2>{bugs_html}</section>
{others_html}
{skipped_html}
<section><h2>Coverage</h2>
<p class="muted">Every distinct screen the agent reached. If an important screen is missing, the agent
could not get there: usually a login wall, a paywall or a guarded action.</p>
<div class="gallery">{gallery}</div></section>
<section><details><summary>Run log</summary><pre>{_e(log_lines)}</pre></details></section>
</main></body></html>"""

    out = os.path.join(run_dir, "report.html")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(page)
    with open(os.path.join(run_dir, "findings.json"), "w", encoding="utf-8") as fh:
        json.dump({
            "package": cfg.package,
            "confirmed": [f.to_dict() for f in confirmed],
            "unconfirmed": [f.to_dict() for f in others],
            "skipped_for_safety": sorted(set(result.skipped)),
            "stats": {"screens": len(result.graph.screens), "steps": result.steps,
                      "duration_s": round(result.duration_s, 1), "stop_reason": result.stop_reason},
        }, fh, indent=2)
    with open(os.path.join(run_dir, "graph.json"), "w", encoding="utf-8") as fh:
        json.dump(result.graph.to_json(), fh, indent=2)
    return out
