"""Turn-taking: Silero VAD + Smart Turn end-of-turn judge + a Segmenter that cuts mic audio into turns.

Ported from github.com/cgro00/desk-robot (server/brain/turn.py and the Segmenter in ears.py),
MIT License, Copyright (c) 2026 Casey (github.com/cgro00). See THIRD_PARTY_LICENSES.md.
Changes for Koji: timing knobs are a dataclass instead of a config module, logging instead of print,
and the models cache under ~/.cache/koji/.

* Silero VAD v6 (MIT): speech probability per 32 ms chunk, a few ms on CPU.
* Smart Turn v3.2 (BSD-2, Pipecat): listens to the whole turn and says whether the speaker sounds
  finished or merely paused. Only runs when the VAD sees a pause.

So a turn ends ~0.2 s after you stop talking when you sound done, instead of after a fixed window.
"""

from __future__ import annotations

import hashlib
import logging
import os
import ssl
import time
import urllib.request
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import certifi
import numpy as np

log = logging.getLogger(__name__)

SAMPLE_RATE = 16_000
VAD_CHUNK = 512          # samples per VAD step (32 ms), fixed by the Silero model
CHUNK_SECONDS = VAD_CHUNK / SAMPLE_RATE
_VAD_CONTEXT = 64        # samples of the previous chunk the model wants to see again

CACHE_DIR = Path(os.environ.get("KOJI_CACHE", Path.home() / ".cache" / "koji"))

# Pinned to exact upstream revisions and verified by SHA-256 before use.
SILERO_URL = "https://raw.githubusercontent.com/snakers4/silero-vad/867c2aa69264/src/silero_vad/data/silero_vad.onnx"
SILERO_SHA256 = "1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3"
SMART_TURN_URL = "https://huggingface.co/pipecat-ai/smart-turn-v3/resolve/f766f81d3cfd/smart-turn-v3.2-cpu.onnx"
SMART_TURN_SHA256 = "2bb026316b14a660486a75b1733cd3fbab8c2fd0314dc9af7be49f8cca967e4f"


@dataclass
class TurnConfig:
    vad_threshold: float = 0.4      # VAD probability that counts as speech (lower = more sensitive)
    pause_seconds: float = 0.2      # quiet before Smart Turn is asked "are they done?"
    recheck_seconds: float = 0.6    # if not done, ask again this often
    max_silence: float = 2.5        # give up waiting and end the turn after this much quiet
    turn_threshold: float = 0.5     # Smart Turn probability that counts as finished
    min_length: float = 0.4         # shorter than this (minus trailing quiet) is a click or cough
    max_length: float = 15.0        # force a turn end
    pre_roll: float = 0.3           # audio kept from before speech started


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 16):
            h.update(chunk)
    return h.hexdigest()


def _fetch(url: str, name: str, sha256: str) -> Path:
    """Download a model once into CACHE_DIR and verify it; a mismatching cached file is re-fetched."""
    path = CACHE_DIR / name
    if path.is_file():
        if _sha256(path) == sha256:
            return path
        log.warning(f"cached {name} doesn't match its expected hash; downloading again")
        path.unlink()
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    log.info(f"downloading {name} into {CACHE_DIR} (one time)...")
    ctx = ssl.create_default_context(cafile=certifi.where())
    tmp = path.with_suffix(".part")
    with urllib.request.urlopen(url, timeout=120, context=ctx) as resp, open(tmp, "wb") as f:
        while chunk := resp.read(1 << 16):
            f.write(chunk)
    got = _sha256(tmp)
    if got != sha256:
        tmp.unlink()
        raise RuntimeError(f"{name} from {url} has SHA-256 {got}, expected {sha256}: refusing to use it")
    tmp.rename(path)
    return path


def _session(path: Path, threads: int = 1):
    import onnxruntime as ort  # slow import, keep it lazy

    so = ort.SessionOptions()
    so.inter_op_num_threads = 1
    so.intra_op_num_threads = threads
    so.log_severity_level = 3
    return ort.InferenceSession(str(path), sess_options=so, providers=["CPUExecutionProvider"])


class SileroVAD:
    """Feed 512-sample float32 chunks in order; get a speech probability (0..1)."""

    def __init__(self) -> None:
        self.session = _session(_fetch(SILERO_URL, "silero_vad.onnx", SILERO_SHA256))
        self.reset()
        self(np.zeros(VAD_CHUNK, dtype=np.float32))  # warm up
        self.reset()

    def reset(self) -> None:
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, _VAD_CONTEXT), dtype=np.float32)

    def __call__(self, chunk: np.ndarray) -> float:
        if len(chunk) != VAD_CHUNK:
            raise ValueError(f"VAD wants {VAD_CHUNK} samples, got {len(chunk)}")
        x = np.concatenate([self._context, chunk.reshape(1, -1).astype(np.float32)], axis=1)
        out, self._state = self.session.run(
            None, {"input": x, "state": self._state, "sr": np.array(SAMPLE_RATE, dtype=np.int64)})
        self._context = x[:, -_VAD_CONTEXT:]
        return float(out[0, 0])


