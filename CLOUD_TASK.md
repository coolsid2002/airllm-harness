# Cloud task: finish the virtual manual tester

Read CLAUDE.md first (project context, layout, rules). Environment setup is in cloud/README.md.

Create a branch `virtual-tester`; when done, push it and open a PR into main. End commit messages
with "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>" and the PR body with
"🤖 Generated with [Claude Code](https://claude.com/claude-code)".

## Setup
Run `bash cloud/bootstrap.sh` (venv + `pip install -e vendor/bugscout -e ".[dev]"`; `--all` also sets up
vendor/artemis, vendor/airllm and the emulator), then
`.venv/bin/python -m pytest -q`; 30 tests should pass first. There are no local models on Linux
(mlx is macOS-only), so the model may be None everywhere: every feature must degrade to its
deterministic part. All new unit tests use fakes, never a device.

## Device stage (after the unit tests pass)
The environment setup script installs the Android SDK. Run `bash cloud/bootstrap.sh --all`
(creates and boots an emulator; without /dev/kvm it can take 10-25 min, so run it in the
background while you write code). If it prints "device ready":
1. `export ANDROID_SERIAL=emulator-5554`; build and install the demo app:
   `bash android/demo_app/build.sh --install`.
2. Smoke-test the existing pipeline: `.venv/bin/testharness -c android/android.toml explore
   com.testharness.demo --steps 40 --scenarios process_death,rotation,offline,dark_mode --no-perf`.
3. Run the new loop: `.venv/bin/testharness -c android/android.toml test-app com.testharness.demo
   --minutes 15 --no-feature-charters --plan demo_tester`, then fix what breaks.
4. Report what the run found (summary.json, tester_report.md, manual_checklist.md) in the PR.
The emulator is slow without KVM: keep step counts small and expect timing-related flakiness.
If boot fails or times out, skip this stage and say so in the PR; do not fake device results.
The Artemis accessibility helper is not installed here, so screen reads use uiautomator (slower).

## Goal
Finish the "virtual manual tester": an agentic loop where a local model plus deterministic tools work
like a manual QA tester on any Android app. Already in the repo:
- `testharness/explore/run.py`: stages `prepare(opts)->RunContext`, `learn(ctx)` (bugscout Explorer maps
  the app, Judge confirms findings by replay), `environment(ctx)` (process death / rotation / offline /
  dark mode / large font / permissions denied), `performance(ctx)`, `wrap_up(ctx)` (report,
  coverage.json, manual_checklist.md, summary.json, plan export; adds `ctx.extra_cases` as
  (title, steps, expected, tags) and merges `ctx.extra_summary`). `explore()` chains them inside
  `oracles.installed(spec)`.
- `testharness/tester/charters.py` (done): `Charter`; deterministic techniques input_partitions /
  persistence / double_submit / toggle_state / back_navigation from `graph.candidates`;
  `from_model(graph, llm)` feature charters (goal + expect); `prioritise(charters, graph, notebook)`.
- `testharness/tester/notebook.py` (done): per-package memory across runs (`Notebook.load`, `record`).
- Key APIs: bugscout `Session` (reset, observe()->Observation(.screen), perform(action, screen)->bool,
  poll_events() for crash/ANR, ensure_in_app()); `Action` (kind tap|type|scroll|back, key
  "Class|rid|label", text, describe()); `ScreenGraph` (screens, candidates, shortest_path(sig));
  `Screen` (activity, title, elements with text/desc/checked/editable, find(key, ordinal, group, row));
  `ctx.check(screen, cfg, density, seen)` combined oracle -> RawFindings;
  `ctx.llm.call_tool(model, system, text, tool_schema, max_tokens)->dict` (local model, may be None);
  `explore/plan_export.py` `action_steps(a)`, `fresh_start(pkg)`, `_stable(text)`;
  `plans.Plan.add_case` requires the last step to be a check (`CHECK_PREFIXES`); device step API in
  `testharness/android/droid.py` (tap, type_text, wait_for, wait_gone, find(...).checked, force_stop,
  launch, press).

