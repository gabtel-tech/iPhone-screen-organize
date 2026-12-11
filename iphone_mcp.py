"""MCP server: move apps around the home screen of the iPhone or iPad attached by USB.

Register with Claude Code:
    claude mcp add --scope user ios-home-screen -- <venv>/bin/python <this folder>/iphone_mcp.py

Reuses the connection, backup, push-and-verify and log code of iphone_organizer.py. Every change is
backed up per device first. There is no tool that deletes apps.
"""

import asyncio
import copy
import difflib
import plistlib
import re

from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from pymobiledevice3 import usbmux
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.installation_proxy import InstallationProxyService
from pymobiledevice3.services.springboard import SpringBoardServicesService

import layout
from iphone_organizer import Headless, ts

PROTECTED_PAGE = 1
PAIR_TIMEOUT = 30
TEMPLATE_PAGES = 2  # a template keeps these pages as they are. Later pages close up.
WIDGET_SLOTS = {"small": 4, "medium": 8, "large": 16, "extraLarge": 32}
# System apps that aren't tagged hidden but never appear on the home screen.
NEVER_SHOWN = {"com.apple.TVRemoteApp", "com.apple.FTMInternal", "com.apple.GradientPoster", "com.apple.sidecar",
               "com.apple.PreviewShell", "com.apple.appleseed.FeedbackAssistant", "com.apple.webapp"}
# Used only for values the device doesn't report itself.
FALLBACK = {
    "iPhone": {"page": layout.PAGE_SLOTS, "dock": layout.DOCK_SLOTS, "folder": layout.FOLDER_PAGE_SLOTS,
               "pages": layout.MAX_PAGES},
    "iPad": {"page": 30, "dock": 15, "folder": 16, "pages": layout.MAX_PAGES},
}


class NotDone(Exception):
    """The request can't be carried out as given. The message is returned to the assistant."""


# ---------- layout edits (no device access) ----------

def norm(s: str | None) -> str:
    return re.sub(r"[\W_]+", "", (s or "").lower())


def device_limits(device_class: str, metrics: dict) -> dict:
    base = FALLBACK.get(device_class, FALLBACK["iPhone"])

    def value(*keys):
        n = 1
        for k in keys:
            n *= int(metrics.get(k) or 0)
        return n

    return {
        "page": value("homeScreenIconColumns", "homeScreenIconRows") or base["page"],
        "dock": value("homeScreenIconDockMaxCount") or base["dock"],
        "folder": value("homeScreenIconFolderColumns", "homeScreenIconFolderRows") or base["folder"],
        "pages": value("homeScreenIconMaxPages") or base["pages"],
    }


def slots(item: dict) -> int:
    if layout.kind_of(item) != "Widget" or is_copy(item):
        return 1
    return WIDGET_SLOTS.get(item.get("gridSize"), WIDGET_SLOTS["small"])


def is_copy(item: dict) -> bool:
    """A second icon for an app that already has one. iOS lists it with its own ID, no name and no size."""
    return item.get("iconType") == "app"


def label(item: dict) -> str:
    return item.get("displayName") or (f"(second icon: {item.get('bundleIdentifier')})" if is_copy(item) else "(widget)")


def used(page: list) -> int:
    return sum(slots(it) for it in page)


def place(page: int, folder: str | None = None) -> str:
    where = "the dock" if page == 0 else f"page {page}"
    return f"folder '{folder}' on {where}" if folder else where


def find_apps(state: list, query: str) -> list[dict]:
    """Rows matching a name or bundle ID. An exact match hides partial ones."""
    rows = [r for r in layout.flatten(state) if r["kind"] == "App"]
    q = norm(query)
    if not q:
        return []
    return ([r for r in rows if query in (r["key"], r["bundle_id"])]
            or [r for r in rows if norm(r["name"]) == q]
            or [r for r in rows if q in norm(r["name"]) or q in norm(r["bundle_id"])])


def describe(r: dict) -> str:
    return f"{r['name']} ({r['key']}), {place(0 if r['page'] == 'Dock' else r['page'], r['folder'])}"


