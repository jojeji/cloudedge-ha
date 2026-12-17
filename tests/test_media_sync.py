"""Saving SD card recordings: file layout, retention and the two triggers."""
import asyncio
import os
from datetime import date, datetime, timedelta
from unittest.mock import Mock, patch

import pytest

pytest.importorskip("homeassistant")

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.cloudedge import media_sync as ms
from custom_components.cloudedge.sd_playback import Recording, SdPlaybackError

CAMERA = {"name": "Carport Ost", "type_id": 1, "host_key": "k", "serial_number": "sn1"}


def rec(day, hms, seconds=10):
    start = datetime.combine(day, datetime.strptime(hms, "%H%M%S").time())
    return Recording(start, start + timedelta(seconds=seconds))


def test_file_layout():
    clip = rec(date(2026, 12, 16), "102733")
    folder = ms.camera_folder(CAMERA, "sn1")

    assert folder == "carport_ost"
    assert ms.camera_folder({"name": ""}, "SN-1") == "sn_1"
    assert ms.recording_path("/media/cloudedge", folder, clip) == (
        "/media/cloudedge/carport_ost/2026-12-16/2026-12-16_10-27-33.mp4"
    )


def test_downloads_prefer_new_clips_then_newest_first():
    day = date(2026, 12, 16)
    clips = [rec(day, "080000"), rec(day, "120000"), rec(day, "100000"), rec(day, "125900")]

    since = datetime(2026, 12, 16, 11, 59, 0)
    assert [c.key[-6:] for c in ms.order_downloads(clips, since, 10)] == [
        "125900", "120000", "100000", "080000"
    ]
    assert len(ms.order_downloads(clips, None, 2)) == 2


def test_cleanup_deletes_only_old_clip_files(tmp_path):
    root = tmp_path / "cloudedge"
    old = root / "carport" / "2026-12-01"
    kept = root / "carport" / "2026-12-11"
    for folder in (old, kept):
        folder.mkdir(parents=True)
        (folder / f"{folder.name}_10-00-00.mp4").write_bytes(b"x")
    (old / "10-00-01.mp4").write_bytes(b"x")  # time-only name of early builds
    (old / "notes.txt").write_text("not ours")
    other = root / "carport" / "export"
    other.mkdir()
    (other / "10-00-00.mp4").write_bytes(b"x")

    removed = ms.cleanup_folder(str(root), 7, date(2026, 12, 17))

    assert removed == 2
    assert not (old / "2026-12-01_10-00-00.mp4").exists()
    assert (old / "notes.txt").exists()  # folder stays: it is not empty
    assert (kept / "2026-12-11_10-00-00.mp4").exists()
    assert (other / "10-00-00.mp4").exists()
    assert ms.cleanup_folder(str(root), 0, date(2026, 12, 17)) == 0


def test_media_content_id(tmp_path):
    hass = Mock()
    hass.config.media_dirs = {"local": str(tmp_path / "media")}

    assert ms.media_content_id(hass, str(tmp_path / "media/cloudedge/a/2026-12-16/10-27-33.mp4")) == (
        "media-source://media_source/local/cloudedge/a/2026-12-16/10-27-33.mp4"
    )
    assert ms.media_content_id(hass, str(tmp_path / "elsewhere/x.mp4")) is None


class FakeSession:
    """Stands in for SdPlaybackSession; records what was downloaded."""

    recordings_by_day: dict = {}
    downloaded: list = []
    fail_open = False

    def __init__(self, client, device, *, stop_event=None):
        self.is_open = False

    def open(self, timeout=90.0):
        if FakeSession.fail_open:
            raise SdPlaybackError("camera asleep")
        self.is_open = True

    def close(self):
        self.is_open = False

    def days_with_recordings(self, year, month):
        return [day for day in FakeSession.recordings_by_day if (day.year, day.month) == (year, month)]

    def recordings(self, day):
        return list(FakeSession.recordings_by_day.get(day, []))

    def download(self, recording, target, *, audio=True):
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as handle:
            handle.write(b"mp4")
        FakeSession.downloaded.append(recording.key)
        return True


@pytest.fixture
def fake_session():
    FakeSession.recordings_by_day = {}
    FakeSession.downloaded = []
    FakeSession.fail_open = False
    with patch.object(ms, "SdPlaybackSession", FakeSession):
        yield FakeSession


