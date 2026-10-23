"""One announcement player per room: "Kitchen announcements".

WHY (2026-10-21, Ctrlable Audio Control Plan). Announcements used to target
Music Assistant's "MA ... Announcement" players, which ARE the Snapcast
announcement clients -- so retiring those clients would have silenced every
automation that names them (the panic announcement among them). These players
belong to the announcement service instead: whatever path a room takes (the
audio host's voice bus, or Snapcast for a Squeezebox Radio), the player is the
same, and `tts.speak`, `media_player.play_media` with `announce: true`, and
blueprints that expect a media player all work against it.

ONE ACTION, MANY ROOMS, IN STEP. Ctrlable Pro delivers one action to several
media players as one call per player, at the same moment. A room-by-room
announcement on its own would start the rooms apart, so calls that ask for the
SAME media within COALESCE_S are gathered into ONE multi-room announcement --
on the voice bus, one stream that every room starts on the same sample.

A LEVEL PER ROOM, PER ANNOUNCEMENT. `extra: {volume: 0.2}` on play_media plays
that one announcement at that level in that room and leaves the room's standing
level (the player's volume) as it was -- the same alarm can be louder in the
kitchen than in the bedroom, still in one in-step announcement.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from homeassistant.components.media_player import (
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_SATELLITES, DOMAIN

_LOGGER = logging.getLogger(__name__)

COALESCE_S = 0.05

FEATURES = (
    MediaPlayerEntityFeature.PLAY_MEDIA
    | MediaPlayerEntityFeature.MEDIA_ANNOUNCE
    | MediaPlayerEntityFeature.VOLUME_SET
    | MediaPlayerEntityFeature.STOP
    | MediaPlayerEntityFeature.BROWSE_MEDIA
)


def room_name(client_id: str, name: str, taken: set[str]) -> str:
    """ "MA Kitchen Announcement" -> "Kitchen"; else from the id
    ("squeezebox-bedroom1-announcement" -> "Bedroom 1"). Never a duplicate."""
    m = re.fullmatch(r"(?:MA\s+)?(.+?)\s+Announcement", (name or "").strip(), re.I)
    room = m.group(1).strip() if m else ""
    if not room or room in taken:
        base = re.sub(r"#\d+$", "", client_id)
        base = re.sub(r"(?i)^(snapclient|squeezebox)[-_]?|[-_]?ann?ou?n?cement[-_]?\d*$", "", base)
        base = re.sub(r"([a-z])(\d)", r"\1 \2", base.replace("-", " ").replace("_", " ")).strip()
        room = base.title() if base else client_id
    while room in taken:
        room += " 2"
    return room


class Coalescer:
    """Same media to several rooms within COALESCE_S -> one multi-room announcement."""

    def __init__(self, hass, send, window: float = COALESCE_S) -> None:
        self.hass, self.send, self.window = hass, send, window
        self.pending: dict[str, dict[str, Any]] = {}

    async def submit(self, client_id: str, url: str, volume: int | None = None) -> None:
        batch = self.pending.get(url)
        if batch is None:
            batch = {"ids": [], "volumes": {}, "done": asyncio.get_running_loop().create_future()}
            self.pending[url] = batch
            asyncio.get_running_loop().call_later(
                self.window, lambda: self.hass.async_create_task(self._flush(url)))
        if client_id not in batch["ids"]:
            batch["ids"].append(client_id)
        if volume is not None:
            batch["volumes"][client_id] = volume
        await asyncio.shield(batch["done"])

    async def _flush(self, url: str) -> None:
        batch = self.pending.pop(url, None)
        if batch is None:
            return
        try:
            await self.send(batch["ids"], url, batch["volumes"])
        except Exception as exc:                                 # noqa: BLE001
            _LOGGER.error("announcement to %s failed: %s", batch["ids"], exc)
        finally:
            if not batch["done"].done():
                batch["done"].set_result(None)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    # Only the catch-all entry: an entry that serves named satellites is a
    # migration aid, and two players for one room would be one too many.
    if entry.data.get(CONF_SATELLITES, "").strip():
        return
    client = hass.data[DOMAIN][entry.entry_id]["client"]
    try:
        clients = await client.get_clients()
        voicebus = await client.get_voicebus()
    except Exception as exc:                                     # noqa: BLE001
        _LOGGER.warning("announcement players: cannot reach the announcement service (%s)", exc)
        return
    from .services import _source_host                         # noqa: PLC0415

    async def send(ids: list[str], url: str, volumes: dict[str, int]) -> None:
        await client.announce_multi(ids, url, _source_host(hass), None, volumes)

    coalescer = Coalescer(hass, send)
    taken: set[str] = set()
    players = []
    for c in clients:
        cid = c.get("id") or ""
        if not cid or not c.get("enabled"):
            continue
        room = room_name(cid, c.get("name") or "", taken)
        taken.add(room)
        vb = voicebus.get(cid) or {}
        players.append(AnnouncementPlayer(client, coalescer, cid, room, vb.get("volume"),
                                          area_id=c.get("area_id") or ""))
    async_add_entities(players)


def place_in_area(hass, entity_id: str, area_id: str) -> str:
    """Put a new announcement player in the room the service says it is in.

    ONCE, AND NEVER OVER A PERSON (2026-10-22). A Sonos speaker added in the
    Hardware Manager is given its room there; its player should land in that
    room so announcing to the room reaches it. But a player somebody has
    placed -- or deliberately taken out of a room -- is theirs: so it is placed
    only while it has no area, and only the first time (a flag in the entity's
    own options), never again after. Returns what it did, for the log.
    """
    from homeassistant.helpers import area_registry as ar  # noqa: PLC0415
    from homeassistant.helpers import entity_registry as er  # noqa: PLC0415
    if not area_id:
        return "no room given"
    reg = er.async_get(hass)
    ent = reg.async_get(entity_id)
    if ent is None:
        return "not in the entity registry"
    if (ent.options.get(DOMAIN) or {}).get("area_placed"):
        return "placed before"
    if ent.area_id:
        reg.async_update_entity_options(entity_id, DOMAIN, {"area_placed": ent.area_id})
        return "already in a room"
    if ar.async_get(hass).async_get_area(area_id) is None:
        return "no such room in Ctrlable Pro"
    reg.async_update_entity(entity_id, area_id=area_id)
    reg.async_update_entity_options(entity_id, DOMAIN, {"area_placed": area_id})
    return "placed"


class AnnouncementPlayer(MediaPlayerEntity):
    """A room's announcements: play with announce, stop, and its level."""

    _attr_should_poll = False
    _attr_icon = "mdi:bullhorn"
    _attr_supported_features = FEATURES

    def __init__(self, client, coalescer: Coalescer, client_id: str, room: str, volume,
                 area_id: str = "") -> None:
        self._client, self._coalescer, self._cid = client, coalescer, client_id
        self._area_id = area_id
        self._attr_name = f"{room} announcements"
        self._attr_unique_id = f"announce_{client_id}"
        self._attr_state = MediaPlayerState.IDLE
        self._attr_volume_level = (volume / 100.0) if isinstance(volume, (int, float)) else None
        self._attr_extra_state_attributes = {"announcement_target": client_id}

    async def async_added_to_hass(self) -> None:
        parent = getattr(super(), "async_added_to_hass", None)
        if parent is not None:
            await parent()
        if self._area_id:
            try:
                did = place_in_area(self.hass, self.entity_id, self._area_id)
            except Exception as exc:                             # noqa: BLE001 -- never fail setup over it
                did = "failed: %s" % exc
            if did == "placed":
                _LOGGER.info("%s placed in area %s", self.entity_id, self._area_id)
            else:
                _LOGGER.debug("%s not placed in %s: %s", self.entity_id, self._area_id, did)

    async def async_play_media(self, media_type: str, media_id: str, **kwargs: Any) -> None:
        url = await self._resolve(media_id)
        level = (kwargs.get("extra") or {}).get("volume")
        level = round(max(0.0, min(1.0, float(level))) * 100) if level is not None else None
        self._attr_state = MediaPlayerState.PLAYING
        self.async_write_ha_state()
        try:
            await self._coalescer.submit(self._cid, url, level)
        finally:
            self._attr_state = MediaPlayerState.IDLE
            self.async_write_ha_state()

    async def _resolve(self, media_id: str) -> str:
        from homeassistant.components import media_source       # noqa: PLC0415
        from homeassistant.components.media_player import async_process_play_media_url  # noqa: PLC0415
        if media_source.is_media_source_id(media_id):
            media_id = (await media_source.async_resolve_media(self.hass, media_id, self.entity_id)).url
        return async_process_play_media_url(self.hass, media_id)

    async def async_set_volume_level(self, volume: float) -> None:
        await self._client.set_client_volume(self._cid, round(volume * 100))
        self._attr_volume_level = volume
        self.async_write_ha_state()

    async def async_media_stop(self) -> None:
        await self._client.stop_client(self._cid)

    async def async_browse_media(self, media_content_type=None, media_content_id=None):
        from homeassistant.components import media_source       # noqa: PLC0415
        return await media_source.async_browse_media(
            self.hass, media_content_id,
            content_filter=lambda item: item.media_content_type.startswith("audio/"))
