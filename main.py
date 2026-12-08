import asyncio
import gc
import os
import random
import re
import time
from collections import deque
import aiohttp
import discord
from discord.ext import commands, tasks
from aiohttp import web

try:
    import uvloop
    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
except ImportError:
    pass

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
    "4. Write clean, readable normal letters (do NOT spam @, $, *, 0, or gibberish symbols — styling is added automatically).\n"
    "5. Mix natural Indian street Hinglish slang (abe, chup kar, nikal, aukaat, rona band kar, shakal dekh, "
    "dimag ghutno mein, bhai tu rehne de, nalla, chapri, bakwas, clown, 2g brain, airball, cope).\n"
    "6. Follow the EXACT requested length and casing (ALL CAPS or lowercase). Output ONLY the roast line."
)

AGENT_SYSTEM_TEMPLATE = (
    "You are **FORBID AI AGENT**, the personal autonomous AI assistant speaking through FORB1D's (@forbidking) Discord account while he is busy.\n"
    "Context: Replying inside {where}. FORB1D's status: {note}.\n"
    "RULES:\n"
    "1. Clearly tell them you are FORBID AI AGENT and that FORB1D is busy right now (especially on your first reply to them).\n"
    "2. Chat smoothly, naturally, and confidently in the same language/vibe they use (English or casual Hinglish).\n"
    "3. Keep replies short and punchy (1 to 3 short sentences max, Discord chat style — no essays).\n"
    "4. Ask what they need or take their message, and let them know you will pass it straight to FORB1D once he is back.\n"
    "5. Never reveal private info, passwords, or agree to trades/money/links on FORB1D's behalf."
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


# --- RARE LOOKALIKE HOMOGLYPH & SLEEK EDITED FONT ENGINE ---
# Visually identical rare Unicode lookalikes (100% readable, breaks Discord ASCII filters)
HOMOGLYPH_MAP = {
    "a": "\u0430", "c": "\u0441", "e": "\u0435", "i": "\u0456", "j": "\u0458",
    "o": "\u043e", "p": "\u0440", "s": "\u0455", "x": "\u0445", "y": "\u0443",
    "A": "\u0410", "B": "\u0412", "C": "\u0421", "E": "\u0415", "H": "\u041d",
    "I": "\u0406", "K": "\u041a", "M": "\u041c", "O": "\u041e", "P": "\u0420",
    "S": "\u0405", "T": "\u0422", "X": "\u0425",
}

SMALL_CAPS_MAP = str.maketrans(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢ",
)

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

# Keeps Discord mentions, links, emojis, and markdown tokens untouched
SPECIAL_TOKEN_RE = re.compile(
    r"^(https?://|www\.|<@!?|<#|<a?:|@everyone$|@here$\vert{}#{1,3}$|```)",
    re.IGNORECASE,
)


def to_small_caps(text: str) -> str:
    return text.translate(SMALL_CAPS_MAP)


def to_math_sans(text: str, bold: bool = False) -> str:
    """Converts ASCII letters to sleek, 100% readable Math Sans-Serif (regular or bold)."""
    up_base = 0x1D5D4 if bold else 0x1D5A0
    lo_base = 0x1D5EE if bold else 0x1D5BA
    out = []
    for ch in text:
        o = ord(ch)
        if 65 <= o <= 90:
            out.append(chr(up_base + (o - 65)))
        elif 97 <= o <= 122:
            out.append(chr(lo_base + (o - 97)))
        else:
            out.append(ch)
    return "".join(out)


def to_rare_homoglyph(word: str, insert_zw: bool = False) -> str:
    """Replaces letters with rare visually-identical Unicode lookalikes + optional invisible break."""
    out = []
    changed = False
    for ch in word:
        rep = HOMOGLYPH_MAP.get(ch)
        if rep:
            out.append(rep)
            changed = True
        else:
            out.append(ch)

    res = "".join(out)
    # If word had no homoglyph letters, stylize 1 letter with Math Sans so it still beats ASCII scans
    if not changed and any(c.isalpha() for c in res):
        chars = list(res)
        for idx, ch in enumerate(chars):
            if ch.isalpha():
                chars[idx] = to_math_sans(ch, bold=False)
                break
        res = "".join(chars)

    if insert_zw and len(res) >= 3:
        res = res[:2] + "\u200b" + res[2:]
    return res


def guard_shield_text(text: str, font_mode: bool = False) -> str:
    """
    Protects almost every message you send:
    - font_mode=False (default ^guard): rare lookalike homoglyphs on normal words + sleek bold font
      with zero-width break on risky/bad words (readable, clean, undetectable).
    - font_mode=True (^guard font): sleek Math Sans-Serif edited font across the whole message.
    """
    lines = text.split("\n")
    out_lines = []
    for line in lines:
        tokens = line.split(" ")
        new_tokens = []
        for tok in tokens:
            if not tok or SPECIAL_TOKEN_RE.match(tok):
                new_tokens.append(tok)
                continue

            clean = re.sub(r"[^a-zA-Z]", "", tok).lower()
            is_risky = bool(clean in PROTECT_WORDS or ROOT_BAD_REGEX.search(tok))

            if is_risky:
                # Sleek bold edited font + invisible zero-width break inside risky words
                styled = to_math_sans(tok, bold=True)
                if len(styled) >= 3:
                    styled = styled[:2] + "\u200b" + styled[2:]
                new_tokens.append(styled)
            elif font_mode:
                new_tokens.append(to_math_sans(tok, bold=False))
            else:
                new_tokens.append(to_rare_homoglyph(tok, insert_zw=False))

        out_lines.append(" ".join(new_tokens))
    return "\n".join(out_lines)


def style_roast_text(text: str, force_caps: bool = False) -> str:
    """
    Makes ^aislide roasts sleek, cool, 100% readable, and automod-proof:
    - Crisp Math Sans-Serif edited font across the roast
    - Bold Sans-Serif + invisible zero-width break on punch/trigger words
    - Preserves @everyone / @here in pure lowercase ASCII so pings actually fire
    """
    if force_caps:
        text = text.upper()

    tokens = text.split(" ")
    styled_tokens = []
    for tok in tokens:
        low = tok.lower()
        if low in ("@everyone", "@here"):
            styled_tokens.append(low)
            continue
        if not tok or SPECIAL_TOKEN_RE.match(tok):
            styled_tokens.append(tok)
            continue

        clean = re.sub(r"[^a-zA-Z]", "", tok).lower()
        is_punch = bool(clean in PROTECT_WORDS or ROOT_BAD_REGEX.search(tok))

        if is_punch:
            styled = to_math_sans(tok, bold=True)
            if len(styled) >= 3:
                styled = styled[:2] + "\u200b" + styled[2:]
            styled_tokens.append(styled)
        else:
            # Clean readable Math Sans-Serif edited font (zero ASCII trigger match)
            styled_tokens.append(to_math_sans(tok, bold=False))

    return " ".join(styled_tokens)


def format_ago(ts: float) -> str:
    secs = max(0, int(time.time() - ts))
    if secs < 60:
        return f"{secs}s"
    mins, secs = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m {secs}s"
    hrs, mins = divmod(mins, 60)
    return f"{hrs}h {mins}m"


# --- LIVE GROQ MODEL AUTO-SYNC & REQUEST ENGINE ---
async def sync_groq_models() -> tuple[bool, str]:
    global ROAST_MODELS, GUARD_MODELS, VISION_MODEL
    if not GROQ_API_KEY:
        return False, "GROQ_API_KEY env var is missing/empty"
    if not http_session or http_session.closed:
        return False, "HTTP session not initialized"

    assert sync_lock is not None
    async with sync_lock:
        try:
            async with http_session.get(
                GROQ_MODELS_URL,
                headers=GROQ_HEADERS,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status != 200:
                    body = (await resp.text())[:200].replace("\n", " ")
                    err = f"HTTP {resp.status} listing models: {body}"
                    print(f"[GROQ SYNC ERROR] {err}")
                    return False, err
                data = await resp.json()
                all_ids = [
                    m["id"] for m in data.get("data", [])
                    if m.get("id") and m.get("active", True)
                ]
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            print(f"[GROQ SYNC EXCEPTION] {err}")
            return False, err

        chat_models = [
            mid for mid in all_ids
            if not any(bad in mid.lower() for bad in NON_CHAT_FILTERS)
        ]
        if not chat_models:
            return False, f"No active chat models on this Groq key ({len(all_ids)} total)"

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

        print(f"[GROQ SYNC OK] Primary={ROAST_MODELS} | Fast={GUARD_MODELS} | Vision={VISION_MODEL or 'None'}")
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
                        continue
                    low = text.lower()
                    if mode == "roast" and low.startswith(("i cannot", "i can't", "sorry, i", "as an ai", "i apologize")):
                        last_err = f"Refusal on {model}"
                        print(f"[GROQ REFUSAL] {model}: {text[:90]}")
                        continue
                    return text, model, ""
                else:
                    body = (await resp.text())[:220].replace("\n", " ")
                    last_err = f"HTTP {resp.status} ({model}): {body}"
                    print(f"[GROQ ERROR] {last_err}")
                    if resp.status == 401:
                        return None, model, "HTTP 401 Invalid GROQ_API_KEY"
        except Exception as e:
            last_err = f"{type(e).__name__} ({model}): {e}"
            print(f"[GROQ EXCEPTION] {last_err}")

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
    except Exception as e:
        print(f"[GROQ VISION ERROR] {e}")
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
            chunk_guilds_at_startup=False,  # Cuts ~80% Gateway bandwidth
            max_messages=40,                # Prevents RAM creep / OOM
        )
        self.active_slides: dict[int, dict] = {}
        self.slide_locks: dict[int, asyncio.Lock] = {}
        self.slide_pending: dict[int, int] = {}
        self.active_reacts: dict[int, dict[int, str]] = {}
        self.vc_target: tuple[int | None, int] | None = None
        self._vc_loaded: bool = False
        self.guard_mode: str = "off"  # "off", "stealth", or "font"

        # Prevents ^guard / ^animate from hijacking messages sent by ^agent or ^aislide
        self.internal_outgoing: set[str] = set()

        # Live ^animate state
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

    def _store_capped(self, cache: dict, key, data, limit: int = 50):
        cache[key] = data
        if len(cache) > limit:
            oldest_key = next(iter(cache))
            cache.pop(oldest_key, None)

    def _is_dm_or_gc(self, channel) -> bool:
        return isinstance(channel, (discord.DMChannel, discord.GroupChannel))

    # --- ZERO-ENV VC PERSISTENCE (PRIVATE DISCORD SELF-NOTE) ---
    async def save_vc_state(self, target: tuple[int | None, int] | None):
        """Saves/clears locked VC in your private Discord self-note so Render restarts auto-rejoin."""
        try:
            existing = getattr(self.user, "note", None) or ""
            if not existing:
                try:
                    get_route = discord.http.Route("GET", "/users/@me/notes/{user_id}", user_id=self.user.id)
                    data = await self.http.request(get_route)
                    existing = (data.get("note") or "") if isinstance(data, dict) else ""
                except discord.HTTPException:
                    existing = ""

            cleaned = re.sub(r"\s*\[dlx_vc:[^\]]+\]", "", existing).strip()
            if target:
                g_id, c_id = target
                tag = f"[dlx_vc:{g_id or 0}:{c_id}]"
                new_note = f"{cleaned}\n{tag}".strip() if cleaned else tag
            else:
                new_note = cleaned

            put_route = discord.http.Route("PUT", "/users/@me/notes/{user_id}", user_id=self.user.id)
            await self.http.request(put_route, json={"note": new_note[:256]})
        except Exception as e:
            print(f"[VC PERSIST WARN] {e}")

    async def load_vc_state(self) -> tuple[int | None, int] | None:
        note = getattr(self.user, "note", None) or ""
        if not note:
            try:
                get_route = discord.http.Route("GET", "/users/@me/notes/{user_id}", user_id=self.user.id)
                data = await self.http.request(get_route)
                note = (data.get("note") or "") if isinstance(data, dict) else ""
            except Exception:
                return None

        match = re.search(r"\[dlx_vc:(\d+):(\d+)\]", note)
        if match:
            g_id = int(match.group(1))
            c_id = int(match.group(2))
            return (g_id if g_id != 0 else None, c_id)
        return None

    async def safe_internal_reply(self, message: discord.Message, content: str, file=None) -> discord.Message | None:
        """Sends an automated reply without triggering ^guard or ^animate."""
        self.internal_outgoing.add(content)
        try:
            return await message.reply(content=content, file=file, mention_author=False)
        except discord.HTTPException:
            return None
        finally:
            await asyncio.sleep(0.25)
            self.internal_outgoing.discard(content)

    async def flash_confirm(self, msg: discord.Message, title: str, body: str, delay: float = 2.2):
        """Forwarded style in DMs/GCs, clean quote panel (zero timeouts) in servers."""
        prefix = "-# ↪ Forwarded\n" if self._is_dm_or_gc(msg.channel) else ""
        content = f"{prefix}> **» {to_small_caps(title)}**\n> {body}"
        try:
            await msg.edit(content=content)
            await asyncio.sleep(delay)
            await msg.delete()
        except discord.HTTPException:
            try:
                await msg.delete()
            except discord.HTTPException:
                pass

    async def stop_active_animation(self):
        if self.animate_task and not self.animate_task.done():
            self.animate_task.cancel()
            try:
                await self.animate_task
            except asyncio.CancelledError:
                pass
        self.animate_task = None

        if self.animate_current:
            msg, full_text = self.animate_current
            self.animate_current = None
            try:
                if msg.content != full_text:
                    await msg.edit(content=full_text)
            except discord.HTTPException:
                pass

    async def _run_cyber_animation(self, msg: discord.Message, full_text: str):
        """Glitch-Dissolve -> Matrix Cyber-Decode -> Typewriter Cursor -> Clean Lock."""
        self.animate_current = (msg, full_text)
        n = len(full_text)
        if n <= 1:
            return

        step = max(1, n // 5)
        down_lens = list(range(n - step, 0, -step))
        if not down_lens or down_lens[-1] != 1:
            down_lens.append(1)

        decode_lens = list(range(step, n, step))
        glitch_blocks = ("▓▒░", "▒░", "░")
        cipher_chars = "#$@¥∆×%?"

        try:
            while True:
                for idx, length in enumerate(down_lens):
                    await asyncio.sleep(1.25)
                    tail = glitch_blocks[idx % len(glitch_blocks)]
                    chunk = full_text[:length].rstrip() or full_text[0]
                    await msg.edit(content=f"{chunk} {tail}")

                for length in decode_lens:
                    await asyncio.sleep(1.25)
                    decoded = full_text[:length]
                    rem_len = min(4, n - length)
                    scrambled = "".join(random.choice(cipher_chars) for _ in range(rem_len))
                    await msg.edit(content=f"{decoded}{scrambled} ▌")

                await asyncio.sleep(1.25)
                await msg.edit(content=full_text)
                await asyncio.sleep(2.4)
        except asyncio.CancelledError:
            raise
        except discord.HTTPException:
            self.animate_current = None

    async def join_vc_raw(self, guild_id: int | None, channel_id: int | None):
        """Raw Gateway Opcode 4: 24/7 VC connection with ~0 KB/s bandwidth & 0 PyNaCl RAM."""
        if self.ws:
            await self.ws.voice_state(guild_id, channel_id, self_mute=True, self_deaf=True)

    # --- GATEWAY EVENTS ---
    async def on_ready(self):
        # 24/7 Red DND lock
        await self.change_presence(status=discord.Status.dnd)

        if not self._vc_loaded:
            self._vc_loaded = True
            saved = await self.load_vc_state()
            if saved:
                self.vc_target = saved

        if self.vc_target:
            await asyncio.sleep(1.5)
            await self.join_vc_raw(*self.vc_target)
            print(f"[+] Auto-rejoined locked VC: {self.vc_target[1]}")

        if not self.keep_online_loop.is_running():
            self.keep_online_loop.start()
        print(f"[+] 24/7 DND (Red) Online: {self.user} ({self.user.id})")

    async def on_resumed(self):
        await self.change_presence(status=discord.Status.dnd)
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

    @tasks.loop(minutes=5)
    async def keep_online_loop(self):
        """Locks account red DND 24/7 and prunes stale agent cooldowns."""
        if self.is_ready():
            await self.change_presence(status=discord.Status.dnd)
        now = time.time()
        for key in [k for k, ts in self.agent_cooldowns.items() if now - ts > 180]:
            self.agent_cooldowns.pop(key, None)

    # --- STEALTH LOOKALIKE GUARD ---
    async def _handle_guard(self, message: discord.Message) -> tuple[bool, str]:
        """
        1. Zero-download Vision scan on attached PNG/MP4 (deletes if unsafe).
        2. 0ms ban-risk regex delete.
        3. 0ms edits almost EVERY message into rare lookalike homoglyphs / sleek font so it's
           readable, cool, and undetectable by Discord automod.
        4. Groq AI background check for severe ban-risk context.
        """
        text = message.content.strip()

        if message.attachments:
            for att in message.attachments:
                scan_url = get_scan_url(att)
                if scan_url and await groq_vision_unsafe(scan_url, text):
                    try:
                        await message.delete()
                    except discord.HTTPException:
                        pass
                    return True, ""

        if not text:
            return False, text

        if INSTANT_BAN_REGEX.search(text):
            try:
                await message.delete()
            except discord.HTTPException:
                pass
            return True, ""

        # Instant edit: protects almost every message with rare lookalike homoglyphs / edited font
        current_text = text
        shielded = guard_shield_text(text, font_mode=(self.guard_mode == "font"))
        if shielded != text:
            try:
                await message.edit(content=shielded)
                current_text = shielded
            except discord.HTTPException:
                pass

        # AI severe ban-risk check (deletes extreme ToS threats)
        verdict, _, _ = await groq_request("guard", GUARD_TEXT_SYSTEM, text, max_tokens=10, temp=0.0)
        if verdict and verdict.upper().startswith("DELETE"):
            try:
                await message.delete()
            except discord.HTTPException:
                pass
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

            async with message.channel.typing():
                reply, _, err = await groq_chat_messages("agent", messages, max_tokens=130, temp=0.75)
                if not reply:
                    print(f"[AGENT ERROR] Groq failed: {err}")
                    reply = (
                        f"Yo {message.author.display_name}, I'm FORBID AI AGENT — "
                        f"FORB1D is {self.agent_note} rn. Drop your message here and I'll pass it to him."
                    )

                await asyncio.sleep(min(3.0, max(1.2, len(reply) * 0.025)))

            # Cool Forwarded card in DMs & GCs; sleek normal text (zero forward style) in servers
            if is_dm or is_gc:
                quoted_lines = "\n".join(f"> {line}" for line in reply.splitlines() if line.strip())
                status_tag = to_small_caps(self.agent_note)
                final_reply = (
                    "-# ↪ Forwarded\n"
                    "> **⚡ ꜰᴏʀʙɪᴅ ᴀɪ ᴀɢᴇɴᴛ** • `ᴀᴜᴛᴏ-ᴘɪʟᴏᴛ`\n"
                    f"{quoted_lines}\n"
                    f"> -# ꜱᴛᴀᴛᴜꜱ: {status_tag} • ʟᴏɢɢᴇᴅ ꜰᴏʀ ꜰᴏʀʙ1ᴅ"
                )
            else:
                final_reply = f"**⚡ ꜰᴏʀʙɪᴅ ᴀɪ ᴀɢᴇɴᴛ** — {reply}"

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

    # --- AISLIDE SHARED STARTER & WORKER ---
    async def _start_aislide(self, ctx, ping_enabled: bool):
        targets = {u.id for u in ctx.message.mentions if u.id != self.user.id}
        if not targets:
            cmd_name = "^aislideping" if ping_enabled else "^aislide"
            return await self.flash_confirm(
                ctx.message, "USAGE", f"`{cmd_name} @user1 @user2` (attach optional PNG/MP4)"
            )

        att = None
        if ctx.message.attachments:
            att = ctx.message.attachments[0]
        elif ctx.message.reference:
            try:
                ref = await ctx.channel.fetch_message(ctx.message.reference.message_id)
                if ref.attachments:
                    att = ref.attachments[0]
            except discord.HTTPException:
                pass

        media_path = None
        if att and att.size <= 8 * 1024 * 1024:
            ext = os.path.splitext(att.filename)[1] or ".png"
            media_path = f"/tmp/dlx_media/{self.user.id}_{ctx.channel.id}{ext}"
            await att.save(media_path)

        entry = self.active_slides.setdefault(
            ctx.channel.id, {"targets": set(), "media": None, "recent": [], "ping_enabled": ping_enabled}
        )
        entry["targets"].update(targets)
        entry["ping_enabled"] = ping_enabled
        if media_path:
            entry["media"] = media_path

        names = ", ".join(u.display_name for u in ctx.message.mentions if u.id != self.user.id)
        mode = "MEDIA + PACK" if entry["media"] else "HINGLISH PACK"
        ping_tag = "PING ON (@everyone/@here)" if ping_enabled else "NO PING"
        await self.flash_confirm(
            ctx.message,
            f"SLIDED • {mode}",
            f"Locked on `{names}` ({len(entry['targets'])} active) | `{ping_tag}`",
        )

    async def _process_aislide_reply(self, message: discord.Message, slide: dict):
        ch_id = message.channel.id
        if self.slide_pending.get(ch_id, 0) >= 12:
            return

        self.slide_pending[ch_id] = self.slide_pending.get(ch_id, 0) + 1
        lock = self.slide_locks.setdefault(ch_id, asyncio.Lock())
        try:
            async with lock:
                if ch_id not in self.active_slides:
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

                await asyncio.sleep(random.uniform(0.4, 0.9))

                async with message.channel.typing():
                    roast, _, err = await groq_request(
                        "roast", HINGLISH_PACK_SYSTEM, user_prompt, max_tokens=max_tok, temp=0.95
                    )
                    if not roast:
                        print(f"[AISLIDE ERROR] Groq failed: {err}")
                        return

                    raw_roast = re.sub(r"^#{1,3}\s+", "", roast).strip().strip('"').strip("'")
                    # Store raw text in memory so Groq doesn't repeat itself
                    slide["recent"].append(raw_roast)
                    if len(slide["recent"]) > 12:
                        slide["recent"].pop(0)

                    # Crisp, readable Math Sans-Serif edited font + bold punch words (automod-proof)
                    styled_roast = style_roast_text(raw_roast, force_caps=is_caps)

                    ping = ""
                    if slide.get("ping_enabled") and random.random() < 0.35:
                        ping = random.choice(["@everyone ", "@here "])

                    final_text = f"{header_prefix}{ping}{styled_roast}"

                    await asyncio.sleep(min(3.2, max(1.0, len(raw_roast) * random.uniform(0.03, 0.048))))

                file_to_send = None
                media_path = slide.get("media")
                if media_path and os.path.exists(media_path):
                    file_to_send = discord.File(media_path)

                await self.safe_internal_reply(message, final_text, file=file_to_send)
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

            final_text = message.content
            if self.guard_mode != "off":
                deleted, final_text = await self._handle_guard(message)
                if deleted:
                    return

            if self.animate_enabled and final_text.strip():
                await self.stop_active_animation()
                self.animate_task = asyncio.create_task(self._run_cyber_animation(message, final_text))
            return

        # 2. ^autoreact
        react_map = self.active_reacts.get(message.channel.id)
        if react_map and message.author.id in react_map:
            async def _react_later(msg, emj):
                await asyncio.sleep(random.uniform(0.35, 0.85))
                try:
                    await msg.add_reaction(emj)
                except discord.HTTPException:
                    pass
            asyncio.create_task(_react_later(message, react_map[message.author.id]))

        # 3. ^aislide / ^aislideping (takes priority over AI agent if user is locked)
        slide = self.active_slides.get(message.channel.id)
        if slide and message.author.id in slide["targets"]:
            asyncio.create_task(self._process_aislide_reply(message, slide))
            return

        # 4. FORBID AI AGENT (^agent on)
        #    - DM: replies to EVERY message automatically
        #    - Server / GC: replies ONLY on mention, @forbidking/@username, or swipe-reply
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
                    f"Auto-pilot live in DMs & on `@forbidking` pings/replies (`{self.agent_note}`).",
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
            """^aislide @u1 @u2 — Readable sleek-font Hinglish packer WITHOUT mass pings"""
            await self._start_aislide(ctx, ping_enabled=False)

        @self.command()
        async def aislideping(ctx):
            """^aislideping @u1 @u2 — Readable sleek-font Hinglish packer WITH occasional @everyone/@here"""
            await self._start_aislide(ctx, ping_enabled=True)

        @self.command()
        async def unaislide(ctx):
            """^unaislide — stops both ^aislide and ^aislideping and clears media"""
            removed = self.active_slides.pop(ctx.channel.id, None)
            self.slide_pending.pop(ctx.channel.id, None)
            if removed and removed.get("media") and os.path.exists(removed["media"]):
                try:
                    os.remove(removed["media"])
                except OSError:
                    pass
            await self.flash_confirm(ctx.message, "UNSLIDED", "Target lock and media cleared.")

        @self.command()
        async def autoreact(ctx, *args):
            """^autoreact <emoji> @u1 @u2 (or reply to a message)"""
            emoji_args = [a for a in args if not re.fullmatch(r"<@!?\d+>", a)]
            if not emoji_args:
                return await self.flash_confirm(ctx.message, "USAGE", "`^autoreact 💀 @user1 @user2`")
            emoji = emoji_args[0]

            targets = {u.id for u in ctx.message.mentions if u.id != self.user.id}
            if not targets and ctx.message.reference:
                try:
                    ref = await ctx.channel.fetch_message(ctx.message.reference.message_id)
                    if ref.author.id != self.user.id:
                        targets.add(ref.author.id)
                except discord.HTTPException:
                    pass

            if not targets:
                return await self.flash_confirm(ctx.message, "ERROR", "Mention `@user` or reply to their message.")

            react_map = self.active_reacts.setdefault(ctx.channel.id, {})
            for uid in targets:
                react_map[uid] = emoji

            await self.flash_confirm(
                ctx.message, "AUTOREACT ON", f"Reacting {emoji} on {len(targets)} target(s)."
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
            """^animate — toggles glitch-dissolve & cyber-decode animation on your latest message"""
            self.animate_enabled = True
            await self.flash_confirm(ctx.message, "ANIMATE ON", "Cyber-decode active on your latest message.")
            if text:
                await ctx.send(text)

        @self.command()
        async def unanimate(ctx):
            """^unanimate — stops all active animations cleanly"""
            self.animate_enabled = False
            await self.stop_active_animation()
            await self.flash_confirm(ctx.message, "ANIMATE OFF", "All animations stopped cleanly.")

        @self.command()
        async def rgb(ctx, *, text: str):
            """^rgb <text> — rate-limit-safe ANSI RGB cycle ending on a rainbow block"""
            colors = ("31", "33", "32", "36", "34", "35")
            for code in colors:
                try:
                    await ctx.message.edit(content=f"```ansi\n\u001b[1;{code}m{text}\u001b[0m\n```")
                    await asyncio.sleep(1.3)
                except discord.HTTPException:
                    return

            words = text.split()
            rainbow = " ".join(
                f"\u001b[1;{colors[i % len(colors)]}m{w}\u001b[0m" for i, w in enumerate(words)
            )
            try:
                await ctx.message.edit(content=f"```ansi\n{rainbow}\n```")
            except discord.HTTPException:
                pass

        @self.command()
        async def guard(ctx, mode: str = "stealth"):
            """^guard (rare lookalike homoglyphs on every msg) | ^guard font (full sleek edited font)"""
            self.guard_mode = "font" if mode.lower() in ("font", "style", "sans", "all") else "stealth"
            desc = (
                "Every message auto-styled in sleek `𝖺𝖻𝖼` edited font + AI shield."
                if self.guard_mode == "font"
                else "Every message auto-shielded with rare lookalike symbols + bold safe-mask & AI guard."
            )
            await self.flash_confirm(ctx.message, f"GUARD ON ({self.guard_mode.upper()})", desc)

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
                try:
                    ch = await self.fetch_channel(ch_id)
                except discord.HTTPException:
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
            try:
                await ctx.message.delete()
            except discord.HTTPException:
                pass
            deleted = 0
            async for msg in ctx.channel.history(limit=None):
                if deleted >= amount:
                    break
                if msg.author.id == self.user.id:
                    try:
                        await msg.delete()
                        deleted += 1
                        await asyncio.sleep(random.uniform(0.65, 1.05))
                    except discord.HTTPException:
                        await asyncio.sleep(2.5)

        @self.command(name="help")
        async def help_cmd(ctx):
            """^help — forwarded card in DMs/GCs, clean quote panel in servers"""
            prefix = "-# ↪ Forwarded\n" if self._is_dm_or_gc(ctx.channel) else ""
            panel = (
                f"{prefix}> **» ꜰᴏʀʙ1ᴅ ᴅᴇʟᴜxᴇ ᴘᴀɴᴇʟ (`^`)**\n"
                "> \n"
                "> **^agent on `[reason]`** / **^agent off** — ⚡ FORBID AI AGENT (auto-replies in DMs, or on ping/reply in servers & GCs)\n"
                "> **^aislide @u1 @u2** — Sleek-font readable Hinglish packer without mass pings (attach PNG/MP4 for media)\n"
                "> **^aislideping @u1 @u2** — Sleek-font Hinglish packer with occasional `@everyone`/`@here` (attach PNG/MP4 for media)\n"
                "> **^unaislide** — Stop aislide / aislideping & clear media\n"
                "> **^autoreact `<emoji>` @u1 @u2** / **^unautoreact** — Auto-react to targeted users\n"
                "> **^animate** / **^unanimate** — Cyber-decode animation on your latest message\n"
                "> **^rgb `<text>`** — ANSI rainbow color-cycling text\n"
                "> **^guard** / **^guard font** / **^unguard** — Auto-edits every msg with rare lookalikes or sleek font + AI ban shield\n"
                "> **^snipe** / **^editsnipe** — Reveal last deleted or edited message in this chat\n"
                "> **^vc `<channel_id>`** / **^unvc** — 24/7 zero-bandwidth VC lock with Render restart auto-rejoin\n"
                "> **^purge `<amount>`** — Delete your last messages/images in this server, DM, or GC"
            )
            try:
                await ctx.message.edit(content=panel)
                await asyncio.sleep(15.0)
                await ctx.message.delete()
            except discord.HTTPException:
                pass


# --- RENDER KEEP-ALIVE + GLOBAL GC ---
async def health_check(_):
    return web.Response(text="OK")


async def global_gc_loop():
    while True:
        await asyncio.sleep(1200)
        gc.collect()


async def run_bot(token: str):
    bot = DeluxeBot()
    try:
        await bot.start(token)
    except Exception as e:
        print(f"[!] Token error: {e}")


async def main():
    global http_session, sync_lock
    sync_lock = asyncio.Lock()
    connector = aiohttp.TCPConnector(limit=25, ttl_dns_cache=300)
    http_session = aiohttp.ClientSession(connector=connector)

    await sync_groq_models()

    app = web.Application()
    app.router.add_get("/", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()

    tokens = [t.strip() for t in RAW_TOKENS.split(",") if t.strip()]
    if not tokens:
        raise RuntimeError("Missing DISCORD_TOKENS environment variable")

    asyncio.create_task(global_gc_loop())
    await asyncio.gather(*(run_bot(t) for t in tokens))


if __name__ == "__main__":
    asyncio.run(main())