def one_app(state: list, query: str) -> dict:
    hits = find_apps(state, query)
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise NotDone(f"'{query}' matches {len(hits)} apps. Ask which one, then pass its ID:\n"
                      + "\n".join(f"- {describe(r)}" for r in hits))
    names = [r["name"] for r in layout.flatten(state) if r["kind"] == "App"]
    close = difflib.get_close_matches(query, names, n=5, cutoff=0.5)
    raise NotDone(f"No app matching '{query}' is on the home screen (it may be only in the App Library)."
                  + (f" Similar names: {', '.join(close)}." if close else ""))


def find_folders(state: list, name: str) -> list[tuple[int, dict]]:
    folders = [(pi, it) for pi, page in enumerate(state) for it in page if layout.is_folder(it)]
    q = norm(name)
    return ([f for f in folders if norm(f[1]["displayName"]) == q]
            or [f for f in folders if q and q in norm(f[1]["displayName"])])


def one_folder(state: list, name: str) -> tuple[int, dict]:
    hits = find_folders(state, name)
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise NotDone(f"'{name}' matches {len(hits)} folders. Ask which one: "
                      + "; ".join(place(pi, it["displayName"]) for pi, it in hits))
    every = [it["displayName"] for page in state for it in page if layout.is_folder(it)]
    raise NotDone(f"There is no folder matching '{name}'. Folders: {', '.join(every) or 'none'}.")


def take(state: list, keys: list[str]) -> list[dict]:
    """Remove apps from the state in place and return their items. Empty folders are dropped."""
    items = layout.items_by_key(state)
    state[:] = layout.without(state, set(keys))
    return [items[k] for k in keys]


def make_room(state: list, page: int, limits: dict, came_from: list[int], keep: set) -> list[str]:
    """Move loose apps off an overfull page to pages with room. Returns a description of each move."""
    moves = []
    while used(state[page]) > limits["page"]:
        spare = [it for it in state[page]
                 if layout.kind_of(it) == "App" and not layout.is_folder(it) and layout.item_key(it) not in keep]
        if not spare:
            raise NotDone(f"Page {page} is full and has no loose app that could move to another page.")
        later = [p for p in range(1, len(state)) if p > page]
        earlier = [p for p in range(1, len(state)) if p < page]
        dest = next((p for p in [*came_from, *later, *earlier]
                     if p not in (0, page, PROTECTED_PAGE) and used(state[p]) < limits["page"]), None)
        if dest is None:
            if len(state) - 1 >= limits["pages"]:
                raise NotDone(f"Page {page} is full and so is every other page.")
            state.append([])
            dest = len(state) - 1
        item = spare[-1]
        state[page] = [it for it in state[page] if it is not item]
        state[dest].append(item)
        moves.append(f"{item.get('displayName')} would move from page {page} to page {dest} to make room.")
    return moves


def taken_out(rows: list[dict], target: str | None, several: bool) -> list[str]:
    """Reasons to check with the user before taking these apps from where they are."""
    out = [f"{r['name']} is already in the folder '{r['folder']}' on page {r['page']}." for r in rows
           if r["folder"] and r["folder"] != target]
    out += [f"{r['name']} is in the dock, which stays as it is unless the user asks to change it." for r in rows
            if r["page"] == "Dock"]
    if several:
        out += [f"{r['name']} is on page {PROTECTED_PAGE}, which is off limits unless the user named it."
                for r in rows if r["page"] == PROTECTED_PAGE and not r["folder"]]
    return out


def pages_of(rows: list[dict]) -> list[int]:
    return [r["page"] for r in rows if r["page"] != "Dock" and not r["folder"]]


