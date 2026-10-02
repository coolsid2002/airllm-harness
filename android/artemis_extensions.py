"""Artemis extension tools: network, app lifecycle, services and power controls for Artemis' agents.

Loaded by Artemis when ARTEMIS_EXTENSIONS points at this file (android/android.toml does that).
The tools reuse droid.py, so Artemis, the local test agent and the generated pytest scripts all
drive the device with the same code.
"""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "testharness" / "android"))

from droid import Device  # noqa: E402

from artemis.mcp.action_manifest import ExtensionTool  # noqa: E402
from artemis.mcp.action_types import ActionResult  # noqa: E402

PACKAGE = {"type": "string", "description": "Android package name, e.g. com.example.app"}


def _schema(**props) -> dict:
    return {"type": "object", "properties": props, "required": list(props)}


def extensions(actuator) -> list[ExtensionTool]:
    def device() -> Device:
        dev = getattr(getattr(actuator, "ctx", None), "device", None)
        return Device(getattr(dev, "device_id", None) or None)

    def tool(name: str, description: str, schema: dict, fn):
        async def handler(**kwargs):
            try:
                message = await asyncio.to_thread(fn, device(), **kwargs)
                return ActionResult.success(name, message or "done")
            except Exception as e:  # noqa: BLE001 - report to the agent as an observation
                return ActionResult.failure(name, f"{name} failed: {e}")
        handler.__name__ = name
        return ExtensionTool(name=name, description=description, input_schema=schema, handler=handler)

    def set_network(d: Device, online: bool) -> str:
        d.set_airplane_mode(not online)
        d.wait_online() if online else d.wait_offline()
        return f"internet is now {'ON' if online else 'OFF'} (airplane mode {'off' if online else 'on'})"

    def kill_bg(d: Device, package: str) -> str:
        d.send_to_background()
        d.kill_in_background(package)
        d.wait_process(package, running=False)
        return f"{package} was sent to the background and its process was killed (simulated process death)"

    return [
        tool("set_internet_connection",
             "Turn the device's internet connection off (online=false) or back on (online=true) using airplane "
             "mode, and wait until the change has taken effect. Use it to test offline and reconnect behaviour.",
             _schema(online={"type": "boolean", "description": "true = internet on, false = internet off"}),
             set_network),
        tool("force_stop_app",
             "Force-stop an app like Settings > Force stop: its process, activities and services are killed and "
             "its in-memory state is lost. Use it to test a cold start after a force stop.",
             _schema(package=PACKAGE), lambda d, package: (d.force_stop(package), f"{package} force-stopped")[1]),
        tool("kill_app_in_background",
             "Simulate process death: send the app to the background and let the system kill its process, as "
             "Android does under memory pressure. Afterwards reopen the app to check its state was restored.",
             _schema(package=PACKAGE), kill_bg),
        tool("bring_app_to_foreground",
             "Return to an app's existing task (like tapping it in Recents) without restarting it.",
             _schema(package=PACKAGE),
             lambda d, package: (d.bring_to_foreground(package), f"{package} is in the foreground")[1]),
        tool("check_app_services",
             "Report whether an app's process is running and which of its services are running, including "
             "whether each is a foreground service. Use it to verify foreground/background service behaviour.",
             _schema(package=PACKAGE),
             lambda d, package: json.dumps({"running": d.is_running(package), "services": d.services(package)})),
        tool("apply_background_limits",
             "Apply Android's background execution limits to an app right now (as ~1 minute after it leaves "
             "the screen): its background, non-foreground services are stopped.",
             _schema(package=PACKAGE),
             lambda d, package: (d.make_idle(package), f"background limits applied to {package}")[1]),
        tool("set_device_doze",
             "Force the device into Doze deep-idle mode (enabled=true, as after hours unplugged) or back out of "
             "it (enabled=false), to test behaviour under battery optimisation.",
             _schema(enabled={"type": "boolean", "description": "true = enter Doze, false = leave Doze"}),
             lambda d, enabled: (d.set_doze(enabled), f"Doze {'on' if enabled else 'off'}")[1]),
        tool("open_url_directly",
             "Open a web URL or deep link directly with an Android VIEW intent instead of navigating through the "
             "UI; for a web search open https://www.google.com/search?q=<query>.",
             _schema(url={"type": "string", "description": "URL or deep link to open"}),
             lambda d, url: (d.open_url(url), f"opened {url}")[1]),
    ]
