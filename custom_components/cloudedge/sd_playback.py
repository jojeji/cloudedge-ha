"""SD card recordings of CloudEdge cameras over the P2P session.

The vendor app lists and plays back the camera's SD card recordings over the
same KCP/VVP connection that carries live view. The commands were taken from
a packet capture of the CloudEdge app (version 6.4.1); control messages are
not encrypted, only the media frames are (and pycloudedge decrypts those):

* ``0x8000`` / ``0x8001``: an HTTP/1.0 request to the camera's internal web
  server (``127.0.0.1``) and its JSON answer. Basic auth ``admin:<host_key>``.

  - ``POST /devices/record/search_by_month`` with ``{"month": "YYYYMM"}``
    answers one flag per day of the month (1 = recordings exist).
  - ``POST /devices/record/search_by_day`` with ``{"day": "YYYYMMDD"}``
    answers the clips of that day as ``"HHMMSS-HHMMSS"`` in camera local time.

* ``0x131A`` / ``0x131B``: playback control and its acknowledgement. The
  24-byte payload is little endian: ``u32 0, u32 sub command, u32 0, u16 year,
  u8 month, u8 day, u8 0, u8 hour, u8 minute, u8 second, 2 bytes, u16 0``.
  Sub commands: ``0x10`` start at a time, ``0x06`` seek, ``0x01`` stop.

Playback frames use the live-view frame format (H.264 in 1080p on the
cameras tested, G.711 µ-law audio). After a clip ends the camera continues
with the next clip, so a download stops by itself after the clip's length.

This module does not depend on Home Assistant, so it can move to pycloudedge.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import shutil
import struct
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Callable

_LOGGER = logging.getLogger(__name__)

VVP_MAGIC = 0x56565099
VVP_HEADER = 0x34  # magic, version, sequence, command, auth (32), length

CMD_STOP_LIVE = 0x12FF
CMD_HTTP = 0x8000
CMD_HTTP_REPLY = 0x8001
CMD_PLAYBACK = 0x131A
CMD_PLAYBACK_ACK = 0x131B

PLAYBACK_START = 0x10
PLAYBACK_SEEK = 0x06
PLAYBACK_STOP = 0x01

_START_RESEND_AFTER = 6.0
_START_TAIL = b"\x01\x02"  # sent by the app with start; meaning unknown
_AUTH_SALT = "meari.p2p.ppcs"

SEARCH_BY_MONTH = "/devices/record/search_by_month"
SEARCH_BY_DAY = "/devices/record/search_by_day"


class SdPlaybackError(Exception):
    """The camera did not answer or the P2P session could not be opened."""


@dataclass(frozen=True, order=True)
class Recording:
    """One clip on the camera's SD card, in camera local time."""

    start: datetime
    end: datetime

    @property
    def duration(self) -> float:
        return max(0.0, (self.end - self.start).total_seconds())

    @property
    def key(self) -> str:
        return self.start.strftime("%Y%m%d%H%M%S")


# ---------------------------------------------------------------------------
# Packet building and parsing
# ---------------------------------------------------------------------------


def vvp_auth(host_key: str, seq: int, cmd: int, length: int, licence_id: str | None) -> str:
    """Return the VVP authentication hash (same scheme as live view)."""
    parts = ["admin", host_key[:16], str(VVP_MAGIC), str(seq), str(cmd), str(length), _AUTH_SALT]
    if licence_id:
        parts.append(licence_id)
    return hashlib.md5("|".join(parts).encode()).hexdigest()


def build_vvp_command(
    cmd: int, seq: int, payload: bytes, host_key: str, licence_id: str | None
) -> bytes:
    """Return a VVP command whose length field covers the payload."""
    header = bytearray(VVP_HEADER)
    struct.pack_into(">IIII", header, 0, VVP_MAGIC, 1, seq, cmd)
    header[0x10:0x30] = vvp_auth(host_key, seq, cmd, len(payload), licence_id).encode("ascii")
    struct.pack_into(">I", header, 0x30, len(payload))
    return bytes(header) + payload


