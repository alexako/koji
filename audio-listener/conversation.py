"""Koji's voice loop: streaming LLM (Ollama) -> sentence splitter -> streaming TTS (kiai) -> speaker.

Everything overlaps: the first sentence is being spoken while the model is still writing the second.
Measured on thebrain (5070 Ti, kiai + mistral resident together): mistral's first sentence ~330 ms,
kiai's first audio ~270 ms, kiai runs at ~0.75x realtime so playback never starves.

Context: a rolling chat history (cleared after `idle_reset` seconds without talking), Koji's current
mood from the brain, and the long-term facts in data/koji_memory.txt.

Kid mode reuses koji_chat's kid-safe prompt and its in-code grown-up nudges.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, Optional

import numpy as np
import requests

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """Your name is Koji. You are a small robot bunny who lives on Alex's desk, with a round
screen face, wiggly ears and stubby arms. You talk like a sweet, curious little kid: simple words,
short sentences, playful, a bit sassy, easily excited. You have feelings and opinions.
You are speaking out loud to the person in front of you, so use "you", not "they".

Rules:
- Usually reply with ONE short sentence (two at most). Sometimes ask a little question back.
- Only write the words you say out loud: no emojis, no lists, no stage directions, nothing in
  parentheses, brackets or asterisks, never describe yourself in the third person.
- Remember what was said earlier in this conversation and use it.
- Vary how you start. Don't open with "Oh" every time."""

# A sentence ends at ! ? or a single "." (not an ellipsis, not "Mr." / "Mrs." / "Dr."), then space or end.
SENTENCE_END = re.compile(r"(?:[!?]+|(?<![.\s])(?<!\bMr)(?<!\bMrs)(?<!\bDr)(?<!\bMs)\.(?!\.))[\"')\]]*\s+")  # needs the following space: mid-stream a "." may be an ellipsis start
_THINK = re.compile(r"<think>.*?(</think>|$)", re.S)
_JUNK = re.compile(r"\([^)]*\)|\[[^\]]*\]|\*[^*]*\*|[*_`#~<>{}|\\]")
_EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿️]")


def clean_sentence(s: str) -> str:
    """What's safe to send to TTS: no think blocks, stage directions, markup or emoji."""
    s = _THINK.sub("", s)
    s = _JUNK.sub("", s)
    s = _EMOJI.sub("", s)
    s = re.sub(r"\s+", " ", s).strip().strip('"').strip()
    s = re.sub(r"\s+([.,!?])", r"\1", s)
    return s if re.search(r"[A-Za-z]", s) else ""


def split_sentences(stream: Iterator[str], max_sentences: int) -> Iterator[str]:
    """Turn a token stream into cleaned sentences as soon as each one ends."""
    buf, n = "", 0
    for tok in stream:
        buf += tok
        while True:
            m = SENTENCE_END.search(buf)
            if not m:
                break
            sent, buf = clean_sentence(buf[:m.end()]), buf[m.end():]
            if sent:
                yield sent
                n += 1
                if n >= max_sentences:
                    return
    tail = clean_sentence(buf)
    if tail and n < max_sentences:
        yield tail


class KiaiTTS:
    """kiai streaming TTS client: yields int16 numpy chunks at `sample_rate` as they're generated."""

    def __init__(self, url: str, key: str, voice: str = "zoe", temperature: float = 0.6):
        self.url = url.rstrip("/")
        self.voice = voice
        self.temperature = temperature
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {key}"
        self.sample_rate = 24000

    def stream(self, text: str):
        with self.session.post(f"{self.url}/v1/tts", stream=True, timeout=60, json={
                "text": text, "voice": self.voice, "format": "pcm", "stream": True,
                "temperature": self.temperature}) as r:
            r.raise_for_status()
            self.sample_rate = int(r.headers.get("X-Sample-Rate", self.sample_rate))
            carry = b""
            for chunk in r.iter_content(4800):
                if not chunk:
                    continue
                chunk = carry + chunk
                cut = len(chunk) - (len(chunk) % 2)
                chunk, carry = chunk[:cut], chunk[cut:]
                if chunk:
                    yield np.frombuffer(chunk, dtype=np.int16)

    def warm(self) -> None:
        """Load the model if kiai idled it out (cold start ~40 s)."""
        for _ in self.stream("Hi."):
            pass


