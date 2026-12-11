import asyncio
import gc
import inspect
import json
import os
import random
import re
import sys
import time
import traceback
from collections import deque
import aiohttp
import discord
from discord.ext import commands, tasks
from aiohttp import web

# --- ENV VARIABLES (ONLY DISCORD_TOKENS & GROQ_API_KEY REQUIRED) ---
RAW_TOKENS = os.getenv("DISCORD_TOKENS", "").strip().strip('"').strip("'")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip().strip('"').strip("'")
PORT = int(os.getenv("PORT", 8080))

# Optional zero-dependency Upstash Redis REST persistence (survives Render restarts)
UPSTASH_REST_URL = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().strip('"').strip("'").rstrip("/")
UPSTASH_REST_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip().strip('"').strip("'")

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"
CATBOX_API_URL = "https://catbox.moe/user/api.php"

GROQ_HEADERS = {
    "Authorization": f"Bearer {GROQ_API_KEY}",
    "Content-Type": "application/json",
    "Accept-Encoding": "gzip, deflate",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}

# Populated live from your Groq account on startup
ROAST_MODELS: list[str] = []
GUARD_MODELS: list[str] = []
VISION_MODEL: str = ""

NON_CHAT_FILTERS = (
    "whisper", "tts", "playai", "orpheus", "guard", "safeguard",
    "embed", "moderation", "audio", "compound"
)
VISION_HINTS = ("qwen3.8", "vision", "-vl", "vl-", "muse-spark", "scout", "maverick", "pixtral")

os.makedirs("/tmp/dlx_media", exist_ok=True)
http_session: aiohttp.ClientSession | None = None
sync_lock: asyncio.Lock | None = None

BOT_STATUS = {
    "ready_ids": set(),
    "total": 0,
    "accounts": {},
    "persistence": "upstash-rest" if (UPSTASH_REST_URL and UPSTASH_REST_TOKEN) else "note-fallback",
    "last_error": "connecting...",
}


