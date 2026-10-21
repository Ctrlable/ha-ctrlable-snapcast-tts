"""Saving the integration's options must keep the satellites this entry serves.

The options form shows a "satellites" field, but on save it wrote back only the
streamer URL and token. An entry that served just one room (how a room migrates
to another streamer) silently became the catch-all entry the moment anyone opened
its options and pressed Submit -- found by the 2026-10-21 feature scan.

Runs the real options flow against stubbed Home Assistant modules.

    python3 tests/test_options_keep_satellites.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys
import types

ROOT = pathlib.Path(__file__).resolve().parents[1]
PKG = ROOT / "custom_components" / "ctrlable_snapcast_tts"


def stub(name, **attrs):
    m = sys.modules.setdefault(name, types.ModuleType(name))
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


class _Flow:
    def __init_subclass__(cls, **kw):
        super().__init_subclass__()

    def async_show_form(self, **kw):
        return {"type": "form", **kw}

    def async_create_entry(self, **kw):
        return {"type": "create_entry", **kw}


stub("homeassistant")
stub("homeassistant.config_entries", ConfigEntry=object, ConfigFlow=_Flow, OptionsFlow=_Flow)
stub("homeassistant.core", callback=lambda f: f)
stub("homeassistant.data_entry_flow", FlowResult=dict)


class CannotConnectError(Exception):
    pass


class InvalidAuthError(Exception):
    pass


class AddonApiClient:
    def __init__(self, url, token):
        pass

    async def get_health(self):
        return {"ok": True}


pkg = stub("ctrlable_snapcast_tts")
pkg.__path__ = [str(PKG)]
stub("ctrlable_snapcast_tts.api", AddonApiClient=AddonApiClient,
     CannotConnectError=CannotConnectError, InvalidAuthError=InvalidAuthError)
for mod in ("const", "config_flow"):
    spec = importlib.util.spec_from_file_location("ctrlable_snapcast_tts." + mod,
                                                  PKG / (mod + ".py"))
    m = importlib.util.module_from_spec(spec)
    sys.modules["ctrlable_snapcast_tts." + mod] = m
    spec.loader.exec_module(m)
cf = sys.modules["ctrlable_snapcast_tts.config_flow"]


class Entry:
    def __init__(self, data):
        self.data = dict(data)


saved = {}


class Entries:
    def async_update_entry(self, entry, data=None, **kw):
        saved.update(data or {})
        entry.data = dict(data or {})


hass = types.SimpleNamespace(config_entries=Entries())
failures = []

entry = Entry({"addon_url": "http://10.1.8.67:8099", "bearer_token": "t",
               "satellites": "waveshare-185c-840034"})
flow = cf.CtrlableSnapcastTtsOptionsFlow(entry)
flow.hass = hass
form = asyncio.run(flow.async_step_init(None))
if form.get("type") != "form":
    failures.append("opening the options must show the form, got %r" % form)

# 1. Submitting without touching the field keeps the satellites.
asyncio.run(flow.async_step_init({"addon_url": "http://10.1.8.67:8099",
                                  "bearer_token": "t2",
                                  "satellites": "waveshare-185c-840034"}))
if saved.get("satellites") != "waveshare-185c-840034":
    failures.append("submitting the options wiped the satellites: saved %r" % saved)
if saved.get("bearer_token") != "t2":
    failures.append("the new token must still be saved: %r" % saved)

# 2. Editing the field changes it (trimmed, like the first setup does).
saved.clear()
asyncio.run(flow.async_step_init({"addon_url": "http://10.1.8.67:8099",
                                  "bearer_token": "t2", "satellites": "  a, b  "}))
if saved.get("satellites") != "a, b":
    failures.append("an edited satellites list must be saved trimmed: %r" % saved)

# 3. Clearing it makes this the catch-all entry, on purpose.
saved.clear()
asyncio.run(flow.async_step_init({"addon_url": "http://10.1.8.67:8099",
                                  "bearer_token": "t2", "satellites": ""}))
if saved.get("satellites", None) != "":
    failures.append("clearing the field must save an empty list: %r" % saved)

if failures:
    print("\n".join("FAIL: " + f for f in failures))
    raise SystemExit(1)
print("all passed")
