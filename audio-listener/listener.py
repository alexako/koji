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
import json
import logging
import queue
import sys
import threading
import time
from dataclasses import dataclass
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


class AudioEvent(Enum):
    LOUD_NOISE = "loud_noise"
    MUSIC = "music"
    SPEECH = "speech"
    NAME_CALLED = "name_called"
    SILENCE = "silence"


@dataclass
class DetectionConfig:
    """Thresholds and timing for audio detection."""
    # Amplitude thresholds (RMS, 0.0-1.0 normalized)
    loud_threshold: float = 0.15          # What counts as "loud"
    silence_threshold: float = 0.01       # What counts as "silence"
    
    # Timing
    loud_min_duration: float = 0.1        # Seconds of loud before triggering
    silence_min_duration: float = 30.0    # Seconds of silence before triggering (was 3)
    speech_check_interval: float = 2.0    # How often to run whisper
    music_check_interval: float = 1.0     # How often to check for music
    
    # Cooldowns (prevent event spam)
    loud_cooldown: float = 1.0            # Min seconds between loud events
    music_cooldown: float = 5.0           # Min seconds between music events
    speech_cooldown: float = 3.0          # Min seconds between speech events
    name_cooldown: float = 2.0            # Min seconds between name events
    silence_cooldown: float = 60.0        # Min seconds between silence events (don't spam sleepy)
    
    # Whisper settings
    whisper_model: str = "tiny"           # tiny, base, small, medium, large
    wake_words: tuple = ("koji", "coji", "kogi", "cozy")  # Phonetic variants


class BrainClient:
    """Sends events to the Koji brain server."""
    
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip('/')
        self.session = requests.Session()
        
    def send_event(self, event: AudioEvent, intensity: float = 0.5, 
                   metadata: Optional[dict] = None) -> bool:
        """Send an event to the brain server."""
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
                return True
            else:
                log.warning(f"Brain returned {resp.status_code}: {resp.text}")
                return False
        except requests.RequestException as e:
            log.error(f"Failed to send event: {e}")
            return False
    
    def health_check(self) -> bool:
        """Check if brain server is reachable."""
        try:
            resp = self.session.get(f"{self.base_url}/health", timeout=2.0)
            return resp.ok
        except requests.RequestException:
            return False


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
        """Check if transcription contains Koji's name."""
        if not text:
            return False
        text_lower = text.lower()
        return any(word in text_lower for word in self.config.wake_words)


class AudioListener:
    """Main audio listener that captures and processes audio."""
    
    def __init__(self, brain_client: BrainClient, config: DetectionConfig,
                 sample_rate: int = 48000, block_size: int = 1024):
        self.brain = brain_client
        self.config = config
        self.sample_rate = sample_rate
        self.block_size = block_size
        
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
    
    def _process_speech(self, audio: np.ndarray) -> None:
        """Check for speech and wake word in the audio buffer."""
        now = time.time()
        
        if now - self.last_speech_time < self.config.speech_cooldown:
            return
        
        text = self.analyzer.transcribe_speech(audio)
        
        if text:
            log.info(f"Heard: '{text}'")
            
            # Check for wake word first
            if self.analyzer.contains_wake_word(text):
                if now - self.last_name_time >= self.config.name_cooldown:
                    self.brain.send_event(
                        AudioEvent.NAME_CALLED, 
                        0.8,
                        {"text": text}
                    )
                    self.last_name_time = now
            else:
                # General speech
                self.brain.send_event(
                    AudioEvent.SPEECH, 
                    0.5,
                    {"text": text}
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
    
    # Create listener
    listener = AudioListener(brain, config, sample_rate=sample_rate)
    
    if args.list_devices:
        listener.list_devices()
        return
    
    # Run
    listener.run(device=args.device)


if __name__ == "__main__":
    main()
