"""Save SD card recordings of CloudEdge cameras to a local folder.

Two triggers, both optional:

* Motion: a motion push means the camera is awake and recording. Shortly
  after, the new clip is listed on the SD card and is downloaded at once,
  without waking the camera a second time. Missing clips of the same day
  are fetched in the same session.
* Schedule: every N hours each camera is woken, the days inside the
  retention window are listed and missing clips are downloaded. This also
  fills gaps left while Home Assistant or the internet was down.

Files: ``<path>/<camera>/<YYYY-MM-DD>/<YYYY-MM-DD_HH-MM-SS>.mp4`` in camera
local time, so a copied or shared file still carries its date.
Folders older than the retention period are deleted again. Under ``/media``
the clips show up in the media browser.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.util import dt as dt_util
from homeassistant.util import slugify

from .const import DOMAIN
from .entity import is_camera_device
from .sd_playback import Recording, SdPlaybackError, SdPlaybackSession

_LOGGER = logging.getLogger(__name__)

EVENT_RECORDING_SAVED = f"{DOMAIN}_recording_saved"

# A clip is listed once the camera has finished writing it (clips seen so
# far are 10 s), so the download starts a little after the motion push.
MOTION_DELAY = 25.0
MOTION_RETRY_DELAY = 15.0
MOTION_RETRIES = 3
# A live view holds the camera; try again later instead of competing.
BUSY_RETRY_DELAY = 60.0
BUSY_RETRIES = 10
# Wake time is battery time: bound what one session downloads.
MAX_CLIPS_PER_MOTION = 20
MAX_CLIPS_PER_SYNC = 100
MAX_FAILURES_IN_A_ROW = 3
# Without a retention limit the scheduled sync still looks back this far.
UNLIMITED_RETENTION_SYNC_DAYS = 7
MAX_SYNC_DAYS = 31
CLEANUP_INTERVAL = timedelta(hours=6)

_DAY_DIR = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# Clip files: date and time; the time-only names of the first test build too.
_CLIP_FILE = re.compile(r"^(\d{4}-\d{2}-\d{2}_)?\d{2}-\d{2}-\d{2}\.mp4(\.part)?$")


@dataclass(frozen=True)
class MediaSyncOptions:
    """Media sync settings of one config entry."""

    enabled: bool = False
    path: str = "/media/cloudedge"
    retention_days: int = 7
    on_motion: bool = True
    interval_hours: int = 24
    audio: bool = True

    @property
    def sync_days(self) -> int:
        days = self.retention_days or UNLIMITED_RETENTION_SYNC_DAYS
        return max(1, min(days, MAX_SYNC_DAYS))


# ---------------------------------------------------------------------------
# File layout
# ---------------------------------------------------------------------------


def camera_folder(device: dict[str, Any], serial_number: str) -> str:
    """Folder name of a camera: its name, made safe for paths."""
    return slugify(str(device.get("name") or "")) or slugify(serial_number) or serial_number


def recording_path(root: str, folder: str, recording: Recording) -> str:
    return os.path.join(
        root,
        folder,
        recording.start.strftime("%Y-%m-%d"),
        recording.start.strftime("%Y-%m-%d_%H-%M-%S") + ".mp4",
    )


def cleanup_folder(root: str, retention_days: int, today: date) -> int:
    """Delete clips of days older than the retention period; return the count.

    Only touches day folders and clip files this module writes.
    """
    if retention_days <= 0 or not os.path.isdir(root):
        return 0
    oldest_kept = today - timedelta(days=retention_days - 1)
    removed = 0
    for camera in os.scandir(root):
        if not camera.is_dir(follow_symlinks=False):
            continue
        for day in os.scandir(camera.path):
            if not day.is_dir(follow_symlinks=False) or not _DAY_DIR.match(day.name):
                continue
            try:
                day_date = date.fromisoformat(day.name)
            except ValueError:
                continue
            if day_date >= oldest_kept:
                continue
            for clip in os.scandir(day.path):
                if clip.is_file(follow_symlinks=False) and _CLIP_FILE.match(clip.name):
                    try:
                        os.remove(clip.path)
                        removed += 1
                    except OSError as err:
                        _LOGGER.debug("Could not delete %s: %s", clip.path, err)
            try:
                os.rmdir(day.path)
            except OSError:
                pass  # not empty: holds files of someone else
    return removed


def media_content_id(hass: HomeAssistant, path: str) -> str | None:
    """Return the media browser id of a file below a media folder."""
    for name, folder in (getattr(hass.config, "media_dirs", None) or {}).items():
        folder = os.path.abspath(folder)
        if os.path.commonpath([folder, os.path.abspath(path)]) == folder:
            relative = os.path.relpath(path, folder).replace(os.sep, "/")
            return f"media-source://media_source/{name}/{relative}"
    return None


def order_downloads(
    recordings: Iterable[Recording], since: datetime | None, limit: int
) -> list[Recording]:
    """Recordings to fetch: those after ``since`` first, newest first."""
    ordered = sorted(recordings, key=lambda rec: rec.start, reverse=True)
    if since is not None:
        ordered.sort(key=lambda rec: rec.end < since)
    return ordered[:limit]


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------


class MediaSyncManager:
    """Downloads SD recordings for one config entry."""

    def __init__(self, hass: HomeAssistant, coordinator: Any, options: MediaSyncOptions) -> None:
        self.hass = hass
        self._coordinator = coordinator
        self.options = options
        self._stop = threading.Event()
        self._locks: dict[str, asyncio.Lock] = {}
        self._motion_timers: dict[str, CALLBACK_TYPE] = {}
        self._motion_since: dict[str, datetime] = {}
        self._tasks: set[asyncio.Task] = set()
        self._unsubs: list[CALLBACK_TYPE] = []
        self.last_saved: dict[str, dict[str, Any]] = {}

    # -- lifecycle ---------------------------------------------------------

    @callback
    def async_start(self) -> None:
        if not self.options.enabled:
            return
        if self.options.interval_hours > 0:
            self._unsubs.append(
                async_track_time_interval(
                    self.hass,
                    self._async_scheduled_sync,
                    timedelta(hours=self.options.interval_hours),
                    name="CloudEdge media sync",
                )
            )
        if self.options.retention_days > 0:
            self._unsubs.append(
                async_track_time_interval(
                    self.hass, self._async_scheduled_cleanup, CLEANUP_INTERVAL,
                    name="CloudEdge media cleanup",
                )
            )
            self._spawn(self.async_cleanup())

    async def async_stop(self) -> None:
        self._stop.set()
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for cancel in self._motion_timers.values():
            cancel()
        self._motion_timers.clear()
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    def _spawn(self, coro) -> asyncio.Task:
        task = self.hass.async_create_background_task(coro, "cloudedge_media_sync")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _lock(self, serial_number: str) -> asyncio.Lock:
        return self._locks.setdefault(serial_number, asyncio.Lock())

    # -- triggers ----------------------------------------------------------

    @callback
    def async_on_motion(self, serial_number: str) -> None:
        """Note a motion push; download the new clip once it is listed."""
        if not (self.options.enabled and self.options.on_motion) or self._stop.is_set():
            return
        # Camera clock is local time; leave a minute for clock drift.
        since = dt_util.now().replace(tzinfo=None) - timedelta(minutes=1)
        self._motion_since.setdefault(serial_number, since)
        if serial_number in self._motion_timers:
            return

        @callback
        def _fire(_now: datetime) -> None:
            self._motion_timers.pop(serial_number, None)
            self._spawn(self._async_motion_job(serial_number, 0))

        self._motion_timers[serial_number] = async_call_later(self.hass, MOTION_DELAY, _fire)

    async def _async_motion_job(self, serial_number: str, busy_retries: int) -> None:
        if self._coordinator.is_device_streaming(serial_number):
            if busy_retries >= BUSY_RETRIES:
                _LOGGER.info("Live view kept %s busy; the scheduled sync fetches the clip", serial_number)
                self._motion_since.pop(serial_number, None)
                return
            await asyncio.sleep(BUSY_RETRY_DELAY)
            await self._async_motion_job(serial_number, busy_retries + 1)
            return
        async with self._lock(serial_number):
            since = self._motion_since.pop(serial_number, None)
            if since is None:
                return
            today = since.date()
            days = [today] if dt_util.now().date() == today else [today, today + timedelta(days=1)]
            await self._async_download(
                serial_number, days, since=since, limit=MAX_CLIPS_PER_MOTION,
                wait_for_new=True,
            )

    async def _async_scheduled_sync(self, _now: datetime) -> None:
        await self.async_sync()

    async def _async_scheduled_cleanup(self, _now: datetime) -> None:
        await self.async_cleanup()

    async def async_sync(
        self, serial_numbers: Iterable[str] | None = None, days: int | None = None
    ) -> dict[str, int]:
        """Download missing clips of the last ``days`` days; return counts."""
        days = max(1, min(days or self.options.sync_days, MAX_SYNC_DAYS))
        today = dt_util.now().date()
        wanted = [today - timedelta(days=offset) for offset in range(days)]
        result: dict[str, int] = {}
        for serial_number in serial_numbers or self._camera_serials():
            if self._stop.is_set():
                break
            if self._coordinator.is_device_streaming(serial_number):
                _LOGGER.info("Skipping media sync of %s during live view", serial_number)
                continue
            async with self._lock(serial_number):
                saved = await self._async_download(
                    serial_number, wanted, since=None, limit=MAX_CLIPS_PER_SYNC
                )
            result[serial_number] = saved
        await self.async_cleanup()
        return result

    async def async_cleanup(self) -> int:
        removed = await self.hass.async_add_executor_job(
            cleanup_folder, self.options.path, self.options.retention_days, dt_util.now().date()
        )
        if removed:
            _LOGGER.info("Media sync removed %d recordings older than %d days", removed, self.options.retention_days)
        return removed

    def _camera_serials(self) -> list[str]:
        return [
            serial
            for serial, device in (self._coordinator.data or {}).items()
            if is_camera_device(device)
        ]

    # -- download ------------------------------------------------------------

    async def _async_download(
        self,
        serial_number: str,
        days: list[date],
        *,
        since: datetime | None,
        limit: int,
        wait_for_new: bool = False,
    ) -> int:
        device = self._coordinator.get_device_for_stream(serial_number)
        client = self._coordinator.client
        if not device or client is None or not is_camera_device(device):
            return 0
        try:
            saved = await self.hass.async_add_executor_job(
                self._download_blocking, client, dict(device), serial_number,
                days, since, limit, wait_for_new,
            )
        except SdPlaybackError as err:
            _LOGGER.warning("Media sync of %s failed: %s", device.get("name", serial_number), err)
            return 0
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception("Media sync of %s failed", device.get("name", serial_number))
            return 0
        for info in saved:
            self.last_saved[serial_number] = info
            self.hass.bus.async_fire(EVENT_RECORDING_SAVED, info)
        if saved:
            _LOGGER.info("Media sync saved %d recordings of %s", len(saved), device.get("name", serial_number))
        return len(saved)

    def _download_blocking(
        self,
        client: Any,
        device: dict[str, Any],
        serial_number: str,
        days: list[date],
        since: datetime | None,
        limit: int,
        wait_for_new: bool,
    ) -> list[dict[str, Any]]:
        root = self.options.path
        folder = camera_folder(device, serial_number)
        saved: list[dict[str, Any]] = []
        session = SdPlaybackSession(client, device, stop_event=self._stop)

        def _open() -> SdPlaybackSession:
            # pycloudedge ends a session after ~35 s without video.
            if not session.is_open:
                session.open()
            return session

        try:
            _open()
            months = {(day.year, day.month) for day in days}
            flagged: set[date] = set()
            for year, month in months:
                flagged.update(_open().days_with_recordings(year, month))
            # A clip written right now may not be flagged yet.
            if wait_for_new:
                flagged.update(days)

            attempts = MOTION_RETRIES if wait_for_new else 1
            for attempt in range(attempts):
                recordings = [
                    rec
                    for day in sorted(flagged.intersection(days))
                    for rec in _open().recordings(day)
                ]
                missing = [
                    rec for rec in recordings
                    if not os.path.exists(recording_path(root, folder, rec))
                ]
                if not wait_for_new or any(rec.end >= since for rec in recordings):
                    break
                if attempt + 1 < attempts and self._stop.wait(MOTION_RETRY_DELAY):
                    return saved

            failures = 0
            for recording in order_downloads(missing, since, limit):
                if self._stop.is_set():
                    break
                target = recording_path(root, folder, recording)
                try:
                    _open()
                    ok = session.download(recording, target, audio=self.options.audio)
                except SdPlaybackError as err:
                    # One clip failing should not cost the others; a fresh
                    # session often helps. Give up after a few in a row.
                    failures += 1
                    _LOGGER.debug("Recording %s of %s failed: %s", recording.key, serial_number, err)
                    session.close()
                    if failures >= MAX_FAILURES_IN_A_ROW:
                        raise
                    continue
                failures = 0
                if ok:
                    saved.append(self._saved_info(device, serial_number, recording, target))
                else:
                    _LOGGER.debug("No video for recording %s of %s", recording.key, serial_number)
        finally:
            session.close()
        return saved

    def _saved_info(
        self, device: dict[str, Any], serial_number: str, recording: Recording, path: str
    ) -> dict[str, Any]:
        tz = dt_util.get_default_time_zone()
        return {
            "serial_number": serial_number,
            "device_name": device.get("name", serial_number),
            "path": path,
            "media_content_id": media_content_id(self.hass, path),
            "start": recording.start.replace(tzinfo=tz).isoformat(),
            "end": recording.end.replace(tzinfo=tz).isoformat(),
            "duration": recording.duration,
            "saved_at": time.time(),
        }
