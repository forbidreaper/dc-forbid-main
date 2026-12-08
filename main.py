import asyncio
import gc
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

# --- ONLY 2 ENV VARIABLES NEEDED ---
RAW_TOKENS = os.getenv("DISCORD_TOKENS", "").strip().strip('"').strip("'")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip().strip('"').strip("'")
PORT = int(os.getenv("PORT", 8080))

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"
GROQ_HEADERS = {
    "Authorization": f"Bearer {GROQ_API_KEY}",
    "Content-Type": "application/json",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}

# Populated live from your Groq account on startup (zero 404s)
ROAST_MODELS: list[str] = []
GUARD_MODELS: list[str] = []
VISION_MODEL: str = ""

NON_CHAT_FILTERS = (
    "whisper", "tts", "playai", "orpheus", "guard", "safeguard",
    "embed", "moderation", "audio", "compound"
)
VISION_HINTS = ("qwen3.8", "vision", "vl", "muse-spark", "scout", "maverick", "pixtral")

os.makedirs("/tmp/dlx_media", exist_ok=True)
http_session: aiohttp.ClientSession | None = None
sync_lock: asyncio.Lock | None = None

BOT_STATUS = {
    "ready_ids": set(),
    "total": 0,
    "user": "none",
    "last_error": "connecting...",
}


# --- PROMPTS & VARIETY ENGINE ---
ROAST_STYLES = [
    "Delhi street aggression — shred how pathetic their last message was",
    "Mumbai tapori sarcasm — laugh at them like they are a walking meme",
    "ice-cold disrespect — treat them like a completely irrelevant NPC",
    "attack their IQ and typing — say their brain lags on 2G network",
    "mock their crying and desperate attention-seeking energy in chat",
    "treat them like a loud 10-year-old trying way too hard to act tough",
    "twist their exact words back on them with ruthless deadpan disrespect",
    "chaotic Hinglish roast-battle packing straight at their ego",
    "laugh at their comeback like the weakest airball in server history",
    "call out how hard they are sweating just to drop mid replies",
    "act disgusted that anyone had to read what they just typed",
    "humiliate them for getting cooked live in front of the entire chat",
]

HINGLISH_PACK_SYSTEM = (
    "You are a ruthless Indian Discord roast-battle champion writing comebacks in raw Delhi/Mumbai Hinglish.\n"
    "STRICT RULES:\n"
    "1. Sound 100% like a real human teenager packing in Discord chat — zero robotic tone, zero politeness, no quotes, no hashtags.\n"
    "2. Never reuse boring AI cliches like 'bro really thought' or 'who let bro cook'. Every single line must feel completely new.\n"
    "3. Directly mock what the opponent just typed so it gets straight on their nerves.\n"
    "4. Write clean, readable normal letters (do NOT spam @, $, *, 0, or gibberish symbols — styling is applied automatically).\n"
    "5. Mix natural Indian street Hinglish slang (abe, chup kar, nikal, aukaat, rona band kar, shakal dekh, "
    "dimag ghutno mein, bhai tu rehne de, nalla, chapri, bakwas, clown, 2g brain, airball, cope).\n"
    "6. Follow the EXACT requested length and casing (ALL CAPS or lowercase). Output ONLY the roast line."
)

AGENT_SYSTEM_TEMPLATE = (
    "You are **FORBID AI AGENT**, the personal autonomous AI assistant speaking through FORB1D's (@forbidking) Discord account while he is busy.\n"
    "Context: Replying inside {where}. FORB1D's status: {note}.\n"
    "RULES:\n"
    "1. Clearly let them know you are FORBID AI AGENT and that FORB1D is busy right now (especially on your first reply to them).\n"
    "2. Chat smoothly, naturally, and confidently in the same language/vibe they use (English or casual Hinglish).\n"
    "3. Keep replies short and punchy (1 to 3 short sentences max, Discord chat style — never write essays).\n"
    "4. Ask what they need or take their message, and reassure them you will pass it straight to FORB1D as soon as he is back.\n"
    "5. Never reveal private info, passwords, or agree to trades/money/suspicious links on FORB1D's behalf."
)

GUARD_TEXT_SYSTEM = (
    "You are a strict Discord account ban-risk scanner analyzing the user's own chat message.\n"
    "Return ONLY ONE word:\n"
    "1. DELETE — ONLY if it contains extreme instant-ban violations (doxxing, CSAM, terrorism, self-harm/kys, explicit real-world murder threats).\n"
    "2. SAFE — for everything else (normal chat, slang, arguments, profanity)."
)

