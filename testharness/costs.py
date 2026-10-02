"""Cost report for harness runs: local tokens, GPU time, energy, and the cloud API bill avoided.

Sources (all written by the harness itself):
- <runs dir>/<run>/transcript.jsonl   one line per agent step (coder tokens, generation seconds)
- <runs dir>/<run>/result.json        final report (RESULT: PASS | FAIL | BLOCKED)
- runs/jobs/<job>/job.json            tasks Claude delegated through the local-tester bridge
- runs/vlm_usage.jsonl                every vision-model request (tokens, GPU seconds, cooldown)

Energy is an estimate: Apple doesn't expose per-process power without sudo, so GPU-busy seconds
are multiplied by an assumed package power (--watts). Measure your own with
`sudo powermetrics --samplers cpu_power,gpu_power -i 1000` during a run and pass that value.
"""

from __future__ import annotations

import html
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

HARNESS_DIR = Path(__file__).resolve().parents[1]

# Claude API list prices, USD per million tokens (from the claude-api skill's model table,
# cached 2026-09-25). Images are billed as input tokens. Cache reads apply to the part of
# each prompt that repeats the previous step (what an agent loop with prompt caching pays).
PRICES = {
    "claude-haiku-4-5": {"label": "Haiku 4.5", "input": 1.00, "output": 5.00, "cache_read": 0.10},
    "claude-sonnet-5-5": {"label": "Sonnet 5.5", "input": 2.00, "output": 10.00, "cache_read": 0.20},
    "claude-opus-5-5": {"label": "Opus 5.5", "input": 4.00, "output": 20.00, "cache_read": 0.20},
}
PRICES_AS_OF = "2026-09-25"


@dataclass
class Run:
    id: str
    path: Path
    task: str = ""
    start: float = 0.0
    end: float = 0.0
    steps: int = 0
    outcome: str = "unknown"
    via_claude: bool = False
    claude_tokens: int = 0  # task + report Claude itself read/wrote (estimate, ~4 chars/token)
    # coder (local agent model)
    coder_new: int = 0       # prompt tokens actually processed (after KV-cache reuse)
    coder_prompt: int = 0    # full prompt size summed over steps (what an uncached API would bill)
    coder_out: int = 0
    coder_seconds: float = 0.0
    # vision (Artemis' model)
    vlm_requests: int = 0
    vlm_prompt: int = 0
    vlm_out: int = 0
    vlm_images: int = 0
    vlm_seconds: float = 0.0
    vlm_cooldown: float = 0.0
    # machine load while the run was going (from <run>/usage.jsonl, sampled every 2 s)
    gpu_avg: float | None = None
    gpu_peak: float | None = None
    cpu_avg: float | None = None
    cpu_peak: float | None = None

    @property
    def local_tokens(self) -> int:
        return self.coder_new + self.coder_out + self.vlm_prompt + self.vlm_out

    @property
    def gpu_seconds(self) -> float:
        return self.coder_seconds + self.vlm_seconds

    def api_cost(self, model: str) -> float:
        p = PRICES[model]
        cached = max(self.coder_prompt - self.coder_new, 0)
        usd = (self.coder_new * p["input"] + cached * p["cache_read"] + self.coder_out * p["output"]
               + self.vlm_prompt * p["input"] + self.vlm_out * p["output"])
        return usd / 1e6


@dataclass
class Report:
    runs: list[Run]
    watts: float
    kwh_price: float
    compare: str
    unattributed_vlm: dict = field(default_factory=dict)

    def energy_kwh(self, run: Run) -> float:
        return run.gpu_seconds * self.watts / 3.6e6


