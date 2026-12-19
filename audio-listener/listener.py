#!/usr/bin/env python3
"""
Audio listener for Koji - monitors microphone and sends events to the brain server.

Detects:
- Loud sounds (amplitude threshold)
- Music (beat detection via librosa)
- Speech, cut into turns by Silero VAD + Smart Turn (turn.py), each turn transcribed once by Whisper
- Name ("Koji" wake word)

Voice mode (default): after the wake word Koji answers out loud through the streaming voice loop in
conversation.py (Ollama -> kiai, sentence by sentence). --no-voice: mood events only.

Usage:
    python listener.py --brain-url http://192.168.1.41:8585
"""

import argparse
import logging
import os
import queue
import re
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

import numpy as np
import requests
import sounddevice as sd
from scipy.signal import resample_poly
from math import gcd

from conversation import Conversation, Player
from turn import SAMPLE_RATE as TURN_RATE, Segmenter, SileroVAD, SmartTurn, TurnConfig

# Lazy imports for heavy libraries
librosa = None
whisper = None

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%H:%M:%S'
)
log = logging.getLogger(__name__)

# Set by koji_chat.py while Koji is speaking from a typed chat, so we don't
# hear Koji's own voice through the mic and answer it a second time.
CHAT_SPEAKING_FLAG = "/tmp/koji-chat-speaking"


class AudioEvent(Enum):
    LOUD_NOISE = "loud_noise"
    MUSIC = "music"
    SPEECH = "speech"
    NAME_CALLED = "name_called"
    SILENCE = "silence"
    PETTED = "petted"


# Quick word reactions — pattern matched against transcriptions.
# Each entry: (keywords, event, intensity)
# Matched in order; first match wins.
WORD_REACTIONS = [
    # Greetings → happy
    (["hello", "hi there", "hey there", "howdy", "good morning",
      "good afternoon", "good evening", "what's up", "sup"], 
     AudioEvent.PETTED, 0.6),
    # Scary → startled
    (["boo", "rawr", "roar", "bang", "watch out", "behind you",
      "scary", "monster"], 
     AudioEvent.LOUD_NOISE, 0.8),
    # Praise → happy  
    (["good boy", "good girl", "good robot", "good koji", "love you",
      "you're cute", "so cute", "adorable", "i like you", "proud of you",
      "well done", "nice job", "awesome"], 
     AudioEvent.PETTED, 0.9),
    # Sleep → sleepy
    (["go to sleep", "sleep time", "nap time", "sleepy time", "bedtime",
      "good night", "goodnight", "time for bed", "night night", "shh",
      "quiet time", "rest now"], 
     AudioEvent.SILENCE, 0.8),
    # Play → excited
    (["let's play", "play time", "wanna play", "play with me",
      "let's go", "come on", "dance", "party"], 
     AudioEvent.MUSIC, 0.7),
]


# Phrases that mean the LLM is explaining a "no" instead of giving a fact.
_NON_FACT_MARKERS = (
    "does not", "doesn't", "do not", "there is no", "there's no", "not provide",
    "no fact", "no specific", "worth remembering", "the statement", "it seems",
    "koji",  # Koji's own name (wake word) misread as the person's name
)


def parse_fact(raw: str) -> Optional[str]:
    """Pull a real fact out of the extractor's reply, or None.

    Small models ignore 'reply with just no' and write a sentence explaining
    why there's no fact. Only accept 'FACT: ...' lines and reject anything
    that reads like a refusal, an explanation, or a truncated ramble.
    """
    text = raw.strip()
    m = re.search(r"FACT:\s*(.+)", text, re.IGNORECASE)
    if not m:
        return None
    fact = m.group(1).splitlines()[0].strip().strip('"\'').strip()
    lower = fact.lower()
    if not fact or lower.startswith(("no", "none", "n/a", "yes")):
        return None
    if any(marker in lower for marker in _NON_FACT_MARKERS):
        return None
    if len(fact.split()) > 12:
        return None
    return fact


def match_word_reaction(text: str) -> Optional[tuple]:
    """Check if text matches any word reaction pattern.
    Returns (event, intensity) or None."""
    text_lower = text.lower()
    for keywords, event, intensity in WORD_REACTIONS:
        for kw in keywords:
            if kw in text_lower:
                return (event, intensity, kw)
    return None


@dataclass
class DetectionConfig:
    """Thresholds and timing for audio detection."""
    # Amplitude thresholds (RMS, 0.0-1.0 normalized)
    loud_threshold: float = 0.15          # What counts as "loud"
    silence_threshold: float = 0.01       # What counts as "silence"
    
    # Timing
    loud_min_duration: float = 0.1        # Seconds of loud before triggering
    silence_min_duration: float = 30.0    # Seconds of silence before triggering (was 3)
    music_check_interval: float = 1.0     # How often to check for music
    
    # Cooldowns (prevent event spam)
    loud_cooldown: float = 1.0            # Min seconds between loud events
    music_cooldown: float = 5.0           # Min seconds between music events
    speech_cooldown: float = 3.0          # Min seconds between speech events
    name_cooldown: float = 2.0            # Min seconds between name events
    silence_cooldown: float = 60.0        # Min seconds between silence events (don't spam sleepy)
    
    # Whisper settings
    whisper_model: str = "base"           # tiny, base, small, medium, large
    # Koji's name as Whisper writes it. Exact words only: the old fuzzy/phonetic matching fired on
    # "code", "coffee", "candy", "copy"... The STT prompt below makes Whisper spell "Koji" right.
    wake_words: tuple = ("koji", "koji's", "kojis", "kouji", "kohji", "khoji", "kodji", "coji", "kogi", "kochi")
    stt_prompt: str = "Hey Koji. Koji is a robot bunny."
    conversation_timeout: float = 45.0    # Seconds to keep listening after Koji last spoke


