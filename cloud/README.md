# Cloud environment

## 1. Create the environment (claude.ai/code > Add cloud environment)
- **Name:** `android-harness`
- **Network access:** Full (the setup downloads the Android SDK from dl.google.com; Trusted may block it)
- **API credentials:** none
- **Setup script:** paste the whole of `cloud/environment-setup.sh` (JDK 17, Android SDK command-line
  tools, platform-tools, emulator, build-tools 34, android-34 platform, debug keystore)
- **Environment variables:**
  ```
  ANDROID_HOME=/opt/android-sdk
  ANDROID_SDK_ROOT=/opt/android-sdk
  JAVA_HOME=/usr/lib/jvm/java-17-openjdk-amd64
  ANDROID_SERIAL=emulator-5554
  ```
  Optional, only if you have a hosted OpenAI-compatible vision model for Artemis (add its key under
  API credentials, not here):
  ```
  ARTEMIS_VLM_URL=https://<your-endpoint>/v1
  ARTEMIS_VLM_MODEL=<model id>
  ```

## 2. Start a session on `coolsid2002/airllm-harness` with that environment
The GitHub app needs access to this private repo. Paste:
```
Read CLAUDE.md and CLOUD_TASK.md, then complete everything CLOUD_TASK.md describes, including
the Device stage: start `bash cloud/bootstrap.sh --all` in the background early, build the
code and unit tests while the emulator boots, then run the device checks.
```

## 3. What the session gets
- `CLAUDE.md`: project context and rules (loaded automatically).
- `.claude/agents/android-tester.md` + `.mcp.json`: the same subagent and `local-tester` MCP server as
  on the Mac (launched by `cloud/mcp-local-tester.sh` with the repo's `.venv`). Jobs that need the
  local models (`android_test`, `android_plan`) can't run in the cloud; `build_plan`,
  `run_saved_tests`, `review_plan` and the new `android_manual_test` (heuristic, no model) can.
- `vendor/`: bugscout, Artemis and AirLLM, so the whole system is in one repo.
- `bash cloud/bootstrap.sh [--artemis] [--airllm] [--device] [--all]`: harness venv; Artemis (uv,
  Python 3.12, `~/artemis` symlink, `android/artemis.local.json`); AirLLM (CPU torch); system image,
  AVD, headless boot, animations off, Artemis helper APK installed.

## Limits
- No /dev/kvm in most cloud VMs: the emulator runs in software, boots in 10-25 min, ~10x slower.
- ATD system image (`aosp_atd`): headless CI image without Chrome, Clock or Play; test the demo app
  or an APK you install. Override with `IMAGE="system-images;android-34;google_apis;x86_64"`.
- No GPU, so no local models: the coder model (mlx) and the vision server (mlx-vlm) are Mac-only.
  Use Claude instead: `--backend claude` (run/plan) and `--llm claude` (explore/test-app), or set
  `TESTHARNESS_BACKEND=claude` and `TESTHARNESS_LLM=claude` in the environment variables.
  Artemis installs and its MCP server starts, but its tasks need `ARTEMIS_VLM_URL` pointing at a
  hosted vision model. AirLLM installs on CPU torch, which is far too slow for real models.
  Everything deterministic works: droid.py tools, explore (heuristic), test-app, plans, build, ci.