def _read_jsonl(path: Path) -> list[dict]:
    out = []
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def _load_run(run_dir: Path) -> Run | None:
    events = _read_jsonl(run_dir / "transcript.jsonl")
    if not events:
        return None
    run = Run(id=run_dir.name, path=run_dir, start=events[0]["t"], end=events[-1]["t"])
    for ev in events:
        kind = ev.get("event")
        if kind == "start":
            run.task = ev.get("task", "")
        elif kind == "model":
            run.steps = max(run.steps, ev.get("step", 0))
            run.coder_new += ev.get("prompt_tokens", 0)
            run.coder_prompt += ev.get("total_prompt_tokens", ev.get("prompt_tokens", 0))
            run.coder_out += ev.get("generated_tokens", 0)
            run.coder_seconds += ev.get("seconds", 0.0)
        elif kind == "finish":
            run.outcome = "done"
        elif kind == "max_steps":
            run.outcome = "max steps"
        elif kind == "loop_abort":
            run.outcome = "BLOCKED"
    samples = [u for u in _read_jsonl(run_dir / "usage.jsonl") if u.get("gpu") is not None]
    if samples:
        gpu = [u["gpu"] for u in samples]
        cpu = [u["cpu"] for u in samples]
        run.gpu_avg, run.gpu_peak = sum(gpu) / len(gpu), max(gpu)
        run.cpu_avg, run.cpu_peak = sum(cpu) / len(cpu), max(cpu)
    result = run_dir / "result.json"
    if result.exists():
        final = json.loads(result.read_text()).get("final_text", "")
        m = re.search(r"RESULT:\s*(PASS|FAIL|BLOCKED)", final)
        if m:
            run.outcome = m.group(1)
        job = run_dir / "job.json"
        if job.exists():
            run.via_claude = True
            task = json.loads(job.read_text()).get("task", "")
            run.claude_tokens = (len(task) + len(final)) // 4
    elif run.outcome == "unknown":
        run.outcome = "running" if time.time() - run.end < 900 else "stopped"
    return run


def collect(watts: float, kwh_price: float, compare: str, dirs: list[Path] | None = None) -> Report:
    dirs = dirs or [HARNESS_DIR / "runs", HARNESS_DIR / "android" / "runs", HARNESS_DIR / "runs" / "jobs"]
    runs: dict[Path, Run] = {}
    for d in dirs:
        for run_dir in sorted(d.glob("*/")):
            run = _load_run(run_dir)
            if run:
                runs[run_dir.resolve()] = run
    ordered = sorted(runs.values(), key=lambda r: r.start)

    # Vision requests belong to the run whose time window they fall in (Artemis is driven by
    # one run at a time; the bridge refuses concurrent jobs).
    leftover = {"requests": 0, "seconds": 0.0}
    for req in _read_jsonl(HARNESS_DIR / "runs" / "vlm_usage.jsonl"):
        t = req.get("t", 0)
        owner = next((r for r in ordered if r.start - 2 <= t <= r.end + 30), None)
        if owner is None:
            leftover["requests"] += 1
            leftover["seconds"] += req.get("gpu_seconds", 0.0)
            continue
        owner.vlm_requests += 1
        owner.vlm_prompt += req.get("prompt_tokens") or 0
        owner.vlm_out += req.get("completion_tokens") or 0
        owner.vlm_images += req.get("images") or 0
        owner.vlm_seconds += req.get("gpu_seconds") or 0.0
        owner.vlm_cooldown += req.get("cooldown_seconds") or 0.0
    return Report(ordered, watts, kwh_price, compare, leftover)


# ── rendering ──────────────────────────────────────────────────────────────────────────────

def _fmt_int(n: float) -> str:
    n = float(n)
    if n >= 1e6:
        return f"{n / 1e6:.1f}M"
    if n >= 1e4:
        return f"{n / 1e3:.0f}k"
    if n >= 1e3:
        return f"{n / 1e3:.1f}k"
    return f"{n:.0f}"


def _fmt_usd(x: float) -> str:
    return f"${x:,.2f}" if x >= 0.995 else (f"${x:.3f}" if x >= 0.0095 else f"${x:.4f}")


def _load(avg: float | None, peak: float | None) -> str:
    return "–" if avg is None else f"{avg:.0f}% / {peak:.0f}%"


def _fmt_dur(s: float) -> str:
    return f"{s / 60:.1f} min" if s >= 90 else f"{s:.0f} s"


