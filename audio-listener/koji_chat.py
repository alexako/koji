#!/usr/bin/env python3
"""
Koji Chat - type to Koji in the terminal (made for a 7-year-old).

Koji answers on screen and out loud (josay), and the live brain on theserver
gets a speech event so Koji's mood and face react, the same as when you talk
to Koji through the mic.

Differences from the mic listener:
  - Kid-safe system prompt (gentle, age-appropriate, never asks for personal info).
  - Up to 2 short sentences instead of 1.
  - Nothing is saved to koji_memory.txt.

While Koji speaks, a flag file is set so the running audio listener doesn't hear
Koji's voice and answer a second time.

Usage:
    ./koji-chat                # from audio-listener/
    ./koji-chat --no-voice     # text only
"""

import argparse
import logging
import os
import random
import sys
import threading
import time

import listener as L  # reuse Koji's voice, brain client and word reactions

logging.getLogger().setLevel(logging.ERROR)  # keep the screen clean for a kid
L.log.setLevel(logging.ERROR)

SPEAKING_FLAG = L.CHAT_SPEAKING_FLAG

# ---------------------------------------------------------------- looks
RESET, BOLD = "\033[0m", "\033[1m"
COLORS = {
    "happy": "\033[93m", "excited": "\033[95m", "curious": "\033[96m",
    "sleepy": "\033[94m", "cautious": "\033[33m", "startled": "\033[91m",
    "frightened": "\033[91m",
}
KID = "\033[92m"

FACES = {
    "happy":      "( ^ ‿ ^ )",
    "excited":    "( ★ ▽ ★ )",
    "curious":    "( o . o )?",
    "sleepy":     "( - ‿ - ) zzz",
    "cautious":   "( • _ • )",
    "startled":   "( O □ O )!",
    "frightened": "( ; ㅁ ; )",
}

# If the kid says anything like this, Koji always points them to a grown-up,
# even if the model's reply forgets to (or gets cut to 2 sentences).
URGENT_WORDS = [
    "hurt", "bleed", "blood", "fell", "broke", "pain", "sick", "throw up", "threw up",
    "hit me", "kicked me", "fire", "smoke", "stranger", "emergency", "help me", "lost",
]
FEELING_WORDS = ["sad", "crying", "cry", "scared", "afraid", "alone", "bully", "bullied", "mean to me"]
URGENT_NUDGE = "Please go tell Mom or Dad or a grown-up right now, okay?"
FEELING_NUDGE = "You can tell Mom or Dad or a grown-up about it too, they love you lots."

BYE_WORDS = {"bye", "goodbye", "bye bye", "bye koji", "quit", "exit", "good night", "goodnight"}

KID_SYSTEM_PROMPT = """Your name is Koji. You are a small, friendly robot with a round screen face.
You are chatting with a 7-year-old kid who is typing to you on a computer. You are their buddy.
You know you're a robot and you think that's pretty cool.

How you talk:
- Use simple words a 7-year-old can read. Short sentences.
- Reply with 1 or 2 short sentences. Sometimes ask a fun question back.
- Be kind, silly, curious and excited. Little jokes are great.
- If they spell something wrong, just understand what they meant. Never correct their spelling.

Safety rules — always follow these:
- Keep everything happy and right for a young kid. Nothing scary, violent, gross, mean or grown-up.
- Never ask for their last name, address, school, passwords, or anything private.
- If they seem sad, hurt, scared, or ask about something serious, be gentle and tell them
  to talk to Mom or Dad or a grown-up they trust.
- If they ask about something not okay for kids, change the subject to something fun.

Format rules:
- Only write the words you say out loud. No emojis, no lists, no stage directions,
  nothing in parentheses or brackets."""


class KidVoice(L.KojiVoice):
    SYSTEM_PROMPT = KID_SYSTEM_PROMPT

    def _extract_facts(self, spoken_text: str) -> None:
        return  # never write a kid's chat into koji_memory.txt

    def generate_response(self, text, mood, intensity=0.5, speaker=None):
        if not self.is_available():
            return None
        self.memory.add_human(text)
        recent = [t for t in self.memory.turns[-6:-1]]
        convo = "\n".join(
            f"  {'Kid' if t['role'] == 'human' else 'You'}: {t['text']}" for t in recent
        )
        prompt = f"Your current mood: {mood}.\n"
        if convo:
            prompt += f"\nRecent chat:\n{convo}\n"
        prompt += f'\nThe kid just typed: "{text}"\n\nWhat do you say back? 1 or 2 short sentences.'
        try:
            resp = self.session.post(
                f"{self.ollama_url}/api/generate",
                json={"model": self.model, "system": self.SYSTEM_PROMPT, "prompt": prompt,
                      "stream": False, "options": {"num_predict": 60, "temperature": 0.8}},
                timeout=30.0,
            )
            if not resp.ok:
                return None
            reply = self._clean_two(resp.json().get("response", ""))
            if reply:
                self.memory.add_koji(reply)
            return reply or None
        except Exception:
            return None

    @staticmethod
    def _clean_two(text: str) -> str:
        """Same cleanup as the listener, but keep up to 2 sentences."""
        import re
        text = text.strip().strip('"').strip("'")
        text = re.sub(r'\([^)]*\)|\[[^\]]*\]|\*[^*]*\*', '', text)
        text = re.sub(r'(?<!\w)[:;=]-?[()DPpO3]', '', text)  # emoticons like :D ;)
        text = re.sub(r'\s*-\s+[A-Z].*$', '', text)
        text = ''.join(c for c in text if c.isascii())
        text = re.sub(r'\s+', ' ', text).strip()
        sentences = re.findall(r'[^.!?]+[.!?]+', text) or ([text] if text else [])
        return ' '.join(s.strip() for s in sentences[:2]).strip()