def build_http_request(path: str, fields: dict[str, Any], password: str) -> bytes:
    """Return the tunnelled HTTP request exactly as the vendor app sends it."""
    url = f"http://127.0.0.1{path}"
    body = (
        json.dumps({"action": "POST", **fields, "deviceurl": url}, separators=(",", ":"))
        .replace("/", "\\/")
        .encode()
    )
    auth = base64.b64encode(f"admin:{password}".encode()).decode()
    head = (
        f"POST {path} HTTP/1.0\r\n"
        "Host: 127.0.0.1\r\n"
        "User-Agent: Awesome HTTP Client\r\n"
        "Content-Type: text/plain, charset=us-ascii\r\n"
        "Connection: close\r\n"
        f"Authorization: Basic {auth}\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode()
    return head + body


def build_playback(sub: int, when: datetime | None = None) -> bytes:
    """Return the 24-byte playback control payload."""
    payload = struct.pack("<III", 0, sub, 0)
    if when is None:
        return payload + bytes(12)
    tail = _START_TAIL if sub == PLAYBACK_START else b"\x00\x00"
    return (
        payload
        + struct.pack(
            "<HBBBBBB", when.year, when.month, when.day, 0, when.hour, when.minute, when.second
        )
        + tail
        + b"\x00\x00"
    )


def iter_vvp_messages(data: bytes):
    """Yield ``(command, sequence, payload)`` for every VVP message in data."""
    magic = struct.pack(">I", VVP_MAGIC)
    index = data.find(magic)
    while index >= 0:
        if len(data) < index + VVP_HEADER:
            return
        seq, cmd = struct.unpack_from(">II", data, index + 8)
        length = struct.unpack_from(">I", data, index + 0x30)[0]
        start = index + VVP_HEADER
        # HTTP answers carry a length of 0: their JSON runs to the message end.
        end = start + length if 0 < length <= len(data) - start else len(data)
        yield cmd, seq, bytes(data[start:end])
        index = data.find(magic, index + 1)


def parse_json_reply(payload: bytes) -> dict[str, Any]:
    """Return the first JSON object in an HTTP reply payload."""
    start = payload.find(b"{")
    if start < 0:
        raise SdPlaybackError("camera answer contains no JSON")
    depth = 0
    in_string = False
    escaped = False
    for pos in range(start, len(payload)):
        char = payload[pos]
        if in_string:
            if escaped:
                escaped = False
            elif char == 0x5C:
                escaped = True
            elif char == 0x22:
                in_string = False
        elif char == 0x22:
            in_string = True
        elif char == 0x7B:
            depth += 1
        elif char == 0x7D:
            depth -= 1
            if depth == 0:
                return json.loads(payload[start : pos + 1])
    raise SdPlaybackError("camera answer is truncated")


def _http_result(reply: dict[str, Any]) -> list:
    if reply.get("http_code") != 200:
        raise SdPlaybackError(f"camera answered HTTP {reply.get('http_code')}")
    result = reply.get("http_result", "[]")
    return json.loads(result) if isinstance(result, str) else list(result)


def parse_month(reply: dict[str, Any], year: int, month: int) -> list[date]:
    """Return the days of a month that have recordings."""
    days = []
    for index, flag in enumerate(_http_result(reply), start=1):
        if flag:
            try:
                days.append(date(year, month, index))
            except ValueError:
                break
    return days


def parse_day(reply: dict[str, Any], day: date) -> list[Recording]:
    """Return the clips of a day, sorted by start time."""
    recordings = []
    for item in _http_result(reply):
        try:
            first, last = str(item).split("-", 1)
            start = datetime.combine(day, datetime.strptime(first, "%H%M%S").time())
            end = datetime.combine(day, datetime.strptime(last, "%H%M%S").time())
        except ValueError:
            _LOGGER.debug("Skipping unreadable recording entry %r", item)
            continue
        if end < start:  # clip runs past midnight
            end += timedelta(days=1)
        recordings.append(Recording(start, end))
    return sorted(recordings)


# ---------------------------------------------------------------------------
# P2P session
# ---------------------------------------------------------------------------


class _Tap:
    """Reads VVP answers and sends queued commands on the streamer thread.

    KCP state is owned by the streamer thread, so commands are queued here
    and sent from inside ``process_input``/``poll_data``, which the streamer
    calls continuously (camera ACKs arrive at least every few seconds).
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._outbox: list[bytes] = []
        self._answers: list[tuple[int, int, bytes]] = []
        self._changed = threading.Condition(self._lock)

    def attach(self, kcp: Any) -> None:
        if getattr(kcp, "_cloudedge_sd_tap", None) is self:
            return
        process_input = kcp.process_input
        poll_data = kcp.poll_data

        def _process_input(raw):
            result = process_input(raw)
            if result and result[0] in ("data", "iva_data", "iva"):
                self._scan(result[1])
            self._drain(kcp)
            return result

        def _poll_data():
            result = poll_data()
            if result:
                self._scan(result)
            return result

        kcp.process_input = _process_input
        kcp.poll_data = _poll_data
        kcp._cloudedge_sd_tap = self
        self._drain(kcp)

    def _scan(self, data: Any) -> None:
        if not isinstance(data, (bytes, bytearray)) or len(data) < VVP_HEADER:
            return
        found = [
            message
            for message in iter_vvp_messages(bytes(data))
            if message[0] in (CMD_HTTP_REPLY, CMD_PLAYBACK_ACK)
        ]
        if found:
            with self._changed:
                self._answers.extend(found)
                self._changed.notify_all()

    def _drain(self, kcp: Any) -> None:
        with self._lock:
            items, self._outbox = self._outbox, []
        for packet in items:
            kcp.send_iva_data(packet)
        if items:
            with self._changed:
                self._changed.notify_all()

    def wait_sent(self, timeout: float) -> bool:
        """Wait until the streamer thread has sent every queued command."""
        deadline = time.monotonic() + timeout
        with self._changed:
            while self._outbox:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._changed.wait(remaining)
        return True

    def send(self, packet: bytes) -> int:
        """Queue a packet; return a mark for :meth:`wait`."""
        with self._lock:
            self._outbox.append(packet)
            return len(self._answers)

    def wait(self, cmd: int, mark: int, timeout: float) -> bytes | None:
        deadline = time.monotonic() + timeout
        with self._changed:
            while True:
                for answer_cmd, _, payload in self._answers[mark:]:
                    if answer_cmd == cmd:
                        return payload
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._changed.wait(remaining)


class SdPlaybackSession:
    """One P2P session for listing and downloading SD card recordings.

    Blocking: call from an executor thread. ``client`` is an authenticated
    pycloudedge ``CloudEdgeClient`` and ``device`` its device dict.
    """

    def __init__(
        self,
        client: Any,
        device: dict[str, Any],
        *,
        answer_timeout: float = 15.0,
        stop_event: threading.Event | None = None,
    ) -> None:
        self._client = client
        self._device = device
        self._answer_timeout = answer_timeout
        self._stop_event = stop_event or threading.Event()
        self._tap = _Tap()
        self._ready = threading.Event()
        self._recording = threading.Event()
        self._frame_lock = threading.Lock()
        self._video_sink: Callable[[bytes], None] | None = None
        self._audio_sink: Callable[[bytes], None] | None = None
        self._streamer: Any = None
        self._thread: threading.Thread | None = None

    # -- session ---------------------------------------------------------

    def open(self, timeout: float = 90.0) -> None:
        """Wake the camera if needed and open the P2P session."""
        if self.is_open:
            return
        self.close()
        self._ready.clear()
        streamer = self._client.create_streamer(
            self._device,
            on_video=self._on_video,
            on_audio=self._on_audio,
            on_login=self._on_login,
        )
        # Live view stops for playback; do not let the streamer restart it.
        streamer._restart_active_vvp_stream = lambda: False
        self._streamer = streamer
        self._thread = threading.Thread(
            target=streamer.run_session, name="cloudedge-sd-playback", daemon=True
        )
        self._thread.start()
        deadline = time.monotonic() + timeout
        while not self._ready.wait(0.5):
            if self._stop_event.is_set() or time.monotonic() > deadline or not self._thread.is_alive():
                self.close()
                raise SdPlaybackError("P2P session did not open (camera asleep or offline?)")
        # Stop the live stream the session starts with, as the app does.
        self._send_live_command(CMD_STOP_LIVE)
        time.sleep(0.5)

    @property
    def is_open(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and self._ready.is_set())

    def close(self) -> None:
        if self.is_open:
            # Let a final stop command reach the camera before the session ends.
            self._tap.wait_sent(3.0)
        streamer, thread = self._streamer, self._thread
        self._streamer = self._thread = None
        self._ready.clear()
        if streamer is not None:
            streamer.request_stop()
        if thread is not None and thread is not threading.current_thread():
            thread.join(15)

    def __enter__(self) -> SdPlaybackSession:
        self.open()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _on_login(self) -> None:
        session = getattr(self._streamer, "_active_vvp_session", None)
        if not session:
            _LOGGER.debug("pycloudedge exposes no VVP session; SD playback unavailable")
            return
        self._tap.attach(session["kcp"])
        self._ready.set()

    def _on_video(self, data: bytes) -> None:
        if self._recording.is_set():
            with self._frame_lock:
                if self._video_sink is not None:
                    self._video_sink(data)

    def _on_audio(self, data: bytes) -> None:
        if self._recording.is_set():
            with self._frame_lock:
                if self._audio_sink is not None:
                    self._audio_sink(data)

    def _session_values(self) -> dict[str, Any]:
        session = getattr(self._streamer, "_active_vvp_session", None)
        if not session or not self.is_open:
            raise SdPlaybackError("P2P session closed")
        return session

    def _next_sequence(self) -> int:
        session = self._session_values()
        sequence = session["next_sequence"]
        session["next_sequence"] = sequence + 1
        return sequence

    def _send(self, cmd: int, payload: bytes) -> int:
        session = self._session_values()
        packet = build_vvp_command(
            cmd, self._next_sequence(), payload, session["host_key"], session["licence_id"]
        )
        return self._tap.send(packet)

    def _send_live_command(self, cmd: int) -> None:
        """Send a classic live-view command with pycloudedge's own builder."""
        from cloudedge.p2p.p2p_streamer import build_vvp_packet

        session = self._session_values()
        self._tap.send(
            build_vvp_packet(
                cmd=cmd,
                seq=self._next_sequence(),
                host_key=session["host_key"],
                param=8,
                video_id=session.get("video_id", 0),
                licence_id=session["licence_id"],
            )
        )

    # -- queries ---------------------------------------------------------

    def _http(self, path: str, fields: dict[str, Any]) -> dict[str, Any]:
        password = self._device.get("host_key") or self._session_values()["host_key"]
        mark = self._send(CMD_HTTP, build_http_request(path, fields, password))
        answer = self._tap.wait(CMD_HTTP_REPLY, mark, self._answer_timeout)
        if answer is None:
            raise SdPlaybackError(f"camera did not answer {path}")
        return parse_json_reply(answer)

    def days_with_recordings(self, year: int, month: int) -> list[date]:
        reply = self._http(
            SEARCH_BY_MONTH, {"rec_type": 0, "videoid": 0, "month": f"{year:04d}{month:02d}"}
        )
        return parse_month(reply, year, month)

    def recordings(self, day: date) -> list[Recording]:
        reply = self._http(
            SEARCH_BY_DAY,
            {"rec_type": 0, "videoid": 0, "version": 1, "day": day.strftime("%Y%m%d")},
        )
        return parse_day(reply, day)

    # -- download --------------------------------------------------------

    def download(
        self,
        recording: Recording,
        target: str,
        *,
        audio: bool = True,
        margin: float = 1.5,
        ffmpeg: str = "ffmpeg",
    ) -> bool:
        """Play one clip back and store it as MP4. Returns False without video."""
        workdir = tempfile.mkdtemp(prefix="cloudedge_sd_")
        video_path = os.path.join(workdir, "video.h264")
        audio_path = os.path.join(workdir, "audio.ulaw")
        frames = 0
        first_frame = last_frame = 0.0
        try:
            with open(video_path, "wb") as video, open(audio_path, "wb") as sound:

                def _video(data: bytes) -> None:
                    nonlocal frames, first_frame, last_frame
                    now = time.monotonic()
                    if not frames:
                        first_frame = now
                    last_frame = now
                    frames += 1
                    video.write(data)

                with self._frame_lock:
                    self._video_sink = _video
                    self._audio_sink = sound.write if audio else None
                self._recording.set()
                try:
                    start = build_playback(PLAYBACK_START, recording.start)
                    mark = self._send(CMD_PLAYBACK, start)
                    begin = time.monotonic()
                    resent = False
                    # pycloudedge skips missing KCP segments while no video
                    # flows, which can drop the acknowledgement: the first
                    # playback frame confirms the start as well.
                    while not frames and self._tap.wait(CMD_PLAYBACK_ACK, mark, 0.25) is None:
                        waited = time.monotonic() - begin
                        if self._stop_event.is_set() or not self.is_open:
                            raise SdPlaybackError("P2P session closed")
                        if not resent and waited > _START_RESEND_AFTER:
                            self._send(CMD_PLAYBACK, start)
                            resent = True
                        elif waited > self._answer_timeout:
                            raise SdPlaybackError("camera did not acknowledge playback")
                    started = time.monotonic()
                    # Count the clip from its first frame: the camera needs a
                    # moment to seek, and continues with the next clip after.
                    while not self._stop_event.wait(0.25):
                        now = time.monotonic()
                        if not frames:
                            if now - started > self._answer_timeout or not self.is_open:
                                break
                        elif now - first_frame >= recording.duration + margin or not self.is_open:
                            break
                finally:
                    self._recording.clear()
                    with self._frame_lock:
                        self._video_sink = self._audio_sink = None
                    if self.is_open:
                        self._send(CMD_PLAYBACK, build_playback(PLAYBACK_STOP))
            if not frames:
                return False
            elapsed = max(last_frame - first_frame, 0.5)
            fps = min(30, max(5, round(frames / elapsed)))
            has_audio = audio and os.path.getsize(audio_path) > 0
            _mux(
                ffmpeg, video_path, audio_path if has_audio else None, target,
                fps=fps, duration=recording.duration,
            )
            return True
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


def _mux(
    ffmpeg: str,
    video_path: str,
    audio_path: str | None,
    target: str,
    *,
    fps: int,
    duration: float,
) -> None:
    """Write H.264 (+ µ-law audio as AAC) into an MP4 file, atomically."""
    os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
    partial = f"{target}.part"
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
           "-r", str(fps), "-f", "h264", "-i", video_path]
    if audio_path:
        cmd += ["-f", "mulaw", "-ar", "8000", "-ac", "1", "-i", audio_path]
    cmd += ["-map", "0:v:0", "-c:v", "copy"]
    if audio_path:
        cmd += ["-map", "1:a:0", "-c:a", "aac", "-b:a", "32k"]
    if duration > 0:
        cmd += ["-t", f"{duration:.2f}"]
    cmd += ["-movflags", "+faststart", "-f", "mp4", partial]
    result = subprocess.run(cmd, capture_output=True, timeout=120, check=False)
    if result.returncode != 0 or not os.path.exists(partial):
        with contextlib.suppress(OSError):
            os.remove(partial)
        raise SdPlaybackError(
            f"ffmpeg failed: {result.stderr.decode(errors='replace').strip()[-300:]}"
        )
    os.replace(partial, target)
