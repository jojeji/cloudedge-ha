"""Config entry options: defaults, the options form and their effect at setup."""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock, Mock, patch

import pytest
import voluptuous as vol

pytest.importorskip("homeassistant")

from homeassistant.config_entries import OptionsFlowManager
from homeassistant.core import HomeAssistant

from custom_components.cloudedge import CloudEdgeCoordinator, async_setup_entry
from custom_components.cloudedge.config_flow import ConfigFlow
from custom_components.cloudedge.const import DOMAIN
from custom_components.cloudedge.media_sync import MediaSyncOptions
from custom_components.cloudedge.options import (
    entry_options,
    media_sync_options,
    stream_options,
)
from custom_components.cloudedge.stream_bridge import StreamOptions

SETUP_DATA = {
    "username": "user@example.test",
    "password": "password",
    "country_code": "IT",
    "phone_code": "+39",
}
CHOSEN = {
    "refresh_interval": 15,
    "battery_max_live_minutes": 3,
    "battery_keepalive": False,
    "stream_audio": False,
    "media_sync": False,
    "media_sync_path": "/media/cameras",
    "media_sync_retention_days": 3,
    "media_sync_on_motion": False,
    "media_sync_interval_hours": 6,
    "media_sync_audio": False,
}


def make_entry(data=SETUP_DATA, options=None):
    entry = Mock(entry_id="test-entry")
    entry.data = dict(data)
    entry.options = dict(options or {})
    return entry


def open_options(entry):
    flow = ConfigFlow.async_get_options_flow(entry)
    flow.hass = Mock()
    flow.hass.config_entries.async_get_known_entry.return_value = entry
    flow.handler = entry.entry_id
    return flow


def test_entry_without_options_protects_battery_cameras_by_default():
    # Entries created before the options existed keep their setup interval.
    entry = make_entry({**SETUP_DATA, "refresh_interval": 7})

    assert entry_options(entry) == {
        "refresh_interval": 7,
        "battery_max_live_minutes": 10,
        "battery_keepalive": True,
        "stream_audio": True,
        # Saving recordings wakes battery cameras: off until enabled.
        "media_sync": False,
        "media_sync_path": "/media/cloudedge",
        "media_sync_retention_days": 7,
        "media_sync_on_motion": True,
        "media_sync_interval_hours": 24,
        "media_sync_audio": True,
    }
    assert stream_options(entry) == StreamOptions(
        audio=True, battery_keepalive=True, battery_max_live=600.0
    )
    assert media_sync_options(entry) == MediaSyncOptions()
    assert entry_options(make_entry())["refresh_interval"] == 5


def test_chosen_options_replace_the_defaults_and_the_setup_interval():
    entry = make_entry({**SETUP_DATA, "refresh_interval": 7}, CHOSEN)

    assert entry_options(entry) == CHOSEN
    assert stream_options(entry) == StreamOptions(
        audio=False, battery_keepalive=False, battery_max_live=180.0
    )
    assert media_sync_options(entry) == MediaSyncOptions(
        enabled=False,
        path="/media/cameras",
        retention_days=3,
        on_motion=False,
        interval_hours=6,
        audio=False,
    )


def test_options_form_shows_the_current_values_and_stores_the_new_ones():
    async def run():
        entry = make_entry({**SETUP_DATA, "refresh_interval": 7})

        form = await open_options(entry).async_step_init()

        assert (form["type"], form["step_id"]) == ("form", "init")
        shown = {
            str(field): field.description["suggested_value"]
            for field in form["data_schema"].schema
        }
        assert shown == entry_options(entry)

        saved = await open_options(entry).async_step_init(dict(CHOSEN))

        assert (saved["type"], saved["data"]) == ("create_entry", CHOSEN)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("stored", "submitted", "reloads"),
    [
        ({}, CHOSEN, 1),
        # An entry from before the options, saved as shown: nothing changes.
        ({}, None, 0),
        (CHOSEN, CHOSEN, 0),
    ],
    ids=["changed", "defaults-kept", "unchanged"],
)
def test_saving_the_options_reloads_the_entry_only_when_they_change(
    stored, submitted, reloads
):
    # Home Assistant's own options flow manager applies the result: a
    # changed option takes effect through a reload, which ends live views.
    async def run():
        entry = make_entry({**SETUP_DATA, "refresh_interval": 7}, stored)
        entry.update_listeners = []
        flow = open_options(entry)

        def update_entry(entry, *, options):
            changed, entry.options = options != entry.options, options
            return changed

        flow.hass.config_entries.async_update_entry = update_entry
        manager = OptionsFlowManager(flow.hass)
        form = await flow.async_step_init()
        shown = {
            str(field): field.description["suggested_value"]
            for field in form["data_schema"].schema
        }
        result = await flow.async_step_init(dict(submitted or shown))

        await manager.async_finish_flow(flow, result)

        assert flow.hass.config_entries.async_schedule_reload.call_count == reloads
        assert entry_options(entry) == (submitted or shown)

    asyncio.run(run())


