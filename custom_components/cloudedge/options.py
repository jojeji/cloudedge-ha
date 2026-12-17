"""Config entry options: polling, live-stream and media sync settings."""
from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry

from .const import (
    CONF_BATTERY_KEEPALIVE,
    CONF_BATTERY_MAX_LIVE_MINUTES,
    CONF_REFRESH_INTERVAL,
    CONF_MEDIA_SYNC,
    CONF_MEDIA_SYNC_AUDIO,
    CONF_MEDIA_SYNC_INTERVAL_HOURS,
    CONF_MEDIA_SYNC_ON_MOTION,
    CONF_MEDIA_SYNC_PATH,
    CONF_MEDIA_SYNC_RETENTION_DAYS,
    CONF_STREAM_AUDIO,
    DEFAULT_BATTERY_KEEPALIVE,
    DEFAULT_BATTERY_MAX_LIVE_MINUTES,
    DEFAULT_MEDIA_SYNC,
    DEFAULT_MEDIA_SYNC_AUDIO,
    DEFAULT_MEDIA_SYNC_INTERVAL_HOURS,
    DEFAULT_MEDIA_SYNC_ON_MOTION,
    DEFAULT_MEDIA_SYNC_PATH,
    DEFAULT_MEDIA_SYNC_RETENTION_DAYS,
    DEFAULT_REFRESH_INTERVAL,
    DEFAULT_STREAM_AUDIO,
)
from .media_sync import MediaSyncOptions
from .stream_bridge import StreamOptions

MEDIA_SYNC_DEFAULTS: dict[str, Any] = {
    CONF_MEDIA_SYNC: DEFAULT_MEDIA_SYNC,
    CONF_MEDIA_SYNC_PATH: DEFAULT_MEDIA_SYNC_PATH,
    CONF_MEDIA_SYNC_RETENTION_DAYS: DEFAULT_MEDIA_SYNC_RETENTION_DAYS,
    CONF_MEDIA_SYNC_ON_MOTION: DEFAULT_MEDIA_SYNC_ON_MOTION,
    CONF_MEDIA_SYNC_INTERVAL_HOURS: DEFAULT_MEDIA_SYNC_INTERVAL_HOURS,
    CONF_MEDIA_SYNC_AUDIO: DEFAULT_MEDIA_SYNC_AUDIO,
}


def entry_options(entry: ConfigEntry) -> dict[str, Any]:
    """Return every option of the entry, with its default when never set."""
    options = entry.options
    return {
        # Before the options existed, the interval was chosen at setup.
        CONF_REFRESH_INTERVAL: options.get(
            CONF_REFRESH_INTERVAL,
            entry.data.get(CONF_REFRESH_INTERVAL, DEFAULT_REFRESH_INTERVAL),
        ),
        CONF_BATTERY_MAX_LIVE_MINUTES: options.get(
            CONF_BATTERY_MAX_LIVE_MINUTES, DEFAULT_BATTERY_MAX_LIVE_MINUTES
        ),
        CONF_BATTERY_KEEPALIVE: options.get(
            CONF_BATTERY_KEEPALIVE, DEFAULT_BATTERY_KEEPALIVE
        ),
        CONF_STREAM_AUDIO: options.get(CONF_STREAM_AUDIO, DEFAULT_STREAM_AUDIO),
        **{key: options.get(key, default) for key, default in MEDIA_SYNC_DEFAULTS.items()},
    }


def stream_options(entry: ConfigEntry) -> StreamOptions:
    """Return the entry's live-stream settings."""
    options = entry_options(entry)
    return StreamOptions(
        audio=options[CONF_STREAM_AUDIO],
        battery_keepalive=options[CONF_BATTERY_KEEPALIVE],
        battery_max_live=60.0 * options[CONF_BATTERY_MAX_LIVE_MINUTES],
    )


def media_sync_options(entry: ConfigEntry) -> MediaSyncOptions:
    """Return the entry's settings for saving SD card recordings."""
    options = entry_options(entry)
    return MediaSyncOptions(
        enabled=options[CONF_MEDIA_SYNC],
        path=options[CONF_MEDIA_SYNC_PATH],
        retention_days=options[CONF_MEDIA_SYNC_RETENTION_DAYS],
        on_motion=options[CONF_MEDIA_SYNC_ON_MOTION],
        interval_hours=options[CONF_MEDIA_SYNC_INTERVAL_HOURS],
        audio=options[CONF_MEDIA_SYNC_AUDIO],
    )