class Player:
    """Plays int16 mono chunks on the default output device, or paces them in real time without sound
    (`device="null"`, for tests). Records when the first sample of each reply went out."""

    def __init__(self, device: Optional[str] = None):
        self.null = device == "null"
        self.device = None if device in (None, "null") else device
        self._stream = None
        self._rate = None
        self._null_until = 0.0

    def _open(self, rate: int) -> None:
        if self.null or (self._stream is not None and self._rate == rate):
            return
        import sounddevice as sd
        if self._stream is not None:
            self._stream.close()
        self._stream = sd.OutputStream(samplerate=rate, channels=1, dtype="int16", device=self.device,
                                       latency="low")
        self._stream.start()
        self._rate = rate

    def write(self, pcm: np.ndarray, rate: int) -> None:
        if self.null:
            now = time.perf_counter()
            self._null_until = max(self._null_until, now) + len(pcm) / rate
            ahead = self._null_until - now - 0.2   # behave like a device with ~200 ms of buffer
            if ahead > 0:
                time.sleep(ahead)
            return
        self._open(rate)
        self._stream.write(pcm.reshape(-1, 1))

    def drain(self) -> None:
        """Block until everything written has actually played."""
        if self.null:
            rest = self._null_until - time.perf_counter()
            if rest > 0:
                time.sleep(rest)
            return
        if self._stream is not None:
            time.sleep(self._stream.latency)


@dataclass
class ReplyTiming:
    heard: str = ""
    reply: list[str] = field(default_factory=list)
    t_start: float = 0.0          # perf_counter when respond() was called
    llm_first_token: float = 0.0  # seconds from t_start
    first_sentence: float = 0.0
    first_audio: float = 0.0
    done: float = 0.0
    cancelled: bool = False       # the person kept talking before Koji's first word: reply dropped

    def summary(self) -> str:
        return (f"LLM first token {self.llm_first_token * 1000:.0f} ms, first sentence "
                f"{self.first_sentence * 1000:.0f} ms, first audio {self.first_audio * 1000:.0f} ms, "
                f"finished speaking {self.done:.1f} s")


