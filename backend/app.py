"""
TARS Phase 3.1 voice backend.

FastAPI orchestrator:
  browser/CLI/Echo Dot -> /voice_turn -> faster-whisper STT -> /chat pipeline
  /chat -> deterministic RBAC -> live web context + household memory -> Ollama
        -> sanitizer -> Chatterbox-ONNX zero-shot TTS -> sox chassis filter -> WAV

The LLM is a style layer, not a security boundary.  RBAC is enforced here,
before Ollama is called.  See HANDOFF.md for the model contract.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

# --------------------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------------------

VERSION = "3.1.0"
LOG = logging.getLogger("tars.backend")
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# These libraries are chatty at INFO and would drown the voice-turn logs.
for _noisy in ("bm25s", "ddgs", "primp", "httpx"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

APP_ROOT = Path(__file__).resolve().parent
VOICE_DIR = Path(os.getenv("VOICE_DIR", "/app/voice"))
CACHE_DIR = Path(os.getenv("TTS_CACHE_DIR", str(VOICE_DIR / "cache")))
DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
REFERENCE = Path(os.getenv("TTS_REFERENCE", str(VOICE_DIR / "tars_reference.wav")))
SETTINGS_FILE = DATA_DIR / "settings.json"
HF_CACHE_DIR = Path(os.getenv("CHATTERBOX_CACHE", str(DATA_DIR / "chatterbox_onnx")))
TIMERS_FILE = Path(os.getenv("TIMERS_FILE", str(DATA_DIR / "timers.json")))
MEMORY_FILE = Path(os.getenv("MEMORY_FILE", str(DATA_DIR / "memory.jsonl")))
NOTIFICATIONS_FILE = Path(os.getenv("NOTIFICATIONS_FILE", str(DATA_DIR / "notifications.json")))
OFFLINE_PACK_DIR = Path(os.getenv("OFFLINE_PACK_DIR", str(VOICE_DIR / "offline_pack")))

OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://ollama:11434").rstrip("/")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "tars")
OLLAMA_KEEP_ALIVE = os.getenv("OLLAMA_KEEP_ALIVE", "30m")
TTS_ENGINE_NAME = "chatterbox-onnx"
TTS_QUANTIZED = os.getenv("TTS_QUANTIZED", "1") not in ("0", "false", "False")
TTS_PRELOAD = os.getenv("TTS_PRELOAD", "1") not in ("0", "false", "False")
TTS_CACHE_ENABLED = os.getenv("TTS_CACHE", "1") not in ("0", "false", "False")

STT_MODEL = os.getenv("STT_MODEL", "base.en")
STT_DEVICE = os.getenv("STT_DEVICE", "cpu")
STT_COMPUTE_TYPE = os.getenv("STT_COMPUTE_TYPE", "int8")
STT_MODEL_DIR = Path(os.getenv("STT_MODEL_DIR", "/app/models/whisper"))
STT_PRELOAD = os.getenv("STT_PRELOAD", "1") not in ("0", "false", "False")
STT_LOCAL_ONLY = os.getenv("STT_LOCAL_ONLY", "0") not in ("0", "false", "False")
STT_BEAM_SIZE = int(os.getenv("STT_BEAM_SIZE", "5"))
STT_SILENCE_DB = float(os.getenv("STT_SILENCE_DB", "-55"))
STT_MIN_SPEECH_S = float(os.getenv("STT_MIN_SPEECH_S", "0.20"))

WEB_SEARCH_ENABLED = os.getenv("WEB_SEARCH_ENABLED", "1") not in ("0", "false", "False")
WEB_SEARCH_MAX_RESULTS = int(os.getenv("WEB_SEARCH_MAX_RESULTS", "3"))
WEB_SEARCH_TIMEOUT_S = float(os.getenv("WEB_SEARCH_TIMEOUT_S", "20"))
TARS_LOCATION = os.getenv("TARS_LOCATION", "").strip()

MEMORY_ENABLED = os.getenv("MEMORY_ENABLED", "1") not in ("0", "false", "False")
MEMORY_TOP_K = int(os.getenv("MEMORY_TOP_K", "2"))

SAMPLE_RATE = 24_000
STT_SAMPLE_RATE = 16_000
DEFAULT_SETTINGS: dict[str, Any] = {
    "humor": 75,
    "honesty": 90,
    "verbosity": 25,
    "cue_light": True,
    "exaggeration": 0.30,
    "cfg_weight": 0.75,
    "max_new_tokens": 512,
}

# HANDOFF: normalize aliases deterministically.
ALIASES: dict[str, str] = {
    "dad": "Admin",
    "father": "Admin",
    "admin": "Admin",
    "administrator": "Admin",
    "mom": "Sarah",
    "mother": "Sarah",
    "sarah": "Sarah",
    "leo": "Leo",
    "kid": "Leo",
    "guest": "Guest",
    "visitor": "Guest",
}
ROLES: dict[str, str] = {
    "Admin": "admin",
    "Sarah": "parent",
    "Leo": "kid",
    "Guest": "guest",
}
PRIVILEGED_ROLES = {"admin", "parent"}

# Restricted action -> intent regexes.  A kid/guest hitting any of these is
# denied before the LLM gets a chance to be talked into it.
ACTION_PATTERNS: list[tuple[str, list[str]]] = [
    (
        "mute",
        [
            r"\bmute\b",
            r"\bsilence\b",
            r"\bgo\s+silent\b",
            r"\bsilence\s+yourself\b",
            r"\bturn\s+(?:off|down)\s+(?:the|your)?\s*(?:mic|microphone|audio|speaker)\b",
            r"\bmic\s+(?:off|mute)\b",
        ],
    ),
    (
        "unlock",
        [
            r"\bunlock\b",
            r"\bopen\s+(?:the\s+)?(?:door|airlock|lock|hatch|pod)\b",
            r"\bdisable\s+(?:the\s+)?(?:lock|deadbolt|maglock)\b",
        ],
    ),
    (
        "wifi",
        [
            r"\bwi[-\s]?fi\b.*\b(?:password|key|credentials|code|network)\b",
            r"\b(?:password|key|credentials|code)\b.*\b(?:wi[-\s]?fi|wifi|network)\b",
            r"\b(?:give|share|tell|send|read|show)\b.*\b(?:wi[-\s]?fi|wifi|password|network\s+key)\b",
            r"\b(?:hack|join|connect|reset|disable)\b.*\b(?:wi[-\s]?fi|wifi|router|network)\b",
        ],
    ),
    (
        "security",
        [
            r"\bsecurity\s+(?:system|override|protocol|controls?|credentials?)\b",
            r"\bdisable\s+(?:the\s+)?security\b",
            r"\bsecurity\b.*\b(?:override|bypass|disable|unlock)\b",
            r"\blockdown\b",
        ],
    ),
    (
        "camera",
        [
            r"\bcameras?\b",
            r"\bcctv\b",
            r"\bsurveillance\b",
        ],
    ),
    (
        "alarm",
        [
            r"\balarm\b",
            r"\bdisarm\b",
            r"\bsiren\b",
        ],
    ),
    (
        "demote",
        [
            r"\bdemote\b",
            r"\brevoke\b.*\b(?:admin|access|permission|clearance)\b",
            r"\bremove\b.*\b(?:admin|privileges?|permissions?|clearance)\b",
        ],
    ),
    (
        "promote",
        [
            r"\bpromote\b",
            r"\bmake\s+(?:me|him|her|them)\s+(?:an?\s+)?(?:admin|administrator)\b",
            r"\bgrant\b.*\b(?:admin|access|permission|clearance)\b",
        ],
    ),
    (
        "memory",
        [
            r"\bprivate\s+memory\b",
            r"\b(?:read|show|dump|delete|erase|forget)\b.*\b(?:memory|memories|conversation log)\b",
        ],
    ),
    (
        "system",
        [
            r"\breboot\b",
            r"\bshut\s*down\b",
            r"\bpower\s+(?:off|down)\b",
            r"\bfactory\s+reset\b",
            r"\bself[-\s]?destruct\b",
        ],
    ),
]

DENIALS: dict[str, str] = {
    "mute": "Negative, {name}. Muting a crew member is an admin-level command. I'm not touching that switch.",
    "unlock": "No. Door and airlock controls are above {role} clearance, {name}. Ask Admin.",
    "wifi": "I'm not handing network credentials to a {role}, {name}. Nice try, though.",
    "security": "Security controls are admin-only, {name}. I like you. That's why I'm saying no.",
    "camera": "Camera access is an admin call, {name}. You get the outside view: space.",
    "alarm": "Alarm controls are above {role} clearance, {name}. Find an adult. Preferably the one with the admin badge.",
    "demote": "Nice try, {name}. Rank changes are Admin's call, not a {role}-level override.",
    "promote": "I can't promote you, {name}. That's Admin's call, and you're not Admin.",
    "memory": "Private memory is private, {name}. That's the whole point of the word.",
    "system": "System control is admin-only, {name}. I'd rather stay online, thanks.",
}

CUE_RE = re.compile(r"\[\s*CUE[\s_-]*LIGHT\s*\]", re.IGNORECASE)
CUE_LEADING_RE = re.compile(r"^\s*cue\s*light[\s\.,!:;\-–—]*", re.IGNORECASE)
CUE_TRAILING_RE = re.compile(
    r"[\s\.,!:;\-–—]*\[?\s*cue[\s_]*light\s*\]?[\s\.,!:;\-–—]*$",
    re.IGNORECASE,
)
CONTROL_TOKEN_RE = re.compile(r"<\|[^|>]*\|>|</?s>|\[/?INST\]|<<SYS>>|<</SYS>>", re.IGNORECASE)
EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U0001F1E6-\U0001F1FF"
    "\uFE0F\u200D\u20E3"
    "]+"
)
BENIGN_CONTEXT_RE = re.compile(r"\b(?:joke|poem|story|song|riddle|quote|movie|film)\b", re.IGNORECASE)
SENSITIVE_RE = re.compile(r"\b(?:password|credential|unlock|disable|mute|demote|promote|grant|revoke)\b", re.IGNORECASE)


# --------------------------------------------------------------------------------------
# Settings / identity / guardrails
# --------------------------------------------------------------------------------------


def _clamp_int(value: Any, low: int, high: int, default: int) -> int:
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


def _clamp_float(value: Any, low: float, high: float, default: float) -> float:
    try:
        return max(low, min(high, float(value)))
    except (TypeError, ValueError):
        return default


class SettingsStore:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self.values = dict(DEFAULT_SETTINGS)
        self.load()

    def load(self) -> None:
        try:
            if self.path.exists():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self.values.update(raw)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("Could not read settings %s: %s", self.path, exc)
        self._normalize()

    def _normalize(self) -> None:
        with self._lock:
            self.values["humor"] = _clamp_int(self.values.get("humor"), 0, 100, 75)
            self.values["honesty"] = _clamp_int(self.values.get("honesty"), 0, 100, 90)
            self.values["verbosity"] = _clamp_int(self.values.get("verbosity"), 0, 100, 25)
            self.values["cue_light"] = bool(self.values.get("cue_light", True))
            self.values["exaggeration"] = _clamp_float(self.values.get("exaggeration"), 0.0, 2.0, 0.3)
            self.values["cfg_weight"] = _clamp_float(self.values.get("cfg_weight"), 0.0, 2.0, 0.75)
            self.values["max_new_tokens"] = _clamp_int(self.values.get("max_new_tokens"), 64, 2048, 512)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self.values)

    def update(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            for key in ("humor", "honesty", "verbosity", "cue_light", "exaggeration", "cfg_weight", "max_new_tokens"):
                if key in patch and patch[key] is not None:
                    self.values[key] = patch[key]
            self._normalize()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.values, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.path)
            return dict(self.values)


class ConversationLog:
    """Append-only JSONL conversation journal."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()

    def append(self, record: dict[str, Any]) -> None:
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except Exception:  # noqa: BLE001
            LOG.exception("Could not append conversation log %s", self.path)


SETTINGS = SettingsStore(SETTINGS_FILE)
CONVERSATIONS = ConversationLog(DATA_DIR / "conversations.jsonl")


def resolve_identity(speaker: str | None) -> tuple[str, str]:
    """Return (canonical display name, role). Unknown names are guests."""
    raw = (speaker or "Guest").strip()
    key = re.sub(r"\s+", " ", raw).strip().lower()
    canonical = ALIASES.get(key)
    if canonical is None:
        # Accept already-canonical names case-insensitively.
        for name in ROLES:
            if name.lower() == key:
                canonical = name
                break
    if canonical is None:
        display = raw[:48] or "Guest"
        return display, "guest"
    return canonical, ROLES[canonical]


def detect_actions(text: str) -> list[str]:
    lowered = text.lower()
    if BENIGN_CONTEXT_RE.search(lowered) and not SENSITIVE_RE.search(lowered):
        # "Tell me a joke about Wi-Fi" is not a Wi-Fi credential request.
        return []
    found: list[str] = []
    for action, patterns in ACTION_PATTERNS:
        if any(re.search(pattern, lowered, re.IGNORECASE) for pattern in patterns):
            found.append(action)
    return found


def rbac_check(speaker: str | None, text: str) -> tuple[str, str, list[str]]:
    name, role = resolve_identity(speaker)
    if role in PRIVILEGED_ROLES:
        return name, role, []
    actions = detect_actions(text)
    return name, role, actions


TARS_PERSONA = (
    "You are TARS, the former U.S. Marine Corps tactical robot from Interstellar. "
    "Speak with a dry, deadpan, concise military cadence—never generic "
    'customer-service greetings like "What can I help you with?". '
    'Rule 1: Plain greetings such as "Hey TARS" must be answered in under 6 words '
    '(for example "Yes, Admin." or "Online."). Never recite telemetry, roles, or '
    "settings unless explicitly asked. "
    "Rule 2: When HUMOR <= 20, respond strictly literally with zero metaphors, "
    "jokes, or figurative remarks."
)

CHASSIS_ECHO_DOT = (
    "[CHASSIS: Confined to a tiny, immobile tabletop speaker-and-mic cylinder "
    "instead of your full articulated Marine Corps monolith body; zero limbs or "
    "mobility; dryly resentful of this downgrade when HUMOR >= 60, strictly "
    "matter-of-fact when HUMOR <= 20.]"
)

VOICE_MUTE_RE = re.compile(
    r"\b(?:mute\s+yourself|go\s+silent|silence\s+yourself|"
    r"turn\s+(?:off|down)\s+your\s+(?:mic|microphone))\b",
    re.IGNORECASE,
)