def plan_move(state: list, apps: list[str], folder: str | None, page: int | None, limits: dict):
    """Returns (new_state, done, concerns)."""
    if (folder is None) == (page is None):
        raise NotDone("Give either a folder or a page, not both.")
    rows = list({r["key"]: r for r in (one_app(state, a) for a in apps)}.values())
    new = copy.deepcopy(state)
    if folder is not None:
        pi, target = one_folder(new, folder)
        name = target["displayName"]
        inside = {layout.item_key(m) for sub in target["iconLists"] for m in sub}
        rows = [r for r in rows if r["key"] not in inside]
        if not rows:
            raise NotDone(f"Already in {place(pi, name)}. Nothing to change.")
        items = take(new, [r["key"] for r in rows])
        lists = one_folder(new, name)[1]["iconLists"]  # take() rebuilt the folder
        for it in items:
            if len(lists[-1]) >= limits["folder"]:
                lists.append([])
            lists[-1].append(it)
        where, concerns = place(pi, name), taken_out(rows, name, len(apps) > 1)
    else:
        if not 0 <= page < len(new):
            raise NotDone(f"There is no page {page}. Pages are 1 to {len(new) - 1}, and 0 is the dock.")
        rows = [r for r in rows if r["folder"] or (0 if r["page"] == "Dock" else r["page"]) != page]
        if not rows:
            raise NotDone(f"Already on {place(page)}. Nothing to change.")
        keys = [r["key"] for r in rows]
        new[page] += take(new, keys)
        concerns = taken_out(rows, None, len(apps) > 1)
        if page == 0 and len(new[0]) > limits["dock"]:
            raise NotDone(f"The dock holds {limits['dock']} items and would have {len(new[0])}. "
                          "Ask which one should come out.")
        if page:
            concerns += make_room(new, page, limits, pages_of(rows), set(keys))
        where = place(page)
    return tidy(new), [f"{describe(r)} -> {where}" for r in rows], concerns


def plan_folder(state: list, name: str, apps: list[str], after: str | None, limits: dict):
    """New folder right after `after`, or after the last folder that isn't on the protected page."""
    if any(norm(it["displayName"]) == norm(name) for page in state for it in page if layout.is_folder(it)):
        raise NotDone(f"A folder called '{name}' already exists. Use move_apps to add to it.")
    if not apps:
        raise NotDone("A folder needs at least one app.")
    rows = list({r["key"]: r for r in (one_app(state, a) for a in apps)}.values())
    new = copy.deepcopy(state)
    if after:
        one_folder(new, after)
    items = take(new, [r["key"] for r in rows])
    if after:
        page, anchor = one_folder(new, after)
    else:
        page, anchor = next(((pi, it) for pi in range(len(new) - 1, PROTECTED_PAGE, -1)
                             for it in reversed(new[pi]) if layout.is_folder(it)), (None, None))
    if page is None:
        page, index = min(PROTECTED_PAGE + 1, len(new)), 0
        if page == len(new):
            new.append([])
    else:
        index = next(i for i, it in enumerate(new[page]) if it is anchor) + 1
    n = limits["folder"]
    new[page].insert(index, {"displayName": name, "listType": "folder",
                             "iconLists": [items[i:i + n] for i in range(0, len(items), n)]})
    concerns = taken_out(rows, None, True)
    if page == 0:
        raise NotDone("New folders can't go in the dock with this tool.")
    concerns += make_room(new, page, limits, pages_of(rows), set())
    done = [f"New {place(page, name)}" + (f", right after '{anchor['displayName']}'" if anchor else "")]
    return tidy(new), done + [describe(r) + f" -> '{name}'" for r in rows], concerns


def pack(items: list, limits: dict) -> list:
    pages = []
    for it in items:
        if not pages or used(pages[-1]) + slots(it) > limits["page"]:
            pages.append([])
        pages[-1].append(it)
    return pages


