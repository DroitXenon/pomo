"""Optional USB serial adapter for the CoreS3 robot.

The backend remains the only owner of behaviour. Host to device: each
published snapshot becomes one compact JSON line (display, reminder, sound and
whether the robot camera should stream). Device to host: binary JPEG frames
from the robot camera, framed as MAGIC + uint32 length + uint32 sequence
(little-endian) + JPEG bytes. While the face is held for voice control, the
device also sends 16 kHz PCM chunks as AUDIO_MAGIC packets (the sequence field is
the utterance number) and an empty END_MAGIC packet when it is released. A
dedicated thread does all serial I/O, so a slow or missing device never blocks
the event loop.
"""

import json
import logging
import queue
import struct
import threading
import time

LOG = logging.getLogger("pomo.hardware")
MESSAGE_VERSION = 1
FRAME_MAGIC = b"PJPG"
AUDIO_MAGIC = b"PAUD"
END_MAGIC = b"PEND"
MAX_AUDIO_CHUNK = 16384
FRAME_HEADER = struct.Struct("<4sII")


def display_message(snapshot):
    """Return the device message for a backend snapshot (see docs/protocol.md)."""
    reminder = snapshot["reminder"]
    return {
        "v": MESSAGE_VERSION,
        "display": snapshot["display"],
        "reminder": reminder["id"] if reminder["active"] else 0,
        "stage": reminder["stage"],
        "sound": not snapshot["muted"],
        "standby": snapshot["standby"],
        "camera": bool(snapshot.get("input_source") == "robot" and snapshot.get("powered_on")
                       and snapshot.get("monitoring_enabled")),
    }


def local_epoch():
    """Seconds since 1970 in the laptop's local time zone, for the robot clock."""
    now = time.time()
    return now + time.localtime(now).tm_gmtoff


class FrameParser:
    """Extract framed packets from the device byte stream, resynchronising on MAGIC."""

    def __init__(self, max_bytes):
        self.max_bytes = max_bytes
        self.buffer = bytearray()

    def reset(self):
        self.buffer.clear()

    def _valid(self, magic, length):
        if magic == FRAME_MAGIC:
            return 0 < length <= self.max_bytes
        if magic == AUDIO_MAGIC:
            return 0 < length <= MAX_AUDIO_CHUNK and length % 2 == 0
        return length == 0  # END_MAGIC

    def feed_packets(self, data):
        """Return (magic, sequence, payload) for every complete packet."""
        self.buffer.extend(data)
        packets = []
        while True:
            starts = [i for i in (self.buffer.find(m) for m in (FRAME_MAGIC, AUDIO_MAGIC, END_MAGIC)) if i >= 0]
            if not starts:
                # Keep a possible partial MAGIC at the end; drop other noise.
                del self.buffer[:max(0, len(self.buffer) - (len(FRAME_MAGIC) - 1))]
                return packets
            del self.buffer[:min(starts)]
            if len(self.buffer) < FRAME_HEADER.size:
                return packets
            magic, length, sequence = FRAME_HEADER.unpack_from(self.buffer)
            if not self._valid(magic, length):
                del self.buffer[:len(FRAME_MAGIC)]
                continue
            end = FRAME_HEADER.size + length
            if len(self.buffer) < end:
                return packets
            packets.append((magic, sequence, bytes(self.buffer[FRAME_HEADER.size:end])))
            del self.buffer[:end]

    def feed(self, data):
        """Return only the camera JPEGs (other packets are consumed and dropped)."""
        return [payload for magic, _, payload in self.feed_packets(data) if magic == FRAME_MAGIC]


