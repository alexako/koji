#!/usr/bin/env python3
"""
Audio listener for Koji - monitors microphone and sends events to the brain server.

Detects:
- Loud sounds (amplitude threshold)
- Music (beat detection via librosa)
- Speech (whisper transcription)
- Name ("Koji" wake word)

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
    speech_check_interval: float = 4.0    # How often to run whisper
    music_check_interval: float = 1.0     # How often to check for music
    
    # Cooldowns (prevent event spam)
    loud_cooldown: float = 1.0            # Min seconds between loud events
    music_cooldown: float = 5.0           # Min seconds between music events
    speech_cooldown: float = 3.0          # Min seconds between speech events
    name_cooldown: float = 2.0            # Min seconds between name events
    silence_cooldown: float = 60.0        # Min seconds between silence events (don't spam sleepy)
    
    # Whisper settings
    whisper_model: str = "base"           # tiny, base, small, medium, large
    wake_words: tuple = (
        # Exact and near-exact
        "koji", "coji", "kogi", "cozy", "kochi", "kohi", "kosi",
        "cohi", "cogey", "koji's", "kody", "co-ji", "kodji", "kozy",
        "ko ji", "kodgy", "khoji", "couji", "kouji",
        # Common Whisper mishears from the logs
        "kaji", "coach", "coachie", "coaching", "co-sie", "cosie",
        "georgie", "co ji", "cosy",
    )
    conversation_timeout: float = 30.0    # Seconds to keep listening after wake word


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
    
    def transcribe_speech(self, audio: np.ndarray) -> Optional[str]:
        """
        Transcribe audio using Whisper.
        Returns transcription or None if no speech detected.
        """
        model = self._load_whisper()
        
        try:
            # Resample to 16kHz - Whisper expects float32 at 16kHz
            audio_float = self._resample_to_16k(audio).astype(np.float32)
            
            # Pad or trim to 30 seconds (whisper's expected input)
            audio_padded = whisper.pad_or_trim(audio_float)
            
            # Make log-Mel spectrogram
            mel = whisper.log_mel_spectrogram(audio_padded).to(model.device)
            
            # Detect language and decode
            options = whisper.DecodingOptions(
                language="en",
                fp16=False,  # Use fp32 for CPU
                without_timestamps=True
            )
            result = whisper.decode(model, mel, options)
            
            text = result.text.strip().lower()
            
            # Filter out common Whisper hallucinations on silence/noise
            hallucinations = [
                "thank you", "thanks for watching", "subscribe",
                "you", "bye", "", "."
            ]
            if text in hallucinations:
                return None
                
            return text if text else None
            
        except Exception as e:
            log.debug(f"Transcription error: {e}")
            return None
    
    def contains_wake_word(self, text: str) -> bool:
        """Check if transcription contains Koji's name using fuzzy matching."""
        if not text:
            return False
        text_lower = text.lower()
        
        # Exact substring match against known wake words
        if any(word in text_lower for word in self.config.wake_words):
            return True
        
        # Fuzzy match each word against "koji" and common phonetic targets
        targets = ["koji", "kochi", "cozy", "coji"]
        for word in text_lower.replace(",", " ").replace(".", " ").split():
            word = word.strip(".,!?'\"")
            if len(word) < 3 or len(word) > 9:
                continue
            for target in targets:
                if self._is_similar(word, target, max_dist=2):
                    return True
        
        # Check if it sounds like "koji" using starting consonant patterns
        # Whisper tends to keep the initial K/C sound
        for word in text_lower.replace(",", " ").replace(".", " ").split():
            word = word.strip(".,!?'\"")
            if len(word) < 3 or len(word) > 9:
                continue
            # Starts with k/c sound + has an 'i' or 'ee' ending
            if (word[0] in ('k', 'c') and 
                any(word.endswith(s) for s in ('i', 'ie', 'ji', 'gy', 'sy', 'ey', 'ee', 'y'))):
                log.debug(f"Phonetic wake word match: '{word}'")
                return True
        
        return False
    
    @staticmethod
    def _is_similar(a: str, b: str, max_dist: int = 2) -> bool:
        """Simple Levenshtein distance check."""
        if abs(len(a) - len(b)) > max_dist:
            return False
        m, n = len(a), len(b)
        dp = list(range(n + 1))
        for i in range(1, m + 1):
            prev, dp[0] = dp[0], i
            for j in range(1, n + 1):
                temp = dp[j]
                dp[j] = min(
                    dp[j] + 1,
                    dp[j-1] + 1,
                    prev + (0 if a[i-1] == b[j-1] else 1)
                )
                prev = temp
        return dp[n] <= max_dist


