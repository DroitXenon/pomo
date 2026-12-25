"""Hold-to-talk voice commands from the CoreS3 microphone, recognised offline.

The robot streams 16 kHz mono PCM while the face is held and marks the end of
the utterance. Audio is kept only in memory until it is recognised with Vosk
against a fixed command grammar, then discarded; it is never logged or stored.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import threading

LOG = logging.getLogger("pomo.voice")
SAMPLE_RATE = 16000
MAX_SECONDS = 8
MAX_BYTES = SAMPLE_RATE * 2 * MAX_SECONDS
MODEL_DIR = "vosk-model-small-en-us-0.15"


@dataclass(frozen=True)
class VoiceCommand:
    name: str      # Robot command or backend action.
    label: str     # Short text shown on the robot.
    robot: bool    # True: run on the robot; False: run by the backend.


_COMMANDS = {
    "start timer": VoiceCommand("timer_start", "Start timer", True),
    "start the timer": VoiceCommand("timer_start", "Start timer", True),
    "pause timer": VoiceCommand("timer_pause", "Pause timer", True),
    "pause the timer": VoiceCommand("timer_pause", "Pause timer", True),
    "stop timer": VoiceCommand("timer_pause", "Pause timer", True),
    "reset timer": VoiceCommand("timer_reset", "Reset timer", True),
    "reset the timer": VoiceCommand("timer_reset", "Reset timer", True),
    "show timer": VoiceCommand("show_timer", "Timer", True),
    "show weather": VoiceCommand("show_weather", "Weather", True),
    "what's the weather": VoiceCommand("show_weather", "Weather", True),
    "weather": VoiceCommand("show_weather", "Weather", True),
    "what time is it": VoiceCommand("show_clock", "Clock", True),
    "show clock": VoiceCommand("show_clock", "Clock", True),
    "show face": VoiceCommand("show_face", "Face", True),
    "go home": VoiceCommand("show_face", "Face", True),
    "play music": VoiceCommand("music_play", "Play music", True),
    "stop music": VoiceCommand("music_stop", "Stop music", True),
    "stop": VoiceCommand("music_stop", "Stop", True),
    "dismiss": VoiceCommand("dismiss", "Dismissed", False),
    "i'm back": VoiceCommand("dismiss", "Welcome back", False),
    "mute": VoiceCommand("mute", "Muted", False),
    "sound off": VoiceCommand("mute", "Muted", False),
    "be quiet": VoiceCommand("mute", "Muted", False),
    "sound on": VoiceCommand("unmute", "Sound on", False),
    "next page": VoiceCommand("next_page", "Next", True),
}
PHRASES = tuple(_COMMANDS)
NOT_UNDERSTOOD = VoiceCommand("none", "Sorry?", True)


def parse_command(text):
    """Map recognised text to a command; anything else is not understood."""
    return _COMMANDS.get(" ".join(text.lower().split()), NOT_UNDERSTOOD)


def default_model_path():
    return Path(__file__).resolve().parents[1] / "models" / MODEL_DIR


class VoskRecognizer:
    """Grammar-restricted Vosk recogniser; loads the model once."""

    def __init__(self, model_path):
        import vosk
        vosk.SetLogLevel(-1)
        self.model = vosk.Model(str(model_path))
        self.grammar = json.dumps(list(PHRASES) + ["[unk]"])
        self._vosk = vosk

    def __call__(self, pcm):
        recognizer = self._vosk.KaldiRecognizer(self.model, SAMPLE_RATE, self.grammar)
        recognizer.AcceptWaveform(pcm)
        return json.loads(recognizer.FinalResult()).get("text", "").replace("[unk]", "").strip()


class VoiceControl:
    """Collect utterances from the serial thread and recognise them on a worker."""

    def __init__(self, recognizer, on_command):
        self.recognize = recognizer
        self.on_command = on_command
        self._lock = threading.Lock()
        self._utterance = None
        self._audio = bytearray()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pomo-voice")

    def audio(self, utterance, pcm):
        with self._lock:
            if utterance != self._utterance:
                self._utterance = utterance
                self._audio = bytearray()
            room = MAX_BYTES - len(self._audio)
            if room > 0:
                self._audio.extend(pcm[:room])

    def end(self, utterance):
        with self._lock:
            pcm = bytes(self._audio) if utterance == self._utterance else b""
            self._utterance, self._audio = None, bytearray()
        self._executor.submit(self._recognize, pcm)

    def _recognize(self, pcm):
        try:
            text = self.recognize(pcm) if len(pcm) >= SAMPLE_RATE // 5 else ""
        except Exception:
            LOG.exception("Voice recognition failed")
            text = ""
        command = parse_command(text)
        LOG.info("Voice: %s", command.label if text else "nothing recognised")
        try:
            self.on_command(command, text)
        except Exception:
            LOG.exception("Voice command handler failed")

    def close(self):
        self._executor.shutdown(wait=False, cancel_futures=True)


def load_voice(model_path, on_command):
    """Return VoiceControl, or None with a warning when Vosk or the model is missing."""
    path = Path(model_path)
    if not path.is_dir():
        LOG.warning("Voice control off: model not found at %s (run scripts/setup_model.py)", path)
        return None
    try:
        recognizer = VoskRecognizer(path)
    except Exception as error:
        LOG.warning("Voice control off: %s", error)
        return None
    return VoiceControl(recognizer, on_command)
