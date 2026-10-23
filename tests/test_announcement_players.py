"""The announcement players: one per room, and one action reaches every room ONCE.

Retiring the Snapcast announcement clients removes Music Assistant's
"MA ... Announcement" players, which the panic and door automations target. The
replacement players must:

  1. exist for each enabled announcement target only, named by room
     ("MA Kitchen Announcement" -> "Kitchen announcements"), shown, a bullhorn;
  2. turn one action aimed at several of them -- Ctrlable Pro makes that one
     play_media call per player, at the same moment -- into ONE multi-room
     announcement, so the voice bus starts every room on the same sample;
  3. keep different media apart, and a failure from not wedging the caller;
  4. set a room's level and stop it through the announcement service.

Runs the real media_player.py against stand-in Home Assistant modules (HA is not
installed here); the platform has no HA logic of its own worth simulating.

    python3 tests/test_announcement_players.py
"""
import asyncio
import enum
import importlib.util
import pathlib
import sys
import types

PKG = pathlib.Path(__file__).resolve().parents[1] / "custom_components" / "ctrlable_snapcast_tts"
fails = 0


def check(cond, what):
    global fails
    if not cond:
        fails += 1
        print("FAIL:", what)


def mod(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    sys.modules[name] = m
    return m


class Feature(enum.IntFlag):
    PLAY_MEDIA = 1
    MEDIA_ANNOUNCE = 2
    VOLUME_SET = 4
    STOP = 8
    BROWSE_MEDIA = 16


class State(str, enum.Enum):
    IDLE = "idle"
    PLAYING = "playing"


class Entity:
    hass = None
    entity_id = "media_player.x"

    def async_write_ha_state(self):
        pass

    def __getattr__(self, name):            # HA's entity properties read the _attr_ fields
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self, "_attr_" + name)


mod("homeassistant")
mod("homeassistant.components")
mod("homeassistant.components.media_player", MediaPlayerEntity=Entity, MediaPlayerEntityFeature=Feature,
    MediaPlayerState=State, async_process_play_media_url=lambda hass, u: u if u.startswith("http") else "http://ha:8123" + u)
mod("homeassistant.components.media_source", is_media_source_id=lambda m: m.startswith("media-source://"),
    async_resolve_media=None)
sys.modules["homeassistant.components"].media_source = sys.modules["homeassistant.components.media_source"]
mod("homeassistant.config_entries", ConfigEntry=object)
mod("homeassistant.core", HomeAssistant=object)
mod("homeassistant.helpers")
mod("homeassistant.helpers.entity_platform", AddEntitiesCallback=object)


class RegEntry:
    def __init__(self, entity_id, area_id=None, options=None):
        self.entity_id, self.area_id, self.options = entity_id, area_id, options or {}


class EntityReg:
    """Stand-in for the entity registry: area and per-domain options, as HA keeps them."""

    def __init__(self):
        self.entries, self.updates = {}, []

    def async_get(self, entity_id):
        return self.entries.get(entity_id)

    def async_update_entity(self, entity_id, **kw):
        self.updates.append((entity_id, kw))
        self.entries[entity_id].area_id = kw.get("area_id", self.entries[entity_id].area_id)

    def async_update_entity_options(self, entity_id, domain, opts):
        self.entries[entity_id].options[domain] = dict(opts)


ENTITY_REG, AREAS = EntityReg(), {"showroom", "kitchen"}
mod("homeassistant.helpers.entity_registry", async_get=lambda hass: ENTITY_REG)
mod("homeassistant.helpers.area_registry",
    async_get=lambda hass: types.SimpleNamespace(async_get_area=lambda a: a if a in AREAS else None))
sys.modules["homeassistant.helpers"].entity_registry = sys.modules["homeassistant.helpers.entity_registry"]
sys.modules["homeassistant.helpers"].area_registry = sys.modules["homeassistant.helpers.area_registry"]
mod("cst").__path__ = [str(PKG)]
for name in ("const",):
    spec = importlib.util.spec_from_file_location("cst." + name, PKG / (name + ".py"))
    m = importlib.util.module_from_spec(spec)
    sys.modules["cst." + name] = m
    spec.loader.exec_module(m)