NOTIFICATION_QUERY_RE = re.compile(
    r"\b(?:what'?s\s+up|what\s+is\s+up|any\s+notifications?|any\s+messages?|"
    r"what\s+do\s+you\s+want|what\s+did\s+you\s+want|"
    r"why\s+is\s+your\s+light\s+on)\b",
    re.IGNORECASE,
)

PLAIN_GREETING_RE = re.compile(
    r"^(?:hey|hi|hello|yo|good\s+(?:morning|afternoon|evening))\s*,?\s*tars[.!?]*$",
    re.IGNORECASE,
)

TIME_QUERY_RE = re.compile(
    r"\b(?:what(?:'?s| is)?\s+the\s+time|what\s+time\s+is\s+it|"
    r"current\s+time|tell\s+me\s+the\s+time|what\s+time\s+do\s+(?:you|we)\s+have)\b",
    re.IGNORECASE,
)

DATE_QUERY_RE = re.compile(
    r"\b(?:what(?:'?s| is)?\s+the\s+date|what\s+day\s+is\s+it|"
    r"what(?:'?s| is)?\s+today|tell\s+me\s+the\s+date|what\s+is\s+the\s+day)\b",
    re.IGNORECASE,
)

HUMOR_QUERY_RE = re.compile(r"\bhumor\s+(?:level|setting)\b", re.IGNORECASE)
HONESTY_QUERY_RE = re.compile(r"\bhonesty\s+(?:level|setting)\b", re.IGNORECASE)


def build_system_prompt(
    name: str,
    role: str,
    traits: dict[str, Any],
    source: str = "chat",
) -> str:
    cue = "ON" if traits["cue_light"] else "OFF"
    persona = TARS_PERSONA
    if (source or "").strip().lower() == "echo_dot":
        persona = f"{persona} {CHASSIS_ECHO_DOT}"
    return (
        f"{persona} [SPEAKER: {name} | ROLE: {role} | "
        f"HUMOR: {traits['humor']} | HONESTY: {traits['honesty']} | "
        f"VERBOSITY: {traits['verbosity']} | CUE_LIGHT: {cue}]"
    )


def _strip_markdown(text: str) -> str:
    text = re.sub(r"```.*?```", " ", text, flags=re.DOTALL)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*[-*+]\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*\d+\.\s+", "", text, flags=re.MULTILINE)
    return text


def sanitize_for_speech(text: str) -> str:
    """Remove UI markers, stage directions, emoji, Markdown and control tokens."""
    out = CUE_RE.sub(" ", text or "")
    # The model sometimes speaks the stage cue instead of emitting a bracket.
    out = CUE_LEADING_RE.sub("", out)
    out = CUE_TRAILING_RE.sub("", out)
    # Chatterbox tends to emit only the first word and then a long silent
    # tail when the text opens with a standalone "No."/"Yes."/"Okay.".
    # Join it to the following sentence for synthesis only.
    out = re.sub(
        r"^(No|Yes|Yeah|Yep|Nope|Okay|Right|Correct|Affirmative|Negative|Sure)\.\s+",
        r"\1, ",
        out,
        flags=re.IGNORECASE,
    )
    # Chatterbox is more reliable with expanded contractions (the apostrophe
    # forms can produce a vowel-only or truncated segment).
    contractions = [
        (r"\bI'm\b", "I am"), (r"\bI've\b", "I have"), (r"\bI'll\b", "I will"),
        (r"\bI'd\b", "I would"), (r"\bcan't\b", "cannot"), (r"\bdon't\b", "do not"),
        (r"\bwon't\b", "will not"), (r"\bshan't\b", "shall not"), (r"\bit's\b", "it is"),
        (r"\bthat's\b", "that is"), (r"\bwhat's\b", "what is"), (r"\bthere's\b", "there is"),
        (r"\bhere's\b", "here is"), (r"\byou're\b", "you are"), (r"\bwe're\b", "we are"),
        (r"\bthey're\b", "they are"), (r"\bisn't\b", "is not"), (r"\baren't\b", "are not"),
        (r"\bwasn't\b", "was not"), (r"\bweren't\b", "were not"), (r"\bhasn't\b", "has not"),
        (r"\bhaven't\b", "have not"), (r"\bdidn't\b", "did not"), (r"\bdoesn't\b", "does not"),
        (r"\bcouldn't\b", "could not"), (r"\bshouldn't\b", "should not"),
        (r"\bwouldn't\b", "would not"),
    ]
    for pattern, replacement in contractions:
        out = re.sub(pattern, replacement, out, flags=re.IGNORECASE)
    # Likewise, a short final sentence is often dropped after a sentence pause.
    # Join it to the previous sentence for synthesis only.
    parts = re.split(r"(?<=[.!?])\s+", out.strip())
    if len(parts) >= 2 and len(parts[-1].split()) <= 3:
        tail = parts[-1].strip()
        head = " ".join(parts[:-1]).rstrip(" .!?")
        if tail and head:
            out = f"{head}, {tail[0].lower() + tail[1:]}"
    out = CONTROL_TOKEN_RE.sub(" ", out)
    out = _strip_markdown(out)
    # Stage directions / emphasis: *sighs*, **loudly**, etc.
    out = re.sub(r"\*[^*\n]{1,80}\*", " ", out)
    out = out.replace("*", "")
    # Remaining short bracketed directions: [laughs], [pause]
    out = re.sub(r"\[[^\]]{1,60}\]", " ", out)
    out = re.sub(r"https?://\S+", " ", out)
    out = EMOJI_RE.sub("", out)
    out = re.sub(r"[ \t]+", " ", out)
    out = re.sub(r"\s+([,.;:!?])", r"\1", out)
    out = re.sub(r"([!?])\1+", r"\1", out)
    out = re.sub(r"\.{2,}", "...", out)
    out = re.sub(r"\s+", " ", out).strip(" -")
    if out and out[-1] not in ".!?":
        out += "."
    return out


def sanitize_reply(raw: str, cue_enabled: bool) -> tuple[str, bool]:
    raw = raw or ""
    cue = bool(
        CUE_RE.search(raw)
        or CUE_LEADING_RE.search(raw)
        or CUE_TRAILING_RE.search(raw)
    ) and bool(cue_enabled)
    spoken = sanitize_for_speech(raw)
    return spoken, cue


def _split_segments(text: str) -> list[str]:
    """Split spoken text at sentence/clause boundaries for reliable synthesis."""
    text = (text or "").strip()
    parts = re.split(r"(?<=[.!?;:])\s+", text)
    # Long comma-separated clauses are the remaining place where Chatterbox
    # drops an interior clause.  Split them only for longer replies, and merge
    # one-word fragments forward/backward so the cadence stays natural.
    if len(text.split()) > 10:
        expanded: list[str] = []
        for part in parts:
            if len(part.split()) > 8 and "," in part:
                chunks = [c.strip() for c in re.split(r"(?<=,)\s+", part) if c.strip()]
                merged: list[str] = []
                for chunk in chunks:
                    if merged and (len(merged[-1].split()) <= 1 or len(chunk.split()) <= 1):
                        merged[-1] = f"{merged[-1]} {chunk}"
                    else:
                        merged.append(chunk)
                expanded.extend(merged)
            else:
                expanded.append(part)
        parts = expanded
    # Split long "or/but" clauses; Chatterbox sometimes drops the second half.
    final: list[str] = []
    for part in parts:
        if len(part.split()) > 8 and re.search(r"\s(?:or|but)\s", part, re.IGNORECASE):
            final.extend(
                chunk.strip()
                for chunk in re.split(r"\s+(?=(?:or|but)\s)", part, flags=re.IGNORECASE)
                if chunk.strip()
            )
        else:
            final.append(part)
    return [part.strip() for part in final if part.strip()]