def _nice_max(v: float) -> float:
    if v <= 0:
        return 1
    mag = 10 ** (len(str(int(v))) - 1)
    for step in (1, 2, 2.5, 5, 10):
        if v <= step * mag:
            return step * mag
    return 10 * mag


def _stacked_bars(runs: list[Run], series: list[tuple[str, str, callable]], unit_fmt, title: str,
                  aria: str) -> str:
    """Vertical stacked bars, one per run. series = [(label, css var, value fn)]."""
    w, h, left, bottom, top = 760, 240, 52, 36, 12
    plot_w, plot_h = w - left - 12, h - bottom - top
    totals = [sum(fn(r) for _, _, fn in series) for r in runs]
    ymax = _nice_max(max(totals, default=0))
    n = max(len(runs), 1)
    slot = plot_w / n
    bar_w = min(36, slot * 0.6)
    parts = [f'<svg viewBox="0 0 {w} {h}" role="img" aria-label="{html.escape(aria)}" class="chart">']
    for i in range(5):  # recessive gridlines + ticks
        v = ymax * i / 4
        y = top + plot_h - plot_h * i / 4
        parts.append(f'<line x1="{left}" x2="{w - 12}" y1="{y:.1f}" y2="{y:.1f}" class="{"axis" if i == 0 else "grid"}"/>')
        parts.append(f'<text x="{left - 8}" y="{y + 4:.1f}" class="tick" text-anchor="end">{unit_fmt(v)}</text>')
    for i, run in enumerate(runs):
        x = left + slot * i + (slot - bar_w) / 2
        y = top + plot_h
        segs = [(label, var, fn(run)) for label, var, fn in series if fn(run) > 0]
        for j, (label, var, value) in enumerate(segs):
            seg_h = plot_h * value / ymax
            gap = 2 if j > 0 else 0  # 2px surface gap between stacked fills
            y -= seg_h
            rect_h = max(seg_h - gap, 0.5)
            is_top = j == len(segs) - 1
            rx = 4 if is_top and rect_h > 6 else 0
            tip = html.escape(f"{run.id} ({time.strftime('%H:%M', time.localtime(run.start))}) · {label}: {unit_fmt(value)}")
            if rx:  # round only the data end (top), keep the baseline square
                parts.append(f'<path d="M{x:.1f},{y + rect_h:.1f} V{y + rx:.1f} Q{x:.1f},{y:.1f} {x + rx:.1f},{y:.1f} '
                             f'H{x + bar_w - rx:.1f} Q{x + bar_w:.1f},{y:.1f} {x + bar_w:.1f},{y + rx:.1f} '
                             f'V{y + rect_h:.1f} Z" style="fill:var({var})" data-tip="{tip}"/>')
            else:
                parts.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar_w:.1f}" height="{rect_h:.1f}" '
                             f'style="fill:var({var})" data-tip="{tip}"/>')
        label = time.strftime("%H:%M", time.localtime(run.start))
        parts.append(f'<text x="{x + bar_w / 2:.1f}" y="{h - bottom + 16}" class="tick" text-anchor="middle">{html.escape(label)}</text>')
    parts.append("</svg>")
    legend = "".join(f'<span class="key"><i style="background:var({var})"></i>{html.escape(label)}</span>'
                     for label, var, _ in series)
    return (f'<figure class="card"><figcaption><h2>{html.escape(title)}</h2><div class="legend">{legend}</div>'
            f'</figcaption><div class="scroll">{"".join(parts)}</div></figure>')


