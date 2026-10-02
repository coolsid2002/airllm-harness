"""Android helper MCP server for the local agent: cheap screen reads and blocking waits on Artemis.

- ui_elements: the current screen as one short line per element (a fraction of the tokens of
  raw XML or a screenshot), straight from adb, no model involved.
- wait_for_task: blocks until an Artemis task finishes, so the local model makes one call instead
  of polling mobile_manage_task every few seconds.

On start it copies droid.py + conftest.py into the test workspace so generated tests can run.
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import re
import shutil
import time
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from ..android.droid import Device

TEMPLATES = Path(__file__).resolve().parent.parent / "android"
TERMINAL = {"completed", "failed", "cancelled", "error", "stopped"}
STALL_REPEATS = 4  # identical consecutive actions before wait_for_task reports the task as stuck
_ACTION = re.compile(r"Executing Flash tool: (.+)")


def repeated_action(stdout_log: Path) -> tuple[str, int]:
    """The latest action in an Artemis Flash log and how many times in a row it was issued."""
    try:
        actions = _ACTION.findall(stdout_log.read_text(errors="replace"))
    except OSError:
        return "", 0
    if not actions:
        return "", 0
    last, count = actions[-1].strip(), 0
    for a in reversed(actions):
        if a.strip() != last:
            break
        count += 1
    return last, count
# Fields of Artemis' status.json worth handing to a model; the rest is bookkeeping.
STATUS_FIELDS = ("trace_id", "status", "device_serial", "task_desc", "elapsed_seconds", "result",
                 "final_answer", "answer", "message", "error", "test_summary", "summary")


def _anticipated(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (OSError, ValueError, RuntimeError, AssertionError) as e:
            raise ToolError(str(e)) from e
    return wrapper


def install_test_support(workspace: Path) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    for name in ("droid.py", "conftest.py"):
        src, dst = TEMPLATES / name, workspace / name
        if not dst.exists() or dst.read_bytes() != src.read_bytes():
            shutil.copyfile(src, dst)


def _pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


MAX_SCREEN_LINES = 60


def _locator(text: str, id: str, desc: str, contains: bool) -> dict:
    loc = {k: v for k, v in (("text", text), ("id", id), ("desc", desc)) if v}
    if not loc:
        raise ValueError("give at least one of text, id or desc (copy it from the screen list)")
    if contains:
        loc["contains"] = True
    return loc


def _code(call: str, **kwargs) -> str:
    args = ", ".join(f"{k}={v!r}" for k, v in kwargs.items())
    return f"device.{call}({args})"


def screen(device: Device) -> str:
    elements = [e for e in device.elements() if e.bounds[2] > e.bounds[0] and e.bounds[3] > e.bounds[1]]
    lines = [f"[{i}] {e.compact()}" for i, e in enumerate(elements[:MAX_SCREEN_LINES])]
    if len(elements) > MAX_SCREEN_LINES:
        lines.append(f"... {len(elements) - MAX_SCREEN_LINES} more elements (scroll to see them)")
    return f"package: {device.current_package()}\n" + "\n".join(lines)


def first_result_title(elements) -> str | None:
    """Google results: the first clickable text after the "Web results" heading."""
    start = next((i for i, e in enumerate(elements) if e.text.strip() == "Web results"), None)
    if start is None:
        return None
    for e in elements[start + 1:]:
        if e.clickable and len(e.text.strip()) > 10 and e.bounds[3] > e.bounds[1]:
            return e.text.strip()
    return None


TEST_TEMPLATE = '''"""{doc}

