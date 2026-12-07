"""Record from the microphone (sounddevice) and transcribe locally (faster-whisper).

Both libraries are imported lazily so the rest of the app (and the tests) work
even when they aren't installed; the user gets a clear message instead.
"""

from __future__ import annotations

import threading
import time

SAMPLE_RATE = 16_000  # what Whisper expects


class AudioError(Exception):
    """Raised for microphone or transcription problems, with a readable message."""


def _import_sounddevice():
    try:
        import sounddevice as sd
    except ImportError as exc:
        raise AudioError("The 'sounddevice' package isn't installed. Run: pip install sounddevice") from exc
    except OSError as exc:  # PortAudio library missing
        raise AudioError(
            "PortAudio isn't available, so the microphone can't be used. "
            "On Linux install it with: sudo apt install libportaudio2"
        ) from exc
    return sd


class Recorder:
    """Collects microphone audio in a background stream until stopped."""

    def __init__(self, sample_rate: int = SAMPLE_RATE):
        self.sample_rate = sample_rate
        self._frames = []
        self._lock = threading.Lock()
        self._stream = None
        self._started_at = 0.0
        self.status_messages: list[str] = []

    @property
    def is_recording(self) -> bool:
        return self._stream is not None

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self._started_at if self._stream else 0.0

    def start(self) -> None:
        if self._stream is not None:
            return
        sd = _import_sounddevice()
        try:
            device = sd.query_devices(kind="input")
        except Exception as exc:
            raise AudioError("No microphone found. Plug one in or check your system sound settings.") from exc
        if not device or device.get("max_input_channels", 0) < 1:
            raise AudioError("No microphone found. Plug one in or check your system sound settings.")

        self._frames = []

        def callback(indata, frames, time_info, status):
            if status:
                self.status_messages.append(str(status))
            with self._lock:
                self._frames.append(indata.copy())

        try:
            self._stream = sd.InputStream(
                samplerate=self.sample_rate, channels=1, dtype="float32", callback=callback
            )
            self._stream.start()
        except Exception as exc:
            self._stream = None
            raise AudioError(
                f"Couldn't open the microphone: {exc}. On macOS, allow microphone "
                "access for your terminal/Python in System Settings → Privacy."
            ) from exc
        self._started_at = time.monotonic()

    def stop(self):
        """Stop recording and return the audio as a 1-D float32 numpy array."""
        import numpy as np

        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
            finally:
                stream.close()
        with self._lock:
            frames, self._frames = self._frames, []
        if not frames:
            return np.zeros(0, dtype="float32")
        return np.concatenate(frames, axis=0).reshape(-1).astype("float32")


class Transcriber:
    """Wraps a faster-whisper model; the model is loaded once and reused."""

    def __init__(self, model_size: str = "base", language: str | None = None):
        self.model_size = model_size
        self.language = language or None
        self._model = None
        self._loaded_size = None

    def _load(self):
        if self._model is not None and self._loaded_size == self.model_size:
            return self._model
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise AudioError("faster-whisper isn't installed. Run: pip install faster-whisper") from exc
        try:
            # int8 runs well on any CPU; the first use downloads the model.
            self._model = WhisperModel(self.model_size, device="auto", compute_type="int8")
        except Exception as exc:
            raise AudioError(f"Couldn't load the Whisper model '{self.model_size}': {exc}") from exc
        self._loaded_size = self.model_size
        return self._model

    def transcribe(self, audio, on_progress=None) -> str:
        """Transcribe a 16 kHz mono float32 array. Returns plain text."""
        if audio is None or len(audio) < SAMPLE_RATE * 0.5:
            raise AudioError("The recording is too short (or empty) to transcribe.")
        model = self._load()
        try:
            segments, _info = model.transcribe(audio, language=self.language, vad_filter=True, beam_size=5)
            lines = []
            for seg in segments:
                lines.append(seg.text.strip())
                if on_progress:
                    on_progress(seg.end)
        except Exception as exc:
            raise AudioError(f"Transcription failed: {exc}") from exc
        text = " ".join(line for line in lines if line)
        if not text:
            raise AudioError("No speech was detected. Is the audio loud enough near the mic?")
        return text