def render(report: Report) -> str:
    runs = report.runs
    cmp_model = report.compare
    total_tokens = sum(r.local_tokens for r in runs)
    gpu_s = sum(r.gpu_seconds for r in runs)
    cooldown_s = sum(r.vlm_cooldown for r in runs)
    kwh = sum(report.energy_kwh(r) for r in runs)
    api_usd = sum(r.api_cost(cmp_model) for r in runs)
    claude_runs = [r for r in runs if r.via_claude]
    claude_tokens = sum(r.claude_tokens for r in claude_runs)

    tiles = [
        ("Runs", str(len(runs)), f"{len(claude_runs)} delegated by Claude"),
        ("Local tokens", _fmt_int(total_tokens), f"coder {_fmt_int(sum(r.coder_new + r.coder_out for r in runs))} · "
                                                f"vision {_fmt_int(sum(r.vlm_prompt + r.vlm_out for r in runs))}"),
        ("GPU busy", _fmt_dur(gpu_s), f"+ {_fmt_dur(cooldown_s)} enforced cooldown"),
        ("Energy (est.)", f"{kwh * 1000:.1f} Wh", f"{_fmt_usd(kwh * report.kwh_price)} electricity at ${report.kwh_price}/kWh"),
        (f"Cloud API equivalent", _fmt_usd(api_usd), f"same tokens on {PRICES[cmp_model]['label']}"),
        ("Claude tokens used", _fmt_int(claude_tokens), "task + report only, for delegated runs (est.)"),
    ]
    tiles_html = "".join(f'<div class="tile"><div class="tlabel">{html.escape(a)}</div><div class="tvalue">{html.escape(b)}</div>'
                         f'<div class="tsub">{html.escape(c)}</div></div>' for a, b, c in tiles)

    recent = runs[-24:]
    tokens_chart = _stacked_bars(
        recent, [("Coder model", "--series-1", lambda r: r.coder_new + r.coder_out),
                 ("Vision model", "--series-2", lambda r: r.vlm_prompt + r.vlm_out)],
        _fmt_int, "Local tokens per run", "Stacked bars of coder and vision tokens for each run")
    gpu_chart = _stacked_bars(
        recent, [("Coder model", "--series-1", lambda r: r.coder_seconds),
                 ("Vision model", "--series-2", lambda r: r.vlm_seconds),
                 ("Cooldown (GPU idle)", "--neutral", lambda r: r.vlm_cooldown)],
        lambda v: f"{v:.0f}s", "GPU time per run", "Stacked bars of GPU busy time and cooldown for each run")

    rows = []
    for r in reversed(runs):
        badge = {"PASS": "good", "FAIL": "critical", "BLOCKED": "serious"}.get(r.outcome, "muted")
        icon = {"good": "✓", "critical": "✕", "serious": "!"}.get(badge, "…" if r.outcome == "running" else "·")
        rows.append(
            f"<tr><td>{time.strftime('%H:%M', time.localtime(r.start))} · {html.escape(r.id)}{' <span class=via>via Claude</span>' if r.via_claude else ''}</td>"
            f"<td class=task title='{html.escape(r.task)}'>{html.escape(r.task[:70])}</td>"
            f"<td><span class='badge {badge}'>{icon} {html.escape(r.outcome)}</span></td>"
            f"<td class=num>{r.steps}</td><td class=num>{_fmt_int(r.coder_new)} / {_fmt_int(r.coder_prompt)}</td>"
            f"<td class=num>{_fmt_int(r.coder_out)}</td><td class=num>{r.vlm_requests}</td>"
            f"<td class=num>{_fmt_int(r.vlm_prompt + r.vlm_out)}</td><td class=num>{r.vlm_images}</td>"
            f"<td class=num>{r.gpu_seconds:.0f}s</td><td class=num>{r.vlm_cooldown:.0f}s</td>"
            f"<td class=num>{_load(r.gpu_avg, r.gpu_peak)}</td><td class=num>{_load(r.cpu_avg, r.cpu_peak)}</td>"
            f"<td class=num>{report.energy_kwh(r) * 1000:.2f}</td>"
            + "".join(f"<td class=num>{_fmt_usd(r.api_cost(m))}</td>" for m in PRICES) + "</tr>")
    price_rows = "".join(f"<tr><td>{p['label']}</td><td class=num>${p['input']:.2f}</td><td class=num>${p['cache_read']:.2f}</td>"
                         f"<td class=num>${p['output']:.2f}</td><td class=num>{_fmt_usd(sum(r.api_cost(m) for r in runs))}</td></tr>"
                         for m, p in PRICES.items())
    left = report.unattributed_vlm
    stray = (f"<p class=note>{left['requests']} vision requests ({left['seconds']:.0f}s GPU) happened outside any run "
             f"(manual tests) and are not counted.</p>" if left.get("requests") else "")

    return TEMPLATE.format(
        generated=time.strftime("%Y-%m-%d %H:%M"), tiles=tiles_html, tokens_chart=tokens_chart, gpu_chart=gpu_chart,
        rows="".join(rows) or "<tr><td colspan=17>No runs yet.</td></tr>",
        price_heads="".join(f"<th class=num>{p['label']} $</th>" for p in PRICES.values()),
        price_rows=price_rows, watts=report.watts, kwh_price=report.kwh_price, as_of=PRICES_AS_OF, stray=stray)


TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Harness Costs</title>
<style>
:root {{
  color-scheme: light;
  --page: #f9f9f7; --surface-1: #fcfcfb; --ink: #0b0b0b; --ink-2: #52514e; --muted: #898781;
  --grid: #e1e0d9; --axis: #c3c2b7; --ring: rgba(11,11,11,0.10);
  --series-1: #2a78d6; --series-2: #eb6834; --neutral: #d6d5cf;
  --good: #0ca30c; --serious: #ec835a; --critical: #d03b3b;
}}
@media (prefers-color-scheme: dark) {{
  :root:where(:not([data-theme="light"])) {{
    color-scheme: dark;
    --page: #0d0d0d; --surface-1: #1a1a19; --ink: #ffffff; --ink-2: #c3c2b7; --muted: #898781;
    --grid: #2c2c2a; --axis: #383835; --ring: rgba(255,255,255,0.10);
    --series-1: #3987e5; --series-2: #d95926; --neutral: #4a4a46;
  }}
}}
:root[data-theme="dark"] {{
  color-scheme: dark;
  --page: #0d0d0d; --surface-1: #1a1a19; --ink: #ffffff; --ink-2: #c3c2b7; --muted: #898781;
  --grid: #2c2c2a; --axis: #383835; --ring: rgba(255,255,255,0.10);
  --series-1: #3987e5; --series-2: #d95926; --neutral: #4a4a46;
}}
* {{ box-sizing: border-box; }}
body {{ margin: 0; background: var(--page); color: var(--ink); font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }}
main {{ max-width: 1120px; margin: 0 auto; padding: 28px 20px 48px; }}
h1 {{ font-size: 22px; margin: 0 0 4px; }}
h2 {{ font-size: 15px; margin: 0; }}
.sub {{ color: var(--ink-2); margin: 0 0 20px; }}
.tiles {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr)); gap: 12px; margin-bottom: 16px; }}
.tile, .card {{ background: var(--surface-1); border: 1px solid var(--ring); border-radius: 10px; }}
.tile {{ padding: 14px 16px; }}
.tlabel {{ color: var(--ink-2); font-size: 12px; }}
.tvalue {{ font-size: 26px; font-weight: 600; margin: 2px 0; }}
.tsub {{ color: var(--muted); font-size: 12px; }}
.charts {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(420px, 1fr)); gap: 12px; margin-bottom: 16px; }}
.card {{ margin: 0; padding: 14px 16px; }}
figcaption {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 8px; }}
.legend {{ display: flex; gap: 14px; flex-wrap: wrap; color: var(--ink-2); font-size: 12px; }}
.key i {{ display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 6px; vertical-align: -1px; }}
.scroll {{ overflow-x: auto; }}
.chart {{ width: 100%; min-width: 380px; height: auto; display: block; }}
.chart .grid {{ stroke: var(--grid); stroke-width: 1; }}
.chart .axis {{ stroke: var(--axis); stroke-width: 1; }}
.chart .tick {{ fill: var(--muted); font-size: 11px; font-variant-numeric: tabular-nums; }}
.chart [data-tip] {{ cursor: default; }}
.chart [data-tip]:hover {{ opacity: .85; }}
table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
th, td {{ text-align: left; padding: 7px 8px; border-bottom: 1px solid var(--grid); white-space: nowrap; }}
th {{ color: var(--ink-2); font-weight: 500; }}
.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
td.task {{ max-width: 280px; overflow: hidden; text-overflow: ellipsis; }}
.badge {{ font-weight: 600; }}
.badge.good {{ color: var(--good); }} .badge.serious {{ color: var(--serious); }} .badge.critical {{ color: var(--critical); }}
.badge.muted {{ color: var(--muted); }}
.via {{ color: var(--muted); font-size: 11px; }}
.note {{ color: var(--ink-2); font-size: 12.5px; margin: 8px 0 0; }}
.cols {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 12px; margin-top: 16px; }}
#tip {{ position: fixed; pointer-events: none; background: var(--surface-1); color: var(--ink); border: 1px solid var(--ring);
       border-radius: 6px; padding: 5px 8px; font-size: 12px; box-shadow: 0 2px 8px rgba(0,0,0,.15); }}