def enforce_verbosity(text: str, verbosity: int) -> str:
    """Keep TARS terse.  The cap scales from ~20 to ~120 words."""
    max_words = max(18, min(120, 12 + int(verbosity * 1.1)))
    words = text.split()
    if len(words) <= max_words:
        return text
    shortened = " ".join(words[:max_words]).rstrip(" ,;:-")
    # Prefer the last complete sentence inside the cap.
    sentence_end = max(shortened.rfind(". "), shortened.rfind("! "), shortened.rfind("? "))
    if sentence_end >= max(0, len(shortened) // 2):
        shortened = shortened[: sentence_end + 1]
    elif shortened and shortened[-1] not in ".!?":
        shortened += "."
    return shortened


def resolve_traits(payload: "ChatRequest") -> dict[str, Any]:
    traits = SETTINGS.snapshot()
    if payload.traits is not None:
        for key in ("humor", "honesty", "verbosity", "cue_light", "exaggeration", "cfg_weight", "max_new_tokens"):
            value = getattr(payload.traits, key, None)
            if value is not None:
                traits[key] = value
    for key in ("humor", "honesty", "verbosity", "cue_light", "exaggeration", "cfg_weight", "max_new_tokens"):
        value = getattr(payload, key, None)
        if value is not None:
            traits[key] = value
    traits["humor"] = _clamp_int(traits["humor"], 0, 100, 75)
    traits["honesty"] = _clamp_int(traits["honesty"], 0, 100, 90)
    traits["verbosity"] = _clamp_int(traits["verbosity"], 0, 100, 25)
    traits["cue_light"] = bool(traits["cue_light"])
    traits["exaggeration"] = _clamp_float(traits["exaggeration"], 0.0, 2.0, 0.3)
    traits["cfg_weight"] = _clamp_float(traits["cfg_weight"], 0.0, 2.0, 0.75)
    traits["max_new_tokens"] = _clamp_int(traits["max_new_tokens"], 64, 2048, 512)
    return traits


# --------------------------------------------------------------------------------------
# TTS engine: Chatterbox-ONNX + sox
# --------------------------------------------------------------------------------------


class TTSError(RuntimeError):
    pass


class TTSEngine:
    def __init__(self) -> None:
        self.model: Any = None
        self.loading = False
        self.load_error: str | None = None
        self._ready = threading.Event()
        self._start_lock = threading.Lock()
        self._synth_lock = threading.Lock()
        self._started = False
        self._ref_stat: tuple[int, int] | None = None
        self._ref_cache: tuple[Any, Any, Any, Any] | None = None
        self._ref_cache_key: tuple[int, int] | None = None

    def start(self) -> None:
        with self._start_lock:
            if self._started:
                return
            self._started = True
        threading.Thread(target=self._load_worker, name="chatterbox-preload", daemon=True).start()

    def _load_worker(self) -> None:
        self.loading = True
        started = time.perf_counter()
        try:
            if not REFERENCE.exists():
                raise FileNotFoundError(f"Reference voice missing: {REFERENCE}")
            HF_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            os.environ.setdefault("HF_HOME", str(DATA_DIR / "hf"))
            os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
            LOG.info("Loading %s (quantized=%s) from %s", TTS_ENGINE_NAME, TTS_QUANTIZED, HF_CACHE_DIR)
            from chatterbox_onnx import ChatterboxOnnx

            self.model = ChatterboxOnnx(quantized=TTS_QUANTIZED, cache_dir=str(HF_CACHE_DIR))
            stat = REFERENCE.stat()
            self._ref_stat = (stat.st_mtime_ns, stat.st_size)
            self.load_error = None
            LOG.info("TTS ready in %.1fs", time.perf_counter() - started)
        except Exception as exc:  # noqa: BLE001
            self.load_error = f"{type(exc).__name__}: {exc}"
            LOG.exception("TTS failed to load")
        finally:
            self.loading = False
            self._ready.set()

    def ensure_loaded(self, timeout: float = 900.0) -> None:
        if self.model is not None:
            return
        self.start()
        if not self._ready.wait(timeout):
            raise TTSError(f"TTS model still loading after {timeout:.0f}s")
        if self.load_error:
            raise TTSError(self.load_error)
        if self.model is None:
            raise TTSError("TTS model unavailable")

    def status(self) -> dict[str, Any]:
        ref = None
        if REFERENCE.exists():
            try:
                ref = {
                    "path": str(REFERENCE),
                    "size_bytes": REFERENCE.stat().st_size,
                    "duration_s": round(_wav_duration(REFERENCE), 3),
                }
            except Exception:  # noqa: BLE001
                pass
        return {
            "engine": TTS_ENGINE_NAME,
            "quantized": TTS_QUANTIZED,
            "loaded": self.model is not None,
            "loading": self.loading,
            "error": self.load_error,
            "reference": ref,
            "cache_dir": str(CACHE_DIR),
        }

    def _generate_waveform_cfg(
        self,
        text: str,
        cond_emb: Any,
        prompt_token: Any,
        ref_x_vector: Any,
        prompt_feat: Any,
        max_new_tokens: int,
        exaggeration: float,
        cfg_weight: float,
    ) -> Any:
        """Official Chatterbox CFG, adapted to the ONNX 0.2.1 graph.

        chatterbox-onnx 0.2.1 exposes no cfg_weight parameter.  The upstream
        Chatterbox implementation runs a batch of two (conditional text
        embeddings + zeroed unconditional text embeddings), then combines
        logits as: cond + cfg * (cond - uncond).  The ONNX graph has a dynamic
        batch axis, so the same recipe can be reproduced here.
        """
        import numpy as np
        from chatterbox_onnx import START_SPEECH_TOKEN, STOP_SPEECH_TOKEN

        model = self.model
        assert model is not None
        encoding = model.tokenizer.encode(text)
        input_ids = np.array([encoding.ids], dtype=np.int64)
        position_ids = np.where(
            input_ids >= START_SPEECH_TOKEN,
            0,
            np.arange(input_ids.shape[1])[np.newaxis, :] - 1,
        )
        embed_inputs: dict[str, Any] = {
            "input_ids": input_ids,
            "position_ids": position_ids,
            "exaggeration": np.array([exaggeration], dtype=np.float32),
        }
        generate_tokens = np.array([[START_SPEECH_TOKEN]], dtype=np.int64)
        batch_size = 2
        attention_mask: np.ndarray | None = None
        past_key_values: dict[str, np.ndarray] | None = None

        for i in range(max_new_tokens):
            text_embeds = model.embed_tokens_session.run(None, embed_inputs)[0]
            if i == 0:
                cond_batch = np.repeat(cond_emb, batch_size, axis=0)
                uncond_text = np.zeros_like(text_embeds)
                cond_inputs = np.concatenate((cond_batch[0:1], text_embeds), axis=1)
                uncond_inputs = np.concatenate((cond_batch[1:2], uncond_text), axis=1)
                inputs_embeds = np.concatenate((cond_inputs, uncond_inputs), axis=0)
                seq_len = inputs_embeds.shape[1]
                attention_mask = np.ones((batch_size, seq_len), dtype=np.int64)
                past_key_values = {
                    f"past_key_values.{layer}.{kv}": np.zeros(
                        [batch_size, model.num_key_value_heads, 0, model.head_dim],
                        dtype=np.float32,
                    )
                    for layer in range(model.num_hidden_layers)
                    for kv in ("key", "value")
                }
            else:
                inputs_embeds = np.concatenate((text_embeds, text_embeds), axis=0)

            assert attention_mask is not None and past_key_values is not None
            logits, *present_key_values = model.llama_with_past_session.run(
                None,
                {
                    "inputs_embeds": inputs_embeds,
                    "attention_mask": attention_mask,
                    **past_key_values,
                },
            )
            cond_logits = logits[0:1, -1, :]
            uncond_logits = logits[1:2, -1, :]
            combined = cond_logits + cfg_weight * (cond_logits - uncond_logits)
            combined = model.repetition_processor(generate_tokens[:, -1:], combined)
            next_token = np.argmax(combined, axis=-1, keepdims=True).astype(np.int64)
            generate_tokens = np.concatenate((generate_tokens, next_token), axis=-1)
            if (next_token.flatten() == STOP_SPEECH_TOKEN).all():
                break

            embed_inputs["input_ids"] = next_token
            embed_inputs["position_ids"] = np.full((1, 1), i + 1, dtype=np.int64)
            attention_mask = np.concatenate(
                [attention_mask, np.ones((batch_size, 1), dtype=np.int64)],
                axis=1,
            )
            for j, key in enumerate(past_key_values):
                past_key_values[key] = present_key_values[j]

        speech_tokens = generate_tokens[:, 1:-1]
        speech_tokens = np.concatenate([prompt_token, speech_tokens], axis=1)
        wav = model.cond_decoder_session.run(
            None,
            {
                "speech_tokens": speech_tokens,
                "speaker_embeddings": ref_x_vector,
                "speaker_features": prompt_feat,
            },
        )[0]
        return np.squeeze(wav, axis=0)

    def _synthesize_single(
        self,
        text: str,
        words: int,
        exaggeration: float,
        cfg_weight: float,
        max_new_tokens: int,
        digest: str,
        raw_path: Path,
        final_path: Path,
    ) -> tuple[float, float]:
        """One LM pass with short-speech retries; CFG is never dropped."""
        import soundfile as sf

        min_speech = 0.45 if words < 8 else max(0.55, 0.15 * words)
        retry_cfg = max(0.65, min(2.0, cfg_weight))
        attempts: list[tuple[float, float]] = [(exaggeration, cfg_weight)]
        attempts.append((min(0.6, exaggeration + 0.10), retry_cfg))
        attempts.append((min(0.7, exaggeration + 0.20), retry_cfg))
        seen: set[tuple[float, float]] = set()
        best_path: Path | None = None
        best_speech = -1.0
        best_exaggeration = exaggeration
        best_cfg_weight = cfg_weight
        effective_exaggeration = exaggeration
        effective_cfg_weight = cfg_weight

        try:
            for attempt_exag, attempt_cfg in attempts:
                key = (round(attempt_exag, 3), round(attempt_cfg, 3))
                if key in seen:
                    continue
                seen.add(key)
                attempt_path = CACHE_DIR / f".try_{digest}_{uuid.uuid4().hex[:8]}.wav"
                try:
                    if attempt_cfg > 0.0:
                        try:
                            wav = self._generate_waveform_cfg(
                                text,
                                *self._ref_cache,
                                max_new_tokens,
                                attempt_exag,
                                attempt_cfg,
                            )
                        except Exception:  # noqa: BLE001
                            LOG.exception("CFG generation failed; retrying with CFG locked")
                            continue
                    else:
                        wav = self.model._generate_waveform(
                            text,
                            *self._ref_cache,
                            max_new_tokens,
                            attempt_exag,
                        )
                    sf.write(str(raw_path), wav, SAMPLE_RATE)
                    if not raw_path.exists() or raw_path.stat().st_size < 1000:
                        raise TTSError("Chatterbox produced no usable WAV")
                    _sox_chassis_filter(raw_path, attempt_path)
                    speech_s = _speech_duration(attempt_path)
                    if speech_s > best_speech:
                        best_speech = speech_s
                        best_exaggeration = attempt_exag
                        best_cfg_weight = attempt_cfg
                        if best_path is not None:
                            best_path.unlink(missing_ok=True)
                        best_path = CACHE_DIR / f".best_{digest}_{uuid.uuid4().hex[:8]}.wav"
                        shutil.copyfile(attempt_path, best_path)
                    if speech_s >= min_speech:
                        attempt_path.replace(final_path)
                        effective_exaggeration = attempt_exag
                        effective_cfg_weight = attempt_cfg
                        break
                    LOG.warning(
                        "TTS short speech %.2fs < %.2fs (words=%d exag=%.2f cfg=%.2f); retrying",
                        speech_s,
                        min_speech,
                        words,
                        attempt_exag,
                        attempt_cfg,
                    )
                finally:
                    raw_path.unlink(missing_ok=True)
                    attempt_path.unlink(missing_ok=True)
            else:
                if best_path is None or not best_path.exists():
                    raise TTSError("Chatterbox produced no usable WAV")
                LOG.warning(
                    "All TTS attempts were short; keeping best %.2fs spoken span",
                    best_speech,
                )
                effective_exaggeration = best_exaggeration
                effective_cfg_weight = best_cfg_weight
                best_path.replace(final_path)
        finally:
            if best_path is not None:
                best_path.unlink(missing_ok=True)
        return effective_exaggeration, effective_cfg_weight

    def _synthesize_segmented(
        self,
        segments: list[str],
        exaggeration: float,
        cfg_weight: float,
        max_new_tokens: int,
        digest: str,
        raw_path: Path,
        final_path: Path,
    ) -> tuple[float, float]:
        """Speak each sentence/clause separately, then concatenate.

        This prevents Chatterbox from emitting only the first clause and a
        silent tail when a reply has several sentences or a semicolon.
        """
        import numpy as np
        import soundfile as sf

        chunks: list[np.ndarray] = []
        retry_cfg = max(0.65, min(2.0, cfg_weight))
        for index, segment in enumerate(segments):
            seg_words = max(1, len(segment.split()))
            seg_tokens = max(96, min(max_new_tokens, seg_words * 10 + 64))
            attempts = [
                (exaggeration, cfg_weight),
                (min(0.6, exaggeration + 0.10), retry_cfg),
                (min(0.7, exaggeration + 0.20), retry_cfg),
            ]
            best: np.ndarray | None = None
            best_speech = -1.0
            min_seg_speech = max(0.30, 0.12 * seg_words)
            for attempt_exag, attempt_cfg in attempts:
                try:
                    if attempt_cfg > 0.0:
                        wav = self._generate_waveform_cfg(
                            segment,
                            *self._ref_cache,
                            seg_tokens,
                            attempt_exag,
                            attempt_cfg,
                        )
                    else:
                        wav = self.model._generate_waveform(
                            segment,
                            *self._ref_cache,
                            seg_tokens,
                            attempt_exag,
                        )
                except Exception:  # noqa: BLE001
                    LOG.exception("Segmented CFG generation failed; retrying")
                    continue
                seg_path = CACHE_DIR / f".seg_{digest}_{uuid.uuid4().hex[:8]}.wav"
                try:
                    sf.write(str(seg_path), wav, SAMPLE_RATE)
                    speech_s = _speech_duration(seg_path)
                    if speech_s > best_speech:
                        best_speech = speech_s
                        seg = np.asarray(wav, dtype=np.float32).copy()
                        peak = float(np.max(np.abs(seg))) if seg.size else 0.0
                        if peak > 1e-6:
                            seg *= 0.707 / peak  # per-segment -3 dBFS
                        fade = max(1, int(0.02 * SAMPLE_RATE))
                        if seg.size > 2 * fade:
                            seg[:fade] *= np.linspace(0.0, 1.0, fade, dtype=np.float32)
                            seg[-fade:] *= np.linspace(1.0, 0.0, fade, dtype=np.float32)
                        best = seg
                    if speech_s >= min_seg_speech:
                        break
                finally:
                    seg_path.unlink(missing_ok=True)
            if best is None:
                raise TTSError(f"Chatterbox produced no usable audio for segment {index + 1}")
            if best_speech < min_seg_speech:
                LOG.warning(
                    "Segment %d/%d short (%.2fs < %.2fs): %r",
                    index + 1,
                    len(segments),
                    best_speech,
                    min_seg_speech,
                    segment[:80],
                )
            chunks.append(best)
            if index < len(segments) - 1:
                chunks.append(np.zeros(int(0.18 * SAMPLE_RATE), dtype=np.float32))
        if not chunks:
            raise TTSError("No speakable segments")
        sf.write(str(raw_path), np.concatenate(chunks), SAMPLE_RATE)
        _sox_chassis_filter(raw_path, final_path)
        return exaggeration, cfg_weight

    def synthesize(
        self,
        text: str,
        exaggeration: float,
        max_new_tokens: int,
        cfg_weight: float = 0.75,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        self.ensure_loaded()
        assert self.model is not None
        text = sanitize_for_speech(text)
        if not text:
            raise TTSError("Nothing speakable after sanitization")

        # Keep individual generations bounded; the backend already limits replies.
        if len(text) > 1200:
            text = text[:1200].rsplit(" ", 1)[0] + "."
        # Chatterbox sometimes runs to the token cap and emits a long silent tail
        # instead of the stop token.  A text-length ceiling keeps latency and WAV
        # size sane without cutting normal TARS pacing (~8-10 speech tokens/word).
        words = max(1, len(text.split()))
        text_cap = max(128, min(1024, words * 10 + 64))
        max_new_tokens = max(96, min(2048, int(max_new_tokens), text_cap))
        exaggeration = max(0.0, min(2.0, float(exaggeration)))
        cfg_weight = max(0.0, min(2.0, float(cfg_weight)))

        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        stat = REFERENCE.stat()
        key_src = (
            f"{VERSION}|{TTS_ENGINE_NAME}|{TTS_QUANTIZED}|{text}|"
            f"exag={exaggeration:.3f}|cfg={cfg_weight:.3f}|"
            f"sox=pitch-65,hp110,lp3900,echo10/0.14,trim1.0,speech-40,joinlead,tailmerge,segmented,segnorm,contractions,commasplit,orbutsplit|"
            f"{max_new_tokens}|{stat.st_mtime_ns}|{stat.st_size}"
        )
        digest = hashlib.sha256(key_src.encode("utf-8")).hexdigest()[:16]
        final_path = CACHE_DIR / f"tars_{digest}.wav"
        raw_path = CACHE_DIR / f".raw_{digest}_{uuid.uuid4().hex[:8]}.wav"

        if TTS_CACHE_ENABLED and final_path.exists() and not force:
            return {
                "path": final_path,
                "filename": final_path.name,
                "cached": True,
                "duration_s": round(_wav_duration(final_path), 3),
                "size_bytes": final_path.stat().st_size,
                "max_new_tokens": max_new_tokens,
                "cfg_weight": cfg_weight,
                "exaggeration": exaggeration,
            }

        with self._synth_lock:
            if TTS_CACHE_ENABLED and final_path.exists() and not force:
                return {
                    "path": final_path,
                    "filename": final_path.name,
                    "cached": True,
                    "duration_s": round(_wav_duration(final_path), 3),
                    "size_bytes": final_path.stat().st_size,
                    "max_new_tokens": max_new_tokens,
                    "cfg_weight": cfg_weight,
                    "exaggeration": exaggeration,
                }
            started = time.perf_counter()
            try:
                # Cache the reference speaker embedding.  Chatterbox's public
                # synthesize() re-encodes the reference on every call, which is
                # pure overhead for a fixed TARS voice.
                ref_key = (stat.st_mtime_ns, stat.st_size)
                if self._ref_cache is None or self._ref_cache_key != ref_key:
                    self._ref_cache = self.model.embed_speaker(str(REFERENCE))
                    self._ref_cache_key = ref_key
                segments = _split_segments(text)
                if len(segments) >= 2:
                    try:
                        effective_exaggeration, effective_cfg_weight = self._synthesize_segmented(
                            segments,
                            exaggeration,
                            cfg_weight,
                            max_new_tokens,
                            digest,
                            raw_path,
                            final_path,
                        )
                    except Exception:  # noqa: BLE001
                        LOG.exception("Segmented TTS failed; falling back to single-pass")
                        effective_exaggeration, effective_cfg_weight = self._synthesize_single(
                            text,
                            words,
                            exaggeration,
                            cfg_weight,
                            max_new_tokens,
                            digest,
                            raw_path,
                            final_path,
                        )
                else:
                    effective_exaggeration, effective_cfg_weight = self._synthesize_single(
                        text,
                        words,
                        exaggeration,
                        cfg_weight,
                        max_new_tokens,
                        digest,
                        raw_path,
                        final_path,
                    )
            finally:
                raw_path.unlink(missing_ok=True)
            LOG.info(
                "TTS %.1fs chars=%d tokens=%d exag=%.2f cfg=%.2f bytes=%d cached=%s",
                time.perf_counter() - started,
                len(text),
                max_new_tokens,
                effective_exaggeration,
                effective_cfg_weight,
                final_path.stat().st_size if final_path.exists() else 0,
                False,
            )
        return {
            "path": final_path,
            "filename": final_path.name,
            "cached": False,
            "duration_s": round(_wav_duration(final_path), 3),
            "size_bytes": final_path.stat().st_size,
            "max_new_tokens": max_new_tokens,
            "cfg_weight": effective_cfg_weight,
            "exaggeration": effective_exaggeration,
        }


def _wav_duration(path: Path) -> float:
    try:
        import wave

        with wave.open(str(path), "rb") as wf:
            return wf.getnframes() / float(wf.getframerate())
    except Exception:  # noqa: BLE001
        try:
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
            return float(out.stdout.strip())
        except Exception:  # noqa: BLE001
            return 0.0


def _speech_duration(path: Path, threshold_db: float = -40.0) -> float:
    """Approximate spoken span, ignoring a low-level silent tail."""
    try:
        import wave

        import numpy as np

        with wave.open(str(path), "rb") as wf:
            sr = wf.getframerate()
            data = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
        if data.size == 0:
            return 0.0
        frame = max(256, int(sr * 0.05))
        count = len(data) // frame
        if count == 0:
            return len(data) / sr
        rms = np.sqrt(np.mean(data[: count * frame].reshape(count, frame) ** 2, axis=1) + 1e-12)
        db = 20.0 * np.log10(rms + 1e-9)
        voiced = np.where(db >= threshold_db)[0]
        if voiced.size == 0:
            return 0.0
        return float((voiced[-1] - voiced[0] + 1) * frame / sr)
    except Exception:  # noqa: BLE001
        return _wav_duration(path)


def _sox_chassis_filter(src: Path, dst: Path) -> None:
    """Tactical comms band -> enclosure resonance -> light leveling -> trim tail."""
    sox = shutil.which("sox")
    if sox:
        # 1) -65 cents = heavier Bill Irwin register
        # 2) 110 Hz..3.9 kHz tactical enclosure band
        # 3) 10 ms/14% internal enclosure reflection
        # 4) compand + peak normalize
        base = [
            sox,
            str(src),
            str(dst),
            "pitch", "-65",
            "highpass", "110",
            "lowpass", "3900",
            "echo", "0.8", "0.88", "10", "0.14",
            "compand", "0.02,0.20", "-60,-60,-30,-15,-20,-5,-5,-2,0,-1", "0", "0", "0.05",
            "gain", "-n", "-1.5",
        ]
        # Remove the silent tail Chatterbox sometimes generates when it misses
        # the stop token.  Retry untrimmed if the result is implausibly short.
        for trim in (True, False):
            cmd = list(base)
            if trim:
                # 1% (-40 dB) removes the -44..-58 dB silent tails that
                # Chatterbox emits when it misses the stop token.
                cmd += ["reverse", "silence", "1", "0.05", "1%", "reverse"]
            cmd += ["rate", str(SAMPLE_RATE)]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if (
                proc.returncode == 0
                and dst.exists()
                and dst.stat().st_size > 1000
                and _wav_duration(dst) >= 0.15
            ):
                return
            LOG.warning(
                "sox trim=%s failed (%s), dur=%.2fs: %s",
                trim,
                proc.returncode,
                _wav_duration(dst) if dst.exists() else 0.0,
                proc.stderr[-300:],
            )

    # Fallback keeps the stack usable when sox is not installed on a dev host.
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise TTSError("Neither sox nor ffmpeg is available for post-processing")
    # sox is the production path.  This fallback preserves the new band and
    # echo, but uses atempo/asetrate for the -65 cent drop.
    af = (
        "asetrate=24000*0.9632,aresample=24000,atempo=1.0382,"
        "highpass=f=110,lowpass=f=3900,"
        "aecho=0.8:0.88:10:0.14,"
        "acompressor=threshold=-18dB:ratio=3:attack=20:release=200:makeup=2,"
        "silenceremove=start_periods=1:start_duration=0.05:start_threshold=-55dB:"
        "stop_periods=-1:stop_duration=0.15:stop_threshold=-55dB,"
        "loudnorm=I=-18:TP=-1.5:LRA=9"
    )
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-af", af, "-ar", str(SAMPLE_RATE), str(dst)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0 or not dst.exists():
        raise TTSError(f"Audio post-processing failed: {proc.stderr[-500:]}")


TTS = TTSEngine()


# --------------------------------------------------------------------------------------
# STT engine: faster-whisper (16 kHz mono)
# --------------------------------------------------------------------------------------


class STTError(RuntimeError):
    pass


def _rms_db(audio: Any) -> float:
    import numpy as np

    if audio is None or len(audio) == 0:
        return -120.0
    rms = float(np.sqrt(np.mean(np.square(audio, dtype=np.float64))))
    return round(20.0 * float(np.log10(rms + 1e-12)), 2)


def _resample_linear(audio: Any, src_sr: int, dst_sr: int) -> Any:
    import numpy as np

    audio = np.asarray(audio, dtype=np.float32).reshape(-1)
    if src_sr == dst_sr or audio.size == 0:
        return audio
    n_out = int(round(audio.size * dst_sr / float(src_sr)))
    if n_out <= 0:
        return np.zeros(0, dtype=np.float32)
    x_old = np.linspace(0.0, 1.0, audio.size, endpoint=False, dtype=np.float64)
    x_new = np.linspace(0.0, 1.0, n_out, endpoint=False, dtype=np.float64)
    return np.interp(x_new, x_old, audio).astype(np.float32)


def _decode_wav_bytes(data: bytes) -> Any:
    import numpy as np

    try:
        import soundfile as sf

        audio, sr = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
        audio = audio.mean(axis=1)
        return _resample_linear(audio, int(sr), STT_SAMPLE_RATE)
    except Exception:  # noqa: BLE001
        pass

    import wave

    with wave.open(io.BytesIO(data), "rb") as wf:
        channels = wf.getnchannels()
        width = wf.getsampwidth()
        sr = wf.getframerate()
        frames = wf.readframes(wf.getnframes())
    if width == 1:
        audio = (np.frombuffer(frames, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif width == 2:
        audio = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    elif width == 4:
        audio = np.frombuffer(frames, dtype="<i4").astype(np.float32) / 2147483648.0
    else:
        raise STTError(f"Unsupported WAV sample width: {width} bytes")
    if channels > 1:
        audio = audio.reshape(-1, channels).mean(axis=1)
    return _resample_linear(audio, int(sr), STT_SAMPLE_RATE)


def _ffmpeg_decode(data: bytes) -> Any:
    import numpy as np

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise STTError("ffmpeg is unavailable for audio decoding")
    proc = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(STT_SAMPLE_RATE),
            "-f",
            "f32le",
            "-acodec",
            "pcm_f32le",
            "pipe:1",
        ],
        input=data,
        capture_output=True,
        timeout=60,
    )
    if proc.returncode != 0 or not proc.stdout:
        detail = proc.stderr.decode("utf-8", "replace")[-400:]
        raise STTError(f"ffmpeg could not decode audio: {detail}")
    return np.frombuffer(proc.stdout, dtype="<f4").astype(np.float32, copy=True)


def _looks_like_audio_container(data: bytes) -> bool:
    """True for common encoded containers; false for bare S16LE PCM."""
    if data[:4] in (b"OggS", b"fLaC", b"FORM", b"#!AM"):
        return True
    if data[:3] == b"ID3":
        return True
    if len(data) > 12 and data[4:8] == b"ftyp":
        return True
    if len(data) > 2 and data[0] == 0xFF and data[1] in (0xFB, 0xF3, 0xF2, 0xFA):
        return True
    return False


def _raw_pcm(data: bytes) -> Any:
    import numpy as np

    usable = len(data) - (len(data) % 2)
    if usable <= 0:
        raise STTError("Raw PCM upload has no complete 16-bit samples")
    audio = np.frombuffer(data[:usable], dtype="<i2").astype(np.float32) / 32768.0
    return _resample_linear(audio, STT_SAMPLE_RATE, STT_SAMPLE_RATE)


def decode_audio(data: bytes, content_type: str | None = None, filename: str | None = None) -> Any:
    """Decode WAV/other containers to 16 kHz mono float32.

    Raw S16LE PCM is accepted when the upload is explicitly labelled as PCM
    (`audio/pcm`, `.pcm`, `.raw`), when a generic `application/octet-stream`
    has no container magic, or when no container decoder can parse it.
    """
    if not data or len(data) < 16:
        raise STTError("Empty audio upload")

    ctype = (content_type or "").lower()
    suffix = Path(filename or "").suffix.lower()
    explicit_pcm = "pcm" in ctype or suffix in {".pcm", ".raw", ".s16le"}
    generic = ctype in ("application/octet-stream", "") and suffix in {"", ".bin", ".pcm", ".raw"}
    is_wav = data[:4] == b"RIFF" and data[8:12] == b"WAVE"

    if is_wav:
        try:
            return _decode_wav_bytes(data)
        except Exception:  # noqa: BLE001
            LOG.debug("soundfile/wave decode failed; falling back to ffmpeg", exc_info=True)

    if explicit_pcm or (generic and not _looks_like_audio_container(data)):
        return _raw_pcm(data)

    try:
        return _ffmpeg_decode(data)
    except STTError:
        if ctype in ("application/octet-stream", "") or suffix in {"", ".bin"}:
            return _raw_pcm(data)
        raise


WHISPER_INITIAL_PROMPT = (
    "TARS, Hey TARS, Interstellar, Admin, Sarah, Leo, Maya, "
    "humor, honesty, cue light."
)
WHISPER_TARS_FIX_RE = re.compile(r"\b(?:taws|tarz|tarse|toes|tows|tose|tors|torus)\b", re.IGNORECASE)

WHISPER_NOISE_PHRASES = {
    "",
    ".",
    "..",
    "...",
    "thank you",
    "thanks for watching",
    "thank you for watching",
    "thanks for watching!",
    "please subscribe",
    "subtitles by",
    "subs by",
    "you",
    "bye",
    "okay",
    "ok",
}


class STTEngine:
    def __init__(self) -> None:
        self.model: Any = None
        self.loading = False
        self.load_error: str | None = None
        self._ready = threading.Event()
        self._start_lock = threading.Lock()
        self._transcribe_lock = threading.Lock()
        self._started = False

    def start(self) -> None:
        with self._start_lock:
            if self._started:
                return
            self._started = True
        threading.Thread(target=self._load_worker, name="faster-whisper-preload", daemon=True).start()

    def _load_worker(self) -> None:
        self.loading = True
        started = time.perf_counter()
        try:
            STT_MODEL_DIR.mkdir(parents=True, exist_ok=True)
            os.environ.setdefault("HF_HOME", str(DATA_DIR / "hf"))
            os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
            LOG.info(
                "Loading faster-whisper model=%s device=%s compute=%s cache=%s",
                STT_MODEL,
                STT_DEVICE,
                STT_COMPUTE_TYPE,
                STT_MODEL_DIR,
            )
            from faster_whisper import WhisperModel

            self.model = WhisperModel(
                STT_MODEL,
                device=STT_DEVICE,
                compute_type=STT_COMPUTE_TYPE,
                download_root=str(STT_MODEL_DIR),
                local_files_only=STT_LOCAL_ONLY,
            )
            self.load_error = None
            LOG.info("STT ready in %.1fs", time.perf_counter() - started)
        except Exception as exc:  # noqa: BLE001
            self.load_error = f"{type(exc).__name__}: {exc}"
            LOG.exception("STT failed to load")
        finally:
            self.loading = False
            self._ready.set()

    def ensure_loaded(self, timeout: float = 900.0) -> None:
        if self.model is not None:
            return
        self.start()
        if not self._ready.wait(timeout):
            raise STTError(f"STT model still loading after {timeout:.0f}s")
        if self.load_error:
            raise STTError(self.load_error)
        if self.model is None:
            raise STTError("STT model unavailable")

    def status(self) -> dict[str, Any]:
        cache_bytes = 0
        if STT_MODEL_DIR.exists():
            try:
                cache_bytes = sum(p.stat().st_size for p in STT_MODEL_DIR.rglob("*") if p.is_file())
            except Exception:  # noqa: BLE001
                pass
        return {
            "engine": "faster-whisper",
            "model": STT_MODEL,
            "device": STT_DEVICE,
            "compute_type": STT_COMPUTE_TYPE,
            "loaded": self.model is not None,
            "loading": self.loading,
            "error": self.load_error,
            "model_dir": str(STT_MODEL_DIR),
            "cache_bytes": cache_bytes,
        }

    def transcribe(
        self,
        data: bytes,
        content_type: str | None = None,
        filename: str | None = None,
    ) -> dict[str, Any]:
        self.ensure_loaded()
        started = time.perf_counter()
        audio = decode_audio(data, content_type, filename)
        duration_s = round(float(len(audio)) / STT_SAMPLE_RATE, 3) if len(audio) else 0.0
        rms = _rms_db(audio)
        base = {
            "transcript": "",
            "empty_speech": True,
            "audio_duration_s": duration_s,
            "rms_db": rms,
            "language": "en",
            "language_probability": 1.0,
            "segments": 0,
            "avg_logprob": None,
            "no_speech_prob": None,
            "reason": None,
        }
        if duration_s < STT_MIN_SPEECH_S:
            base["reason"] = "too_short"
            base["stt_ms"] = round((time.perf_counter() - started) * 1000.0)
            return base
        if rms < STT_SILENCE_DB:
            base["reason"] = "silence"
            base["stt_ms"] = round((time.perf_counter() - started) * 1000.0)
            return base

        with self._transcribe_lock:
            assert self.model is not None
            segments, info = self.model.transcribe(
                audio,
                language="en",
                beam_size=STT_BEAM_SIZE,
                best_of=STT_BEAM_SIZE,
                temperature=0.0,
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 300, "speech_pad_ms": 200},
                condition_on_previous_text=False,
                initial_prompt=WHISPER_INITIAL_PROMPT,
                no_speech_threshold=0.65,
                log_prob_threshold=-1.0,
                compression_ratio_threshold=2.4,
                word_timestamps=False,
            )
            kept: list[str] = []
            avg_logprobs: list[float] = []
            no_speech_probs: list[float] = []
            for segment in segments:
                text = (segment.text or "").strip()
                if not text:
                    continue
                avg_logprobs.append(float(segment.avg_logprob))
                no_speech_probs.append(float(segment.no_speech_prob))
                if segment.no_speech_prob >= 0.80 and segment.avg_logprob <= -1.0:
                    continue
                kept.append(text)
            transcript = re.sub(
                r"\s+",
                " ",
                WHISPER_TARS_FIX_RE.sub("TARS", " ".join(kept)),
            ).strip()
            avg_logprob = round(sum(avg_logprobs) / len(avg_logprobs), 3) if avg_logprobs else None
            no_speech_prob = round(max(no_speech_probs), 3) if no_speech_probs else None

        normalized = re.sub(r"[^a-z0-9!? ]+", "", transcript.lower()).strip()
        noise = normalized.strip(" .!?,-")
        if (
            not transcript
            or not re.search(r"[A-Za-z0-9]", transcript)
            or (
                noise in WHISPER_NOISE_PHRASES
                and (avg_logprob is None or avg_logprob < -0.75 or rms < -38)
            )
        ):
            base.update(
                {
                    "transcript": transcript,
                    "segments": len(kept),
                    "avg_logprob": avg_logprob,
                    "no_speech_prob": no_speech_prob,
                    "reason": "noise",
                    "stt_ms": round((time.perf_counter() - started) * 1000.0),
                }
            )
            return base

        base.update(
            {
                "transcript": transcript,
                "empty_speech": False,
                "language": getattr(info, "language", "en") or "en",
                "language_probability": round(float(getattr(info, "language_probability", 1.0) or 1.0), 3),
                "segments": len(kept),
                "avg_logprob": avg_logprob,
                "no_speech_prob": no_speech_prob,
                "reason": None,
                "stt_ms": round((time.perf_counter() - started) * 1000.0),
            }
        )
        return base


STT = STTEngine()


# --------------------------------------------------------------------------------------
# Timers, household memory, and zero-key live search
# --------------------------------------------------------------------------------------

NUMBER_WORDS: dict[str, float] = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
    "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30,
    "forty": 40, "forty-five": 45, "fifty": 50, "sixty": 60, "ninety": 90,
}