Recorded by testharness from actions that were verified on the device.
Run: ANDROID_SERIAL=<serial> pytest {path}
"""

import pytest


@pytest.fixture
def network_restored(device):
    """Whatever happens in the test, leave the device online."""
    yield
    device.set_airplane_mode(False)
    device.wait_online()


def test_{name}(device, network_restored):
{body}
'''


def build_server(artemis_home: Path, serial: str | None, workspace: Path | None = None) -> MCPServer:
    traces = artemis_home / "traces"
    server = MCPServer("android", instructions=(
        "Drive the device directly and deterministically: open_app / open_url / tap / type_text / "
        "press_key / wait_for / set_network act by element text, resource id or content-desc (never "
        "coordinates) and return the new screen. Every successful action is recorded as droid code; "
        "get_recording returns it, ready to paste into a test. ui_elements reads the screen. "
        "wait_for_task blocks until an Artemis task (mobile_run_task) finishes."))
    recording: list[str] = []

    def act(code: str, fn) -> str:
        device = Device(serial)
        fn(device)
        recording.append(code)
        settle(device)
        return f"ok: {code}\n\n" + screen(device)

    def settle(device: Device, timeout: float = 3.0) -> None:
        """Wait until the screen stops changing, so the agent sees the result of its action
        (e.g. "Error: no internet") rather than the moment before the app updated."""
        deadline, last = time.time() + timeout, None
        while time.time() < deadline:
            time.sleep(0.4)
            try:
                now = [(e.text, e.desc) for e in device.dump()]
            except RuntimeError:
                return
            if now == last:
                return
            last = now

    @server.tool()
    @_anticipated
    def open_app(package: str) -> str:
        """Start an app by package name (e.g. com.android.chrome) and return its screen."""
        return act(_code("launch", package=package), lambda d: d.launch(package))

    @server.tool()
    @_anticipated
    def open_url(url: str, package: str = "") -> str:
        """Open a URL or deep link directly (optionally in a given app package) and return the screen.
        Faster and more reliable than navigating there through the UI."""
        kw = {"url": url, **({"package": package} if package else {})}
        return act(_code("open_url", **kw), lambda d: d.open_url(url, package or None))

    @server.tool()
    @_anticipated
    def search_web(query: str, package: str = "com.android.chrome") -> str:
        """Search Google for `query` in the browser: opens the results page directly (no typing,
        no suggestions, no voice). Works offline too: you then get the browser's error page.
        Returns the address bar and the screen. Use this for ANY web search."""
        device = Device(serial)
        device.search_web(query, package)
        recording.append(_code("search_web", query=query, package=package))
        # Wait until the page has settled: results, or the browser's offline page.
        state, title, deadline = "still loading", None, time.time() + 20
        while time.time() < deadline:
            elements = device.dump()
            texts = " | ".join(e.text for e in elements)
            if "No internet" in texts:
                state = "offline page: 'No internet' (the browser could not load the results)"
                break
            if title := first_result_title(elements):
                state = "results page loaded"
                break
            time.sleep(0.5)
        try:
            bar = device.text_of(id=f"{package}:id/url_bar", timeout=3)
        except (AssertionError, RuntimeError):
            bar = "(not found)"
        head = f"ok: {recording[-1]}\npage: {state}\naddress bar: {bar}"
        if title:
            head += f"\nfirst result title: {title}"
        return head + "\n\n" + screen(device)

    @server.tool()
    @_anticipated
    def tap(text: str = "", id: str = "", desc: str = "", contains: bool = False, timeout: float = 10) -> str:
        """Tap an element found by exact text, resource id or content-desc (contains=true for a
        substring match). Waits up to `timeout` s for it to appear. Returns the new screen."""
        loc = _locator(text, id, desc, contains)
        return act(_code("tap", **loc), lambda d: d.tap(**loc, timeout=timeout))

    @server.tool()
    @_anticipated
    def type_text(text: str, submit: bool = False) -> str:
        """Type into the focused field (tap the field first). submit=true presses ENTER afterwards,
        which submits exactly this text (never tap an autocomplete suggestion to submit)."""
        if submit:
            return act(_code("submit_text", text=text), lambda d: d.submit_text(text))
        return act(_code("type_text", text=text), lambda d: d.type_text(text))

    @server.tool()
    @_anticipated
    def press_key(key: str) -> str:
        """Press back, home, enter, tab, delete or menu."""
        return act(_code("press", key=key), lambda d: d.press(key))

    @server.tool()
    @_anticipated
    def scroll(direction: str = "down") -> str:
        """Scroll the screen 'down' (to see more below) or 'up'."""
        call = "scroll_down" if direction == "down" else "scroll_up"
        return act(f"device.{call}()", lambda d: getattr(d, call)())

    @server.tool()
    @_anticipated
    def wait_for(text: str = "", id: str = "", desc: str = "", contains: bool = False,
                 timeout: float = 15, gone: bool = False) -> str:
        """Wait until an element appears (or, with gone=true, disappears). Records an assertion."""
        loc = _locator(text, id, desc, contains)
        call = "wait_gone" if gone else "wait_for"
        return act(_code(call, **loc, timeout=timeout), lambda d: getattr(d, call)(**loc, timeout=timeout))

    @server.tool()
    @_anticipated
    def set_network(online: bool) -> str:
        """Turn the device's internet off (online=false, airplane mode) or back on, and wait until
        the change has taken effect."""
        def run(d: Device):
            d.set_airplane_mode(not online)
            d.wait_online() if online else d.wait_offline()
        code = f"device.set_airplane_mode({not online}); device.{'wait_online' if online else 'wait_offline'}()"
        return act(code, run)

    # ── app lifecycle, services, power ───────────────────────────────────────────────
    @server.tool()
    @_anticipated
    def force_stop_app(package: str) -> str:
        """Force-stop an app (like Settings > Force stop): kills it and all its services."""
        note = ""
        if os.environ.get("TESTHARNESS_PLAN") and recording:
            # In planning, force_stop starts a new case: earlier steps must not leak into it.
            from ..plans import is_check
            if any(is_check(line) for line in recording):
                raise ValueError("you have verified steps that are not proposed yet: call android__propose_case "
                                 "for them first (or get_recording(clear=true) to drop them)")
            note = (f"NOTE: discarded {len(recording)} earlier steps that had no verification. A case must "
                    "check its result with wait_for / wait_for_service / wait_for_process before "
                    "propose_case.\n")
            recording.clear()
        return note + act(_code("force_stop", package=package), lambda d: d.force_stop(package))

    @server.tool()
    @_anticipated
    def kill_app_in_background(package: str) -> str:
        """Simulate process death: send the app to the background and let the system kill its
        process, as Android does under memory pressure. Then use bring_to_foreground to check
        that the app restores its state."""
        def run(d: Device):
            d.send_to_background()
            d.kill_in_background(package)
            d.wait_process(package, running=False)
        code = (f"device.send_to_background(); device.kill_in_background({package!r}); "
                f"device.wait_process({package!r}, running=False)")
        return act(code, run)

    @server.tool()
    @_anticipated
    def send_to_background() -> str:
        """Press HOME so the current app goes to the background (it keeps running)."""
        return act("device.send_to_background()", lambda d: d.send_to_background())

    @server.tool()
    @_anticipated
    def bring_to_foreground(package: str) -> str:
        """Return to the app's existing task, like tapping it in Recents."""
        return act(_code("bring_to_foreground", package=package), lambda d: d.bring_to_foreground(package))

    @server.tool()
    @_anticipated
    def crash_app(package: str) -> str:
        """Make the app crash, to test crash recovery."""
        return act(_code("crash", package=package), lambda d: d.crash(package))

    @server.tool()
    @_anticipated
    def make_app_idle(package: str) -> str:
        """Apply Android's background limits to the app now: its background (non-foreground)
        services are stopped, as happens about a minute after the app leaves the screen."""
        return act(_code("make_idle", package=package), lambda d: d.make_idle(package))

    @server.tool()
    @_anticipated
    def wait_for_service(package: str, name: str = "", foreground: bool | None = None,
                         running: bool = True, timeout: float = 10) -> str:
        """Verify an app service: wait until a service whose class name contains `name` is
        running (running=false: has stopped). foreground=true also requires it to be a
        foreground service. Records an assertion."""
        kw = {"name": name, **({"foreground": foreground} if foreground is not None else {}),
              "running": running, "timeout": timeout}
        return act(f"device.wait_service({package!r}, " + ", ".join(f"{k}={v!r}" for k, v in kw.items()) + ")",
                   lambda d: d.wait_service(package, **kw))

    @server.tool()
    @_anticipated
    def wait_for_process(package: str, running: bool = True, timeout: float = 10) -> str:
        """Verify whether the app's process is running (running=false: it is dead). Records an assertion."""
        return act(f"device.wait_process({package!r}, running={running!r}, timeout={timeout!r})",
                   lambda d: d.wait_process(package, running=running, timeout=timeout))

    @server.tool()
    @_anticipated
    def app_state(package: str) -> str:
        """Observe an app (not recorded): is its process running, is it on screen, which services
        run and whether they are foreground services."""
        d = Device(serial)
        return json.dumps({"package": package, "running": d.is_running(package), "pid": d.pid(package),
                           "on_screen": d.current_package() == package, "services": d.services(package)}, indent=1)

    @server.tool()
    @_anticipated
    def set_doze(enabled: bool) -> str:
        """Force the device into Doze (deep idle, as after hours unplugged) or back out of it."""
        return act(_code("set_doze", enabled=enabled), lambda d: d.set_doze(enabled))

    @server.tool()
    @_anticipated
    def set_background_restricted(package: str, restricted: bool) -> str:
        """Settings > Battery > Restricted for an app: it may not run in the background."""
        return act(_code("set_background_restricted", package=package, restricted=restricted),
                   lambda d: d.set_background_restricted(package, restricted))

    # ── test plan: propose cases for human approval ─────────────────────────────────
    @server.tool()
    @_anticipated
    def propose_case(title: str, expected: str, tags: str = "", plan: str = "", app: str = "") -> str:
        """Turn everything recorded since the last proposal into a test case for the test plan,
        for a human to approve. Do the steps AND verify the expected result (wait_for,
        wait_for_service, wait_for_process) before proposing; the last step must be that check.
        The recording is then cleared, so start the next case from a clean state (force_stop_app
        then open_app). `plan`: plan name (needed unless the run was started by `testharness plan`);
        `app`: package under test, stored with a new plan."""
        from ..plans import Plan, PlanError, plan_path
        plan_file = os.environ.get("TESTHARNESS_PLAN")
        if not plan_file:
            if not plan:
                raise ValueError("give the plan name, e.g. plan='demo_app'")
            if workspace is None:
                raise ValueError("server started without --workspace; cannot store plans")
            plan_file = str(plan_path(workspace, plan))
        plan_obj = Plan.open_or_create(Path(plan_file), name=plan or Path(plan_file).stem, app=app)
        plan = plan_obj
        try:
            case = plan.add_case(title, list(recording), expected,
                                 [t.strip() for t in tags.split(",") if t.strip()])
        except PlanError as e:
            raise ValueError(str(e)) from e
        plan.save()
        recording.clear()
        return (f"proposed {case.id}: {case.title} ({len(case.steps)} steps) in {plan_file}. "
                f"Recording cleared; set up the next case from a clean state.")

    @server.tool()
    @_anticipated
    def save_test(name: str, description: str = "") -> str:
        """Write every recorded action as a pytest test file tests/test_<name>.py in the test
        workspace (the network is always restored afterwards). Then run it with
        workspace__run_tests(target="tests/test_<name>.py")."""
        if workspace is None:
            raise ValueError("server started without --workspace; cannot save tests")
        if not recording:
            raise ValueError("nothing recorded yet: perform and verify the steps first")
        # A test that only performs actions proves nothing. Make the agent finish the task first.
        if not any(".wait_for(" in line or ".wait_gone(" in line for line in recording):
            done = "\n".join(f"  {i + 1}. {line}" for i, line in enumerate(recording))
            raise ValueError("refusing to save: the recording has no verification step (android__wait_for) yet, "
                             "so the test would prove nothing. Steps done so far:\n" + done +
                             "\nContinue the task (e.g. search_web, then wait_for the expected text), then save.")
        if recording[-1].startswith("device.set_airplane_mode(True)"):
            raise ValueError("refusing to save: the last recorded step only turned the internet off; "
                             "do and verify the rest of the task first")
        slug = re.sub(r"\W+", "_", name.lower()).strip("_") or "recorded"
        rel = f"tests/test_{slug}.py"
        body = "\n".join(f"    {stmt.strip()}" for line in recording for stmt in line.split("; "))
        content = TEST_TEMPLATE.format(doc=description or name, path=rel, name=slug, body=body)
        (workspace / "tests").mkdir(parents=True, exist_ok=True)
        (workspace / rel).write_text(content)
        return f"saved {rel} ({len(recording)} recorded actions). Next: workspace__run_tests(target=\"{rel}\")\n\n{content}"

    @server.tool()
    def get_recording(clear: bool = False) -> str:
        """The droid code for every successful action so far, in order: the body of a test.
        Add assertions (device.wait_for / assert ...) for the expected results."""
        code = "\n".join(recording) or "(nothing recorded yet)"
        if clear:
            recording.clear()
        return code

    @server.tool()
    @_anticipated
    def ui_elements(device_serial: str = "") -> str:
        """List the visible, interactive elements on the current screen: text, content-desc,
        resource id, class and centre coordinates @(x,y). Use it to pick robust locators."""
        device = Device(device_serial or serial)
        elements = device.elements()
        header = f"package: {device.current_package()}  screen: {'x'.join(map(str, device.screen_size()))}"
        return header + "\n" + "\n".join(f"[{i}] {e.compact()}" for i, e in enumerate(elements))

    @server.tool()
    @_anticipated
    def wait_for_task(trace_id: str, timeout_seconds: int = 900) -> str:
        """Wait until the Artemis task `trace_id` (from mobile_run_task) finishes, then return its
        final status. Use mobile_inspect_trace afterwards for the steps it took."""
        status_file = traces / trace_id / "status.json"
        deadline = time.time() + timeout_seconds
        data: dict = {}
        while time.time() < deadline:
            if status_file.exists():
                try:
                    data = json.loads(status_file.read_text())
                except json.JSONDecodeError:
                    data = data  # file mid-write; keep last good read
                state = str(data.get("status", "")).lower()
                if state in TERMINAL:
                    break
                if data.get("pid") and not _pid_alive(data["pid"]):
                    data["status"] = "failed"
                    data["error"] = "Artemis worker process exited without finishing"
                    break
                action, count = repeated_action(status_file.parent / "stdout.log")
                if count >= STALL_REPEATS:
                    data = {**data, "status": "stuck",
                            "message": f"Artemis issued the same action {count} times in a row without progress: "
                                       f"{action[:300]}. The task is still running: stop it with "
                                       f"mobile_manage_task(action='stop'), then retry once with a more specific "
                                       f"task, or finish with RESULT: BLOCKED."}
                    break
            time.sleep(3)
        else:
            data = {**data, "status": "still running",
                    "message": f"not finished after {timeout_seconds}s; call wait_for_task again or stop it "
                               "with mobile_manage_task(action='stop')"}
        if not data:
            raise ToolError(f"no Artemis task with trace_id '{trace_id}' (looked in {traces})")
        if data.get("start_time"):
            data["elapsed_seconds"] = round((data.get("end_time") or time.time()) - data["start_time"])
        compact = {k: data[k] for k in STATUS_FIELDS if data.get(k) not in (None, "", [], {})}
        return json.dumps(compact, indent=1, default=str)

    return server


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--artemis-home", default=str(Path.home() / "artemis"))
    ap.add_argument("--workspace", help="test workspace to install droid.py/conftest.py into")
    ap.add_argument("--serial", default=os.environ.get("ANDROID_SERIAL"))
    args = ap.parse_args()
    if args.workspace:
        install_test_support(Path(args.workspace).resolve())
    workspace = Path(args.workspace).resolve() if args.workspace else None
    build_server(Path(args.artemis_home).expanduser(), args.serial, workspace).run("stdio")


if __name__ == "__main__":
    main()