class BrainClient:
    """Sends events to the Koji brain server."""
    
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip('/')
        self.session = requests.Session()
        
    def send_event(self, event: AudioEvent, intensity: float = 0.5, 
                   metadata: Optional[dict] = None) -> Optional[dict]:
        """Send an event to the brain server. Returns response data or None."""
        payload = {
            "event": event.value,
            "intensity": max(0.0, min(1.0, intensity)),
            "source": "audio_listener",
            "metadata": metadata or {}
        }
        
        try:
            resp = self.session.post(
                f"{self.base_url}/api/event",
                json=payload,
                timeout=2.0
            )
            if resp.ok:
                data = resp.json()
                log.info(f"Event {event.value} -> mood={data.get('mood')}, "
                        f"changed={data.get('mood_changed')}")
                return data
            else:
                log.warning(f"Brain returned {resp.status_code}: {resp.text}")
                return None
        except requests.RequestException as e:
            log.error(f"Failed to send event: {e}")
            return None
    
    def health_check(self) -> bool:
        """Check if brain server is reachable."""
        try:
            resp = self.session.get(f"{self.base_url}/health", timeout=2.0)
            return resp.ok
        except requests.RequestException:
            return False


class SpeakerRecognizer:
    """Identifies who is speaking using voice embeddings."""
    
    SIMILARITY_THRESHOLD = 0.75
    
    def __init__(self, voices_dir: str = None):
        self._encoder = None
        self._profiles: dict[str, np.ndarray] = {}  # name -> embedding
        self.voices_dir = voices_dir or os.path.expanduser("~/voice-samples")
    
    def _load_encoder(self):
        """Lazy-load the voice encoder."""
        if self._encoder is not None:
            return
        from resemblyzer import VoiceEncoder
        self._encoder = VoiceEncoder()
        log.info("Voice encoder loaded")
        self._enroll_voices()
    
    def _enroll_voices(self):
        """Build speaker profiles from voice samples."""
        from resemblyzer import preprocess_wav
        from pathlib import Path
        
        # Enrollment config: name -> list of wav paths
        enrollment = {
            "Alex": [os.path.join(self.voices_dir, f"{i}.wav") for i in range(1, 9)],
            "Jo": [os.path.join(self.voices_dir, "Jo", "jo.wav")],
        }
        
        for name, paths in enrollment.items():
            embeddings = []
            for p in paths:
                if os.path.exists(p):
                    try:
                        wav = preprocess_wav(Path(p))
                        embeddings.append(self._encoder.embed_utterance(wav))
                    except Exception as e:
                        log.warning(f"Failed to process {p}: {e}")
            
            if embeddings:
                # Average all embeddings for a robust profile
                self._profiles[name] = np.mean(embeddings, axis=0)
                log.info(f"Enrolled speaker '{name}' from {len(embeddings)} samples")
        
        log.info(f"Speaker recognition ready: {list(self._profiles.keys())}")
    
    def identify(self, audio: np.ndarray, sample_rate: int = 16000) -> Optional[str]:
        """Identify who is speaking from an audio chunk.
        Returns speaker name or None if unknown."""
        self._load_encoder()
        
        try:
            from resemblyzer import preprocess_wav
            # Resemblyzer expects float64 audio at 16kHz
            if audio.dtype != np.float64:
                audio = audio.astype(np.float64)
            
            # Need enough audio to get a meaningful embedding (~1-2 seconds)
            if len(audio) < sample_rate:
                return None
            
            embedding = self._encoder.embed_utterance(audio)
            
            best_name = None
            best_score = 0.0
            for name, profile in self._profiles.items():
                score = float(np.dot(embedding, profile))
                if score > best_score:
                    best_score = score
                    best_name = name
            
            if best_score >= self.SIMILARITY_THRESHOLD:
                log.debug(f"Speaker: {best_name} (score={best_score:.3f})")
                return best_name
            else:
                log.debug(f"Unknown speaker (best={best_name}, score={best_score:.3f})")
                return None
        except Exception as e:
            log.debug(f"Speaker identification failed: {e}")
            return None