class AudioListener:
    """Main audio listener that captures and processes audio."""
    
    def __init__(self, brain_client: BrainClient, config: DetectionConfig,
                 sample_rate: int = 48000, block_size: int = 1024,
                 voice: Optional[KojiVoice] = None,
                 speaker: Optional[SpeakerRecognizer] = None):
        self.brain = brain_client
        self.config = config
        self.sample_rate = sample_rate
        self.block_size = block_size
        self.voice = voice
        self.speaker = speaker
        
        self.analyzer = AudioAnalyzer(config, sample_rate)
        
        # Audio buffer for analysis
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
        
        # Conversation mode: after wake word, keep listening for responses
        self.conversation_until: float = 0.0
        self.last_mood: str = "curious"
        self.last_intensity: float = 0.5
        self.is_speaking: bool = False
        
        # Control
        self.running = False
        self.audio_queue: queue.Queue = queue.Queue()
        
    def _audio_callback(self, indata, frames, time_info, status):
        """Called by sounddevice for each audio block."""
        if status:
            log.warning(f"Audio status: {status}")
        
        # Convert to mono float32
        audio = indata[:, 0].astype(np.float32)
        self.audio_queue.put(audio.copy())
    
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
                # Intensity based on how much over threshold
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
    
    def _play_wake_sound(self) -> None:
        """Play a quick chirp to acknowledge the wake word."""
        import subprocess, os
        sound = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "sounds", "wake.wav")
        if os.path.exists(sound):
            subprocess.Popen(["aplay", sound], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    
    def _start_conversation(self) -> None:
        """Enter conversation mode — keep listening for follow-ups."""
        self.conversation_until = time.time() + self.config.conversation_timeout
        log.info(f"Conversation mode: listening for {self.config.conversation_timeout}s")
    
    def _respond(self, text: str, event: AudioEvent = AudioEvent.SPEECH, 
                 speaker: Optional[str] = None) -> None:
        """Send event to brain, generate LLM response, speak it."""
        result = self.brain.send_event(event, 0.8, {"text": text, "speaker": speaker or ""})
        
        if result:
            self.last_mood = result.get("mood", "curious")
            self.last_intensity = result.get("intensity", 0.5)
        
        if self.voice:
            response = self.voice.generate_response(
                text, self.last_mood, self.last_intensity, speaker=speaker
            )
            if response:
                # Speak in background so we keep listening
                def _speak_and_extend():
                    self.is_speaking = True
                    self.voice.speak(response)
                    self.is_speaking = False
                    self._start_conversation()
                threading.Thread(target=_speak_and_extend, daemon=True).start()
    
    def _process_speech(self, audio: np.ndarray) -> None:
        """Check for speech and wake word in the audio buffer."""
        if self.is_speaking or os.path.exists(CHAT_SPEAKING_FLAG):
            return  # Don't listen to ourselves (or to koji_chat speaking)
        
        now = time.time()
        
        if now - self.last_speech_time < self.config.speech_cooldown:
            return
        
        text = self.analyzer.transcribe_speech(audio)
        
        if text:
            # Identify who's speaking
            speaker_name = None
            if self.speaker:
                audio_16k = self.analyzer._resample_to_16k(audio)
                speaker_name = self.speaker.identify(audio_16k, sample_rate=16000)
            
            speaker_tag = f" [{speaker_name}]" if speaker_name else ""
            log.info(f"Heard{speaker_tag}: '{text}'")
            
            # Check for wake word first (triggers conversation mode)
            if self.analyzer.contains_wake_word(text):
                self.last_name_time = now
                if self.voice:
                    # Chirp + conversation mode only make sense if Koji will answer
                    self._start_conversation()
                    self._play_wake_sound()
                self._respond(text, AudioEvent.NAME_CALLED, speaker=speaker_name)
            elif self.in_conversation:
                # In conversation mode — respond to everything
                remaining = self.conversation_until - now
                log.info(f"Conversation mode ({remaining:.0f}s left) — responding")
                self._respond(text, AudioEvent.SPEECH, speaker=speaker_name)
            else:
                # Check for quick word reactions (no LLM, just mood change)
                reaction = match_word_reaction(text)
                if reaction:
                    event, intensity, keyword = reaction
                    log.info(f"Word reaction: '{keyword}' -> {event.value} ({intensity})")
                    self.brain.send_event(event, intensity, {"text": text, "speaker": speaker_name or ""})
                else:
                    # Generic speech
                    self.brain.send_event(
                        AudioEvent.SPEECH, 
                        0.5,
                        {"text": text, "speaker": speaker_name or ""}
                    )
            
            self.last_speech_time = now
    
    def _analysis_loop(self):
        """Background thread for audio analysis."""
        music_check_samples = int(self.sample_rate * self.config.music_check_interval)
        speech_check_samples = int(self.sample_rate * self.config.speech_check_interval)
        
        last_music_check = 0
        last_speech_check = 0
        total_samples = 0
        
        while self.running:
            try:
                # Get audio from queue with timeout
                audio = self.audio_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            
            # Always check amplitude (fast)
            self._process_amplitude(audio)
            
            # Add to buffer for longer-term analysis
            with self.buffer_lock:
                self.audio_buffer = np.concatenate([self.audio_buffer, audio])
                
                # Keep buffer at reasonable size (last 5 seconds)
                max_samples = self.sample_rate * 5
                if len(self.audio_buffer) > max_samples:
                    self.audio_buffer = self.audio_buffer[-max_samples:]
            
            total_samples += len(audio)
            
            # Periodic music check
            if total_samples - last_music_check >= music_check_samples:
                with self.buffer_lock:
                    if len(self.audio_buffer) >= music_check_samples:
                        self._process_music(self.audio_buffer[-music_check_samples:])
                last_music_check = total_samples
            
            # Periodic speech check
            if total_samples - last_speech_check >= speech_check_samples:
                with self.buffer_lock:
                    if len(self.audio_buffer) >= speech_check_samples:
                        self._process_speech(self.audio_buffer[-speech_check_samples:])
                last_speech_check = total_samples
    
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
        default="tiny",
        choices=["tiny", "base", "small", "medium", "large"],
        help="Whisper model size (default: tiny)"
    )
    parser.add_argument(
        "--sample-rate",
        type=int,
        default=None,
        help="Capture sample rate in Hz (default: auto-detect from device, typically 48000)"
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
    
    # Auto-detect sample rate from device if not specified
    sample_rate = args.sample_rate
    if sample_rate is None:
        if args.device is not None:
            dev_info = sd.query_devices(args.device)
            sample_rate = int(dev_info['default_samplerate'])
            log.info(f"Auto-detected sample rate: {sample_rate}Hz from device '{dev_info['name']}'")
        else:
            sample_rate = 16000  # Default for system default device
    
    # Create brain client
    brain = BrainClient(args.brain_url)
    
    # Create voice (LLM + TTS) if enabled
    voice = None
    if not args.no_voice:
        voice = KojiVoice(ollama_url=args.ollama_url, model=args.model)
        if not voice.is_available():
            log.warning("Voice responses disabled (Ollama not available)")
            voice = None
    
    # Create speaker recognizer (lazy-loads on first use)
    speaker = SpeakerRecognizer()
    
    # Create listener
    listener = AudioListener(brain, config, sample_rate=sample_rate, voice=voice, speaker=speaker)
    
    if args.list_devices:
        listener.list_devices()
        return
    
    # Run
    listener.run(device=args.device)


if __name__ == "__main__":
    main()