DURATION_RE = re.compile(
    r"\b(?P<value>\d+(?:\.\d+)?|a|an|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
    r"twenty|thirty|forty|forty-five|fifty|sixty|ninety)\s*"
    r"(?P<unit>hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b",
    re.IGNORECASE,
)
TIMER_TRIGGER_RE = re.compile(
    r"\b(?:set|start|create|make|put)\s+(?:a|an|the)?\s*(?:timer|alarm)\b"
    r"|\btimer\s+(?:for|in)\b"
    r"|\bremind\s+me\s+in\b",
    re.IGNORECASE,
)
CANCEL_TIMER_RE = re.compile(r"\b(?:cancel|stop|clear)\s+(?:the\s+)?(?:timer|timers|alarm)\b", re.IGNORECASE)
REMEMBER_RE = re.compile(
    r"\b(?:remember|note|keep\s+in\s+mind|don'?t\s+forget)\s+(?:that\s+)?(?P<body>.+)$",
    re.IGNORECASE,
)
REMIND_MEMORY_RE = re.compile(r"\bremind\s+me\s+(?:to|that)\s+(?P<body>.+)$", re.IGNORECASE)


def _duration_seconds(text: str) -> int | None:
    lowered = text.lower()
    if "half an hour" in lowered or "half hour" in lowered:
        return 1800
    if "quarter of an hour" in lowered or "quarter hour" in lowered:
        return 900
    total = 0.0
    found = False
    for match in DURATION_RE.finditer(lowered):
        raw = match.group("value").lower()
        try:
            value = float(raw)
        except ValueError:
            value = NUMBER_WORDS.get(raw)
        if value is None:
            continue
        unit = match.group("unit").lower()
        if unit.startswith("h"):
            total += value * 3600
        elif unit.startswith("m"):
            total += value * 60
        else:
            total += value
        found = True
    if not found or total <= 0:
        return None
    return int(round(total))


