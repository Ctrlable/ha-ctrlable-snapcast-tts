"""Push each satellite's voice-assistant status out, for the room's screens.

WHY THIS EXISTS. A screen in the room (the Squeezebox Radio, 2026-10-20) shows
the assistant listening, thinking and answering, with what it heard and what
it said. Fetching that itself would need an ADMIN token on the screen -- the
conversation records are admin-only and Home Assistant has no per-entity
scopes -- so the whole house for two lines of text. Instead this pushes, the
same direction as the roster: to the announcement service over the token the
integration already holds; the service maps the satellite to its room's
speakers and passes the status to the ones that are screens.

WHERE THE TEXT COMES FROM. The phase is the assist_satellite entity's state.
The words are in the pipeline run's debug record (what the "Debug" view of
Assist shows): `run-start` names the satellite, `stt-end` holds what was heard,
`intent-progress` streams the answer and `intent-end` has all of it. HA writes
those events as they happen and keeps the last 10 runs per pipeline, in memory
(hass.data["assist_pipeline"].pipeline_debug). It is internal, so everything
here reads it defensively: if it ever moves, screens still get the phase.

WHICH ID. The mappings use the device's own ESPHome node name
("waveshare-185c-840034"), which is in its ESPHome config entry as
`device_name`; HA's names for it do not match ("waveshare_1_85c_840034").
So that is sent first, with the roster's guesses after it.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

_LOGGER = logging.getLogger(__name__)

PREFIX = "assist_satellite."
BUSY = ("listening", "processing", "responding")
POLL_S = 0.5
# After the satellite goes idle, keep reading for the last words of the answer.
FOLLOW_AFTER_S = 4.0
# A run that began this long before the satellite left idle still counts: HA
# creates the run first and sets the entity's state after.
RUN_LEAD_S = 5.0


def _ev(e: Any) -> tuple[str, dict]:
    """An event as (type, data), whether a PipelineEvent or its dict form."""
    if isinstance(e, dict):
        return str(e.get("type", "")), e.get("data") or {}
    t = getattr(e, "type", "")
    return str(getattr(t, "value", t)), getattr(e, "data", None) or {}


def read_run(events: list, satellite: str) -> tuple[bool, str, str]:
    """(this satellite's run?, heard, answer) from one run's events."""
    mine, heard, answer, streamed = False, "", "", ""
    for e in events or []:
        typ, d = _ev(e)
        if typ == "run-start":
            mine = d.get("satellite_id") == satellite
        elif typ == "stt-end":
            heard = ((d.get("stt_output") or {}).get("text")) or ""
        elif typ == "intent-progress":
            delta = d.get("chat_log_delta") or {}
            if isinstance(delta.get("content"), str):
                streamed += delta["content"]  # thinking_content is left out
        elif typ == "intent-end":
            sp = d.get("intent_output") or {}
            for k in ("response", "speech", "plain"):
                sp = sp.get(k) or {} if isinstance(sp, dict) else {}
            if isinstance(sp, dict) and isinstance(sp.get("speech"), str):
                answer = sp["speech"]
    return mine, heard.strip(), (answer or streamed).strip()


def latest_text(pipeline_debug: dict, satellite: str, since_iso: str) -> tuple[str, str] | None:
    """(heard, answer) of this satellite's newest run started after since_iso."""
    best = None
    for runs in (pipeline_debug or {}).values():
        for run in list(runs.values()):
            ts = getattr(run, "timestamp", "") or ""
            if ts < since_iso:
                continue
            mine, heard, answer = read_run(getattr(run, "events", []), satellite)
            if mine and (best is None or ts > best[0]):
                best = (ts, heard, answer)
    return (best[1], best[2]) if best else None


Send = Callable[[dict], Awaitable[Any]]


class Follower:
    """One satellite: phase changes in, status pushes out, in order."""

    def __init__(self, satellite: str, candidates: list[str], send: Send,
                 read: Callable[[str, str], tuple[str, str] | None], *,
                 clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], datetime] = lambda: datetime.now(UTC),
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep) -> None:
        self.satellite = satellite
        self.candidates = candidates
        self._send = send
        self._read = read
        self._clock = clock
        self._wall = wall
        self._sleep = sleep
        self.phase = "idle"
        self._since = ""
        self._until = 0.0
        self._sent: tuple | None = None
        self._task: asyncio.Task | None = None
        self.heard = self.answer = ""

    def on_state(self, state: str) -> asyncio.Task | None:
        """The entity changed state. Returns the follow task when one starts."""
        phase = state if state in BUSY else "idle"
        if phase == self.phase:
            return None
        was_idle = self.phase == "idle"
        self.phase = phase
        if phase == "idle":
            self._until = self._clock() + FOLLOW_AFTER_S
            return None
        if was_idle:
            # A new conversation -- even while the last one's follow-up is still
            # running: forget its words, read only runs from now on.
            self._since = (self._wall() - timedelta(seconds=RUN_LEAD_S)).isoformat()
            self._sent = None
            self.heard = self.answer = ""
            if self._task is None or self._task.done():
                self._task = asyncio.ensure_future(self._follow())
                return self._task
        return None

    async def _follow(self) -> None:
        while True:
            try:
                got = self._read(self.satellite, self._since)
            except Exception:  # noqa: BLE001 - internals moved: the phase alone still goes out
                got = None
            if got:
                self.heard, self.answer = got
            status = (self.phase, self.heard, self.answer)
            if status != self._sent:
                self._sent = status
                try:
                    await self._send({"satellite_ids": self.candidates, "phase": self.phase,
                                      "heard": self.heard, "answer": self.answer})
                except Exception as exc:  # noqa: BLE001 - no screen is worth an error in HA
                    _LOGGER.debug("ctrlable_snapcast_tts: voice status push failed -- %s", exc)
            if self.phase == "idle" and self._clock() >= self._until:
                return
            await self._sleep(POLL_S)