def make_manager(hass, tmp_path, *, streaming=False, **options):
    coordinator = Mock()
    coordinator.client = object()
    coordinator.data = {"sn1": CAMERA, "sn2": {"name": "Sensor", "type_id": 9999}}
    coordinator.get_device_for_stream.side_effect = lambda sn: coordinator.data.get(sn)
    coordinator.is_device_streaming.return_value = streaming
    settings = {"enabled": True, "path": str(tmp_path / "rec"), "interval_hours": 0, **options}
    return ms.MediaSyncManager(hass, coordinator, ms.MediaSyncOptions(**settings))


def run_with_hass(tmp_path, body):
    async def run():
        hass = HomeAssistant(str(tmp_path))
        hass.config.media_dirs = {"local": str(tmp_path)}
        try:
            with patch("custom_components.cloudedge.media_sync.is_camera_device",
                       side_effect=lambda device: bool(device) and device.get("type_id") == 1):
                await body(hass)
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


def test_scheduled_sync_downloads_missing_clips_of_cameras(tmp_path, fake_session):
    today = dt_util.now().date()
    fake_session.recordings_by_day = {
        today: [rec(today, "080000"), rec(today, "090000")],
        today - timedelta(days=1): [rec(today - timedelta(days=1), "230000")],
        today - timedelta(days=9): [rec(today - timedelta(days=9), "120000")],
    }

    async def body(hass):
        manager = make_manager(hass, tmp_path, retention_days=3)
        saved_events = []
        hass.bus.async_listen(ms.EVENT_RECORDING_SAVED, saved_events.append)
        existing = ms.recording_path(str(tmp_path / "rec"), "carport_ost", rec(today, "080000"))
        os.makedirs(os.path.dirname(existing))
        open(existing, "wb").close()

        result = await manager.async_sync()
        await hass.async_block_till_done()

        # Only the camera; the clip already saved and the one outside the window are skipped.
        assert result == {"sn1": 2}
        assert len(fake_session.downloaded) == 2
        assert saved_events[0].data["media_content_id"].startswith("media-source://media_source/local/rec/carport_ost/")
        assert manager.last_saved["sn1"]["device_name"] == "Carport Ost"

    run_with_hass(tmp_path, body)


def test_sync_skips_a_camera_in_live_view(tmp_path, fake_session):
    today = dt_util.now().date()
    fake_session.recordings_by_day = {today: [rec(today, "080000")]}

    async def body(hass):
        manager = make_manager(hass, tmp_path, streaming=True)
        assert await manager.async_sync() == {}
        assert fake_session.downloaded == []

    run_with_hass(tmp_path, body)


def test_unreachable_camera_saves_nothing(tmp_path, fake_session):
    fake_session.fail_open = True

    async def body(hass):
        manager = make_manager(hass, tmp_path)
        assert await manager.async_sync() == {"sn1": 0}

    run_with_hass(tmp_path, body)


def test_motion_downloads_the_new_clip_after_a_delay(tmp_path, fake_session):
    now = dt_util.now().replace(tzinfo=None, microsecond=0)
    today = now.date()
    fake_session.recordings_by_day = {
        today: [rec(today, (now - timedelta(hours=3)).strftime("%H%M%S")),
                rec(today, now.strftime("%H%M%S"))],
    }

    async def body(hass):
        manager = make_manager(hass, tmp_path)
        with patch.object(ms, "MOTION_DELAY", 0.05):
            manager.async_on_motion("sn1")
            manager.async_on_motion("sn1")  # a burst gives one download job
            for _ in range(100):
                await asyncio.sleep(0.02)
                if len(fake_session.downloaded) == 2:
                    break
        # The motion clip first, then the older missing clip of the day.
        assert fake_session.downloaded[0] == rec(today, now.strftime("%H%M%S")).key
        assert len(fake_session.downloaded) == 2
        await manager.async_stop()

    run_with_hass(tmp_path, body)


def test_motion_is_ignored_when_turned_off(tmp_path, fake_session):
    async def body(hass):
        manager = make_manager(hass, tmp_path, on_motion=False)
        manager.async_on_motion("sn1")
        assert not manager._motion_timers
        disabled = make_manager(hass, tmp_path, enabled=False)
        disabled.async_on_motion("sn1")
        assert not disabled._motion_timers

    run_with_hass(tmp_path, body)