class SerialDisplay:
    """Latest-value serial writer with reconnect and explicit shutdown."""

    def __init__(self, port, baudrate=115200, *, serial_factory=None,
                 clock=time.monotonic, local_time=None, retry_seconds=2.0, heartbeat_seconds=2.0,
                 max_frame_bytes=524288, read_timeout=0.05):
        self.port = port
        self.baudrate = baudrate
        self._serial_factory = serial_factory
        self._clock = clock
        self.retry_seconds = retry_seconds
        self.heartbeat_seconds = heartbeat_seconds
        self.status = "disconnected"
        self._device = None
        self._next_attempt = 0.0
        self._last_sent = None
        self._last_write = None
        self._latest = None
        self._pending = queue.Queue(maxsize=1)
        self._stop = threading.Event()
        self._thread = None
        self.read_timeout = read_timeout
        self._local_time = local_time or local_epoch
        self._weather = {}
        self._timer = {}
        self._voice = {}
        self._command = {}
        self._command_id = 0
        self.parser = FrameParser(max_frame_bytes)
        self.on_frame = None  # Called on the serial thread with each JPEG.
        self.on_audio = None  # Called on the serial thread with (utterance, pcm).
        self.on_audio_end = None  # Called on the serial thread with the utterance number.
        self.frames_received = 0

    def set_weather(self, fields):
        """Replace the weather fields added to each line (called from the event loop)."""
        self._weather = dict(fields)

    def set_timer(self, fields):
        """Pomodoro durations for the robot's timer page (seconds and session count)."""
        self._timer = dict(fields)

    def set_voice_available(self, available):
        """Tell the robot whether hold-to-talk can be used ("vo")."""
        self._voice = {"vo": 1 if available else 0}
        self._kick()

    def send_command(self, name, label):
        """Ask the robot to run a voice command once and show its label.

        The command repeats on later lines with the same "ci" so a lost line is
        recovered; the robot runs each new "ci" once.
        """
        self._command_id += 1
        self._command = {"ci": self._command_id, "cmd": name, "vt": label[:20]}
        self._kick()

    def _kick(self):
        """Write soon instead of waiting for the next heartbeat."""
        message = self._latest or self._last_sent
        if message is None:
            return
        try:
            self._pending.put_nowait(message)
        except queue.Full:
            pass

    def _line(self, message):
        # Local wall time, weather, timer settings, voice state and the latest
        # voice command ride on every line, including heartbeats, without
        # affecting publish() de-duplication.
        return {**message, "time": int(self._local_time()), **self._weather, **self._timer,
                **self._voice, **self._command}

    def publish(self, snapshot):
        """Queue the newest message without blocking; older pending ones are replaced."""
        message = display_message(snapshot)
        if message == self._latest:
            return
        self._latest = message
        try:
            self._pending.get_nowait()
        except queue.Empty:
            pass
        try:
            self._pending.put_nowait(message)
        except queue.Full:  # pragma: no cover - single producer under the runtime lock
            pass

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="pomo-serial", daemon=True)
            self._thread.start()

    def close(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        self._disconnect()
        self.status = "disconnected"

    def _run(self):
        while not self._stop.is_set():
            try:
                # With an open port, the blocking serial read paces the loop.
                message = (self._pending.get_nowait() if self._device is not None
                           else self._pending.get(timeout=self.read_timeout))
            except queue.Empty:
                message = None
            self.deliver(message)
            self.receive()

    def receive(self):
        """Read available device bytes and hand complete JPEG frames to on_frame."""
        if self._device is None:
            return 0
        try:
            data = self._device.read(65536)
        except Exception as error:
            self._fail(error)
            return 0
        if data and b"pomo-robot " in data:
            # Best-effort: the firmware sends one plain-text status line per boot.
            line = data[data.index(b"pomo-robot "):].split(b"\n", 1)[0][:120]
            LOG.info("Robot: %s", line.decode("ascii", "replace"))
        frames = 0
        for magic, sequence, payload in (self.parser.feed_packets(data) if data else []):
            if magic == FRAME_MAGIC:
                frames += 1
                self.frames_received += 1
                handler, args = self.on_frame, (payload,)
            elif magic == AUDIO_MAGIC:
                handler, args = self.on_audio, (sequence, payload)
            else:
                handler, args = self.on_audio_end, (sequence,)
            if handler is not None:
                try:
                    handler(*args)
                except Exception:
                    LOG.exception("Robot packet handler failed")
        return frames

    def deliver(self, message=None):
        """Write a new message, or repeat the last one as a heartbeat when due."""
        if message is None:
            if self._last_sent is None or (
                    self._last_write is not None
                    and self._clock() - self._last_write < self.heartbeat_seconds):
                return False
            message = self._last_sent
        if not self._connect():
            # Keep the newest state so it is sent after reconnecting.
            self._last_sent = message
            return False
        line = (json.dumps(self._line(message), separators=(",", ":")) + "\n").encode("ascii")
        try:
            self._device.write(line)
            self._device.flush()
        except Exception as error:
            self._fail(error)
            self._last_sent = message
            return False
        self._last_sent = message
        self._last_write = self._clock()
        return True

    def _connect(self):
        if self._device is not None:
            return True
        now = self._clock()
        if now < self._next_attempt:
            return False
        self._next_attempt = now + self.retry_seconds
        try:
            factory = self._serial_factory
            if factory is None:
                import serial
                factory = serial.Serial
            self._device = factory(self.port, self.baudrate, timeout=self.read_timeout, write_timeout=1)
            self.parser.reset()
        except Exception as error:
            if self.status != "unavailable":
                LOG.warning("Robot display unavailable on %s: %s", self.port, error)
            self.status = "unavailable"
            return False
        self.status = "connected"
        LOG.info("Robot display connected on %s", self.port)
        return True

    def _fail(self, error):
        LOG.warning("Robot display disconnected from %s: %s", self.port, error)
        self._disconnect()
        self.status = "unavailable"
        self._next_attempt = self._clock() + self.retry_seconds

    def _disconnect(self):
        device, self._device = self._device, None
        if device is not None:
            try:
                device.close()
            except Exception:
                pass