def plan_template(state: list, template: list, limits: dict, library: list):
    """Arrange `state` like `template`, another device's layout. Only apps installed here are placed.

    The device's own dock is never changed. An app in the template's dock but not in this one goes at the end
    of page 1. The first TEMPLATE_PAGES pages keep their template page. Later apps keep the template's order
    but close up. Apps the template lacks go on their own pages at the end, except that one already in a
    folder with the same name as a template folder stays in it. `library` is the apps that are only in the
    App Library: iOS puts them back on a page after any change, so they are placed like the rest."""
    items = {k: it for k, it in layout.items_by_key([*state, library]).items() if layout.kind_of(it) == "App"}
    docked = set(layout.items_by_key(state[:1]))
    shared, skipped = set(), 0

    def folder(name, members):
        n = limits["folder"]
        return {"displayName": name, "listType": "folder",
                "iconLists": [members[i:i + n] for i in range(0, len(members), n)]}

    def here(members):
        nonlocal skipped
        keys = [layout.item_key(m) for m in members if layout.kind_of(m) == "App"]
        found = [k for k in keys if k in items]
        skipped += len(keys) - len(found)
        shared.update(found)
        return [items[k] for k in found if k not in docked]

    arranged, folders = [], {}
    for page in template:
        arranged.append([])
        for it in page:
            if layout.is_folder(it):
                members = here([m for sub in it["iconLists"] for m in sub])
                if members:
                    f = folders[norm(it["displayName"])] = folder(it["displayName"], members)
                    arranged[-1].append(f)
            else:
                arranged[-1] += here([it])
    if not shared:
        raise NotDone("The two devices have no apps in common.")

    extras, names, widgets = [], [], []
    for pi, page in enumerate([*state[1:], library], start=1):
        for it in page:
            if layout.is_folder(it):
                left = [m for sub in it["iconLists"] for m in sub if layout.item_key(m) not in shared]
                same = folders.get(norm(it["displayName"]))
                if left and same:
                    same.update(folder(same["displayName"], [m for sub in same["iconLists"] for m in sub] + left))
                    names += [f"{m.get('displayName')} (stays in '{same['displayName']}')" for m in left]
                elif left:
                    extras.append(folder(it["displayName"], left))
                    names += [m.get("displayName") or "?" for m in left]
            elif is_copy(it):
                extras.append(it)
                names.append(label(it))
            elif layout.kind_of(it) == "Widget":
                widgets.append((pi, it))
            elif layout.item_key(it) not in shared:
                extras.append(it)
                names.append(it.get("displayName") or "?")

    arranged += [[] for _ in range(TEMPLATE_PAGES + 1 - len(arranged))]
    for pi, it in reversed(widgets):
        (arranged[pi] if pi <= TEMPLATE_PAGES else extras).insert(0, it)
    arranged[1] += [m for it in arranged[0] for m in
                    ([x for sub in it["iconLists"] for x in sub] if layout.is_folder(it) else [it])]
    new, spill = [state[0]], []
    for page in arranged[1:TEMPLATE_PAGES + 1]:
        over = []
        while used(page) > limits["page"]:
            i = max(i for i, it in enumerate(page) if slots(it) == 1)
            over.insert(0, page.pop(i))
        new.append(page)
        spill += over
    flow = spill + [it for page in arranged[TEMPLATE_PAGES + 1:] for it in page]
    end = pack(flow, limits) + pack(extras, limits)
    if len(new) + len(end) - 1 > limits["pages"]:
        end = pack(flow + extras, limits)
    new = tidy(new + end)

    done = ["The dock stays as it is.",
            f"{len(shared)} apps are on both devices and follow the template.",
            f"{skipped} template apps aren't on this device and are skipped.",
            f"{len(names)} apps are only on this device" + (f": {', '.join(names)}." if names else "."),
            f"Pages: {len(state) - 1} now, {len(new) - 1} after."]
    if library:
        done.append(f"{len(library)} of these apps are only in the App Library now. iOS puts such apps back on the "
                    f"home screen, so they get a place too: {names_of(library)}.")
    if widgets:
        done.append(f"{len(widgets)} widgets stay on this device. Check their placement afterwards.")
    concerns = ["This rearranges the whole home screen."]
    if len(new) - 1 > limits["pages"]:
        concerns.append(f"Apps past page {limits['pages']} will show only in the App Library.")
    return new, done, concerns


def with_dock(state: list, library: list, dock: list) -> tuple[list, list, list[str]]:
    """Give the state another device's dock. Returns (state, library, notes). Apps leaving the dock go to page 1,
    where plan_template then finds them a place."""
    items = layout.items_by_key([*state, library])
    wanted = layout.items_by_key([dock])
    keys = [k for k in wanted if k in items]
    if not keys:
        raise NotDone("None of the apps in that dock are on this device.")
    out = [it for it in state[0] if layout.is_folder(it) or layout.item_key(it) not in keys]
    new = layout.without(state, set(keys))
    new[0] = [items[k] for k in keys]
    if len(new) == 1:
        new.append([])
    new[1] = new[1] + layout.without([out], set(keys))[0]
    notes = [f"The dock changes from {names_of(state[0])} to {names_of(new[0])}."]
    missing = [label(it) for k, it in wanted.items() if k not in items]
    if missing:
        notes.append(f"Not on this device, so missing from the dock: {', '.join(missing)}.")
    return new, [it for it in library if layout.item_key(it) not in keys], notes


