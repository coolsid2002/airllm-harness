import json
from pathlib import Path

from testharness import costs


def _write(run_dir: Path, events, result=None, job=None):
    run_dir.mkdir(parents=True)
    (run_dir / "transcript.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n")
    if result:
        (run_dir / "result.json").write_text(json.dumps(result))
    if job:
        (run_dir / "job.json").write_text(json.dumps(job))


def test_collect_attributes_tokens_vision_and_outcome(tmp_path, monkeypatch):
    monkeypatch.setattr(costs, "HARNESS_DIR", tmp_path)
    _write(tmp_path / "runs" / "jobs" / "j1", [
        {"t": 100.0, "event": "start", "task": "test login"},
        {"t": 101.0, "event": "model", "step": 1, "prompt_tokens": 4000, "total_prompt_tokens": 4000,
         "generated_tokens": 50, "seconds": 2.0},
        {"t": 150.0, "event": "model", "step": 2, "prompt_tokens": 500, "total_prompt_tokens": 4550,
         "generated_tokens": 100, "seconds": 3.0},
        {"t": 151.0, "event": "finish", "step": 2},
    ], result={"final_text": "RESULT: PASS\nTESTS: x"}, job={"task": "x" * 400})
    (tmp_path / "runs" / "vlm_usage.jsonl").write_text("\n".join(json.dumps(r) for r in [
        {"t": 110.0, "gpu_seconds": 8.0, "cooldown_seconds": 0, "prompt_tokens": 9000, "completion_tokens": 40, "images": 1},
        {"t": 120.0, "gpu_seconds": 6.0, "cooldown_seconds": 5.0, "prompt_tokens": 8000, "completion_tokens": 30, "images": 1},
        {"t": 999.0, "gpu_seconds": 4.0, "prompt_tokens": 100, "completion_tokens": 1, "images": 1},  # outside any run
    ]) + "\n")

    report = costs.collect(watts=36.0, kwh_price=0.2, compare="claude-sonnet-5-5")
    (run,) = report.runs
    assert run.outcome == "PASS" and run.via_claude and run.steps == 2
    assert (run.coder_new, run.coder_prompt, run.coder_out) == (4500, 8550, 150)
    assert (run.vlm_requests, run.vlm_prompt, run.vlm_out, run.vlm_images) == (2, 17000, 70, 2)
    assert run.gpu_seconds == 19.0 and run.vlm_cooldown == 5.0
    assert report.unattributed_vlm == {"requests": 1, "seconds": 4.0}
    # Sonnet 5.5: new input 4500*$2 + cached 4050*$0.20 + out 150*$10 + vision 17000*$2 + 70*$10, per 1M
    expected = (4500 * 2 + 4050 * 0.2 + 150 * 10 + 17000 * 2 + 70 * 10) / 1e6
    assert abs(run.api_cost("claude-sonnet-5-5") - expected) < 1e-12
    assert abs(report.energy_kwh(run) - 19.0 * 36 / 3.6e6) < 1e-12

    page = costs.render(report)
    assert "Harness Costs" in page and "j1" in page and "✓ PASS" in page
    assert "1 vision requests" in page
