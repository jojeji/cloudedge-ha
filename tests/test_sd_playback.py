"""SD card recordings: VVP commands, camera answers and the download session."""
import base64
import hashlib
import json
import struct
import threading
from datetime import date, datetime

import pytest

from custom_components.cloudedge import sd_playback as sd

HOST_KEY = "0123456789abcdef0123456789abcdef"  # not a real key
LICENCE = "00000000000000000001"


def vvp_reply(cmd, seq, payload, length=None):
    header = bytearray(sd.VVP_HEADER)
    struct.pack_into(">IIII", header, 0, sd.VVP_MAGIC, 1, seq, cmd)
    struct.pack_into(">I", header, 0x30, len(payload) if length is None else length)
    return bytes(header) + payload


def http_reply(result):
    body = json.dumps({"http_code": 200, "http_result": json.dumps(result)})
    # The camera pads the answer; its length field is 0.
    return vvp_reply(sd.CMD_HTTP_REPLY, 4, body.encode() + b"\x00" * 3, length=0)


def test_command_header_authenticates_the_payload_length():
    payload = b"x" * 24
    packet = sd.build_vvp_command(sd.CMD_PLAYBACK, 7, payload, HOST_KEY, LICENCE)

    magic, version, seq, cmd = struct.unpack_from(">IIII", packet)
    assert (magic, version, seq, cmd) == (sd.VVP_MAGIC, 1, 7, sd.CMD_PLAYBACK)
    assert struct.unpack_from(">I", packet, 0x30)[0] == 24
    assert packet[sd.VVP_HEADER:] == payload
    expected = hashlib.md5(
        f"admin|{HOST_KEY[:16]}|{sd.VVP_MAGIC}|7|{sd.CMD_PLAYBACK}|24|meari.p2p.ppcs|{LICENCE}".encode()
    ).hexdigest()
    assert packet[0x10:0x30].decode() == expected


def test_http_request_matches_the_vendor_app():
    request = sd.build_http_request(sd.SEARCH_BY_MONTH, {"rec_type": 0, "videoid": 0, "month": "202612"}, HOST_KEY)

    head, body = request.split(b"\r\n\r\n")
    assert head.startswith(b"POST /devices/record/search_by_month HTTP/1.0\r\nHost: 127.0.0.1\r\n")
    auth = base64.b64encode(f"admin:{HOST_KEY}".encode())
    assert b"Authorization: Basic " + auth in head
    assert f"Content-Length: {len(body)}".encode() in head
    assert body == (
        b'{"action":"POST","rec_type":0,"videoid":0,"month":"202612",'
        b'"deviceurl":"http:\\/\\/127.0.0.1\\/devices\\/record\\/search_by_month"}'
    )


def test_playback_payloads():
    when = datetime(2026, 12, 17, 7, 38, 4)
    assert sd.build_playback(sd.PLAYBACK_START, when).hex() == (
        "00000000" "10000000" "00000000" "ea070c11" "00072604" "01020000"
    )
    assert sd.build_playback(sd.PLAYBACK_SEEK, datetime(2026, 12, 16, 10, 27, 33)).hex() == (
        "00000000" "06000000" "00000000" "ea070c10" "000a1b21" "00000000"
    )
    assert sd.build_playback(sd.PLAYBACK_STOP) == struct.pack("<III", 0, 1, 0) + bytes(12)


def test_answers_are_found_inside_transport_frames():
    ack = vvp_reply(sd.CMD_PLAYBACK_ACK, 6, struct.pack("<III", 12, 0x10, 0))
    data = b"\xff\x01" + bytes(18) + http_reply([1, 0]) + ack

    messages = list(sd.iter_vvp_messages(data))

    assert [cmd for cmd, _, _ in messages] == [sd.CMD_HTTP_REPLY, sd.CMD_PLAYBACK_ACK]
    assert sd.parse_json_reply(messages[0][2])["http_code"] == 200


def test_month_and_day_answers():
    month = sd.parse_json_reply(http_reply([1, 0, 1] + [0] * 28))
    assert sd.parse_month(month, 2026, 12) == [date(2026, 12, 1), date(2026, 12, 3)]
    # February has fewer days than the flags the camera sends.
    february = sd.parse_json_reply(http_reply([0] * 28 + [1, 1, 1]))
    assert sd.parse_month(february, 2026, 2) == []

    day = sd.parse_json_reply(http_reply(["102733-102743", "075334-075344", "bad", "235955-000005"]))
    recordings = sd.parse_day(day, date(2026, 12, 16))

    assert [rec.key for rec in recordings] == ["20261216075334", "20261216102733", "20261216235955"]
    assert recordings[0].duration == 10
    assert recordings[-1].end == datetime(2026, 12, 17, 0, 0, 5)


def test_failed_http_answer_raises():
    reply = {"http_code": 401, "http_result": "[]"}
    with pytest.raises(sd.SdPlaybackError):
        sd.parse_month(reply, 2026, 12)
    with pytest.raises(sd.SdPlaybackError):
        sd.parse_json_reply(b'{"http_code":200,"http_result":"[1,')