def names_of(items: list) -> str:
    return ", ".join(label(it) for it in items)


def render(state: list) -> str:
    out = []
    for pi, page in enumerate(state):
        out.append(f"\n{'Dock' if pi == 0 else f'Page {pi}'} ({used(page)} slots used)")
        for it in page:
            if layout.is_folder(it):
                names = [m.get("displayName") or "?" for sub in it["iconLists"] for m in sub]
                out.append(f"  [{it['displayName']}] {', '.join(names)}")
        out.append("  " + ", ".join(label(it) for it in page if not layout.is_folder(it)))
    return "\n".join(out)


def tidy(state: list) -> list:
    return [state[0]] + [p for p in state[1:] if p]


# ---------- device ----------

class Device(Headless):
    """The organizer's operations on one USB-attached device. Never prints: stdout carries MCP traffic."""

    def __init__(self, wanted: str | None):
        self.lines: list[str] = []
        self.wanted = wanted
        self.serial = None
        super().__init__(assume_yes=False)

    def log(self, msg: str):
        self.lines.append(msg)
        self.log_file.write(f"{ts()}  {msg}\n")
        self.log_file.flush()

    async def _open(self, serial: str):
        return await create_using_usbmux(serial=serial, connection_type="USB", pair_timeout=PAIR_TIMEOUT)

    async def _choose(self) -> str:
        serials = [d.serial for d in await usbmux.list_devices() if d.is_usb]
        if not serials:
            raise NotDone("No iPhone or iPad is attached by USB. Plug it in, unlock it and tap Trust if asked. "
                          "Devices on Wi-Fi are ignored on purpose.")
        if len(serials) == 1 and not self.wanted:
            return serials[0]
        found = []
        for s in serials:
            lockdown = await self._open(s)
            try:
                info = lockdown.short_info
            finally:
                await lockdown.close()
            found.append((s, info.get("DeviceName") or "?", info.get("DeviceClass") or "?"))
        hits = [f for f in found if self.wanted and norm(self.wanted) in (norm(f[1]), norm(f[2]))]
        if len(hits) == 1:
            return hits[0][0]
        listing = ", ".join(f"{n} ({c})" for _, n, c in found)
        raise NotDone(f"Attached by USB: {listing}. " + (f"'{self.wanted}' doesn't pick out one of them."
                                                         if self.wanted else "Ask which one, then pass it as device."))

    async def _connect(self):
        self.serial = self.serial or await self._choose()
        lockdown = await self._open(self.serial)
        info = lockdown.short_info
        self.name, self.device_class = info.get("DeviceName"), info.get("DeviceClass") or "iPhone"
        self.log(f"Connected: {self.name} ({info.get('ProductType')}), iOS {info.get('ProductVersion')}")
        return lockdown, SpringBoardServicesService(lockdown)

    async def read(self) -> list:
        lockdown, sb = await self._connect()
        try:
            state = await sb.get_icon_state()
            try:
                metrics = await sb.get_homescreen_icon_metrics()
            except Exception as e:
                self.log(f"The device didn't report its grid size ({type(e).__name__}). Using defaults.")
                metrics = {}
            on_screen = layout.items_by_key(state)
            installed = await InstallationProxyService(lockdown).get_apps(application_type="Any")
            self.library = [
                {"bundleIdentifier": k, "displayIdentifier": k,
                 "displayName": v.get("CFBundleDisplayName") or v.get("CFBundleName") or k}
                for k, v in installed.items()
                if k not in on_screen and k not in NEVER_SHOWN and not {"hidden", "SBInternalAppTag"} & set(v.get("SBAppTags") or [])]
        finally:
            await lockdown.close()
        self.limits = device_limits(self.device_class, metrics if isinstance(metrics, dict) else {})
        # A page that already holds more than the reported grid proves the report too low.
        self.limits["page"] = max([self.limits["page"], *(len(p) for p in state[1:])])
        self.limits["dock"] = max(self.limits["dock"], len(state[0]))
        self.log(f"Limits: {self.limits}")
        self._remember(state)
        return state

    def _remember(self, state: list):
        """Keep this device's latest layout, so it can be a template when it isn't attached."""
        (self._dir("templates") / f"{norm(self.name)}.plist").write_bytes(plistlib.dumps(
            {"name": self.name, "serial": self.serial, "saved": ts(), "state": state}, fmt=plistlib.FMT_BINARY))

    def template(self, name: str) -> dict:
        saved = [plistlib.loads(f.read_bytes()) for f in sorted(self._dir("templates").glob("*.plist"))]
        hit = next((t for t in saved if norm(t["name"]) == norm(name)), None)
        if not hit:
            raise NotDone(f"No saved layout for '{name}'. Saved: {', '.join(t['name'] for t in saved) or 'none'}. "
                          "Attach that device and run show_layout once to save it.")
        if hit["serial"] == self.serial:
            raise NotDone(f"{hit['name']} is the attached device. Attach the one to rearrange.")
        return hit

    def _backup(self, state: list, tag: str):
        if tag == "after-push":
            self._remember(state)
        return super()._backup(state, f"{tag}-{self.serial[-8:]}")

    def newest(self, tag: str):
        return max(self._dir("backups").glob(f"*-icon_state-{tag}-{self.serial[-8:]}.plist"), default=None)

    async def write(self, before: list, new_state: list) -> str:
        start = len(self.lines)
        self._backup(before, "before-push")
        await self._push(new_state, [])
        return "\n".join(line for line in self.lines[start:] if not line.startswith("Use Restore Backup"))