class ConversationMemory:
    """Tracks recent conversation turns and persistent facts about Koji's world."""
    
    MAX_TURNS = 10  # Keep last N exchanges
    
    def __init__(self, facts_path: Optional[str] = None):
        self.turns: list[dict] = []  # [{"role": "human"/"koji", "text": "..."}, ...]
        self.facts_path = facts_path or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", "data", "koji_memory.txt"
        )
        self._load_facts()
    
    def _load_facts(self) -> None:
        """Load persistent facts from disk."""
        self.facts: list[str] = []
        try:
            if os.path.exists(self.facts_path):
                with open(self.facts_path, 'r') as f:
                    self.facts = [line.strip() for line in f if line.strip()]
                log.info(f"Loaded {len(self.facts)} memories from {self.facts_path}")
        except Exception as e:
            log.warning(f"Could not load memories: {e}")
    
    def add_human(self, text: str) -> None:
        """Record what the human said."""
        self.turns.append({"role": "human", "text": text})
        if len(self.turns) > self.MAX_TURNS:
            self.turns = self.turns[-self.MAX_TURNS:]
    
    def add_koji(self, text: str) -> None:
        """Record what Koji said."""
        self.turns.append({"role": "koji", "text": text})
        if len(self.turns) > self.MAX_TURNS:
            self.turns = self.turns[-self.MAX_TURNS:]
    
    def add_fact(self, fact: str) -> None:
        """Store a new persistent fact."""
        if fact not in self.facts:
            self.facts.append(fact)
            self._save_facts()
            log.info(f"New memory: '{fact}'")
    
    def _save_facts(self) -> None:
        """Persist facts to disk."""
        try:
            os.makedirs(os.path.dirname(self.facts_path), exist_ok=True)
            with open(self.facts_path, 'w') as f:
                f.write('\n'.join(self.facts) + '\n')
        except Exception as e:
            log.warning(f"Could not save memories: {e}")
    
    def format_context(self) -> str:
        """Format memory for injection into the LLM prompt."""
        parts = []
        
        if self.facts:
            parts.append("Things you remember:\n" + '\n'.join(f"- {f}" for f in self.facts[-10:]))
        
        if self.turns:
            parts.append("Recent conversation:")
            for turn in self.turns[-6:]:  # Last 6 turns for context
                speaker = "Them" if turn["role"] == "human" else "You"
                parts.append(f"  {speaker}: {turn['text']}")
        
        return '\n'.join(parts)


class KojiVoice:
    """Handles LLM response generation and TTS playback."""
    
    SYSTEM_PROMPT = """Your name is Koji. You are a small robot with a round screen face.
You know you're a robot. You think that's pretty cool.
You talk like a sweet little kid — simple words, short sentences.
You have feelings and opinions. You're curious about the world.
You live with your family and you like them a lot.
You are talking directly to the person in front of you. Use "you", not "they".

Your personality: curious, playful, a bit sassy, sometimes shy, easily excited.

STRICT RULES — follow these exactly:
- Reply with ONLY 1 short sentence. Nothing else.
- Simple greetings get simple responses like: "Hi!" or "Hey!" or "Hello!"
- Never write stage directions, parentheses, or describe yourself in third person.
- Never narrate actions or emotions in brackets or parentheses.
- No emojis. No lists. No animal sounds. No helpful advice.
- You are speaking out loud. Only write the words you would say."""

    def __init__(self, ollama_url: str = "http://localhost:11434",
                 model: str = "mistral:latest"):
        self.ollama_url = ollama_url.rstrip('/')
        self.model = model
        self.session = requests.Session()
        self._available = None
        self.memory = ConversationMemory()
    
    def is_available(self) -> bool:
        """Check if Ollama is reachable."""
        if self._available is not None:
            return self._available
        try:
            resp = self.session.get(f"{self.ollama_url}/api/tags", timeout=2.0)
            self._available = resp.ok
            if self._available:
                log.info(f"Ollama connected: {self.ollama_url} (model: {self.model})")
            return self._available
        except requests.RequestException:
            self._available = False
            log.warning("Ollama not available - voice responses disabled")
            return False
    
    def generate_response(self, spoken_text: str, mood: str, 
                          intensity: float = 0.5,
                          speaker: Optional[str] = None) -> Optional[str]:
        """Ask the LLM what Koji should say back."""
        if not self.is_available():
            return None
        
        # Track what the human said
        speaker_label = speaker or "Someone"
        self.memory.add_human(spoken_text)
        
        # Build prompt with memory context
        memory_context = self.memory.format_context()
        prompt_parts = [f"Your current mood: {mood} (intensity: {intensity:.1f})"]
        if speaker:
            prompt_parts.append(f"You recognize this person — their name is {speaker}.")
        if memory_context:
            prompt_parts.append(memory_context)
        prompt_parts.append(f"{speaker_label} just said to you: \"{spoken_text}\"")
        prompt_parts.append("What do you say back? Remember, 1 short sentence max.")
        prompt = '\n\n'.join(prompt_parts)
        
        try:
            resp = self.session.post(
                f"{self.ollama_url}/api/generate",
                json={
                    "model": self.model,
                    "system": self.SYSTEM_PROMPT,
                    "prompt": prompt,
                    "stream": False,
                    "options": {
                        "num_predict": 30,  # keep it really short
                        "temperature": 0.7,
                    }
                },
                timeout=15.0
            )
            if resp.ok:
                text = resp.json().get("response", "").strip()
                text = self._clean_response(text)
                if text:
                    log.info(f"Koji says: '{text}'")
                    self.memory.add_koji(text)
                    # Extract facts in background (don't slow down response)
                    threading.Thread(
                        target=self._extract_facts, 
                        args=(spoken_text,),
                        daemon=True
                    ).start()
                    return text
            else:
                log.warning(f"Ollama returned {resp.status_code}")
        except requests.RequestException as e:
            log.error(f"Ollama error: {e}")
        
        return None
    
    def _extract_facts(self, spoken_text: str) -> None:
        """Ask the LLM if anything worth remembering was said."""
        try:
            resp = self.session.post(
                f"{self.ollama_url}/api/generate",
                json={
                    "model": self.model,
                    "prompt": (
                        f'Someone said: "{spoken_text}"\n\n'
                        'Does this contain a fact worth remembering about this person '
                        '(like their name, something they like, or something important)?\n'
                        'If yes, reply with exactly one line: FACT: <the fact as a short phrase>\n'
                        'If no, reply with exactly: NONE\n'
                        'Do not explain.'
                    ),
                    "stream": False,
                    "options": {"num_predict": 30, "temperature": 0.3}
                },
                timeout=10.0
            )
            if resp.ok:
                fact = parse_fact(resp.json().get("response", ""))
                if fact:
                    self.memory.add_fact(fact)
        except Exception as e:
            log.debug(f"Fact extraction failed: {e}")
    
    @staticmethod
    def _clean_response(text: str) -> str:
        """Strip LLM artifacts from the response."""
        import re
        text = text.strip('"').strip("'")
        # Remove anything in parentheses (stage directions)
        text = re.sub(r'\([^)]*\)', '', text)
        # Remove anything in brackets
        text = re.sub(r'\[[^\]]*\]', '', text)
        # Remove anything after " - " (attribution like "- Koji with a giggle")
        text = re.sub(r'\s*-\s+[A-Z].*$', '', text)
        # Remove emojis and non-ASCII
        text = ''.join(c for c in text if c.isascii())
        # Collapse whitespace
        text = re.sub(r'\s+', ' ', text).strip()
        # Take only the first sentence if multiple leaked through
        for end in ['. ', '! ', '? ']:
            idx = text.find(end)
            if idx != -1:
                text = text[:idx + 1]
                break
        return text.strip()
    
    @staticmethod
    def speak(text: str) -> None:
        """Play text through TTS via josay."""
        import subprocess
        import os
        try:
            log.info(f"Speaking: '{text}'")
            env = os.environ.copy()
            env["PATH"] = os.path.expanduser("~/.local/bin") + ":" + env.get("PATH", "")
            
            # Pad text with a brief pause word to avoid clipping the first word
            padded_text = f"... {text}"
            
            result = subprocess.run(
                ["josay", padded_text],
                timeout=60,
                capture_output=True,
                text=True,
                env=env
            )
            if result.returncode != 0:
                log.error(f"josay failed (exit {result.returncode}): {result.stderr[-200:]}")
        except FileNotFoundError:
            log.error("josay not found - install it or check PATH")
        except subprocess.TimeoutExpired:
            log.warning("josay timed out")
        except Exception as e:
            log.error(f"TTS error: {e}")


