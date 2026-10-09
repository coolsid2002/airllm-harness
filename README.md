# testharness

A testing agent that runs on a local model and works through MCP servers. It reads code or drives
an Android device, writes test scripts, runs them, and reports back. Claude Code can call it as a
subagent, so the heavy loop (screens, UI dumps, retries) costs no Claude tokens.

```
Claude Code ──(android-tester subagent, Haiku)── local-tester MCP (claude_bridge)
                                                    │  one job = one local agent run
                                                    ▼
                         testharness agent: Qwen2.5-Coder-7B via mlx (or AirLLM)
                           │ MCP                        │ MCP                      │ MCP
                           ▼                            ▼                          ▼
                     android helper (main path)   Artemis (fallback)         workspace
                     deterministic device tools:  vision agent with a        write/read files,
                     tap/wait by text or id,      local Qwen3-VL server,     run pytest
                     network, lifecycle, services + the same tools as
                     records every action         extensions
```

Everything that touches the device goes through one library, `testharness/android/droid.py`:
the generated pytest scripts, the agent's tools and Artemis' extension tools all use it.

## Setup (already done on this Mac)

```bash
cd ~/airllm
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -e ./air_llm -e ./harness mlx psutil pytest
uv venv --python 3.12 .venv-vlm && uv pip install --python .venv-vlm/bin/python mlx-vlm   # vision server, kept separate
(cd ~/artemis && uv sync)                                                                 # Artemis
.venv/bin/python harness/android/make_artemis_config.py                                   # Artemis -> local models only
claude mcp add --scope user local-tester -- ~/airllm/.venv/bin/python -m testharness.servers.claude_bridge
# subagent definition: ~/.claude/agents/android-tester.md
```

## Android testing

Start and stop everything with one script (it keeps the Mac as cool and quiet as it can):

```bash
harness/android/session.sh start    # phone if plugged in, else headless emulator (2 cores) + quiet vision server
harness/android/session.sh status   # what is running, CPU and memory
harness/android/session.sh stop     # stops runs, stuck Artemis workers, vision server and emulator
```

### Heat and fan noise

Local models make the GPU work hard; these settings trade some speed for a cooler, quieter Mac:

| Setting | Effect | Change with |
| --- | --- | --- |
| GPU duty cycle 60% | after each vision request the GPU idles 2/3 as long as it worked | `VLM_DUTY=0.5` (cooler) … `1` (off) |
| Screenshots capped at 1 MP | ~60% fewer image tokens per step; taps stay accurate | `VLM_MAX_PIXELS=700000` |
| One vision request at a time | no stacked bursts of GPU load | — |
| Headless emulator, 2 cores, no animations | removes screen rendering and most idle CPU | `EMU_CORES=…`, or plug in a real phone (best) |
| Low Power Mode (macOS) | biggest single reduction in heat and fan noise | `sudo pmset -a lowpowermode 1` |

Always finish with `session.sh stop`; closing the terminal does not stop background servers.

**From Claude Code:** ask for it in plain language, e.g. *"Use the android-tester agent to test
that the Settings app can open Network & internet and shows Internet"*. The subagent starts a job,
waits, and returns:

```
RESULT: PASS
TESTS: tests/test_settings.py (2 tests) - run: pytest tests/test_settings.py
FINDINGS: none
```

Re-running generated tests later uses `run_saved_tests` and no model at all.

To test a whole app like a manual tester would, ask for *"a manual test of com.example.app"*: the
bridge's `android_manual_test` runs `testharness test-app` (map the app, test sessions, replay of
every failure, environment and performance passes) and returns only a short summary.