# ---------- tools ----------

mcp = MCPServer("ios-home-screen", instructions=(
    "Rearranges the home screen of the iPhone or iPad attached to this Mac by USB. A clear request such as "
    "'move X to the Y folder' is the go-ahead to do it. When a tool answers NEEDS APPROVAL, show the user the "
    "reasons and call it again with approved=true only after they say yes. Apps can't be deleted here."))
lock = asyncio.Lock()
READ = ToolAnnotations(read_only_hint=True)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False)


async def with_device(device: str | None, work) -> str:
    async with lock:
        d = None
        try:
            d = Device(device)
            return await work(d)
        except NotDone as e:
            return f"NOT DONE. {e}"
        except Exception as e:
            if d:
                d.log(f"ERROR: {type(e).__name__}: {e}")
            return (f"ERROR: {type(e).__name__}: {e}\nCheck that the device is unlocked and trusts this Mac. "
                    "If this happened during a change, look at the layout before trying again.")
        finally:
            if d:
                d.close()


async def change(d: Device, plan, preview: bool, approved: bool) -> str:
    before = await d.read()
    new, done, concerns = plan(before, d.limits)
    if d.library:
        concerns.append("iOS will also put these App Library-only apps back on a page: " + names_of(d.library) + ".")
    text = f"{d.name}:\n" + "\n".join(f"- {line}" for line in done)
    if concerns:
        text += "\nAlso:\n" + "\n".join(f"- {c}" for c in concerns)
    if preview:
        return f"PREVIEW ONLY, nothing changed. {text}"
    if concerns and not approved:
        return f"NEEDS APPROVAL, nothing changed. {text}"
    return f"{text}\n{await d.write(before, new)}"


@mcp.tool(annotations=READ)
async def show_layout(device: str | None = None) -> str:
    """List every page, folder and app on the attached iPhone or iPad's home screen."""
    async def work(d):
        state = await d.read()
        return (f"{d.name} ({d.device_class}). Holds {d.limits['page']} icons a page, {d.limits['dock']} in the dock, "
                f"{d.limits['pages']} pages.\n{render(state)}"
                + (f"\n\nOnly in the App Library: {names_of(d.library)}" if d.library else ""))
    return await with_device(device, work)


