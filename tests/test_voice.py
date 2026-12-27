"""Voice commands: parsing, utterance handling, serial packets and runtime actions.

Recognition is faked; no microphone, robot or Vosk model is needed.
"""

import struct
import threading

from fastapi.testclient import TestClient
import pytest

from backend.app import create_app
from backend.config import Settings
from backend.hardware import AUDIO_MAGIC, END_MAGIC, FRAME_MAGIC, FrameParser, SerialDisplay, display_message
from backend.policy import PolicyConfig
from backend.voice import MAX_BYTES, NOT_UNDERSTOOD, PHRASES, VoiceControl, load_voice, parse_command
from tests.camera_helpers import DecodeProcessor
from tests.test_hardware import Factory, FakePort, RecordingAdapter, snapshot


def packet(magic, sequence, payload=b""):
    return magic + struct.pack("<II", len(payload), sequence) + payload


@pytest.mark.parametrize("text, name", [
    ("start timer", "timer_start"), ("  Start   the TIMER ", "timer_start"), ("what time is it", "show_clock"),
    ("dismiss", "dismiss"), ("sound on", "unmute"), ("be quiet", "mute"), ("play music", "music_play"),
    ("", "none"), ("open the fridge", "none"),
])
def test_text_maps_to_commands(text, name):
    assert parse_command(text).name == name


def test_every_phrase_is_short_and_maps_to_a_command():
    assert all(parse_command(phrase) is not NOT_UNDERSTOOD for phrase in PHRASES)
    assert all(len(parse_command(phrase).label) <= 20 for phrase in PHRASES)


def run(control):
    control._executor.shutdown(wait=True)


def test_utterances_are_recognised_once_and_capped():
    heard, done = [], threading.Event()
    calls = []

    def recognizer(pcm):
        calls.append(len(pcm))
        return "start timer"

    control = VoiceControl(recognizer, lambda command, text: heard.append((command.name, text)))
    control.audio(1, b"\x01\x00" * 4000)
    control.audio(1, b"\x01\x00" * (MAX_BYTES // 2))
    control.end(1)
    control.audio(2, b"\x02\x00" * 10)  # Too short to recognise.
    control.end(2)
    control.end(3)  # End without audio.
    run(control)
    assert calls == [MAX_BYTES], "audio is capped at the maximum utterance length"
    assert heard == [("timer_start", "start timer"), ("none", ""), ("none", "")]


def test_a_new_utterance_discards_unfinished_audio_and_failures_are_contained():
    heard = []

    def recognizer(pcm):
        raise RuntimeError("model crashed")

    control = VoiceControl(recognizer, lambda command, text: heard.append(command.name))
    control.audio(1, b"\x00" * 10000)
    control.audio(2, b"\x00" * 8000)
    control.end(1)  # Stale end: utterance 2 is current.
    run(control)
    assert heard == ["none"]


def test_missing_model_disables_voice(tmp_path, caplog):
    assert load_voice(tmp_path / "missing", lambda *args: None) is None
    assert "Voice control off" in caplog.text


def test_parser_separates_frames_audio_and_end_markers():
    parser = FrameParser(1000)
    stream = (b"noise" + packet(AUDIO_MAGIC, 7, b"\x01\x02" * 4) + packet(FRAME_MAGIC, 1, b"jpeg")
              + packet(END_MAGIC, 7) + packet(AUDIO_MAGIC, 8, b"\x01")  # odd length: rejected
              + packet(END_MAGIC, 9, b"x"))  # end markers carry no payload
    packets = parser.feed_packets(stream[:20]) + parser.feed_packets(stream[20:])
    assert packets == [(AUDIO_MAGIC, 7, b"\x01\x02" * 4), (FRAME_MAGIC, 1, b"jpeg"), (END_MAGIC, 7, b"")]
    assert FrameParser(1000).feed(stream) == [b"jpeg"], "feed() keeps returning only JPEGs"


def test_serial_thread_dispatches_audio_and_sends_commands_once_per_id():
    audio, ends = [], []
    port = FakePort(incoming=packet(AUDIO_MAGIC, 3, b"\x00\x01" * 2) + packet(END_MAGIC, 3))
    display = SerialDisplay("/dev/fake", serial_factory=Factory([port]), local_time=lambda: 0.0)
    display.on_audio = lambda utterance, pcm: audio.append((utterance, pcm))
    display.on_audio_end = ends.append
    display.set_voice_available(True)
    display.deliver(display_message(snapshot("happy")))
    display.receive()
    assert audio == [(3, b"\x00\x01" * 2)] and ends == [3]
    assert port.lines[-1]["vo"] == 1 and "ci" not in port.lines[-1]
    display.send_command("timer_start", "Start timer")
    assert display._pending.qsize() == 1, "a command is written without waiting for the heartbeat"
    display.deliver(display._pending.get_nowait())
    assert {k: port.lines[-1][k] for k in ("ci", "cmd", "vt")} == {"ci": 1, "cmd": "timer_start", "vt": "Start timer"}
    display.send_command("none", "Sorry?")
    display.deliver(display._pending.get_nowait())
    assert port.lines[-1]["ci"] == 2


def test_runtime_runs_backend_commands_and_forwards_robot_commands():
    adapter = RecordingAdapter()
    app = create_app(config=PolicyConfig(), run_ticker=False, processor_factory=DecodeProcessor,
                     display_adapter=adapter)
    runtime = app.state.runtime
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.receive_json()
        client.portal.call(runtime.voice_command, parse_command("be quiet"), "be quiet")
        state = ws.receive_json()
        assert state["muted"] is True
        assert state["events"][-1]["kind"] == "voice_command" and state["events"][-1]["message"] == "Voice: Muted"
        client.portal.call(runtime.voice_command, parse_command("dismiss"), "dismiss")
        assert ws.receive_json()["events"][-1]["message"] == "Voice: No reminder"
        client.portal.call(runtime.voice_command, parse_command("start timer"), "start timer")
        ws.receive_json()
        client.portal.call(runtime.voice_command, NOT_UNDERSTOOD, "")
        assert ws.receive_json()["events"][-1]["message"] == "Voice: not understood"
    assert adapter.commands == [("none", "Muted"), ("none", "No reminder"), ("timer_start", "Start timer"),
                                ("none", "Sorry?")]
    assert adapter.voice_available is False, "no voice config: hold-to-talk stays off"


def test_voice_settings():
    assert Settings.from_env({}).voice.enabled is True
    assert Settings.from_env({"POMO_VOICE_ENABLED": "false"}).voice.enabled is False
    assert str(Settings.from_env({"POMO_VOICE_MODEL_PATH": "/tmp/model"}).voice.model_path) == "/tmp/model"
    with pytest.raises(ValueError):
        Settings.from_env({"POMO_VOICE_ENABLED": "maybe"})
