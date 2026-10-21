"""ctrlable_snapcast_tts.announce with `volumes`: a level per room for one announcement.

Studio's announce takes a level per speaker. Before the announcement players,
it set each one with volume_set first -- which on these players is the room's
STANDING level, so a one-off loud doorbell would have stayed loud. The service
now carries the levels with the announcement instead:

  1. the schema takes {snapclient_id: 0-100};
  2. they go with the ONE multi-room call, only for rooms in the call;
  3. a single room with a level still goes as a multi-room call (the only one
     that can carry it); without, the single-room call is unchanged.

Runs the real services.py against stand-in Home Assistant modules.

    python3 tests/test_announce_volumes.py   (needs voluptuous, httpx)
"""
import asyncio
import importlib.util
import pathlib
import sys
import types

import voluptuous as vol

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


mod("homeassistant")
mod("homeassistant.core", HomeAssistant=object, ServiceCall=object)
mod("homeassistant.helpers")
cv = mod("homeassistant.helpers.config_validation", string=str,
         ensure_list=lambda v: v if isinstance(v, list) else [v])
sys.modules["homeassistant.helpers"].config_validation = cv
mod("homeassistant.helpers.dispatcher", async_dispatcher_send=lambda *a: None)
mod("cst").__path__ = [str(PKG)]
for name in ("const", "api", "services"):
    spec = importlib.util.spec_from_file_location("cst." + name, PKG / (name + ".py"))
    m = importlib.util.module_from_spec(spec)
    sys.modules["cst." + name] = m
    spec.loader.exec_module(m)
svc = sys.modules["cst.services"]


class Client:
    _url = "x"

    def __init__(self):
        self.calls = []

    async def announce(self, cid, url, host, volume):
        self.calls.append(("one", cid, volume))
        return {}

    async def announce_multi(self, ids, url, host, volume, volumes=None):
        self.calls.append(("multi", list(ids), volume, volumes))
        return []


class Bus:
    def async_fire(self, *a):
        pass


class Hass:
    def __init__(self, client):
        self.data = {svc.DOMAIN: {"e1": {"client": client, "satellites": ()}}}
        self.bus = Bus()
        self.config = types.SimpleNamespace(internal_url="http://ha:8123", external_url=None)


class Call:
    def __init__(self, data):
        self.data = svc.ANNOUNCE_SCHEMA(data)


async def main():
    print("1. the schema takes levels per room")
    try:
        Call({"url": "u", "target_snapclient_ids": ["a"], "volumes": {"a": 20}})
    except vol.Invalid as exc:
        check(False, "volumes must be accepted: %s" % exc)
        return
    try:
        Call({"url": "u", "target_snapclient_ids": ["a"], "volumes": {"a": 150}})
        check(False, "a level over 100 must be refused")
    except vol.Invalid:
        pass

    print("2. with the one multi-room call, only for rooms in it")
    c = Client()
    await svc.handle_announce(Hass(c), Call({"url": "u", "target_snapclient_ids": ["a", "b"],
                                             "volumes": {"a": 20, "z": 50}}))
    check(c.calls == [("multi", ["a", "b"], None, {"a": 20})], "calls: %r" % c.calls)

    print("3. one room: with a level as multi, without as before")
    c = Client()
    await svc.handle_announce(Hass(c), Call({"url": "u", "target_snapclient_ids": ["a"], "volumes": {"a": 35}}))
    await svc.handle_announce(Hass(c), Call({"url": "u", "target_snapclient_ids": ["a"]}))
    check(c.calls == [("multi", ["a"], None, {"a": 35}), ("one", "a", None)], "calls: %r" % c.calls)


asyncio.run(main())
print(f"{fails} failed" if fails else "all passed")
sys.exit(1 if fails else 0)