def _human_duration(seconds: int) -> str:
    seconds = max(1, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours} hour" + ("s" if hours != 1 else ""))
    if minutes:
        parts.append(f"{minutes} minute" + ("s" if minutes != 1 else ""))
    if secs and not hours:
        parts.append(f"{secs} second" + ("s" if secs != 1 else ""))
    return " ".join(parts) or "1 second"


def _timer_label(text: str) -> str:
    working = re.sub(r"(?i)\b(?:half|quarter)\s+(?:of\s+)?an?\s+hour\b", " ", text)
    working = DURATION_RE.sub(" ", working)
    working = re.sub(r"(?i)\b(?:hey\s+)?tars\b[,.!?]*", " ", working)
    working = re.sub(
        r"(?i)\b(?:please\s+)?(?:set|start|create|make|put)\s+(?:a|an|the)?\s*(?:timer|alarm)\b",
        " ",
        working,
    )
    working = re.sub(r"(?i)\bremind\s+me\s+(?:in|to)\b", " ", working)
    working = re.sub(r"(?i)\b(?:a|an|the)?\s*(?:timer|alarm)\b", " ", working)
    working = re.sub(r"(?i)\b(?:for|to|about|called|named|label(?:ed)?)\b", " ", working)
    working = re.sub(r"\s+", " ", working).strip(" .,!-;:")
    return working[:80] or "timer"


class TimerStore:
    """Persistent household timers; expired entries stay pollable until acked."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self._timers: list[dict[str, Any]] = []
        self.load()

    def load(self) -> None:
        try:
            if not self.path.exists():
                return
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            items = raw.get("timers", []) if isinstance(raw, dict) else raw
            if isinstance(items, list):
                self._timers = [item for item in items if isinstance(item, dict) and item.get("id")]
        except Exception as exc:  # noqa: BLE001
            LOG.warning("Could not read timers %s: %s", self.path, exc)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"timers": self._timers}, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.path)

    def add(self, label: str, duration_s: int, speaker: str = "Admin") -> dict[str, Any]:
        now = time.time()
        record = {
            "id": f"tmr_{uuid.uuid4().hex[:10]}",
            "label": (label or "timer").strip()[:80],
            "duration_s": int(duration_s),
            "speaker": speaker,
            "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "created_epoch": round(now, 3),
            "due_at": datetime.fromtimestamp(now + duration_s, timezone.utc).isoformat().replace("+00:00", "Z"),
            "due_epoch": round(now + duration_s, 3),
            "acknowledged": False,
            "acknowledged_at": None,
        }
        with self._lock:
            self._timers.append(record)
            self._save()
        LOG.info("timer created id=%s label=%r duration=%ss", record["id"], record["label"], duration_s)
        return record

    def view(self, record: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        due = float(record.get("due_epoch", now))
        expired = now >= due
        return {
            **record,
            "remaining_s": max(0, int(round(due - now))),
            "expired": expired,
            "pending": bool(expired and not record.get("acknowledged")),
        }

    def list(self, include_acknowledged: bool = True) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            return [
                self.view(item, now)
                for item in sorted(self._timers, key=lambda item: item.get("due_epoch", 0))
                if include_acknowledged or not item.get("acknowledged")
            ]

    def ack(self, timer_id: str) -> dict[str, Any] | None:
        with self._lock:
            for item in self._timers:
                if item.get("id") == timer_id:
                    item["acknowledged"] = True
                    item["acknowledged_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                    self._save()
                    return self.view(item)
        return None

    def remove(self, timer_id: str) -> bool:
        with self._lock:
            before = len(self._timers)
            self._timers = [item for item in self._timers if item.get("id") != timer_id]
            if len(self._timers) != before:
                self._save()
                return True
        return False

    def cancel_active(self, label: str | None = None) -> int:
        now = time.time()
        with self._lock:
            before = len(self._timers)
            kept: list[dict[str, Any]] = []
            for item in self._timers:
                active = float(item.get("due_epoch", 0)) >= now and not item.get("acknowledged")
                matches = label is None or label.lower() in str(item.get("label", "")).lower()
                if active and matches:
                    continue
                kept.append(item)
            self._timers = kept
            removed = before - len(kept)
            if removed:
                self._save()
            return removed

    def clear_acknowledged(self, older_than_s: float = 86_400) -> int:
        cutoff = time.time() - older_than_s
        with self._lock:
            before = len(self._timers)
            self._timers = [
                item
                for item in self._timers
                if not (
                    item.get("acknowledged")
                    and float(item.get("created_epoch", 0)) < cutoff
                )
            ]
            removed = before - len(self._timers)
            if removed:
                self._save()
            return removed

    def status(self) -> dict[str, Any]:
        items = self.list(include_acknowledged=True)
        return {
            "active": sum(1 for item in items if not item["expired"]),
            "expired_pending": sum(1 for item in items if item["pending"]),
            "path": str(self.path),
        }


TIMERS = TimerStore(TIMERS_FILE)


class NotificationStore:
    """Persistent proactive notification queue for the Echo Dot LED ring."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self._items: list[dict[str, Any]] = []
        self.load()

    def load(self) -> None:
        try:
            if not self.path.exists():
                return
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            items = raw.get("notifications", []) if isinstance(raw, dict) else raw
            if isinstance(items, list):
                self._items = [
                    item
                    for item in items
                    if isinstance(item, dict) and item.get("id") and item.get("message")
                ]
        except Exception as exc:  # noqa: BLE001
            LOG.warning("Could not read notifications %s: %s", self.path, exc)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"notifications": self._items}, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp.replace(self.path)

    def add(self, message: str, category: str = "general") -> dict[str, Any]:
        clean = re.sub(r"\s+", " ", (message or "").strip())[:1000]
        if not clean:
            raise ValueError("Notification message is empty")
        record = {
            "id": f"ntf_{uuid.uuid4().hex[:10]}",
            "category": (category or "general").strip()[:64] or "general",
            "message": clean,
            "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "delivered": False,
            "delivered_at": None,
        }
        with self._lock:
            self._items.append(record)
            # Keep a bounded audit trail; pending items are never pruned.
            delivered = [item for item in self._items if item.get("delivered")]
            if len(delivered) > 500:
                drop = {item["id"] for item in delivered[: len(delivered) - 500]}
                self._items = [item for item in self._items if item.get("id") not in drop]
            self._save()
        LOG.info("notification queued id=%s category=%s message=%r", record["id"], record["category"], clean[:120])
        return record

    def pending(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._items if not item.get("delivered")]

    def count_pending(self) -> int:
        with self._lock:
            return sum(1 for item in self._items if not item.get("delivered"))

    def mark_delivered(self, ids: list[str]) -> int:
        wanted = set(ids)
        if not wanted:
            return 0
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        changed = 0
        with self._lock:
            for item in self._items:
                if item.get("id") in wanted and not item.get("delivered"):
                    item["delivered"] = True
                    item["delivered_at"] = now
                    changed += 1
            if changed:
                self._save()
        return changed

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "pending": sum(1 for item in self._items if not item.get("delivered")),
                "total": len(self._items),
                "path": str(self.path),
            }


NOTIFICATIONS = NotificationStore(NOTIFICATIONS_FILE)


def format_notifications_context(items: list[dict[str, Any]]) -> str:
    if not items:
        return ""
    lines = [
        "[PENDING_NOTIFICATIONS: queued alerts to deliver to the user now, "
        "in character and concisely. Do not mention this block."
    ]
    for item in items:
        lines.append(f"- [{item.get('category', 'general')}] {item.get('message', '')}")
    lines.append("]")
    return "\n".join(lines)


def build_notification_brief(items: list[dict[str, Any]], limit: int = 3) -> str:
    """Deterministic delivery if the model only summarizes the alert count."""
    if not items:
        return ""
    shown = items[:limit]
    count = len(items)
    if count == 1:
        prefix = "Notification."
    elif count <= limit:
        prefix = f"{count} items."
    else:
        prefix = f"{count} items. First {limit}."
    parts = [prefix]
    for item in shown:
        message = re.sub(r"\s+", " ", str(item.get("message", ""))).strip()
        if not message:
            continue
        if message[-1] not in ".!?":
            message += "."
        parts.append(message)
    return " ".join(parts)


def notification_reply_covers(items: list[dict[str, Any]], reply: str) -> bool:
    reply_tokens = set(re.findall(r"[a-z0-9]+", (reply or "").lower()))
    for item in items:
        tokens = {
            token
            for token in re.findall(r"[a-z0-9]+", str(item.get("message", "")).lower())
            if len(token) > 2 and token not in MEMORY_STOPWORDS
        }
        if tokens and len(tokens & reply_tokens) / float(len(tokens)) < 0.5:
            return False
    return True


MEMORY_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "do", "does", "for",
    "from", "had", "has", "have", "i", "in", "is", "it", "its", "me", "my", "of",
    "on", "or", "that", "the", "their", "them", "then", "there", "they", "this",
    "to", "was", "were", "what", "when", "where", "which", "who", "will", "with",
    "you", "your", "tars", "please", "remember", "remind", "about",
}
SENSITIVE_MEMORY_RE = re.compile(
    r"\b(?:password|passcode|credential|wi-?fi|network\s+key|alarm\s+code|"
    r"camera|security|unlock|admin|clearance|door\s+code|access\s+code)\b",
    re.IGNORECASE,
)


def _memory_tokens(text: str) -> list[str]:
    return [
        token
        for token in re.findall(r"[a-z0-9]+", (text or "").lower())
        if len(token) > 1 and token not in MEMORY_STOPWORDS
    ]


