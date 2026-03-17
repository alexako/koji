# Koji Audio Listener

Monitors your microphone and sends events to the Koji brain server when it detects:

- **Loud sounds** - Startles Koji (amplitude threshold)
- **Music** - Makes Koji happy (beat detection via librosa)
- **Speech** - General awareness (Whisper transcription)
- **"Koji"** - Excites Koji when you say his name (wake word detection)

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
| `--debug` | off | Enable debug logging |

## Events Sent

| Event | Trigger | Intensity |
|-------|---------|-----------|
| `loud_noise` | Amplitude > threshold for 100ms | Based on amplitude |
| `music` | Beat + rhythm detected | Based on confidence |
| `speech` | Any transcribed speech | 0.5 |
| `name_called` | "Koji" (or variants) heard | 0.8 |
| `silence` | 3+ seconds of quiet | 0.3 |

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
    +---> Speech recognition (every 2s via Whisper)
              |
              +--> speech event
              +--> name_called event (if "Koji" detected)
```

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