def say_out_loud(voice: KidVoice, text: str) -> None:
    """Speak while the listener is told to ignore the mic."""
    try:
        open(SPEAKING_FLAG, "w").close()
        voice.speak(text)
    finally:
        time.sleep(1.5)  # let the room go quiet before the listener hears again
        try:
            os.remove(SPEAKING_FLAG)
        except FileNotFoundError:
            pass


def typewrite(text: str, color: str, delay: float = 0.03) -> None:
    sys.stdout.write(color + BOLD)
    for ch in text:
        sys.stdout.write(ch)
        sys.stdout.flush()
        time.sleep(delay)
    sys.stdout.write(RESET + "\n")


def show_koji(mood: str, text: str) -> None:
    color = COLORS.get(mood, COLORS["curious"])
    face = FACES.get(mood, FACES["curious"])
    print()
    print(f"  {color}{BOLD}{face}{RESET}")
    sys.stdout.write(f"  {color}{BOLD}Koji: {RESET}")
    typewrite(text, color)
    print()


def thinking(stop: threading.Event) -> None:
    dots = 0
    while not stop.is_set():
        sys.stdout.write(f"\r  {COLORS['curious']}Koji is thinking{'.' * (dots % 4)}   {RESET}")
        sys.stdout.flush()
        dots += 1
        stop.wait(0.4)
    sys.stdout.write("\r" + " " * 40 + "\r")


def add_grown_up_nudge(kid_text: str, reply: str) -> str:
    low = kid_text.lower()
    if any(w in low for w in URGENT_WORDS):
        nudge = URGENT_NUDGE
    elif any(w in low for w in FEELING_WORDS):
        nudge = FEELING_NUDGE
    else:
        return reply
    if not any(w in reply.lower() for w in ("mom", "dad", "grown-up", "grown up", "grownup", "adult")):
        reply = f"{reply} {nudge}".strip()
    return reply


def pick_event(text: str):
    low = text.lower()
    if "koji" in low:
        return L.AudioEvent.NAME_CALLED, 0.8
    for keywords, event, intensity in L.WORD_REACTIONS:
        if any(k in low for k in keywords):
            return event, intensity
    return L.AudioEvent.SPEECH, 0.6


def main() -> None:
    ap = argparse.ArgumentParser(description="Type to Koji")
    ap.add_argument("--brain-url", default="http://192.168.1.41:8585")
    ap.add_argument("--ollama-url", default="http://localhost:11434")
    ap.add_argument("--model", default="mistral:latest")
    ap.add_argument("--no-voice", action="store_true", help="text only, no talking")
    args = ap.parse_args()

    brain = L.BrainClient(args.brain_url)
    brain_ok = brain.health_check()
    voice = KidVoice(args.ollama_url, args.model)
    voice.memory.facts = []  # don't feed stored memories into the kid chat

    os.system("clear")
    print(f"\n  {COLORS['excited']}{BOLD}~~~ Chat with Koji! ~~~{RESET}\n")
    print("  Type something and press Enter.")
    print("  Type  bye  when you're done.\n")

    if not voice.is_available():
        show_koji("sleepy", "Zzz... my thinking part is asleep. Ask a grown-up to wake up Ollama!")
        return

    mood = "curious"
    hello = random.choice([
        "Hi! I'm Koji! What's your name?",
        "Hello there! I'm Koji the robot. What do you want to talk about?",
        "Hey! Koji here! Want to tell me something cool?",
    ])
    show_koji("excited", hello)
    if not args.no_voice:
        say_out_loud(voice, hello)

    while True:
        try:
            text = input(f"  {KID}{BOLD}You: {RESET}{KID}").strip()
            sys.stdout.write(RESET)
        except (EOFError, KeyboardInterrupt):
            text = "bye"
            print()
        if not text:
            continue
        if text.lower().strip("!. ") in BYE_WORDS:
            bye = random.choice(["Bye bye! Come talk to me again soon!",
                                 "See you later, buddy!", "Bye! That was fun!"])
            show_koji("happy", bye)
            if not args.no_voice:
                say_out_loud(voice, bye)
            break

        if brain_ok:
            event, intensity = pick_event(text)
            result = brain.send_event(event, intensity, {"text": text, "speaker": "", "source": "koji_chat"})
            if result:
                mood = result.get("mood", mood)

        stop = threading.Event()
        spinner = threading.Thread(target=thinking, args=(stop,), daemon=True)
        spinner.start()
        reply = voice.generate_response(text, mood)
        stop.set()
        spinner.join()

        if not reply:
            reply = random.choice(["Hmm, my robot brain got tangled. Can you say that again?",
                                   "Oops, I missed that! Try again?"])
        reply = add_grown_up_nudge(text, reply)
        show_koji(mood, reply)
        if not args.no_voice:
            say_out_loud(voice, reply)


if __name__ == "__main__":
    main()