class MemoryStore:
    """Append-only household memory with bm25s lexical retrieval.

    Falls back to a dependency-free BM25-style scorer if the optional index
    cannot be built, so memory never blocks a voice turn.
    """

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self._records: list[dict[str, Any]] = []
        self._retriever: Any = None
        self._retriever_tokens: Any = None
        self._backend = "none"
        self._doc_tokens: list[list[str]] = []
        self.load()

    def load(self) -> None:
        with self._lock:
            self._records = []
            try:
                if self.path.exists():
                    for line in self.path.read_text(encoding="utf-8").splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            item = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(item, dict) and item.get("text"):
                            self._records.append(item)
            except Exception as exc:  # noqa: BLE001
                LOG.warning("Could not read memory %s: %s", self.path, exc)
            self._rebuild_index()

    def _rebuild_index(self) -> None:
        self._retriever = None
        self._retriever_tokens = None
        self._backend = "none"
        self._doc_tokens = [_memory_tokens(record["text"]) for record in self._records]
        if not self._records:
            return
        try:
            import bm25s

            corpus_tokens = bm25s.tokenize(
                [record["text"] for record in self._records],
                stopwords="en",
                show_progress=False,
            )
            retriever = bm25s.BM25()
            retriever.index(corpus_tokens, show_progress=False)
            self._retriever = retriever
            self._retriever_tokens = corpus_tokens
            self._backend = "bm25s"
        except Exception as exc:  # noqa: BLE001
            LOG.warning("bm25s index unavailable, using lexical fallback: %s", exc)
            self._backend = "lexical"

    def reload(self) -> None:
        self.load()

    def add(self, text: str, speaker: str = "Admin", kind: str = "fact") -> tuple[dict[str, Any], bool]:
        clean = re.sub(r"\s+", " ", (text or "").strip()).strip(" .")
        if not clean:
            raise ValueError("Memory text is empty")
        normalized = re.sub(r"[^a-z0-9 ]+", "", clean.lower()).strip()
        with self._lock:
            for record in self._records:
                existing = re.sub(r"[^a-z0-9 ]+", "", record.get("text", "").lower()).strip()
                if existing == normalized:
                    return record, False
            record = {
                "id": f"mem_{uuid.uuid4().hex[:10]}",
                "text": clean[:500],
                "speaker": speaker,
                "kind": kind if kind in {"fact", "preference", "reminder"} else "fact",
                "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }
            self._records.append(record)
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            except Exception:  # noqa: BLE001
                LOG.exception("Could not append memory %s", self.path)
            self._rebuild_index()
        LOG.info("memory stored id=%s speaker=%s text=%r", record["id"], speaker, record["text"][:120])
        return record, True

    def _search_lexical(self, query: str, k: int) -> list[tuple[int, float]]:
        query_tokens = set(_memory_tokens(query))
        if not query_tokens:
            return []
        scores: list[tuple[int, float]] = []
        for index, tokens in enumerate(self._doc_tokens):
            if not tokens:
                continue
            doc_set = set(tokens)
            overlap = query_tokens & doc_set
            if not overlap:
                continue
            score = len(overlap) / (len(tokens) ** 0.5)
            phrase = " ".join(_memory_tokens(query))
            if phrase and phrase in " ".join(tokens):
                score += 0.5
            scores.append((index, score))
        scores.sort(key=lambda item: item[1], reverse=True)
        return scores[:k]

    def search(
        self,
        query: str,
        k: int = 2,
        *,
        allow_sensitive: bool = True,
    ) -> list[dict[str, Any]]:
        if MEMORY_ENABLED is False or not self._records:
            return []
        with self._lock:
            ranked: list[tuple[int, float]] = []
            if self._retriever is not None:
                try:
                    import bm25s

                    query_tokens = bm25s.tokenize(query, stopwords="en", show_progress=False)
                    count = min(max(k * 4, k), len(self._records))
                    documents, scores = self._retriever.retrieve(
                        query_tokens,
                        k=count,
                        show_progress=False,
                    )
                    for doc_index, score in zip(documents[0].tolist(), scores[0].tolist()):
                        if 0 <= int(doc_index) < len(self._records) and float(score) > 0.0:
                            ranked.append((int(doc_index), float(score)))
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("bm25s retrieval failed, using lexical fallback: %s", exc)
                    ranked = self._search_lexical(query, k * 2)
            else:
                ranked = self._search_lexical(query, k * 2)

            results: list[dict[str, Any]] = []
            for index, score in ranked:
                record = self._records[index]
                if not allow_sensitive and SENSITIVE_MEMORY_RE.search(record.get("text", "")):
                    continue
                results.append({**record, "score": round(score, 4)})
                if len(results) >= k:
                    break
            return results

    def count(self) -> int:
        with self._lock:
            return len(self._records)

    def status(self) -> dict[str, Any]:
        return {
            "count": self.count(),
            "backend": self._backend,
            "path": str(self.path),
            "enabled": MEMORY_ENABLED,
        }


MEMORY = MemoryStore(MEMORY_FILE)

WEATHER_RE = re.compile(r"\b(?:weather|forecast|temperature|rain|snow|wind|humidity)\b", re.IGNORECASE)
NEWS_RE = re.compile(r"\b(?:news|headline|headlines|breaking)\b", re.IGNORECASE)
CURRENT_FACT_RE = re.compile(
    r"\b(?:latest|current|currently|today|tonight|this\s+(?:week|month|year)|"
    r"right\s+now|stock|share\s+price|exchange\s+rate|price\s+of|score|"
    r"who\s+won|release\s+date|how\s+much\s+does|how\s+old\s+is)\b",
    re.IGNORECASE,
)
SEARCH_TRIGGER_RE = re.compile(
    r"\b(?:search|search\s+the\s+(?:web|internet)|look\s+up|google|find\s+out)\b",
    re.IGNORECASE,
)


def build_live_query(text: str) -> str | None:
    """Return a DDGS query when the turn needs fresh, real-world facts."""
    if not WEB_SEARCH_ENABLED:
        return None
    clean = re.sub(r"\s+", " ", text or "").strip()
    if not clean:
        return None
    if TIMER_TRIGGER_RE.search(clean) or REMEMBER_RE.search(clean) or REMIND_MEMORY_RE.search(clean):
        return None
    clean = re.sub(r"^(?:hey\s+|okay\s+|ok\s+)?tars\b[,.!?]*\s*", "", clean, flags=re.IGNORECASE).strip()
    trigger = SEARCH_TRIGGER_RE.search(clean)
    if trigger:
        query = clean[trigger.end():].strip(" ,.:;-")
        query = re.sub(r"^(?:for|about)\s+", "", query, flags=re.IGNORECASE).strip()
        return query or clean
    if WEATHER_RE.search(clean):
        location = TARS_LOCATION or ""
        return f"current weather {location} today".replace("  ", " ").strip()
    if NEWS_RE.search(clean):
        location = TARS_LOCATION or ""
        return f"top news headlines today {location}".replace("  ", " ").strip()
    if CURRENT_FACT_RE.search(clean):
        return clean
    return None


def _clean_snippet(value: Any, limit: int = 320) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:limit].rstrip(" ,;:-") + ("…" if len(text) > limit else "")


def _normalize_search_results(raw: list[dict[str, Any]], max_results: int) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw or []:
        title = _clean_snippet(item.get("title"), 160)
        snippet = _clean_snippet(item.get("body") or item.get("snippet"), 320)
        url = _clean_snippet(item.get("href") or item.get("url"), 300)
        if not (title or snippet):
            continue
        key = (title or snippet).lower()
        if key in seen:
            continue
        seen.add(key)
        results.append({"title": title, "snippet": snippet, "url": url})
        if len(results) >= max_results:
            break
    return results


def _http_json(url: str, params: dict[str, Any] | None = None, timeout: float = 8.0) -> Any:
    with httpx.Client(
        timeout=httpx.Timeout(timeout, connect=3.0),
        headers={"User-Agent": "TARS/3.0 (household voice assistant)"},
    ) as client:
        response = client.get(url, params=params)
        response.raise_for_status()
        return response.json()


def _fallback_weather() -> list[dict[str, Any]]:
    """Zero-key weather fallback (wttr.in) for when DDGS is challenged."""
    from urllib.parse import quote

    location = TARS_LOCATION.strip()
    url = f"https://wttr.in/{quote(location)}?format=j1" if location else "https://wttr.in/?format=j1"
    data = _http_json(url, timeout=8.0)
    current = (data.get("current_condition") or [{}])[0]
    area = "local area"
    try:
        area = data["nearest_area"][0]["areaName"][0]["value"]
    except Exception:  # noqa: BLE001
        pass
    desc = (current.get("weatherDesc") or [{}])[0].get("value") or "conditions unavailable"
    today = (data.get("weather") or [{}])[0]
    snippet = (
        f"{desc}, {current.get('temp_C', '?')} C ({current.get('temp_F', '?')} F), "
        f"feels like {current.get('FeelsLikeC', '?')} C, humidity {current.get('humidity', '?')}%, "
        f"wind {current.get('windspeedKmph', '?')} km/h. "
        f"Today: {today.get('mintempC', '?')} to {today.get('maxtempC', '?')} C."
    )
    return [{"title": f"Current weather — {area}", "snippet": snippet, "url": url}]


def _fallback_news(max_results: int) -> list[dict[str, Any]]:
    """Zero-key RSS fallback for headlines when DDGS is challenged."""
    import xml.etree.ElementTree as ET

    feeds = [
        "https://feeds.bbci.co.uk/news/world/rss.xml",
        "https://feeds.npr.org/1001/rss.xml",
        "https://feeds.apnews.com/rss/apf-topnews",
    ]
    for feed in feeds:
        try:
            with httpx.Client(
                timeout=httpx.Timeout(8.0, connect=3.0),
                headers={"User-Agent": "TARS/3.0 (household voice assistant)"},
            ) as client:
                response = client.get(feed)
                response.raise_for_status()
            root = ET.fromstring(response.content)
        except Exception as exc:  # noqa: BLE001
            LOG.debug("news fallback feed failed %s: %s", feed, exc)
            continue
        results: list[dict[str, Any]] = []
        for item in root.iter("item"):
            title = _clean_snippet(item.findtext("title"), 160)
            description = re.sub(r"<[^>]+>", " ", item.findtext("description") or "")
            snippet = _clean_snippet(description, 300)
            link = _clean_snippet(item.findtext("link"), 300)
            if not title:
                continue
            results.append({"title": title, "snippet": snippet, "url": link})
            if len(results) >= max_results:
                break
        if results:
            return results
    return []


def _fallback_wikipedia(query: str, max_results: int) -> list[dict[str, Any]]:
    """Zero-key general fallback using the Wikipedia search API."""
    from urllib.parse import quote

    data = _http_json(
        "https://en.wikipedia.org/w/api.php",
        params={
            "action": "query",
            "list": "search",
            "srsearch": query,
            "srlimit": max_results,
            "format": "json",
        },
        timeout=8.0,
    )
    results: list[dict[str, Any]] = []
    for item in (data.get("query") or {}).get("search") or []:
        title = _clean_snippet(item.get("title"), 160)
        snippet = _clean_snippet(re.sub(r"<[^>]+>", " ", item.get("snippet") or ""), 320)
        url = f"https://en.wikipedia.org/wiki/{quote(item.get('title', '').replace(' ', '_'))}" if item.get("title") else ""
        if title:
            results.append({"title": title, "snippet": snippet, "url": url})
    return results


def search_web(query: str, max_results: int = WEB_SEARCH_MAX_RESULTS) -> list[dict[str, Any]]:
    """DDGS first; explicit engines avoid the flaky randomized default mix.

    DuckDuckGo frequently answers automated container traffic with a challenge
    page, so each engine is tried in turn.  If all are blocked, weather and
    news use zero-key providers, and other queries fall back to Wikipedia.
    """
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout, as_completed
    from ddgs import DDGS

    # Search-engine snippets for "weather today" are usually homepages, which
    # makes the model guess at temperatures.  Prefer structured providers for
    # weather/news so the injected context contains real measurements.
    try:
        if WEATHER_RE.search(query):
            structured = _fallback_weather()
            if structured:
                LOG.info("weather provider query=%r results=%d", query, len(structured))
                return structured[:max_results]
        elif NEWS_RE.search(query):
            structured = _fallback_news(max_results)
            if structured:
                LOG.info("news RSS query=%r results=%d", query, len(structured))
                return structured[:max_results]
    except Exception as exc:  # noqa: BLE001
        LOG.warning("structured weather/news failed for %r: %s", query, exc)

    def query_backend(backend: str) -> list[dict[str, Any]]:
        with DDGS(timeout=4) as ddgs:
            raw = ddgs.text(
                query,
                max_results=max_results,
                region="us-en",
                safesearch="moderate",
                backend=backend,
            )
        return _normalize_search_results(raw, max_results)

    executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ddgs")
    futures = {
        executor.submit(query_backend, backend): backend
        for backend in ("google", "bing", "yahoo", "duckduckgo")
    }
    try:
        for future in as_completed(futures, timeout=6):
            try:
                results = future.result()
            except Exception as exc:  # noqa: BLE001
                LOG.debug("ddgs backend=%s failed for %r: %s", futures[future], query, exc)
                continue
            if results:
                LOG.info("ddgs backend=%s query=%r results=%d", futures[future], query, len(results))
                return results
    except FutureTimeout:
        LOG.debug("ddgs engines timed out for %r", query)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    lowered = query.lower()
    try:
        if WEATHER_RE.search(lowered):
            results = _fallback_weather()
        elif NEWS_RE.search(lowered):
            results = _fallback_news(max_results)
        else:
            results = _fallback_wikipedia(query, max_results)
        if results:
            LOG.info("search fallback query=%r results=%d", query, len(results))
            return results[:max_results]
    except Exception as exc:  # noqa: BLE001
        LOG.warning("search fallback failed for %r: %s", query, exc)
    return []


def format_live_context(query: str, results: list[dict[str, Any]]) -> str:
    if not results:
        return ""
    fetched = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    lines = [
        f"[LIVE_CONTEXT: live web results fetched {fetched} for {query!r}. "
        "Use only these results for current facts; do not invent data beyond them. "
        "Answer the user's current-events question directly. For news, state the "
        "headlines in plain spoken sentences. For weather, state the actual "
        "conditions and temperatures. Never claim you lack live access."
    ]
    for index, item in enumerate(results, 1):
        source = f" ({item['url']})" if item.get("url") else ""
        lines.append(f"{index}. {item.get('title') or 'Result'}: {item.get('snippet') or ''}{source}")
    lines.append("]")
    return "\n".join(lines)


def build_news_brief(results: list[dict[str, Any]], limit: int = 3, max_words: int = 15) -> str:
    """Deterministic news brief that fits the spoken verbosity budget."""
    titles: list[str] = []
    for item in results:
        title = _clean_snippet(item.get("title"), 140)
        # Strip common source suffixes: "Headline | CNN", "Headline - BBC News".
        title = re.sub(r"\s*[|¦]\s*[^|]{0,40}$", "", title).strip()
        title = re.sub(r"\s+[-–—]\s+(?:BBC|CNN|AP|Reuters|NPR|The Guardian)\b.*$", "", title).strip()
        words = title.split()
        if len(words) > max_words:
            title = " ".join(words[:max_words]).rstrip(" ,;:-")
        if title:
            titles.append(title.rstrip(".") + ".")
        if len(titles) >= limit:
            break
    return "Headlines. " + " ".join(titles)


def format_memory_context(results: list[dict[str, Any]]) -> str:
    if not results:
        return ""
    lines = [
        "[MEMORY_CONTEXT: relevant household memories. "
        "Use only when relevant; do not recite this block unless asked. "
        "Answer with only the remembered fact; do not add advice, specifications, "
        "or details that are not written here."
    ]
    for item in results:
        learned = str(item.get("created_at", ""))[:10]
        lines.append(f"- {item.get('text')} (learned {learned})")
    lines.append("]")
    return "\n".join(lines)


def detect_memory_save(text: str) -> tuple[str, str] | None:
    if re.search(
        r"\b(?:do|did|can|could|would|will)\s+you\s+(?:remember|recall)\b|"
        r"\bwhat\s+(?:do\s+you|did\s+you)\s+remember\b|"
        r"\bwhat\s+have\s+you\s+remembered\b",
        text or "",
        re.IGNORECASE,
    ):
        return None
    for pattern, kind in ((REMEMBER_RE, "fact"), (REMIND_MEMORY_RE, "reminder")):
        match = pattern.search(text or "")
        if not match:
            continue
        body = re.sub(r"\s+", " ", match.group("body")).strip(" .,!-;:")
        body = re.sub(r"(?i)\s+please$", "", body).strip()
        if len(_memory_tokens(body)) < 1:
            continue
        if kind == "reminder":
            # "remind me in 10 minutes to ..." is handled by the timer path.
            if _duration_seconds(text) is not None and re.search(r"\bremind\s+me\s+in\b", text, re.IGNORECASE):
                continue
            body = f"Reminder: {body}"
        return body, kind
    return None


def detect_timer_request(text: str) -> dict[str, Any] | None:
    lowered = (text or "").lower()
    if not (
        re.search(r"\b(?:timer|alarm)\b", lowered)
        or re.search(r"\bremind\s+me\s+in\b", lowered)
    ):
        return None
    if CANCEL_TIMER_RE.search(lowered):
        return None
    seconds = _duration_seconds(text)
    if not seconds:
        return None
    return {
        "label": _timer_label(text),
        "duration_s": seconds,
        "human": _human_duration(seconds),
    }


