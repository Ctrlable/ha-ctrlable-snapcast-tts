"""Constants for Ctrlable Snapcast TTS."""
from __future__ import annotations

DOMAIN = "ctrlable_snapcast_tts"

CONF_ADDON_URL = "addon_url"
CONF_BEARER_TOKEN = "bearer_token"
# Which satellites this entry serves. EMPTY MEANS "all of them" -- that is what
# makes a single existing entry keep behaving exactly as before, and it is why
# migrating one room at a time is possible: a second entry claims just that
# room's satellite id while the first keeps everything else.
CONF_SATELLITES = "satellites"

DEFAULT_ADDON_URL = "http://localhost:8099"

SCHEMA_VERSION = 1

EVENT_ANNOUNCED = f"{DOMAIN}_announced"

PLATFORMS = ["binary_sensor", "sensor", "media_player"]

# Per-satellite announcing state. Dispatcher rather than the event bus because
# entities need a direct callback, and ESPHome can only mirror entity state --
# it cannot subscribe to HA events, which is the whole reason the binary_sensor
# platform exists.
SIGNAL_ANNOUNCING = f"{DOMAIN}_announcing_{{}}"
# Fan-out for the SHARED announcing sensor. Carries (satellite_id, bool) rather
# than being keyed per satellite, so one entity can track them all -- see
# sensor.py for why a shared entity exists at all.
SIGNAL_ANNOUNCING_ANY = f"{DOMAIN}_announcing_any"
SIGNAL_NEW_SATELLITE = f"{DOMAIN}_new_satellite"