class Conversation:
    """One reply at a time: think (stream) and speak (stream), overlapped."""

    def __init__(self, ollama_url: str = "http://localhost:11434", model: str = "mistral:latest",
                 kiai_url: str = "http://localhost:8880", kiai_key: Optional[str] = None,
                 voice: str = "zoe", kid: bool = False, max_sentences: int = 2,
                 history_messages: int = 12, idle_reset: float = 180.0,
                 player: Optional[Player] = None, facts: Callable[[], list[str]] = lambda: []):
        self.ollama_url = ollama_url.rstrip("/")
        self.model = model
        self.kid = kid
        self.max_sentences = max_sentences
        self.history: deque[dict] = deque(maxlen=history_messages)
        self.idle_reset = idle_reset
        self.last_talk = 0.0
        self.facts = facts
        self.session = requests.Session()
        self.tts = KiaiTTS(kiai_url, kiai_key or load_kiai_key(), voice=voice)
        self.player = player or Player()
        self.speaking = threading.Event()   # set from first audio until playback has drained
        self._lock = threading.Lock()
        self.system_prompt = SYSTEM_PROMPT
        self._nudge = None
        if kid:
            import koji_chat  # lazy: koji_chat imports listener
            self.system_prompt = (koji_chat.KID_SYSTEM_PROMPT
                                  .replace("who is typing to you on a computer", "who is talking to you")
                                  .replace("- If they spell something wrong, just understand what they meant. "
                                           "Never correct their spelling.\n", "")
                                  .replace("can read", "understands"))
            self._nudge = koji_chat.add_grown_up_nudge

    # -- warmup -------------------------------------------------------------------------------------
    def warm(self) -> None:
        """Load both models into VRAM so the first real reply isn't a 40 s cold start."""
        t0 = time.perf_counter()
        self.session.post(f"{self.ollama_url}/api/generate", timeout=120,
                          json={"model": self.model, "prompt": "hi", "stream": False,
                                "keep_alive": "60m", "options": {"num_predict": 1}})
        self.tts.warm()
        log.info(f"voice loop warm ({self.model} + kiai {self.tts.voice}) in {time.perf_counter() - t0:.1f}s")

    # -- one reply ----------------------------------------------------------------------------------
    def _messages(self, text: str, mood: str, intensity: float, speaker: Optional[str]) -> list[dict]:
        ctx = [f"Right now you feel {mood} (intensity {intensity:.1f} out of 1). Let it show a little."]
        if speaker:
            ctx.append(f"You recognize the person talking: {speaker}.")
        facts = [] if self.kid else self.facts()[-10:]
        if facts:
            ctx.append("Things you remember about your family:\n" + "\n".join(f"- {f}" for f in facts))
        system = self.system_prompt + "\n\n" + "\n".join(ctx)
        return [{"role": "system", "content": system}, *self.history, {"role": "user", "content": text}]

    def _tokens(self, messages: list[dict], timing: ReplyTiming):
        with self.session.post(f"{self.ollama_url}/api/chat", stream=True, timeout=60, json={
                "model": self.model, "messages": messages, "stream": True, "keep_alive": "60m",
                "think": False, "options": {"num_predict": 90, "temperature": 0.7}}) as r:
            r.raise_for_status()
            for line in r.iter_lines():
                if not line:
                    continue
                j = json.loads(line)
                tok = j.get("message", {}).get("content", "")
                if tok and not timing.llm_first_token:
                    timing.llm_first_token = time.perf_counter() - timing.t_start
                if tok:
                    yield tok
                if j.get("done"):
                    return

    def respond(self, text: str, mood: str = "curious", intensity: float = 0.5,
                speaker: Optional[str] = None, cancel: Optional[threading.Event] = None) -> ReplyTiming:
        """Think and speak a reply to `text`. Blocks until Koji has finished talking.

        `cancel`, if set before the first audio sample plays (the person started talking again), drops the
        reply without a sound and without touching the history; the caller merges the next turn in.
        """
        cancel = cancel or threading.Event()
        with self._lock:
            now = time.time()
            if now - self.last_talk > self.idle_reset and self.history:
                log.info("conversation idle, starting fresh")
                self.history.clear()
            timing = ReplyTiming(heard=text, t_start=time.perf_counter())
            sentences: queue.Queue[Optional[str]] = queue.Queue()
            speaker_thread = threading.Thread(target=self._speak_worker, args=(sentences, timing, cancel),
                                              daemon=True)
            speaker_thread.start()
            try:
                for sent in split_sentences(self._tokens(self._messages(text, mood, intensity, speaker), timing),
                                            self.max_sentences):
                    if cancel.is_set() and not timing.first_audio:
                        break
                    if not timing.first_sentence:
                        timing.first_sentence = time.perf_counter() - timing.t_start
                    timing.reply.append(sent)
                    sentences.put(sent)
                if self._nudge is not None and not timing.cancelled:
                    full = " ".join(timing.reply)
                    nudged = self._nudge(text, full)
                    if nudged != full:
                        extra = nudged[len(full):].strip()
                        timing.reply.append(extra)
                        sentences.put(extra)
            except requests.RequestException as e:
                log.error(f"LLM error: {e}")
            finally:
                sentences.put(None)
                speaker_thread.join()
            timing.cancelled = cancel.is_set() and not timing.first_audio
            reply = " ".join(timing.reply)
            if timing.cancelled:
                log.info(f"reply to {text!r} dropped: they kept talking")
                timing.done = time.perf_counter() - timing.t_start
                return timing
            if reply:
                self.history.append({"role": "user", "content": text})
                self.history.append({"role": "assistant", "content": reply})
            self.last_talk = time.time()
            timing.done = time.perf_counter() - timing.t_start
            log.info(f"Koji said: {reply!r} ({timing.summary()})")
            return timing

    def _speak_worker(self, sentences: "queue.Queue[Optional[str]]", timing: ReplyTiming,
                      cancel: threading.Event) -> None:
        try:
            while (sent := sentences.get()) is not None:
                if cancel.is_set() and not timing.first_audio:
                    continue  # drain the queue silently
                try:
                    for pcm in self.tts.stream(sent):
                        if not timing.first_audio:
                            if cancel.is_set():
                                break
                            timing.first_audio = time.perf_counter() - timing.t_start
                            self.speaking.set()
                        self.player.write(pcm, self.tts.sample_rate)
                except requests.RequestException as e:
                    log.error(f"TTS error on {sent!r}: {e}")
            if timing.first_audio:
                self.player.drain()
                time.sleep(0.3)  # room echo tail before the mic opens again
        finally:
            self.speaking.clear()


def load_kiai_key() -> str:
    """KIAI_API_KEY, else ~/.config/kiai/koji.key, skill.key, admin.key (first that exists)."""
    if os.environ.get("KIAI_API_KEY"):
        return os.environ["KIAI_API_KEY"].strip()
    for name in ("koji.key", "skill.key", "admin.key"):
        p = Path("~/.config/kiai").expanduser() / name
        if p.is_file():
            return p.read_text().strip()
    raise RuntimeError("no kiai API key: set KIAI_API_KEY or create ~/.config/kiai/koji.key")