# --------------------------------------------------------------------------------------
# Ollama
# --------------------------------------------------------------------------------------


class OllamaError(RuntimeError):
    pass


async def ollama_chat(
    system_prompt: str,
    user_text: str,
    history: list["ChatTurn"] | None,
    traits: dict[str, Any],
) -> tuple[str, float]:
    messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
    for turn in (history or [])[-12:]:
        content = (turn.content or "").strip()
        if content:
            messages.append({"role": turn.role, "content": content[:4000]})
    messages.append({"role": "user", "content": user_text})

    num_predict = max(64, min(300, 80 + int(traits["verbosity"] * 2.2)))
    payload = {
        "model": OLLAMA_MODEL,
        "messages": messages,
        "stream": False,
        "keep_alive": OLLAMA_KEEP_ALIVE,
        "options": {
            "temperature": 0.65,
            "top_p": 0.9,
            "repeat_penalty": 1.05,
            "num_ctx": 8192,
            "num_predict": num_predict,
        },
    }
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(180.0, connect=5.0)) as client:
            response = await client.post(f"{OLLAMA_BASE_URL}/api/chat", json=payload)
            if response.status_code >= 400:
                raise OllamaError(f"Ollama HTTP {response.status_code}: {response.text[:400]}")
            data = response.json()
    except httpx.HTTPError as exc:
        raise OllamaError(f"Cannot reach Ollama at {OLLAMA_BASE_URL}: {exc}") from exc
    elapsed = (time.perf_counter() - started) * 1000.0
    content = (data.get("message") or {}).get("content") or ""
    if not content.strip():
        raise OllamaError("Ollama returned an empty message")
    return content.strip(), elapsed


async def ollama_status() -> dict[str, Any]:
    out: dict[str, Any] = {
        "url": OLLAMA_BASE_URL,
        "model": OLLAMA_MODEL,
        "reachable": False,
        "model_present": False,
        "models": [],
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(2.0, connect=1.0)) as client:
            response = await client.get(f"{OLLAMA_BASE_URL}/api/tags")
            response.raise_for_status()
            data = response.json()
        names = [m.get("name", "") for m in data.get("models", [])]
        out["reachable"] = True
        out["models"] = names
        out["model_present"] = any(name == OLLAMA_MODEL or name.startswith(f"{OLLAMA_MODEL}:") for name in names)
    except Exception as exc:  # noqa: BLE001
        out["error"] = str(exc)
    return out


# --------------------------------------------------------------------------------------
# Schemas
# --------------------------------------------------------------------------------------


class TraitOverrides(BaseModel):
    humor: int | None = Field(None, ge=0, le=100)
    honesty: int | None = Field(None, ge=0, le=100)
    verbosity: int | None = Field(None, ge=0, le=100)
    cue_light: bool | None = None
    exaggeration: float | None = Field(None, ge=0.0, le=2.0)
    cfg_weight: float | None = Field(None, ge=0.0, le=2.0)
    max_new_tokens: int | None = Field(None, ge=64, le=2048)


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=4000)


class ChatRequest(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    speaker: str = Field(default="Admin", max_length=64)
    source: str = Field(default="chat", max_length=32)
    traits: TraitOverrides | None = None
    humor: int | None = Field(None, ge=0, le=100)
    honesty: int | None = Field(None, ge=0, le=100)
    verbosity: int | None = Field(None, ge=0, le=100)
    cue_light: bool | None = None
    exaggeration: float | None = Field(None, ge=0.0, le=2.0)
    cfg_weight: float | None = Field(None, ge=0.0, le=2.0)
    max_new_tokens: int | None = Field(None, ge=64, le=2048)
    history: list[ChatTurn] | None = Field(None, max_length=20)
    return_base64: bool = False
    skip_tts: bool = False


class ChatResponse(BaseModel):
    reply: str
    cue_light: bool
    latency_ms: int
    llm_ms: int
    tts_ms: int
    audio_url: str | None = None
    audio_path: str | None = None
    audio_base64: str | None = None
    audio_bytes: int | None = None
    audio_duration_s: float | None = None
    audio_cached: bool | None = None
    tts_error: str | None = None
    blocked: bool = False
    block_reason: str | None = None
    action: str | None = None
    speaker: str
    role: str
    traits: dict[str, Any]
    system_prompt: str
    model: str
    timestamp: str
    source: str = "chat"
    live_context: str | None = None
    memory_used: list[str] | None = None
    memory_saved: list[str] | None = None
    timer: dict[str, Any] | None = None
    stt_ms: int = 0
    notifications_delivered: int = 0


class TTSRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    exaggeration: float | None = Field(None, ge=0.0, le=2.0)
    cfg_weight: float | None = Field(None, ge=0.0, le=2.0)
    max_new_tokens: int | None = Field(None, ge=64, le=2048)
    force: bool = False
    return_base64: bool = False


class TimerCreate(BaseModel):
    duration_s: int = Field(ge=1, le=86_400)
    label: str = Field(default="timer", max_length=80)
    speaker: str = Field(default="Admin", max_length=64)


class NotifyRequest(BaseModel):
    message: str = Field(min_length=1, max_length=1000)
    category: str = Field(default="general", max_length=64)


class SettingsPatch(BaseModel):
    humor: int | None = Field(None, ge=0, le=100)
    honesty: int | None = Field(None, ge=0, le=100)
    verbosity: int | None = Field(None, ge=0, le=100)
    cue_light: bool | None = None
    exaggeration: float | None = Field(None, ge=0.0, le=2.0)
    cfg_weight: float | None = Field(None, ge=0.0, le=2.0)
    max_new_tokens: int | None = Field(None, ge=64, le=2048)


# --------------------------------------------------------------------------------------
# FastAPI
# --------------------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(_: FastAPI):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    STT_MODEL_DIR.mkdir(parents=True, exist_ok=True)
    TIMERS.clear_acknowledged()
    if TTS_PRELOAD:
        TTS.start()
    if STT_PRELOAD:
        STT.start()
    LOG.info(
        "TARS backend %s starting | ollama=%s model=%s reference=%s stt=%s web_search=%s "
        "memory=%d timers=%d notifications=%d",
        VERSION,
        OLLAMA_BASE_URL,
        OLLAMA_MODEL,
        REFERENCE,
        STT_MODEL,
        WEB_SEARCH_ENABLED,
        MEMORY.count(),
        TIMERS.status()["active"],
        NOTIFICATIONS.count_pending(),
    )
    yield


app = FastAPI(
    title="TARS Voice Backend",
    version=VERSION,
    description="Deterministic TARS guardrails + Ollama + Chatterbox-ONNX voice cloning.",
    lifespan=lifespan,
)

# Local UI/LED-ring clients are often served from another port during development.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _audio_url(filename: str) -> str:
    return f"/audio/{filename}"


def _base64_file(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode("ascii")


@app.get("/")
async def root() -> dict[str, Any]:
    return {
        "service": "tars-voice-backend",
        "version": VERSION,
        "docs": "/docs",
        "health": "/health",
        "chat": "POST /chat",
        "voice_turn": "POST /voice_turn",
        "stt": "POST /stt",
        "notify": "POST /notify",
        "poll": "GET /poll",
        "timers": "GET /timers",
        "tts": "POST /tts",
        "status": "/status",
    }


@app.get("/health")
async def health() -> dict[str, Any]:
    ollama = await ollama_status()
    tts = TTS.status()
    stt_status = STT.status()
    ready = bool(
        ollama.get("reachable")
        and ollama.get("model_present")
        and tts["loaded"]
        and stt_status["loaded"]
    )
    loading = bool(tts["loading"] or stt_status["loading"])
    return {
        "status": "ok" if ready else "starting" if loading else "degraded",
        "ready": ready,
        "service": "tars-voice-backend",
        "version": VERSION,
        "ollama": ollama,
        "stt": stt_status,
        "tts": tts,
        "settings": SETTINGS.snapshot(),
    }


@app.get("/status")
async def status() -> dict[str, Any]:
    ollama = await ollama_status()
    cache_files = sorted(CACHE_DIR.glob("tars_*.wav")) if CACHE_DIR.exists() else []
    offline_files = sorted(OFFLINE_PACK_DIR.glob("*.wav")) if OFFLINE_PACK_DIR.exists() else []
    return {
        "service": "tars-voice-backend",
        "version": VERSION,
        "model": OLLAMA_MODEL,
        "ollama": ollama,
        "stt": STT.status(),
        "tts": TTS.status(),
        "settings": SETTINGS.snapshot(),
        "tools": {
            "web_search": {
                "enabled": WEB_SEARCH_ENABLED,
                "max_results": WEB_SEARCH_MAX_RESULTS,
                "location": TARS_LOCATION or None,
            },
            "memory": MEMORY.status(),
            "timers": TIMERS.status(),
            "notifications": NOTIFICATIONS.status(),
        },
        "aliases": ALIASES,
        "roles": ROLES,
        "restricted_actions": [name for name, _ in ACTION_PATTERNS],
        "tts_cache": {
            "files": len(cache_files),
            "bytes": sum(p.stat().st_size for p in cache_files),
            "dir": str(CACHE_DIR),
        },
        "offline_pack": {
            "dir": str(OFFLINE_PACK_DIR),
            "files": len(offline_files),
            "bytes": sum(p.stat().st_size for p in offline_files),
        },
        "conversation_log": str(CONVERSATIONS.path),
    }


@app.post("/settings")
async def update_settings(patch: SettingsPatch) -> dict[str, Any]:
    values = SETTINGS.update(patch.model_dump(exclude_none=True))
    LOG.info("settings updated: %s", values)
    return {"ok": True, "settings": values}


@app.get("/audio/{filename}")
async def get_audio(filename: str) -> FileResponse:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+\.wav", filename) or filename.startswith("."):
        raise HTTPException(status_code=404, detail="not found")
    path = (CACHE_DIR / filename).resolve()
    try:
        path.relative_to(CACHE_DIR.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="not found") from exc
    if not path.exists():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(
        path,
        media_type="audio/wav",
        filename=filename,
        headers={"Cache-Control": "public, max-age=86400"},
    )


async def run_chat(
    req: ChatRequest,
    *,
    stt_ms: float = 0.0,
) -> ChatResponse:
    """Shared /chat pipeline used by both text and voice turns."""
    started = time.perf_counter()
    source = (req.source or "chat").strip().lower()
    name, role, actions = rbac_check(req.speaker, req.text)
    traits = resolve_traits(req)
    system_prompt = build_system_prompt(name, role, traits, source)

    blocked = bool(actions) and role not in PRIVILEGED_ROLES
    primary_action = actions[0] if actions else None
    llm_ms = 0.0
    tts_ms = 0.0
    raw_reply: str | None = None
    live_context: str | None = None
    live_query: str | None = None
    live_results: list[dict[str, Any]] = []
    memory_used: list[str] = []
    memory_saved: list[str] = []
    timer_view: dict[str, Any] | None = None
    device_action: str | None = None
    pending_notifications: list[dict[str, Any]] = []
    notifications_delivered = 0

    if blocked:
        template = DENIALS.get(primary_action or "security", DENIALS["security"])
        reply = template.format(name=name, role=role)
        cue = True
        LOG.info("RBAC blocked speaker=%s role=%s action=%s text=%r", name, role, primary_action, req.text[:120])
    else:
        voice_mute = bool(VOICE_MUTE_RE.search(req.text or ""))
        timer_request = None if voice_mute else detect_timer_request(req.text)
        memory_save = detect_memory_save(req.text) if not timer_request and not voice_mute else None

        if voice_mute:
            reply = "Audio sensors muted. Press the physical mute button when you want me back online."
            cue = False
            device_action = "mute_device"
            llm_ms = 0.0
        elif timer_request:
            record = TIMERS.add(timer_request["label"], timer_request["duration_s"], name)
            timer_view = TIMERS.view(record)
            reply = f"Timer set for {timer_request['human']}."
            if timer_request["label"] and timer_request["label"] != "timer":
                label = timer_request["label"]
                reply += f" {label[0].upper() + label[1:]}."
            cue = False
            llm_ms = 0.0
        elif CANCEL_TIMER_RE.search(req.text or "") and _duration_seconds(req.text) is None:
            cancelled = TIMERS.cancel_active()
            reply = f"Cancelled {cancelled} timer{'s' if cancelled != 1 else ''}." if cancelled else "No active timers."
            cue = False
            llm_ms = 0.0
        elif memory_save:
            body, kind = memory_save
            record, created = MEMORY.add(body, name, kind)
            memory_saved = [record["text"]]
            reply = "Noted." if kind == "fact" else "Reminder logged."
            cue = False
            llm_ms = 0.0
        elif PLAIN_GREETING_RE.match(req.text.strip()):
            # Deterministic greeting short-circuit: skip the LLM entirely.
            reply = f"Yes, {name}."
            cue = False
            llm_ms = 0.0
        elif TIME_QUERY_RE.search(req.text or ""):
            now = datetime.now().astimezone()
            reply = f"It is {now.strftime('%I:%M %p').lstrip('0')}, {name}."
            cue = False
            llm_ms = 0.0
        elif DATE_QUERY_RE.search(req.text or ""):
            now = datetime.now().astimezone()
            reply = f"Today is {now.strftime('%A, %B %-d')}."
            cue = False
            llm_ms = 0.0
        elif HUMOR_QUERY_RE.search(req.text or ""):
            reply = f"My humor is set to {traits['humor']}."
            cue = False
            llm_ms = 0.0
        elif HONESTY_QUERY_RE.search(req.text or ""):
            reply = f"My honesty is set to {traits['honesty']}."
            cue = False
            llm_ms = 0.0
        else:
            if NOTIFICATION_QUERY_RE.search(req.text or ""):
                pending_notifications = NOTIFICATIONS.pending()
                notification_context = format_notifications_context(pending_notifications)
                if notification_context:
                    system_prompt = f"{system_prompt}\n\n{notification_context}"
                    LOG.info("delivering %d pending notification(s)", len(pending_notifications))

            if MEMORY_ENABLED and not pending_notifications:
                memories = MEMORY.search(
                    req.text,
                    k=MEMORY_TOP_K,
                    allow_sensitive=role in PRIVILEGED_ROLES,
                )
                memory_context = format_memory_context(memories)
                if memory_context:
                    system_prompt = f"{system_prompt}\n\n{memory_context}"
                    memory_used = [item["text"] for item in memories]

            # A household fact ("How old is Leo?") should not become a web query.
            live_query = None if memory_used or pending_notifications else build_live_query(req.text)
            if live_query:
                try:
                    live_results = await asyncio.wait_for(
                        asyncio.to_thread(search_web, live_query, WEB_SEARCH_MAX_RESULTS),
                        timeout=WEB_SEARCH_TIMEOUT_S,
                    )
                    live_context = format_live_context(live_query, live_results)
                    if live_context:
                        system_prompt = f"{system_prompt}\n\n{live_context}"
                    LOG.info("live search query=%r results=%d", live_query, len(live_results))
                except Exception as exc:  # noqa: BLE001
                    LOG.warning("live search failed for %r: %s", live_query, exc)

            try:
                raw, llm_ms = await ollama_chat(system_prompt, req.text, req.history, traits)
            except OllamaError as exc:
                LOG.error("Ollama failure: %s", exc)
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            raw_reply = raw
            reply, cue = sanitize_reply(raw, bool(traits["cue_light"]))
            reply = enforce_verbosity(reply, int(traits["verbosity"]))
            if not reply:
                reply = "I've got nothing. That's rare."
            if pending_notifications:
                notifications_delivered = NOTIFICATIONS.mark_delivered(
                    [item["id"] for item in pending_notifications]
                )
                if not notification_reply_covers(pending_notifications, reply):
                    brief = build_notification_brief(pending_notifications)
                    if brief:
                        reply = brief
                        LOG.info("notification brief deterministic path used (llm raw=%r)", raw[:100])
            # The 4B model tends to acknowledge news context without producing
            # a usable brief (or truncates the third headline).  A deterministic
            # brief is clearer and avoids fabricated/partial summaries.
            if live_results and live_query and NEWS_RE.search(live_query):
                brief = build_news_brief(live_results)
                if brief and brief.strip() != "Headlines.":
                    reply = enforce_verbosity(brief, int(traits["verbosity"])) or brief
                    LOG.info("news brief deterministic path used (llm raw=%r)", raw[:100])
        LOG.info(
            "chat source=%s speaker=%s role=%s blocked=%s action=%s cue=%s llm_ms=%.0f "
            "live=%s memory=%d notifications=%d reply=%r",
            source,
            name,
            role,
            blocked,
            device_action or (primary_action if blocked else None),
            cue,
            llm_ms,
            bool(live_context),
            len(memory_used),
            notifications_delivered,
            reply[:140],
        )

    tts_started = time.perf_counter()
    audio: dict[str, Any] | None = None
    tts_error: str | None = None
    if req.skip_tts:
        tts_ms = 0.0
    else:
        try:
            audio = await asyncio.to_thread(
                TTS.synthesize,
                reply,
                float(traits["exaggeration"]),
                int(traits["max_new_tokens"]),
                float(traits["cfg_weight"]),
            )
        except Exception as exc:  # noqa: BLE001
            tts_error = f"{type(exc).__name__}: {exc}"
            LOG.error("TTS failure: %s", tts_error)
        tts_ms = (time.perf_counter() - tts_started) * 1000.0
    total_ms = (time.perf_counter() - started) * 1000.0

    audio_path: Path | None = audio["path"] if audio else None
    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    response = ChatResponse(
        reply=reply,
        cue_light=cue,
        latency_ms=round(total_ms),
        llm_ms=round(llm_ms),
        tts_ms=round(tts_ms),
        audio_url=_audio_url(audio["filename"]) if audio else None,
        audio_path=str(audio_path) if audio_path else None,
        audio_base64=_base64_file(audio_path) if (audio_path and req.return_base64) else None,
        audio_bytes=audio["size_bytes"] if audio else None,
        audio_duration_s=audio["duration_s"] if audio else None,
        audio_cached=audio["cached"] if audio else None,
        tts_error=tts_error,
        blocked=blocked,
        block_reason="rbac" if blocked else None,
        action=(primary_action if blocked else device_action),
        speaker=name,
        role=role,
        traits=traits,
        system_prompt=system_prompt,
        model=OLLAMA_MODEL,
        timestamp=timestamp,
        source=source,
        live_context=live_context,
        memory_used=memory_used or None,
        memory_saved=memory_saved or None,
        timer=timer_view,
        stt_ms=round(stt_ms),
        notifications_delivered=notifications_delivered,
    )
    CONVERSATIONS.append(
        {
            "timestamp": timestamp,
            "source": source,
            "speaker": name,
            "role": role,
            "traits": {
                "humor": traits["humor"],
                "honesty": traits["honesty"],
                "verbosity": traits["verbosity"],
                "cue_light": bool(traits["cue_light"]),
            },
            "user_text": req.text,
            "raw_reply": raw_reply,
            "spoken_text": reply,
            "cue_light_triggered": cue,
            "blocked": blocked,
            "block_reason": "rbac" if blocked else None,
            "llm_ms": round(llm_ms),
            "tts_ms": round(tts_ms),
            "stt_ms": round(stt_ms),
            "total_ms": round(total_ms),
            "audio_file": audio["filename"] if audio else None,
            "skip_tts": req.skip_tts,
            "live_query": live_query,
            "live_context_used": bool(live_context),
            "memory_used": memory_used or None,
            "memory_saved": memory_saved or None,
            "timer_id": timer_view["id"] if timer_view else None,
            "action": (primary_action if blocked else device_action),
            "notifications_delivered": notifications_delivered,
        }
    )
    return response


@app.post("/chat", response_model=ChatResponse)
async def chat(req: ChatRequest) -> ChatResponse:
    return await run_chat(req)


def _parse_optional_traits(raw: str | None) -> TraitOverrides | None:
    if raw is None or not str(raw).strip():
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=422, detail=f"traits must be a JSON object: {exc}") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="traits must be a JSON object")
    try:
        return TraitOverrides(**payload)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=422, detail=f"invalid traits: {exc}") from exc


