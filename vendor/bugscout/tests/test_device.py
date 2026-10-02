"""AdbDevice is exercised against canned adb output, since CI has no emulator."""
from bugscout.cli import run_pipeline
from bugscout.config import Config
from bugscout.device import AdbDevice
from bugscout.fake_device import PACKAGE, FakeDevice

DUMPSYS_PACKAGE = """\
Packages:
  Package [com.shop.app] (a1b2c3):
    requested permissions:
      android.permission.INTERNET
      android.permission.CAMERA
      android.permission.POST_NOTIFICATIONS: restricted=true
      com.shop.app.DYNAMIC_RECEIVER_NOT_EXPORTED_PERMISSION
    install permissions:
      android.permission.INTERNET: granted=true
"""


class Canned(AdbDevice):
    def __init__(self, replies):
        super().__init__(serial="emulator-5554", adb_path="adb")
        self.replies = replies
        self.calls = []

    def _run(self, *args, timeout=30, binary=False):
        self.calls.append(args)
        joined = " ".join(args)
        for needle, reply in self.replies.items():
            if needle in joined:
                return reply
        return b"" if binary else ""


def test_screen_metrics_prefer_override_values():
    d = Canned({"wm size": "Physical size: 1080x2400\nOverride size: 720x1600\n",
                "wm density": "Physical density: 420\nOverride density: 320\n"})
    assert d.screen_size() == (720, 1600) and d.density() == 320


def test_foreground_falls_back_when_focus_is_a_popup():
    d = Canned({"mCurrentFocus": "  mCurrentFocus=Window{9f u0 PopupWindow:3c1}\n",
                "ResumedActivity": "  topResumedActivity=ActivityRecord{5d3 u0 com.shop.app/.CartActivity t42}\n"})
    assert d.foreground() == ("com.shop.app", "com.shop.app.CartActivity")


def test_dump_ui_retries_then_reads_the_file(monkeypatch):
    class Flaky(Canned):
        n = 0
        def _run(self, *args, timeout=30, binary=False):
            if "uiautomator" in " ".join(args):
                Flaky.n += 1
                return "ERROR: could not get idle state." if Flaky.n == 1 else "UI hierchary dumped to: /sdcard/x.xml"
            return super()._run(*args, timeout=timeout, binary=binary)
    import bugscout.device as dev
    monkeypatch.setattr(dev.time, "sleep", lambda _s: None)
    d = Flaky({"cat": "<?xml version='1.0'?><hierarchy rotation=\"0\"></hierarchy>"})
    assert d.dump_ui().startswith("<?xml") and Flaky.n == 2


def test_permissions_are_granted_in_one_shell_call_and_cached():
    d = Canned({"dumpsys package": DUMPSYS_PACKAGE})
    d.grant_all_permissions("com.shop.app")
    d.grant_all_permissions("com.shop.app")
    grants = [c for c in d.calls if "pm grant" in " ".join(c)]
    assert len(grants) == 2 and len([c for c in d.calls if "dumpsys package" in " ".join(c)]) == 1
    cmd = grants[0][-1]
    assert cmd.count("pm grant") == 3 and "DYNAMIC_RECEIVER" not in cmd and "POST_NOTIFICATIONS" in cmd


def test_typed_text_is_shell_safe():
    d = Canned({})
    d.type_text("it's a test; rm -rf / café")
    sent = d.calls[-1][-1]
    assert sent.startswith("input text ") and "%s" in sent and "é" not in sent
    assert "'it'\"'\"'s%sa%stest;%srm%s-rf%s/%scaf'" in sent      # quoted as one literal argument


def test_app_that_crashes_on_launch_ends_the_run_with_a_finding(tmp_path):
    class CrashOnLaunch(FakeDevice):
        def launch(self, package):
            self._crash("java.lang.IllegalStateException", "com.example.demo.App.onCreate(App.kt:12)")

    cfg = Config(package=PACKAGE, out_dir=str(tmp_path), max_steps=50, settle_s=0, record_video=False)
    findings, result, _ = run_pipeline(CrashOnLaunch(), cfg, sleep=lambda _s: None, quiet=True)
    assert result.steps == 0 and result.stop_reason == "the app would not stay in the foreground"
    crash = [f for f in findings if f.rule == "crash"]
    assert len(crash) == 1 and crash[0].status == "confirmed" and crash[0].repro == []
    assert crash[0].title.endswith("on launch")