</style></head>
<body><main>
<h1>Harness Costs</h1>
<p class="sub">Local model runs: tokens, GPU time, energy, and what the same work would cost on the Claude API. Generated {generated}.</p>
<section class="tiles">{tiles}</section>
<section class="charts">{tokens_chart}{gpu_chart}</section>
<section class="card"><h2 style="margin-bottom:8px">Runs</h2><div class="scroll"><table>
<thead><tr><th>Run</th><th>Task</th><th>Result</th><th class=num>Steps</th><th class=num>Coder in (new / full)</th>
<th class=num>Coder out</th><th class=num>Vision calls</th><th class=num>Vision tokens</th><th class=num>Images</th>
<th class=num>GPU</th><th class=num>Cooldown</th><th class=num>GPU load avg / peak</th><th class=num>CPU load avg / peak</th><th class=num>Wh</th>{price_heads}</tr></thead>
<tbody>{rows}</tbody></table></div>{stray}</section>
<section class="cols">
<div class="card"><h2 style="margin-bottom:8px">Claude API prices used (per 1M tokens, as of {as_of})</h2>
<table><thead><tr><th>Model</th><th class=num>Input</th><th class=num>Cache read</th><th class=num>Output</th><th class=num>All runs</th></tr></thead>
<tbody>{price_rows}</tbody></table></div>
<div class="card"><h2 style="margin-bottom:8px">How these numbers are made</h2>
<p class=note><b>Local tokens</b> are counted by the local models' own tokenizers; the Claude tokenizer counts differ, so API equivalents are estimates (roughly ±25%).</p>
<p class=note><b>Coder in (new / full)</b>: the harness reuses its KV cache, so only "new" tokens are computed locally. The API equivalent bills new tokens at the input price and the repeated part at the cache-read price.</p>
<p class=note><b>Energy</b> = GPU-busy seconds × {watts} W assumed package power, at ${kwh_price}/kWh. The emulator's own power is not included. Measure real power with <code>sudo powermetrics --samplers cpu_power,gpu_power -i 1000</code> and pass <code>--watts</code>.</p>
<p class=note><b>GPU / CPU load</b> is sampled every 2 s during each run (GPU from the same counters as Activity Monitor; CPU is the whole machine). Watch it live with <code>testharness monitor</code>.</p>
<p class=note><b>Cooldown</b> is idle GPU time the quiet vision server inserts between requests to limit heat and fan noise.</p>
</div></section>
</main>
<div id="tip" hidden></div>
<script>
const tip = document.getElementById('tip');
document.querySelectorAll('[data-tip]').forEach(el => {{
  el.addEventListener('mousemove', e => {{ tip.textContent = el.dataset.tip; tip.hidden = false;
    tip.style.left = (e.clientX + 12) + 'px'; tip.style.top = (e.clientY + 12) + 'px'; }});
  el.addEventListener('mouseleave', () => {{ tip.hidden = true; }});
}});
</script>
</body></html>
"""


def write_dashboard(out: Path | None = None, watts: float = 35.0, kwh_price: float = 0.15,
                    compare: str = "claude-sonnet-5-5") -> Path:
    report = collect(watts, kwh_price, compare)
    out = out or HARNESS_DIR / "runs" / "dashboard.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(report))
    return out