class FakeKcp:
    """Answers commands like the camera; the streamer thread is simulated."""

    drop_playback_ack = False

    def __init__(self, streamer):
        self.streamer = streamer
        self.sent = []

    def process_input(self, raw):
        return ("data", raw)

    def poll_data(self):
        return None

    def send_iva_data(self, packet):
        self.sent.append(packet)
        cmd = struct.unpack_from(">I", packet, 12)[0]
        if cmd == sd.CMD_HTTP:
            if b"search_by_month" in packet:
                answer = http_reply([1] * 17 + [0] * 14)
            else:
                answer = http_reply(["102733-102743"])
            self.streamer.deliver(answer)
        elif cmd == sd.CMD_PLAYBACK:
            sub = struct.unpack_from("<I", packet, sd.VVP_HEADER + 4)[0]
            if not self.drop_playback_ack:
                self.streamer.deliver(vvp_reply(sd.CMD_PLAYBACK_ACK, 0, struct.pack("<III", 12, sub, 0)))
            if sub == sd.PLAYBACK_START:
                self.streamer.playing.set()


class FakeStreamer:
    def __init__(self, on_video, on_audio, on_login):
        self.on_video, self.on_audio, self.on_login = on_video, on_audio, on_login
        self.kcp = FakeKcp(self)
        self._active_vvp_session = {
            "kcp": self.kcp, "host_key": HOST_KEY, "licence_id": LICENCE,
            "video_id": 0, "next_sequence": 1,
        }
        self.stop = threading.Event()
        self.playing = threading.Event()
        self.inbox = []
        self.lock = threading.Lock()

    def deliver(self, data):
        with self.lock:
            self.inbox.append(data)

    def request_stop(self):
        self.stop.set()

    def run_session(self):
        self.on_login()
        while not self.stop.wait(0.01):
            with self.lock:
                items, self.inbox = self.inbox, []
            for item in items:
                self.kcp.process_input(item)
            # Empty input still drives the command queue, like ACKs do.
            self.kcp.process_input(b"")
            if self.playing.is_set():
                self.on_video(b"\x00\x00\x00\x01" + b"\x65" * 10)
                self.on_audio(b"\xff" * 80)


class FakeClient:
    def __init__(self):
        self.streamers = []

    def create_streamer(self, device, on_video, on_audio, on_login):
        streamer = FakeStreamer(on_video, on_audio, on_login)
        self.streamers.append(streamer)
        return streamer


def test_session_lists_and_downloads(tmp_path, monkeypatch):
    client = FakeClient()
    muxed = {}

    def fake_mux(ffmpeg, video, audio, target, *, fps, duration):
        muxed.update(video=open(video, "rb").read(), audio=audio and open(audio, "rb").read(),
                     target=target, fps=fps, duration=duration)
        open(target, "wb").write(b"mp4")

    monkeypatch.setattr(sd, "_mux", fake_mux)
    device = {"name": "Carport", "host_key": HOST_KEY}

    with sd.SdPlaybackSession(client, device, answer_timeout=2) as session:
        days = session.days_with_recordings(2026, 12)
        recordings = session.recordings(date(2026, 12, 16))
        recording = sd.Recording(recordings[0].start, recordings[0].start.replace(second=34))
        target = tmp_path / "clip.mp4"
        assert session.download(recording, str(target), margin=0.2)

    assert days[-1] == date(2026, 12, 17) and len(days) == 17
    assert recordings == [sd.Recording(datetime(2026, 12, 16, 10, 27, 33), datetime(2026, 12, 16, 10, 27, 43))]
    assert target.read_bytes() == b"mp4"
    assert muxed["video"].startswith(b"\x00\x00\x00\x01") and muxed["audio"]
    assert muxed["duration"] == 1.0
    commands = [struct.unpack_from(">I", packet, 12)[0] for packet in client.streamers[0].kcp.sent]
    # Live view stops first; playback is stopped after the clip.
    assert commands[0] == sd.CMD_STOP_LIVE
    assert commands[-2:] == [sd.CMD_PLAYBACK, sd.CMD_PLAYBACK]
    assert client.streamers[0].stop.is_set()


def test_first_frame_confirms_playback_when_the_ack_is_lost(tmp_path, monkeypatch):
    monkeypatch.setattr(FakeKcp, "drop_playback_ack", True)
    monkeypatch.setattr(sd, "_mux", lambda *args, **kwargs: open(args[3], "wb").write(b"mp4"))
    client = FakeClient()
    start = datetime(2026, 12, 16, 10, 27, 33)

    with sd.SdPlaybackSession(client, {"host_key": HOST_KEY}, answer_timeout=2) as session:
        assert session.download(sd.Recording(start, start.replace(second=34)), str(tmp_path / "c.mp4"), margin=0.2)


def test_session_without_login_raises():
    class SilentStreamer(FakeStreamer):
        def run_session(self):
            self.stop.wait(5)

    class SilentClient(FakeClient):
        def create_streamer(self, device, on_video, on_audio, on_login):
            return SilentStreamer(on_video, on_audio, on_login)

    stop = threading.Event()
    session = sd.SdPlaybackSession(SilentClient(), {}, stop_event=stop)
    stop.set()
    with pytest.raises(sd.SdPlaybackError):
        session.open(timeout=5)