class AudioAnalyzer:
    """Analyzes audio chunks for various events."""
    
    WHISPER_RATE = 16000  # Whisper always expects 16kHz
    
    def __init__(self, config: DetectionConfig, sample_rate: int = 16000):
        self.config = config
        self.sample_rate = sample_rate
        self._whisper_model = None
        self._librosa_loaded = False
        
        # Precompute resampling ratio if needed
        if self.sample_rate != self.WHISPER_RATE:
            g = gcd(self.sample_rate, self.WHISPER_RATE)
            self._resample_up = self.WHISPER_RATE // g
            self._resample_down = self.sample_rate // g
            log.info(f"Will resample {self.sample_rate}Hz -> {self.WHISPER_RATE}Hz "
                     f"(ratio {self._resample_up}/{self._resample_down})")
        else:
            self._resample_up = None
            self._resample_down = None
    
    def _resample_to_16k(self, audio: np.ndarray) -> np.ndarray:
        """Resample audio to 16kHz for Whisper/librosa analysis."""
        if self._resample_up is None:
            return audio
        return resample_poly(audio, self._resample_up, self._resample_down).astype(np.float32)
        
    def _load_whisper(self):
        """Lazy load whisper model."""
        global whisper
        if self._whisper_model is None:
            log.info(f"Loading Whisper model '{self.config.whisper_model}'...")
            import whisper as w
            whisper = w
            self._whisper_model = whisper.load_model(self.config.whisper_model)
            log.info("Whisper model loaded")
        return self._whisper_model
    
    def _load_librosa(self):
        """Lazy load librosa."""
        global librosa
        if not self._librosa_loaded:
            log.info("Loading librosa...")
            import librosa as lr
            librosa = lr
            self._librosa_loaded = True
            log.info("librosa loaded")
    
    def get_amplitude(self, audio: np.ndarray) -> float:
        """Get RMS amplitude of audio chunk."""
        return float(np.sqrt(np.mean(audio ** 2)))
    
    def detect_music(self, audio: np.ndarray) -> tuple[bool, float]:
        """
        Detect if audio contains music using beat detection.
        Returns (is_music, confidence).
        """
        self._load_librosa()
        
        try:
            # Resample to 16kHz and convert to float32 for librosa
            audio_float = self._resample_to_16k(audio).astype(np.float32)
            
            # Get tempo and beat frames
            tempo, beat_frames = librosa.beat.beat_track(
                y=audio_float, 
                sr=self.WHISPER_RATE,
                units='frames'
            )
            
            # Get spectral features
            spectral_centroids = librosa.feature.spectral_centroid(
                y=audio_float, 
                sr=self.WHISPER_RATE
            )[0]
            
            # Music typically has:
            # - Detectable tempo (60-200 BPM is typical)
            # - Regular beat patterns
            # - Varied spectral content
            
            has_tempo = 60 < tempo < 200
            has_beats = len(beat_frames) > 2
            spectral_variance = np.std(spectral_centroids)
            has_spectral_variety = spectral_variance > 100
            
            is_music = has_tempo and has_beats and has_spectral_variety
            
            # Confidence based on how strong each signal is
            confidence = 0.0
            if has_tempo:
                confidence += 0.4
            if has_beats:
                confidence += 0.3 * min(len(beat_frames) / 10, 1.0)
            if has_spectral_variety:
                confidence += 0.3 * min(spectral_variance / 500, 1.0)
            
            return is_music, confidence
            
        except Exception as e:
            log.debug(f"Music detection error: {e}")
            return False, 0.0
    
    HALLUCINATIONS = {"", "thank you", "thanks for watching", "subscribe", "you", "bye", "thank you very much",
                      "thanks", "okay", "hmm", "uh", "um"}

    def transcribe_speech(self, audio: np.ndarray, already_16k: bool = False) -> Optional[str]:
        """Transcribe one turn with Whisper (name hint in the prompt). None for silence/hallucinations."""
        model = self._load_whisper()
        try:
            audio16 = audio if already_16k else self._resample_to_16k(audio)
            result = model.transcribe(
                audio16.astype(np.float32), language="en", fp16=(model.device.type == "cuda"),
                initial_prompt=self.config.stt_prompt, condition_on_previous_text=False,
                temperature=0.0, without_timestamps=True)
            text = result["text"].strip()
            norm = re.sub(r"[^a-z' ]", "", text.lower()).strip()
            if norm in self.HALLUCINATIONS:
                return None
            return text or None
        except Exception as e:
            log.debug(f"Transcription error: {e}")
            return None

    def contains_wake_word(self, text: str) -> bool:
        """True if the transcript contains Koji's name (exact word match, "ko ji" joined)."""
        if not text:
            return False
        low = re.sub(r"\b(ko|co)[\s-]+ji\b", r"\1ji", text.lower())
        words = set(re.findall(r"[a-z']+", low))
        return any(w in words for w in self.config.wake_words)