@mcp.tool(annotations=READ)
async def find_app(name: str, device: str | None = None) -> str:
    """Find where an app is. Matches its name or its bundle ID, so 'Red Cross' finds Blood Donor
    (org.redcross.blood)."""
    async def work(d):
        hits = find_apps(await d.read(), name)
        return "\n".join(describe(r) for r in hits) or f"No app matching '{name}' is on {d.name}'s home screen."
    return await with_device(device, work)


@mcp.tool(annotations=WRITE)
async def move_apps(apps: list[str], folder: str | None = None, page: int | None = None, preview: bool = False,
                    approved: bool = False, device: str | None = None) -> str:
    """Move apps into an existing folder or onto a page (0 is the dock), then check the result on the device.

    apps: names or IDs. folder: full or partial folder name. Give folder or page, not both.
    preview: report what would happen without changing anything.
    approved: true only after the user has agreed to the points in a NEEDS APPROVAL answer.
    device: name or type, needed only if more than one device is attached."""
    return await with_device(device, lambda d: change(
        d, lambda s, lim: plan_move(s, apps, folder, page, lim), preview, approved))


@mcp.tool(annotations=WRITE)
async def create_folder(name: str, apps: list[str], after: str | None = None, preview: bool = False,
                        approved: bool = False, device: str | None = None) -> str:
    """Create a folder holding these apps. It goes right after the last folder that isn't on page 1,
    unless `after` names another folder. preview, approved and device work as in move_apps."""
    return await with_device(device, lambda d: change(
        d, lambda s, lim: plan_folder(s, name, apps, after, lim), preview, approved))


@mcp.tool(annotations=WRITE)
async def arrange_like(template: str, dock_like: str | None = None, approved: bool = False,
                       device: str | None = None) -> str:
    """Arrange the attached device's whole home screen like another device's, for example make a new phone
    look like the old one. The dock is left alone. Apps are never installed or deleted. The first call changes nothing and returns the
    planned pages: show them to the user, and pass approved=true only after they agree.

    template: name of the device to copy. Its layout as last seen by this server is used, so if that device is
    attached too, run show_layout on it first to refresh it.
    dock_like: only if the user asks to change the dock: name of the device whose dock to copy.
    device: the device to rearrange, needed only if more than one is attached."""
    async def work(d):
        before = await d.read()
        t = d.template(template)
        state, library, dock_notes = before, d.library, []
        if dock_like:
            state, library, dock_notes = with_dock(before, library, d.template(dock_like)["state"][0])
        new, done, concerns = plan_template(state, t["state"], d.limits, library)
        if dock_notes:
            done[0:1] = dock_notes
        text = (f"{d.name}, arranged like {t['name']} (layout saved {t['saved']}):\n"
                + "\n".join(f"- {line}" for line in done + concerns))
        if not approved:
            return f"NEEDS APPROVAL, nothing changed. {text}\n{render(new)}"
        return f"{text}\n{await d.write(before, new)}"
    return await with_device(device, work)


@mcp.tool(annotations=WRITE)
async def undo_last_change(approved: bool = False, device: str | None = None) -> str:
    """Put back the layout from before the last change made by this server. Calling it again redoes the change.
    approved: true only after the user agreed to lose changes made since."""
    async def work(d):
        live = await d.read()
        before, after = d.newest("before-push"), d.newest("after-push")
        if not before:
            raise NotDone(f"There is no earlier change to undo on {d.name}.")
        if not approved and not (after and after.name[:15] >= before.name[:15] and
                                 layout.signature(plistlib.loads(after.read_bytes())) == layout.signature(live)):
            return (f"NEEDS APPROVAL, nothing changed. {d.name}'s layout has changed since that push. Undoing puts "
                    f"back the whole layout saved at {before.name[:15]}, so later changes would be lost.")
        old = plistlib.loads(before.read_bytes())
        added = [it for k, it in layout.items_by_key(live).items() if k not in layout.items_by_key(old)]
        note = f"\nNot in the old layout, so iOS picks their place: {names_of(added)}." if added else ""
        return f"{d.name}: restoring {before}{note}\n{await d.write(live, old)}"
    return await with_device(device, work)


if __name__ == "__main__":
    mcp.run()