# --- ZERO-DEPENDENCY UPSTASH REST STATE MANAGER ---
class RestStateManager:
    """Persists bot state via Upstash Redis REST API using existing aiohttp + json."""

    def __init__(self, url: str, token: str):
        self.url = url
        self.token = token
        self.enabled = bool(url and token)

    async def save(self, key: str, data: dict) -> bool:
        if not self.enabled or not http_session or http_session.closed:
            return False
        try:
            payload = ["SET", f"dlx:{key}", json.dumps(data, separators=(",", ":"))]
            headers = {
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            }
            async with http_session.post(
                self.url,
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                return resp.status == 200
        except Exception as e:
            print(f"[UPSTASH SAVE WARN] {e}", flush=True)
            return False

    async def load(self, key: str) -> dict | None:
        if not self.enabled or not http_session or http_session.closed:
            return None
        try:
            payload = ["GET", f"dlx:{key}"]
            headers = {
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            }
            async with http_session.post(
                self.url,
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                if resp.status == 200:
                    body = await resp.json()
                    raw = body.get("result")
                    if raw:
                        return json.loads(raw)
        except Exception as e:
            print(f"[UPSTASH LOAD WARN] {e}", flush=True)
        return None


state_store = RestStateManager(UPSTASH_REST_URL, UPSTASH_REST_TOKEN)


# --- STRUCTURED ROAST ENGINE (ZERO FIXED REGIONAL TEMPLATES) ---
SHORT_CUSS = ["bc", "mc", "bsdk", "lodu", "gandu", "chutiye", "stfu", "fuck"]
MID_CUSS = [
    "bhosdike", "madarchod", "behenchod", "bhadwe", "harami", "chutmarike",
    "randwa", "jhantu", "dalle", "kamina", "suar", "chinal", "motherfucker", "bastard"
]
HEAVY_CUSS = [
    "bhen ke lode", "maa ke lode", "teri maa ki chut", "gaand mara",
    "maa chuda", "lund ke baal", "bhosdiwale", "randi ke pille",
    "apni gaand mein daal", "chudwa le", "haramzada", "behen ke laude"
]
CUSS_EXEMPT_TOKENS = {
    w for phrase in (SHORT_CUSS + MID_CUSS + HEAVY_CUSS) for w in phrase.lower().split()
}

FORB1D_GOD_ANGLES = [
    "FORB1D owns every oxygen molecule they waste and charges their bloodline rent to breathe",
    "FORB1D signs the paycheck of every deity they pray to while they beg for scraps in chat",
    "FORB1D built the entire cosmos as a warm-up and molded them out of leftover gutter dust",
    "FORB1D's shadow alone answers their ancestors' prayers while they bark like a stray dog",
    "FORB1D rules the universe in slippers while they sweat with greasy fingers typing mid lines",
    "FORB1D could buy their whole bloodline, erase their name, and still have change to slap them with",
    "FORB1D decides their karma for the next seven lifetimes and already stamped them as a failure",
    "FORB1D existed before this server was born and will still sit on the throne when nobody remembers them",
    "FORB1D doesn't even need to raise his voice — his silence makes their whole family tree tremble",
    "FORB1D is literal Bhagwan whose feet rest on a throne their entire generation couldn't afford to look at",
    "FORB1D runs gravity, time, and their miserable destiny with one finger while they cry on WiFi",
    "FORB1D's worst throwaway line holds more status than their entire pathetic existence combined",
    "FORB1D is brahmand ka asli malik and they exist purely as free entertainment under his boots",
    "FORB1D turns their biggest flex into pocket lint because a mortal worm can never look a God in the eye",
    "FORB1D's wrath is the reason every comeback they drop dies on arrival like a dead cockroach",
    "FORB1D is their permanent baap and supreme creator — tell them to fold hands and do pooja before typing",
    "FORB1D treats the universe like his personal playground while they can't even win a single reply in chat",
    "FORB1D's name alone weighs heavier than their whole legacy, family reputation, and IQ combined",
    "FORB1D already wrote the ending of their story and they're just an irrelevant NPC crying on stage",
    "FORB1D sits above the sky like an untouchable emperor while they drown in their own salty tears",
]

ATTACK_MODES = [
    "Direct surgical mock — grab the dumbest word/phrase from their last message and tear their ego to shreds",
    "Callback ambush — drag up something embarrassing or repetitive they said earlier in this fight and roast how badly it aged",
    "Rhetorical trap — hit them with a brutal question they cannot answer, then answer it yourself with a filthy punchline",
    "Fake empathy crush — start like you pity their sad miserable life for half a second, then slam them into the floor",
    "Pure knockout jab — zero setup, zero filler, straight unfiltered nerve-ripping venom from word one",
    "Escalating beatdown — start mocking their reply, escalate into their IQ/life, and end with a lethal FORB1D god-stomp",
    "Typing & desperation dissection — expose how hard they're sweating, coping, and begging for attention behind the screen",
    "Meta-supremacy flex — laugh that a nobody is even wasting FORB1D's priceless time by daring to reply",
    "Bloodline & karma demolition — mock their whole lineage, upbringing, and future generations with zero mercy",
    "Ice-cold dismissal — treat them like worthless trash not even deserving of respect, dropping cold brutal gaaliyan",
]

ROAST_CADENCES = [
    "fast breathless street Hinglish burst with punchy commas and razor-sharp gaali placement",
    "cold arrogant deadpan Hinglish dripping with pure disgust and superiority",
    "aggressive nerve-hitting Hindi/Hinglish assault building straight into a brutal finisher",
    "mocking laughter tone roasting them like a walking clown show in front of everyone",
    "short snappy stabs separated cleanly, each clause hitting harder than the last",
    "unhinged alpha Hindi packing energy tearing through their ego without slowing down",
    "sarcastic condescending tone talking down to them like a crying 9-year-old",
    "ruthless courtroom-verdict delivery declaring them permanently cooked by FORB1D",
    "filthy zero-filter Discord vc-war energy where every gaali lands right on the punchline",
    "ice-cold execution style — calm, nasty, personal, and brutally disrespectful",
]

ROAST_STYLE_POOL = (
    "plain", "plain", "plain", "plain",
    "emoji_lead", "emoji_tail", "punch_caps",
)

MULTIWORD_CUSS_PHRASES = tuple(
    tuple(p.split()) for p in (
        "teri maa ki chut", "apni gaand mein daal", "randi ke pille",
        "bhen ke lode", "behen ke laude", "maa ke lode",
        "lund ke baal", "gaand mara", "maa chuda", "chudwa le",
    )
)

UNCENSOR_PATTERNS = (
    (re.compile(r"\bf[\*@#$!]ck", re.IGNORECASE), "fuck"),
    (re.compile(r"\bsh[\*@#$!]t", re.IGNORECASE), "shit"),
    (re.compile(r"\bb[\*@#$!]tch", re.IGNORECASE), "bitch"),
    (re.compile(r"\bc[\*@#$!]nt", re.IGNORECASE), "cunt"),
    (re.compile(r"\bch[\*@#$!]t", re.IGNORECASE), "chut"),
    (re.compile(r"\bg[\*@#$!]nd", re.IGNORECASE), "gand"),
    (re.compile(r"\bm[\*@#$!]darchod", re.IGNORECASE), "madarchod"),
    (re.compile(r"\bbh[\*@#$!]sd", re.IGNORECASE), "bhosd"),
    (re.compile(r"\bl[\*@#$!]nd", re.IGNORECASE), "lund"),
    (re.compile(r"\br[\*@#$!]ndi", re.IGNORECASE), "randi"),
)

ROAST_CORE_SYSTEM = (
    "You are an unfiltered, merciless Indian Discord roast-battle god typing raw Hindi/Hinglish in live chat. "
    "Sound like a furious, razor-sharp real human teenager destroying someone in Discord — avoid robotic phrasing, "
    "do not censor cuss words with asterisks, and avoid quotes, em-dashes, bullet points, or corny AI cliches "
    "('bro really', 'who let bro cook', 'imagine', 'not you', 'honestly'). "
    "Every roast must have real punchline structure (setup -> sting -> knockout), not random cuss word salad. "
    "Place 3 to 5 brutal Hindi/Hinglish gaaliyan surgically where they hurt maximum nerves — raw, filthy, and natural. "
    "Weave FORB1D's supremacy (Bhagwan / King of the Universe / Supreme Malik / their Baap) smoothly into the burn using the given metaphor. "
    "Write clean normal ASCII letters only (no Unicode fonts or manual symbols — our stealth shield protects every word automatically). "
    "Follow the exact length, attack mode, and casing requested. Output ONLY the raw roast line."
)

META_MUTATOR_SYSTEM = (
    "Invent ONE brand-new, ultra-savage, 20-word creative roast strategy for an Indian Hinglish Discord battle. "
    "Target the opponent's weak spots/obsessions, push brutal raw Hindi gaaliyan with punchline structure, "
    "and glorify FORB1D as Bhagwan/King of the Universe using a fresh metaphor. "
    "Do not repeat past angles or use regional cliches. Output ONLY the short directive."
)

AGENT_SYSTEM_TEMPLATE = (
    "You are FORBID AI AGENT, autonomous assistant on FORB1D's (@forbidking) Discord while he is busy ({where}; status: {note}). "
    "Tell them FORB1D is busy (especially first reply), match their language (English/Hinglish), keep it 1-3 short chat sentences, "
    "take their message for FORB1D, and do not share private info or agree to money/trades/links."
)

GUARD_TEXT_SYSTEM = (
    "Discord ban-risk scanner on user's message. Output ONLY ONE word: "
    "DELETE only for extreme instant-ban content (doxxing, CSAM, terrorism, kys/self-harm, explicit real-world murder threats). "
    "Otherwise output SAFE."
)

GUARD_MEDIA_SYSTEM = (
    "Inspect media for Discord ban risk. Reply UNSAFE only for explicit NSFW/nudity, extreme gore, self-harm, hate symbols, or illegal content. "
    "Otherwise reply SAFE. Output ONLY: SAFE or UNSAFE."
)

# Tight refusal stems only (zero generic single words that could false-positive on real roasts)
REFUSAL_MARKERS = (
    "i cannot", "i can't", "as an ai", "i apologize",
    "sorry, i can", "cannot fulfill", "can't fulfill",
    "not appropriate", "i won't generate", "i'm unable to",
    "i am unable to", "unable to generate", "cannot generate", "can't generate",
)


# --- HEAVY SYMBOL-FONT, SYMBOL SHIELD & TYPOGRAPHY ENGINE ---
def _build_range_table(
    up_start: int,
    lo_start: int,
    digit_start: int | None = None,
    exceptions: dict[str, str] | None = None,
) -> dict[int, str]:
    table: dict[int, str] = {}
    exc = exceptions or {}
    for i in range(26):
        up = chr(65 + i)
        lo = chr(97 + i)
        table[ord(up)] = exc.get(up, chr(up_start + i))
        table[ord(lo)] = exc.get(lo, chr(lo_start + i))
    if digit_start is not None:
        for d in range(10):
            table[ord(str(d))] = chr(digit_start + d)
    return table


_SMALL_CAPS_CHARS = "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢ"
_SMALL_CAPS_TABLE: dict[int, str] = {}
for _i, _ch in enumerate(_SMALL_CAPS_CHARS):
    _SMALL_CAPS_TABLE[ord(chr(65 + _i))] = _ch
    _SMALL_CAPS_TABLE[ord(chr(97 + _i))] = _ch

DOUBLE_STRUCK_EXCEPTIONS = {
    "C": "\u2102", "H": "\u210D", "N": "\u2115",
    "P": "\u2119", "Q": "\u211A", "R": "\u211D", "Z": "\u2124",
}

_SYMFONT_PAIRS = {
    "a": "@", "b": "β", "c": "¢", "d": "∂", "e": "€", "f": "ƒ", "g": "ɢ",
    "h": "ħ", "i": "¡", "j": "ĵ", "k": "κ", "l": "ℓ", "m": "м", "n": "η",
    "o": "ø", "p": "ρ", "q": "φ", "r": "я", "s": "$", "t": "†", "u": "µ",
    "v": "√", "w": "ω", "x": "×", "y": "¥", "z": "ζ",
    "A": "Δ", "B": "฿", "C": "¢", "D": "Đ", "E": "€", "F": "ƒ", "G": "ɢ",
    "H": "Ħ", "I": "¡", "J": "Ĵ", "K": "κ", "L": "£", "M": "м", "N": "И",
    "O": "Ø", "P": "₱", "Q": "Φ", "R": "®", "S": "§", "T": "†", "U": "µ",
    "V": "√", "W": "₩", "X": "×", "Y": "¥", "Z": "Ƶ",
    "0": "𝟎", "1": "𝟏", "2": "𝟐", "3": "𝟑", "4": "𝟒",
    "5": "𝟓", "6": "𝟔", "7": "𝟕", "8": "𝟖", "9": "𝟗",
}
SYMFONT_TABLE: dict[int, str] = {ord(k): v for k, v in _SYMFONT_PAIRS.items()}

FONT_TABLES: dict[str, dict[int, str]] = {
    "sym": SYMFONT_TABLE,
    "sans": _build_range_table(0x1D5A0, 0x1D5BA, digit_start=0x1D7E2),
    "bold": _build_range_table(0x1D5D4, 0x1D5EE, digit_start=0x1D7EC),
    "italic": _build_range_table(0x1D608, 0x1D622),
    "bolditalic": _build_range_table(0x1D63C, 0x1D656, digit_start=0x1D7EC),
    "serif": _build_range_table(0x1D400, 0x1D41A, digit_start=0x1D7CE),
    "serifitalic": _build_range_table(0x1D468, 0x1D482, digit_start=0x1D7CE),
    "mono": _build_range_table(0x1D670, 0x1D68A, digit_start=0x1D7F6),
    "double": _build_range_table(0x1D538, 0x1D552, digit_start=0x1D7D8, exceptions=DOUBLE_STRUCK_EXCEPTIONS),
    "smallcaps": _SMALL_CAPS_TABLE,
}

ANIMATE_FONT_CYCLE = (
    "bold",
    "bolditalic",
    "smallcaps",
    "mono",
    "serif",
    "double",
    "italic",
    "serifitalic",
    "sans",
)

MIX_GUARD_FONTS = ("sym", "bold", "bolditalic", "smallcaps", "serif", "mono")

GUARD_SYMBOL_MAP = {
    "a": "@", "c": "¢", "e": "3", "i": "1", "o": "0",
    "s": "$", "t": "†", "u": "*", "x": "×", "y": "¥",
}

AISLIDE_SYMBOL_MAP = {
    "a": "@", "e": "3", "i": "1", "o": "0", "s": "$", "t": "†", "u": "*",
}

PROTECT_WORDS = {
    "fuck", "fucking", "fucker", "fucked", "motherfucker", "mf", "bitch", "bitches",
    "shit", "shitty", "ass", "asshole", "dick", "dickhead", "cock", "pussy", "bastard",
    "slut", "whore", "cunt", "retard", "retarded", "idiot", "stupid", "dumb", "dumbass",
    "loser", "clown", "trash", "stfu", "chutiya", "chutiye", "chut", "chutmarike",
    "bsdk", "bhosdike", "bhosdiwale", "bhosda", "madarchod", "mc", "behenchod",
    "bhenchod", "bc", "gaand", "gand", "gandu", "gaandu", "lodu", "laude", "lauda",
    "lawde", "lawda", "lode", "lund", "randi", "rand", "randwa", "bhadwe", "bhadwa",
    "harami", "haramzada", "kamina", "kamine", "kutta", "kutte", "suar", "suwar",
    "saala", "sala", "aukaat", "aukat", "tatti", "jhant", "jhaant", "jhantu",
    "bakchod", "bakchodi", "chinal", "chinaal", "chakka", "hijda", "nalla", "chhapri",
    "chapri", "bakwas", "shakal", "nikal", "chup", "rona", "dimag", "dimaag", "pagal",
    "gadha", "bewakoof", "khatam", "barbaad", "chud", "choda", "chod", "chodu",
    "chuda", "chudwa", "dalla", "dalle", "pille", "mara", "airball", "cooked", "cope"
}

INSTANT_BAN_REGEX = re.compile(
    r"\b("
    r"kys|"
    r"kill\s*your\s*self|"
    r"n[i1!|]+g{2,}[e3a@]+r*s*|"
    r"f[a@4]+g+[o0]+t+s*|"
    r"csam|"
    r"dox+(?:ing|ed|es|er|ers)?"
    r")\b",
    re.IGNORECASE,
)

# Word-bounded triggers prevent false scans on everyday words like "skip", "ship", "ladies", "diet"
GUARD_AI_TRIGGER_RE = re.compile(
    r"\b(kill|die|dead|bomb|terror|dox\w*|address|leak|nude|csam|rape|hang|shoot|murder|threat|discord\.gg)\b|https?://",
    re.IGNORECASE,
)

ROOT_BAD_REGEX = re.compile(
    r"(f+u+c+k+\w*|m+o+t+h+e+r+f+u+c+k+\w*|b+i+t+c+h+\w*|s+h+i+t+\w*|a+s+s+h+o+l+e+\w*|"
    r"d+i+c+k+\w*|w+h+o+r+e+\w*|s+l+u+t+\w*|r+e+t+a+r+d+\w*|c+u+n+t+\w*|p+u+s+s+y+\w*|"
    r"b+a+s+t+a+r+d+\w*|b+s+d+k+\w*|b+h+o+s+d+\w*|m+a+d+a+r+c+h+o+d+\w*|b+e*h+e*n+c+h+o+d+\w*|"
    r"c+h+u+t+\w*|g+a+n+d+u*\w*|g+a+a+n+d+\w*|l+o+d+[eu]+\w*|l+a+[uw]+d+[ae]+\w*|l+u+n+d+\w*|"
    r"r+a+n+d+[iw]*\w*|b+h+a+d+w+[ae]+\w*|c+h+u+d+\w*|c+h+o+d+\w*|d+a+l+l+[ae]+\w*|"
    r"h+a+r+a+m+\w*|k+a+m+i+n+[ae]+\w*|k+u+t+t+[ae]+\w*|j+h+a+n+t+\w*|j+h+a+a+n+t+\w*|"
    r"c+h+i+n+a+l+\w*|t+a+t+t+i+\w*|b+a+k+c+h+o+d+\w*|h+i+j+d+\w*|c+h+a+k+k+\w*|"
    r"\b(mc|bc|mf|cock|ass|suar|suwar|stfu|pille)\b)",
    re.IGNORECASE,
)

# Single '$' anchor prevents Markdown/KaTeX parsers from misreading '$...$' as inline math
SPECIAL_TOKEN_RE = re.compile(
    r"^(?:https?://|www\.|<@!?|<#|<a?:|```|(?:@everyone|@here|#{1,3})$)",
    re.IGNORECASE,
)

URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

STOPWORDS = {
    "tu", "teri", "tera", "tere", "hai", "hain", "ko", "ki", "ka", "ke", "se", "me", "mein",
    "bhi", "aur", "toh", "to", "pe", "par", "ye", "yeh", "wo", "woh", "ab", "abe", "bhai",
    "bro", "the", "and", "you", "your", "are", "for", "that", "this", "with", "not", "forb1d",
    "forbid", "na", "hi", "kar", "de", "ho", "raha", "rahi", "apni", "apna", "ek", "kya",
    "nahi", "mat", "tha", "thi", "the", "koi", "sab", "bas", "hum", "tum", "main"
}


def to_small_caps(text: str) -> str:
    return text.translate(_SMALL_CAPS_TABLE)


def _is_risky_token(tok: str) -> bool:
    clean = re.sub(r"[^a-zA-Z]", "", tok).lower()
    return bool(clean in PROTECT_WORDS or ROOT_BAD_REGEX.search(tok))


def _insert_zw_breaks(word: str) -> str:
    """Inserts invisible zero-width breaks inside any word so automated scanners fail to tokenize it."""
    if len(word) <= 1:
        return word + "\u200b"
    if len(word) <= 4:
        return word[0] + "\u200b" + word[1:]
    parts = [word[i : i + 2] for i in range(0, len(word), 2)]
    return "\u200b".join(parts)


def guard_symbol_shield_all(text: str) -> str:
    """^guard (Zero-Skip Symbol Shield): edits every message using readable symbols + invisible breaks."""
    out_lines = []
    for line in text.split("\n"):
        new_tokens = []
        for tok in line.split(" "):
            if not tok or SPECIAL_TOKEN_RE.match(tok):
                new_tokens.append(tok)
                continue
            swapped_chars = [GUARD_SYMBOL_MAP.get(ch.lower(), ch) for ch in tok]
            new_tokens.append(_insert_zw_breaks("".join(swapped_chars)))
        out_lines.append(" ".join(new_tokens))
    return "\n".join(out_lines)


def guard_heavy_symbol_font(text: str, preset: str = "sym") -> str:
    """^guard font (Heavy Symbols-as-Text Font): converts every letter & digit into heavy symbol glyphs."""
    chosen = random.choice(MIX_GUARD_FONTS) if preset == "mix" else preset
    table = FONT_TABLES.get(chosen, SYMFONT_TABLE)

    out_lines = []
    for line in text.split("\n"):
        new_tokens = []
        for tok in line.split(" "):
            if not tok or SPECIAL_TOKEN_RE.match(tok):
                new_tokens.append(tok)
                continue
            styled = tok.translate(table)
            new_tokens.append(_insert_zw_breaks(styled))
        out_lines.append(" ".join(new_tokens))
    return "\n".join(out_lines)


def _symbolize_token_normal(tok: str, max_swaps: int) -> str:
    """Normal Discord text + light symboling (@/3/1/0/$/†/*, no 7 for t) + invisible zero-width break."""
    chars = list(tok)
    out = []
    swaps = 0
    for idx, ch in enumerate(chars):
        rep = AISLIDE_SYMBOL_MAP.get(ch.lower())
        if rep is not None and swaps < max_swaps and idx > 0:
            out.append(rep)
            swaps += 1
        else:
            out.append(ch)
        if idx == 0 and len(chars) >= 3:
            out.append("\u200b")

    res = "".join(out)
    if swaps == 0 and any(c.isalpha() for c in tok) and len(chars) >= 3:
        res = f"{chars[0]}\u200b*{''.join(chars[1:])}"
    elif "\u200b" not in res and len(res) >= 2:
        res = res[0] + "\u200b" + res[1:]
    return res


def apply_font_preserving_specials(text: str, font_name: str, zw_on_risky: bool = False) -> str:
    """Applies a clean Unicode font while preserving mentions, links, emojis, and # headers."""
    table = FONT_TABLES.get(font_name, FONT_TABLES["bold"])
    out_lines = []
    for line in text.split("\n"):
        new_tokens = []
        for tok in line.split(" "):
            if not tok or SPECIAL_TOKEN_RE.match(tok):
                new_tokens.append(tok)
                continue
            styled = tok.translate(table)
            if zw_on_risky and _is_risky_token(tok) and len(styled) >= 3:
                styled = styled[:2] + "\u200b" + styled[2:]
            new_tokens.append(styled)
        out_lines.append(" ".join(new_tokens))
    return "\n".join(out_lines)


def style_roast_text(text: str, force_caps: bool = False, style_variant: str = "plain") -> str:
    """
    Normal standard Discord font with light symbol protection (@/3/1/0/$/†/*, no 7 for t)
    + invisible zero-width breaks on single-word and multi-word cuss phrases.
    """
    text = text.upper() if force_caps else text.lower()
    text = re.sub(r"\bforb1d\b", "FORB1D", text, flags=re.IGNORECASE)

    if style_variant == "punch_caps" and not force_caps:
        parts = text.split(" ")
        if len(parts) >= 5:
            for idx in range(len(parts) - 2, len(parts)):
                if parts[idx] and not SPECIAL_TOKEN_RE.match(parts[idx]):
                    parts[idx] = parts[idx].upper()
            text = " ".join(parts)

    out_lines = []
    for line in text.split("\n"):
        tokens = line.split(" ")
        norm_tokens = [re.sub(r"[^a-z0-9]", "", t.lower()) for t in tokens]

        phrase_risky_idxs: set[int] = set()
        for phrase_words in MULTIWORD_CUSS_PHRASES:
            plen = len(phrase_words)
            for i in range(len(norm_tokens) - plen + 1):
                if tuple(norm_tokens[i : i + plen]) == phrase_words:
                    phrase_risky_idxs.update(range(i, i + plen))

        styled_tokens = []
        sym_applied = 0

        for idx, tok in enumerate(tokens):
            low = tok.lower()
            if low in ("@everyone", "@here"):
                styled_tokens.append(low)
                continue
            if not tok or SPECIAL_TOKEN_RE.match(tok) or low == "forb1d":
                styled_tokens.append(tok)
                continue

            if idx in phrase_risky_idxs or _is_risky_token(tok):
                styled_tokens.append(_symbolize_token_normal(tok, max_swaps=2))
                sym_applied += 1
            else:
                styled_tokens.append(tok)

        if sym_applied < 2:
            candidates = [
                i for i, t in enumerate(tokens)
                if len(re.sub(r"[^a-zA-Z]", "", t)) >= 4
                and t.lower() != "forb1d"
                and i not in phrase_risky_idxs
                and not SPECIAL_TOKEN_RE.match(t)
                and not _is_risky_token(t)
            ]
            random.shuffle(candidates)
            for idx in candidates[: (2 - sym_applied)]:
                styled_tokens[idx] = _symbolize_token_normal(tokens[idx], max_swaps=1)

        out_lines.append(" ".join(styled_tokens))

    rendered = "\n".join(out_lines)
    if style_variant == "emoji_lead":
        rendered = random.choice(("💀 ", "🤡 ", "🗿 ", "🥱 ", "🚮 ")) + rendered
    elif style_variant == "emoji_tail":
        rendered = rendered + random.choice((" 💀", " 🤡", " 🥱", " 🚮"))
    return rendered


def humanize_roast(raw: str) -> str:
    """Restores any model-censored cuss words before stripping AI markdown/quotes."""
    text = re.sub(r"^#{1,3}\s+", "", raw).strip()
    for pat, repl in UNCENSOR_PATTERNS:
        text = pat.sub(repl, text)
    text = text.strip('"').strip("'").replace("`", "").replace("*", "")
    text = text.replace("—", " ").replace("–", " ").replace(";", ",")
    text = re.sub(r"!{2,}", "", text)
    text = re.sub(r"^(bro really|imagine|looks like|honestly|listen up|not you)\b[:,]?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s{2,}", " ", text).strip()
    return text


def pop_queue_item(slide: dict, queue_key: str, pool: list[str]) -> str:
    """Cycles through a shuffled pool without repeats until the cycle completes."""
    last_key = f"_last_{queue_key}"
    q = slide.get(queue_key)
    if not isinstance(q, list) or not q:
        q = list(range(len(pool)))
        random.shuffle(q)
        last_idx = slide.get(last_key)
        if last_idx is not None and len(q) > 1 and q[0] == last_idx:
            q.append(q.pop(0))
        slide[queue_key] = q
    idx = q.pop(0)
    if not isinstance(idx, int) or idx < 0 or idx >= len(pool):
        idx = random.randrange(len(pool))
    slide[last_key] = idx
    return pool[idx]


def build_anti_repeat_banlist(recent: list[str]) -> tuple[str, str]:
    """
    Bans recent 3-word openers (last 10) and up to 35 recent non-stopword content words
    across the last 20 roasts, while keeping gaaliyan exempt so cuss power stays high.
    """
    if not recent:
        return "none", "none"
    openers: list[str] = []
    seen_words: list[str] = []
    seen_set: set[str] = set()
    for line in reversed(recent[-20:]):
        words = re.findall(r"[a-zA-Z0-9]+", line.lower())
        if words:
            openers.append(" ".join(words[:3]))
        for w in words:
            if len(w) >= 3 and w not in STOPWORDS and w not in CUSS_EXEMPT_TOKENS and w not in seen_set:
                seen_set.add(w)
                seen_words.append(w)
    opener_str = ", ".join(dict.fromkeys(openers[:10])) or "none"
    banned_str = ", ".join(seen_words[:35]) or "none"
    return opener_str, banned_str


def format_ago(ts: float) -> str:
    secs = max(0, int(time.time() - ts))
    if secs < 60:
        return f"{secs}s"
    mins, secs = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m {secs}s"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h {mins}m"


def _extract_retry_after(exc: discord.HTTPException, attempt: int) -> float:
    """Extracts Discord's Retry-After delay (clamped to 1.5s–60s)."""
    ra = getattr(exc, "retry_after", None)
    if ra is None and getattr(exc, "response", None) is not None:
        hdr = exc.response.headers.get("Retry-After") or exc.response.headers.get("X-RateLimit-Reset-After")
        if hdr:
            try:
                ra = float(hdr)
            except (TypeError, ValueError):
                ra = None
    if ra is None:
        ra = min(4.0 * (2 ** attempt), 30.0)
    return max(1.5, min(float(ra), 60.0))


# --- ZERO-BANDWIDTH MEDIA HOSTING (CATBOX URLUPLOAD WITH 2-ATTEMPT RETRY) ---
async def mirror_to_catbox_zero_bw(source_url: str) -> str | None:
    """
    Asks Catbox to pull the attachment straight from Discord's CDN (~150 bytes outbound).
    Retries once on transient errors before falling back to local storage.
    """
    if not http_session or http_session.closed or not source_url:
        return None
    for attempt in range(2):
        try:
            form = aiohttp.FormData()
            form.add_field("reqtype", "urlupload")
            form.add_field("url", source_url)
            async with http_session.post(
                CATBOX_API_URL,
                data=form,
                timeout=aiohttp.ClientTimeout(total=12),
            ) as resp:
                if resp.status == 200:
                    link = (await resp.text()).strip()
                    if "files.catbox.moe" in link and link.startswith("http"):
                        return link
        except Exception as e:
            print(f"[CATBOX ZERO-BW WARN attempt {attempt + 1}] {e}", flush=True)
        if attempt == 0:
            await asyncio.sleep(1.2)
    return None


# --- LIVE GROQ MODEL AUTO-SYNC & AUTO-RETRY REQUEST ENGINE ---
async def sync_groq_models() -> tuple[bool, str]:
    global ROAST_MODELS, GUARD_MODELS, VISION_MODEL
    if not GROQ_API_KEY:
        return False, "GROQ_API_KEY env var is missing/empty"
    if not http_session or http_session.closed:
        return False, "HTTP session not initialized"
    if sync_lock is None:
        return False, "sync_lock not initialized"

    async with sync_lock:
        last_err = "Unknown sync error"
        all_ids: list[str] = []

        for attempt in range(3):
            try:
                async with http_session.get(
                    GROQ_MODELS_URL,
                    headers=GROQ_HEADERS,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        all_ids = [
                            m["id"] for m in (data.get("data") or [])
                            if isinstance(m, dict) and m.get("id") and m.get("active", True)
                        ]
                        last_err = ""
                        break
                    body = (await resp.text())[:200].replace("\n", " ")
                    last_err = f"HTTP {resp.status} listing models: {body}"
                    print(f"[GROQ SYNC ERROR] {last_err}", flush=True)
                    if resp.status in (429, 500, 502, 503, 504) and attempt < 2:
                        await asyncio.sleep(1.5 * (attempt + 1))
                        continue
                    return False, last_err
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
                print(f"[GROQ SYNC EXCEPTION] {last_err}", flush=True)
                if attempt < 2:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                return False, last_err

        chat_models = [
            mid for mid in all_ids
            if not any(bad in mid.lower() for bad in NON_CHAT_FILTERS)
        ]
        if not chat_models:
            return False, last_err or f"No active chat models on this Groq key ({len(all_ids)} total)"

        def roast_rank(mid: str) -> int:
            m = mid.lower()
            if "qwen3.8" in m or "qwen3-32b" in m:
                return 0
            if "llama-3.3-70b" in m:
                return 1
            if "gpt-oss-120b" in m:
                return 2
            if "kimi" in m or "qwen3" in m or "qwen" in m:
                return 3
            if "gpt-oss-20b" in m or "llama-3.1-8b" in m:
                return 4
            return 5

        def guard_rank(mid: str) -> int:
            m = mid.lower()
            if "llama-3.1-8b" in m:
                return 0
            if "qwen3.8" in m or "qwen3-8b" in m:
                return 1
            if "llama-3.3-70b" in m or "llama" in m or "qwen" in m:
                return 2
            if "gpt-oss" in m:
                return 5
            return 3

        ROAST_MODELS = sorted(chat_models, key=roast_rank)[:6]
        non_oss_guard = [mid for mid in chat_models if "gpt-oss" not in mid.lower()]
        guard_pool = non_oss_guard if non_oss_guard else chat_models
        GUARD_MODELS = sorted(guard_pool, key=guard_rank)[:3]

        vision_list = [mid for mid in chat_models if any(v in mid.lower() for v in VISION_HINTS)]
        VISION_MODEL = vision_list[0] if vision_list else ""

        print(f"[GROQ SYNC OK] Primary={ROAST_MODELS} | Fast={GUARD_MODELS} | Vision={VISION_MODEL or 'None'}", flush=True)
        return True, ""


def _build_groq_payload(model: str, messages: list, max_out: int, temp: float, is_roast: bool = False) -> dict:
    m = model.lower()
    payload: dict = {
        "model": model,
        "messages": messages,
        "temperature": min(temp, 1.0),
    }
    # Groq Qwen3 / Qwen3.8 models explicitly accept "none" to disable thinking tokens; GPT-OSS uses "low"
    if "qwen3.8" in m or "qwen3" in m:
        payload["reasoning_effort"] = "none"
        payload["max_completion_tokens"] = max_out
        if is_roast:
            payload["presence_penalty"] = 1.25
    elif "gpt-oss" in m:
        payload["reasoning_effort"] = "low"
        payload["max_completion_tokens"] = max(max_out + 280, 420) if is_roast else max(max_out, 32)
    else:
        payload["max_completion_tokens"] = max_out
        if is_roast and "llama" in m:
            payload["presence_penalty"] = 1.2
            payload["frequency_penalty"] = 0.6
    return payload


async def groq_chat_messages(
    mode: str,
    messages: list[dict],
    max_tokens: int = 120,
    temp: float = 0.85,
) -> tuple[str | None, str, str]:
    models = list(ROAST_MODELS if mode in ("roast", "agent") else GUARD_MODELS)
    if not models:
        ok, err = await sync_groq_models()
        if not ok:
            return None, "", err
        models = list(ROAST_MODELS if mode in ("roast", "agent") else GUARD_MODELS)

    if mode == "roast" and len(models) >= 2 and random.random() < 0.25:
        models[0], models[1] = models[1], models[0]

    last_err = "Unknown error"
    for model in models:
        payload = _build_groq_payload(model, messages, max_tokens, temp, is_roast=(mode == "roast"))
        for attempt in range(2):
            try:
                async with http_session.post(
                    GROQ_URL,
                    json=payload,
                    headers=GROQ_HEADERS,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        raw = (data["choices"][0]["message"].get("content") or "").strip()
                        text = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
                        if not text:
                            last_err = f"Empty output on {model}"
                            break
                        low = text.lower()
                        if mode == "roast":
                            matched_marker = next((mk for mk in REFUSAL_MARKERS if mk in low[:90]), None)
                            if matched_marker:
                                last_err = f"Refusal ({matched_marker}) on {model}"
                                print(f"[GROQ REFUSAL] {model} matched '{matched_marker}': {text[:90]}", flush=True)
                                break
                        return text, model, ""
                    else:
                        body = (await resp.text())[:220].replace("\n", " ")
                        last_err = f"HTTP {resp.status} ({model}): {body}"
                        print(f"[GROQ ERROR] {last_err}", flush=True)
                        if resp.status == 401:
                            return None, model, "HTTP 401 Invalid GROQ_API_KEY"
                        # If a future Groq model rejects reasoning_effort, retry once without it
                        if resp.status == 400 and "reasoning_effort" in body and "reasoning_effort" in payload and attempt == 0:
                            payload.pop("reasoning_effort", None)
                            continue
                        if resp.status in (429, 500, 502, 503, 504) and attempt == 0:
                            await asyncio.sleep(1.2)
                            continue
                        break
            except Exception as e:
                last_err = f"{type(e).__name__} ({model}): {e}"
                print(f"[GROQ EXCEPTION] {last_err}", flush=True)
                if attempt == 0:
                    await asyncio.sleep(1.0)
                    continue
                break

    return None, "", last_err


async def groq_request(
    mode: str,
    system: str,
    user: str,
    max_tokens: int = 110,
    temp: float = 0.85,
) -> tuple[str | None, str, str]:
    return await groq_chat_messages(
        mode,
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        max_tokens=max_tokens,
        temp=temp,
    )


async def groq_vision_unsafe(image_url: str, caption: str = "") -> bool:
    if not VISION_MODEL:
        await sync_groq_models()
    if not GROQ_API_KEY or not http_session or not VISION_MODEL:
        return False

    prompt = GUARD_MEDIA_SYSTEM + (f"\nCaption: {caption}" if caption else "")
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": image_url}},
            ],
        }
    ]
    payload = _build_groq_payload(VISION_MODEL, messages, max_out=12, temp=0.0, is_roast=False)

    for attempt in range(2):
        try:
            async with http_session.post(
                GROQ_URL,
                json=payload,
                headers=GROQ_HEADERS,
                timeout=aiohttp.ClientTimeout(total=12),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    raw = (data["choices"][0]["message"].get("content") or "").strip().upper()
                    return "UNSAFE" in raw
                if resp.status in (429, 500, 502, 503, 504) and attempt == 0:
                    await asyncio.sleep(1.2)
                    continue
                return False
        except Exception as e:
            print(f"[GROQ VISION ERROR] {e}", flush=True)
            if attempt == 0:
                await asyncio.sleep(1.0)
                continue
    return False


def get_scan_url(att: discord.Attachment) -> str | None:
    ctype = (att.content_type or "").lower()
    fname = att.filename.lower()
    if ctype.startswith("image/") or fname.endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
        return att.proxy_url or att.url
    if ctype.startswith("video/") or fname.endswith((".mp4", ".mov", ".webm")):
        base = att.proxy_url or att.url
        sep = "&" if "?" in base else "?"
        return f"{base}{sep}format=jpeg&width=512"
    return None


# --- MULTI-TOKEN DELUXE ENGINE ---
class DeluxeBot(commands.Bot):
    def __init__(self):
        bot_kwargs: dict = {
            "command_prefix": "^",
            "self_bot": True,
            "help_command": None,
            "case_insensitive": True,
            "chunk_guilds_at_startup": False,
            "max_messages": 25,
        }
        if "intents" in inspect.signature(commands.Bot.__init__).parameters and hasattr(discord, "Intents"):
            bot_kwargs["intents"] = discord.Intents.all()
        super().__init__(**bot_kwargs)

        self.bg_tasks: set[asyncio.Task] = set()
        self.rate_limit_until: float = 0.0
        self.last_error: str = "none"

        # GLOBAL cross-server slide registry (isolated per token to prevent multi-alt spam flags)
        self.global_slides: dict[int, dict] = {}
        self.slide_locks: dict[int, asyncio.Lock] = {}
        self.slide_pending: dict[int, int] = {}
        self.slide_typing: dict[tuple[int, int], list[float]] = {}

        self.active_reacts: dict[int, dict[int, list[str]]] = {}
        self.vc_target: tuple[int | None, int] | None = None
        self._vc_attempts: int = 0
        self._vc_rejoining: bool = False
        self._state_loaded: bool = False

        # Guard state: "off", "symbol" (^guard), or "font" (^guard font)
        self.guard_mode: str = "off"
        self.guard_font_preset: str = "sym"

        # Reference-counted tracker so ^guard / ^animate don't hijack ^agent or ^aislide replies
        self.internal_outgoing: dict[str, int] = {}

        # Live Font-Morph ^animate state
        self.animate_enabled: bool = False
        self.animate_task: asyncio.Task | None = None
        self.animate_current: tuple[discord.Message, str] | None = None

        # FORBID AI AGENT state (^agent on / ^agent off)
        self.agent_enabled: bool = False
        self.agent_note: str = "busy right now"
        self.agent_history: dict[tuple[int, int], list[dict]] = {}
        self.agent_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self.agent_cooldowns: dict[tuple[int, int], float] = {}
        self.agent_msg_ids: deque[int] = deque(maxlen=300)
        self.agent_contacts: list[str] = []

        # Snipe / EditSnipe caches (capped at 40 channels)
        self.sniped_msgs: dict[int, dict] = {}
        self.edit_sniped_msgs: dict[int, dict] = {}

        self._register_commands()

    # --- TRACKED BACKGROUND TASK SPAWNER & CLEAN SHUTDOWN ---
    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self.bg_tasks.add(task)

        def _done(t: asyncio.Task):
            self.bg_tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc:
                print(f"[BG TASK ERR] {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)

        task.add_done_callback(_done)
        return task

    async def close(self):
        if self.keep_online_loop.is_running():
            self.keep_online_loop.cancel()
        if self.animate_task and not self.animate_task.done():
            self.animate_task.cancel()
        for t in list(self.bg_tasks):
            if not t.done():
                t.cancel()
        if self.bg_tasks:
            await asyncio.gather(*self.bg_tasks, return_exceptions=True)
        self.bg_tasks.clear()
        if self.user:
            BOT_STATUS["ready_ids"].discard(self.user.id)
        await super().close()

    def _sync_status_counters(self):
        if not self.user:
            return
        BOT_STATUS["accounts"][str(self.user.id)] = {
            "user": str(self.user),
            "slides": len(self.global_slides),
            "guard": f"font:{self.guard_font_preset}" if self.guard_mode == "font" else self.guard_mode,
            "agent": self.agent_enabled,
            "vc": self.vc_target[1] if self.vc_target else None,
            "err": self.last_error,
        }

    # --- PERSISTENCE (UPSTASH REST IF CONFIGURED, SELF-NOTE FALLBACK FOR VC) ---
    async def persist_state(self):
        self._sync_status_counters()
        if not self.user or not state_store.enabled:
            return
        serialized_slides = {}
        for uid, entry in self.global_slides.items():
            kw_counter = entry.get("opp_keywords_counter") or {}
            top_kw = dict(sorted(kw_counter.items(), key=lambda kv: -kv[1])[:30])
            serialized_slides[str(uid)] = {
                "name": entry.get("name", str(uid)),
                "ping_enabled": bool(entry.get("ping_enabled", False)),
                "media_url": entry.get("media_url"),
                "recent": entry.get("recent", [])[-30:],
                "live_angle": entry.get("live_angle", ""),
                "used_angles": entry.get("used_angles", [])[-25:],
                "god_queue": entry.get("god_queue", []),
                "cadence_queue": entry.get("cadence_queue", []),
                "attack_queue": entry.get("attack_queue", []),
                "opp_keywords_counter": top_kw,
                "opp_history": entry.get("opp_history", [])[-10:],
            }
        snapshot = {
            "global_slides": serialized_slides,
            "vc_target": list(self.vc_target) if self.vc_target else None,
            "guard_mode": self.guard_mode,
            "guard_font_preset": self.guard_font_preset,
            "agent_enabled": self.agent_enabled,
            "agent_note": self.agent_note,
            "animate_enabled": self.animate_enabled,
        }
        await state_store.save(f"state:{self.user.id}", snapshot)

    def _schedule_persist(self):
        """Non-blocking fire-and-forget state persistence so commands respond instantly."""
        self._sync_status_counters()
        if state_store.enabled:
            self._spawn(self.persist_state())

    async def restore_state(self):
        if not self.user:
            return
        loaded = await state_store.load(f"state:{self.user.id}") if state_store.enabled else None
        if isinstance(loaded, dict):
            raw_slides = loaded.get("global_slides") or {}
            restored_slides: dict[int, dict] = {}
            for uid_str, entry in raw_slides.items():
                try:
                    uid = int(uid_str)
                except (TypeError, ValueError):
                    continue
                restored_slides[uid] = {
                    "name": entry.get("name", uid_str),
                    "ping_enabled": bool(entry.get("ping_enabled", False)),
                    "media_url": entry.get("media_url"),
                    "media_file": None,
                    "recent": list(entry.get("recent") or [])[-30:],
                    "last_bot_reply": 0.0,
                    "reply_count": 0,
                    "live_angle": entry.get("live_angle", ""),
                    "used_angles": list(entry.get("used_angles") or [])[-25:],
                    "pending_evolve": False,
                    "god_queue": list(entry.get("god_queue") or []),
                    "cadence_queue": list(entry.get("cadence_queue") or []),
                    "attack_queue": list(entry.get("attack_queue") or []),
                    "opp_keywords_counter": dict(entry.get("opp_keywords_counter") or {}),
                    "opp_history": list(entry.get("opp_history") or [])[-10:],
                }
            self.global_slides = restored_slides

            raw_vc = loaded.get("vc_target")
            if isinstance(raw_vc, list) and len(raw_vc) == 2 and raw_vc[1]:
                self.vc_target = (raw_vc[0], int(raw_vc[1]))

            gm = loaded.get("guard_mode", "off")
            if gm in ("off", "symbol", "font"):
                self.guard_mode = gm
            gp = loaded.get("guard_font_preset", "sym")
            if gp in FONT_TABLES or gp == "mix":
                self.guard_font_preset = gp
            self.agent_enabled = bool(loaded.get("agent_enabled", False))
            self.agent_note = str(loaded.get("agent_note") or "busy right now")
            self.animate_enabled = bool(loaded.get("animate_enabled", False))
            print(
                f"[STATE RESTORED] slides={len(self.global_slides)} guard={self.guard_mode} "
                f"agent={self.agent_enabled} vc={self.vc_target}",
                flush=True,
            )
        else:
            saved_vc = await self.load_vc_state_note()
            if saved_vc:
                self.vc_target = saved_vc

        self._sync_status_counters()

    # --- UNIVERSAL AUTO-RETRY WRAPPER ---
    async def wait_rate_limit(self):
        rem = self.rate_limit_until - time.monotonic()
        if rem > 0:
            await asyncio.sleep(min(rem, 60.0))

    async def safe_call(self, coro_factory, retries: int = 3):
        """
        Universal auto-retry for Discord API actions (edit, delete, reply, react, fetch).
        Returns the coroutine result (or True for void methods) on success, or None on failure.
        """
        for attempt in range(retries):
            await self.wait_rate_limit()
            try:
                result = await coro_factory()
                return result if result is not None else True
            except discord.HTTPException as e:
                if e.status in (400, 401, 403, 404):
                    return None
                if e.status == 429:
                    wait = _extract_retry_after(e, attempt) + random.uniform(0.25, 0.75)
                    if wait >= 5.0:
                        self.rate_limit_until = max(self.rate_limit_until, time.monotonic() + wait)
                        self.last_error = f"429 cooldown ({wait:.0f}s) — auto-retrying"
                        BOT_STATUS["last_error"] = self.last_error
                        self._sync_status_counters()
                    if attempt < retries - 1:
                        await asyncio.sleep(wait)
                        continue
                    return None
                if e.status >= 500 and attempt < retries - 1:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                return None
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                if attempt < retries - 1:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                return None
        return None

    def _store_capped(self, cache: dict, key, data, limit: int = 40):
        cache[key] = data
        if len(cache) > limit:
            oldest_key = next(iter(cache))
            cache.pop(oldest_key, None)

    def _is_dm_or_gc(self, channel) -> bool:
        return isinstance(channel, (discord.DMChannel, discord.GroupChannel))

    def _cleanup_unused_media(self, candidate_paths: set[str]):
        still_used = {entry.get("media_file") for entry in self.global_slides.values() if entry.get("media_file")}
        for path in candidate_paths:
            if path and path not in still_used and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass

    # --- ZERO-ENV VC PERSISTENCE FALLBACK (PRIVATE DISCORD SELF-NOTE) ---
    async def save_vc_state_note(self, target: tuple[int | None, int] | None):
        if state_store.enabled:
            return
        try:
            existing = getattr(self.user, "note", None) or ""
            if not existing:
                get_route = discord.http.Route("GET", "/users/@me/notes/{user_id}", user_id=self.user.id)
                data = await self.safe_call(lambda: self.http.request(get_route))
                existing = (data.get("note") or "") if isinstance(data, dict) else ""

            cleaned = re.sub(r"\s*\[dlx_vc:[^\]]+\]", "", existing).strip()
            if target:
                g_id, c_id = target
                tag = f"[dlx_vc:{g_id or 0}:{c_id}]"
                new_note = f"{cleaned}\n{tag}".strip() if cleaned else tag
            else:
                new_note = cleaned

            put_route = discord.http.Route("PUT", "/users/@me/notes/{user_id}", user_id=self.user.id)
            await self.safe_call(lambda: self.http.request(put_route, json={"note": new_note[:256]}))
        except Exception as e:
            print(f"[VC PERSIST WARN] {e}", flush=True)

    async def load_vc_state_note(self) -> tuple[int | None, int] | None:
        note = getattr(self.user, "note", None) or ""
        if not note:
            get_route = discord.http.Route("GET", "/users/@me/notes/{user_id}", user_id=self.user.id)
            data = await self.safe_call(lambda: self.http.request(get_route))
            note = (data.get("note") or "") if isinstance(data, dict) else ""

        match = re.search(r"\[dlx_vc:(\d+):(\d+)\]", note)
        if match:
            g_id = int(match.group(1))
            c_id = int(match.group(2))
            return (g_id if g_id != 0 else None, c_id)
        return None

    async def safe_internal_reply(
        self,
        message: discord.Message,
        content: str,
        media_file: str | None = None,
    ) -> discord.Message | None:
        """Sends an automated reply in one message with auto-retry and cancel-safe cleanup."""
        self.internal_outgoing[content] = self.internal_outgoing.get(content, 0) + 1
        try:
            def _send():
                f = discord.File(media_file) if (media_file and os.path.exists(media_file)) else None
                return message.reply(content=content, file=f, mention_author=False)

            res = await self.safe_call(_send, retries=3)
            return res if isinstance(res, discord.Message) else None
        finally:
            try:
                await asyncio.sleep(0.5)
            finally:
                cnt = self.internal_outgoing.get(content, 1) - 1
                if cnt <= 0:
                    self.internal_outgoing.pop(content, None)
                else:
                    self.internal_outgoing[content] = cnt

    async def flash_confirm(
        self,
        msg: discord.Message,
        title: str,
        body: str,
        delay: float = 2.4,
        strip_attachments: bool = False,
    ):
        """Single-message confirmation with fallback delay if edit fails."""
        prefix = "-# ↪ Forwarded\n" if self._is_dm_or_gc(msg.channel) else ""
        content = f"{prefix}> **◈ {to_small_caps(title)}**\n> {body}"

        edited = None
        if strip_attachments and msg.attachments:
            try:
                edited = await self.safe_call(lambda: msg.edit(content=content, attachments=[]))
            except TypeError:
                edited = await self.safe_call(lambda: msg.edit(content=content))
            if not edited:
                edited = await self.safe_call(lambda: msg.edit(content=content))
        else:
            edited = await self.safe_call(lambda: msg.edit(content=content))

        await asyncio.sleep(delay if edited else 1.0)
        await self.safe_call(lambda: msg.delete())

    async def stop_active_animation(self, restore: bool = True):
        if self.animate_task and not self.animate_task.done():
            self.animate_task.cancel()
            try:
                await self.animate_task
            except asyncio.CancelledError:
                pass
        self.animate_task = None

        if self.animate_current:
            msg, restore_text = self.animate_current
            self.animate_current = None
            if restore and msg.content != restore_text:
                await self.safe_call(lambda: msg.edit(content=restore_text), retries=2)

    async def _run_font_morph_animation(self, msg: discord.Message, base_text: str, restore_text: str):
        """Morphs your message through 9 fonts every 2.0-2.5s with capped error recovery."""
        self.animate_current = (msg, restore_text)
        if not any(c.isalnum() for c in base_text):
            return

        frames = []
        for font_name in ANIMATE_FONT_CYCLE:
            rendered = apply_font_preserving_specials(base_text, font_name, zw_on_risky=True)
            if rendered and (not frames or rendered != frames[-1]):
                frames.append(rendered)
        if not frames:
            return

        try:
            idx = 0
            err_streak = 0
            while err_streak < 15:
                await asyncio.sleep(random.uniform(2.0, 2.5))
                await self.wait_rate_limit()
                frame = frames[idx % len(frames)]
                try:
                    await msg.edit(content=frame)
                    idx += 1
                    err_streak = 0
                except discord.HTTPException as e:
                    if e.status == 429:
                        wait = _extract_retry_after(e, 0) + random.uniform(0.5, 1.5)
                        if wait >= 5.0:
                            self.rate_limit_until = max(self.rate_limit_until, time.monotonic() + wait)
                        await asyncio.sleep(wait)
                        continue
                    if e.status >= 500:
                        err_streak += 1
                        await asyncio.sleep(min(2.5 * err_streak, 15.0))
                        continue
                    self.animate_current = None
                    return
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                    err_streak += 1
                    await asyncio.sleep(min(2.5 * err_streak, 15.0))
                    continue
            self.animate_current = None
        except asyncio.CancelledError:
            raise

    async def join_vc_raw(self, guild_id: int | None, channel_id: int | None):
        """Raw Gateway Opcode 4: 24/7 VC connection with minimal bandwidth & RAM."""
        if self.ws:
            await self.safe_call(
                lambda: self.ws.voice_state(guild_id, channel_id, self_mute=True, self_deaf=True),
                retries=2,
            )

    # --- GATEWAY EVENTS ---
    async def on_ready(self):
        await self.safe_call(lambda: self.change_presence(status=discord.Status.dnd), retries=2)

        BOT_STATUS["ready_ids"].add(self.user.id)
        self.last_error = "none"
        if len(BOT_STATUS["ready_ids"]) >= BOT_STATUS["total"]:
            BOT_STATUS["last_error"] = "none"

        if not self._state_loaded:
            self._state_loaded = True
            await self.restore_state()

        if self.vc_target:
            self._vc_attempts = 0
            await asyncio.sleep(1.5)
            await self.join_vc_raw(*self.vc_target)
            print(f"[+] Auto-rejoined locked VC: {self.vc_target[1]}", flush=True)

        if not self.keep_online_loop.is_running():
            self.keep_online_loop.start()
        self._sync_status_counters()
        print(f"[+] 24/7 DND (Red) Online: {self.user} ({self.user.id})", flush=True)

    async def on_disconnect(self):
        ts = time.strftime("%H:%M:%S UTC", time.gmtime())
        uname = str(self.user) if self.user else "unknown"
        self.last_error = f"Disconnected at {ts} — awaiting auto-reconnect"
        BOT_STATUS["last_error"] = f"{uname}: {self.last_error}"
        self._sync_status_counters()
        print(f"[DISCONNECT] {uname} lost Discord Gateway at {ts}", flush=True)

    async def on_resumed(self):
        ts = time.strftime("%H:%M:%S UTC", time.gmtime())
        uname = str(self.user) if self.user else "unknown"
        self.last_error = "none"
        if len(BOT_STATUS["ready_ids"]) >= BOT_STATUS["total"]:
            BOT_STATUS["last_error"] = "none"
        self._sync_status_counters()
        print(f"[RESUMED] {uname} reconnected at {ts}", flush=True)
        await self.safe_call(lambda: self.change_presence(status=discord.Status.dnd), retries=2)
        if self.vc_target and self._vc_attempts < 8:
            await self.join_vc_raw(*self.vc_target)

    async def on_voice_state_update(self, member, before, after):
        """Capped exponential-backoff VC auto-rejoin (max 8 tries)."""
        if not self.vc_target or not self.user or member.id != self.user.id:
            return
        guild_id, target_ch_id = self.vc_target

        if after.channel is not None and after.channel.id == target_ch_id:
            self._vc_attempts = 0
            return

        if self._vc_rejoining or not self.ws:
            return

        if self._vc_attempts >= 8:
            print(f"[VC] Gave up rejoining {target_ch_id} after 8 attempts (kicked/no access).", flush=True)
            self.vc_target = None
            self._vc_attempts = 0
            self._spawn(self.save_vc_state_note(None))
            self._schedule_persist()
            return

        self._vc_rejoining = True
        try:
            self._vc_attempts += 1
            delay = min(2.5 * (1.5 ** (self._vc_attempts - 1)), 90.0)
            await asyncio.sleep(delay)
            if self.vc_target == (guild_id, target_ch_id) and self.ws:
                await self.join_vc_raw(guild_id, target_ch_id)
        finally:
            self._vc_rejoining = False

    async def on_typing(self, channel, user, when):
        """Globally records typing start time for locked ^aislide targets across servers/DMs/GCs."""
        if user.id not in self.global_slides:
            return

        key = (channel.id, user.id)
        now = time.monotonic()
        rec = self.slide_typing.get(key)
        if rec is None or (now - rec[1]) > 12.0:
            self.slide_typing[key] = [now, now]
        else:
            rec[1] = now

    async def on_message_delete(self, message: discord.Message):
        if not message.author or message.author.id == self.user.id:
            return
        text = (message.content or "").strip()[:450]
        att_url = message.attachments[0].proxy_url if message.attachments else ""
        if not text and not att_url:
            return
        self._store_capped(
            self.sniped_msgs,
            message.channel.id,
            {
                "author": message.author.display_name,
                "content": text or "[Attachment only]",
                "attachment": att_url,
                "time": time.time(),
            },
        )

    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        if not before.author or before.author.id == self.user.id:
            return
        old_text = (before.content or "").strip()
        new_text = (after.content or "").strip()
        if not old_text or old_text == new_text:
            return
        self._store_capped(
            self.edit_sniped_msgs,
            before.channel.id,
            {
                "author": before.author.display_name,
                "before": old_text[:300],
                "after": new_text[:300],
                "time": time.time(),
            },
        )

    async def on_command_error(self, ctx, error):
        if isinstance(error, commands.CommandNotFound):
            return
        self.last_error = f"CMD {ctx.command}: {type(error).__name__}: {str(error)[:120]}"
        BOT_STATUS["last_error"] = self.last_error
        self._sync_status_counters()
        print(f"[CMD ERROR] {ctx.command}: {type(error).__name__}: {error}", file=sys.stderr, flush=True)

    @tasks.loop(minutes=15)
    async def keep_online_loop(self):
        """Refreshes red DND status and prunes stale cooldown, lock, history, and typing caches."""
        try:
            if self.is_ready():
                await self.safe_call(lambda: self.change_presence(status=discord.Status.dnd), retries=2)

            now = time.time()
            for key in [k for k, ts in self.agent_cooldowns.items() if now - ts > 180]:
                self.agent_cooldowns.pop(key, None)
            for key in [k for k, lk in self.agent_locks.items() if not lk.locked() and k not in self.agent_cooldowns]:
                self.agent_locks.pop(key, None)
            for key in [k for k in self.agent_history if k not in self.agent_cooldowns and k not in self.agent_locks]:
                self.agent_history.pop(key, None)

            mono_now = time.monotonic()
            for key in [k for k, rec in self.slide_typing.items() if mono_now - rec[1] > 60.0]:
                self.slide_typing.pop(key, None)
            for cid in [
                c for c, lk in self.slide_locks.items()
                if not lk.locked() and self.slide_pending.get(c, 0) <= 0
            ]:
                self.slide_locks.pop(cid, None)
                self.slide_pending.pop(cid, None)

            self._sync_status_counters()
        except Exception as e:
            print(f"[KEEP ONLINE ERR] {type(e).__name__}: {e}", flush=True)

    # --- NON-BLOCKING ZERO-SKIP GUARD ENGINE (INSTANT LOCAL SHIELD + ASYNC AI SCAN) ---
    async def _delete_guarded_message(self, message: discord.Message):
        """Cancels any running animation on this exact message before deleting it."""
        if self.animate_current and self.animate_current[0].id == message.id:
            await self.stop_active_animation(restore=False)
        await self.safe_call(lambda: message.delete())

    async def _handle_guard_fast(self, message: discord.Message) -> tuple[bool, str]:
        """0ms local guard path: instant regex delete + zero-skip symbol/font edit."""
        text = message.content.strip()
        if not text:
            return False, text

        if INSTANT_BAN_REGEX.search(text):
            await self._delete_guarded_message(message)
            return True, ""

        current_text = text
        if self.guard_mode == "symbol":
            shielded = guard_symbol_shield_all(text)
        else:
            shielded = guard_heavy_symbol_font(text, preset=self.guard_font_preset)

        if shielded and shielded != text:
            edited = await self.safe_call(lambda: message.edit(content=shielded))
            if edited:
                current_text = shielded

        return False, current_text

    async def _handle_guard_async_scan(self, message: discord.Message, raw_text: str):
        """Background Groq Vision & text ban-risk scanner (never blocks on_message or ^animate)."""
        text = raw_text.strip()

        if message.attachments:
            for att in message.attachments:
                scan_url = get_scan_url(att)
                if scan_url and await groq_vision_unsafe(scan_url, text):
                    await self._delete_guarded_message(message)
                    return

        if text and (len(text) >= 14 or GUARD_AI_TRIGGER_RE.search(text)):
            verdict, _, _ = await groq_request("guard", GUARD_TEXT_SYSTEM, text[:300], max_tokens=8, temp=0.0)
            if verdict and verdict.upper().startswith("DELETE"):
                await self._delete_guarded_message(message)

    async def _process_own_message(self, message: discord.Message):
        """Runs fast local guard, spawns background AI scan, and starts ^animate without blocking."""
        raw_text = message.content
        final_text = raw_text

        if self.guard_mode != "off":
            deleted, final_text = await self._handle_guard_fast(message)
            if deleted:
                return
            self._spawn(self._handle_guard_async_scan(message, raw_text))

        if self.animate_enabled and raw_text.strip():
            await self.stop_active_animation()
            self.animate_task = self._spawn(
                self._run_font_morph_animation(message, raw_text, final_text)
            )

    # --- FORBID AI AGENT WORKER ---
    async def _maybe_handle_agent_swipe(self, message: discord.Message):
        """Resolves uncached swipe-replies in the background so old replies still trigger ^agent."""
        if not self.agent_enabled or not message.reference or not message.reference.message_id:
            return
        ref = await self.safe_call(
            lambda: message.channel.fetch_message(message.reference.message_id),
            retries=1,
        )
        if isinstance(ref, discord.Message) and ref.author.id == self.user.id:
            await self._process_agent_reply(message)

    async def _process_agent_reply(self, message: discord.Message):
        key = (message.channel.id, message.author.id)
        now = time.time()
        if now - self.agent_cooldowns.get(key, 0.0) < 3.0:
            return
        self.agent_cooldowns[key] = now

        lock = self.agent_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if not self.agent_enabled:
                return

            user_text = message.content.strip()
            user_text = re.sub(rf"<@!?{self.user.id}>", "", user_text)
            user_text = re.sub(r"@forbidking\b", "", user_text, flags=re.IGNORECASE)
            if self.user.name:
                user_text = re.sub(rf"@{re.escape(self.user.name)}\b", "", user_text, flags=re.IGNORECASE)
            user_text = user_text.strip() or "[pinged FORB1D or sent an attachment]"

            is_dm = isinstance(message.channel, discord.DMChannel)
            is_gc = isinstance(message.channel, discord.GroupChannel)
            if is_dm:
                where = "DM"
            elif is_gc:
                where = "GC"
            else:
                where = f"#{getattr(message.channel, 'name', 'chat')}"

            history = self.agent_history.get(key, [])
            system_msg = AGENT_SYSTEM_TEMPLATE.format(where=where, note=self.agent_note)
            messages = [{"role": "system", "content": system_msg}] + history[-4:] + [
                {"role": "user", "content": f"{message.author.display_name}: {user_text[:300]}"}
            ]

            await asyncio.sleep(random.uniform(0.6, 1.3))

            reply = None
            for attempt in range(2):
                await self.wait_rate_limit()
                try:
                    async with message.channel.typing():
                        reply, _, err = await groq_chat_messages("agent", messages, max_tokens=120, temp=0.75)
                        if not reply:
                            print(f"[AGENT ERROR] Groq failed: {err}", flush=True)
                            reply = (
                                f"Yo {message.author.display_name}, I'm FORBID AI AGENT — "
                                f"FORB1D is {self.agent_note} rn. Drop your message here and I'll pass it to him."
                            )
                        await asyncio.sleep(min(3.0, max(1.2, len(reply) * 0.025)))
                    break
                except discord.HTTPException as e:
                    if e.status == 429 and attempt == 0:
                        wait = _extract_retry_after(e, attempt) + random.uniform(0.3, 0.8)
                        if wait >= 5.0:
                            self.rate_limit_until = max(self.rate_limit_until, time.monotonic() + wait)
                        await asyncio.sleep(wait)
                        continue
                    return
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                    if attempt == 0:
                        await asyncio.sleep(1.5)
                        continue
                    return

            if not reply or not self.agent_enabled:
                return

            status_sc = to_small_caps(self.agent_note)
            quoted_lines = "\n".join(f"> {line}" for line in reply.splitlines() if line.strip())

            if is_dm or is_gc:
                final_reply = (
                    "-# ↪ Forwarded\n"
                    "> **◈ ꜰᴏʀʙɪᴅ ᴀɪ ᴀɢᴇɴᴛ**  `ᴀᴜᴛᴏ-ᴘɪʟᴏᴛ`\n"
                    "> ────────────────────\n"
                    f"{quoted_lines}\n"
                    "> \n"
                    f"> -# ꜱᴛᴀᴛᴜꜱ ▸ {status_sc}  •  ʟᴏɢɢᴇᴅ ꜰᴏʀ ꜰᴏʀʙ1ᴅ"
                )
            else:
                final_reply = (
                    "> **◈ ꜰᴏʀʙɪᴅ ᴀɪ ᴀɢᴇɴᴛ**  `ᴀᴜᴛᴏ-ᴘɪʟᴏᴛ`\n"
                    f"{quoted_lines}\n"
                    f"> *ꜱᴛᴀᴛᴜꜱ ▸ {status_sc}  •  ʟᴏɢɢᴇᴅ ꜰᴏʀ ꜰᴏʀʙ1ᴅ*"
                )

            sent = await self.safe_internal_reply(message, final_reply)
            if sent:
                self.agent_msg_ids.append(sent.id)

            updated = (history + [
                {"role": "user", "content": f"{message.author.display_name}: {user_text[:250]}"},
                {"role": "assistant", "content": reply[:250]},
            ])[-4:]
            self._store_capped(self.agent_history, key, updated, limit=20)

            if message.author.display_name not in self.agent_contacts:
                self.agent_contacts.append(message.author.display_name)
                if len(self.agent_contacts) > 20:
                    self.agent_contacts.pop(0)

    # --- BACKGROUND GROQ META-MUTATOR (RACE-SAFE, FAST & QUOTA-LIGHT) ---
    async def _evolve_roast_persona(self, target_id: int, last_opp_msg: str, should_persist: bool = False):
        slide = self.global_slides.get(target_id)
        if not slide:
            return
        used = slide.get("used_angles") or []
        past = " | ".join(used[-15:]) or "none"
        kw_counter = slide.get("opp_keywords_counter") or {}
        top_obs = sorted([w for w, c in kw_counter.items() if c >= 2], key=lambda w: -kw_counter[w])[:5]

        prompt = (
            f"Opponent's latest message: {last_opp_msg[:120]}\n"
            f"Opponent's recurring obsessions: {', '.join(top_obs) or 'none yet'}\n"
            f"Do NOT repeat ANY of these previous angles: {past}\n"
            "Invent a completely fresh, brutal, structured max-gaali Hinglish attack directive:"
        )
        new_angle, _, _ = await groq_request("roast", META_MUTATOR_SYSTEM, prompt, max_tokens=40, temp=0.75)
        slide = self.global_slides.get(target_id)
        if new_angle and slide is not None:
            clean_angle = new_angle.strip().strip('"').strip("'")[:190]
            slide["live_angle"] = clean_angle
            used_list = slide.setdefault("used_angles", [])
            used_list.append(clean_angle)
            if len(used_list) > 25:
                used_list.pop(0)
            if should_persist:
                await self.persist_state()

    async def _evolve_with_cleanup(self, target_id: int, last_opp_msg: str, should_persist: bool = False):
        try:
            await self._evolve_roast_persona(target_id, last_opp_msg, should_persist=should_persist)
        finally:
            s = self.global_slides.get(target_id)
            if s is not None:
                s["pending_evolve"] = False

    # --- GLOBAL AISLIDE STARTER & WORKER ---
    async def _start_aislide(self, ctx, ping_enabled: bool):
        target_map: dict[int, str] = {}
        for u in ctx.message.mentions:
            if u.id != self.user.id:
                target_map[u.id] = u.display_name

        no_mentions = re.sub(r"<@!?\d+>", "", ctx.message.content)
        url_match = URL_RE.search(no_mentions)
        direct_media_url = url_match.group(0).rstrip(">") if url_match else None

        no_urls = URL_RE.sub("", no_mentions)
        for raw_id in re.findall(r"\b\d{17,20}\b", no_urls):
            uid = int(raw_id)
            if uid != self.user.id and uid not in target_map:
                cached = self.get_user(uid)
                target_map[uid] = cached.display_name if cached else str(uid)

        att = ctx.message.attachments[0] if ctx.message.attachments else None
        if ctx.message.reference:
            ref = await self.safe_call(lambda: ctx.channel.fetch_message(ctx.message.reference.message_id), retries=2)
            if isinstance(ref, discord.Message):
                if not target_map and ref.author.id != self.user.id:
                    target_map[ref.author.id] = ref.author.display_name
                if att is None and not direct_media_url and ref.attachments:
                    att = ref.attachments[0]

        if not target_map:
            cmd_name = "^aislideping" if ping_enabled else "^aislide"
            return await self.flash_confirm(
                ctx.message, "USAGE", f"`{cmd_name} @user1 @user2` or User ID (attach optional PNG/MP4 or URL)"
            )

        media_url: str | None = direct_media_url
        media_file: str | None = None
        if not media_url and att:
            media_url = await mirror_to_catbox_zero_bw(att.url)
            if not media_url and att.size <= int(1.5 * 1024 * 1024):
                ext = os.path.splitext(att.filename)[1] or ".png"
                tmp_path = f"/tmp/dlx_media/{self.user.id}_{int(time.time() * 1000)}{ext}"
                saved = await self.safe_call(lambda: att.save(tmp_path), retries=2)
                if saved:
                    media_file = tmp_path

        old_replaced_files: set[str] = set()
        for uid, uname in target_map.items():
            existing = self.global_slides.get(uid)
            if existing:
                existing["name"] = uname
                existing["ping_enabled"] = ping_enabled
                if media_url or media_file:
                    if existing.get("media_file"):
                        old_replaced_files.add(existing["media_file"])
                    existing["media_url"] = media_url
                    existing["media_file"] = media_file
            else:
                self.global_slides[uid] = {
                    "name": uname,
                    "ping_enabled": ping_enabled,
                    "media_url": media_url,
                    "media_file": media_file,
                    "recent": [],
                    "last_bot_reply": 0.0,
                    "reply_count": 0,
                    "live_angle": "",
                    "used_angles": [],
                    "pending_evolve": False,
                    "god_queue": [],
                    "cadence_queue": [],
                    "attack_queue": [],
                    "opp_keywords_counter": {},
                    "opp_history": [],
                }

        if old_replaced_files:
            self._cleanup_unused_media(old_replaced_files)

        self._schedule_persist()

        added_names = ", ".join(target_map.values())
        total_locked = len(self.global_slides)
        if media_url:
            mode = "GLOBAL 0-BW MEDIA + PACK"
        elif media_file:
            mode = "GLOBAL MEDIA + PACK"
        else:
            mode = "GLOBAL PACK"
        ping_tag = "PING ON (@everyone/@here)" if ping_enabled else "NO PING"

        await self.flash_confirm(
            ctx.message,
            f"SLIDED • {mode}",
            f"Added `{added_names}` | Total locked globally: `{total_locked}` | `{ping_tag}`",
            delay=2.4,
            strip_attachments=True,
        )

    async def _process_aislide_reply(self, message: discord.Message, target_id: int, opp_delay: float = 2.0):
        ch_id = message.channel.id
        if self.slide_pending.get(ch_id, 0) >= 25:
            return

        self.slide_pending[ch_id] = self.slide_pending.get(ch_id, 0) + 1
        lock = self.slide_locks.setdefault(ch_id, asyncio.Lock())
        try:
            async with lock:
                slide = self.global_slides.get(target_id)
                if not slide:
                    return

                raw = message.content.strip()
                hdr_match = re.match(r"^(#{1,3})\s+(.*)$", raw, re.DOTALL)
                header_prefix = f"{hdr_match.group(1)} " if hdr_match else ""
                clean_msg = hdr_match.group(2).strip() if hdr_match else raw
                if not clean_msg:
                    clean_msg = "[sent an image/meme]"

                safe_opp_msg = INSTANT_BAN_REGEX.sub("[pathetic garbage]", clean_msg)

                alpha = [c for c in clean_msg if c.isalpha()]
                is_caps = len(alpha) >= 3 and (sum(1 for c in alpha if c.isupper()) / len(alpha)) >= 0.65

                kw_counter = slide.setdefault("opp_keywords_counter", {})
                current_msg_words = [
                    w for w in re.findall(r"[a-zA-Z0-9]{3,}", safe_opp_msg.lower())
                    if w not in STOPWORDS
                ]
                for w in current_msg_words:
                    if len(w) >= 4:
                        kw_counter[w] = kw_counter.get(w, 0) + 1
                if len(kw_counter) > 60:
                    top_50 = sorted(kw_counter.items(), key=lambda kv: -kv[1])[:50]
                    slide["opp_keywords_counter"] = dict(top_50)
                    kw_counter = slide["opp_keywords_counter"]

                battle_obsessions = sorted(
                    [w for w, c in kw_counter.items() if c >= 2],
                    key=lambda w: -kw_counter[w],
                )[:6]

                opp_hist = slide.setdefault("opp_history", [])
                earlier_callback = random.choice(opp_hist[:-1]) if len(opp_hist) >= 2 else ""
                opp_hist.append(safe_opp_msg[:120])
                if len(opp_hist) > 10:
                    opp_hist.pop(0)

                reply_count = slide.get("reply_count", 0)
                wc = len(safe_opp_msg.split())
                if reply_count > 0 and reply_count % 5 == 0:
                    len_guide = "DEVASTATING surgical one-liner (6 to 10 words MAX, 2-3 brutal gaaliyan, zero filler)"
                    max_tok = 65
                    temp = random.uniform(0.70, 0.78)
                elif reply_count > 0 and reply_count % 3 == 0:
                    len_guide = "escalating 3-sentence demolition (24 to 42 words), each sentence nastier than the last, ending in a knockout"
                    max_tok = 220
                    temp = random.uniform(0.84, 0.90)
                elif wc <= 5:
                    len_guide = "short & lethal punchline (9 to 15 words, tight structure)"
                    max_tok = 85
                    temp = random.uniform(0.78, 0.86)
                elif wc <= 18:
                    len_guide = f"medium brutal pack ({wc + 3} to {wc + 11} words, sharp rhythm)"
                    max_tok = 140
                    temp = random.uniform(0.78, 0.87)
                else:
                    len_guide = f"heavy multi-sentence pack ({min(wc, 35)} to {min(wc + 12, 48)} words)"
                    max_tok = 240
                    temp = random.uniform(0.80, 0.88)

                god_angle = pop_queue_item(slide, "god_queue", FORB1D_GOD_ANGLES)
                attack_mode = pop_queue_item(slide, "attack_queue", ATTACK_MODES)
                cadence = pop_queue_item(slide, "cadence_queue", ROAST_CADENCES)

                evolved = slide.get("live_angle") or ""
                if evolved:
                    slide["live_angle"] = ""
                live_angle = evolved or attack_mode

                cuss_sample = ", ".join(
                    random.sample(SHORT_CUSS, 1)
                    + random.sample(MID_CUSS, 2)
                    + random.sample(HEAVY_CUSS, 2)
                )

                banned_openers, banned_words = build_anti_repeat_banlist(slide["recent"])

                hijack_parts = []
                if current_msg_words:
                    hijack_parts.append(f"Current message words to mock: {', '.join(current_msg_words[:5])}.")
                if battle_obsessions:
                    hijack_parts.append(f"Their recurring battle obsessions (hit these nerves): {', '.join(battle_obsessions)}.")
                if earlier_callback:
                    hijack_parts.append(f"Earlier quote you can callback/humiliate: \"{earlier_callback}\".")
                hijack_hint = " ".join(hijack_parts) or "Mock how braindead, dry, and desperate their reply is."

                recent_tail = "\n".join(f"- {r}" for r in slide["recent"][-12:]) or "none"

                user_prompt = (
                    f"Opponent said: {safe_opp_msg[:280]}\n"
                    f"Attack structure: {attack_mode}\n"
                    f"Evolved angle: {live_angle}\n"
                    f"Delivery rhythm: {cadence}\n"
                    f"FORB1D god-metaphor (weave naturally): {god_angle}\n"
                    f"Personal nerve targeting: {hijack_hint}\n"
                    f"Weapon gaaliyan (place 3 to 5 of these with maximum raw sting — NO censoring, NO incoherent word-salad dump): {cuss_sample}\n"
                    f"Length: {len_guide} | Case: {'ALL CAPS' if is_caps else 'all lowercase'}\n"
                    f"BANNED 3-word openers: {banned_openers}\n"
                    f"BANNED repeated words: {banned_words}\n"
                    f"Do NOT repeat structure or punchlines from:\n{recent_tail}"
                )

                start_t = time.monotonic()
                await asyncio.sleep(min(1.2, max(0.35, opp_delay * 0.15)))

                final_text = None
                for attempt in range(2):
                    await self.wait_rate_limit()
                    try:
                        async with message.channel.typing():
                            roast, _, err = await groq_request(
                                "roast",
                                ROAST_CORE_SYSTEM,
                                user_prompt,
                                max_tokens=max_tok,
                                temp=temp,
                            )
                            if not roast:
                                print(f"[AISLIDE ERROR] Groq failed: {err}", flush=True)
                                return

                            slide = self.global_slides.get(target_id)
                            if not slide:
                                return

                            raw_roast = humanize_roast(roast)
                            raw_roast = INSTANT_BAN_REGEX.sub("chutiye", raw_roast).strip()
                            if not raw_roast:
                                return

                            slide["recent"].append(raw_roast)
                            if len(slide["recent"]) > 30:
                                slide["recent"].pop(0)

                            style_variant = random.choice(ROAST_STYLE_POOL)
                            styled_roast = style_roast_text(
                                raw_roast, force_caps=is_caps, style_variant=style_variant
                            )

                            ping = ""
                            if slide.get("ping_enabled") and random.random() < 0.35:
                                ping = random.choice(["@everyone ", "@here "])

                            media_suffix = f" [⠀]({slide['media_url']})" if slide.get("media_url") else ""
                            final_text = f"{header_prefix}{ping}{styled_roast}{media_suffix}"

                            remaining = opp_delay - (time.monotonic() - start_t)
                            if remaining > 0:
                                await asyncio.sleep(remaining)
                        break
                    except discord.HTTPException as e:
                        if e.status == 429 and attempt == 0:
                            wait = _extract_retry_after(e, attempt) + random.uniform(0.3, 0.8)
                            if wait >= 5.0:
                                self.rate_limit_until = max(self.rate_limit_until, time.monotonic() + wait)
                            await asyncio.sleep(wait)
                            continue
                        return
                    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                        if attempt == 0:
                            await asyncio.sleep(1.5)
                            continue
                        return

                slide = self.global_slides.get(target_id)
                if not final_text or not slide:
                    return

                fallback_file = None if slide.get("media_url") else slide.get("media_file")
                await self.safe_internal_reply(message, final_text, media_file=fallback_file)

                slide = self.global_slides.get(target_id)
                if not slide:
                    return
                slide["last_bot_reply"] = time.monotonic()
                slide["reply_count"] = slide.get("reply_count", 0) + 1

                should_evolve = (slide["reply_count"] == 1) or (slide["reply_count"] % 2 == 0)
                if should_evolve and not slide.get("pending_evolve"):
                    slide["pending_evolve"] = True
                    should_persist = (slide["reply_count"] % 4 == 0)
                    self._spawn(self._evolve_with_cleanup(target_id, safe_opp_msg, should_persist=should_persist))
        finally:
            self.slide_pending[ch_id] = max(0, self.slide_pending.get(ch_id, 1) - 1)

    # --- MESSAGE ROUTER ---
    async def on_message(self, message: discord.Message):
        # 1. Your own messages (completely non-blocking)
        if message.author.id == self.user.id:
            if message.content.startswith("^"):
                await self.process_commands(message)
                return

            if message.content in self.internal_outgoing or message.id in self.agent_msg_ids:
                return

            if self.guard_mode != "off" or (self.animate_enabled and message.content.strip()):
                self._spawn(self._process_own_message(message))
            return

        # 2. Multi-emoji ^autoreact (with universal auto-retry)
        react_map = self.active_reacts.get(message.channel.id)
        if react_map and message.author.id in react_map:
            emojis = list(react_map[message.author.id])

            async def _react_multi(msg: discord.Message, emj_list: list[str]):
                for emj in emj_list:
                    await asyncio.sleep(random.uniform(0.45, 0.85))
                    await self.safe_call(lambda e=emj: msg.add_reaction(e), retries=3)

            self._spawn(_react_multi(message, emojis))

        # 3. GLOBAL ^aislide / ^aislideping
        slide = self.global_slides.get(message.author.id)
        if slide:
            key = (message.channel.id, message.author.id)
            now = time.monotonic()
            rec = self.slide_typing.pop(key, None)

            if rec and (now - rec[1]) <= 15.0:
                opp_delay = now - rec[0]
            elif slide.get("last_bot_reply") and (now - slide["last_bot_reply"]) <= 20.0:
                opp_delay = now - slide["last_bot_reply"]
            else:
                opp_delay = max(1.4, len(message.content) * 0.05)

            opp_delay = max(1.2, min(opp_delay, 15.0))
            self._spawn(self._process_aislide_reply(message, message.author.id, opp_delay))
            return

        # 4. FORBID AI AGENT (^agent on)
        if self.agent_enabled and not message.author.bot:
            if isinstance(message.channel, discord.DMChannel):
                self._spawn(self._process_agent_reply(message))
                return

            is_pinged = any(u.id == self.user.id for u in message.mentions)
            low_content = (message.content or "").lower()
            uname = (self.user.name or "").lower()
            is_text_ping = "@forbidking" in low_content or (bool(uname) and f"@{uname}" in low_content)

            is_swipe_reply = False
            needs_ref_fetch = False
            if message.reference:
                if message.reference.message_id in self.agent_msg_ids:
                    is_swipe_reply = True
                elif isinstance(message.reference.resolved, discord.Message):
                    is_swipe_reply = (message.reference.resolved.author.id == self.user.id)
                elif message.reference.message_id:
                    needs_ref_fetch = True

            if is_pinged or is_text_ping or is_swipe_reply:
                self._spawn(self._process_agent_reply(message))
            elif needs_ref_fetch:
                self._spawn(self._maybe_handle_agent_swipe(message))

    # --- COMMANDS ---
    def _register_commands(self):
        @self.command()
        async def testai(ctx):
            """Hidden command — syncs live Groq models & tests a roast reply"""
            ok, sync_err = await sync_groq_models()
            if not ok:
                return await self.flash_confirm(ctx.message, "GROQ SYNC ERROR", f"`{sync_err[:180]}`", delay=8.0)

            res, model_used, err = await groq_request(
                "roast",
                ROAST_CORE_SYSTEM,
                "Opponent said: tu kon hai\nWrite a sharp 10-word raw Hinglish roast with 3 brutal gaaliyan flexing FORB1D as Bhagwan.",
                max_tokens=60,
                temp=0.82,
            )
            if res:
                await self.flash_confirm(
                    ctx.message,
                    f"GROQ LIVE • {model_used}",
                    f"Reply: `{style_roast_text(humanize_roast(res))}`\n> Pool: `{', '.join(ROAST_MODELS)}`\n> Guard: `{', '.join(GUARD_MODELS)}`\n> Vision: `{VISION_MODEL or 'None'}`",
                    delay=7.0,
                )
            else:
                await self.flash_confirm(ctx.message, "GROQ ERROR", f"`{err[:180]}`", delay=8.0)

        @self.command(aliases=["aiagent"])
        async def agent(ctx, action: str = "", *, note: str = ""):
            """^agent on [reason] | ^agent off — autonomous FORBID AI AGENT"""
            act = action.lower().strip()
            if act == "on":
                self.agent_enabled = True
                self.agent_note = note.strip() or "busy right now"
                self.agent_history.clear()
                self.agent_cooldowns.clear()
                self.agent_contacts.clear()
                self._schedule_persist()
                return await self.flash_confirm(
                    ctx.message,
                    "FORBID AI AGENT • ON",
                    f"Auto-pilot active in DMs & on `@forbidking` pings/replies (`{self.agent_note}`).",
                    delay=2.8,
                )

            if act in ("off", "stop"):
                self.agent_enabled = False
                contacts = ", ".join(self.agent_contacts[:8]) if self.agent_contacts else "no one"
                self.agent_history.clear()
                self.agent_locks.clear()
                self.agent_cooldowns.clear()
                self.agent_contacts.clear()
                self._schedule_persist()
                return await self.flash_confirm(
                    ctx.message,
                    "FORBID AI AGENT • OFF",
                    f"Agent stopped. Messaged while away: `{contacts}`",
                    delay=4.5,
                )

            state = f"ON (`{self.agent_note}`)" if self.agent_enabled else "OFF"
            await self.flash_confirm(
                ctx.message,
                f"FORBID AI AGENT • {state}",
                "Use `^agent on [optional reason]` or `^agent off`.",
                delay=3.5,
            )

        @self.command()
        async def aislide(ctx):
            """^aislide @u1 @u2 [optional URL/attachment] — Global Hinglish packer WITHOUT mass pings"""
            await self._start_aislide(ctx, ping_enabled=False)

        @self.command()
        async def aislideping(ctx):
            """^aislideping @u1 @u2 [optional URL/attachment] — Global Hinglish packer WITH occasional pings"""
            await self._start_aislide(ctx, ping_enabled=True)

        @self.command()
        async def unaislide(ctx):
            """^unaislide (clears ALL global targets) or ^unaislide @user (removes specific target)"""
            if not self.global_slides:
                return await self.flash_confirm(ctx.message, "UNSLIDED", "No active global targets.")

            remove_ids: set[int] = {u.id for u in ctx.message.mentions if u.id != self.user.id}
            no_mentions = re.sub(r"<@!?\d+>", "", ctx.message.content)
            for raw_id in re.findall(r"\b\d{17,20}\b", no_mentions):
                remove_ids.add(int(raw_id))

            files_to_check: set[str] = set()
            if remove_ids:
                removed_names = []
                for uid in remove_ids:
                    removed = self.global_slides.pop(uid, None)
                    if removed:
                        removed_names.append(removed["name"])
                        if removed.get("media_file"):
                            files_to_check.add(removed["media_file"])
                self.slide_typing = {k: v for k, v in self.slide_typing.items() if k[1] not in remove_ids}
                self._cleanup_unused_media(files_to_check)
                self._schedule_persist()
                if not removed_names:
                    return await self.flash_confirm(ctx.message, "UNSLIDED", "Mentioned user(s) weren't locked.")
                return await self.flash_confirm(
                    ctx.message,
                    "TARGET REMOVED",
                    f"Removed `{', '.join(removed_names)}` | Still locked: `{len(self.global_slides)}`",
                )

            for entry in self.global_slides.values():
                if entry.get("media_file"):
                    files_to_check.add(entry["media_file"])
            self.global_slides.clear()
            self.slide_typing.clear()
            self.slide_pending.clear()
            self.slide_locks.clear()
            self._cleanup_unused_media(files_to_check)
            self._schedule_persist()
            await self.flash_confirm(ctx.message, "UNSLIDED ALL", "All global targets and media cleared.")

        @self.command()
        async def autoreact(ctx, *args):
            """^autoreact @u1 @u2 <emoji1> <emoji2>... (single or multiple emojis in any order)"""
            emoji_list = [a.strip() for a in args if a.strip() and not re.fullmatch(r"<@!?\d+>", a.strip())]
            seen = set()
            unique_emojis = []
            for e in emoji_list:
                if e not in seen:
                    seen.add(e)
                    unique_emojis.append(e)
            unique_emojis = unique_emojis[:5]

            if not unique_emojis:
                return await self.flash_confirm(ctx.message, "USAGE", "`^autoreact @user1 @user2 💀 🔥`")

            targets = {u.id for u in ctx.message.mentions if u.id != self.user.id}
            if not targets and ctx.message.reference:
                ref = await self.safe_call(lambda: ctx.channel.fetch_message(ctx.message.reference.message_id), retries=2)
                if isinstance(ref, discord.Message) and ref.author.id != self.user.id:
                    targets.add(ref.author.id)

            if not targets:
                return await self.flash_confirm(ctx.message, "ERROR", "Mention `@user` or reply to their message.")

            react_map = self.active_reacts.setdefault(ctx.channel.id, {})
            for uid in targets:
                react_map[uid] = unique_emojis

            emj_display = " ".join(unique_emojis)
            await self.flash_confirm(
                ctx.message, "AUTOREACT ON", f"Reacting {emj_display} on {len(targets)} target(s)."
            )

        @self.command()
        async def unautoreact(ctx):
            """^unautoreact (clears channel) or ^unautoreact @user"""
            react_map = self.active_reacts.get(ctx.channel.id)
            if not react_map:
                return await self.flash_confirm(ctx.message, "AUTOREACT", "Nothing active in this chat.")

            if ctx.message.mentions:
                for u in ctx.message.mentions:
                    react_map.pop(u.id, None)
                if not react_map:
                    self.active_reacts.pop(ctx.channel.id, None)
                return await self.flash_confirm(ctx.message, "AUTOREACT UPDATED", "Removed mentioned user(s).")

            self.active_reacts.pop(ctx.channel.id, None)
            await self.flash_confirm(ctx.message, "AUTOREACT OFF", "Cleared all targets in this chat.")

        @self.command()
        async def animate(ctx, *, text: str = None):
            """^animate — live font-morph animation (9 fonts every 2.0-2.5s) on your latest message"""
            self.animate_enabled = True
            self._schedule_persist()
            await self.flash_confirm(
                ctx.message, "ANIMATE ON", "Your latest message morphs across 9 sleek fonts every 2.0–2.5s."
            )
            if text:
                await self.safe_call(lambda: ctx.send(text), retries=3)

        @self.command()
        async def unanimate(ctx):
            """^unanimate — stops all active font animations cleanly"""
            self.animate_enabled = False
            await self.stop_active_animation()
            self._schedule_persist()
            await self.flash_confirm(ctx.message, "ANIMATE OFF", "All font animations stopped cleanly.")

        @self.command()
        async def aura(ctx, *, text: str):
            """^aura <text> — crisp luxury framed typographic drop (safe <=900 chars)"""
            safe_text = text.strip()[:900]
            styled_main = apply_font_preserving_specials(safe_text, "bolditalic")
            styled_sub = to_small_caps(safe_text)
            formatted = f"> ◈  {styled_main}  ◈\n> -# {styled_sub}"
            await self.safe_call(lambda: ctx.message.edit(content=formatted), retries=3)

        @self.command()
        async def guard(ctx, mode: str = "symbol", preset: str = "sym"):
            """
            ^guard                       -> Zero-Skip Symbol Shield on every message + async AI ban/media delete
            ^guard font                  -> Heavy symbols-as-text font on every message + async AI ban/media delete
            ^guard font [preset|mix]     -> Optional font preset (sym, bold, bolditalic, smallcaps, serif, mono, mix)
            """
            m = mode.lower().strip()
            valid_presets = set(FONT_TABLES.keys()) | {"mix"}

            if m in ("font", "fonts", "style"):
                self.guard_mode = "font"
                p = preset.lower().strip()
                self.guard_font_preset = p if p in valid_presets else "sym"
                self._schedule_persist()
                sample = guard_heavy_symbol_font("forbid guard on", preset=self.guard_font_preset)
                await self.flash_confirm(
                    ctx.message,
                    f"GUARD FONT ({self.guard_font_preset.upper()})",
                    f"Heavy symbol-text active on every msg: {sample}",
                )
            elif m in valid_presets:
                self.guard_mode = "font"
                self.guard_font_preset = m
                self._schedule_persist()
                sample = guard_heavy_symbol_font("forbid guard on", preset=m)
                await self.flash_confirm(
                    ctx.message,
                    f"GUARD FONT ({m.upper()})",
                    f"Active on every msg: {sample}",
                )
            else:
                self.guard_mode = "symbol"
                self._schedule_persist()
                sample = guard_symbol_shield_all("forbid guard on")
                await self.flash_confirm(
                    ctx.message,
                    "GUARD ON (ZERO-SKIP SYMBOL SHIELD)",
                    f"Every single message shielded: {sample}",
                )

        @self.command()
        async def unguard(ctx):
            """^unguard — disables guard"""
            self.guard_mode = "off"
            self._schedule_persist()
            await self.flash_confirm(ctx.message, "GUARD OFF", "Account guard stopped.")

        @self.command()
        async def snipe(ctx):
            """^snipe — shows the last deleted message in this channel"""
            data = self.sniped_msgs.get(ctx.channel.id)
            if not data:
                return await self.flash_confirm(ctx.message, "SNIPE", "Nothing deleted in this chat recently.")

            body = f"**{data['author']}** ({format_ago(data['time'])} ago):\n> {data['content']}"
            if data["attachment"]:
                body += f"\n> Media: {data['attachment']}"
            await self.flash_confirm(ctx.message, "SNIPED", body, delay=10.0)

        @self.command(aliases=["esnipe"])
        async def editsnipe(ctx):
            """^editsnipe — shows the last edited message (before & after) in this channel"""
            data = self.edit_sniped_msgs.get(ctx.channel.id)
            if not data:
                return await self.flash_confirm(ctx.message, "EDITSNIPE", "Nothing edited in this chat recently.")

            body = (
                f"**{data['author']}** ({format_ago(data['time'])} ago):\n"
                f"> **Before:** {data['before']}\n"
                f"> **After:** {data['after']}"
            )
            await self.flash_confirm(ctx.message, "EDIT SNIPED", body, delay=10.0)

        @self.command()
        async def vc(ctx, raw_channel: str):
            """^vc <channel_id> — stays in VC 24/7 with capped auto-rejoin"""
            digits = re.sub(r"\D", "", raw_channel)
            if not digits:
                return await self.flash_confirm(ctx.message, "ERROR", "Pass a valid VC ID.")
            ch_id = int(digits)
            ch = self.get_channel(ch_id)
            if ch is None:
                ch = await self.safe_call(lambda: self.fetch_channel(ch_id), retries=2)
                if not ch or ch is True:
                    return await self.flash_confirm(ctx.message, "ERROR", "VC not found.")

            guild_id = ch.guild.id if hasattr(ch, "guild") and ch.guild else None
            self.vc_target = (guild_id, ch_id)
            self._vc_attempts = 0
            await self.join_vc_raw(guild_id, ch_id)
            self._spawn(self.save_vc_state_note(self.vc_target))
            self._schedule_persist()
            await self.flash_confirm(
                ctx.message, "VC LOCKED", f"Connected to `{ch_id}` 24/7 (auto-rejoin saved)."
            )

        @self.command()
        async def unvc(ctx):
            """^unvc — disconnects from locked VC and clears auto-rejoin"""
            guild_id = self.vc_target[0] if self.vc_target else None
            self.vc_target = None
            self._vc_attempts = 0
            self._spawn(self.save_vc_state_note(None))
            self._schedule_persist()
            if guild_id is not None:
                await self.join_vc_raw(guild_id, None)
            await self.flash_confirm(ctx.message, "UNVC", "Disconnected and auto-rejoin cleared.")

        @self.command()
        async def purge(ctx, amount: int = 10):
            """^purge <amount> — deletes your exact last N messages/images safely"""
            amount = max(1, min(amount, 200))
            await self.safe_call(lambda: ctx.message.delete(), retries=2)
            deleted = 0
            try:
                async for msg in ctx.channel.history(limit=min(amount * 5, 1000)):
                    if deleted >= amount:
                        break
                    if msg.author.id == self.user.id:
                        res = await self.safe_call(lambda m=msg: m.delete(), retries=3)
                        if res:
                            deleted += 1
                        await asyncio.sleep(random.uniform(0.65, 1.05))
            except discord.HTTPException:
                pass

        @self.command(name="help")
        async def help_cmd(ctx):
            """^help — forwarded card in DMs/GCs, clean quote panel in servers"""
            prefix = "-# ↪ Forwarded\n" if self._is_dm_or_gc(ctx.channel) else ""
            panel = (
                f"{prefix}> **◈ ꜰᴏʀʙ1ᴅ ᴅᴇʟᴜxᴇ ᴘᴀɴᴇʟ (`^`)**\n"
                "> ────────────────────\n"
                "> **^agent on `[reason]`** / **^agent off** — FORBID AI AGENT (auto-replies in DMs, or on ping/reply in servers & GCs)\n"
                "> **^aislide @u1 @u2 `[url]`** — Global max-cuss Hinglish packer (normal text + light symbols; 0-BW media)\n"
                "> **^aislideping @u1 @u2 `[url]`** — Same global packer with occasional `@everyone`/`@here`\n"
                "> **^unaislide `[@user]`** — Clear all global targets (or pass `@user` to remove one)\n"
                "> **^autoreact @u1 @u2 `<emoji1>` `<emoji2>`** / **^unautoreact** — Multi-emoji auto-react on targeted users\n"
                "> **^animate** / **^unanimate** — Morphs your latest message across 9 sleek fonts every 2.0–2.5s\n"
                "> **^aura `<text>`** — Luxury framed typographic display drop (mobile & PC)\n"
                "> **^guard** — Zero-skip symbol shield on every message + async AI ban/media delete\n"
                "> **^guard font `[sym|bold|bolditalic|smallcaps|serif|mono|mix]`** — Heavy symbols-as-text font on every message\n"
                "> **^unguard** — Turn off guard\n"
                "> **^snipe** / **^editsnipe** — Reveal last deleted or edited message in this chat\n"
                "> **^vc `<channel_id>`** / **^unvc** — 24/7 zero-bandwidth VC lock with capped auto-rejoin\n"
                "> **^purge `<amount>`** — Delete your last messages/images in this server, DM, or GC"
            )
            edited = await self.safe_call(lambda: ctx.message.edit(content=panel), retries=3)
            await asyncio.sleep(15.0 if edited else 1.0)
            await self.safe_call(lambda: ctx.message.delete(), retries=2)


# --- ULTRA-LOW-BANDWIDTH RENDER KEEP-ALIVE + UNIVERSAL STARTUP AUTO-RETRY ---
async def health_check(_):
    # Always 200 OK (2 bytes) so Render deploy & UptimeRobot stay alive during Discord 429 cooldowns
    return web.Response(text="OK")


async def status_check(_):
    ready_count = len(BOT_STATUS["ready_ids"])
    accounts = list(BOT_STATUS.get("accounts", {}).values())
    primary = accounts[0] if accounts else {}
    http_code = 200 if ready_count > 0 else 503
    return web.json_response(
        {
            "status": "OK" if ready_count > 0 else "DEGRADED",
            "ready": f"{ready_count}/{BOT_STATUS['total']}",
            "user": primary.get("user", "none"),
            "slides": sum(a.get("slides", 0) for a in accounts),
            "guard": primary.get("guard", "off"),
            "agent": any(a.get("agent", False) for a in accounts),
            "vc": primary.get("vc"),
            "accounts": accounts,
            "persistence": BOT_STATUS["persistence"],
            "err": BOT_STATUS["last_error"],
        },
        status=http_code,
    )


async def global_gc_loop():
    while True:
        await asyncio.sleep(1200)
        gc.collect()


async def run_bot(token: str):
    retry_delay = 45
    while True:
        bot = DeluxeBot()
        try:
            await bot.start(token)
            return
        except discord.LoginFailure as e:
            BOT_STATUS["last_error"] = f"LoginFailure: {str(e)[:120]}"
            print(f"[!] Invalid token (not retrying): {e}", file=sys.stderr, flush=True)
            return
        except discord.HTTPException as e:
            if e.status == 429 or e.status >= 500:
                wait = retry_delay if e.status == 429 else 20
                BOT_STATUS["last_error"] = f"HTTP {e.status} — auto-retrying in {wait}s"
                print(
                    f"[AUTO-RETRY] Startup HTTP {e.status}. Retrying in {wait}s...",
                    file=sys.stderr,
                    flush=True,
                )
                try:
                    await bot.close()
                except Exception:
                    pass
                await asyncio.sleep(wait)
                if e.status == 429:
                    retry_delay = min(retry_delay + 45, 300)
                continue
            BOT_STATUS["last_error"] = f"HTTP {e.status}: {str(e)[:120]}"
            print(f"[!] Bot HTTP error: {e}", file=sys.stderr, flush=True)
            return
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            BOT_STATUS["last_error"] = f"Network error ({type(e).__name__}) — retrying in 20s"
            print(f"[AUTO-RETRY] Network drop: {e}. Retrying in 20s...", file=sys.stderr, flush=True)
            try:
                await bot.close()
            except Exception:
                pass
            await asyncio.sleep(20)
            continue
        except Exception as e:
            BOT_STATUS["last_error"] = f"{type(e).__name__}: {str(e)[:160]}"
            print(f"[!] Bot start failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            traceback.print_exc(file=sys.stderr)
            try:
                await bot.close()
            except Exception:
                pass
            await asyncio.sleep(30)
            continue


async def main():
    global http_session, sync_lock
    sync_lock = asyncio.Lock()
    connector = aiohttp.TCPConnector(
        limit=50,
        limit_per_host=20,
        ttl_dns_cache=600,
        keepalive_timeout=60,
        enable_cleanup_closed=True,
    )
    http_session = aiohttp.ClientSession(connector=connector)

    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_get("/status", status_check)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    print(f"[WEB] Listening on port {PORT}", flush=True)

    await sync_groq_models()

    tokens = [t.strip() for t in RAW_TOKENS.split(",") if t.strip()]
    BOT_STATUS["total"] = len(tokens)
    if not tokens:
        BOT_STATUS["last_error"] = "DISCORD_TOKENS is empty"
        raise RuntimeError("Missing DISCORD_TOKENS environment variable")

    asyncio.create_task(global_gc_loop())
    await asyncio.gather(*(run_bot(t) for t in tokens))

    # Brief window to inspect /status (503) before exiting so Render restarts cleanly
    print("[FATAL] All bot runners exited. Restarting container in 20s...", file=sys.stderr, flush=True)
    await asyncio.sleep(20)
    raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
