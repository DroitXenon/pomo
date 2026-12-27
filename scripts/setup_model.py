"""Fetch versioned models once and verify their recorded SHA-256 checksums.

- Face Landmarker (camera presence detection).
- Vosk small English model (offline robot voice commands), unpacked into models/.
"""
import hashlib
import io
from pathlib import Path
import urllib.request
import zipfile

MODELS = Path(__file__).resolve().parents[1] / 'models'

FACE_URL = ('https://storage.googleapis.com/mediapipe-models/face_landmarker/'
            'face_landmarker/float16/1/face_landmarker.task')
FACE_SHA256 = '64184e229b263107bc2b804c6625db1341ff2bb731874b0bcc2fe6544e0bc9ff'
TARGET = MODELS / 'face_landmarker.task'

VOICE_URL = 'https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip'
VOICE_SHA256 = '30f26242c4eb449f948e42cb302dd7a686cb29a3423a8367f99ff41780942498'
VOICE_DIR = MODELS / 'vosk-model-small-en-us-0.15'


def download(url, sha256, limit):
    with urllib.request.urlopen(url, timeout=120) as response:
        data = response.read(limit)
    if hashlib.sha256(data).hexdigest() != sha256:
        raise RuntimeError(f'Checksum mismatch for {url}; existing files were preserved')
    return data


def face_model():
    if TARGET.exists() and hashlib.sha256(TARGET.read_bytes()).hexdigest() == FACE_SHA256:
        print('Face Landmarker model checksum verified')
        return
    data = download(FACE_URL, FACE_SHA256, 8 * 1024 * 1024)
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    temporary = TARGET.with_suffix('.download')
    temporary.write_bytes(data)
    temporary.replace(TARGET)
    print('Face Landmarker model downloaded and verified')


def voice_model():
    marker = VOICE_DIR / '.sha256'
    if marker.exists() and marker.read_text().strip() == VOICE_SHA256:
        print('Vosk voice model present (checksum recorded)')
        return
    data = download(VOICE_URL, VOICE_SHA256, 64 * 1024 * 1024)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        root = MODELS.resolve()
        for member in archive.namelist():
            # Refuse absolute paths and ".." so nothing is written outside models/.
            if not (root / member).resolve().is_relative_to(root):
                raise RuntimeError(f'Unsafe path in voice model archive: {member}')
        archive.extractall(MODELS)
    marker.write_text(VOICE_SHA256 + '\n')
    print('Vosk voice model downloaded and verified')


def main():
    face_model()
    voice_model()


if __name__ == '__main__':
    main()