## To build
1. `testharness/tester/session.py`: `SessionRunner(ctx, known_signatures)` executes a Charter from
   `session.reset()` + walking `charter.path`, then:
   - input_partitions: type each value into its field (`dataclasses.replace(action, text=...)`), tap
     submit if present else press enter. Oracles: no crash/ANR (poll_events), still in app, no NEW
     screen-oracle finding (signature not in known_signatures). For the "valid" partition also a
     no-feedback check: screen unchanged after submit (same signature and texts) -> low severity.
   - persistence: fill with the unique token, submit; if the token becomes visible, restart
     (force-stop + launch), walk to the screen where it was seen (graph signature if known, else
     scroll the entry screen up to 3 times) and expect the token -> "data lost after restart" (high).
     If the token never appears, the charter is "blocked", not failed.
   - double_submit: fill, tap submit twice quickly; more than one element with the token ->
     "duplicate submission" (medium).
   - toggle_state: flip, press back, walk the path again, checked state must stick; then restart
     and check again (medium).
   - back_navigation: press back, expect the previous screen on the path (reuse
     `explore.scenarios.same_screen`) and still in the app (low).
   - feature (model-driven, max ~12 steps): each step sends the model goal, expect, a compact screen
     (numbered actions + visible texts, capped) and recent history; it returns
     `{"action": n, "text": opt, "expect_visible": [...], "expect_gone": [...]}` or
     `{"done": true, "verdict": "pass|fail", "reason": ...}`. Check stated expectations
     deterministically after each action. A model/expectation failure is "suspect" (needs human
     review), never a confirmed bug, unless a deterministic oracle also fired. A bad model answer ends
     the session as blocked.
   - Every session records steps, emitted as pytest step strings for a regression case (action_steps
     after perform, force_stop/launch for restarts, `device.wait_for(text=...)` / `wait_gone` /
     `assert device.find(...).checked is True` checks; stable digit-free texts only).
   - A failure is confirmed only if a replay of the recorded ops from a clean reset reproduces the
     same rule (bugscout's twice rule). Confirmed failures -> `bugscout.explorer.Finding(status=
     "confirmed", kind="tester", rule=f"tester:{rule}", ...)` plus a repro case (tags ["bug", technique]);
     passing sessions with at least one check -> regression cases (tags ["tester", technique]).
2. `testharness/tester/loop.py`: `test_app(opts, say)` = prepare (use_model if feature charters are on)
   -> installed(spec) -> learn -> charters (deterministic + from_model) -> prioritise with the notebook
   -> run sessions within a time/charter budget -> confirm -> environment -> performance ->
   notebook.record -> ctx.extra_cases / extra_summary -> wrap_up. Write `tester_report.md` (session
   sheet: charter, technique, result, notes; new / still open / not reproduced bugs).
3. CLI `testharness test-app <package>` with `--minutes`, `--max-charters`, `--no-feature-charters`,
   `--plan`, `--spec`, `--policy`, `--steps`, `--serial`, `--sandbox` (mirror `explore`). With
   `--run-dir`, write `result.json` {finished, steps, final_text} (what `servers/claude_bridge.py`
   status() expects). Add bridge tool `android_manual_test(app_package, minutes, plan)` starting it as
   a job (same busy check as android_plan).
4. `tests/test_tester.py` with fake Session/graph/screens (see fakes in `tests/test_explore.py`):
   charter generation, each technique's pass and fail path, replay confirmation (a flaky failure is
   not confirmed), model-answer parsing and fallback, notebook new/still-open/not-reproduced, CLI arg
   parsing. Full suite must pass.

5. Keep the Claude side cheap. `.claude/agents/android-tester.md` is the Claude Code subagent that
   drives these tools (also installed on the user's Mac as `~/.claude/agents/android-tester.md`). It
   runs on Haiku and its `tools:` list holds only `local-tester` MCP tools, so it can't read files:
   keep both exactly that way. Claude's cost for a whole-app run should be the start call, a few
   status polls and one short report. Today a finished plan job returns the full plan with every step
   (a 36-case plan is ~24k chars / ~6k tokens), and the agent relays it verbatim into the main
   conversation.
   - In `servers/claude_bridge.py`, finished-job `status()` returns a compact plan: counts by status
     and tag, plus one line per case (`id | status | title | tags`), no steps. Add a `Plan` method for
     this (e.g. `render_compact()`) next to `render()`.
   - `review_plan(name, case_id="")`: without `case_id` returns the compact view; with it, the full
     steps of that one case.
   - The new `android_manual_test` job's finished status returns a short report only: confirmed bugs
     (severity + one-line title), suspect count, sessions pass/fail/blocked, coverage %, proposed case
     count, and paths of report.html / tester_report.md / manual_checklist.md / the plan. Never file
     contents or graph data.
   - Cap every bridge tool result (e.g. 4,000 chars, truncated with a note naming the full file).
   - Update `.claude/agents/android-tester.md`: add `mcp__local-tester__android_manual_test` to
     `tools:`, describe the whole-app flow (start once; poll with `wait_seconds=540` and no other
     calls in between; reply with the short report) and relay the compact plan instead of the full
     text ("ask me to show any case's steps"). Keep `model: haiku` and no file-reading tools.
   - Tests: a synthetic 36-case plan's compact render stays under ~3,000 chars (`android/tests_out`
     is gitignored, so build the plan in the test), `review_plan` with and without `case_id`, the
     result cap, and the agent file's frontmatter has `model: haiku` and only `mcp__local-tester__*`
     tools.
   - In the PR description, tell the user to copy the updated agent file to
     `~/.claude/agents/android-tester.md` on the Mac.
   - If the device stage ran, also try the real Claude path once: ask the `android-tester` subagent to
     run `android_manual_test` on `com.testharness.demo` and note in the PR how long the reply was.

Constraints: match existing code style (concise docstrings explaining why, no new dependencies).
Never approve plan cases (only a human does). Keep model calls small (the local 7B model is slow).
Finish with: files changed, the pytest summary line, the PR URL, whether the device stage ran
(and its results), and anything not finished or verified.
