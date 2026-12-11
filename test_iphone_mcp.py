"""Offline tests for iphone_mcp.py against simulated devices. No phone is contacted.

    python test_iphone_mcp.py
"""

import asyncio
import copy
import plistlib
import tempfile
from pathlib import Path

import iphone_mcp as m
import iphone_organizer as o
import layout

TMP = Path(tempfile.mkdtemp())


def app(key, name=None):
    return {"bundleIdentifier": key, "displayIdentifier": key, "displayName": name or key}


def folder(name, keys):
    return {"displayName": name, "listType": "folder", "iconLists": [[app(k) for k in keys]]}


def make_layout():
    """Dock, a protected page 1, a full page 2 of folders and apps, then pages of loose apps."""
    page1 = [folder("Health", ["health1", "health2"]), folder("Fun", ["fun1"])] + [app(f"p1.{i}") for i in range(18)]
    page2 = ([folder("Travel", ["air1", "air2"]), folder("Games", ["game1", "game2"]), folder("Pair", ["pair1", "pair2"])]
             + [app(f"p2.{i}") for i in range(21)])
    loose = [[app(f"p{p}.{i}") for i in range(24 if p < 5 else 10)] for p in (3, 4, 5)]
    page3 = loose[0][:23] + [app("org.redcross.blood", "Blood Donor")]
    return [[app(f"dock{i}") for i in range(4)], page1, page2, page3, loose[1], loose[2]]


START = make_layout()


class FakeLockdown:
    def __init__(self, name, cls):
        self.short_info = {"DeviceName": name, "DeviceClass": cls, "ProductType": "x", "ProductVersion": "27"}

    async def close(self):
        pass


class FakeDevice:
    """One simulated phone: its layout, installed apps and grid metrics."""

    def __init__(self, serial, name, cls="iPhone", usb=True, state=None):
        self.serial, self.name, self.cls, self.is_usb = serial, name, cls, usb
        self.state = copy.deepcopy(state or START)
        self.library, self.metrics, self.writes = {}, {}, 0


DEVICES = []


def by_serial(serial):
    return next(d for d in DEVICES if d.serial == serial)


class FakeSpringBoard:
    def __init__(self, lockdown):
        self.d = lockdown.device

    async def get_icon_state(self):
        return copy.deepcopy(self.d.state)

    async def set_icon_state(self, state):
        self.d.state, self.d.writes = copy.deepcopy(state), self.d.writes + 1

    async def get_homescreen_icon_metrics(self):
        return self.d.metrics


class FakeInstallationProxy:
    def __init__(self, lockdown):
        self.d = lockdown.device

    async def get_apps(self, application_type):
        on = {k: {} for k in layout.items_by_key(self.d.state)}
        hidden = {"com.apple.internal": {"SBAppTags": ["hidden"]}, "com.apple.siri": {"SBAppTags": ["SBInternalAppTag"]},
                  "com.apple.webapp": {}}
        return {**on, **hidden, **self.d.library}


async def list_devices():
    return DEVICES


async def connect(serial=None, connection_type=None, pair_timeout=None):
    assert connection_type == "USB"
    d = by_serial(serial)
    assert d.is_usb, "connected to a device that isn't on USB"
    lockdown = FakeLockdown(d.name, d.cls)
    lockdown.device = d
    return lockdown


_sleep = asyncio.sleep


async def quick_sleep(seconds, *args):
    await _sleep(1.01 if seconds == 3 else 0)  # keeps backup timestamps distinct


m.usbmux.list_devices = list_devices
m.create_using_usbmux = connect
m.SpringBoardServicesService = FakeSpringBoard
m.InstallationProxyService = FakeInstallationProxy
o.Headless._load_config = lambda self, quiet=False: self.output_var.set(str(TMP))
o.asyncio.sleep = quick_sleep


def where(d, key):
    r = next(r for r in layout.flatten(d.state) if r["key"] == key)
    return r["page"], r["folder"]


def keys(d):
    return sorted(layout.items_by_key(d.state))


async def test_moves():
    phone = FakeDevice("SERIAL-PHONE1", "Phone One")
    DEVICES[:] = [phone, FakeDevice("SERIAL-WIFI", "Wi-Fi Phone", usb=False)]
    before = keys(phone)
    blood = "org.redcross.blood"

    assert "page 3" in await m.find_app("Red Cross")  # matches the bundle ID
    t = await m.move_apps(["Red Cross"], folder="health", preview=True)
    assert t.startswith("PREVIEW") and phone.writes == 0, t
    t = await m.move_apps(["Red Cross"], folder="health")
    assert "now matches" in t and where(phone, blood) == (1, "Health") and keys(phone) == before, t

    t = await m.undo_last_change()
    assert layout.signature(phone.state) == layout.signature(START), t
    await m.undo_last_change()  # a second undo redoes
    assert where(phone, blood) == (1, "Health")
    await m.undo_last_change()

    phone.state[5].reverse()  # changed on the phone since the last push
    t = await m.undo_last_change()
    assert t.startswith("NEEDS APPROVAL") and phone.writes == 4, t
    phone.state[5].reverse()

    t = await m.move_apps(["Blood Donor"], page=2)
    assert t.startswith("NEEDS APPROVAL") and "to make room" in t, t
    await m.move_apps(["Blood Donor"], page=2, approved=True)
    assert where(phone, blood) == (2, None) and len(phone.state[2]) == 24 and len(phone.state[3]) == 24

    phone.state = copy.deepcopy(START)
    for args in ({"apps": ["p1"], "page": 4}, {"apps": ["nothing"], "page": 4}, {"apps": ["p3.1"], "folder": "zzz"},
                 {"apps": ["p3.1"], "page": 0}, {"apps": ["p3.1"], "page": 40}, {"apps": ["p3.1"], "page": 3},
                 {"apps": ["p3.1"]}):
        t = await m.move_apps(**args)
        assert t.startswith("NOT DONE"), (args, t)

    for args in ({"apps": ["air1"], "folder": "games"}, {"apps": ["dock1"], "page": 4},
                 {"apps": ["p1.1", "p3.1"], "page": 5}):
        t = await m.move_apps(**args)
        assert t.startswith("NEEDS APPROVAL"), (args, t)

    t = await m.create_folder("Banking", ["p3.1", "p4.1"], approved=True)
    names = [it.get("displayName") for it in phone.state[2]]
    assert names[3] == "Banking" and len(names) == 24 and keys(phone) == before, (names, t)
    assert layout.signature(phone.state[:2]) == layout.signature(START[:2])

    await m.move_apps(["pair1", "pair2"], page=5, approved=True)
    assert "Pair" not in [it.get("displayName") for it in phone.state[2]]

    phone.library = {"lib.app": {"CFBundleDisplayName": "Library App"}}
    t = await m.move_apps(["p3.2"], page=5)
    assert t.startswith("NEEDS APPROVAL") and "Library App" in t, t
    phone.library = {}