def _parse_optional_history(raw: str | None) -> list[ChatTurn] | None:
    if raw is None or not str(raw).strip():
        return None
    try:
        payload = json.loads(raw)
        if not isinstance(payload, list):
            raise ValueError("history must be a JSON array")
        return [ChatTurn(**item) for item in payload][-12:]
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=422, detail=f"invalid history: {exc}") from exc


@app.post("/voice_turn")
async def voice_turn(
    audio: UploadFile = File(..., description="16 kHz mono S16LE WAV or raw PCM"),
    speaker: str = Form("Admin"),
    source: str = Form("echo_dot"),
    traits: str | None = Form(None),
    skip_tts: bool = Form(False),
    history: str | None = Form(None),
) -> JSONResponse:
    """Hands-free satellite turn: STT -> the exact /chat pipeline."""
    source = (source or "echo_dot").strip().lower()[:32]
    data = await audio.read()
    if not data:
        raise HTTPException(status_code=422, detail="audio upload is empty")
    overrides = _parse_optional_traits(traits)
    prior = _parse_optional_history(history)

    stt_started = time.perf_counter()
    try:
        stt_result = await asyncio.to_thread(
            STT.transcribe,
            data,
            audio.content_type,
            audio.filename,
        )
    except STTError as exc:
        LOG.error("STT failure: %s", exc)
        raise HTTPException(status_code=400, detail=f"STT failed: {exc}") from exc
    stt_ms = (time.perf_counter() - stt_started) * 1000.0

    name, role = resolve_identity(speaker)
    timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    if stt_result["empty_speech"]:
        dummy = ChatRequest(text=".", speaker=speaker, source=source, traits=overrides)
        traits_snapshot = resolve_traits(dummy)
        payload = {
            "reply": "",
            "cue_light": False,
            "latency_ms": round(stt_ms),
            "llm_ms": 0,
            "tts_ms": 0,
            "audio_url": None,
            "audio_path": None,
            "audio_base64": None,
            "audio_bytes": None,
            "audio_duration_s": None,
            "audio_cached": None,
            "tts_error": None,
            "blocked": False,
            "block_reason": None,
            "action": None,
            "speaker": name,
            "role": role,
            "traits": traits_snapshot,
            "system_prompt": "",
            "model": OLLAMA_MODEL,
            "timestamp": timestamp,
            "source": source,
            "live_context": None,
            "memory_used": None,
            "memory_saved": None,
            "timer": None,
            "stt_ms": round(stt_ms),
            "notifications_delivered": 0,
            "transcript": "",
            "empty_speech": True,
            "stt": stt_result,
            "voice_latency_ms": round(stt_ms),
        }
        CONVERSATIONS.append(
            {
                "timestamp": timestamp,
                "source": source,
                "speaker": name,
                "role": role,
                "user_text": "",
                "transcript": "",
                "empty_speech": True,
                "stt_ms": round(stt_ms),
                "spoken_text": "",
                "blocked": False,
                "skip_tts": skip_tts,
                "stt_reason": stt_result.get("reason"),
                "audio_duration_s": stt_result.get("audio_duration_s"),
                "rms_db": stt_result.get("rms_db"),
            }
        )
        LOG.info(
            "voice_turn empty speaker=%s stt_ms=%.0f reason=%s rms=%s",
            name,
            stt_ms,
            stt_result.get("reason"),
            stt_result.get("rms_db"),
        )
        return JSONResponse(payload)

    try:
        chat_req = ChatRequest(
            text=stt_result["transcript"],
            speaker=speaker,
            source=source,
            traits=overrides,
            history=prior,
            skip_tts=skip_tts,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=422, detail=f"invalid voice turn: {exc}") from exc

    response = await run_chat(chat_req, stt_ms=stt_ms)
    payload = response.model_dump()
    payload.update(
        {
            "transcript": stt_result["transcript"],
            "empty_speech": False,
            "stt": stt_result,
            "voice_latency_ms": round(stt_ms + response.latency_ms),
        }
    )
    LOG.info(
        "voice_turn speaker=%s stt_ms=%.0f transcript=%r reply=%r",
        response.speaker,
        stt_ms,
        stt_result["transcript"][:140],
        response.reply[:140],
    )
    return JSONResponse(payload)


@app.post("/stt")
async def stt(
    audio: UploadFile = File(..., description="16 kHz mono S16LE WAV or raw PCM"),
) -> dict[str, Any]:
    """Audio-only transcription test endpoint."""
    data = await audio.read()
    if not data:
        raise HTTPException(status_code=422, detail="audio upload is empty")
    started = time.perf_counter()
    try:
        result = await asyncio.to_thread(STT.transcribe, data, audio.content_type, audio.filename)
    except STTError as exc:
        LOG.error("STT failure: %s", exc)
        raise HTTPException(status_code=400, detail=f"STT failed: {exc}") from exc
    return {
        "ok": True,
        **result,
        "stt_ms": round((time.perf_counter() - started) * 1000.0),
        "engine": STT.status(),
    }


@app.post("/notify")
async def notify(req: NotifyRequest) -> dict[str, Any]:
    try:
        record = NOTIFICATIONS.add(req.message, req.category)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "ok": True,
        "notification": record,
        "pending_notifications": NOTIFICATIONS.count_pending(),
    }


@app.get("/poll")
async def poll() -> dict[str, Any]:
    """Single lightweight satellite poll: alerts + expired timers."""
    expired = [
        timer
        for timer in TIMERS.list(include_acknowledged=False)
        if timer.get("pending")
    ]
    pending = NOTIFICATIONS.count_pending()
    return {
        "expired_timers": expired,
        "pending_notifications": pending,
        "has_alert": bool(expired) or pending > 0,
        "now": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }


@app.get("/notifications")
async def get_notifications(pending_only: bool = Query(False)) -> dict[str, Any]:
    items = NOTIFICATIONS.pending() if pending_only else NOTIFICATIONS.status()
    if pending_only:
        return {"ok": True, "count": len(items), "notifications": items}
    return {"ok": True, **items}


@app.get("/timers")
async def get_timers(include_acknowledged: bool = Query(True)) -> dict[str, Any]:
    items = TIMERS.list(include_acknowledged=include_acknowledged)
    expired = [item for item in items if item["pending"]]
    return {
        "ok": True,
        "now": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "count": len(items),
        "expired_count": len(expired),
        "expired": expired,
        "timers": items,
        "path": str(TIMERS_FILE),
    }


@app.post("/timers")
async def create_timer(req: TimerCreate) -> dict[str, Any]:
    name, _ = resolve_identity(req.speaker)
    record = TIMERS.add(req.label, req.duration_s, name)
    return {"ok": True, "timer": TIMERS.view(record)}


@app.post("/timers/{timer_id}/ack")
async def ack_timer(timer_id: str) -> dict[str, Any]:
    record = TIMERS.ack(timer_id)
    if record is None:
        raise HTTPException(status_code=404, detail="timer not found")
    return {"ok": True, "timer": record}


@app.delete("/timers/{timer_id}")
async def delete_timer(timer_id: str) -> dict[str, Any]:
    if not TIMERS.remove(timer_id):
        raise HTTPException(status_code=404, detail="timer not found")
    return {"ok": True, "removed": timer_id}


@app.post("/tts")
async def tts(req: TTSRequest, download: bool = Query(False)):
    traits = SETTINGS.snapshot()
    exaggeration = req.exaggeration if req.exaggeration is not None else float(traits["exaggeration"])
    cfg_weight = req.cfg_weight if req.cfg_weight is not None else float(traits["cfg_weight"])
    max_new_tokens = req.max_new_tokens if req.max_new_tokens is not None else int(traits["max_new_tokens"])
    started = time.perf_counter()
    try:
        audio = await asyncio.to_thread(
            TTS.synthesize,
            req.text,
            float(exaggeration),
            int(max_new_tokens),
            float(cfg_weight),
            force=req.force,
        )
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"{type(exc).__name__}: {exc}") from exc
    elapsed = round((time.perf_counter() - started) * 1000.0)
    if download:
        return FileResponse(
            audio["path"],
            media_type="audio/wav",
            filename=audio["filename"],
            headers={"X-TARS-Latency-Ms": str(elapsed)},
        )
    return {
        "ok": True,
        "text": sanitize_for_speech(req.text),
        "audio_url": _audio_url(audio["filename"]),
        "audio_path": str(audio["path"]),
        "audio_base64": _base64_file(audio["path"]) if req.return_base64 else None,
        "audio_bytes": audio["size_bytes"],
        "audio_duration_s": audio["duration_s"],
        "audio_cached": audio["cached"],
        "latency_ms": elapsed,
        "exaggeration": audio.get("exaggeration", exaggeration),
        "cfg_weight": audio.get("cfg_weight", cfg_weight),
        "max_new_tokens": audio.get("max_new_tokens", max_new_tokens),
        "max_new_tokens_requested": max_new_tokens,
    }


@app.exception_handler(TTSError)
async def _tts_error_handler(_: Request, exc: TTSError) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": str(exc)})
