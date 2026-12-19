# Koji Audio Listener

Monitors your microphone and sends events to the Koji brain server when it detects:

- **Loud sounds** - Startles Koji (amplitude threshold)
- **Music** - Makes Koji happy (beat detection via librosa)
- **Speech** - General awareness. Speech is cut into turns by Silero VAD + Smart Turn
  (`turn.py`) and each turn is transcribed once by Whisper
- **"Koji"** - Excites Koji when you say his name (exact-word wake match; Whisper is primed with
  "Hey Koji" so it spells the name right)

It runs in one of two modes:

- **Voice mode** (default) - after the wake word, Koji answers out loud through the
  streaming voice loop in `conversation.py`: Ollama (mistral) streams the reply, each
  sentence goes to kiai (Orpheus TTS on thebrain) as soon as it's written, and audio plays
  as it arrives. Follow-ups need no wake word for 45 s after Koji last spoke; the chat
  history carries context. **~0.9 s from the end of your sentence to Koji's first word**
  (measured with `bench_voice.py`, 5-turn conversation: median 905 ms, max 1084 ms).
- **Sound-only mode** (`--no-voice`) - sounds and speech only change Koji's mood
  on the brain. No Ollama, no TTS, no wake chirp, no conversation window.
  This is how it currently runs on `thebrain`.

## Setup

```bash
cd audio-listener

# Create virtual environment
python3 -m venv venv
source venv/bin/activate

# Install dependencies
pip install -r requirements.txt
```

### First Run Notes

- First run will download the Whisper model (~75MB for "tiny")
- librosa and whisper load lazily on first use

## Usage

```bash
# Start listening (with brain server on theserver)
python listener.py --brain-url http://192.168.1.41:8585

# List available microphones
python listener.py --list-devices

# Use a specific microphone
python listener.py --device 2

# Adjust sensitivity
python listener.py --loud-threshold 0.2

# Use a better Whisper model (slower but more accurate)
python listener.py --whisper-model base

# Sound-only: react to sounds, never talk back (current deployment)
python listener.py --brain-url http://192.168.1.41:8585 --device 15 --no-voice

# Debug mode
python listener.py --debug
```

## Options

| Flag | Default | Description |
|------|---------|-------------|
| `--brain-url` | `http://192.168.1.41:8585` | Brain server URL |
| `--device` | system default | Audio input device index |
| `--whisper-model` | `base` | Whisper model: tiny, base, small, medium, large (base: ~30 ms per turn on the 5070 Ti) |
| `--sample-rate` | 16000 if accepted | Capture rate; everything downstream wants 16 kHz |
| `--loud-threshold` | `0.15` | RMS amplitude threshold for "loud" sounds |
| `--ollama-url` | `http://localhost:11434` | Ollama API for voice replies |
| `--model` | `mistral:latest` | Ollama model for voice replies |
| `--no-voice` | off | Sound-only mode: detect sounds/speech and set Koji's mood, but never talk back (no Ollama, no TTS) |
| `--kiai-url` | `http://localhost:8880` | kiai TTS API. Key from `KIAI_API_KEY` or `~/.config/kiai/koji.key` |
| `--tts-voice` | `zoe` | kiai voice for Koji (tara, leah, jess, mia, zoe, leo, dan, zac) |
| `--kid` | off | Kid-safe voice mode: koji_chat's prompt and in-code grown-up nudges, no memory writes |
| `--output-device` | system default | Where Koji's voice plays |
| `--debug` | off | Enable debug logging |

## Events Sent

| Event | Trigger | Intensity |
|-------|---------|-----------|
| `loud_noise` | Amplitude > threshold for 100ms | Based on amplitude |
| `music` | Beat + rhythm detected | Based on confidence |
| `speech` | Any transcribed speech | 0.5 |
| `name_called` | "Koji" (or variants) heard | 0.8 |
| `silence` | 30+ seconds of quiet | 0.3 |

## Architecture

```
Microphone (16 kHz)
    |
    +---> Amplitude check (every block) ---> loud_noise / silence events
    +---> Music detection (every 1s, librosa) ---> music event
    +---> Turn detection (turn.py: Silero VAD per 32 ms, Smart Turn after a 0.2 s pause)
              |
              v  one turn = one utterance, ~0.2 s after you sound finished
          Whisper (base, prompt "Hey Koji...") ---> text
              |
              +--> no wake word, no conversation: speech / word-reaction / name_called events
              +--> "Koji" or in conversation (voice mode):
                     brain event (mood) -> conversation.py:
                     Ollama stream -> sentence splitter -> kiai stream -> speaker
```

Turn-taking details:
- While Koji talks the turn detector is muted (he'd hear himself); it reopens 0.3 s after he stops.
- If you start talking again before Koji's first word, that reply is dropped and the two turns are
  merged ("I'm making tea." ... "Want some?" -> one request).
- A bare "Koji!" makes the face react at once; Koji then waits until you've been quiet for 1.2 s
  before answering, so "Koji, ... tell me a joke" is one request.

Measure the loop with `bench_voice.py` (replays 16 kHz WAVs through the real pipeline at real-time
pace, stub brain, silent playback): `./venv/bin/python bench_voice.py a.wav b.wav ...`

VRAM on thebrain: kiai (~8 GB) + mistral (~3.7 GB) + Whisper base must fit together on the 16 GB card.
kiai unloads after 30 min idle and takes ~40 s to come back; the listener warms both models at start.

`turn.py` and `whisper_features.py` are ported from Casey Grothaus's desk-robot (MIT); see
`THIRD_PARTY_LICENSES.md`.

## Memory

In voice mode (not `--kid`), each thing said to Koji is also sent to the LLM to pull out
facts worth keeping (names, likes). They are stored one per line in
`data/koji_memory.txt` and the last 10 go into every reply prompt.

The extractor must answer `FACT: <phrase>` or `NONE`. `parse_fact()` keeps only
short `FACT:` lines and drops anything that reads like an explanation
("No, the statement does not provide...") or mentions Koji's own name.
Small models ignore "just say no", so don't loosen this.

Sound-only mode never calls the LLM, so it saves no memories.

## Kid Chat (`koji-chat`)

A terminal chat with Koji for a 7-year-old, in `koji_chat.py`. It reuses the
listener's Ollama/josay code with a kid-safe prompt:

```bash
./koji-chat              # talks out loud via josay
./koji-chat --no-voice   # text only
```

(`koji-chat` is symlinked into `~/.local/bin` on `thebrain`.)

- Replies are 1-2 sentences, simple words, nothing scary or grown-up, never
  asks for personal info.
- Messages about injuries, strangers, fire, being lost, etc. always end with
  "go tell Mom or Dad or a grown-up right now". Sad or scared feelings get a
  gentler nudge. This is done in code, not left to the model.
- Each message is sent to the brain (`source: koji_chat`), so Koji's mood and
  face react. Nothing is saved to memory.
- While it speaks it creates `/tmp/koji-chat-speaking`. The listener skips
  speech while that file exists, so it doesn't answer Koji's own voice.

Other flags: `--brain-url`, `--ollama-url`, `--model`.

## Tuning

### Too Sensitive to Background Noise?

Increase the loud threshold:
```bash
python listener.py --loud-threshold 0.25
```

### Missing Speech?

Try a bigger Whisper model:
```bash
python listener.py --whisper-model base  # or small, medium
```

### Wrong Microphone?

List devices and pick the right one:
```bash
python listener.py --list-devices
python listener.py --device 3
```