async def test_devices():
    one, pad = FakeDevice("SERIAL-PHONE1", "Phone One"), FakeDevice("SERIAL-PAD", "My iPad", "iPad")
    DEVICES[:] = [one, pad]
    assert (await m.find_app("Red Cross")).startswith("NOT DONE")  # two attached: ask which
    t = await m.move_apps(["Blood Donor"], page=4, device="ipad")
    assert "My iPad" in t and where(pad, "org.redcross.blood") == (4, None) and len(pad.state[4]) == 25, t
    assert (await m.undo_last_change(device="Phone One")).startswith(("NEEDS APPROVAL", "NOT DONE"))
    DEVICES[:] = [FakeDevice("SERIAL-WIFI", "Wi-Fi Phone", usb=False)]
    assert "attached by USB" in await m.show_layout()

    metrics = {"homeScreenIconColumns": 6, "homeScreenIconRows": 5, "homeScreenIconDockMaxCount": 18.0,
               "homeScreenIconFolderColumns": 4, "homeScreenIconFolderRows": 4, "homeScreenIconMaxPages": 15}
    assert m.device_limits("iPad", metrics) == {"page": 30, "dock": 18, "folder": 16, "pages": 15}
    assert m.device_limits("iPad", {})["page"] == 30
    assert m.used([{"iconType": "custom", "gridSize": "medium"}, {"iconType": "app"}, app("a")]) == 10


async def test_template():
    source = FakeDevice("SERIAL-SOURCE", "Source")
    DEVICES[:] = [source]
    await m.show_layout()  # remembers the source layout

    copy_of = {"bundleIdentifier": "p4.3", "displayIdentifier": "UUID-COPY", "iconLists": [], "iconType": "app"}
    widget = {"bundleIdentifier": "w", "displayIdentifier": "UUID-W", "iconType": "custom", "gridSize": "small"}
    shared = ["dock0", "dock1", "p1.2", "health1", "fun1", "air2", "game1", "p2.3", "p3.5", "p4.3", "p5.1", "p5.2"]
    target_state = [
        [app("dock1"), app("only.a"), app("dock2")],
        [widget, app("p5.1"), folder("Travel", ["only.b", "air2"]), folder("Mine", ["only.c"]), copy_of],
        [app(k) for k in shared[2:] if k not in ("dock1", "dock2", "p5.1", "air2")] + [app("only.d")],
    ]
    target = FakeDevice("SERIAL-TARGET", "Target", state=target_state)
    target.library = {"dock0": {"CFBundleDisplayName": "dock0"}, "lib.only": {"CFBundleDisplayName": "Lib Only"}}
    DEVICES[:] = [target]

    t = await m.arrange_like("source")
    assert t.startswith("NEEDS APPROVAL") and target.writes == 0 and "Lib Only" in t, t
    t = await m.arrange_like("Source", approved=True)
    assert "now matches" in t, t
    rows = {r["key"]: r for r in layout.flatten(target.state)}
    assert [layout.item_key(i) for i in target.state[0]] == ["dock1", "only.a", "dock2"]  # dock untouched
    assert rows["dock0"]["page"] == 1  # in the source dock only: end of page 1
    assert rows["health1"]["folder"] == "Health" and rows["air2"]["folder"] == "Travel"
    assert rows["only.b"]["folder"] == "Travel" and rows["only.c"]["folder"] == "Mine"
    assert rows["UUID-W"]["page"] == 1 and rows["UUID-COPY"]["page"] > 2
    order = [r["key"] for r in layout.flatten(START) if r["key"] in rows and r["key"] not in ("dock0", "dock1", "dock2")]
    assert [k for k in rows if k in order] == order
    assert (await m.arrange_like("Target")).startswith("NOT DONE")
    assert (await m.arrange_like("unknown")).startswith("NOT DONE")

    dock_source = FakeDevice("SERIAL-DOCK", "Dock Source", state=[[app("p3.5"), app("absent"), app("dock1")], []])
    DEVICES[:] = [dock_source]
    await m.show_layout()
    target.state, target.library = copy.deepcopy(target_state), {}
    DEVICES[:] = [target]
    t = await m.arrange_like("Source", dock_like="Dock Source", approved=True)
    assert "missing from the dock: absent" in t and "now matches" in t, t
    assert [layout.item_key(i) for i in target.state[0]] == ["p3.5", "dock1"]


async def main():
    for test in (test_moves, test_devices, test_template):
        await test()
        print(f"{test.__name__}: pass")


if __name__ == "__main__":
    asyncio.run(main())
