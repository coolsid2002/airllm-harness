# bugscout

An autonomous bug hunter for Android apps. Give it an APK. It explores the app on an
emulator by itself, decides what counts as a bug, reproduces every bug a second time from
a clean install, and writes a report with the shortest steps to reproduce.

No test scripts, no selectors, no human in the loop.

## Try it in 10 seconds (no emulator needed)

```bash
pip install -e ".[dev]"
bugscout demo --out demo_out
open demo_out/report.html        # xdg-open on Linux, start on Windows
```

The demo runs the full pipeline against a simulated phone running a small app with bugs
planted in it. You should see 6 confirmed bugs, 1 flaky crash correctly left unconfirmed,
and "Delete account" listed under "Not tested, for safety".

## Run it on a real app

1. Install Android Studio (or just platform-tools plus an emulator image). Create a
   virtual device (Pixel, API 34, "Google APIs" image) and start it.
2. Check `adb devices` shows it.
3. Run:

```bash
bugscout run path/to/app.apk --steps 200 --out run1
# already installed? skip the APK:
bugscout run --package com.example.app
```

Only test apps you have permission to test. Open-source apps from F-Droid are good
practice targets.

### With an LLM driving

The default explorer is a free heuristic. The LLM explorer is better at forms and at
choosing what a user would plausibly do. A cheap model picks actions on every step; the
strong model is only used to review screenshots.

```bash
pip install -e ".[llm]"
export ANTHROPIC_API_KEY=...
bugscout run app.apk --policy llm                   # LLM chooses actions
bugscout run app.apk --policy llm --visual-oracle   # plus AI review of every new screen
```

Models are set in `bugscout/config.py` (or `BUGSCOUT_CHEAP_MODEL` / `BUGSCOUT_STRONG_MODEL`).
The report shows token usage. Put your prices in `Config.prices_per_mtok` to see cost per run.
All provider code lives in `bugscout/llm.py`; swap that one class to use another provider.

### Getting past a login

```bash
cp creds.example.json creds.json   # use a disposable test account
bugscout run app.apk --creds creds.json
```

## How it works

```
APK ─> Explorer ──────────────> Oracles ─────────> Judge ─────────────> Report
       look, pick an untried    crash, ANR,        reset the app,       confirmed bugs,
       action, act, repeat;     blank screen,      replay the shortest  repro filmstrip,
       builds a screen graph    leaked text,       known path, keep     video, coverage
                                accessibility,     only what happens
                                (AI visual)        twice
```

- `ui.py` turns a UI dump into elements with stable keys, and hashes each screen's
  structure with dynamic content removed, so a feed of 500 articles is one screen.
- `explorer.py` tries every control once per screen, gives each list a small tap budget,
  and uses the graph to walk back to screens with untried controls.
- `oracles.py` holds the rules. The bar is precision: each rule is something a developer
  would agree is broken.
- `judge.py` is the reason the report can be trusted. Nothing is called a bug until it
  reproduces from a fresh install. It tries the shortest path in the graph first, so
  "typed a name, typed an email, tapped Save" becomes "Profile > Save" if the typing
  turns out not to matter.
- `session.py` is shared by explorer and judge so permission prompts, stray apps and the
  keyboard are handled identically in both. That is what makes replay meaningful.
- `device.py` is a thin wrapper over plain `adb` behind a `Device` protocol. Swap in
  uiautomator2, DroidRun's portal or a cloud device API without touching anything else.

## Safety

Nobody is watching this agent, so by default it will not tap anything that looks like
buy, pay, subscribe, delete, send, post, share or call. Those controls are listed in the
report under "Not tested, for safety". Pass `--sandbox` when the account is disposable.
Log out is allowed but done last.

## Measure it: the benchmark

This is how you know whether a change made the agent better. Take open-source apps,
plant bugs in them, and list the bugs in a file like `bench.example.json`:

```bash
bugscout bench bench.json --steps 200 --out bench_out
```

You get recall against the planted bugs, plus every unexpected finding to review by hand
(each is either a real bug you did not plant, or a false alarm to fix in `oracles.py`).
Track two numbers from day one: recall on planted bugs, and the share of reported bugs
that a developer agrees are real.

## Outputs

| File | What it is |
|---|---|
| `report.html` | Self-contained report you can email |
| `findings.json` | Same data for machines, including replayable actions |
| `graph.json` | The app map: screens, edges, untried counts |
| `videos/F01.mp4` | Screen recording of each reproduction (best effort) |
| `shots/` | Every screenshot taken |

## What it cannot do yet (be honest with customers too)

- It has been exercised end to end against the simulated device and against canned adb
  output, not yet against a real emulator. Expect to tune timings (`settle_s`) and fix
  small dump quirks on first contact.
- It drives apps through the accessibility tree. Games, maps, and Flutter or WebView
  screens that expose no nodes can be looked at but not driven. Vision-based tapping is
  the next big piece.
- It finds crashes, freezes, blank screens, leaked placeholder text and accessibility
  problems. It does not know your business rules, so a wrong cart total is invisible
  unless the visual oracle happens to catch it.
- `pm clear` resets the app, not your server. Bugs that depend on server state may not
  reproduce, and will land in "Seen once, not confirmed".
- Typing is ASCII only (`adb input text`). No OTP, captcha, biometric or payment flows.
- No long-press, pinch, rotation or deep links yet.

## Roadmap

1. Run it on 10 real open-source apps and fix what breaks. Build the benchmark.
2. Regression mode: save every confirmed path and every explored flow, replay them on
   each new build, call the LLM only when replay breaks. This is the subscription hook.
3. Vision fallback: when the tree is empty, let the model tap by coordinates.
4. Blockers: test inbox for OTP links, deep links to skip onboarding.
5. Product shell: upload page, job queue, a pool of emulators, Slack and Jira output.

## Tests

```bash
pytest -q
```