mod("cst.services", _source_host=lambda hass: "ha")
check((PKG / "media_player.py").exists(), "there must be a media_player platform")
check("media_player" in sys.modules["cst.const"].PLATFORMS, "and it must be set up")
if fails:
    print(f"{fails} failed")
    sys.exit(1)
spec = importlib.util.spec_from_file_location("cst.media_player", PKG / "media_player.py")
mp = importlib.util.module_from_spec(spec)
sys.modules["cst.media_player"] = mp
spec.loader.exec_module(mp)

CLIENTS = [
    {"id": "snapclient-announcement-1#11", "name": "MA Kitchen Announcement", "enabled": True},
    {"id": "snapclient-annoucement-3#13", "name": "MA Master Bedroom Announcement", "enabled": True},
    {"id": "squeezebox-bedroom1-announcement", "name": "", "enabled": True},
    {"id": "snapclient-announcement-8#18", "name": "MA Terrace 2 Announcement", "enabled": False},
    {"id": "snapclient1", "name": "MA Kitchen", "enabled": False},
]


class Client:
    def __init__(self):
        self.calls = []
        self.fail = False

    async def get_clients(self):
        return CLIENTS

    async def get_voicebus(self):
        return {"snapclient-announcement-1#11": {"volume": 9}}

    async def announce_multi(self, ids, url, source_host, volume, volumes=None):
        self.calls.append(("announce", list(ids), url))
        self.volumes = volumes
        await asyncio.sleep(0.05)
        if self.fail:
            raise RuntimeError("service down")
        return []

    async def set_client_volume(self, cid, v):
        self.calls.append(("volume", cid, v))

    async def stop_client(self, cid):
        self.calls.append(("stop", cid))


class Hass:
    def __init__(self, client):
        self.data = {"ctrlable_snapcast_tts": {"e1": {"client": client}}}

    def async_create_task(self, coro):
        return asyncio.get_running_loop().create_task(coro)


class Entry:
    entry_id = "e1"

    def __init__(self, data):
        self.data = data