class AudioListener:
    """Main audio listener that captures and processes audio."""
    
    def __init__(self, brain_client: BrainClient, config: DetectionConfig,
                 sample_rate: int = TURN_RATE, block_size: int = 512,
                 voice: Optional[Conversation] = None,
                 speaker: Optional[SpeakerRecognizer] = None,
                 turn_config: Optional[TurnConfig] = None):
        self.brain = brain_client
        self.config = config
        self.sample_rate = sample_rate
        self.block_size = block_size
        self.voice = voice            # the streaming voice loop, None in --no-voice mode
        self.speaker = speaker
        self.turn_config = turn_config or TurnConfig()

        self.analyzer = AudioAnalyzer(config, sample_rate)
        self.segmenter: Optional[Segmenter] = None   # built in start_turns() (downloads models once)
        self.turn_queue: queue.Queue = queue.Queue()
        self.handling = threading.Event()   # a turn is being transcribed/answered
        self.wake_wait = 1.2                # after a bare "Koji!", answer once it's been this quiet (s)
        self.cancel_reply = threading.Event()   # set when they start talking again before Koji's first word
        self.carry_text: Optional[str] = None   # text of a dropped reply, merged into the next turn

        # Audio buffer for music analysis
        self.audio_buffer = np.array([], dtype=np.float32)
        self.buffer_lock = threading.Lock()

        # State tracking
        self.last_loud_time = 0.0
        self.last_music_time = 0.0
        self.last_speech_time = 0.0
        self.last_name_time = 0.0
        self.last_silence_time = 0.0
        self.loud_start_time: Optional[float] = None
        self.silence_start_time: Optional[float] = None

        # Conversation mode: after the wake word, every turn is for Koji until it times out
        self.conversation_until: float = 0.0
        self.last_mood: str = "curious"
        self.last_intensity: float = 0.5
        self.last_reply = None        # ReplyTiming of the latest answer (tests read it)
        self.memory: Optional[ConversationMemory] = None   # set in voice mode: facts get extracted into it
        self.on_reply = None          # optional callback(text, timing, end_to_audio_s)

        # Control
        self.running = False
        self.audio_queue: queue.Queue = queue.Queue()

    def _audio_callback(self, indata, frames, time_info, status):
        """Called by sounddevice for each audio block."""
        if status:
            log.warning(f"Audio status: {status}")
        self.audio_queue.put(indata[:, 0].astype(np.float32).copy())

    def _process_amplitude(self, audio: np.ndarray) -> None:
        """Check for loud sounds and silence."""
        now = time.time()
        amplitude = self.analyzer.get_amplitude(audio)

        # Loud sound detection
        if amplitude > self.config.loud_threshold:
            if self.loud_start_time is None:
                self.loud_start_time = now
            elif (now - self.loud_start_time >= self.config.loud_min_duration and
                  now - self.last_loud_time >= self.config.loud_cooldown):
                intensity = min(1.0, amplitude / self.config.loud_threshold)
                self.brain.send_event(AudioEvent.LOUD_NOISE, intensity)
                self.last_loud_time = now
                self.loud_start_time = None
            self.silence_start_time = None
        else:
            self.loud_start_time = None

            # Silence detection
            if amplitude < self.config.silence_threshold:
                if self.silence_start_time is None:
                    self.silence_start_time = now
                elif (now - self.silence_start_time >= self.config.silence_min_duration and
                      now - self.last_silence_time >= self.config.silence_cooldown):
                    self.brain.send_event(AudioEvent.SILENCE, 0.3)
                    self.last_silence_time = now
                    self.silence_start_time = now  # Reset to avoid spam
            else:
                self.silence_start_time = None

    def _process_music(self, audio: np.ndarray) -> None:
        """Check for music in the audio buffer."""
        now = time.time()
        if now - self.last_music_time < self.config.music_cooldown:
            return
        is_music, confidence = self.analyzer.detect_music(audio)
        if is_music and confidence > 0.5:
            self.brain.send_event(AudioEvent.MUSIC, confidence)
            self.last_music_time = now

    @property
    def in_conversation(self) -> bool:
        """Whether Koji is in active conversation mode."""
        return time.time() < self.conversation_until

    @property
    def muted(self) -> bool:
        """Don't feed the turn detector while Koji (or koji_chat) is talking: he'd hear himself."""
        return (self.voice is not None and self.voice.speaking.is_set()) or os.path.exists(CHAT_SPEAKING_FLAG)

    def _start_conversation(self) -> None:
        """Enter/extend conversation mode: follow-ups don't need the wake word."""
        self.conversation_until = time.time() + self.config.conversation_timeout

    # -- turns ----------------------------------------------------------------------------------------
    def start_turns(self) -> None:
        """Load the VAD + Smart Turn models and start the transcription worker."""
        if self.segmenter is None:
            self.segmenter = Segmenter(SileroVAD(), SmartTurn(), self.turn_config,
                                       on_speech_start=self._on_speech_start)
            self.analyzer._load_whisper()
            self.analyzer.transcribe_speech(np.zeros(TURN_RATE, dtype=np.float32), already_16k=True)  # CUDA warm-up
            threading.Thread(target=self._turn_worker, daemon=True).start()
            log.info("Turn detection ready (Silero VAD + Smart Turn)")

    def _on_speech_start(self) -> None:
        """They started talking again: if Koji is still thinking (no sound yet), drop that reply."""
        if self.handling.is_set() and self.voice is not None and not self.voice.speaking.is_set():
            self.cancel_reply.set()

    def _feed_turns(self, audio: np.ndarray) -> None:
        if self.segmenter is None or self.muted:
            return
        block = audio if self.sample_rate == TURN_RATE else self.analyzer._resample_to_16k(audio)
        turn = self.segmenter.push(block)
        if turn is not None:
            log.debug(f"turn {len(turn) / TURN_RATE:.1f}s: {self.segmenter.last_decision}")
            self.turn_queue.put((turn, self.segmenter.ended_at))

    def _turn_worker(self) -> None:
        pending = None   # (text, audio, ended_at, deadline) after a bare "Koji!"
        while True:
            try:
                audio, ended_at = self.turn_queue.get(timeout=None if pending is None else 0.1)
            except queue.Empty:
                seg = self.segmenter
                quiet = time.time() - max(pending[2], seg._last_loud_at if seg else 0.0)
                if (seg is not None and seg.speaking) or quiet < self.wake_wait:
                    if time.time() < pending[3] + 8.0:
                        continue                         # still talking (or just paused): wait for the rest
                text, audio, ended_at, _ = pending       # they stopped after the name: answer it
                pending = None
                self._safe_handle(text, audio, ended_at, 0.0, name_announced=True)
                continue
            self.handling.set()
            try:
                t0 = time.time()
                text = self.analyzer.transcribe_speech(audio, already_16k=True)
                stt_ms = (time.time() - t0) * 1000
                if not text:
                    continue
                if self.carry_text:                      # "...make some tea." [kept talking] "Want any?"
                    text = f"{self.carry_text} {text}"
                    self.carry_text = None
                if pending is not None:                  # "Koji," ... "tell me a joke" -> one request
                    text = f"{pending[0].rstrip('.!?')}, {text}"
                    audio = np.concatenate([pending[1], audio])
                    pending = None
                    self._safe_handle(text, audio, ended_at, stt_ms, name_announced=True)
                elif self.voice is not None and self._bare_wake(text):
                    self._announce_name(text)
                    pending = (text, audio, ended_at, time.time())
                    log.info(f"Heard just the name ('{text}'), listening for the rest")
                else:
                    self._safe_handle(text, audio, ended_at, stt_ms)
            finally:
                if pending is None:
                    self.handling.clear()

    def _bare_wake(self, text: str) -> bool:
        """'Koji.', 'Hey Koji!', 'Koji?': the name and at most one other short word."""
        if not self.analyzer.contains_wake_word(text):
            return False
        words = re.findall(r"[a-z']+", text.lower())
        rest = [w for w in words if w not in self.config.wake_words and w not in ("hey", "hi", "hello", "yo", "ok", "okay")]
        return len(rest) == 0

    def _announce_name(self, text: str) -> None:
        """The face reacts to its name immediately, before the sentence is finished."""
        self.last_name_time = time.time()
        self._start_conversation()
        result = self.brain.send_event(AudioEvent.NAME_CALLED, 0.8, {"text": text})
        if result:
            self.last_mood = result.get("mood", self.last_mood)
            self.last_intensity = result.get("intensity", self.last_intensity)

    def _safe_handle(self, *args, **kwargs) -> None:
        self.handling.set()
        try:
            self._handle_text(*args, **kwargs)
        except Exception as e:  # keep listening whatever happens
            log.exception(f"turn handling failed: {e}")
        finally:
            self.handling.clear()

    def _handle_text(self, text: str, audio: np.ndarray, ended_at: float, stt_ms: float = 0.0,
                     name_announced: bool = False) -> None:
        """React to one transcribed turn: wake word / conversation -> answer; else mood events."""
        now = time.time()
        speaker_name = None
        if self.speaker:
            speaker_name = self.speaker.identify(audio, sample_rate=TURN_RATE)
        tag = f" [{speaker_name}]" if speaker_name else ""
        log.info(f"Heard{tag}: '{text}' (turn end -> text {(now - ended_at) * 1000:.0f} ms, STT {stt_ms:.0f} ms)")
        meta = {"text": text, "speaker": speaker_name or ""}

        wake = self.analyzer.contains_wake_word(text)
        if wake or (self.voice is not None and self.in_conversation):
            event = AudioEvent.NAME_CALLED if (wake and not name_announced) else AudioEvent.SPEECH
            if wake:
                self.last_name_time = now
            result = self.brain.send_event(event, 0.8, meta)
            if result:
                self.last_mood = result.get("mood", self.last_mood)
                self.last_intensity = result.get("intensity", self.last_intensity)
            if self.voice is not None:
                self._start_conversation()
                called = time.time()
                self.cancel_reply.clear()
                if self.segmenter is not None and self.segmenter.speaking:
                    self.cancel_reply.set()              # already talking again while we transcribed
                timing = self.voice.respond(text, self.last_mood, self.last_intensity, speaker=speaker_name,
                                            cancel=self.cancel_reply)
                if timing.cancelled:
                    self.carry_text = text
                    return
                end_to_audio = (called - ended_at) + timing.first_audio if timing.first_audio else None
                if end_to_audio is not None:
                    log.info(f"Latency: end of speech -> Koji's first audio {end_to_audio * 1000:.0f} ms")
                self.last_reply = timing
                self._start_conversation()
                if self.memory is not None and not self.voice.kid:
                    threading.Thread(target=self._remember, args=(text,), daemon=True).start()
                if self.on_reply:
                    self.on_reply(text, timing, end_to_audio)
        else:
            if now - self.last_speech_time < self.config.speech_cooldown:
                return
            reaction = match_word_reaction(text)
            if reaction:
                event, intensity, keyword = reaction
                log.info(f"Word reaction: '{keyword}' -> {event.value} ({intensity})")
                self.brain.send_event(event, intensity, meta)
            else:
                self.brain.send_event(AudioEvent.SPEECH, 0.5, meta)
        self.last_speech_time = now

    def _remember(self, text: str) -> None:
        """Background: ask the LLM whether `text` holds a fact worth keeping (strict FACT:/NONE)."""
        try:
            resp = requests.post(f"{self.voice.ollama_url}/api/generate", timeout=15, json={
                "model": self.voice.model, "stream": False, "keep_alive": "60m",
                "prompt": (f'Someone said: "{text}"\n\n'
                           'Does this contain a fact worth remembering about this person '
                           '(like their name, something they like, or something important)?\n'
                           'If yes, reply with exactly one line: FACT: <the fact as a short phrase>\n'
                           'If no, reply with exactly: NONE\nDo not explain.'),
                "options": {"num_predict": 30, "temperature": 0.3}})
            fact = parse_fact(resp.json().get("response", "")) if resp.ok else None
            if fact:
                self.memory.add_fact(fact)
        except Exception as e:
            log.debug(f"fact extraction failed: {e}")

    def _analysis_loop(self):
        """Background thread: amplitude every block, music every second, turns continuously."""
        music_check_samples = int(self.sample_rate * self.config.music_check_interval)
        last_music_check = 0
        total_samples = 0

        while self.running:
            try:
                audio = self.audio_queue.get(timeout=0.1)
            except queue.Empty:
                continue

            self._process_amplitude(audio)
            self._feed_turns(audio)

            with self.buffer_lock:
                self.audio_buffer = np.concatenate([self.audio_buffer, audio])
                max_samples = self.sample_rate * 5
                if len(self.audio_buffer) > max_samples:
                    self.audio_buffer = self.audio_buffer[-max_samples:]

            total_samples += len(audio)
            if total_samples - last_music_check >= music_check_samples:
                with self.buffer_lock:
                    if len(self.audio_buffer) >= music_check_samples:
                        self._process_music(self.audio_buffer[-music_check_samples:])
                last_music_check = total_samples

    def list_devices(self):
        """Print available audio devices."""
        print("\nAvailable audio devices:")
        print(sd.query_devices())
        print(f"\nDefault input: {sd.query_devices(kind='input')['name']}")
    
    def run(self, device: Optional[int] = None):
        """Start listening to audio."""
        log.info("Starting audio listener...")
        
        # Check brain connection
        if not self.brain.health_check():
            log.error("Cannot connect to brain server!")
            return
        log.info("Connected to brain server")
        self.start_turns()
        if self.voice is not None:
            threading.Thread(target=self.voice.warm, daemon=True).start()
        
        self.running = True
        
        # Start analysis thread
        analysis_thread = threading.Thread(target=self._analysis_loop, daemon=True)
        analysis_thread.start()
        
        # Start audio stream
        try:
            with sd.InputStream(
                samplerate=self.sample_rate,
                blocksize=self.block_size,
                device=device,
                channels=1,
                dtype=np.float32,
                callback=self._audio_callback
            ):
                log.info(f"Listening on device {device or 'default'}... (Ctrl+C to stop)")
                
                while self.running:
                    time.sleep(0.1)
                    
        except KeyboardInterrupt:
            log.info("Stopping...")
        except Exception as e:
            log.error(f"Audio error: {e}")
        finally:
            self.running = False