@pytest.mark.parametrize(
    "invalid",
    [
        {"refresh_interval": 0},
        {"refresh_interval": 61},
        {"battery_max_live_minutes": -1},
        {"battery_max_live_minutes": 121},
        {"media_sync_retention_days": -1},
        {"media_sync_retention_days": 366},
        {"media_sync_interval_hours": -1},
        {"media_sync_interval_hours": 169},
    ],
    ids=lambda invalid: "-".join(f"{key}={value}" for key, value in invalid.items()),
)
def test_options_form_refuses_values_outside_their_range(invalid):
    async def run():
        form = await open_options(make_entry()).async_step_init()
        with pytest.raises(vol.Invalid):
            form["data_schema"]({**CHOSEN, **invalid})
        # 0 is the documented way to lift the live view limit.
        assert form["data_schema"]({**CHOSEN, "battery_max_live_minutes": 0})

    asyncio.run(run())


@pytest.mark.parametrize(
    ("path", "allowed", "error"),
    [
        ("media/cloudedge", True, "media_sync_path_not_absolute"),
        ("/config/secrets", False, "media_sync_path_not_allowed"),
        ("/media/cloudedge/", True, None),
    ],
    ids=["relative", "not-allowed", "allowed"],
)
def test_options_form_checks_the_recordings_folder(path, allowed, error):
    async def run():
        flow = open_options(make_entry())
        flow.hass.config.is_allowed_path.return_value = allowed

        result = await flow.async_step_init(
            {**CHOSEN, "media_sync": True, "media_sync_path": path}
        )

        if error is None:
            assert result["type"] == "create_entry"
            assert result["data"]["media_sync_path"] == "/media/cloudedge"
        else:
            assert result["type"] == "form"
            assert result["errors"] == {"media_sync_path": error}

    asyncio.run(run())


def test_options_form_ignores_the_folder_while_saving_is_off():
    async def run():
        flow = open_options(make_entry())
        flow.hass.config.is_allowed_path.return_value = False

        result = await flow.async_step_init(dict(CHOSEN))

        assert result["type"] == "create_entry"

    asyncio.run(run())


def test_setup_applies_the_options(tmp_path):
    async def run():
        hass = HomeAssistant(str(tmp_path))
        hass.data = {DOMAIN: {}}
        hass.config_entries = Mock()
        hass.config_entries.async_forward_entry_setups = AsyncMock()
        entry = make_entry(options=CHOSEN)
        entry.async_on_unload = Mock()
        with patch("homeassistant.helpers.frame.report_usage"), \
             patch.object(CloudEdgeCoordinator, "async_validate_authentication", AsyncMock()), \
             patch.object(CloudEdgeCoordinator, "async_safe_first_refresh", AsyncMock()), \
             patch("custom_components.cloudedge.async_setup_services", AsyncMock()):
            assert await async_setup_entry(hass, entry)

        coordinator = hass.data[DOMAIN][entry.entry_id]
        assert coordinator.update_interval == timedelta(minutes=15)
        # Audio is off for every camera of the entry, streaming or not.
        assert coordinator.get_stream_diagnostics("sn")["stream_audio_codec"] is None
        assert coordinator.media_sync.options == media_sync_options(entry)
        await coordinator.async_stop_media_sync()
        await hass.async_stop(force=True)

    asyncio.run(run())