GUARD_MEDIA_SYSTEM = (
    "Inspect this image/video frame and caption for Discord account ban risk. "
    "Reply UNSAFE only for explicit NSFW/nudity, extreme gore, self-harm, hate symbols, or illegal content. "
    "Otherwise reply SAFE. Output ONLY one word: SAFE or UNSAFE."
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

# Heavy symbols-as-text font table (default for ^guard font — universal rendering, zero tofu, uses † for t)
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

# 9 sleek, non-cringe fonts rotated every 2.0-2.5s by ^animate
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

# ^guard symbol shield map (uses † for t instead of 7)
GUARD_SYMBOL_MAP = {
    "a": "@", "c": "¢", "e": "3", "i": "1", "o": "0",
    "s": "$", "t": "†", "u": "*", "x": "×", "y": "¥",
}

# Light symbol map for ^aislide
AISLIDE_SYMBOL_MAP = {
    "a": "@", "e": "3", "i": "1", "o": "0", "s": "$", "t": "†", "u": "*",
}

PROTECT_WORDS = {
    "fuck", "fucking", "fucker", "fucked", "bitch", "bitches", "shit", "shitty",
    "ass", "asshole", "dick", "cock", "pussy", "bastard", "slut", "whore", "cunt",
    "retard", "retarded", "idiot", "stupid", "dumb", "loser", "clown", "trash",
    "chutiya", "chutiye", "chut", "bsdk", "bhosdike", "bhosda", "madarchod", "mc",
    "behenchod", "bhenchod", "bc", "gaand", "gand", "gandu", "lodu", "laude",
    "lauda", "randi", "harami", "kamina", "kamine", "kutta", "kutte", "suar",
    "saala", "sala", "aukaat", "aukat", "tatti", "jhant", "jhaant", "bakchod",
    "bakchodi", "chinal", "chakka", "hijda", "nalla", "chhapri", "chapri",
    "bakwas", "shakal", "nikal", "chup", "rona", "dimag", "dimaag", "pagal",
    "gadha", "bewakoof", "khatam", "barbaad", "airball", "cooked", "cope"
}

INSTANT_BAN_REGEX = re.compile(
    r"\b(kys|kill\s*your\s*self|n[i1!|]+g+[e3a@]+r*s*|f[a@4]+g+[o0]+t+s*|c+p+|doxx)\b",
    re.IGNORECASE,
)

ROOT_BAD_REGEX = re.compile(
    r"(f+u+c+k+\w*|b+i+t+c+h+\w*|s+h+i+t+\w*|a+s+s+h+o+l+e+\w*|w+h+o+r+e+\w*|s+l+u+t+\w*|"
    r"r+e+t+a+r+d+\w*|c+u+n+t+\w*|p+u+s+s+y+\w*|b+a+s+t+a+r+d+\w*|"
    r"b+s+d+k+\w*|b+h+o+s+d+\w*|m+a+d+a+r+c+h+o+d+\w*|b+e*h+e*n+c+h+o+d+\w*|"
    r"c+h+u+t+i+y+\w*|g+a+n+d+u+\w*|l+o+d+u+\w*|l+a+u+d+\w*|r+a+n+d+i+\w*|"
    r"h+a+r+a+m+i+\w*|k+a+m+i+n+[ae]+\w*|k+u+t+t+[ae]+\w*|j+h+a+n+t+\w*|"
    r"c+h+i+n+a+l+\w*|t+a+t+t+i+\w*|b+a+k+c+h+o+d+\w*|"
    r"\b(mc|bc|chut|gand|gaand|dick|cock|ass|suar)\b)",
    re.IGNORECASE,
)

SPECIAL_TOKEN_RE = re.compile(
    r"^(https?://|www\.|<@!?|<#|<a?:|@everyone$|@here$\vert{}#{1,3}$|```)",
    re.IGNORECASE,
)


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
    """^guard (Zero-Skip Symbol Shield): edits EVERY message using readable symbols + invisible breaks."""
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
    """^guard font (Heavy Symbols-as-Text Font): converts EVERY letter & digit into heavy symbol glyphs."""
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


def _symbolize_token_aislide(tok: str, max_swaps: int, font_table: dict[int, str]) -> str:
    """Light symboling (1-2 clean swaps using @/3/1/0/$/†/*, never 7) + bold font + zero-width break."""
    chars = list(tok)
    out = []
    swaps = 0
    for idx, ch in enumerate(chars):
        rep = AISLIDE_SYMBOL_MAP.get(ch.lower())
        if rep is not None and swaps < max_swaps and idx > 0:
            out.append(rep)
            swaps += 1
        else:
            out.append(ch.translate(font_table))
        if idx == 0 and len(chars) >= 3:
            out.append("\u200b")

    res = "".join(out)
    if swaps == 0 and any(c.isalpha() for c in tok) and len(chars) >= 3:
        first = chars[0].translate(font_table)
        rest = "".join(c.translate(font_table) for c in chars[2:])
        res = f"{first}\u200b*{rest}"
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


def style_roast_text(text: str, force_caps: bool = False) -> str:
    """Sleek Math Sans-Serif roast with light symboling (1-2 swaps on punch words, uses † for t)."""
    if force_caps:
        text = text.upper()

    sans_tbl = FONT_TABLES["sans"]
    bold_tbl = FONT_TABLES["bold"]
    out_lines = []

    for line in text.split("\n"):
        tokens = line.split(" ")
        styled_tokens = []
        sym_applied = 0

        for tok in tokens:
            low = tok.lower()
            if low in ("@everyone", "@here"):
                styled_tokens.append(low)
                continue
            if not tok or SPECIAL_TOKEN_RE.match(tok):
                styled_tokens.append(tok)
                continue

            if _is_risky_token(tok):
                styled_tokens.append(_symbolize_token_aislide(tok, max_swaps=2, font_table=bold_tbl))
                sym_applied += 1
            else:
                styled_tokens.append(tok.translate(sans_tbl))

        if sym_applied < 2:
            candidates = [
                i for i, t in enumerate(tokens)
                if len(re.sub(r"[^a-zA-Z]", "", t)) >= 4
                and not SPECIAL_TOKEN_RE.match(t)
                and not _is_risky_token(t)
            ]
            random.shuffle(candidates)
            for idx in candidates[: (2 - sym_applied)]:
                styled_tokens[idx] = _symbolize_token_aislide(tokens[idx], max_swaps=1, font_table=bold_tbl)

        out_lines.append(" ".join(styled_tokens))

    return "\n".join(out_lines)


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
    """Safely extracts Discord's Retry-After delay (clamped to 1.5s–60s)."""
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


# --- LIVE GROQ MODEL AUTO-SYNC & AUTO-RETRY REQUEST ENGINE ---
async def sync_groq_models() -> tuple[bool, str]:
    global ROAST_MODELS, GUARD_MODELS, VISION_MODEL
    if not GROQ_API_KEY:
        return False, "GROQ_API_KEY env var is missing/empty"
    if not http_session or http_session.closed:
        return False, "HTTP session not initialized"

    assert sync_lock is not None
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
                            m["id"] for m in data.get("data", [])
                            if m.get("id") and m.get("active", True)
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
            if "qwen3.8" in m:
                return 0
            if "gpt-oss-120b" in m:
                return 1
            if "gpt-oss-20b" in m:
                return 2
            if "70b" in m or "qwen" in m:
                return 3
            return 4

        def guard_rank(mid: str) -> int:
            m = mid.lower()
            if "qwen3.8" in m:
                return 0
            if "gpt-oss-20b" in m:
                return 1
            if "gpt-oss-120b" in m:
                return 2
            return 3

        ROAST_MODELS = sorted(chat_models, key=roast_rank)[:4]
        GUARD_MODELS = sorted(chat_models, key=guard_rank)[:3]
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
    if "qwen3.8" in m or "qwen3" in m:
        payload["reasoning_effort"] = "none"
        payload["max_completion_tokens"] = max_out
        if is_roast:
            payload["presence_penalty"] = 1.2
    elif "gpt-oss" in m:
        payload["reasoning_effort"] = "low"
        payload["max_completion_tokens"] = max(max_out + 280, 420)
    else:
        payload["max_completion_tokens"] = max_out
    return payload


async def groq_chat_messages(
    mode: str,
    messages: list[dict],
    max_tokens: int = 120,
    temp: float = 0.85,
) -> tuple[str | None, str, str]:
    models = ROAST_MODELS if mode in ("roast", "agent") else GUARD_MODELS
    if not models:
        ok, err = await sync_groq_models()
        if not ok:
            return None, "", err
        models = ROAST_MODELS if mode in ("roast", "agent") else GUARD_MODELS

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
                        if mode == "roast" and low.startswith(("i cannot", "i can't", "sorry, i", "as an ai", "i apologize")):
                            last_err = f"Refusal on {model}"
                            print(f"[GROQ REFUSAL] {model}: {text[:90]}", flush=True)
                            break
                        return text, model, ""
                    else:
                        body = (await resp.text())[:220].replace("\n", " ")
                        last_err = f"HTTP {resp.status} ({model}): {body}"
                        print(f"[GROQ ERROR] {last_err}", flush=True)
                        if resp.status == 401:
                            return None, model, "HTTP 401 Invalid GROQ_API_KEY"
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
    temp: float = 0.9,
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
        super().__init__(
            command_prefix="^",
            self_bot=True,
            help_command=None,
            case_insensitive=True,
            chunk_guilds_at_startup=False,  # Cuts ~80% Gateway bandwidth
            max_messages=40,                # Prevents RAM creep / OOM
        )
        # Universal 429 cooldown tracker across all commands
        self.rate_limit_until: float = 0.0

        # GLOBAL cross-server slide registry (persists across hours/servers until ^unaislide):
        # {user_id: {"name": str, "ping_enabled": bool, "media": str | None, "recent": list[str], "last_bot_reply": float}}
        self.global_slides: dict[int, dict] = {}
        self.slide_locks: dict[int, asyncio.Lock] = {}
        self.slide_pending: dict[int, int] = {}
        self.slide_typing: dict[tuple[int, int], list[float]] = {}

        self.active_reacts: dict[int, dict[int, list[str]]] = {}
        self.vc_target: tuple[int | None, int] | None = None
        self._vc_loaded: bool = False

        # Guard state: "off", "symbol" (^guard), or "font" (^guard font)
        self.guard_mode: str = "off"
        self.guard_font_preset: str = "sym"

        # Reference-counted tracker so ^guard / ^animate never hijack ^agent or ^aislide replies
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
        self.agent_msg_ids: deque[int] = deque(maxlen=120)
        self.agent_contacts: list[str] = []

        # Snipe / EditSnipe caches (capped at 50 channels)
        self.sniped_msgs: dict[int, dict] = {}
        self.edit_sniped_msgs: dict[int, dict] = {}

        self._register_commands()

    # --- UNIVERSAL AUTO-RETRY WRAPPER (APPLIES TO EVERY COMMAND & DISCORD CALL) ---
    async def wait_rate_limit(self):
        """Pauses cleanly if a global/shared-IP 429 cooldown is currently active."""
        rem = self.rate_limit_until - time.monotonic()
        if rem > 0:
            await asyncio.sleep(min(rem, 60.0))

    async def safe_call(self, coro_factory, retries: int = 3):
        """
        Universal auto-retry for any Discord API action (edit, delete, reply, react, fetch).
        - Retries automatically on 429 (respecting Retry-After) and 5xx / transient network errors.
        - Never retries 401/403/404 (Missing Access, Deleted, Forbidden) to avoid invalid-request bans.
        """
        for attempt in range(retries):
            await self.wait_rate_limit()
            try:
                return await coro_factory()
            except discord.HTTPException as e:
                if e.status in (400, 401, 403, 404):
                    return None
                if e.status == 429:
                    wait = _extract_retry_after(e, attempt) + random.uniform(0.25, 0.75)
                    if wait >= 5.0:
                        self.rate_limit_until = max(self.rate_limit_until, time.monotonic() + wait)
                        BOT_STATUS["last_error"] = f"429 cooldown ({wait:.0f}s) — auto-retrying"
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

    def _store_capped(self, cache: dict, key, data, limit: int = 50):
        cache[key] = data
        if len(cache) > limit:
            oldest_key = next(iter(cache))
            cache.pop(oldest_key, None)

    def _is_dm_or_gc(self, channel) -> bool:
        return isinstance(channel, (discord.DMChannel, discord.GroupChannel))

    def _cleanup_unused_media(self, candidate_paths: set[str]):
        """Deletes cached media files only if no remaining global target still uses them."""
        still_used = {entry.get("media") for entry in self.global_slides.values() if entry.get("media")}
        for path in candidate_paths:
            if path and path not in still_used and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass

    # --- ZERO-ENV VC PERSISTENCE (PRIVATE DISCORD SELF-NOTE) ---
    async def save_vc_state(self, target: tuple[int | None, int] | None):
        """Saves/clears locked VC in your private Discord self-note so Render restarts auto-rejoin."""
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

    async def load_vc_state(self) -> tuple[int | None, int] | None:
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
        media_path: str | None = None,
    ) -> discord.Message | None:
        """Sends an automated reply in ONE message with auto-retry (re-opens media cleanly on retry)."""
        self.internal_outgoing[content] = self.internal_outgoing.get(content, 0) + 1
        try:
            def _send():
                f = discord.File(media_path) if (media_path and os.path.exists(media_path)) else None
                return message.reply(content=content, file=f, mention_author=False)

            return await self.safe_call(_send, retries=3)
        finally:
            await asyncio.sleep(0.5)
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
        """Single-message confirmation (never re-uploads media; auto-retries edit/delete on 429)."""
        prefix = "-# ↪ Forwarded\n" if self._is_dm_or_gc(msg.channel) else ""
        content = f"{prefix}> **◈ {to_small_caps(title)}**\n> {body}"

        edited = None
        if strip_attachments and msg.attachments:
            try:
                edited = await self.safe_call(lambda: msg.edit(content=content, attachments=[]))
            except TypeError:
                edited = await self.safe_call(lambda: msg.edit(content=content))
            if edited is None:
                edited = await self.safe_call(lambda: msg.edit(content=content))
        else:
            edited = await self.safe_call(lambda: msg.edit(content=content))

        if edited is not None:
            await asyncio.sleep(delay)
        await self.safe_call(lambda: msg.delete())

    async def stop_active_animation(self):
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
            if msg.content != restore_text:
                await self.safe_call(lambda: msg.edit(content=restore_text), retries=2)

    async def _run_font_morph_animation(self, msg: discord.Message, base_text: str, restore_text: str):
        """Morphs your exact message through 9 sleek fonts every randomized 2.0-2.5s with 429 recovery."""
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
            while True:
                await asyncio.sleep(random.uniform(2.0, 2.5))
                await self.wait_rate_limit()
                frame = frames[idx % len(frames)]
                try:
                    await msg.edit(content=frame)
                    idx += 1
                except discord.HTTPException as e:
                    if e.status == 429:
                        wait = _extract_retry_after(e, 0) + random.uniform(0.5, 1.5)
                        if wait >= 5.0:
                            self.rate_limit_until = max(self.rate_limit_until, time.monotonic() + wait)
                        await asyncio.sleep(wait)
                        continue
                    if e.status >= 500:
                        await asyncio.sleep(2.5)
                        continue
                    self.animate_current = None
                    return
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                    await asyncio.sleep(2.5)
                    continue
        except asyncio.CancelledError:
            raise

    async def join_vc_raw(self, guild_id: int | None, channel_id: int | None):
        """Raw Gateway Opcode 4: 24/7 VC connection with ~0 KB/s bandwidth & 0 PyNaCl RAM."""
        if self.ws:
            await self.safe_call(
                lambda: self.ws.voice_state(guild_id, channel_id, self_mute=True, self_deaf=True),
                retries=2,
            )

    # --- GATEWAY EVENTS ---
    async def on_ready(self):
        await self.safe_call(lambda: self.change_presence(status=discord.Status.dnd), retries=2)

        BOT_STATUS["ready_ids"].add(self.user.id)
        BOT_STATUS["user"] = str(self.user)
        BOT_STATUS["last_error"] = "none"

        if not self._vc_loaded:
            self._vc_loaded = True
            saved = await self.load_vc_state()
            if saved:
                self.vc_target = saved

        if self.vc_target:
            await asyncio.sleep(1.5)
            await self.join_vc_raw(*self.vc_target)
            print(f"[+] Auto-rejoined locked VC: {self.vc_target[1]}", flush=True)

        if not self.keep_online_loop.is_running():
            self.keep_online_loop.start()
        print(f"[+] 24/7 DND (Red) Online: {self.user} ({self.user.id})", flush=True)

    async def on_resumed(self):
        await self.safe_call(lambda: self.change_presence(status=discord.Status.dnd), retries=2)
        if self.vc_target:
            await self.join_vc_raw(*self.vc_target)

    async def on_voice_state_update(self, member, before, after):
        if not self.vc_target or member.id != self.user.id:
            return
        guild_id, target_ch_id = self.vc_target
        if after.channel is None or after.channel.id != target_ch_id:
            await asyncio.sleep(2.5)
            if self.vc_target == (guild_id, target_ch_id):
                await self.join_vc_raw(guild_id, target_ch_id)

    async def on_typing(self, channel, user, when):
        """Globally records exact typing start time for any locked ^aislide target in any server/DM/GC."""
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
        BOT_STATUS["last_error"] = f"CMD {ctx.command}: {type(error).__name__}: {str(error)[:120]}"
        print(f"[CMD ERROR] {ctx.command}: {type(error).__name__}: {error}", file=sys.stderr, flush=True)

    @tasks.loop(minutes=5)
    async def keep_online_loop(self):
        """Locks account red DND 24/7 and prunes stale cooldown/typing caches."""
        if self.is_ready():
            await self.safe_call(lambda: self.change_presence(status=discord.Status.dnd), retries=2)
        now = time.time()
        for key in [k for k, ts in self.agent_cooldowns.items() if now - ts > 180]:
            self.agent_cooldowns.pop(key, None)
        mono_now = time.monotonic()
        for key in [k for k, rec in self.slide_typing.items() if mono_now - rec[1] > 60.0]:
            self.slide_typing.pop(key, None)

    # --- ZERO-SKIP GUARD ENGINE ---
    async def _handle_guard(self, message: discord.Message) -> tuple[bool, str]:
        text = message.content.strip()

        if message.attachments:
            for att in message.attachments:
                scan_url = get_scan_url(att)
                if scan_url and await groq_vision_unsafe(scan_url, text):
                    await self.safe_call(lambda: message.delete())
                    return True, ""

        if not text:
            return False, text

        if INSTANT_BAN_REGEX.search(text):
            await self.safe_call(lambda: message.delete())
            return True, ""

        current_text = text
        if self.guard_mode == "symbol":
            shielded = guard_symbol_shield_all(text)
        else:
            shielded = guard_heavy_symbol_font(text, preset=self.guard_font_preset)

        if shielded and shielded != text:
            edited = await self.safe_call(lambda: message.edit(content=shielded))
            if edited is not None:
                current_text = shielded

        verdict, _, _ = await groq_request("guard", GUARD_TEXT_SYSTEM, text, max_tokens=10, temp=0.0)
        if verdict and verdict.upper().startswith("DELETE"):
            await self.safe_call(lambda: message.delete())
            return True, ""

        return False, current_text

    # --- FORBID AI AGENT WORKER ---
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
                where = "a direct message (DM)"
            elif is_gc:
                where = "a group chat (GC)"
            else:
                where = f"a server channel (#{getattr(message.channel, 'name', 'chat')})"

            history = self.agent_history.get(key, [])
            system_msg = AGENT_SYSTEM_TEMPLATE.format(where=where, note=self.agent_note)
            messages = [{"role": "system", "content": system_msg}] + history[-6:] + [
                {"role": "user", "content": f"{message.author.display_name}: {user_text}"}
            ]

            await asyncio.sleep(random.uniform(0.6, 1.3))

            reply = None
            for attempt in range(2):
                await self.wait_rate_limit()
                try:
                    async with message.channel.typing():
                        reply, _, err = await groq_chat_messages("agent", messages, max_tokens=130, temp=0.75)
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

            if not reply:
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
                {"role": "user", "content": f"{message.author.display_name}: {user_text}"},
                {"role": "assistant", "content": reply},
            ])[-6:]
            self._store_capped(self.agent_history, key, updated, limit=25)

            if message.author.display_name not in self.agent_contacts:
                self.agent_contacts.append(message.author.display_name)
                if len(self.agent_contacts) > 20:
                    self.agent_contacts.pop(0)

    # --- GLOBAL AISLIDE STARTER & WORKER ---
    async def _start_aislide(self, ctx, ping_enabled: bool):
        target_map: dict[int, str] = {}
        for u in ctx.message.mentions:
            if u.id != self.user.id:
                target_map[u.id] = u.display_name

        no_mentions = re.sub(r"<@!?\d+>", "", ctx.message.content)
        for raw_id in re.findall(r"\b\d{17,20}\b", no_mentions):
            uid = int(raw_id)
            if uid != self.user.id and uid not in target_map:
                cached = self.get_user(uid)
                target_map[uid] = cached.display_name if cached else str(uid)

        att = ctx.message.attachments[0] if ctx.message.attachments else None
        if ctx.message.reference:
            ref = await self.safe_call(lambda: ctx.channel.fetch_message(ctx.message.reference.message_id), retries=2)
            if ref:
                if not target_map and ref.author.id != self.user.id:
                    target_map[ref.author.id] = ref.author.display_name
                if att is None and ref.attachments:
                    att = ref.attachments[0]

        if not target_map:
            cmd_name = "^aislideping" if ping_enabled else "^aislide"
            return await self.flash_confirm(
                ctx.message, "USAGE", f"`{cmd_name} @user1 @user2` or User ID (attach optional PNG/MP4)"
            )

        media_path = None
        if att and att.size <= 8 * 1024 * 1024:
            ext = os.path.splitext(att.filename)[1] or ".png"
            media_path = f"/tmp/dlx_media/{self.user.id}_{int(time.time() * 1000)}{ext}"
            saved = await self.safe_call(lambda: att.save(media_path), retries=2)
            if saved is None:
                media_path = None

        old_replaced_media: set[str] = set()
        for uid, uname in target_map.items():
            existing = self.global_slides.get(uid)
            if existing:
                existing["name"] = uname
                existing["ping_enabled"] = ping_enabled
                if media_path:
                    if existing.get("media"):
                        old_replaced_media.add(existing["media"])
                    existing["media"] = media_path
            else:
                self.global_slides[uid] = {
                    "name": uname,
                    "ping_enabled": ping_enabled,
                    "media": media_path,
                    "recent": [],
                    "last_bot_reply": 0.0,
                }

        if old_replaced_media:
            self._cleanup_unused_media(old_replaced_media)

        added_names = ", ".join(target_map.values())
        total_locked = len(self.global_slides)
        mode = "GLOBAL MEDIA + PACK" if media_path else "GLOBAL PACK"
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
        if self.slide_pending.get(ch_id, 0) >= 12:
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

                alpha = [c for c in clean_msg if c.isalpha()]
                is_caps = len(alpha) >= 3 and (sum(1 for c in alpha if c.isupper()) / len(alpha)) >= 0.65

                wc = len(clean_msg.split())
                if wc <= 5:
                    len_guide, max_tok = "short & lethal (6 to 11 words)", 65
                elif wc <= 18:
                    len_guide, max_tok = f"medium pack ({wc} to {wc + 6} words)", 120
                else:
                    len_guide, max_tok = f"heavy multi-sentence pack ({wc} to {wc + 12} words)", min(260, wc * 3 + 40)

                style = random.choice(ROAST_STYLES)
                recent_lines = "\n".join(f"- {r}" for r in slide["recent"][-8:]) or "none"

                user_prompt = (
                    f"Opponent said: {clean_msg}\n"
                    f"Roast angle: {style}\n"
                    f"Length: {len_guide}\n"
                    f"Case: {'ALL CAPS' if is_caps else 'all lowercase'}\n"
                    f"DO NOT repeat words or openers from:\n{recent_lines}"
                )

                start_t = time.monotonic()
                await asyncio.sleep(min(1.2, max(0.35, opp_delay * 0.15)))

                final_text = None
                for attempt in range(2):
                    await self.wait_rate_limit()
                    try:
                        async with message.channel.typing():
                            roast, _, err = await groq_request(
                                "roast", HINGLISH_PACK_SYSTEM, user_prompt, max_tokens=max_tok, temp=0.95
                            )
                            if not roast:
                                print(f"[AISLIDE ERROR] Groq failed: {err}", flush=True)
                                return

                            raw_roast = re.sub(r"^#{1,3}\s+", "", roast).strip().strip('"').strip("'")
                            slide["recent"].append(raw_roast)
                            if len(slide["recent"]) > 12:
                                slide["recent"].pop(0)

                            styled_roast = style_roast_text(raw_roast, force_caps=is_caps)

                            ping = ""
                            if slide.get("ping_enabled") and random.random() < 0.35:
                                ping = random.choice(["@everyone ", "@here "])

                            final_text = f"{header_prefix}{ping}{styled_roast}"

                            # Match opponent's exact typing/turnaround time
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

                if not final_text or target_id not in self.global_slides:
                    return

                await self.safe_internal_reply(message, final_text, media_path=slide.get("media"))
                slide["last_bot_reply"] = time.monotonic()
        finally:
            self.slide_pending[ch_id] = max(0, self.slide_pending.get(ch_id, 1) - 1)

    # --- MESSAGE ROUTER ---
    async def on_message(self, message: discord.Message):
        # 1. Your own messages
        if message.author.id == self.user.id:
            if message.content.startswith("^"):
                await self.process_commands(message)
                return

            if message.content in self.internal_outgoing or message.id in self.agent_msg_ids:
                return

            raw_text = message.content
            final_text = raw_text
            if self.guard_mode != "off":
                deleted, final_text = await self._handle_guard(message)
                if deleted:
                    return

            if self.animate_enabled and raw_text.strip():
                await self.stop_active_animation()
                self.animate_task = asyncio.create_task(
                    self._run_font_morph_animation(message, raw_text, final_text)
                )
            return

        # 2. Multi-emoji ^autoreact (with universal auto-retry)
        react_map = self.active_reacts.get(message.channel.id)
        if react_map and message.author.id in react_map:
            emojis = list(react_map[message.author.id])

            async def _react_multi(msg: discord.Message, emj_list: list[str]):
                for emj in emj_list:
                    await asyncio.sleep(random.uniform(0.45, 0.85))
                    await self.safe_call(lambda e=emj: msg.add_reaction(e), retries=3)

            asyncio.create_task(_react_multi(message, emojis))

        # 3. GLOBAL ^aislide / ^aislideping (works across ALL servers, channels, GCs & DMs)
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
            asyncio.create_task(self._process_aislide_reply(message, message.author.id, opp_delay))
            return

        # 4. FORBID AI AGENT (^agent on)
        if self.agent_enabled and not message.author.bot:
            if isinstance(message.channel, discord.DMChannel):
                asyncio.create_task(self._process_agent_reply(message))
                return

            is_pinged = any(u.id == self.user.id for u in message.mentions)
            low_content = (message.content or "").lower()
            uname = (self.user.name or "").lower()
            is_text_ping = "@forbidking" in low_content or (bool(uname) and f"@{uname}" in low_content)

            is_swipe_reply = False
            if message.reference:
                if message.reference.message_id in self.agent_msg_ids:
                    is_swipe_reply = True
                elif isinstance(message.reference.resolved, discord.Message):
                    is_swipe_reply = (message.reference.resolved.author.id == self.user.id)

            if is_pinged or is_text_ping or is_swipe_reply:
                asyncio.create_task(self._process_agent_reply(message))

    # --- COMMANDS ---
    def _register_commands(self):
        @self.command()
        async def testai(ctx):
            """Hidden command — syncs live Groq models & tests a reply"""
            ok, sync_err = await sync_groq_models()
            if not ok:
                return await self.flash_confirm(ctx.message, "GROQ SYNC ERROR", f"`{sync_err[:180]}`", delay=8.0)

            res, model_used, err = await groq_request(
                "roast",
                "Reply with a 6-word savage Hinglish greeting. Output only the greeting.",
                "say hi",
                max_tokens=50,
                temp=0.9,
            )
            if res:
                await self.flash_confirm(
                    ctx.message,
                    f"GROQ LIVE • {model_used}",
                    f"Reply: `{res}`\n> Pool: `{', '.join(ROAST_MODELS)}`\n> Vision: `{VISION_MODEL or 'None'}`",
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
            """^aislide @u1 @u2 — Global Hinglish packer WITHOUT mass pings (keeps previous targets)"""
            await self._start_aislide(ctx, ping_enabled=False)

        @self.command()
        async def aislideping(ctx):
            """^aislideping @u1 @u2 — Global Hinglish packer WITH occasional @everyone/@here (keeps previous targets)"""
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

            media_to_check: set[str] = set()
            if remove_ids:
                removed_names = []
                for uid in remove_ids:
                    removed = self.global_slides.pop(uid, None)
                    if removed:
                        removed_names.append(removed["name"])
                        if removed.get("media"):
                            media_to_check.add(removed["media"])
                self.slide_typing = {k: v for k, v in self.slide_typing.items() if k[1] not in remove_ids}
                self._cleanup_unused_media(media_to_check)
                if not removed_names:
                    return await self.flash_confirm(ctx.message, "UNSLIDED", "Mentioned user(s) weren't locked.")
                return await self.flash_confirm(
                    ctx.message,
                    "TARGET REMOVED",
                    f"Removed `{', '.join(removed_names)}` | Still locked: `{len(self.global_slides)}`",
                )

            for entry in self.global_slides.values():
                if entry.get("media"):
                    media_to_check.add(entry["media"])
            self.global_slides.clear()
            self.slide_typing.clear()
            self.slide_pending.clear()
            self.slide_locks.clear()
            self._cleanup_unused_media(media_to_check)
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
                if ref and ref.author.id != self.user.id:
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
            await self.flash_confirm(ctx.message, "ANIMATE OFF", "All font animations stopped cleanly.")

        @self.command()
        async def aura(ctx, *, text: str):
            """^aura <text> — crisp luxury framed typographic drop (works on mobile & PC)"""
            styled_main = apply_font_preserving_specials(text, "bolditalic")
            styled_sub = to_small_caps(text)
            formatted = f"> ◈  {styled_main}  ◈\n> -# {styled_sub}"
            await self.safe_call(lambda: ctx.message.edit(content=formatted), retries=3)

        @self.command()
        async def guard(ctx, mode: str = "symbol", preset: str = "sym"):
            """
            ^guard                       -> Zero-Skip Symbol Shield on EVERY message + AI ban/media delete
            ^guard font                  -> Heavy symbols-as-text font on EVERY message + AI ban/media delete
            ^guard font [preset|mix]     -> Optional font preset (sym, bold, bolditalic, smallcaps, serif, mono, mix)
            """
            m = mode.lower().strip()
            valid_presets = set(FONT_TABLES.keys()) | {"mix"}

            if m in ("font", "fonts", "style"):
                self.guard_mode = "font"
                p = preset.lower().strip()
                self.guard_font_preset = p if p in valid_presets else "sym"
                sample = guard_heavy_symbol_font("forbid guard on", preset=self.guard_font_preset)
                await self.flash_confirm(
                    ctx.message,
                    f"GUARD FONT ({self.guard_font_preset.upper()})",
                    f"Heavy symbol-text active on every msg: {sample}",
                )
            elif m in valid_presets:
                self.guard_mode = "font"
                self.guard_font_preset = m
                sample = guard_heavy_symbol_font("forbid guard on", preset=m)
                await self.flash_confirm(
                    ctx.message,
                    f"GUARD FONT ({m.upper()})",
                    f"Active on every msg: {sample}",
                )
            else:
                self.guard_mode = "symbol"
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
            """^vc <channel_id> — stays in VC 24/7 and auto-rejoins even after Render restarts"""
            digits = re.sub(r"\D", "", raw_channel)
            if not digits:
                return await self.flash_confirm(ctx.message, "ERROR", "Pass a valid VC ID.")
            ch_id = int(digits)
            ch = self.get_channel(ch_id)
            if ch is None:
                ch = await self.safe_call(lambda: self.fetch_channel(ch_id), retries=2)
                if ch is None:
                    return await self.flash_confirm(ctx.message, "ERROR", "VC not found.")

            guild_id = ch.guild.id if hasattr(ch, "guild") and ch.guild else None
            self.vc_target = (guild_id, ch_id)
            await self.join_vc_raw(guild_id, ch_id)
            await self.save_vc_state(self.vc_target)
            await self.flash_confirm(
                ctx.message, "VC LOCKED", f"Connected to `{ch_id}` 24/7 (auto-rejoin saved)."
            )

        @self.command()
        async def unvc(ctx):
            """^unvc — disconnects from locked VC and clears auto-rejoin"""
            guild_id = self.vc_target[0] if self.vc_target else None
            self.vc_target = None
            await self.save_vc_state(None)
            if guild_id is not None:
                await self.join_vc_raw(guild_id, None)
            await self.flash_confirm(ctx.message, "UNVC", "Disconnected and auto-rejoin cleared.")

        @self.command()
        async def purge(ctx, amount: int = 10):
            """^purge <amount> — deletes your last messages/images in any Server, DM, or GC"""
            amount = max(1, min(amount, 200))
            await self.safe_call(lambda: ctx.message.delete(), retries=2)
            deleted = 0
            try:
                async for msg in ctx.channel.history(limit=None):
                    if deleted >= amount:
                        break
                    if msg.author.id == self.user.id:
                        res = await self.safe_call(lambda m=msg: m.delete(), retries=3)
                        if res is not None:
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
                "> **^aislide @u1 @u2** — Global cross-server Hinglish packer (keeps previous targets; attach optional PNG/MP4)\n"
                "> **^aislideping @u1 @u2** — Same global packer with occasional `@everyone`/`@here`\n"
                "> **^unaislide `[@user]`** — Clear all global targets (or pass `@user` to remove one)\n"
                "> **^autoreact @u1 @u2 `<emoji1>` `<emoji2>`** / **^unautoreact** — Multi-emoji auto-react on targeted users\n"
                "> **^animate** / **^unanimate** — Morphs your latest message across 9 sleek fonts every 2.0–2.5s\n"
                "> **^aura `<text>`** — Luxury framed typographic display drop (mobile & PC)\n"
                "> **^guard** — Zero-skip symbol shield on every message + AI ban/media delete\n"
                "> **^guard font `[sym|bold|bolditalic|smallcaps|serif|mono|mix]`** — Heavy symbols-as-text font on every message\n"
                "> **^unguard** — Turn off guard\n"
                "> **^snipe** / **^editsnipe** — Reveal last deleted or edited message in this chat\n"
                "> **^vc `<channel_id>`** / **^unvc** — 24/7 zero-bandwidth VC lock with Render restart auto-rejoin\n"
                "> **^purge `<amount>`** — Delete your last messages/images in this server, DM, or GC"
            )
            edited = await self.safe_call(lambda: ctx.message.edit(content=panel), retries=3)
            if edited is not None:
                await asyncio.sleep(15.0)
                await self.safe_call(lambda: ctx.message.delete(), retries=2)


# --- RENDER KEEP-ALIVE + UNIVERSAL STARTUP AUTO-RETRY + GLOBAL GC ---
async def health_check(_):
    return web.Response(
        text=(
            f"OK | ready={len(BOT_STATUS['ready_ids'])}/{BOT_STATUS['total']} "
            f"| user={BOT_STATUS['user']} | err={BOT_STATUS['last_error']}"
        )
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
    connector = aiohttp.TCPConnector(limit=25, ttl_dns_cache=300)
    http_session = aiohttp.ClientSession(connector=connector)

    # Start web server first so Render binds the port immediately
    app = web.Application()
    app.router.add_get("/", health_check)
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
    await asyncio.sleep(3600)


if __name__ == "__main__":
    asyncio.run(main())
