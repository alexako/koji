# Koji Audio Listener

Monitors your microphone and sends events to the Koji brain server when it detects:

- **Loud sounds** - Startles Koji (amplitude threshold)
- **Music** - Makes Koji happy (beat detection via librosa)
- **Speech** - General awareness (Whisper transcription)
- **"Koji"** - Excites Koji when you say his name (wake word detection)

It runs in one of two modes:

- **Voice mode** (default) - after the wake word, Koji answers out loud: Ollama
  writes the reply, josay speaks it, and a 30s conversation window stays open.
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
| `--whisper-model` | `tiny` | Whisper model: tiny, base, small, medium, large |
| `--loud-threshold` | `0.15` | RMS amplitude threshold for "loud" sounds |
| `--ollama-url` | `http://localhost:11434` | Ollama API for voice replies |
| `--model` | `mistral:latest` | Ollama model for voice replies |
| `--no-voice` | off | Sound-only mode: detect sounds/speech and set Koji's mood, but never talk back (no Ollama, no TTS, no wake chirp) |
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
Microphone
    |
    v
[sounddevice capture]
    |
    +---> Amplitude check (fast, every block)
    |         |
    |         +--> loud_noise event
    |         +--> silence event
    |
    +---> Music detection (every 1s via librosa)
    |         |
    |         +--> music event
    |
    +---> Speech recognition (every 4s via Whisper)
              |
              +--> speech event
              +--> name_called event (if "Koji" detected)
```

## Memory

In voice mode, each thing said to Koji is also sent to the LLM to pull out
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
