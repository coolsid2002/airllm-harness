from bugscout.actions import Action, candidate_actions, classify
from bugscout.config import Config
from bugscout.ui import parse_screen

PKG = "com.shop.app"


def dump(rows, button="Checkout", title="Cart (2)"):
    items = "".join(
        f'<node index="{i}" text="" resource-id="{PKG}:id/row" class="android.view.ViewGroup" package="{PKG}" '
        f'content-desc="" clickable="true" enabled="true" scrollable="false" bounds="[0,{300 + i * 200}][1080,{500 + i * 200}]">'
        f'<node index="0" text="{name}" resource-id="{PKG}:id/name" class="android.widget.TextView" package="{PKG}" '
        f'content-desc="" clickable="false" enabled="true" bounds="[40,{340 + i * 200}][800,{420 + i * 200}]"/></node>'
        for i, name in enumerate(rows)
    )
    return f'''<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
 <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="{PKG}" content-desc="" clickable="false" enabled="true" bounds="[0,0][1080,2400]">
  <node index="0" text="{title}" resource-id="{PKG}:id/title" class="android.widget.TextView" package="{PKG}" content-desc="" clickable="false" enabled="true" bounds="[40,100][600,180]"/>
  <node index="1" text="" resource-id="{PKG}:id/search" class="android.widget.ImageButton" package="{PKG}" content-desc="" clickable="true" enabled="true" bounds="[960,90][1040,170]"/>
  <node index="2" text="" resource-id="{PKG}:id/list" class="androidx.recyclerview.widget.RecyclerView" package="{PKG}" content-desc="" clickable="false" enabled="true" scrollable="true" bounds="[0,300][1080,2000]">{items}</node>
  <node index="3" text="Coupon code" resource-id="{PKG}:id/coupon" class="android.widget.EditText" package="{PKG}" content-desc="" clickable="true" enabled="true" bounds="[40,2050][1040,2150]"/>
  <node index="4" text="{button}" resource-id="{PKG}:id/cta" class="android.widget.Button" package="{PKG}" content-desc="" clickable="true" enabled="true" bounds="[40,2200][1040,2340]"/>
  <node index="5" text="OK" resource-id="android:id/button1" class="android.widget.Button" package="com.android.systemui" content-desc="" clickable="true" enabled="true" bounds="[0,0][10,10]"/>
 </node>
</hierarchy>'''


def parse(xml):
    return parse_screen(xml, package=PKG, activity=f"{PKG}.CartActivity", target_package=PKG)


def test_actionable_is_limited_to_target_package_and_labels_come_from_children():
    s = parse(dump(["Blue shirt", "Red hat"]))
    assert all(e.pkg == PKG for e in s.actionable)
    rows = [e for e in s.actionable if e.res_id.endswith("/row")]
    assert [r.label for r in rows] == ["Blue shirt", "Red hat"]
    assert all(r.in_list and r.group == "ViewGroup|row" for r in rows)
    assert [r.row for r in rows] == [0, 1]


def test_signature_ignores_dynamic_content_but_not_structure():
    a = parse(dump(["Blue shirt", "Red hat"], title="Cart (2)"))
    b = parse(dump(["Green socks", "Hat", "Scarf"], title="Cart (3)"))   # other rows, other count
    c = parse(dump(["Blue shirt", "Red hat"], button="Pay now"))         # a different static button
    assert a.signature == b.signature
    assert a.signature != c.signature
    assert a.title == "Cart (2)"


def test_find_falls_back_to_row_position_when_text_changed():
    before = parse(dump(["Blue shirt", "Red hat"]))
    target = [e for e in before.actionable if e.label == "Red hat"][0]
    after = parse(dump(["Green socks", "Wool scarf"]))
    found = after.find(target.key, target.ordinal, target.group, target.row)
    assert found is not None and found.label == "Wool scarf"
    assert after.find("Button|missing|nope") is None


def test_text_field_key_does_not_depend_on_its_content():
    empty = parse(dump(["A"]))
    typed = parse(dump(["A"]).replace('text="Coupon code"', 'text="SAVE10"'))
    key = lambda s: [e.key for e in s.actionable if e.editable]
    assert key(empty) == key(typed) and empty.signature == typed.signature


def test_candidates_and_guardrails():
    cfg = Config(package=PKG)
    acts = candidate_actions(parse(dump(["A", "B"], button="Pay now")), cfg)
    kinds = [a.kind for a in acts]
    assert kinds.count("type") == 1 and "scroll" in kinds and kinds[-1] == "back"
    pay = [a for a in acts if a.label == "Pay now"][0]
    assert classify(pay, cfg) == "block"
    assert classify(pay, Config(package=PKG, sandbox=True)) == "ok"
    assert classify(Action(kind="tap", label="Log out"), cfg) == "defer"
    assert classify(Action(kind="tap", label="Payment methods"), cfg) == "ok"
    assert classify(Action(kind="tap", key="ImageButton|btnDeleteAll|"), cfg) == "block"
