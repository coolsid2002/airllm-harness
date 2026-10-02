from bugscout.config import Config
from bugscout.device import AdbDevice
from bugscout.oracles import check_accessibility, check_placeholders, parse_logcat
from bugscout.ui import parse_screen

PKG = "com.shop.app"

JAVA_CRASH = """\
09-18 12:01:07.512  9121  9121 D AndroidRuntime: Shutting down VM
09-18 12:01:07.514  9121  9121 E AndroidRuntime: FATAL EXCEPTION: main
09-18 12:01:07.514  9121  9121 E AndroidRuntime: Process: com.shop.app, PID: 9121
09-18 12:01:07.514  9121  9121 E AndroidRuntime: java.lang.RuntimeException: Unable to start activity ComponentInfo{com.shop.app/com.shop.app.CartActivity}: java.lang.IllegalStateException: cart was null
09-18 12:01:07.514  9121  9121 E AndroidRuntime: 	at android.app.ActivityThread.performLaunchActivity(ActivityThread.java:3782)
09-18 12:01:07.514  9121  9121 E AndroidRuntime: 	at android.os.Looper.loop(Looper.java:288)
09-18 12:01:07.514  9121  9121 E AndroidRuntime: Caused by: java.lang.IllegalStateException: cart was null
09-18 12:01:07.514  9121  9121 E AndroidRuntime: 	at com.shop.app.CartActivity.onCreate(CartActivity.kt:41)
09-18 12:01:07.514  9121  9121 E AndroidRuntime: 	... 12 more
09-18 12:01:07.530  1500  1622 E ActivityTaskManager: Force finishing activity com.shop.app/.CartActivity
09-18 12:01:09.000  7000  7000 E AndroidRuntime: FATAL EXCEPTION: main
09-18 12:01:09.000  7000  7000 E AndroidRuntime: Process: com.other.app, PID: 7000
09-18 12:01:09.000  7000  7000 E AndroidRuntime: java.lang.NullPointerException
"""

ANR = """\
09-18 12:05:00.100  1500  1700 E ActivityManager: ANR in com.shop.app (com.shop.app/.MainActivity)
09-18 12:05:00.100  1500  1700 E ActivityManager: PID: 9300
09-18 12:05:00.100  1500  1700 E ActivityManager: Reason: Input dispatching timed out (5000ms for MotionEvent)
"""

NATIVE = """\
09-18 12:06:00.000  9400  9400 F DEBUG   : *** *** *** *** *** *** *** *** *** *** *** *** *** *** *** ***
09-18 12:06:00.000  9400  9400 F DEBUG   : pid: 9388, tid: 9388, name: com.shop.app  >>> com.shop.app <<<
09-18 12:06:00.000  9400  9400 F DEBUG   : signal 11 (SIGSEGV), code 1 (SEGV_MAPERR), fault addr 0x0
09-18 12:06:00.000  9400  9400 F DEBUG   :       #00 pc 0001a2b4  /data/app/com.shop.app/lib/arm64/libimage.so (decode+52)
"""


def test_java_crash_uses_root_cause_and_app_frame_and_ignores_other_apps():
    found = parse_logcat(JAVA_CRASH, PKG)
    assert len(found) == 1
    f = found[0]
    assert f.rule == "crash" and "IllegalStateException" in f.title
    assert f.signature == "crash|java.lang.IllegalStateException|com.shop.app.CartActivity.onCreate(CartActivity.kt:41)"
    assert f.uid


def test_anr_and_native_crash():
    anr = parse_logcat(ANR, PKG)
    assert [f.rule for f in anr] == ["anr"] and "MainActivity" in anr[0].signature
    # the timeout value must not make two identical ANRs look different
    assert anr[0].signature == parse_logcat(ANR.replace("5000ms", "8000ms"), PKG)[0].signature
    native = parse_logcat(NATIVE, PKG)
    assert [f.rule for f in native] == ["crash"] and "SIGSEGV" in native[0].title and "libimage.so" in native[0].signature
    assert parse_logcat(ANR + NATIVE, "com.unrelated") == []


def _screen(*texts):
    nodes = "".join(
        f'<node text="{t}" resource-id="" class="android.widget.TextView" package="{PKG}" content-desc="" '
        f'clickable="false" enabled="true" bounds="[0,{i * 100}][500,{i * 100 + 80}]"/>' for i, t in enumerate(texts))
    return parse_screen(f'<hierarchy>{nodes}</hierarchy>', package=PKG, target_package=PKG, screen_size=(1080, 2400))


def test_placeholder_text_precision():
    clean = ["Nullable types explained", "100% secure checkout", "Save 50% today", "Annulled order",
             "Undefined behaviour in C", "Title", "{ curly }"]
    assert check_placeholders(_screen(*clean), PKG) == []
    for bad in ["Hello, null", "Total: NaN", "%1$s items in cart", "Welcome {{user.name}}", "Hi ${name}",
                "[object Object]", "Lorem ipsum dolor", "java.lang.IllegalStateException", "@string/app_title",
                "Balance: undefined"]:
        assert check_placeholders(_screen("Fine", bad), PKG), bad


def test_accessibility_reports_each_control_once():
    xml = (f'<hierarchy><node text="" resource-id="{PKG}:id/fab" class="android.widget.ImageButton" package="{PKG}" '
           f'content-desc="" clickable="true" enabled="true" bounds="[900,2000][960,2060]"/>'
           f'<node text="" resource-id="{PKG}:id/ok" class="android.widget.ImageButton" package="{PKG}" '
           f'content-desc="Confirm" clickable="true" enabled="true" bounds="[100,2000][300,2200]"/></hierarchy>')
    screen = parse_screen(xml, package=PKG, target_package=PKG, screen_size=(1080, 2400))
    seen: set = set()
    first = check_accessibility(screen, Config(package=PKG), 420, seen)
    assert sorted(f.rule for f in first) == ["small_touch_target", "unlabeled_control"]
    assert check_accessibility(screen, Config(package=PKG), 420, seen) == []


def test_foreground_regexes_cover_android_versions():
    focus = "  mCurrentFocus=Window{a1b2c3 u0 com.shop.app/com.shop.app.MainActivity}"
    assert AdbDevice._FOCUS_RE.search(focus).groups() == ("com.shop.app", "com.shop.app.MainActivity")
    assert AdbDevice._FOCUS_RE.search("mCurrentFocus=Window{9f u0 PopupWindow:3c1}") is None
    for line in ["    mResumedActivity: ActivityRecord{5d3 u0 com.shop.app/.MainActivity t42}",
                 "  topResumedActivity=ActivityRecord{5d3 u0 com.shop.app/.MainActivity t42}",
                 "  ResumedActivity: ActivityRecord{5d3 u0 com.shop.app/.MainActivity t42}"]:
        assert AdbDevice._RESUMED_RE.search(line).groups() == ("com.shop.app", ".MainActivity")
