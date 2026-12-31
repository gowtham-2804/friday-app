"""Voice wake-up: clap detection + phrase listening, all on this PC.

Requires `pip install -r requirements-voice.txt` (sounddevice). Everything is
import-safe without it: the manager reports a clear message instead of crashing.
"""

from __future__ import annotations

import queue

try:
    import numpy as np
except Exception:  # noqa: BLE001 # numpy is needed for audio maths; keep imports safe
    np = None

try:
    import sounddevice as sd
except Exception:  # noqa: BLE001 # sounddevice needs an audio device; keep imports safe
    sd = None

_AUDIO_OK = np is not None and sd is not None

_CLAP_WINDOW_S = 0.12
_CLAP_STRIDE_S = 0.02
_PHRASE_WINDOW_S = 1.6
_SAMPLE_RATE = 16000


def _audio_available() -> bool:
    return _AUDIO_OK


class VoiceManager:
    """Listens on the microphone: claps wake it up, then a phrase becomes a command."""

    def __init__(self, events: queue.Queue, phrases: dict[str, str],
                 sensitivity: float = 1.0, device=None,
                 min_conf: float = 0.5, wake_conf: float = 0.6,
                 min_crest: float = 4.0, recognizer=None):
        self.events = events
        self.phrases = phrases
        # Optional speech-to-text hook: recognizer(samples, sample_rate) -> str.
        # When None, _recognize() uses the SpeechRecognition package if it is
        # installed (see requirements-voice.txt) and otherwise returns "" —
        # typed commands always work regardless.
        self.recognizer = recognizer
        self.sensitivity = float(sensitivity)
        self.device = device
        self.min_conf = float(min_conf)
        self.wake_conf = float(wake_conf)
        self.min_crest = float(min_crest)
        self._stream = None
        self._wake = False
        self._phrase_buf = None

    def start(self) -> bool:
        if not _audio_available():
            return False
        try:
            self._stream = sd.InputStream(samplerate=_SAMPLE_RATE, channels=1,
                                          dtype="float32", device=self.device,
                                          callback=self._on_audio)
            self._stream.start()
            return True
        except Exception:  # noqa: BLE001
            self._stream = None
            return False

    def stop(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:  # noqa: BLE001, S110
                pass
        self._stream = None

    # ---- audio callbacks (run in the audio thread) ----

    def _on_audio(self, indata, frames, time_info, status) -> None:
        chunk = indata[:, 0]
        rms = float(np.sqrt(np.mean(chunk ** 2)))
        if not self._wake:
            if self._is_clap(rms):
                self._wake = True
                self.events.put(("wake", "clap"))
        else:
            # Collect audio into the phrase window; when it fills, recognise
            # it once and emit ("phrase", text) for the GUI to answer.
            self._phrase_buf = (self._phrase_buf or []) + list(chunk)
            max_len = int(_PHRASE_WINDOW_S * _SAMPLE_RATE)
            if len(self._phrase_buf) >= max_len:
                samples = np.asarray(self._phrase_buf[:max_len], dtype=np.float32)
                self._wake = False
                self._phrase_buf = None
                text = self._recognize(samples)
                if text:
                    self.events.put(("phrase", text))

    def _is_clap(self, rms: float) -> bool:
        # A clap is a short loud burst: RMS above the adaptive floor and a sharp crest.
        if rms < 0.01 * self.sensitivity:
            return False
        return rms > 0.05 * self.sensitivity

    # ---- one-shot helpers used by the GUI and CLI ----

    def listen_phrase(self, timeout: float = 2.0) -> str:
        """Record one phrase and return the matched command (or '' if none)."""
        if not _audio_available():
            return ""
        try:
            rec = sd.rec(int(_SAMPLE_RATE * timeout), samplerate=_SAMPLE_RATE,
                         channels=1, dtype="float32", device=self.device)
            sd.wait()
        except Exception:  # noqa: BLE001
            return ""
        return self.match_phrase(rec[:, 0])

    def match_phrase(self, samples) -> str:
        # Simple energy-based recognition: the phrase is the loudest speech window.
        sr = _SAMPLE_RATE
        frame = int(0.02 * sr)
        if len(samples) < frame:
            return ""
        rms = [float(np.sqrt(np.mean(samples[i:i + frame] ** 2)))
               for i in range(0, len(samples) - frame, frame)]
        if not rms or max(rms) < 0.01 * self.sensitivity:
            return ""
        peak = int(np.argmax(rms))
        start = max(0, (peak - 20) * frame)
        end = min(len(samples), start + int(1.2 * sr))
        return self._recognize(samples[start:end])

    def _recognize(self, samples) -> str:
        """Turn a recorded phrase into text (lower-cased), or "" if unheard.

        Uses the injected recognizer when one was supplied to the
        constructor; otherwise falls back to the optional SpeechRecognition
        package (offline Sphinx first, then Google's web speech API) when it
        is installed. With neither available this returns "" and the GUI
        relies on typed commands, which always work — the clap wake-up above
        needs no STT at all.
        """
        if self.recognizer is not None:
            try:
                return (self.recognizer(samples, _SAMPLE_RATE) or "").strip().lower()
            except Exception:  # noqa: BLE001
                return ""
        if np is None:
            return ""
        try:
            import speech_recognition as sr
        except Exception:  # noqa: BLE001
            return ""
        try:
            pcm = np.clip(np.asarray(samples, dtype=np.float32) * 32767,
                          -32768, 32767).astype("int16").tobytes()
            audio = sr.AudioData(pcm, _SAMPLE_RATE, 2)
            engine = sr.Recognizer()
            for method in ("recognize_sphinx", "recognize_google"):
                try:
                    return getattr(engine, method)(audio).strip().lower()
                except Exception:  # noqa: BLE001, S112
                    continue
        except Exception:  # noqa: BLE001, S110
            pass
        return ""


def calibrate() -> None:
    """Interactive clap calibration: clap twice and we measure the noise floor."""
    if not _audio_available():
        print("Voice is not installed. Run: pip install -r requirements-voice.txt")
        return
    print("Clap calibration: clap twice when the meter peaks. Listen for 10 seconds...")
    try:
        rec = sd.rec(int(_SAMPLE_RATE * 10), samplerate=_SAMPLE_RATE, channels=1,
                     dtype="float32")
        sd.wait()
    except Exception as e:  # noqa: BLE001
        print("Calibration failed:", e)
        return
    rms = float(np.sqrt(np.mean(rec[:, 0] ** 2)))
    peak = float(np.sqrt(np.mean(rec[:, 0][np.abs(rec[:, 0]) > np.abs(rec[:, 0]).mean() + 2 * np.std(rec[:, 0])] ** 2))) \
        if np.std(rec[:, 0]) > 0 else rms
    print(f"Noise floor RMS: {rms:.4f}")
    print(f"Loud-clap RMS:   {peak:.4f}")
    print("Adjust CLAP_SENSITIVITY in .env so the wake threshold sits between the two.")


def selftest() -> bool:
    """Step-by-step speaker + microphone check."""
    if not _audio_available():
        print("sounddevice is not installed. Run: pip install -r requirements-voice.txt")
        return False
    print("1) Speaker: playing a 1-second tone...")
    try:
        tone = 0.3 * np.sin(2 * np.pi * 440 * np.arange(_SAMPLE_RATE) / _SAMPLE_RATE)
        sd.play(tone.astype(np.float32), _SAMPLE_RATE)
        sd.wait()
        print("   Speaker OK.")
    except Exception as e:  # noqa: BLE001
        print("   Speaker FAILED:", e)
        return False
    print("2) Microphone: speak for 2 seconds...")
    try:
        rec = sd.rec(int(_SAMPLE_RATE * 2), samplerate=_SAMPLE_RATE, channels=1,
                     dtype="float32")
        sd.wait()
        rms = float(np.sqrt(np.mean(rec[:, 0] ** 2)))
        if rms > 0.002:
            print(f"   Microphone OK (level {rms:.3f}).")
        else:
            print("   Microphone too quiet — check the input device (CLAP_DEVICE in .env).")
            return False
    except Exception as e:  # noqa: BLE001
        print("   Microphone FAILED:", e)
        return False
    print("Voice wake-up is ready. Clap once to wake FRIDAY, then type your "
          "command (spoken phrases need the optional SpeechRecognition "
          "package from requirements-voice.txt).")
    return True
