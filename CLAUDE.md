# testharness

A testing agent for Android apps (and code projects) that runs on local models and works through
MCP servers. Claude Code delegates to it through the `android-tester` subagent, so the long device
loop (screens, UI dumps, retries) costs no Claude tokens. See README.md for the full picture.

## Where things run
| | User's Mac (Apple silicon) | Cloud session (Linux) |
|---|---|---|
| Python | `~/airllm/.venv` (one level above this repo) | `.venv` made by `bash cloud/bootstrap.sh` |
| Local models | Qwen2.5-Coder-7B via mlx; Qwen3-VL vision server (`android/start_vlm.sh`) | none: mlx is macOS-only, so `llm` is None |
| Artemis (vision agent) | `~/artemis` (its own uv venv) | `vendor/artemis` via `bootstrap.sh --artemis` (symlinked to `~/artemis`); needs a vision endpoint in `ARTEMIS_VLM_URL` |
| AirLLM | `~/airllm/air_llm` (editable) | `vendor/airllm` via `bootstrap.sh --airllm` (CPU torch: imports and tiny models only) |
| Device | emulator-5554 or a phone (`android/session.sh start`) | emulator from `bash cloud/bootstrap.sh --device`; slow without /dev/kvm |
| bugscout | editable install from `~/Downloads/bugscout` | `vendor/bugscout` |

`vendor/` holds copies of bugscout, Artemis (fork coolsid2002/artemis plus the harness's
`extension_loader.py` and `adb.py` changes) and AirLLM (`air_llm` from coolsid2002/airllm), all
Apache-2.0 or the user's own. On the Mac the originals are still what runs; fixes made here in
`vendor/` must be copied back (say so in the PR).

Everything must keep working with no model: model-driven parts fall back to deterministic ones.

## Layout
- `testharness/agent.py`, `mcp_hub.py`, `backends/`, `config.py`: the local agent loop, MCP client hub, model backends.
  `backends/claude_cli.py` puts the Claude Code CLI in place of the local models (`--backend claude` for
  run/plan, `--llm claude` for explore/test-app, or TESTHARNESS_BACKEND / TESTHARNESS_LLM).
- `testharness/android/droid.py`: the ONE device library (locators by text/id/desc, network, lifecycle,
  services, Doze, dark mode, font scale, permissions, perf, layout checks). Generated tests,
  agent tools and Artemis extensions all use it. `android/conftest.py` gives tests a `device` fixture.
- `testharness/servers/`: MCP servers. `android.py` (device tools for the agent), `claude_bridge.py`
  (the `local-tester` server Claude calls: jobs, plans, approvals), `workspace.py`, `gemini_bridge.py`.
- `testharness/plans.py`: test plans (YAML). Cases go proposed -> approved (by a human) -> compiled to
  pytest by `build()`. A case's last step must be a check (`CHECK_PREFIXES`).
- `testharness/explore/`: autonomous exploration on top of bugscout. `run.py` stages (prepare, learn,
  environment, performance, wrap_up), `scenarios.py` (process death, rotation, offline, dark mode,
  large font, permissions denied), `oracles.py` (layout + spec forbidden text, patched into bugscout's
  explorer and judge), `perf.py`, `coverage.py` (+ manual_checklist.md), `spec.py` (app spec YAML),
  `plan_export.py` (map/bugs -> proposed cases), `policy.py` (hybrid action picker), `llm.py`.
- `testharness/tester/`: the virtual manual tester. `charters.py` (what to test, from the map and the
  model), `session.py` (runs a charter as recorded ops, checks results by code, replays failures to
  confirm them, turns sessions into regression/repro cases), `artemis.py` (Artemis carries out feature
  tests through its CLI; its recorded steps are replayed without a model), `loop.py` (`test_app`: the
  whole run and tester_report.md), `notebook.py` (memory across runs).
- `testharness/cli.py`: `testharness` command (run, plan, cases, approve, build, ci, explore, test-app, monitor, dashboard).
- `android/`: config (`android.toml`), prompts, Artemis extensions, vision server, demo app
  (`demo_app/build.sh --install`, package `com.testharness.demo`).
- `.claude/agents/android-tester.md` + `.mcp.json`: the Claude Code subagent and its `local-tester` server.
- `cloud/`: cloud environment setup (`environment-setup.sh` for the environment form, `bootstrap.sh`
  per session, `mcp-local-tester.sh` launcher). See `cloud/README.md`.

## Commands
```bash
.venv/bin/python -m pytest -q                       # unit tests (fakes only, no device)
.venv/bin/testharness -c android/android.toml explore com.testharness.demo --steps 40 --scenarios process_death,rotation
.venv/bin/testharness -c android/android.toml -w android/tests_out test-app com.testharness.demo --minutes 15 --plan demo_tester
.venv/bin/testharness -w android/tests_out cases <plan>     # review proposed cases
.venv/bin/testharness -w android/tests_out build <plan>     # compile approved cases and run them
```

## Rules
- Only the human approves test cases. Never call `approve_cases`, `testharness approve` or edit a
  plan's status on their behalf; propose, then stop and show the cases.
- Keep Claude's cost low: the `android-tester` subagent stays on Haiku with only `local-tester` MCP
  tools (no file reading). Tool results to Claude are short: counts, one-line summaries and file
  paths, never report.html/graph.json contents.
- Tests are deterministic: locate elements by text/id/desc, never raw coordinates (coordinates only as
  a recorded fallback). Assert only on stable text (no digits: times and counts change).
- Nothing is a bug until it reproduces (bugscout's twice rule); model-only judgments are "suspect".
- Never fake device results. If the device stage can't run, say so.
- No secrets in the repo or in tool output. Test credentials come from `--creds` / the app spec and
  must be disposable accounts.
- Code style: concise, docstrings that explain why, match the surrounding code, no new dependencies
  without a reason. Keep the Mac cool: no busy polling, small model calls.
