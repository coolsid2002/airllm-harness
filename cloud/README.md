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

## 2. Start a session on `coolsid2002/airllm-harness` with that environment
The GitHub app needs access to this private repo. Paste:
```
Read CLAUDE.md and CLOUD_TASK.md, then complete everything CLOUD_TASK.md describes, including
the Device stage: start `bash cloud/bootstrap.sh --device` in the background early, build the
code and unit tests while the emulator boots, then run the device checks.
```

## 3. What the session gets
- `CLAUDE.md`: project context and rules (loaded automatically).
- `.claude/agents/android-tester.md` + `.mcp.json`: the same subagent and `local-tester` MCP server as
  on the Mac (launched by `cloud/mcp-local-tester.sh` with the repo's `.venv`). Jobs that need the
  local models (`android_test`, `android_plan`) can't run in the cloud; `build_plan`,
  `run_saved_tests`, `review_plan` and the new `android_manual_test` (heuristic, no model) can.
- `bash cloud/bootstrap.sh` (venv and test deps) and `bash cloud/bootstrap.sh --device` (system image,
  AVD, headless boot, animations off).

## Limits
- No /dev/kvm in most cloud VMs: the emulator runs in software, boots in 10-25 min, ~10x slower.
- ATD system image (`aosp_atd`): headless CI image without Chrome, Clock or Play; test the demo app
  or an APK you install. Override with `IMAGE="system-images;android-34;google_apis;x86_64"`.
- No local models and no Artemis: the vision agent, model-picked actions and feature charters are
  Mac-only.
