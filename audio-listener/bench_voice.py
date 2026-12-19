#!/usr/bin/env python3
"""Replay recorded utterances through the real listener pipeline and measure Koji's reply latency.

Feeds 16 kHz audio blocks at real-time pace into AudioListener's analysis loop (turn detection,
Whisper, wake word, streaming Ollama + kiai), with a stub brain (nothing is sent to the live one) and
silent playback (Player("null") paces audio in real time without a sound card). The next utterance
is only played once Koji has finished talking, like a person waiting for an answer.

Measures, per utterance: end of speech -> Koji's first audio sample. Not included: the OS capture
buffer (~30 ms) and the speaker's output buffer.

    ./venv/bin/python bench_voice.py u1.wav u2.wav ...        # 16 kHz mono WAVs, played in order
"""

import argparse
import logging
import sys
import threading
import time

import numpy as np
import soundfile as sf

import listener as L
from conversation import Conversation, Player


class StubBrain:
    def __init__(self):
        self.events = []

    def send_event(self, event, intensity=0.5, metadata=None):
        self.events.append((event.value, (metadata or {}).get("text", "")))
        return {"mood": "happy", "intensity": 0.6, "mood_changed": False}

    def health_check(self):
        return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("wavs", nargs="+")
    ap.add_argument("--noise", type=float, default=0.004, help="room tone RMS between utterances")
    ap.add_argument("--gap", type=float, default=0.8, help="pause after Koji finishes before the next line")
    ap.add_argument("--voice", default="zoe")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")

    rate, block = L.TURN_RATE, 512
    brain = StubBrain()
    conv = Conversation(voice=args.voice, player=Player("null"))
    lst = L.AudioListener(brain, L.DetectionConfig(), sample_rate=rate, block_size=block, voice=conv)
    results = []
    lst.on_reply = lambda text, timing, e2a: results.append((text, timing, e2a))
    lst.start_turns()
    conv.warm()

    rng = np.random.default_rng(0)
    clips = []
    for path in args.wavs:
        a, sr = sf.read(path, dtype="float32")
        assert sr == rate, f"{path}: want {rate} Hz, got {sr}"
        clips.append((path, a / max(1e-6, np.abs(a).max()) * 0.35))

    lst.running = True
    threading.Thread(target=lst._analysis_loop, daemon=True).start()
    t0 = time.perf_counter()
    n = 0
    queue_clips = list(clips)
    current = None          # remaining samples of the clip being "spoken"
    quiet_since = time.perf_counter()
    while queue_clips or current is not None or time.perf_counter() - quiet_since < 4.0:
        busy = (current is not None or lst.segmenter.speaking or lst.handling.is_set()
                or not lst.turn_queue.empty() or conv.speaking.is_set())
        if busy:
            quiet_since = time.perf_counter()
        if current is None and queue_clips and time.perf_counter() - quiet_since > args.gap:
            path, current = queue_clips.pop(0)
            logging.info(f"--> playing {path.split('/')[-1]}")
        noise = (rng.standard_normal(block) * args.noise).astype(np.float32)
        if current is not None:
            take, current = current[:block], current[block:]
            noise[:len(take)] += take
            if not len(current):
                current = None
        lst.audio_queue.put(noise)
        n += 1
        due = t0 + n * block / rate
        if (d := due - time.perf_counter()) > 0:
            time.sleep(d)
        if time.perf_counter() - t0 > 600:
            break
    time.sleep(1.0)
    lst.running = False

    print("\n=== results ===")
    for text, timing, e2a in results:
        e2a_s = f"{e2a * 1000:.0f} ms" if e2a is not None else "n/a"
        print(f"heard: {text!r}\n  koji: {' '.join(timing.reply)!r}\n  end of speech -> first audio {e2a_s} "
              f"| LLM first sentence {timing.first_sentence * 1000:.0f} ms, TTS first audio "
              f"{(timing.first_audio - timing.first_sentence) * 1000:.0f} ms after it")
    lat = [e for _, _, e in results if e is not None]
    if lat:
        print(f"\nend of speech -> first audio: median {np.median(lat) * 1000:.0f} ms, "
              f"min {min(lat) * 1000:.0f}, max {max(lat) * 1000:.0f} (n={len(lat)})")
    print("brain events:", brain.events)


if __name__ == "__main__":
    sys.exit(main())