def candidates_for(hass, entity_id: str) -> list[str]:
    """The ids the announcement service may know this satellite by, best first."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    from . import roster

    out: list[str] = []
    ent = er.async_get(hass).async_get(entity_id)
    if ent and ent.device_id:
        dev = dr.async_get(hass).async_get(ent.device_id)
        for entry_id in (dev.config_entries if dev else ()):
            entry = hass.config_entries.async_get_entry(entry_id)
            if entry and entry.domain == "esphome" and entry.data.get("device_name"):
                out.append(entry.data["device_name"])
    try:
        for sat in roster.collect(hass):
            if sat["entity_id"] == entity_id:
                out += sat["candidates"]
    except Exception:  # noqa: BLE001
        pass
    return list(dict.fromkeys(c for c in out if c))


def async_setup(hass, entry, client) -> None:
    """Follow every assist_satellite; push its status through `client`."""
    from homeassistant.const import EVENT_STATE_CHANGED
    from homeassistant.core import callback

    followers: dict[str, Follower] = {}

    def read(satellite: str, since: str):
        data = hass.data.get("assist_pipeline")
        return latest_text(getattr(data, "pipeline_debug", {}) or {}, satellite, since)

    @callback
    def _state_changed(event) -> None:
        entity_id = event.data.get("entity_id", "")
        if not entity_id.startswith(PREFIX):
            return
        new = event.data.get("new_state")
        f = followers.get(entity_id)
        if f is None:
            if new is None or new.state not in BUSY:
                return
            f = followers[entity_id] = Follower(entity_id, candidates_for(hass, entity_id), client.push_voice, read)
        elif f.phase == "idle" and new is not None and new.state in BUSY:
            f.candidates = candidates_for(hass, entity_id)  # renamed or re-mapped since
        f.on_state(new.state if new else "idle")

    entry.async_on_unload(hass.bus.async_listen(EVENT_STATE_CHANGED, _state_changed))