**How the manual tester uses Artemis.** The local coder model proposes feature tests ("add an item
called Milk; it shows in the list", with the exact texts to expect). For each one the tester walks to
the screen, hands the goal to Artemis Flash (`--artemis-profile pro` for plans and verified
checkpoints), then re-runs what Artemis did *without any model*: each recorded tap or text entry is
found again by resource id, then text, then Artemis' coordinates, and the expected texts are checked
by code. A pass becomes a model-free regression case; a crash or new screen problem is confirmed by
a second replay; anything only a model said (Artemis' own verdict, an expected text missing) is
"suspect". Without Artemis (`--no-artemis`, no venv, or no vision server on port 8090) the local
model drives feature tests step by step instead. Everything else in a manual test is deterministic.

**Claude instead of the local models.** Everything that uses a model can run on the Claude Code
CLI (`claude`, logged in with your subscription or API key) instead:

```bash
testharness -c android/android.toml run "Test login on com.example.app" --backend claude [--model haiku]
testharness -c android/android.toml plan demo "process death, offline" --app com.example.app --backend claude
testharness -c android/android.toml test-app com.example.app --llm claude      # tester's model calls
export TESTHARNESS_BACKEND=claude TESTHARNESS_LLM=claude                       # default for everything,
                                                                               # incl. the bridge's jobs
```

- `run` / `plan` hand the whole task to `claude -p`, connected to the same MCP servers (android,
  workspace, artemis) and nothing else: no built-in tools, only those servers' tools, the same system
  prompt, a spend cap (`[model] claude_model`, `max_budget_usd` in the `.toml`). The rules the
  harness enforces for the small model (Artemis' tap rules, call limits) go into Claude's prompt.
  The run stops as BLOCKED if a server does not connect, rather than letting Claude pretend.
- `--llm claude` answers the tester's and explorer's small calls (feature ideas, next action, the
  visual oracle with screenshots) with `claude -p --json-schema` on Haiku (`TESTHARNESS_CLAUDE_MODEL`).
- No local model is needed: the vision-server preflight only drops Artemis, and Claude drives the
  device with the direct tools. Artemis itself still needs a vision endpoint (`ARTEMIS_VLM_URL`).
- Cost lands in `result.json` (`cost_usd`) and `summary.json` (`llm_cost_usd`); the cost dashboard
  still only charts local-model runs.

**Keeping Claude's tokens low.** Claude pays for every tool result it reads, and for every result
still in its context on later turns. The bridge therefore:

- waits up to 9 minutes in each start or status call, so a long run needs only a few polls;
- returns a finished plan as one line per case (`id | status | title | tags`), no steps: a 36-case
  plan is under 3,000 characters instead of ~24,000. `review_plan(name, case_id)` shows one case's
  steps, and `testharness cases <plan>` shows everything in the terminal;
- returns a manual test as a short report: bug count and one line per bug, suspect count, sessions,
  coverage, proposed case count and file paths, never file contents;
- returns only failures and the totals line from pytest, the last 12 log lines when a job crashes,
  and caps every result at 4,000 characters (naming the file that has the rest).

The `android-tester` subagent (`.claude/agents/android-tester.md`) runs on Haiku with only these tools,
so it cannot read report files into Claude's context. Copy it to `~/.claude/agents/` on the Mac.

**From the terminal:**

```bash
cd ~/airllm/harness
../.venv/bin/testharness -c android/android.toml -w ~/myapp/ui-tests run "Test login on com.example.app with demo/demo123"
```

`-w` decides where tests are written (default `android/tests_out/`). Each test folder gets
`droid.py` (the device library) and `conftest.py`, so the tests run anywhere with
`ANDROID_SERIAL=emulator-5554 pytest`. Watch CPU, GPU and memory live with `testharness monitor`.

### Test plans: the agent proposes, you approve, scripts are generated

```bash
cd ~/airllm/harness; T="../.venv/bin/testharness -c android/android.toml -w android/tests_out"
$T plan demo_app "Load data offline then online; Count survives process death; force stop resets Count; \
   foreground service keeps running in the background" --app com.testharness.demo   # 1. agent proposes cases
$T cases demo_app                           # 2. review: every case, its steps and expected result
$T approve demo_app --case TC1 --case TC3   #    approve (or --all, or --reject), or edit status: in the YAML
$T build demo_app                           # 3. approved cases -> tests/test_demo_app.py, run with pytest
```

- Each proposed case was performed and verified on the device when it was proposed (its steps are
  the recorded actions), and a case without a check (`wait_for`, `wait_for_service`,
  `wait_for_process`) is refused.
- The plan is `android/tests_out/plans/<name>.yaml`: readable and editable.
- `build` uses no model: it compiles approved cases into pytest, and every test resets the network,
  Doze and background restrictions afterwards.
- From Claude Code the subagent runs `android_plan` and returns the cases; only you approve them
  (`approve_cases` is not available to the subagent), then `build_plan` builds and runs them.

### Scenarios the tools cover

| Area | Agent tool (recorded) | In scripts (`device.`) |
| --- | --- | --- |
| Internet off / on | `set_network(online)` | `set_airplane_mode(...)`, `wait_offline()`, `wait_online()` |
| Web search | `search_web(query)` | `search_web(query)` (fresh load every time, never cached) |
| Force stop | `force_stop_app(pkg)` | `force_stop(pkg)` |
| Process death | `kill_app_in_background(pkg)` + `bring_to_foreground(pkg)` | `send_to_background()`, `kill_in_background(pkg)`, `wait_process(pkg, running=False)` |
| Crash | `crash_app(pkg)` | `crash(pkg)` |
| Foreground / background services | `wait_for_service(pkg, name, foreground, running)`, `app_state(pkg)` | `services(pkg)`, `wait_service(...)` |
| Background limits | `make_app_idle(pkg)` | `make_idle(pkg)` |
| Doze, battery restriction | `set_doze(on)`, `set_background_restricted(pkg, on)` | `set_doze(...)`, `set_background_restricted(...)` |

Screens are read through the Artemis accessibility helper (~0.05 s per read, works on animated
screens), falling back to `uiautomator dump` (~2 s) when it is missing. Set `DROID_USE_HELPER=0` to
force uiautomator.

### Demo app

`android/demo_app/` is a small app with known behaviour to try every scenario on: a counter that
must survive process death, "Load data" that needs the internet, a foreground service with a
notification and a background service. `android/demo_app/build.sh --install` builds it without
Gradle and installs it (package `com.testharness.demo`).

### Artemis extensions

`ARTEMIS_EXTENSIONS` (set in `android/android.toml`) points Artemis at `android/artemis_extensions.py`,
which gives Artemis' own agents 8 more tools: `set_internet_connection`, `force_stop_app`,
`kill_app_in_background`, `bring_app_to_foreground`, `check_app_services`, `apply_background_limits`,
`set_device_doze`, `open_url_directly`. The hook in Artemis is `artemis/mcp/extension_loader.py` plus
a few lines in `artemis/mcp/actuators/adb.py`; without the variable Artemis behaves exactly as before.

## Python / generic testing with your company MCP

`harness.toml` is the generic setup. Add your server there (HTTP, SSE, or a local command; tokens
come from env vars), check it, then run:

```bash
../.venv/bin/testharness tools                          # what every server exposes
../.venv/bin/testharness call company__some_tool '{"x": 1}'
../.venv/bin/testharness -w path/to/project run "Write tests for ..."
```

The same `[servers.company]` block can be added to `android/android.toml` to give the Android
agent your company tools too.

## Models

| Role | Default | Change it in |
| --- | --- | --- |
| Test agent (writes and fixes scripts) | `mlx-community/Qwen2.5-Coder-7B-Instruct-4bit` via mlx | `[model]` in the `.toml`; `backend = "airllm"` streams layers from disk (Llama-architecture models only on macOS, minutes per step) |
| Artemis (looks at the screen and acts) | `mlx-community/Qwen3-VL-8B-Instruct-4bit` via mlx-vlm (`android/vlm_server.py`) | `ARTEMIS_VLM_MODEL=… android/session.sh start` |

Local models are far weaker than Gemini at multi-step phone tasks, so give Artemis concrete,
short goals. To go back to Gemini for Artemis, remove `ARTEMIS_ARTEMIS_JSONC` from
`android/android.toml` and put `GEMINI_API_KEY` in `~/artemis/.env`.

## Costs dashboard

```bash
../.venv/bin/testharness dashboard          # writes runs/dashboard.html and opens it
../.venv/bin/testharness dashboard --watts 30 --kwh-price 0.22 --compare claude-opus-5-5
```

It is also refreshed after every `run`. Per run: steps, result, coder and vision tokens, images,
GPU time and cooldown, estimated energy, and what the same tokens would cost on the Claude API
(Haiku 4.5, Sonnet 5.5, Opus 5.5 list prices), plus how many tokens Claude itself spent on
delegated runs. Energy uses an assumed wattage; measure yours with
`sudo powermetrics --samplers cpu_power,gpu_power -i 1000` and pass `--watts`.

## Debugging

- Each run writes `runs/<time>/transcript.jsonl` (every model output and tool call) and
  `servers.log` (MCP server stderr). Claude jobs live in `runs/jobs/<job_id>/`.
- `testharness -c android/android.toml call artemis__mobile_diagnose '{}'` checks Artemis, the
  device and the model config.
- Vision server log: `runs/vlm.log`.
- Harness tests: `../.venv/bin/python -m pytest` (no model needed).