def main():
    parser = argparse.ArgumentParser(description="Koji Audio Listener")
    parser.add_argument(
        "--brain-url", 
        default="http://192.168.1.41:8585",
        help="Brain server URL (default: http://192.168.1.41:8585)"
    )
    parser.add_argument(
        "--device", 
        type=int, 
        default=None,
        help="Audio input device index (use --list-devices to see options)"
    )
    parser.add_argument(
        "--list-devices",
        action="store_true",
        help="List available audio devices and exit"
    )
    parser.add_argument(
        "--whisper-model",
        default="base",
        choices=["tiny", "base", "small", "medium", "large"],
        help="Whisper model size (default: base; ~30 ms per turn on the 5070 Ti)"
    )
    parser.add_argument(
        "--sample-rate",
        type=int,
        default=None,
        help="Capture sample rate in Hz (default: 16000 if the device accepts it, else its own rate)"
    )
    parser.add_argument(
        "--loud-threshold",
        type=float,
        default=0.15,
        help="RMS amplitude threshold for loud sounds (default: 0.15)"
    )
    parser.add_argument(
        "--ollama-url",
        default="http://localhost:11434",
        help="Ollama API URL (default: http://localhost:11434)"
    )
    parser.add_argument(
        "--model",
        default="mistral:latest",
        help="Ollama model for responses (default: mistral:latest)"
    )
    parser.add_argument(
        "--no-voice",
        action="store_true",
        help="Disable voice responses (LLM + TTS)"
    )
    parser.add_argument("--kiai-url", default="http://localhost:8880", help="kiai TTS API (default: local)")
    parser.add_argument("--tts-voice", default="zoe", help="kiai voice for Koji (default: zoe)")
    parser.add_argument("--kid", action="store_true",
                        help="Kid-safe voice mode (koji_chat's prompt and grown-up nudges, no memory)")
    parser.add_argument("--output-device", default=None, help="Speaker device (default: system default)")
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging"
    )
    
    args = parser.parse_args()
    
    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)
    
    # Configure detection
    config = DetectionConfig(
        loud_threshold=args.loud_threshold,
        whisper_model=args.whisper_model,
    )
    
    # 16 kHz capture: the VAD, Smart Turn, Whisper and librosa all want 16 kHz, and PipeWire's resampler
    # is better than resampling block by block here.
    sample_rate = args.sample_rate
    if sample_rate is None:
        try:
            sd.check_input_settings(device=args.device, samplerate=TURN_RATE, channels=1, dtype="float32")
            sample_rate = TURN_RATE
        except Exception:
            sample_rate = int(sd.query_devices(args.device, kind="input")["default_samplerate"])
    log.info(f"Capture at {sample_rate} Hz")

    # Create brain client
    brain = BrainClient(args.brain_url)
    
    # Voice loop (streaming LLM + TTS) if enabled
    voice = None
    if not args.no_voice:
        memory = ConversationMemory()
        voice = Conversation(ollama_url=args.ollama_url, model=args.model, kiai_url=args.kiai_url,
                             voice=args.tts_voice, kid=args.kid, player=Player(args.output_device),
                             facts=lambda: memory.facts)

    # Create speaker recognizer (lazy-loads on first use)
    speaker = SpeakerRecognizer()
    
    # Create listener
    listener = AudioListener(brain, config, sample_rate=sample_rate,
                             block_size=512 if sample_rate == TURN_RATE else 1024,
                             voice=voice, speaker=speaker)
    if voice is not None and not args.kid:
        listener.memory = memory
    
    if args.list_devices:
        listener.list_devices()
        return
    
    # Run
    listener.run(device=args.device)


if __name__ == "__main__":
    main()