class SmartTurn:
    """P(the speaker is done) for the current turn's audio (16 kHz float32, last 8 s)."""

    WINDOW = 8 * SAMPLE_RATE

    def __init__(self, threads: int = 2) -> None:
        self.session = _session(_fetch(SMART_TURN_URL, "smart-turn-v3.2-cpu.onnx", SMART_TURN_SHA256), threads)
        self.last_ms = 0.0
        self.complete_probability(np.zeros(SAMPLE_RATE, dtype=np.float32))  # warm up

    def complete_probability(self, audio: np.ndarray) -> float:
        from whisper_features import compute_whisper_log_mel_features

        t0 = time.perf_counter()
        audio = np.asarray(audio, dtype=np.float32)
        if len(audio) > self.WINDOW:
            audio = audio[-self.WINDOW:]
        elif len(audio) < self.WINDOW:
            audio = np.pad(audio, (self.WINDOW - len(audio), 0))
        feats = compute_whisper_log_mel_features(audio, do_normalize=True)
        out = self.session.run(None, {"input_features": feats[np.newaxis]})
        self.last_ms = (time.perf_counter() - t0) * 1000
        return float(out[0][0, 0])


class Segmenter:
    """Feed 16 kHz float32 audio (any block size); get whole turns (numpy arrays) out.

    A turn starts on the first speech chunk (with pre-roll) and ends when you sound finished: after
    `pause_seconds` of quiet Smart Turn judges the turn; complete -> end now, incomplete -> re-judge every
    `recheck_seconds`, giving up after `max_silence`. `ended_at` is the wall-clock time of the last speech
    chunk of the finished turn (for latency measurements). A gap of >1 s between pushes (mic muted while
    Koji talks) drops stale pre-roll.
    """

    def __init__(self, vad: SileroVAD, judge: SmartTurn | None, cfg: TurnConfig | None = None,
                 on_speech_start: Callable[[], None] | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.vad, self.judge, self.cfg = vad, judge, cfg or TurnConfig()
        self.on_speech_start = on_speech_start
        self.clock = clock
        c = self.cfg
        self.pre_roll: deque[np.ndarray] = deque(maxlen=max(1, int(c.pre_roll / CHUNK_SECONDS)))
        self.min_chunks = int(c.min_length / CHUNK_SECONDS)
        self.max_chunks = int(c.max_length / CHUNK_SECONDS)
        self.pause_chunks = max(1, int(c.pause_seconds / CHUNK_SECONDS))
        self.recheck_chunks = max(1, int(c.recheck_seconds / CHUNK_SECONDS))
        self.max_quiet_chunks = max(self.pause_chunks, int(c.max_silence / CHUNK_SECONDS))
        self._pending = np.zeros(0, dtype=np.float32)
        self._last_push = 0.0
        self.current: list[np.ndarray] = []
        self.quiet_run = 0
        self.speaking = False
        self.started_at = 0.0
        self.ended_at = 0.0
        self._last_loud_at = 0.0
        self._next_check = 0
        self.speech_prob = 0.0
        self.last_decision = ""

    def push(self, block: np.ndarray) -> np.ndarray | None:
        now = self.clock()
        if now - self._last_push > 1.0:
            self._pending = np.zeros(0, dtype=np.float32)
            self.pre_roll.clear()
        self._last_push = now
        block = np.asarray(block, dtype=np.float32)
        self._pending = np.concatenate([self._pending, block]) if len(self._pending) else block
        result = None
        while len(self._pending) >= VAD_CHUNK:
            chunk, self._pending = self._pending[:VAD_CHUNK], self._pending[VAD_CHUNK:]
            got = self._step(chunk)
            if got is not None and result is None:
                result = got
        return result

    def _step(self, chunk: np.ndarray) -> np.ndarray | None:
        prob = self.vad(chunk)
        self.speech_prob = prob
        threshold = self.cfg.vad_threshold
        if self.speaking:
            threshold = max(0.01, threshold - 0.15)  # Silero-style hysteresis: keep soft syllables
        loud = prob > threshold
        if not self.speaking:
            self.pre_roll.append(chunk)
            if loud:
                self.speaking = True
                self.started_at = self._last_loud_at = self.clock()
                self.current = list(self.pre_roll)
                self.quiet_run = 0
                self._next_check = self.pause_chunks
                if self.on_speech_start is not None:
                    self.on_speech_start()
            return None

        self.current.append(chunk)
        if loud:
            self.quiet_run = 0
            self._last_loud_at = self.clock()
            self._next_check = self.pause_chunks
            if len(self.current) >= self.max_chunks:
                return self._finish("max length reached")
            return None

        self.quiet_run += 1
        if self.quiet_run >= self.max_quiet_chunks:
            return self._finish(f"{self.quiet_run * CHUNK_SECONDS:.1f}s of quiet")
        if self.quiet_run >= self._next_check:
            self._next_check = self.quiet_run + self.recheck_chunks
            pause = self.quiet_run * CHUNK_SECONDS
            if self.judge is None:
                return self._finish(f"{pause:.1f}s pause")
            p = self.judge.complete_probability(np.concatenate(self.current))
            if p > self.cfg.turn_threshold:
                return self._finish(f"sounds finished (p={p:.2f}) after {pause:.1f}s pause, "
                                    f"judge {self.judge.last_ms:.0f} ms")
            log.debug(f"turn: not finished (p={p:.2f}) after {pause:.1f}s pause, still listening")
        return None

    def _finish(self, why: str) -> np.ndarray | None:
        turn = self.current
        self.speaking = False
        self.ended_at = self._last_loud_at
        self.current = []
        self.pre_roll.clear()
        self.last_decision = why
        if len(turn) - self.quiet_run < self.min_chunks:
            return None  # a click or a cough, not words
        return np.concatenate(turn)