async def main():
    client = Client()
    hass = Hass(client)
    added = []
    await mp.async_setup_entry(hass, Entry({}), lambda ents: added.extend(ents))
    for e in added:
        e.hass = hass

    print("1. one player per enabled target, named by room")
    names = sorted(e.name for e in added)
    check(names == ["Bedroom 1 announcements", "Kitchen announcements", "Master Bedroom announcements"],
          "players: %r" % names)
    check(all(e.icon == "mdi:bullhorn" and not getattr(e, "_attr_entity_registry_visible_default", True) is False
              for e in added), "a bullhorn, shown")
    check(all(e.supported_features & Feature.MEDIA_ANNOUNCE and e.supported_features & Feature.PLAY_MEDIA
              for e in added), "they take announcements")
    kitchen = next(e for e in added if e.name.startswith("Kitchen"))
    check(kitchen.volume_level == 0.09, "the kitchen's level from its voice bus: %r" % kitchen.volume_level)
    other = []
    await mp.async_setup_entry(hass, Entry({"satellites": "atoms3r-echo"}), lambda ents: other.extend(ents))
    check(not other, "an entry for named satellites makes no second set of players")

    print("2. one action to every room -> one multi-room announcement")
    url = "/api/tts_proxy/abc.mp3"
    await asyncio.gather(*(e.async_play_media("music", url, announce=True) for e in added))
    ann = [c for c in client.calls if c[0] == "announce"]
    check(len(ann) == 1, "exactly one announcement, got %d: %r" % (len(ann), ann))
    if ann:
        check(sorted(ann[0][1]) == sorted(e._cid for e in added), "naming every room: %r" % ann[0][1])
        check(ann[0][2] == "http://ha:8123" + url, "at an address the service can fetch: %r" % ann[0][2])
    check(all(e.state == State.IDLE for e in added), "idle once it has played")

    print("2b. a level per player for this announcement: extra.volume, in the same one call")
    client.calls.clear()
    await asyncio.gather(added[0].async_play_media("music", "http://x/v.mp3", extra={"volume": 0.2}),
                         added[1].async_play_media("music", "http://x/v.mp3"))
    ann = [c for c in client.calls if c[0] == "announce"]
    check(len(ann) == 1, "still one announcement: %r" % ann)
    check(getattr(client, "volumes", None) == {added[0]._cid: 20}, "levels: %r" % getattr(client, "volumes", None))
    check(not [c for c in client.calls if c[0] == "volume"], "and no standing level change: %r" % client.calls)

    print("3. different media stay apart; a failure does not wedge the caller")
    client.calls.clear()
    await asyncio.gather(added[0].async_play_media("music", "http://x/a.mp3"),
                         added[1].async_play_media("music", "http://x/b.mp3"))
    check(len([c for c in client.calls if c[0] == "announce"]) == 2, "two media, two announcements")
    client.fail = True
    try:
        await asyncio.wait_for(added[0].async_play_media("music", "http://x/c.mp3"), 2)
    except asyncio.TimeoutError:
        check(False, "a failed announcement must return, not hang")
    client.fail = False
    client.calls.clear()
    await added[0].async_play_media("music", "http://x/a.mp3")
    check(len(client.calls) == 1, "and the next one goes out: %r" % client.calls)

    print("4. level and stop")
    client.calls.clear()
    await kitchen.async_set_volume_level(0.14)
    await kitchen.async_media_stop()
    check(client.calls == [("volume", "snapclient-announcement-1#11", 14), ("stop", "snapclient-announcement-1#11")],
          "calls: %r" % client.calls)
    check(kitchen.volume_level == 0.14, "level remembered")

    print("5. a Sonos player lands in its room, once, never over a person")
    # The service's target list as GET /snapcast/clients gives it for a Sonos
    # target added in the Hardware Manager (2026-10-22): area_id carried.
    CLIENTS.append({"id": "sonos-rincon-38420bd4040401400", "name": "Showroom Announcement",
                    "enabled": True, "area_id": "showroom"})
    CLIENTS.append({"id": "sonos-rincon-542a1b56c54c01400", "name": "Office Announcement",
                    "enabled": True, "area_id": "office"})
    sonos = []
    await mp.async_setup_entry(hass, Entry({}), lambda ents: sonos.extend(ents))
    by = {e._cid: e for e in sonos}
    for e in sonos:
        e.hass, e.entity_id = hass, "media_player." + e._cid.replace("-", "_").replace("#", "_")
        ENTITY_REG.entries[e.entity_id] = RegEntry(e.entity_id)
    ENTITY_REG.entries[by["snapclient-announcement-1#11"].entity_id].area_id = "kitchen"
    for e in sonos:
        await e.async_added_to_hass()
    show = ENTITY_REG.entries[by["sonos-rincon-38420bd4040401400"].entity_id]
    check(show.area_id == "showroom", "the Sonos player is placed in its room: %r" % show.area_id)
    check(not [u for u in ENTITY_REG.updates if "38420b" not in u[0]],
          "no other player is touched: %r" % ENTITY_REG.updates)
    off = ENTITY_REG.entries[by["sonos-rincon-542a1b56c54c01400"].entity_id]
    check(off.area_id is None, "a room Ctrlable Pro does not have is not invented")
    show.area_id = None                           # a person takes it out of the room
    ENTITY_REG.updates.clear()
    await by["sonos-rincon-38420bd4040401400"].async_added_to_hass()   # the next reload
    check(show.area_id is None and not ENTITY_REG.updates, "and it stays where the person put it")
    moved = RegEntry("media_player.moved", area_id="kitchen")
    ENTITY_REG.entries["media_player.moved"] = moved
    check(mp.place_in_area(hass, "media_player.moved", "showroom") == "already in a room" and moved.area_id == "kitchen",
          "a player already in a room keeps it")
    check(not any(e._area_id for e in sonos if not e._cid.startswith("sonos-")),
          "players with no room given are left alone")


asyncio.run(main())
print(f"{fails} failed" if fails else "all passed")
sys.exit(1 if fails else 0)
