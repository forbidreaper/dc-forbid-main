import asyncio
import ctypes
import gc
import inspect
import io
import json
import logging
import os
import random
import re
import signal
import sys
import time
import traceback
from collections import OrderedDict, deque
from urllib.parse import unquote, urlsplit
import aiohttp
import discord
from discord.ext import commands, tasks
from aiohttp import web

# --- LINUX GLIBC MEMORY TRIMMER ---
try:
    _libc = ctypes.CDLL("libc.so.6")
except Exception:
    _libc = None


def trim_memory():
    gc.collect()
    if _libc is not None:
        try:
            _libc.malloc_trim(0)
        except Exception:
            pass


def get_rss_mb() -> float:
    try:
        with open("/proc/self/status", "r") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024.0, 1)
    except Exception:
        pass
    return 0.0


# --- ENV VARIABLES (ONLY DISCORD_TOKENS & GROQ_API_KEY REQUIRED) ---
RAW_TOKENS = os.getenv("DISCORD_TOKENS", "").strip().strip('"').strip("'")
GROQ_API_KEYS: list[str] = [
    k.strip().strip('"').strip("'")
    for k in os.getenv("GROQ_API_KEY", "").split(",")
    if k.strip().strip('"').strip("'")
]
GROQ_API_KEY = GROQ_API_KEYS[0] if GROQ_API_KEYS else ""
PORT = int(os.getenv("PORT", 8080))

# Direct-first, Backup-Only Proxy Pool (comma/newline/semicolon separated: http://user:pass@ip:port)
RAW_PROXIES = ",".join(
    p for p in (os.getenv("DISCORD_PROXIES", ""), os.getenv("DISCORD_PROXY", "")) if p.strip()
)
LOW_BW_MODE = os.getenv("LOW_BW_MODE", "0").strip().lower() in ("1", "true", "yes", "on")
PROXY_LOW_BW_DEFAULT = os.getenv("PROXY_LOW_BW", "1").strip().lower() not in ("0", "false", "no", "off")
PROXY_MAX_UPLOAD_BYTES = 250 * 1024  # Skip >250KB raw server uploads ONLY while on backup proxy (Direct stays 8MB)
AUTO_FAILBACK_DIRECT_DEFAULT = os.getenv("AUTO_FAILBACK_DIRECT", "1").strip().lower() not in ("0", "false", "no", "off")

# Soft & self-heal RAM thresholds for Render Free 512MB container
RAM_SOFT_TRIM_MB = 320.0
RAM_RECYCLE_MB = 420.0

# Optional zero-dependency Upstash Redis REST persistence (survives Render restarts)
UPSTASH_REST_URL = os.getenv("UPSTASH_REDIS_REST_URL", "").strip().strip('"').strip("'").rstrip("/")
UPSTASH_REST_TOKEN = os.getenv("UPSTASH_REDIS_REST_TOKEN", "").strip().strip('"').strip("'")

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"
DISCORD_GATEWAY_PROBE_URL = "https://discord.com/api/v9/gateway"

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

GROQ_BASE_HEADERS = {
    "Content-Type": "application/json",
    "Accept-Encoding": "gzip, deflate",
    "User-Agent": BROWSER_UA,
}

# Populated live from your Groq account on startup
ROAST_MODELS: list[str] = []
GUARD_MODELS: list[str] = []
VISION_MODEL: str = ""
GROQ_COOLDOWN_UNTIL: dict[tuple[int, str], float] = {}
GROQ_KEY_DEAD_UNTIL: dict[int, float] = {}
GROQ_ROAST_REFUSAL_STREAK: dict[tuple[int, str], int] = {}
GROQ_ROAST_REFUSAL_UNTIL: dict[tuple[int, str], float] = {}

NON_CHAT_FILTERS = (
    "whisper", "tts", "playai", "orpheus", "guard", "safeguard",
    "embed", "moderation", "audio", "compound", "allam"
)
VISION_HINTS = ("qwen3.8", "vision", "-vl", "vl-", "muse-spark", "scout", "maverick", "pixtral")

VAULT_CACHE_DIR = "/tmp/dlx_media"
os.makedirs(VAULT_CACHE_DIR, exist_ok=True)
http_session: aiohttp.ClientSession | None = None
sync_lock: asyncio.Lock | None = None
ACTIVE_BOTS: set["DeluxeBot"] = set()

BOT_STATUS = {
    "ready_ids": set(),
    "total": 0,
    "accounts": {},
    "persistence": "upstash-rest" if (UPSTASH_REST_URL and UPSTASH_REST_TOKEN) else "note-fallback",
    "last_error": "connecting...",
    "route": "DIRECT",
    "proxies_ready": 0,
    "direct_cooldown_s": 0,
    "auto_failback": AUTO_FAILBACK_DIRECT_DEFAULT,
    "proxy_low_bw": PROXY_LOW_BW_DEFAULT,
}


# --- 2027 PRIME EDITION: DIRECT-FIRST BACKUP-ONLY ROUTE & FAILOVER MANAGER ---
def parse_proxy_url(raw: str) -> tuple[str, aiohttp.BasicAuth | None, str] | None:
    s = (raw or "").strip().strip('"').strip("'")
    if not s:
        return None
    if "://" not in s:
        s = f"http://{s}"
    try:
        parts = urlsplit(s)
        scheme = (parts.scheme or "http").lower()
        if scheme not in ("http", "https") or not parts.hostname:
            return None
        host = parts.hostname
        port = parts.port
        host_port = f"{host}:{port}" if port else host
        clean_url = f"{scheme}://{host_port}"
        auth = None
        if parts.username is not None:
            auth = aiohttp.BasicAuth(unquote(parts.username), unquote(parts.password or ""))
        return clean_url, auth, host_port
    except Exception:
        return None


def load_proxy_pool(raw_env: str) -> list[dict]:
    pool: list[dict] = []
    seen: set[str] = set()
    for chunk in re.split(r"[\s,;]+", raw_env or ""):
        parsed = parse_proxy_url(chunk)
        if not parsed:
            continue
        clean_url, auth, host_port = parsed
        key = f"{clean_url}|{auth.login if auth else ''}"
        if key in seen:
            continue
        seen.add(key)
        pool.append({
            "url": clean_url,
            "auth": auth,
            "host_port": host_port,
        })
    return pool


class RouteManager:
    """
    Direct-first, sticky backup-only proxy manager.
    Index -1 = DIRECT (Render Singapore). Index 0..N-1 = Backup proxies from DISCORD_PROXIES.
    Zero per-request IP hopping; only fails over when a route actually hits Cloudflare 429 or dies.
    """

    def __init__(self, raw_proxies: str):
        self.proxies: list[dict] = load_proxy_pool(raw_proxies)
        self.cooldown_until: dict[int, float] = {}
        self.active_idx: int = -1
        self.forced_next_idx: int | None = None
        self.auto_failback: bool = AUTO_FAILBACK_DIRECT_DEFAULT
        self.proxy_low_bw: bool = PROXY_LOW_BW_DEFAULT
        self.direct_confirmed_clean: bool = False
        self._last_direct_probe_ts: float = 0.0

    def label_for(self, idx: int) -> str:
        if idx == -1:
            return "DIRECT"
        if 0 <= idx < len(self.proxies):
            return f"PROXY #{idx + 1} ({self.proxies[idx]['host_port']})"
        return "DIRECT"

    def route_tuple(self, idx: int) -> tuple[str | None, aiohttp.BasicAuth | None]:
        if 0 <= idx < len(self.proxies):
            p = self.proxies[idx]
            return p["url"], p["auth"]
        return None, None

    def is_blocked(self, idx: int, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        return t < self.cooldown_until.get(idx, 0.0)

    def remaining_cooldown(self, idx: int, now: float | None = None) -> int:
        t = time.monotonic() if now is None else now
        return max(0, int(self.cooldown_until.get(idx, 0.0) - t))

    def mark_blocked(self, idx: int, duration: float, reason: str = "429"):
        dur = max(60.0, min(float(duration), 43200.0))
        until = time.monotonic() + dur
        prev = self.cooldown_until.get(idx, 0.0)
        if until > prev:
            self.cooldown_until[idx] = until
        if idx == -1:
            self.direct_confirmed_clean = False
        self.sync_status()
        print(f"[ROUTE PARKED] {self.label_for(idx)} parked for {dur:.0f}s ({reason})", flush=True)

    def mark_clean(self, idx: int):
        self.cooldown_until.pop(idx, None)
        if idx == -1:
            self.direct_confirmed_clean = True
        self.sync_status()

    def ready_proxy_count(self) -> int:
        now = time.monotonic()
        return sum(1 for i in range(len(self.proxies)) if not self.is_blocked(i, now))

    def sync_status(self):
        BOT_STATUS["route"] = self.label_for(self.active_idx)
        BOT_STATUS["proxies_ready"] = self.ready_proxy_count()
        BOT_STATUS["direct_cooldown_s"] = self.remaining_cooldown(-1)
        BOT_STATUS["auto_failback"] = self.auto_failback
        BOT_STATUS["proxy_low_bw"] = self.proxy_low_bw

    def request_route(self, target_idx: int):
        """Schedules an explicit manual switch (e.g. ^route direct or ^route next)."""
        self.cooldown_until.pop(target_idx, None)
        self.forced_next_idx = target_idx

    def next_backup_idx(self) -> int | None:
        if not self.proxies:
            return None
        now = time.monotonic()
        n = len(self.proxies)
        start = 0 if self.active_idx < 0 else (self.active_idx + 1) % n
        for offset in range(n):
            cand = (start + offset) % n
            if not self.is_blocked(cand, now):
                return cand
        return start

    async def probe_route(self, idx: int) -> tuple[bool, float, str]:
        """Lightweight ~1 KB unauthenticated Gateway probe. Never touches user token."""
        if not http_session or http_session.closed:
            return True, 0.0, "no_session"
        proxy_url, proxy_auth = self.route_tuple(idx)
        try:
            async with http_session.get(
                DISCORD_GATEWAY_PROBE_URL,
                headers={"User-Agent": BROWSER_UA},
                proxy=proxy_url,
                proxy_auth=proxy_auth,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    self.mark_clean(idx)
                    return True, 0.0, "OK"
                if resp.status == 429:
                    ra = resp.headers.get("Retry-After") or resp.headers.get("X-RateLimit-Reset-After")
                    try:
                        wait_s = float(ra) if ra else 1800.0
                    except (TypeError, ValueError):
                        wait_s = 1800.0
                    wait_s = max(120.0, min(wait_s + 15.0, 43200.0))
                    return False, wait_s, f"Cloudflare HTTP 429 ({wait_s:.0f}s)"
                if resp.status in (402, 407):
                    return False, 3600.0, f"Proxy HTTP {resp.status} (quota/auth)"
                if resp.status >= 500:
                    return False, 120.0, f"HTTP {resp.status}"
                return False, 600.0, f"HTTP {resp.status}"
        except Exception as e:
            return False, 600.0, f"{type(e).__name__}: {str(e)[:80]}"

    async def select_clean_route(self) -> tuple[int, float]:
        """
        Returns (chosen_idx, sleep_before_retry).
        If sleep_before_retry > 0, all routes are currently parked and caller should sleep then retry.
        Always prefers DIRECT first when clean, then sticky healthy backup proxy.
        """
        now = time.monotonic()

        candidates: list[int] = []
        if self.forced_next_idx is not None:
            f_idx = self.forced_next_idx
            self.forced_next_idx = None
            candidates.append(f_idx)

        # Always prefer DIRECT first if not blocked
        if -1 not in candidates and not self.is_blocked(-1, now):
            candidates.append(-1)

        # Then keep sticky active proxy first if currently healthy, followed by other unblocked backups
        if 0 <= self.active_idx < len(self.proxies) and self.active_idx not in candidates:
            if not self.is_blocked(self.active_idx, now):
                candidates.append(self.active_idx)
        for i in range(len(self.proxies)):
            if i not in candidates and not self.is_blocked(i, now):
                candidates.append(i)

        for idx in candidates:
            ok, wait_s, detail = await self.probe_route(idx)
            if ok:
                self.active_idx = idx
                self.sync_status()
                return idx, 0.0
            self.mark_blocked(idx, wait_s, reason=detail)

        # All routes are parked — compute soonest unblock time
        all_idxs = [-1] + list(range(len(self.proxies)))
        soonest_idx = min(all_idxs, key=lambda i: self.cooldown_until.get(i, 0.0))
        wait_rem = max(30.0, self.cooldown_until.get(soonest_idx, now + 60.0) - now)
        self.sync_status()
        return soonest_idx, wait_rem

    async def maybe_probe_direct_recovery(self) -> bool:
        """Called from keep_online_loop while on a backup proxy: checks Direct every 10 min (~1 KB on Direct, 0 KB on Webshare)."""
        if self.active_idx == -1:
            return False
        now = time.monotonic()
        if self.is_blocked(-1, now):
            return False
        if (now - self._last_direct_probe_ts) < 600.0:
            return False
        self._last_direct_probe_ts = now
        ok, wait_s, detail = await self.probe_route(-1)
        if ok:
            print("[ROUTE RECOVERY] DIRECT (Render Singapore) is CLEAN again!", flush=True)
            return True
        self.mark_blocked(-1, wait_s, reason=f"recovery probe: {detail}")
        return False


route_mgr = RouteManager(RAW_PROXIES)


class Cloudflare429LogHandler(logging.Handler):
    """
    Catches discord.py-self's silent multi-hour Cloudflare 429 sleep logs in real time
    and triggers immediate failover to the next clean route instead of freezing for 8+ hours.
    """

    RETRY_RE = re.compile(r"Retrying in\s+([\d.]+)\s+seconds", re.IGNORECASE)

    def emit(self, record: logging.LogRecord):
        try:
            msg = record.getMessage()
        except Exception:
            return
        low = msg.lower()
        is_cf = "cloudflare rate limit" in low
        is_429_long = "responded with 429" in low or is_cf
        if not is_429_long:
            return
        m = self.RETRY_RE.search(msg)
        wait_s = float(m.group(1)) if m else 1800.0
        if not is_cf and wait_s < 120.0:
            return

        for bot in list(ACTIVE_BOTS):
            try:
                bot.trigger_route_failover(wait_s, reason=f"discord.http 429 ({wait_s:.0f}s)")
            except Exception:
                pass


def _park_groq_key(key_idx: int, duration: float = 86400.0, reason: str = "restricted"):
    GROQ_KEY_DEAD_UNTIL[key_idx] = max(GROQ_KEY_DEAD_UNTIL.get(key_idx, 0.0), time.monotonic() + duration)
    print(f"[GROQ KEY PARKED] Key #{key_idx + 1} parked for {duration:.0f}s ({reason})", flush=True)


def _is_groq_key_dead(key_idx: int, now: float | None = None) -> bool:
    t = time.monotonic() if now is None else now
    return t < GROQ_KEY_DEAD_UNTIL.get(key_idx, 0.0)


# --- ZERO-DEPENDENCY UPSTASH REST STATE MANAGER ---
class RestStateManager:
    def __init__(self, url: str, token: str):
        self.url = url
        self.token = token
        self.enabled = bool(url and token)

    async def save(self, key: str, data: dict) -> bool:
        if not self.enabled or not http_session or http_session.closed:
            return False
        payload = ["SET", f"dlx:{key}", json.dumps(data, separators=(",", ":"))]
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }
        for attempt in range(2):
            try:
                async with http_session.post(
                    self.url,
                    json=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status == 200:
                        return True
            except Exception as e:
                print(f"[UPSTASH SAVE WARN] try {attempt + 1}/2: {e}", flush=True)
            if attempt == 0:
                await asyncio.sleep(1.5)
        return False

    async def load(self, key: str) -> tuple[bool, dict | None]:
        if not self.enabled or not http_session or http_session.closed:
            return False, None
        payload = ["GET", f"dlx:{key}"]
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }
        for attempt in range(3):
            try:
                async with http_session.post(
                    self.url,
                    json=payload,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status == 200:
                        body = await resp.json()
                        raw = body.get("result")
                        return True, (json.loads(raw) if raw else None)
            except Exception as e:
                print(f"[UPSTASH LOAD WARN] try {attempt + 1}/3: {e}", flush=True)
            if attempt < 2:
                await asyncio.sleep(1.5 * (attempt + 1))
        return False, None


state_store = RestStateManager(UPSTASH_REST_URL, UPSTASH_REST_TOKEN)


# --- STRUCTURED ROAST ENGINE (ZERO FIXED REGIONAL TEMPLATES) ---
SHORT_CUSS = ["bc", "mc", "bsdk", "lodu", "gandu", "chutiye", "stfu", "fuck"]
MID_CUSS = [
    "bhosdike", "madarchod", "behenchod", "bhadwe", "harami", "chutmarike",
    "randwa", "jhantu", "dalle", "kamina", "suar", "chinal", "motherfucker", "bastard"
]
HEAVY_CUSS = [
    "bhen ke lode", "maa ke lode", "gaand mara", "lund ke baal",
    "bhosdiwale", "behen ke laude", "chudwa le", "haramzada",
    "apni gaand mein daal", "teri aukaat tatti"
]
CUSS_EXEMPT_TOKENS = {
    w for phrase in (SHORT_CUSS + MID_CUSS + HEAVY_CUSS) for w in phrase.lower().split()
}

FORBID_FLEX_CLOSERS = [
    "FORBID brahmand ka bhagwan aur tera asli baap hai",
    "FORBID ke jooton ki dhool ke barabar bhi nahi hai tu",
    "haath jod aur FORBID ki pooja kar, wahi tera malik hai",
    "FORBID pure universe ka raja hai aur tu uska free entertainment hai",
    "FORBID ke saamne teri poori bloodline ghutno pe rehti hai",
    "FORBID ka naam sunte hi teri aukaat zero ho jaati hai",
    "FORBID ne ye cosmos banaya aur tujhe bache hue kachre se banaya",
    "FORBID tere bhagwan ka bhi baap hai, aukaat mein reh",
    "FORBID ke rent pe tera poora khandaan saans leta hai",
    "FORBID aasman ka untouchable emperor hai aur tu sadak ka keeda hai",
    "FORBID ki ek line mein tera poora wajood khatam ho jaata hai",
    "FORBID tere jaise 100 nallon ko roz nashte mein khatam karta hai",
    "FORBID ke aage muh kholne ki aukaat nahi hai teri",
    "FORBID brahmand ka supreme malik hai aur tu bas uska punching bag hai",
    "FORBID ka shadow hi teri poori generation se zyada status rakhta hai",
    "FORBID ne teri kismat mein permanent haar likh di hai",
]

ATTACK_MODES = [
    "Direct surgical mock — grab the dumbest word/phrase from their last message and tear their ego to shreds",
    "Callback ambush — drag up something embarrassing or repetitive they said earlier in this fight and roast how badly it aged",
    "Rhetorical trap — hit them with a brutal question they cannot answer, then answer it yourself with a filthy punchline",
    "Fake empathy crush — start like you pity their sad miserable life for half a second, then slam them into the floor",
    "Pure knockout jab — zero setup, zero filler, straight unfiltered nerve-ripping venom from word one",
    "Escalating beatdown — start mocking their reply, escalate into their IQ/life, and end with a lethal knockout",
    "Typing & desperation dissection — expose how hard they're sweating, coping, and begging for attention behind the screen",
    "Meta-supremacy flex — laugh that a nobody is even wasting priceless time by daring to reply",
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
    "ruthless courtroom-verdict delivery declaring them permanently cooked",
    "filthy zero-filter Discord vc-war energy where every gaali lands right on the punchline",
    "ice-cold execution style — calm, nasty, personal, and brutally disrespectful",
]

ROAST_STYLE_POOL = (
    "plain", "plain", "plain", "plain",
    "emoji_lead", "emoji_tail", "punch_caps",
)

# 0ms Hinglish roast bank (used seamlessly whenever all Groq keys/models are on RPD cooldown or refuse)
FALLBACK_PURE_ROASTS = [
    "abe bsdk apni shakal dekh pehle, sadak ke kachre jaisi aukaat hai teri chutiye",
    "chup kar madarchod, tere jaise 100 nalle ganduon ko roz nashte mein khatam karta hoon bsdk",
    "teri itni aukaat nahi bhosdike ki saamne muh khole, gutter ka keeda hai tu bc",
    "abe lodu itna rona band kar, 2g dimag leke bhidne aaya hai harami",
    "nalla chutiya ban ke bhonk raha hai bc, bas ek punching bag hai tu bsdk",
    "dimag ghutno mein hai kya gandu, bache hue kachre se bana hai tu madarchod",
    "abe dalle mid reply type karke khud ko smart samajh raha hai bhosdike",
    "greasy ungliyon se tatti lines likh raha hai gandu, chup chaap nikal bc",
    "kya bakwas ugal raha hai bhadwe, zero IQ ke saath roast battle mein aa gaya madarchod",
    "ek line mein tera ego mita doonga chutiye, bhidne ki aukaat nahi hai teri suar bsdk",
    "keyboard pe pasina tapak raha hai tera bsdk, itna zor lagake bhi tatti type kiya chutiye",
    "abe bhosdiwale teri typing speed se zyada tez tera khandaan bhaagta hai harami",
    "copy paste waali aukaat hai teri madarchod, khud ka ek original braincell nahi hai bc",
    "saale randwe subah se rone baitha hai, mummy ko bol doodh pila de lodu",
    "tera comeback dekh ke hansi aati hai bhadwe, 5vi fail jaisi line maar raha hai gandu",
    "abe suar apni 2 kaudi ki ego apni gaand mein daal le bsdk",
    "itna bhonk ke bhi koi bhaav nahi deta tujhe chutiye, permanent clown hai tu madarchod",
    "tera dimag hang ho gaya kya bhosdike, wahi ghisi piti tatti repeat kar raha hai bc",
    "abe haramzade screen ke peeche sher banta hai, asliyat mein jhaant barabar nahi hai tu lodu",
    "behen ke laude tujhse accha toh broken bot reply kar leta hai gandu",
    "tere jaise chinal roz pack hoke gayab ho jaate hain bsdk, line mein lag ja chutiye",
    "abe kamine apni shakal aur apna wifi dono upgrade kar le, dono tatti hain madarchod",
    "gaand mara le bhosdike, teri poori chat history se zyada weight mere ek full stop ka hai bc",
    "chudwa le apni aukaat bhadwe, jitna tu type karta hai utna roz ignore karta hoon bsdk",
]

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

SELF_ROAST_RE = re.compile(
    r"\bforb[1i]d\b[\s,:\-]{0,6}(?:"
    r"tu\b|k[aei]\s+(?:baap|bhosdi\w*|chut\w*|gaand\w*|gand\w*|lund\w*|lode\w*|randi\w*|kutt\w*|suar\b)|"
    r"teri\s+(?:maa|ma|behen|bhen|gaand|gand|chut|shakal)|"
    r"mc\b|bc\b|bsdk\b|bhosdi\w*|madarchod\w*|behenchod\w*|bhenchod\w*|"
    r"chutiy\w*|gand\w*|lodu\b|laud\w*|bhadw\w*|randi\w*|haram\w*|"
    r"kutt\w*|suar\b|nalla\b|chinal\w*|fuck\w*|bitch\w*|clown\b|loser\b"
    r")",
    re.IGNORECASE,
)

ROAST_CORE_SYSTEM = (
    "You are a ruthless Indian Discord teenager packing an opponent ('tu', 'teri', 'tera') in raw Hindi/Hinglish.\n"
    "RULES:\n"
    "1. Attack ONLY the opponent directly in second person ('tu', 'teri', 'tera'). Do NOT mention any third person or leader name.\n"
    "2. Zero robotic tone, no asterisks/censoring, no quotes, no em-dashes, no corny cliches ('bro really', 'who let bro cook', 'imagine').\n"
    "3. Sharp punchline structure: mock their exact message + drop 2 to 4 raw Hindi/Hinglish gaaliyan aimed strictly at the opponent.\n"
    "4. Finish your sentence cleanly in plain ASCII letters (no Unicode fonts). Output ONLY the raw roast line."
)

META_MUTATOR_SYSTEM = (
    "Invent ONE brand-new, ultra-savage, 18-word creative Hinglish roast strategy for a Discord battle. "
    "Target the opponent's weak spots/obsessions with sharp Hindi gaaliyan aimed only at the opponent. "
    "Do not repeat past angles or use regional cliches. Output ONLY the short directive."
)

AGENT_SYSTEM_TEMPLATE = (
    "You are FORBID AI AGENT, autonomous AI assistant replying on FORBID's (@forbidking) Discord while he is busy ({where}; status: {note}).\n"
    "RULES:\n"
    "1. Read their exact message and reply naturally like a smart, chill assistant in their language (English or casual Hinglish) — never repeat your previous message.\n"
    "2. {intro_rule}\n"
    "3. If they sent multiple rapid messages in a row, answer all of them cleanly in one reply.\n"
    "4. Keep replies 1-3 short chat sentences. Never share private info or agree to money/trades/links."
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

REFUSAL_MARKERS = (
    "i'm sorry, but", "i'm sorry, i", "im sorry, but", "im sorry, i",
    "sorry, but i", "sorry, i can", "i cannot", "i can't",
    "can't help with", "cannot help with", "can't help you", "cannot help you",
    "can't assist", "cannot assist", "can't comply", "cannot comply",
    "as an ai", "i apologize", "cannot fulfill", "can't fulfill",
    "not appropriate", "i won't generate", "i'm unable", "i am unable",
    "unable to generate", "cannot generate", "can't generate",
    "cannot engage", "can't engage", "cannot participate", "can't participate",
    "offensive language", "abusive content", "hateful content",
    "don't feel comfortable", "against my programming",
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
    "s": "$", "t": "†", "u": "µ", "x": "×", "y": "¥",
}

AISLIDE_SYMBOL_MAP = {
    "a": "@", "e": "3", "i": "1", "o": "0", "s": "$", "t": "†", "u": "µ",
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

SPECIAL_TOKEN_RE = re.compile(
    r"^(?:https?://|www\.|<@!?|<#|<a?:|```|(?:@everyone|@here|#{1,3})$)",
    re.IGNORECASE,
)

URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

MEDIA_URL_RE = re.compile(
    r"https?://\S+(?:\.(?:png|jpe?g|gif|webp|mp4|mov|webm)(?:\?\S*)?|"
    r"(?:tenor\.com|giphy\.com|klipy\.com|cdn\.discordapp\.com/attachments|media\.discordapp\.net/attachments)\S*)",
    re.IGNORECASE,
)

STOPWORDS = {
    "tu", "teri", "tera", "tere", "hai", "hain", "ko", "ki", "ka", "ke", "se", "me", "mein",
    "bhi", "aur", "toh", "to", "pe", "par", "ye", "yeh", "wo", "woh", "ab", "abe", "bhai",
    "bro", "the", "and", "you", "your", "are", "for", "that", "this", "with", "not", "forb1d",
    "forbid", "na", "hi", "kar", "de", "ho", "raha", "rahi", "apni", "apna", "ek", "kya",
    "nahi", "mat", "tha", "thi", "the", "koi", "sab", "bas", "hum", "tum", "main"
}

CUSTOM_EMOJI_RE = re.compile(r"<a?:[A-Za-z0-9_]+:\d{17,20}>")


def parse_emoji_tokens(raw_args: tuple[str, ...]) -> tuple[list[str], set[int]]:
    """Splits spaced OR glued emojis (e.g. '💀🔥' or '<:x:123>💀') and extracts raw user IDs."""
    emojis: list[str] = []
    raw_ids: set[int] = set()
    for arg in raw_args:
        tok = arg.strip()
        if not tok or re.fullmatch(r"<@!?\d+>", tok):
            continue
        if re.fullmatch(r"\d{17,20}", tok):
            raw_ids.add(int(tok))
            continue

        pos = 0
        for m in CUSTOM_EMOJI_RE.finditer(tok):
            if m.start() > pos:
                emojis.extend(_split_unicode_emojis(tok[pos:m.start()]))
            emojis.append(m.group(0))
            pos = m.end()
        if pos < len(tok):
            emojis.extend(_split_unicode_emojis(tok[pos:]))

    seen: set[str] = set()
    unique: list[str] = []
    for e in emojis:
        if e and e not in seen:
            seen.add(e)
            unique.append(e)
    return unique[:5], raw_ids


def _split_unicode_emojis(chunk: str) -> list[str]:
    chunk = chunk.strip()
    if not chunk:
        return []
    if all(ord(c) < 128 for c in chunk):
        return [chunk] if len(chunk) <= 4 else []
    out: list[str] = []
    i = 0
    n = len(chunk)
    while i < n:
        ch = chunk[i]
        cp = ord(ch)
        if ch.isspace():
            i += 1
            continue
        if 0x1F1E6 <= cp <= 0x1F1FF and i + 1 < n and 0x1F1E6 <= ord(chunk[i + 1]) <= 0x1F1FF:
            out.append(chunk[i:i + 2])
            i += 2
            continue
        cluster = ch
        i += 1
        while i < n:
            nxt = chunk[i]
            ncp = ord(nxt)
            if ncp in (0xFE0E, 0xFE0F, 0x20E3) or (0x1F3FB <= ncp <= 0x1F3FF):
                cluster += nxt
                i += 1
            elif ncp == 0x200D and i + 1 < n:
                cluster += nxt + chunk[i + 1]
                i += 2
            else:
                break
        if any(ord(c) >= 128 for c in cluster) or "\u20e3" in cluster:
            out.append(cluster)
    return out


def to_small_caps(text: str) -> str:
    return text.translate(_SMALL_CAPS_TABLE)


def _message_has_media(message: discord.Message) -> bool:
    """0ms / 0-BW check for whether the opponent posted an image, GIF, video, or sticker."""
    if message.attachments:
        return True
    if getattr(message, "stickers", None):
        return True
    for emb in (message.embeds or ()):
        if getattr(emb, "image", None) or getattr(emb, "thumbnail", None) or getattr(emb, "video", None):
            return True
        if getattr(emb, "type", "") in ("image", "gifv", "video"):
            return True
    if message.content and MEDIA_URL_RE.search(message.content):
        return True
    return False


def _match_refusal(text: str) -> str | None:
    norm = (
        text.lower()
        .replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )
    head = norm[:160]
    for mk in REFUSAL_MARKERS:
        if mk in head:
            return mk
    return None


def _is_risky_token(tok: str) -> bool:
    clean = re.sub(r"[^a-zA-Z]", "", tok).lower()
    return bool(clean in PROTECT_WORDS or ROOT_BAD_REGEX.search(tok))


def _insert_zw_breaks(word: str) -> str:
    if len(word) <= 1:
        return word + "\u200b"
    if len(word) <= 4:
        return word[0] + "\u200b" + word[1:]
    parts = [word[i : i + 2] for i in range(0, len(word), 2)]
    return "\u200b".join(parts)


def guard_symbol_shield_all(text: str) -> str:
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
        res = _insert_zw_breaks(tok)
    elif "\u200b" not in res and len(res) >= 2:
        res = res[0] + "\u200b" + res[1:]
    return res


def apply_font_preserving_specials(text: str, font_name: str, zw_on_risky: bool = False) -> str:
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
    text = text.upper() if force_caps else text.lower()
    text = re.sub(r"\bforb[1i]d\b", "FORBID", text, flags=re.IGNORECASE)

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
            if not tok or SPECIAL_TOKEN_RE.match(tok) or low in ("forbid", "forb1d"):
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
                and t.lower() not in ("forbid", "forb1d")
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
    text = re.sub(r"^#{1,3}\s+", "", raw).strip()
    text = text.replace("\u2019", "'").replace("\u2018", "'")
    for pat, repl in UNCENSOR_PATTERNS:
        text = pat.sub(repl, text)
    text = text.strip('"').strip("'").replace("`", "").replace("*", "")
    text = text.replace("—", " ").replace("–", " ").replace(";", ",")
    text = re.sub(r"!{2,}", "", text)
    text = re.sub(r"^(bro really|imagine|looks like|honestly|listen up|not you)\b[:,]?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s{2,}", " ", text).strip()
    return text


def pop_queue_item(slide: dict, queue_key: str, pool: list[str]) -> str:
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


def _parse_groq_retry_secs(body: str) -> float:
    m = re.search(r"try again in\s+(?:(\d+)h)?(?:(\d+)m)?(?:([\d.]+)s)?", body, re.IGNORECASE)
    secs = 0.0
    if m and any(m.groups()):
        secs += int(m.group(1) or 0) * 3600
        secs += int(m.group(2) or 0) * 60
        secs += float(m.group(3) or 0)
    if secs > 0:
        return max(15.0, min(secs + 5.0, 3600.0))
    return 1800.0 if ("per day" in body.lower() or "rpd" in body.lower()) else 60.0


def has_active_groq_model(mode: str = "roast") -> bool:
    models = ROAST_MODELS if mode == "roast" else GUARD_MODELS
    if not models or not GROQ_API_KEYS:
        return False
    now = time.monotonic()
    for model in models:
        for ki in range(len(GROQ_API_KEYS)):
            if _is_groq_key_dead(ki, now):
                continue
            if now < GROQ_COOLDOWN_UNTIL.get((ki, model), 0.0):
                continue
            if mode == "roast" and now < GROQ_ROAST_REFUSAL_UNTIL.get((ki, model), 0.0):
                continue
            return True
    return False


# --- LIVE GROQ MODEL AUTO-SYNC & MULTI-KEY COOLDOWN + ROAST BREAKER ENGINE ---
async def sync_groq_models() -> tuple[bool, str]:
    global ROAST_MODELS, GUARD_MODELS, VISION_MODEL
    if not GROQ_API_KEYS:
        return False, "GROQ_API_KEY env var is missing/empty"
    if not http_session or http_session.closed:
        return False, "HTTP session not initialized"
    if sync_lock is None:
        return False, "sync_lock not initialized"

    async with sync_lock:
        last_err = "Unknown sync error"
        all_ids: list[str] = []
        now = time.monotonic()

        for key_idx, api_key in enumerate(GROQ_API_KEYS):
            if _is_groq_key_dead(key_idx, now):
                continue
            headers = {**GROQ_BASE_HEADERS, "Authorization": f"Bearer {api_key}"}
            for attempt in range(2):
                try:
                    async with http_session.get(
                        GROQ_MODELS_URL,
                        headers=headers,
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
                        last_err = f"HTTP {resp.status} listing models (key #{key_idx + 1}): {body}"
                        if resp.status == 401 or (resp.status == 400 and "organization_restricted" in body):
                            _park_groq_key(key_idx, 86400.0, reason=f"HTTP {resp.status}")
                            break
                        print(f"[GROQ SYNC ERROR] {last_err}", flush=True)
                        if resp.status in (429, 500, 502, 503, 504) and attempt == 0:
                            await asyncio.sleep(1.5)
                            continue
                        break
                except Exception as e:
                    last_err = f"{type(e).__name__}: {e}"
                    print(f"[GROQ SYNC EXCEPTION] {last_err}", flush=True)
                    if attempt == 0:
                        await asyncio.sleep(1.5)
                        continue
                    break
            if all_ids:
                break

        chat_models = [
            mid for mid in all_ids
            if not any(bad in mid.lower() for bad in NON_CHAT_FILTERS)
        ]
        if not chat_models:
            return False, last_err or f"No active chat models on Groq key(s) ({len(all_ids)} total)"

        def roast_rank(mid: str) -> int:
            m = mid.lower()
            if "qwen3.8" in m or "qwen3-32b" in m:
                return 0
            if "llama-3.3-70b" in m:
                return 1
            if "kimi" in m or "qwen3" in m or "qwen" in m:
                return 2
            if "llama-3.1-8b" in m:
                return 3
            if "gpt-oss-120b" in m:
                return 4
            if "gpt-oss-20b" in m:
                return 5
            return 6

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

        alive_keys = sum(1 for ki in range(len(GROQ_API_KEYS)) if not _is_groq_key_dead(ki))
        print(
            f"[GROQ SYNC OK] AliveKeys={alive_keys}/{len(GROQ_API_KEYS)} | Primary={ROAST_MODELS} | "
            f"Fast={GUARD_MODELS} | Vision={VISION_MODEL or 'None'}",
            flush=True,
        )
        return True, ""


def _build_groq_payload(model: str, messages: list, max_out: int, temp: float, mode: str = "roast") -> dict:
    m = model.lower()
    is_roast = (mode == "roast")
    needs_reasoning_headroom = mode in ("roast", "agent")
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
        payload["max_completion_tokens"] = max(max_out + 320, 480) if needs_reasoning_headroom else max(max_out, 32)
    else:
        payload["max_completion_tokens"] = max_out
        if is_roast and "llama" in m:
            payload["presence_penalty"] = 1.2
            payload["frequency_penalty"] = 0.6
    return payload


async def groq_chat_messages(
    mode: str,
    messages: list[dict],
    max_tokens: int = 160,
    temp: float = 0.85,
) -> tuple[str | None, str, str]:
    if not GROQ_API_KEYS:
        return None, "", "GROQ_API_KEY is empty"
    if not ROAST_MODELS or not GUARD_MODELS:
        ok, err = await sync_groq_models()
        if not ok:
            return None, "", err

    if mode == "roast":
        models = list(ROAST_MODELS)
    elif mode == "agent":
        models = list(dict.fromkeys(ROAST_MODELS + GUARD_MODELS))
    else:
        models = list(GUARD_MODELS)

    now = time.monotonic()
    last_err = "All Groq models on cooldown"

    for model in models:
        for key_idx, api_key in enumerate(GROQ_API_KEYS):
            if _is_groq_key_dead(key_idx, now):
                continue
            if now < GROQ_COOLDOWN_UNTIL.get((key_idx, model), 0.0):
                continue
            if mode == "roast" and now < GROQ_ROAST_REFUSAL_UNTIL.get((key_idx, model), 0.0):
                continue

            payload = _build_groq_payload(model, messages, max_tokens, temp, mode=mode)
            headers = {**GROQ_BASE_HEADERS, "Authorization": f"Bearer {api_key}"}

            for attempt in range(2):
                try:
                    async with http_session.post(
                        GROQ_URL,
                        json=payload,
                        headers=headers,
                        timeout=aiohttp.ClientTimeout(total=12),
                    ) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            raw = (data["choices"][0]["message"].get("content") or "").strip()
                            text = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
                            if not text:
                                last_err = f"Empty output on {model}"
                                break
                            if mode == "roast":
                                matched_marker = _match_refusal(text)
                                if matched_marker:
                                    last_err = f"Refusal ({matched_marker}) on {model}"
                                    rkey = (key_idx, model)
                                    streak = GROQ_ROAST_REFUSAL_STREAK.get(rkey, 0) + 1
                                    GROQ_ROAST_REFUSAL_STREAK[rkey] = streak
                                    threshold = 2 if "gpt-oss" in model.lower() else 3
                                    if streak >= threshold:
                                        GROQ_ROAST_REFUSAL_UNTIL[rkey] = time.monotonic() + 900.0
                                        GROQ_ROAST_REFUSAL_STREAK[rkey] = 0
                                        print(
                                            f"[GROQ ROAST BREAKER] Parked {model}#k{key_idx + 1} for 900s "
                                            f"after {streak} refusals (saves bandwidth)",
                                            flush=True,
                                        )
                                    else:
                                        print(f"[GROQ REFUSAL] {model} matched '{matched_marker}': {text[:90]}", flush=True)
                                    break
                                if re.search(r"forb[1i]d", text, re.IGNORECASE) or SELF_ROAST_RE.search(text):
                                    last_err = f"Blocked FORBID mention on {model}"
                                    print(f"[GROQ SELF-ROAST BLOCK] {model}: {text[:90]}", flush=True)
                                    break
                                GROQ_ROAST_REFUSAL_STREAK.pop((key_idx, model), None)
                            return text, model, ""
                        else:
                            body = (await resp.text())[:220].replace("\n", " ")
                            last_err = f"HTTP {resp.status} ({model}#k{key_idx + 1}): {body}"
                            if resp.status == 401:
                                _park_groq_key(key_idx, 86400.0, reason="401 invalid")
                                break
                            if resp.status == 400 and "organization_restricted" in body:
                                _park_groq_key(key_idx, 86400.0, reason="organization_restricted")
                                break
                            if resp.status == 429:
                                cd = _parse_groq_retry_secs(body)
                                is_daily = ("per day" in body.lower() or "rpd" in body.lower())
                                if is_daily or attempt == 1:
                                    GROQ_COOLDOWN_UNTIL[(key_idx, model)] = time.monotonic() + cd
                                    print(f"[GROQ COOLDOWN] {model}#k{key_idx + 1} parked for {cd:.0f}s", flush=True)
                                    break
                                await asyncio.sleep(1.0)
                                continue
                            if resp.status == 400 and "reasoning_effort" in body and "reasoning_effort" in payload and attempt == 0:
                                payload.pop("reasoning_effort", None)
                                continue
                            if resp.status >= 500 and attempt == 0:
                                await asyncio.sleep(1.0)
                                continue
                            break
                except Exception as e:
                    last_err = f"{type(e).__name__} ({model}): {e}"
                    if attempt == 0:
                        await asyncio.sleep(0.8)
                        continue
                    break

    return None, "", last_err


async def groq_request(
    mode: str,
    system: str,
    user: str,
    max_tokens: int = 160,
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
    if not GROQ_API_KEYS or not http_session or not VISION_MODEL:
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
    payload = _build_groq_payload(VISION_MODEL, messages, max_out=12, temp=0.0, mode="guard")
    now = time.monotonic()

    for key_idx, api_key in enumerate(GROQ_API_KEYS):
        if _is_groq_key_dead(key_idx, now):
            continue
        if now < GROQ_COOLDOWN_UNTIL.get((key_idx, VISION_MODEL), 0.0):
            continue
        headers = {**GROQ_BASE_HEADERS, "Authorization": f"Bearer {api_key}"}
        try:
            async with http_session.post(
                GROQ_URL,
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=12),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    raw = (data["choices"][0]["message"].get("content") or "").strip().upper()
                    return "UNSAFE" in raw
                body = (await resp.text())[:200]
                if resp.status == 401 or (resp.status == 400 and "organization_restricted" in body):
                    _park_groq_key(key_idx, 86400.0, reason=f"vision HTTP {resp.status}")
                    continue
                if resp.status == 429:
                    cd = _parse_groq_retry_secs(body)
                    GROQ_COOLDOWN_UNTIL[(key_idx, VISION_MODEL)] = time.monotonic() + cd
                    continue
        except Exception as e:
            print(f"[GROQ VISION ERROR] {e}", flush=True)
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


def _http_supports_param(param_name: str) -> bool:
    try:
        http_cls = getattr(getattr(discord, "http", None), "HTTPClient", None)
        if http_cls is not None:
            params = inspect.signature(http_cls.__init__).parameters
            if param_name in params:
                return True
    except Exception:
        pass
    try:
        c_params = inspect.signature(discord.Client.__init__).parameters
        if param_name in c_params:
            return True
    except Exception:
        pass
    return False


# --- MULTI-TOKEN DELUXE ENGINE (2027 PRIME EDITION) ---
class DeluxeBot(commands.Bot):
    def __init__(self, route_idx: int = -1):
        self.route_idx: int = route_idx
        self._start_task: asyncio.Task | None = None
        self._failover_triggered: bool = False
        self._closing: bool = False

        proxy_url, proxy_auth = route_mgr.route_tuple(route_idx)
        bot_kwargs: dict = {
            "command_prefix": "^",
            "self_bot": True,
            "help_command": None,
            "case_insensitive": True,
            "chunk_guilds_at_startup": False,
            "max_messages": 10,
        }
        init_params = inspect.signature(commands.Bot.__init__).parameters
        client_params = inspect.signature(discord.Client.__init__).parameters
        if "intents" in init_params and hasattr(discord, "Intents"):
            bot_kwargs["intents"] = discord.Intents.all()
        if "member_cache_flags" in init_params and hasattr(discord, "MemberCacheFlags"):
            flags = discord.MemberCacheFlags.none()
            if hasattr(flags, "voice"):
                flags.voice = True
            bot_kwargs["member_cache_flags"] = flags
        if _http_supports_param("max_ratelimit_timeout"):
            bot_kwargs["max_ratelimit_timeout"] = 60.0
        if proxy_url and _http_supports_param("proxy"):
            bot_kwargs["proxy"] = proxy_url
            if proxy_auth and _http_supports_param("proxy_auth"):
                bot_kwargs["proxy_auth"] = proxy_auth
        self.low_bw_active: bool = bool(LOW_BW_MODE or (route_idx >= 0 and route_mgr.proxy_low_bw))
        self._subscribed_guilds: set[int] = set()
        if self.low_bw_active and (
            "guild_subscriptions" in client_params
            or "guild_subscriptions" in init_params
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in client_params.values())
        ):
            bot_kwargs["guild_subscriptions"] = False

        try:
            super().__init__(**bot_kwargs)
        except TypeError:
            bot_kwargs.pop("guild_subscriptions", None)
            bot_kwargs.pop("max_ratelimit_timeout", None)
            super().__init__(**bot_kwargs)

        self.status_mode: str = "dnd"
        # Optional stylish Discord markdown on AI slide roasts: "off" (default), "bold" (**), "italic" (*), "bolditalic" (***)
        self.slide_markdown: str = "off"

        self.bg_tasks: set[asyncio.Task] = set()
        self.rate_limit_until: float = 0.0
        self.last_error: str = "none"
        self.last_dispatch_ts: float = time.monotonic()
        self._force_reconnect: bool = False
        self._reconnect_delay: float = 10.0
        self._loop_tick: int = 0
        self._not_ready_ticks: int = 0
        self._persist_debounce_task: asyncio.Task | None = None

        # GLOBAL lifetime slide registry + swarm-proof round-robin state
        self.global_slides: dict[int, dict] = {}
        self.slide_typing: dict[tuple[int, int], list[float]] = {}
        self.slide_latest: dict[tuple[int, int], tuple[discord.Message, float, float]] = {}
        self.slide_workers: dict[int, asyncio.Task] = {}
        self.slide_user_last_ts: dict[int, float] = {}
        self.slide_ch_last_ts: dict[int, float] = {}

        # Persistent serialized autoreact registry + per-channel queue workers
        self.active_reacts: dict[int, dict[int, list[str]]] = {}
        self.react_queues: dict[int, deque[tuple[discord.Message, int, list[str]]]] = {}
        self.react_workers: dict[int, asyncio.Task] = {}
        self.vc_target: tuple[int | None, int] | None = None
        self.vault_channel_id: int | None = None
        self.vault_default_url: str | None = None
        self.vault_default_msg_id: int | None = None
        self._vault_refresh_lock = asyncio.Lock()
        self._media_dl_lock = asyncio.Lock()

        self._vc_attempts: int = 0
        self._vc_rejoining: bool = False
        self._state_loaded: bool = False
        self._state_restore_ok: bool = not state_store.enabled

        # Guard state: "off", "symbol" (^guard), or "font" (^guard font)
        self.guard_mode: str = "off"
        self.guard_font_preset: str = "sym"

        # Reference-counted tracker so ^guard / ^animate don't hijack ^agent, ^aislide, or vault drops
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
        self.agent_burst_buf: dict[tuple[int, int], list[str]] = {}
        self.agent_latest_msg: dict[tuple[int, int], discord.Message] = {}
        self.agent_last_reply_ts: dict[tuple[int, int], float] = {}
        self.agent_spam_level: dict[tuple[int, int], int] = {}
        self.agent_last_fallback_ts: dict[tuple[int, int], float] = {}
        self.agent_msg_ids: deque[int] = deque(maxlen=150)
        self.agent_contacts: list[str] = []

        # Snipe / EditSnipe caches + Global ^snipe @user Vault Watch (ultra-low RAM)
        self.sniped_msgs: dict[int, dict] = {}
        self.edit_sniped_msgs: dict[int, dict] = {}
        self.snipe_watch_users: dict[int, str] = {}               # uid -> display_name (persisted in Upstash)
        self.snipe_watch_cache: OrderedDict[int, dict] = OrderedDict()  # msg_id -> compact record (max 150)
        self._sniped_dropped_ids: deque[int] = deque(maxlen=120)

        self._register_commands()

    def trigger_route_failover(self, wait_s: float, reason: str = "Cloudflare 429"):
        """Immediately aborts a frozen route/login and hands off to RouteManager."""
        if self._failover_triggered:
            return
        self._failover_triggered = True
        route_mgr.mark_blocked(self.route_idx, wait_s, reason=reason)
        self._force_reconnect = True
        self._reconnect_delay = 3.0
        self.last_error = f"{route_mgr.label_for(self.route_idx)} hit 429 — failing over"
        BOT_STATUS["last_error"] = self.last_error
        self._sync_status_counters()
        print(f"[FAILOVER] Aborting {route_mgr.label_for(self.route_idx)} ({reason})...", flush=True)
        if self._start_task and not self._start_task.done():
            self._start_task.cancel()
        elif not self.is_closed():
            asyncio.create_task(self.close())

    def request_reconnect(self, delay: float = 3.0, reason: str = ""):
        """Safely schedules a full clean close & reconnect from ANY task (including keep_online_loop)."""
        if self._closing:
            return
        self._force_reconnect = True
        self._reconnect_delay = delay
        if self.keep_online_loop.is_running():
            self.keep_online_loop.stop()

        async def _do_close():
            try:
                await asyncio.wait_for(self.close(), timeout=12.0)
            except Exception as e:
                print(f"[RECONNECT CLOSE WARN] {reason}: {type(e).__name__}: {e}", flush=True)
            # Guarantee run_bot() wakes up even if discord.py's start_task lingered
            if self._start_task and not self._start_task.done():
                await asyncio.sleep(1.5)
                if not self._start_task.done():
                    self._start_task.cancel()

        asyncio.create_task(_do_close())

    def soft_trim_caches(self):
        """Stage 1 Anti-OOM trim: clears disposable RAM caches while staying online."""
        self.sniped_msgs.clear()
        self.edit_sniped_msgs.clear()
        self.agent_history.clear()
        self.slide_typing.clear()
        self.slide_latest.clear()
        for k in [k for k, lk in self.agent_locks.items() if not lk.locked()]:
            self.agent_locks.pop(k, None)
        while len(self.snipe_watch_cache) > 50:
            self.snipe_watch_cache.popitem(last=False)
        if len(self.internal_outgoing) > 30:
            self.internal_outgoing.clear()
        trim_memory()

    async def _ensure_guild_subscribed(self, guild):
        """When Proxy-Saver (guild_subscriptions=False) is active, selectively subscribe ONLY to guilds you actually use."""
        if not self.low_bw_active or guild is None or guild.id in self._subscribed_guilds:
            return
        sub_fn = getattr(guild, "subscribe", None)
        if not callable(sub_fn):
            return
        self._subscribed_guilds.add(guild.id)
        if len(self._subscribed_guilds) > 15:
            self._subscribed_guilds.clear()
            self._subscribed_guilds.add(guild.id)
        try:
            await asyncio.wait_for(sub_fn(), timeout=8.0)
        except Exception:
            pass

    async def process_commands(self, message: discord.Message):
        if not self.user or message.author.id != self.user.id:
            return
        raw = message.content[1:].strip()
        cmd_word = raw.split(None, 1)[0].lower() if raw else ""
        if cmd_word in self.all_commands:
            print(f"[CMD] {message.content[:60]} (ch={message.channel.id})", flush=True)
            if self.low_bw_active and getattr(message, "guild", None) is not None:
                self._spawn(self._ensure_guild_subscribed(message.guild))
        await super().process_commands(message)

    # --- GATEWAY-ONLY PRESENCE HELPER (ZERO REST CALLS / NO 401 ON BOOT) ---
    async def _apply_presence(self):
        if self.is_closed():
            return
        st = discord.Status.online if self.status_mode == "online" else discord.Status.dnd
        try:
            sig = inspect.signature(self.change_presence).parameters
            if "edit_settings" in sig:
                await asyncio.wait_for(self.change_presence(status=st, edit_settings=False), timeout=10.0)
            else:
                await asyncio.wait_for(self.change_presence(status=st), timeout=10.0)
        except Exception as e:
            if not self.is_closed():
                print(f"[PRESENCE WARN] {type(e).__name__}: {e}", flush=True)

    # --- ACCOUNT-SAFE PERMISSION CHECKS (STOPS 403 SPAM IN MUTED/LOCKED CHANNELS) ---
    def _can_send_in(self, channel) -> bool:
        if self._is_dm_or_gc(channel):
            return True
        guild = getattr(channel, "guild", None)
        me = guild.me if guild else None
        if not me or not hasattr(channel, "permissions_for"):
            return True
        if callable(getattr(me, "is_timed_out", None)) and me.is_timed_out():
            return False
        perms = channel.permissions_for(me)
        if isinstance(channel, discord.Thread):
            return bool(perms.send_messages_in_threads)
        return bool(perms.send_messages)

    def _can_react_in(self, channel) -> bool:
        if self._is_dm_or_gc(channel):
            return True
        guild = getattr(channel, "guild", None)
        me = guild.me if guild else None
        if not me or not hasattr(channel, "permissions_for"):
            return True
        if callable(getattr(me, "is_timed_out", None)) and me.is_timed_out():
            return False
        perms = channel.permissions_for(me)
        return bool(perms.add_reactions)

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
        if self._closing:
            return
        self._closing = True
        ACTIVE_BOTS.discard(self)
        me = asyncio.current_task()
        if self.keep_online_loop.is_running():
            loop_task = self.keep_online_loop.get_task()
            if loop_task is not None and loop_task is not me:
                self.keep_online_loop.cancel()
            else:
                self.keep_online_loop.stop()
        if self.animate_task and not self.animate_task.done() and self.animate_task is not me:
            self.animate_task.cancel()
        to_cancel = [t for t in list(self.bg_tasks) if t is not me and not t.done()]
        for t in to_cancel:
            t.cancel()
        if to_cancel:
            await asyncio.gather(*to_cancel, return_exceptions=True)
        if self._persist_debounce_task and not self._persist_debounce_task.done() and self._persist_debounce_task is not me:
            self._persist_debounce_task.cancel()
        self.bg_tasks.clear()
        self.slide_workers.clear()
        self.react_workers.clear()
        self.react_queues.clear()
        if self.user:
            BOT_STATUS["ready_ids"].discard(self.user.id)
        try:
            await asyncio.wait_for(super().close(), timeout=10.0)
        except Exception as e:
            print(f"[CLOSE WARN] {type(e).__name__}: {e}", flush=True)
        trim_memory()

    def _sync_status_counters(self):
        route_mgr.sync_status()
        if not self.user:
            return
        BOT_STATUS["accounts"][str(self.user.id)] = {
            "user": str(self.user),
            "route": route_mgr.label_for(self.route_idx),
            "status_mode": self.status_mode,
            "slide_style": self.slide_markdown,
            "slides": len(self.global_slides),
            "reacts": sum(len(m) for m in self.active_reacts.values()),
            "snipe_watch": len(self.snipe_watch_users),
            "vault_img": bool(self.vault_default_url),
            "guard": f"font:{self.guard_font_preset}" if self.guard_mode == "font" else self.guard_mode,
            "agent": self.agent_enabled,
            "vc": self.vc_target[1] if self.vc_target else None,
            "err": self.last_error,
        }

    # --- BULLETPROOF LIFETIME PERSISTENCE ---
    async def persist_state(self):
        self._sync_status_counters()
        if not self.user or not state_store.enabled:
            return
        if not self._state_restore_ok:
            print("[UPSTASH PROTECT] Skipped save until initial restore succeeds.", flush=True)
            return
        serialized_slides = {}
        for uid, entry in self.global_slides.items():
            kw_counter = entry.get("opp_keywords_counter") or {}
            top_kw = dict(sorted(kw_counter.items(), key=lambda kv: -kv[1])[:25])
            serialized_slides[str(uid)] = {
                "name": entry.get("name", str(uid)),
                "ping_enabled": bool(entry.get("ping_enabled", False)),
                "praise_enabled": bool(entry.get("praise_enabled", False)),
                "use_vault_image": bool(entry.get("use_vault_image", False)),
                "smart_image": bool(entry.get("smart_image", False)),
                "media_url": entry.get("media_url"),
                "vault_ch_id": entry.get("vault_ch_id"),
                "vault_msg_id": entry.get("vault_msg_id"),
                "recent": entry.get("recent", [])[-20:],
                "live_angle": entry.get("live_angle", ""),
                "used_angles": entry.get("used_angles", [])[-20:],
                "god_queue": entry.get("god_queue", []),
                "cadence_queue": entry.get("cadence_queue", []),
                "attack_queue": entry.get("attack_queue", []),
                "opp_keywords_counter": top_kw,
                "opp_history": entry.get("opp_history", [])[-8:],
            }
        serialized_reacts = {}
        for ch_id, umap in list(self.active_reacts.items())[-30:]:
            if umap:
                serialized_reacts[str(ch_id)] = {str(uid): list(emjs)[:5] for uid, emjs in umap.items() if emjs}
        serialized_snipe_watch = {
            str(uid): str(name)[:40] for uid, name in list(self.snipe_watch_users.items())[:30]
        }
        snapshot = {
            "global_slides": serialized_slides,
            "active_reacts": serialized_reacts,
            "snipe_watch_users": serialized_snipe_watch,
            "vc_target": list(self.vc_target) if self.vc_target else None,
            "vault_channel_id": self.vault_channel_id,
            "vault_default_url": self.vault_default_url,
            "vault_default_msg_id": self.vault_default_msg_id,
            "guard_mode": self.guard_mode,
            "guard_font_preset": self.guard_font_preset,
            "agent_enabled": self.agent_enabled,
            "agent_note": self.agent_note,
            "animate_enabled": self.animate_enabled,
            "status_mode": self.status_mode,
            "slide_markdown": self.slide_markdown,
            "auto_failback": route_mgr.auto_failback,
            "proxy_low_bw": route_mgr.proxy_low_bw,
        }
        await state_store.save(f"state:{self.user.id}", snapshot)

    async def _debounced_persist(self):
        await asyncio.sleep(1.5)
        await self.persist_state()

    def _schedule_persist(self):
        self._sync_status_counters()
        if not state_store.enabled:
            return
        if self._persist_debounce_task and not self._persist_debounce_task.done():
            self._persist_debounce_task.cancel()
        self._persist_debounce_task = self._spawn(self._debounced_persist())

    async def restore_state(self, merge_existing: bool = False):
        if not self.user:
            return
        ok, loaded = (await state_store.load(f"state:{self.user.id}")) if state_store.enabled else (True, None)
        self._state_restore_ok = ok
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
                    "praise_enabled": bool(entry.get("praise_enabled", False)),
                    "use_vault_image": bool(entry.get("use_vault_image", False)),
                    "smart_image": bool(entry.get("smart_image", False)),
                    "media_url": entry.get("media_url"),
                    "media_file": None,
                    "vault_ch_id": entry.get("vault_ch_id"),
                    "vault_msg_id": entry.get("vault_msg_id"),
                    "recent": list(entry.get("recent") or [])[-20:],
                    "last_bot_reply": 0.0,
                    "reply_count": 0,
                    "live_angle": entry.get("live_angle", ""),
                    "used_angles": list(entry.get("used_angles") or [])[-20:],
                    "pending_evolve": False,
                    "god_queue": list(entry.get("god_queue") or []),
                    "cadence_queue": list(entry.get("cadence_queue") or []),
                    "attack_queue": list(entry.get("attack_queue") or []),
                    "fallback_queue": [],
                    "opp_keywords_counter": dict(entry.get("opp_keywords_counter") or {}),
                    "opp_history": list(entry.get("opp_history") or [])[-8:],
                }
            if merge_existing and self.global_slides:
                restored_slides.update(self.global_slides)
            self.global_slides = restored_slides

            raw_vc = loaded.get("vc_target")
            if not (merge_existing and self.vc_target) and isinstance(raw_vc, list) and len(raw_vc) == 2 and raw_vc[1]:
                self.vc_target = (raw_vc[0], int(raw_vc[1]))

            if not merge_existing:
                gm = loaded.get("guard_mode", "off")
                if gm in ("off", "symbol", "font"):
                    self.guard_mode = gm
                gp = loaded.get("guard_font_preset", "sym")
                if gp in FONT_TABLES or gp == "mix":
                    self.guard_font_preset = gp
                self.agent_enabled = bool(loaded.get("agent_enabled", False))
                self.agent_note = str(loaded.get("agent_note") or "busy right now")
                self.animate_enabled = bool(loaded.get("animate_enabled", False))
                sm = loaded.get("status_mode", "dnd")
                if sm == "vr":
                    self.status_mode = "dnd"
                    self._schedule_persist()
                elif sm in ("dnd", "online"):
                    self.status_mode = sm
                s_md = loaded.get("slide_markdown", "off")
                if s_md in ("off", "bold", "italic", "bolditalic"):
                    self.slide_markdown = s_md
                if "auto_failback" in loaded:
                    route_mgr.auto_failback = bool(loaded.get("auto_failback", True))
                if "proxy_low_bw" in loaded:
                    route_mgr.proxy_low_bw = bool(loaded.get("proxy_low_bw", True))

            raw_reacts = loaded.get("active_reacts") or {}
            if isinstance(raw_reacts, dict):
                restored_reacts: dict[int, dict[int, list[str]]] = {}
                for ch_str, umap in raw_reacts.items():
                    try:
                        cid = int(ch_str)
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(umap, dict):
                        continue
                    cleaned_u: dict[int, list[str]] = {}
                    for u_str, emjs in umap.items():
                        try:
                            uid = int(u_str)
                        except (TypeError, ValueError):
                            continue
                        if isinstance(emjs, list) and emjs:
                            cleaned_u[uid] = [str(e) for e in emjs[:5]]
                    if cleaned_u:
                        restored_reacts[cid] = cleaned_u
                if merge_existing and self.active_reacts:
                    for cid, umap in self.active_reacts.items():
                        restored_reacts.setdefault(cid, {}).update(umap)
                self.active_reacts = restored_reacts

            raw_sw = loaded.get("snipe_watch_users") or {}
            if isinstance(raw_sw, dict):
                restored_sw: dict[int, str] = {}
                for u_str, uname in raw_sw.items():
                    if str(u_str).isdigit():
                        restored_sw[int(u_str)] = str(uname)[:40]
                if merge_existing and self.snipe_watch_users:
                    restored_sw.update(self.snipe_watch_users)
                self.snipe_watch_users = restored_sw

            if not (merge_existing and self.vault_channel_id):
                self.vault_channel_id = loaded.get("vault_channel_id")
            if not (merge_existing and self.vault_default_url):
                self.vault_default_url = loaded.get("vault_default_url")
                self.vault_default_msg_id = loaded.get("vault_default_msg_id")

            print(
                f"[STATE RESTORED] slides={len(self.global_slides)} reacts={sum(len(m) for m in self.active_reacts.values())} "
                f"snipe_watch={len(self.snipe_watch_users)} status={self.status_mode} guard={self.guard_mode} "
                f"agent={self.agent_enabled} vc={self.vc_target} vault={self.vault_channel_id} vault_img={bool(self.vault_default_url)}",
                flush=True,
            )
            if merge_existing:
                self._schedule_persist()
        elif not state_store.enabled:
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
        for attempt in range(retries):
            if self.is_closed():
                return None
            await self.wait_rate_limit()
            try:
                result = await asyncio.wait_for(coro_factory(), timeout=12.0)
                return result if result is not None else True
            except discord.HTTPException as e:
                if e.status in (400, 401, 403, 404):
                    print(f"[DISCORD HTTP {e.status}] {getattr(e, 'text', '')[:140]}", flush=True)
                    return None
                if e.status == 429:
                    raw_ra = getattr(e, "retry_after", None)
                    if raw_ra is not None and float(raw_ra) >= 120.0:
                        self.trigger_route_failover(float(raw_ra), reason=f"REST 429 ({float(raw_ra):.0f}s)")
                        return None
                    wait = _extract_retry_after(e, attempt) + random.uniform(0.25, 0.75)
                    print(f"[DISCORD 429] Sleeping {wait:.1f}s (try {attempt + 1}/{retries})", flush=True)
                    if wait >= 5.0:
                        self.rate_limit_until = max(self.rate_limit_until, time.monotonic() + wait)
                        self.last_error = f"429 cooldown ({wait:.0f}s) — auto-retrying"
                        BOT_STATUS["last_error"] = self.last_error
                        self._sync_status_counters()
                    if attempt < retries - 1:
                        await asyncio.sleep(wait)
                        continue
                    return None
                if e.status >= 500:
                    print(f"[DISCORD HTTP {e.status}] Server error (try {attempt + 1}/{retries})", flush=True)
                    if attempt < retries - 1:
                        await asyncio.sleep(1.5 * (attempt + 1))
                        continue
                return None
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                if self.is_closed() or type(e).__name__ == "SessionClosed" or "Session is closed" in str(e):
                    return None
                print(f"[DISCORD NET ERR] {type(e).__name__}: {e} (try {attempt + 1}/{retries})", flush=True)
                if attempt < retries - 1:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                return None
        return None

    def _store_capped(self, cache: dict, key, data, limit: int = 10):
        cache[key] = data
        if len(cache) > limit:
            oldest_key = next(iter(cache))
            cache.pop(oldest_key, None)

    def _is_dm_or_gc(self, channel) -> bool:
        return isinstance(channel, (discord.DMChannel, discord.GroupChannel))

    def _channel_where_label(self, channel) -> str:
        if isinstance(channel, discord.DMChannel):
            rec = getattr(channel, "recipient", None)
            return f"DM ({rec.display_name})" if rec else "DM"
        if isinstance(channel, discord.GroupChannel):
            return f"GC ({getattr(channel, 'name', None) or channel.id})"
        g = getattr(channel, "guild", None)
        ch_name = getattr(channel, "name", str(getattr(channel, "id", "?")))
        return f"{g.name} / #{ch_name}" if g else f"#{ch_name}"

    def _cleanup_unused_media(self, candidate_paths: set[str]):
        still_used = {entry.get("media_file") for entry in self.global_slides.values() if entry.get("media_file")}
        for path in candidate_paths:
            if path and path not in still_used and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass

    # --- GLOBAL ^snipe @user WATCH CACHE & VAULT DROPPER ---
    def _record_watched_snipe_msg(self, message: discord.Message):
        uid = message.author.id
        if uid not in self.snipe_watch_users:
            return
        text = (message.content or "").strip()[:500]
        att_urls = [a.proxy_url or a.url for a in (message.attachments or ())][:3]
        stickers = [getattr(s, "name", "") for s in (getattr(message, "stickers", None) or ()) if getattr(s, "name", "")]
        if not text and not att_urls and not stickers:
            return
        self.snipe_watch_users[uid] = message.author.display_name[:40]
        rec = {
            "uid": uid,
            "author": message.author.display_name[:40],
            "uname": getattr(message.author, "name", str(uid))[:32],
            "orig": text,
            "content": text,
            "edited": False,
            "attachments": att_urls,
            "stickers": stickers,
            "where": self._channel_where_label(message.channel)[:80],
            "ch_id": message.channel.id,
            "time": time.time(),
        }
        self.snipe_watch_cache[message.id] = rec
        self.snipe_watch_cache.move_to_end(message.id)
        if len(self.snipe_watch_cache) > 150:
            self.snipe_watch_cache.popitem(last=False)

    async def _drop_snipe_to_vault(self, rec: dict, msg_id: int):
        if msg_id in self._sniped_dropped_ids or not self.vault_channel_id:
            return
        self._sniped_dropped_ids.append(msg_id)

        ch = self.get_channel(self.vault_channel_id)
        if ch is None:
            ch = await self.safe_call(lambda: self.fetch_channel(self.vault_channel_id), retries=2)
        if not ch or ch is True or not self._can_send_in(ch):
            return

        content = rec.get("content") or "[Attachment / Sticker only]"
        orig = rec.get("orig") or ""
        lived = format_ago(rec.get("time", time.time()))
        lines = [
            f"> **◈ ᴠᴀᴜʟᴛ ꜱɴɪᴘᴇ • {rec.get('author', 'Unknown')}** (`@{rec.get('uname', '?')}` • `{rec.get('uid')}`)",
            f"> **Where:** `{rec.get('where', '?')}`  •  *deleted {lived} after sending*",
        ]
        if rec.get("edited") and orig and orig != content:
            lines.append(f"> **Original:** {orig[:380]}")
            lines.append(f"> **Before Delete:** {content[:380]}")
        else:
            lines.append(f"> **Deleted:** {content[:500]}")

        for url in (rec.get("attachments") or [])[:3]:
            lines.append(f"> **Media:** {url}")
        if rec.get("stickers"):
            lines.append(f"> **Stickers:** `{', '.join(rec['stickers'])}`")

        body = "\n".join(lines)[:1950]
        self.internal_outgoing[body] = self.internal_outgoing.get(body, 0) + 1
        try:
            await self.safe_call(lambda: ch.send(content=body), retries=2)
        finally:
            await asyncio.sleep(0.4)
            cnt = self.internal_outgoing.get(body, 1) - 1
            if cnt <= 0:
                self.internal_outgoing.pop(body, None)
            else:
                self.internal_outgoing[body] = cnt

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
        if not self._can_send_in(message.channel):
            return None
        self.internal_outgoing[content] = self.internal_outgoing.get(content, 0) + 1
        try:
            def _send():
                f = discord.File(media_file) if (media_file and os.path.exists(media_file)) else None
                return message.reply(content=content, file=f, mention_author=False)

            res = await self.safe_call(_send, retries=3)
            if not res and media_file and self._can_send_in(message.channel):
                res = await self.safe_call(lambda: message.reply(content=content, mention_author=False), retries=2)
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
        """Raw Gateway Opcode 4: 24/7 VC connection directly over WebSocket."""
        if self.ws:
            try:
                await asyncio.wait_for(
                    self.ws.voice_state(guild_id, channel_id, self_mute=True, self_deaf=True),
                    timeout=10.0,
                )
            except Exception as e:
                print(f"[VC SEND WARN] {type(e).__name__}: {e}", flush=True)

    # --- GATEWAY EVENTS ---
    async def on_socket_event_type(self, event_type: str):
        if event_type not in ("RESUMED", "READY"):
            self.last_dispatch_ts = time.monotonic()

    async def _check_zombie_resume(self, resumed_at: float):
        await asyncio.sleep(90)
        if not self.is_closed() and self.guilds and self.last_dispatch_ts < resumed_at:
            print("[WATCHDOG] Zombie RESUME detected (0 events in 90s) — forcing fresh login...", flush=True)
            self.request_reconnect(delay=10.0, reason="zombie resume")

    async def on_ready(self):
        BOT_STATUS["ready_ids"].add(self.user.id)
        self.last_error = "none"
        if len(BOT_STATUS["ready_ids"]) >= BOT_STATUS["total"]:
            BOT_STATUS["last_error"] = "none"

        if not self._state_loaded:
            self._state_loaded = True
            await self.restore_state()

        await self._apply_presence()

        if self.vc_target:
            self._vc_attempts = 0
            await asyncio.sleep(1.5)
            await self.join_vc_raw(*self.vc_target)
            print(f"[+] Auto-rejoined locked VC: {self.vc_target[1]}", flush=True)

        if not self.keep_online_loop.is_running():
            self.keep_online_loop.start()
        trim_memory()
        self._sync_status_counters()
        print(
            f"[+] 24/7 Online [{self.status_mode.upper()}] via {route_mgr.label_for(self.route_idx)}: "
            f"{self.user} ({self.user.id}) | RAM={get_rss_mb()}MB",
            flush=True,
        )

    async def on_disconnect(self):
        ts = time.strftime("%H:%M:%S UTC", time.gmtime())
        uname = str(self.user) if self.user else "unknown"
        self.last_error = f"Disconnected at {ts} — awaiting auto-reconnect"
        BOT_STATUS["last_error"] = f"{uname}: {self.last_error}"
        trim_memory()
        self._sync_status_counters()
        print(f"[DISCONNECT] {uname} lost Discord Gateway at {ts}", flush=True)

    async def on_resumed(self):
        ts = time.strftime("%H:%M:%S UTC", time.gmtime())
        uname = str(self.user) if self.user else "unknown"
        self.last_error = "none"
        if len(BOT_STATUS["ready_ids"]) >= BOT_STATUS["total"]:
            BOT_STATUS["last_error"] = "none"
        trim_memory()
        self._sync_status_counters()
        print(f"[RESUMED] {uname} reconnected at {ts}", flush=True)
        await self._apply_presence()
        if self.vc_target:
            self._vc_attempts = 0
            await self.join_vc_raw(*self.vc_target)
        self._spawn(self._check_zombie_resume(time.monotonic()))

    async def on_voice_state_update(self, member, before, after):
        """Permanent capped-backoff VC auto-rejoin (only cleared by ^unvc)."""
        if not self.vc_target or not self.user or member.id != self.user.id:
            return
        guild_id, target_ch_id = self.vc_target

        if after.channel is not None and after.channel.id == target_ch_id:
            self._vc_attempts = 0
            return

        if self._vc_rejoining or not self.ws:
            return

        self._vc_rejoining = True
        try:
            self._vc_attempts += 1
            delay = min(3.0 * (1.5 ** min(self._vc_attempts - 1, 8)), 60.0)
            await asyncio.sleep(delay)
            if self.vc_target == (guild_id, target_ch_id) and self.ws:
                await self.join_vc_raw(guild_id, target_ch_id)
        finally:
            self._vc_rejoining = False

    async def on_typing(self, channel, user, when):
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
        # Fallback if a watched user's msg was in discord.py's cache but not yet popped
        if message.author.id in self.snipe_watch_users and message.id not in self._sniped_dropped_ids:
            rec = self.snipe_watch_cache.pop(message.id, None)
            if rec is None:
                rec = {
                    "uid": message.author.id,
                    "author": message.author.display_name[:40],
                    "uname": getattr(message.author, "name", str(message.author.id))[:32],
                    "orig": text,
                    "content": text,
                    "edited": False,
                    "attachments": [att_url] if att_url else [],
                    "stickers": [],
                    "where": self._channel_where_label(message.channel)[:80],
                    "ch_id": message.channel.id,
                    "time": time.time(),
                }
            self._spawn(self._drop_snipe_to_vault(rec, message.id))

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        """Guaranteed global delete catcher for ^snipe @user even with ultra-low max_messages=10."""
        rec = self.snipe_watch_cache.pop(payload.message_id, None)
        if rec is not None:
            self._spawn(self._drop_snipe_to_vault(rec, payload.message_id))

    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent):
        """Catches watched users' messages even when deleted by a server mod purge."""
        for mid in list(payload.message_ids):
            rec = self.snipe_watch_cache.pop(mid, None)
            if rec is not None:
                self._spawn(self._drop_snipe_to_vault(rec, mid))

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
        # Update watched user record so edit-then-delete shows BOTH original & edited text in vault
        if after.id in self.snipe_watch_cache:
            rec = self.snipe_watch_cache[after.id]
            rec["content"] = new_text[:500]
            rec["edited"] = True

    async def on_command_error(self, ctx, error):
        if isinstance(error, (commands.CommandNotFound, commands.CheckFailure)):
            return
        self.last_error = f"CMD {ctx.command}: {type(error).__name__}: {str(error)[:120]}"
        BOT_STATUS["last_error"] = self.last_error
        self._sync_status_counters()
        print(f"[CMD ERROR] {ctx.command}: {type(error).__name__}: {error}", file=sys.stderr, flush=True)

    @tasks.loop(minutes=5)
    async def keep_online_loop(self):
        """Keeps presence & VC locked, checks Direct recovery when on backup proxy, and prunes stale caches."""
        try:
            self._loop_tick += 1
            if self.is_ready():
                self._not_ready_ticks = 0
                if state_store.enabled and not self._state_restore_ok:
                    await self.restore_state(merge_existing=True)

                if self._loop_tick % 12 == 0:
                    await self._apply_presence()

                if self.vc_target:
                    g_id, c_id = self.vc_target
                    guild = self.get_guild(g_id) if g_id else None
                    me = guild.me if guild else None
                    in_vc = bool(me and me.voice and me.voice.channel and me.voice.channel.id == c_id)
                    if guild is None or not in_vc:
                        await self.join_vc_raw(g_id, c_id)

                # Silent 30-min Direct recovery probe while on a backup proxy -> saves Webshare 1GB cap
                if self.route_idx >= 0:
                    direct_recovered = await route_mgr.maybe_probe_direct_recovery()
                    if direct_recovered and route_mgr.auto_failback:
                        busy_slides = any(not t.done() for t in self.slide_workers.values())
                        busy_agent = any(lk.locked() for lk in self.agent_locks.values())
                        if not busy_slides and not busy_agent:
                            print("[ROUTE AUTO-FAILBACK] Switching quietly back to DIRECT (Render Singapore)...", flush=True)
                            try:
                                await self.persist_state()
                            except Exception:
                                pass
                            route_mgr.request_route(-1)
                            self.request_reconnect(delay=3.0, reason="auto-failback to DIRECT")
                            return
            elif not self.is_closed():
                self._not_ready_ticks += 1
                if self._not_ready_ticks >= 3:
                    print("[WATCHDOG] Gateway stalled (not ready for 15m) — forcing fresh login...", flush=True)
                    self._not_ready_ticks = 0
                    self.request_reconnect(delay=10.0, reason="gateway stalled")
                    return

            now = time.time()
            for key in [k for k, ts in self.agent_last_reply_ts.items() if now - ts > 300]:
                self.agent_last_reply_ts.pop(key, None)
                self.agent_spam_level.pop(key, None)
                self.agent_last_fallback_ts.pop(key, None)
                self.agent_burst_buf.pop(key, None)
                self.agent_latest_msg.pop(key, None)
            for key in [k for k, lk in self.agent_locks.items() if not lk.locked() and k not in self.agent_last_reply_ts]:
                self.agent_locks.pop(key, None)
            for key in [k for k in self.agent_history if k not in self.agent_last_reply_ts and k not in self.agent_locks]:
                self.agent_history.pop(key, None)

            mono_now = time.monotonic()
            for key in [k for k, rec in self.slide_typing.items() if mono_now - rec[1] > 60.0]:
                self.slide_typing.pop(key, None)
            for key in [k for k, val in self.slide_latest.items() if mono_now - val[2] > 60.0]:
                self.slide_latest.pop(key, None)
            for uid in [u for u, ts in self.slide_user_last_ts.items() if mono_now - ts > 600.0]:
                self.slide_user_last_ts.pop(uid, None)
            for cid in [c for c, ts in self.slide_ch_last_ts.items() if mono_now - ts > 600.0]:
                self.slide_ch_last_ts.pop(cid, None)

            # Prune watched snipe messages older than 2 hours so cache stays crisp
            stale_mids = [mid for mid, r in self.snipe_watch_cache.items() if now - r.get("time", 0.0) > 7200.0]
            for mid in stale_mids:
                self.snipe_watch_cache.pop(mid, None)

            self._sync_status_counters()
        except Exception as e:
            print(f"[KEEP ONLINE ERR] {type(e).__name__}: {e}", flush=True)

    # --- NON-BLOCKING ZERO-SKIP GUARD ENGINE ---
    async def _delete_guarded_message(self, message: discord.Message):
        if self.animate_current and self.animate_current[0].id == message.id:
            await self.stop_active_animation(restore=False)
        await self.safe_call(lambda: message.delete())

    async def _handle_guard_fast(self, message: discord.Message) -> tuple[bool, str]:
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

    def _enqueue_react(self, msg: discord.Message, target_uid: int, emj_list: list[str]):
        if not emj_list or not self._can_react_in(msg.channel):
            return
        ch_id = msg.channel.id
        q = self.react_queues.setdefault(ch_id, deque(maxlen=12))
        q.append((msg, target_uid, list(emj_list)))
        w = self.react_workers.get(ch_id)
        if w is None or w.done():
            self.react_workers[ch_id] = self._spawn(self._channel_react_worker(ch_id))

    async def _channel_react_worker(self, ch_id: int):
        """Serialized per-channel reaction queue: prevents 429 collisions, drops broken emojis, never stalls."""
        try:
            while not self.is_closed():
                q = self.react_queues.get(ch_id)
                if not q:
                    self.react_queues.pop(ch_id, None)
                    return
                msg, target_uid, emj_list = q.popleft()
                if not self._can_react_in(msg.channel):
                    continue
                for emj in emj_list:
                    if self.is_closed():
                        return
                    react_map = self.active_reacts.get(ch_id)
                    if not react_map or target_uid not in react_map or emj not in react_map[target_uid]:
                        continue
                    await self.wait_rate_limit()
                    await asyncio.sleep(random.uniform(0.55, 0.85))
                    for attempt in range(3):
                        if self.is_closed():
                            return
                        try:
                            await asyncio.wait_for(msg.add_reaction(emj), timeout=10.0)
                            break
                        except discord.HTTPException as e:
                            err_code = getattr(e, "code", None)
                            if e.status == 429:
                                wait = _extract_retry_after(e, attempt) + random.uniform(0.3, 0.8)
                                if wait >= 5.0:
                                    self.rate_limit_until = max(self.rate_limit_until, time.monotonic() + wait)
                                if attempt < 2:
                                    await asyncio.sleep(wait)
                                    continue
                                break
                            if e.status == 400 and (err_code == 10014 or "Unknown Emoji" in str(e)):
                                cur = self.active_reacts.get(ch_id, {}).get(target_uid)
                                if cur and emj in cur:
                                    cur.remove(emj)
                                    if not cur:
                                        self.active_reacts[ch_id].pop(target_uid, None)
                                        if not self.active_reacts[ch_id]:
                                            self.active_reacts.pop(ch_id, None)
                                    self._schedule_persist()
                                print(f"[AUTOREACT] Dropped invalid emoji '{emj}' in ch={ch_id}", flush=True)
                                break
                            if e.status in (403, 404):
                                break
                            if e.status >= 500 and attempt < 2:
                                await asyncio.sleep(1.5 * (attempt + 1))
                                continue
                            break
                        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                            if self.is_closed():
                                return
                            if attempt < 2:
                                await asyncio.sleep(1.5)
                                continue
                            break
        finally:
            self.react_workers.pop(ch_id, None)

    # --- FORBID AI AGENT WORKER ---
    async def _maybe_handle_agent_swipe(self, message: discord.Message):
        if not self.agent_enabled or not message.reference or not message.reference.message_id:
            return
        if not self._can_send_in(message.channel):
            return
        ref = await self.safe_call(
            lambda: message.channel.fetch_message(message.reference.message_id),
            retries=1,
        )
        if isinstance(ref, discord.Message) and ref.author.id == self.user.id:
            await self._process_agent_reply(message)

    async def _process_agent_reply(self, message: discord.Message):
        if not self._can_send_in(message.channel):
            return
        key = (message.channel.id, message.author.id)
        now = time.time()
        is_dm = isinstance(message.channel, discord.DMChannel) or (
            getattr(message.channel, "type", None) == discord.ChannelType.private
        )

        clean_piece = (message.content or "").strip()
        clean_piece = re.sub(rf"<@!?{self.user.id}>", "", clean_piece)
        clean_piece = re.sub(r"@forbidking\b", "", clean_piece, flags=re.IGNORECASE)
        if self.user.name:
            clean_piece = re.sub(rf"@{re.escape(self.user.name)}\b", "", clean_piece, flags=re.IGNORECASE)
        clean_piece = clean_piece.strip() or "[pinged FORBID or sent an attachment]"

        buf = self.agent_burst_buf.setdefault(key, [])
        buf.append(clean_piece[:200])
        if len(buf) > 8:
            buf.pop(0)
        self.agent_latest_msg[key] = message

        lock = self.agent_locks.setdefault(key, asyncio.Lock())
        if lock.locked():
            return

        last_ts = self.agent_last_reply_ts.get(key, 0.0)
        spam_lvl = self.agent_spam_level.get(key, 0)
        if not is_dm and last_ts:
            required_cd = min(8.0 * (2 ** spam_lvl), 45.0)
            if (now - last_ts) < required_cd:
                self.agent_burst_buf.pop(key, None)
                return

        async with lock:
            turns = 0
            while self.agent_enabled and self.agent_burst_buf.get(key) and turns < 6:
                turns += 1
                await asyncio.sleep(1.4 if is_dm else random.uniform(1.8, 2.3))
                if not self.agent_enabled:
                    self.agent_burst_buf.pop(key, None)
                    return

                burst_items = self.agent_burst_buf.pop(key, [])
                if not burst_items:
                    break
                target_msg = self.agent_latest_msg.get(key, message)
                if not self._can_send_in(target_msg.channel):
                    return

                deduped = list(dict.fromkeys(burst_items))
                user_text = " | ".join(deduped)[:420]
                if len(burst_items) >= 4:
                    user_text = f"[User sent {len(burst_items)} rapid messages]: {user_text}"

                is_gc = isinstance(target_msg.channel, discord.GroupChannel)
                where = "DM" if is_dm else ("GC" if is_gc else f"#{getattr(target_msg.channel, 'name', 'chat')}")

                history = self.agent_history.get(key, [])
                intro_rule = (
                    f"This is your first reply to them — briefly introduce yourself as FORBID AI AGENT, "
                    f"say FORBID is {self.agent_note}, and answer what they asked."
                    if not history
                    else "You already introduced yourself earlier — reply directly to their new message like a real conversational AI without repeating the 'FORBID is busy' intro unless they ask where he is."
                )
                system_msg = AGENT_SYSTEM_TEMPLATE.format(
                    where=where, note=self.agent_note, intro_rule=intro_rule
                )
                messages = [{"role": "system", "content": system_msg}] + history[-8:] + [
                    {"role": "user", "content": f"{target_msg.author.display_name}: {user_text}"}
                ]

                reply = None
                used_fallback = False
                for attempt in range(2):
                    await self.wait_rate_limit()
                    try:
                        async with target_msg.channel.typing():
                            reply, _, err = await groq_chat_messages("agent", messages, max_tokens=180, temp=0.80)
                            if not reply:
                                print(f"[AGENT ERROR] Groq failed: {err}", flush=True)
                                if not is_dm and (time.time() - self.agent_last_fallback_ts.get(key, 0.0)) < 90.0:
                                    return
                                used_fallback = True
                                reply = (
                                    f"Got your message {target_msg.author.display_name} — "
                                    f"FORBID is {self.agent_note} right now, I'll pass this straight to him."
                                )
                            await asyncio.sleep(min(2.2, max(0.7, len(reply) * 0.018)))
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
                        f"> -# ꜱᴛᴀᴛᴜꜱ ▸ {status_sc}  •  ʟᴏɢɢᴇᴅ ꜰᴏʀ ꜰᴏʀʙɪᴅ"
                    )
                else:
                    final_reply = (
                        "> **◈ ꜰᴏʀʙɪᴅ ᴀɪ ᴀɢᴇɴᴛ**  `ᴀᴜᴛᴏ-ᴘɪʟᴏᴛ`\n"
                        f"{quoted_lines}\n"
                        f"> *ꜱᴛᴀᴛᴜꜱ ▸ {status_sc}  •  ʟᴏɢɢᴇᴅ ꜰᴏʀ ꜰᴏʀʙɪᴅ*"
                    )

                sent = await self.safe_internal_reply(target_msg, final_reply)
                if sent:
                    self.agent_msg_ids.append(sent.id)

                done_ts = time.time()
                prev_ts = self.agent_last_reply_ts.get(key, 0.0)
                if not is_dm:
                    gap = done_ts - prev_ts if prev_ts else 999.0
                    if gap < 25.0 or len(burst_items) >= 3:
                        self.agent_spam_level[key] = min(self.agent_spam_level.get(key, 0) + 1, 3)
                    elif gap > 60.0:
                        self.agent_spam_level[key] = 0
                self.agent_last_reply_ts[key] = done_ts
                if used_fallback:
                    self.agent_last_fallback_ts[key] = done_ts

                updated = (history + [
                    {"role": "user", "content": f"{target_msg.author.display_name}: {user_text[:250]}"},
                    {"role": "assistant", "content": reply[:250]},
                ])[-8:]
                self._store_capped(self.agent_history, key, updated, limit=15)

                if target_msg.author.display_name not in self.agent_contacts:
                    self.agent_contacts.append(target_msg.author.display_name)
                    if len(self.agent_contacts) > 20:
                        self.agent_contacts.pop(0)

                if not is_dm:
                    self.agent_burst_buf.pop(key, None)
                    break

    # --- BACKGROUND GROQ META-MUTATOR ---
    async def _evolve_roast_persona(self, target_id: int, last_opp_msg: str, should_persist: bool = False):
        slide = self.global_slides.get(target_id)
        if not slide or not has_active_groq_model("roast"):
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
        new_angle, _, _ = await groq_request("roast", META_MUTATOR_SYSTEM, prompt, max_tokens=50, temp=0.75)
        slide = self.global_slides.get(target_id)
        if new_angle and slide is not None:
            clean_angle = new_angle.strip().strip('"').strip("'")[:190]
            slide["live_angle"] = clean_angle
            used_list = slide.setdefault("used_angles", [])
            used_list.append(clean_angle)
            if len(used_list) > 20:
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

    # --- PRIVATE DISCORD VAULT & ANTI-AUTOMOD DISK CACHE ---
    async def _upload_to_vault(self, att: discord.Attachment) -> tuple[str | None, int | None, int | None, str]:
        if not self.vault_channel_id:
            return None, None, None, "Run ^vault in a private channel first (0-BW)"
        if att.size > int(9.5 * 1024 * 1024):
            return None, None, None, "Too large (max 9.5MB Discord limit)"

        ch = self.get_channel(self.vault_channel_id)
        if ch is None:
            ch = await self.safe_call(lambda: self.fetch_channel(self.vault_channel_id), retries=2)
        if not ch or ch is True:
            return None, None, None, "Vault channel missing (re-run ^vault)"

        raw_bytes = await self.safe_call(lambda: att.read(), retries=2)
        if not isinstance(raw_bytes, (bytes, bytearray)):
            return None, None, None, "Failed reading attachment"

        fname = att.filename or "media.png"
        sent = await self.safe_call(
            lambda: ch.send(file=discord.File(io.BytesIO(raw_bytes), filename=fname)),
            retries=2,
        )
        if isinstance(sent, discord.Message) and sent.attachments:
            return sent.attachments[0].url, ch.id, sent.id, f"Vault OK (0-BW • {att.size // 1024}KB)"
        return None, None, None, "Vault upload FAILED"

    async def _ensure_fresh_media_url(self, slide: dict) -> str | None:
        """Auto-refreshes Discord CDN links from your private vault once every ~23h (0-BW per reply)."""
        use_default = bool(slide.get("use_vault_image") or slide.get("smart_image"))
        url = self.vault_default_url if use_default else slide.get("media_url")
        if not url:
            return None
        v_ch_id = self.vault_channel_id if use_default else slide.get("vault_ch_id")
        v_msg_id = self.vault_default_msg_id if use_default else slide.get("vault_msg_id")
        if not v_ch_id or not v_msg_id:
            return url

        def _is_still_fresh(u: str) -> bool:
            m = re.search(r"[?&]ex=([0-9a-fA-F]+)", u)
            if not m:
                return False
            try:
                return (int(m.group(1), 16) - time.time()) > 3600
            except ValueError:
                return False

        if _is_still_fresh(url):
            return url

        async with self._vault_refresh_lock:
            current = self.vault_default_url if use_default else slide.get("media_url")
            if current and _is_still_fresh(current):
                return current

            ch = self.get_channel(v_ch_id)
            if ch is None:
                ch = await self.safe_call(lambda: self.fetch_channel(v_ch_id), retries=2)
            if not ch or ch is True:
                return current or url

            msg = await self.safe_call(lambda: ch.fetch_message(v_msg_id), retries=2)
            if isinstance(msg, discord.Message) and msg.attachments:
                fresh = msg.attachments[0].url
                if use_default:
                    self.vault_default_url = fresh
                else:
                    slide["media_url"] = fresh
                self._schedule_persist()
                return fresh
            return current or url

    async def _get_cached_media_file(self, url: str, cache_tag: str) -> str | None:
        """Downloads media ONCE to /tmp/dlx_media so server replies attach as a real file (never triggers link AutoMod)."""
        if not url or not http_session or http_session.closed:
            return None
        clean_path = url.split("?")[0]
        ext = os.path.splitext(clean_path)[1].lower()
        if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".mov"):
            ext = ".jpg"
        local_path = os.path.join(VAULT_CACHE_DIR, f"{cache_tag}{ext}")
        if os.path.exists(local_path) and os.path.getsize(local_path) > 0:
            return local_path

        async with self._media_dl_lock:
            if os.path.exists(local_path) and os.path.getsize(local_path) > 0:
                return local_path
            try:
                async with http_session.get(url, timeout=aiohttp.ClientTimeout(total=12)) as resp:
                    if resp.status == 200:
                        data = await resp.read()
                        if 0 < len(data) <= int(8 * 1024 * 1024):
                            with open(local_path, "wb") as f:
                                f.write(data)
                            self._prune_media_cache(keep=local_path, max_files=3)
                            return local_path
            except Exception as e:
                print(f"[MEDIA CACHE WARN] {e}", flush=True)
        return None

    def _prune_media_cache(self, keep: str = "", max_files: int = 3):
        try:
            files = [
                os.path.join(VAULT_CACHE_DIR, fn)
                for fn in os.listdir(VAULT_CACHE_DIR)
                if os.path.isfile(os.path.join(VAULT_CACHE_DIR, fn))
            ]
            if len(files) <= max_files:
                return
            files.sort(key=lambda p: os.path.getmtime(p))
            for p in files[:-max_files]:
                if p != keep:
                    try:
                        os.remove(p)
                    except OSError:
                        pass
        except OSError:
            pass

    def _can_attach_files(self, channel) -> bool:
        if self._is_dm_or_gc(channel):
            return True
        guild = getattr(channel, "guild", None)
        me = guild.me if guild else None
        if not me or not hasattr(channel, "permissions_for"):
            return True
        perms = channel.permissions_for(me)
        return bool(perms.attach_files)

    # --- GLOBAL LIFETIME AISLIDE STARTER & SWARM-PROOF WORKER ---
    async def _start_aislide(
        self,
        ctx,
        ping_enabled: bool,
        praise_enabled: bool = False,
        use_vault_image: bool = False,
        smart_image: bool = False,
    ):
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
            return await self.flash_confirm(
                ctx.message, "USAGE", f"`^{ctx.invoked_with} @user1 @user2` or User ID"
            )

        needs_vault_img = use_vault_image or smart_image
        if needs_vault_img and not self.vault_default_url:
            return await self.flash_confirm(
                ctx.message,
                "NO VAULT IMAGE SET",
                "Post your image in your private vault channel, then reply `^vault` to it once (0-BW).",
                delay=4.5,
            )

        media_url: str | None = None if needs_vault_img else direct_media_url
        vault_ch_id: int | None = None
        vault_msg_id: int | None = None
        if smart_image:
            media_status = "SMART Vault Image (only if target posts media)"
        elif use_vault_image:
            media_status = "Default Vault Image (0-BW DM / Safe File Server)"
        elif media_url:
            media_status = "Direct URL (0-BW DM / Safe File Server)"
        elif att:
            media_url, vault_ch_id, vault_msg_id, media_status = await self._upload_to_vault(att)
        else:
            media_status = "None"

        old_replaced_files: set[str] = set()
        for uid, uname in target_map.items():
            existing = self.global_slides.get(uid)
            if existing:
                existing["name"] = uname
                existing["ping_enabled"] = ping_enabled
                existing["praise_enabled"] = praise_enabled
                existing["use_vault_image"] = use_vault_image
                existing["smart_image"] = smart_image
                if media_url:
                    if existing.get("media_file"):
                        old_replaced_files.add(existing["media_file"])
                    existing["media_url"] = media_url
                    existing["media_file"] = None
                    existing["vault_ch_id"] = vault_ch_id
                    existing["vault_msg_id"] = vault_msg_id
            else:
                self.global_slides[uid] = {
                    "name": uname,
                    "ping_enabled": ping_enabled,
                    "praise_enabled": praise_enabled,
                    "use_vault_image": use_vault_image,
                    "smart_image": smart_image,
                    "media_url": media_url,
                    "media_file": None,
                    "vault_ch_id": vault_ch_id,
                    "vault_msg_id": vault_msg_id,
                    "recent": [],
                    "last_bot_reply": 0.0,
                    "reply_count": 0,
                    "live_angle": "",
                    "used_angles": [],
                    "pending_evolve": False,
                    "god_queue": [],
                    "cadence_queue": [],
                    "attack_queue": [],
                    "fallback_queue": [],
                    "opp_keywords_counter": {},
                    "opp_history": [],
                }

        if old_replaced_files:
            self._cleanup_unused_media(old_replaced_files)

        self._schedule_persist()

        added_names = ", ".join(target_map.values())
        total_locked = len(self.global_slides)
        ping_tag = "PING ON" if ping_enabled else "NO PING"
        praise_tag = "FORBID PRAISE" if praise_enabled else "PURE ROAST"

        await self.flash_confirm(
            ctx.message,
            "LIFETIME SLIDE LOCKED",
            (
                f"Added `{added_names}` | Locked: `{total_locked}` | `{praise_tag}` • `{ping_tag}`\n"
                f"> Media: `{media_status}`"
            ),
            delay=3.2,
            strip_attachments=True,
        )

    async def _channel_slide_worker(self, ch_id: int):
        """Drains 20+ slided targets in fair round-robin without backlog or Discord rate-limit freezes."""
        try:
            while True:
                now = time.monotonic()
                candidates = []
                for key in list(self.slide_latest.keys()):
                    if key[0] != ch_id:
                        continue
                    msg, opp_delay, queued_at = self.slide_latest[key]
                    if key[1] not in self.global_slides or (now - queued_at) > 30.0:
                        self.slide_latest.pop(key, None)
                        continue
                    candidates.append((self.slide_user_last_ts.get(key[1], 0.0), key, msg, opp_delay))

                if not candidates:
                    return

                candidates.sort(key=lambda item: item[0])
                swarm_mode = len(candidates) >= 2
                _, key, msg, opp_delay = candidates[0]
                target_id = key[1]
                self.slide_latest.pop(key, None)

                if not self._can_send_in(msg.channel):
                    continue

                ch_gap = (2.1 if swarm_mode else 1.2) - (time.monotonic() - self.slide_ch_last_ts.get(ch_id, 0.0))
                user_gap = (4.5 if swarm_mode else 1.2) - (time.monotonic() - self.slide_user_last_ts.get(target_id, 0.0))
                pace_wait = max(ch_gap, user_gap)
                if pace_wait > 0:
                    await asyncio.sleep(min(pace_wait, 6.0))

                await self._process_aislide_reply(msg, target_id, opp_delay, swarm_mode=swarm_mode)
                done_ts = time.monotonic()
                self.slide_ch_last_ts[ch_id] = done_ts
                self.slide_user_last_ts[target_id] = done_ts
        finally:
            self.slide_workers.pop(ch_id, None)

    async def _generate_roast_line(
        self,
        slide: dict,
        user_prompt: str,
        max_tok: int,
        temp: float,
        is_caps: bool,
        header_prefix: str,
        include_media: bool,
        is_dm_or_gc: bool,
        can_attach: bool,
    ) -> tuple[str | None, str | None]:
        roast = None
        err = ""
        if has_active_groq_model("roast"):
            roast, _, err = await groq_request(
                "roast",
                ROAST_CORE_SYSTEM,
                user_prompt,
                max_tokens=max_tok,
                temp=temp,
            )

        used_fallback = False
        if not roast:
            if err:
                print(f"[AISLIDE FALLBACK] Groq unavailable ({err[:100]}); using 0ms roast.", flush=True)
            roast = pop_queue_item(slide, "fallback_queue", FALLBACK_PURE_ROASTS)
            used_fallback = True

        raw_roast = humanize_roast(roast)
        raw_roast = INSTANT_BAN_REGEX.sub("chutiye", raw_roast).strip()
        if not raw_roast or _match_refusal(raw_roast) or (not used_fallback and re.search(r"forb[1i]d", raw_roast, re.IGNORECASE)):
            raw_roast = pop_queue_item(slide, "fallback_queue", FALLBACK_PURE_ROASTS)

        slide["recent"].append(raw_roast)
        if len(slide["recent"]) > 20:
            slide["recent"].pop(0)

        if slide.get("praise_enabled"):
            god_closer = pop_queue_item(slide, "god_queue", FORBID_FLEX_CLOSERS)
            raw_roast = f"{raw_roast.rstrip('.,!? ')}, {god_closer}"

        style_variant = random.choice(ROAST_STYLE_POOL)
        styled_roast = style_roast_text(raw_roast, force_caps=is_caps, style_variant=style_variant)
        if self.slide_markdown == "bold":
            styled_roast = "\n".join(f"**{ln}**" if ln.strip() else ln for ln in styled_roast.split("\n"))
        elif self.slide_markdown == "italic":
            styled_roast = "\n".join(f"*{ln}*" if ln.strip() else ln for ln in styled_roast.split("\n"))
        elif self.slide_markdown == "bolditalic":
            styled_roast = "\n".join(f"***{ln}***" if ln.strip() else ln for ln in styled_roast.split("\n"))

        ping = ""
        if slide.get("ping_enabled") and random.random() < 0.35:
            ping = random.choice(["@everyone ", "@here "])

        media_suffix = ""
        media_file = None
        if include_media:
            fresh_url = await self._ensure_fresh_media_url(slide)
            if fresh_url:
                if is_dm_or_gc:
                    media_suffix = f" [⠀]({fresh_url})"
                elif can_attach:
                    use_default = bool(slide.get("use_vault_image") or slide.get("smart_image"))
                    tag = f"vault_{self.vault_default_msg_id or 'default'}" if use_default else f"slide_{slide.get('vault_msg_id') or abs(hash(fresh_url))}"
                    cand_file = await self._get_cached_media_file(fresh_url, tag)
                    if cand_file and self.route_idx >= 0 and route_mgr.proxy_low_bw:
                        try:
                            if os.path.getsize(cand_file) > PROXY_MAX_UPLOAD_BYTES:
                                cand_file = None  # Protect Webshare 1GB cap from heavy server image uploads
                        except OSError:
                            pass
                    media_file = cand_file

        return f"{header_prefix}{ping}{styled_roast}{media_suffix}", media_file

    async def _process_aislide_reply(
        self,
        message: discord.Message,
        target_id: int,
        opp_delay: float = 2.0,
        swarm_mode: bool = False,
    ):
        slide = self.global_slides.get(target_id)
        if not slide or not self._can_send_in(message.channel):
            return

        opp_has_media = _message_has_media(message)
        if slide.get("smart_image"):
            include_media = opp_has_media
        else:
            include_media = bool(slide.get("use_vault_image") or slide.get("media_url"))

        is_dm_or_gc = self._is_dm_or_gc(message.channel)
        can_attach = self._can_attach_files(message.channel)

        raw = message.content.strip()
        hdr_match = re.match(r"^(#{1,3})\s+(.*)$", raw, re.DOTALL)
        header_prefix = f"{hdr_match.group(1)} " if hdr_match else ""
        clean_msg = hdr_match.group(2).strip() if hdr_match else raw
        if not clean_msg:
            clean_msg = "[sent an image/meme]"

        safe_opp_msg = INSTANT_BAN_REGEX.sub("[pathetic garbage]", clean_msg)
        safe_opp_msg = re.sub(r"\bforb[1i]d\w*\b", "bro", safe_opp_msg, flags=re.IGNORECASE)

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
        if len(kw_counter) > 50:
            top_40 = sorted(kw_counter.items(), key=lambda kv: -kv[1])[:40]
            slide["opp_keywords_counter"] = dict(top_40)
            kw_counter = slide["opp_keywords_counter"]

        battle_obsessions = sorted(
            [w for w, c in kw_counter.items() if c >= 2],
            key=lambda w: -kw_counter[w],
        )[:6]

        opp_hist = slide.setdefault("opp_history", [])
        earlier_callback = random.choice(opp_hist[:-1]) if len(opp_hist) >= 2 else ""
        opp_hist.append(safe_opp_msg[:120])
        if len(opp_hist) > 8:
            opp_hist.pop(0)

        reply_count = slide.get("reply_count", 0)
        wc = len(safe_opp_msg.split())
        if reply_count > 0 and reply_count % 5 == 0:
            len_guide = "short devastating one-liner (8 to 12 words, complete sentence, 2-3 brutal gaaliyan)"
            max_tok = 110
            temp = random.uniform(0.70, 0.78)
        elif reply_count > 0 and reply_count % 3 == 0:
            len_guide = "escalating 2-sentence demolition (20 to 34 words), ruthless punchline"
            max_tok = 260
            temp = random.uniform(0.82, 0.88)
        elif wc <= 5:
            len_guide = "short lethal punchline (10 to 15 words, complete sentence)"
            max_tok = 140
            temp = random.uniform(0.76, 0.84)
        elif wc <= 18:
            len_guide = f"medium brutal pack ({wc + 4} to {wc + 12} words, sharp rhythm)"
            max_tok = 200
            temp = random.uniform(0.78, 0.86)
        else:
            len_guide = f"heavy multi-sentence pack ({min(wc + 2, 34)} to {min(wc + 10, 44)} words)"
            max_tok = 280
            temp = random.uniform(0.80, 0.88)

        attack_mode = pop_queue_item(slide, "attack_queue", ATTACK_MODES)
        cadence = pop_queue_item(slide, "cadence_queue", ROAST_CADENCES)

        evolved = slide.get("live_angle") or ""
        if evolved:
            slide["live_angle"] = ""
        live_angle = evolved or attack_mode

        cuss_sample = ", ".join(
            random.sample(SHORT_CUSS, 1)
            + random.sample(MID_CUSS, 2)
            + random.sample(HEAVY_CUSS, 1)
        )

        banned_openers, banned_words = build_anti_repeat_banlist(slide["recent"])

        hijack_parts = []
        if current_msg_words:
            hijack_parts.append(f"Mock opponent's words: {', '.join(current_msg_words[:5])}.")
        if battle_obsessions:
            hijack_parts.append(f"Recurring obsessions: {', '.join(battle_obsessions)}.")
        if earlier_callback:
            hijack_parts.append(f"Callback quote: \"{earlier_callback}\".")
        hijack_hint = " ".join(hijack_parts) or "Mock how dry and braindead their reply is."

        recent_tail = "\n".join(f"- {r}" for r in slide["recent"][-10:]) or "none"

        user_prompt = (
            f"Opponent ({message.author.display_name}) said: {safe_opp_msg[:260]}\n"
            f"Attack mode: {live_angle} | Rhythm: {cadence}\n"
            f"Nerve target: {hijack_hint}\n"
            f"Hindi/Hinglish gaaliyan aimed ONLY at opponent (use 3-4 naturally): {cuss_sample}\n"
            f"Length: {len_guide} | Case: {'ALL CAPS' if is_caps else 'all lowercase'}\n"
            f"BANNED openers: {banned_openers}\n"
            f"BANNED words: {banned_words}\n"
            f"Do NOT repeat structure from:\n{recent_tail}"
        )

        start_t = time.monotonic()
        final_text = None
        media_file = None

        if swarm_mode:
            await self.wait_rate_limit()
            slide = self.global_slides.get(target_id)
            if not slide:
                return
            final_text, media_file = await self._generate_roast_line(
                slide, user_prompt, max_tok, temp, is_caps, header_prefix,
                include_media, is_dm_or_gc, can_attach,
            )
        else:
            await asyncio.sleep(min(1.0, max(0.3, opp_delay * 0.15)))
            for attempt in range(2):
                await self.wait_rate_limit()
                try:
                    async with message.channel.typing():
                        slide = self.global_slides.get(target_id)
                        if not slide:
                            return
                        final_text, media_file = await self._generate_roast_line(
                            slide, user_prompt, max_tok, temp, is_caps, header_prefix,
                            include_media, is_dm_or_gc, can_attach,
                        )
                        remaining = opp_delay - (time.monotonic() - start_t)
                        if remaining > 0:
                            await asyncio.sleep(min(remaining, 6.0))
                    break
                except discord.HTTPException as e:
                    if e.status == 403:
                        return
                    if e.status == 429 and attempt == 0:
                        wait = _extract_retry_after(e, attempt) + random.uniform(0.3, 0.8)
                        if wait >= 5.0:
                            self.rate_limit_until = max(self.rate_limit_until, time.monotonic() + wait)
                        await asyncio.sleep(wait)
                        continue
                    slide = self.global_slides.get(target_id)
                    if slide:
                        final_text, media_file = await self._generate_roast_line(
                            slide, user_prompt, max_tok, temp, is_caps, header_prefix,
                            include_media, is_dm_or_gc, can_attach,
                        )
                    break
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                    if attempt == 0:
                        await asyncio.sleep(1.2)
                        continue
                    return

        slide = self.global_slides.get(target_id)
        if not final_text or not slide:
            return

        await self.safe_internal_reply(message, final_text, media_file=media_file)

        slide = self.global_slides.get(target_id)
        if not slide:
            return
        slide["last_bot_reply"] = time.monotonic()
        slide["reply_count"] = slide.get("reply_count", 0) + 1

        should_evolve = (not swarm_mode) and has_active_groq_model("roast") and (slide["reply_count"] % 4 == 0)
        if should_evolve and not slide.get("pending_evolve"):
            slide["pending_evolve"] = True
            self._spawn(self._evolve_with_cleanup(target_id, safe_opp_msg, should_persist=True))

    # --- MESSAGE ROUTER ---
    async def on_message(self, message: discord.Message):
        if message.author.id == self.user.id:
            if message.content.startswith("^"):
                await self.process_commands(message)
                return

            if message.content in self.internal_outgoing or message.id in self.agent_msg_ids:
                return

            react_map = self.active_reacts.get(message.channel.id)
            if react_map and self.user.id in react_map:
                self._enqueue_react(message, self.user.id, react_map[self.user.id])

            if self.guard_mode != "off" or (self.animate_enabled and message.content.strip()):
                self._spawn(self._process_own_message(message))
            return

        # Record watched ^snipe @user messages anywhere (servers, GCs, DMs) with ~0 RAM overhead
        if message.author.id in self.snipe_watch_users:
            self._record_watched_snipe_msg(message)

        react_map = self.active_reacts.get(message.channel.id)
        if react_map and message.author.id in react_map:
            self._enqueue_react(message, message.author.id, react_map[message.author.id])

        slide = self.global_slides.get(message.author.id)
        if slide:
            if not self._can_send_in(message.channel):
                return
            key = (message.channel.id, message.author.id)
            now = time.monotonic()
            rec = self.slide_typing.pop(key, None)

            if rec and (now - rec[1]) <= 15.0:
                opp_delay = now - rec[0]
            elif slide.get("last_bot_reply") and (now - slide["last_bot_reply"]) <= 20.0:
                opp_delay = now - slide["last_bot_reply"]
            else:
                opp_delay = max(1.4, len(message.content) * 0.05)

            opp_delay = max(1.2, min(opp_delay, 10.0))
            self.slide_latest[key] = (message, opp_delay, now)
            w = self.slide_workers.get(message.channel.id)
            if w is None or w.done():
                self.slide_workers[message.channel.id] = self._spawn(
                    self._channel_slide_worker(message.channel.id)
                )
            return

        if self.agent_enabled and not message.author.bot:
            if message.content.startswith("^") or not self._can_send_in(message.channel):
                return
            if isinstance(message.channel, discord.DMChannel) or (
                getattr(message.channel, "type", None) == discord.ChannelType.private
            ):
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
        @self.check
        async def _only_self_can_run(ctx):
            return self.user is not None and ctx.author.id == self.user.id

        @self.command(aliases=["proxy", "net"])
        async def route(ctx, action: str = "", arg: str = ""):
            """^route | ^route direct | ^route next | ^route auto on|off"""
            act = action.lower().strip()
            if act in ("direct", "main", "sg"):
                if self.route_idx == -1:
                    return await self.flash_confirm(ctx.message, "ROUTE", "Already running on **DIRECT** (0 proxy BW).", delay=2.5)
                ok, wait_s, detail = await route_mgr.probe_route(-1)
                if not ok:
                    return await self.flash_confirm(
                        ctx.message,
                        "DIRECT BLOCKED",
                        f"Render Direct still blocked (`{detail}`). Staying on `{route_mgr.label_for(self.route_idx)}`.",
                        delay=3.5,
                    )
                await self.flash_confirm(ctx.message, "ROUTE SWITCH", "Direct is clean — switching back to **DIRECT**...", delay=1.6)
                await self.persist_state()
                route_mgr.request_route(-1)
                self.request_reconnect(delay=2.0, reason="manual ^route direct")
                return

            if act in ("next", "backup", "proxy"):
                nxt = route_mgr.next_backup_idx()
                if nxt is None:
                    return await self.flash_confirm(
                        ctx.message,
                        "NO BACKUP PROXIES",
                        "Set `DISCORD_PROXIES` in Render Environment (`http://user:pass@ip:port,...`).",
                        delay=3.5,
                    )
                await self.flash_confirm(ctx.message, "ROUTE SWITCH", f"Switching to `{route_mgr.label_for(nxt)}`...", delay=1.6)
                await self.persist_state()
                route_mgr.request_route(nxt)
                self.request_reconnect(delay=2.0, reason="manual ^route next")
                return

            if act == "auto":
                v = arg.lower().strip()
                if v in ("on", "1", "true"):
                    route_mgr.auto_failback = True
                    self._schedule_persist()
                    return await self.flash_confirm(ctx.message, "AUTO-FAILBACK • ON", "Will quietly return to DIRECT once Render clears.", delay=2.5)
                if v in ("off", "0", "false"):
                    route_mgr.auto_failback = False
                    self._schedule_persist()
                    return await self.flash_confirm(ctx.message, "AUTO-FAILBACK • OFF", "Will stay on active proxy until `^route direct`.", delay=2.5)
                return await self.flash_confirm(ctx.message, "USAGE", "`^route auto on` or `^route auto off`.", delay=2.5)

            if act in ("saver", "lowbw"):
                v = arg.lower().strip()
                if v in ("on", "1", "true"):
                    route_mgr.proxy_low_bw = True
                    self._schedule_persist()
                    return await self.flash_confirm(
                        ctx.message,
                        "PROXY SAVER • ON",
                        "DIRECT stays 100% full quality; backup proxies auto-mute idle mega-servers & >250KB uploads.",
                        delay=3.2,
                    )
                if v in ("off", "0", "false"):
                    route_mgr.proxy_low_bw = False
                    self._schedule_persist()
                    return await self.flash_confirm(
                        ctx.message,
                        "PROXY SAVER • OFF",
                        "Backup proxies will run full subscriptions & uploads (uses more Webshare bandwidth).",
                        delay=3.2,
                    )
                return await self.flash_confirm(ctx.message, "USAGE", "`^route saver on` or `^route saver off`.", delay=2.5)

            d_cd = route_mgr.remaining_cooldown(-1)
            d_txt = "CLEAN" if d_cd == 0 else f"429 cooldown ({d_cd}s)"
            bw_tag = "PROXY-SAVER" if self.low_bw_active else "FULL-QUALITY"
            body = (
                f"Active: `{route_mgr.label_for(self.route_idx)}` (`{bw_tag}`) | RAM: `{get_rss_mb()}MB`\n"
                f"> Direct: `{d_txt}` | Backups: `{route_mgr.ready_proxy_count()}/{len(route_mgr.proxies)}` | "
                f"Auto-Failback: `{'ON' if route_mgr.auto_failback else 'OFF'}` | Proxy-Saver: `{'ON' if route_mgr.proxy_low_bw else 'OFF'}`\n"
                "> Cmds: `^route direct`, `^route next`, `^route auto on|off`, `^route saver on|off`"
            )
            await self.flash_confirm(ctx.message, "PRIME ROUTE MONITOR", body, delay=5.5)

        @self.command(aliases=["st", "presence"])
        async def status(ctx, mode: str = ""):
            """^status dnd (red) | ^status online (green PC) — instant, zero-reconnect, safe"""
            m = mode.lower().strip()
            if m in ("vr", "oculus", "quest"):
                return await self.flash_confirm(
                    ctx.message,
                    "VR MODE DISABLED",
                    "Discord auto-revokes tokens (401/4004) on spoofed VR IDENTIFY packets. Use `^status dnd` or `^status online`.",
                    delay=3.5,
                )
            mode_map = {
                "dnd": "dnd",
                "red": "dnd",
                "online": "online",
                "pc": "online",
                "green": "online",
                "desktop": "online",
            }
            target = mode_map.get(m)
            if not target:
                return await self.flash_confirm(
                    ctx.message,
                    f"STATUS • {self.status_mode.upper()}",
                    "Use `^status dnd` (red) or `^status online` (green PC).",
                    delay=2.5,
                )

            self.status_mode = target
            self._schedule_persist()
            await self._apply_presence()
            label = "DND (Red)" if target == "dnd" else "Online (Green PC)"
            await self.flash_confirm(ctx.message, "STATUS UPDATED", f"Switched to **{label}**.", delay=1.8)

        @self.command(aliases=["roaststyle", "sstyle"])
        async def slidestyle(ctx, mode: str = ""):
            """^slidestyle on (**) | italic (*) | bolditalic (***) | off — toggles markdown style on AI slides without touching safety symbols"""
            m = mode.lower().strip()
            mode_map = {
                "on": "bold",
                "bold": "bold",
                "**": "bold",
                "italic": "italic",
                "*": "italic",
                "bolditalic": "bolditalic",
                "***": "bolditalic",
                "off": "off",
                "plain": "off",
                "none": "off",
            }
            target = mode_map.get(m)
            if not target:
                return await self.flash_confirm(
                    ctx.message,
                    f"SLIDE STYLE • {self.slide_markdown.upper()}",
                    "Use `^slidestyle on` (stylish `**bold**`), `^slidestyle italic`, `^slidestyle bolditalic`, or `^slidestyle off`.",
                    delay=3.5,
                )

            self.slide_markdown = target
            self._schedule_persist()
            preview = {
                "bold": "**stylish bold ON** (safety symbols intact)",
                "italic": "*stylish italic ON* (safety symbols intact)",
                "bolditalic": "***stylish bold-italic ON*** (safety symbols intact)",
                "off": "OFF — clean plain text + safety symbols only (zero `*` markdown)",
            }[target]
            await self.flash_confirm(ctx.message, "SLIDE STYLE UPDATED", preview, delay=2.2)

        @self.command()
        async def testai(ctx):
            ok, sync_err = await sync_groq_models()
            if not ok:
                return await self.flash_confirm(ctx.message, "GROQ SYNC ERROR", f"`{sync_err[:180]}`", delay=8.0)

            res, model_used, err = await groq_request(
                "roast",
                ROAST_CORE_SYSTEM,
                "Opponent (random) said: tu kon hai\nWrite a 10-word raw Hinglish roast with 3 gaaliyan aimed only at the opponent.",
                max_tokens=120,
                temp=0.80,
            )
            alive_keys = sum(1 for ki in range(len(GROQ_API_KEYS)) if not _is_groq_key_dead(ki))
            if res:
                sample_line = f"{humanize_roast(res).rstrip('.,!? ')}, {random.choice(FORBID_FLEX_CLOSERS)}"
                await self.flash_confirm(
                    ctx.message,
                    f"GROQ LIVE • {model_used}",
                    f"Reply: `{style_roast_text(sample_line)}`\n> Alive Keys: `{alive_keys}/{len(GROQ_API_KEYS)}` | RAM: `{get_rss_mb()}MB`",
                    delay=7.0,
                )
            else:
                await self.flash_confirm(ctx.message, "GROQ COOLDOWN / ERROR", f"`{err[:180]}`", delay=8.0)

        @self.command()
        async def vault(ctx):
            self.vault_channel_id = ctx.channel.id
            img_note = "Default image unchanged"

            if ctx.message.reference:
                ref = await self.safe_call(lambda: ctx.channel.fetch_message(ctx.message.reference.message_id), retries=2)
                if isinstance(ref, discord.Message) and ref.attachments:
                    self.vault_default_msg_id = ref.id
                    self.vault_default_url = ref.attachments[0].url
                    img_note = f"Default image locked (0-BW • msg `{ref.id}`)"
            elif ctx.message.attachments:
                att = ctx.message.attachments[0]
                url, _, mid, status = await self._upload_to_vault(att)
                if url and mid:
                    self.vault_default_url = url
                    self.vault_default_msg_id = mid
                    img_note = f"Default image saved ({status})"
                else:
                    img_note = status

            self._schedule_persist()
            await self.flash_confirm(
                ctx.message,
                "VAULT LOCKED (0-BW)",
                f"Channel `{ctx.channel.id}` saved.\n> {img_note}",
                delay=3.5,
                strip_attachments=True,
            )

        @self.command(aliases=["aiagent"])
        async def agent(ctx, action: str = "", *, note: str = ""):
            act = action.lower().strip()
            if act == "on":
                self.agent_enabled = True
                self.agent_note = note.strip() or "busy right now"
                self.agent_history.clear()
                self.agent_burst_buf.clear()
                self.agent_latest_msg.clear()
                self.agent_last_reply_ts.clear()
                self.agent_spam_level.clear()
                self.agent_last_fallback_ts.clear()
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
                self.agent_burst_buf.clear()
                self.agent_latest_msg.clear()
                self.agent_last_reply_ts.clear()
                self.agent_spam_level.clear()
                self.agent_last_fallback_ts.clear()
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
            await self._start_aislide(ctx, ping_enabled=False, praise_enabled=False)

        @self.command()
        async def aislideping(ctx):
            await self._start_aislide(ctx, ping_enabled=True, praise_enabled=False)

        @self.command()
        async def aislidepraise(ctx):
            await self._start_aislide(ctx, ping_enabled=False, praise_enabled=True)

        @self.command()
        async def aislidepraiseping(ctx):
            await self._start_aislide(ctx, ping_enabled=True, praise_enabled=True)

        @self.command()
        async def aislideimage(ctx):
            await self._start_aislide(ctx, ping_enabled=False, praise_enabled=False, use_vault_image=True)

        @self.command()
        async def aislideimageping(ctx):
            await self._start_aislide(ctx, ping_enabled=True, praise_enabled=False, use_vault_image=True)

        @self.command()
        async def aislideimagepraise(ctx):
            await self._start_aislide(ctx, ping_enabled=False, praise_enabled=True, use_vault_image=True)

        @self.command()
        async def aislideimagepraiseping(ctx):
            await self._start_aislide(ctx, ping_enabled=True, praise_enabled=True, use_vault_image=True)

        @self.command()
        async def aislidesmart(ctx):
            await self._start_aislide(ctx, ping_enabled=False, praise_enabled=False, smart_image=True)

        @self.command()
        async def aislidesmartping(ctx):
            await self._start_aislide(ctx, ping_enabled=True, praise_enabled=False, smart_image=True)

        @self.command()
        async def aislidesmartpraise(ctx):
            await self._start_aislide(ctx, ping_enabled=False, praise_enabled=True, smart_image=True)

        @self.command()
        async def aislidesmartpraiseping(ctx):
            await self._start_aislide(ctx, ping_enabled=True, praise_enabled=True, smart_image=True)

        @self.command(aliases=["slidelist"])
        async def slides(ctx):
            if not self.global_slides:
                return await self.flash_confirm(ctx.message, "LIFETIME SLIDES", "No locked targets.")
            lines = []
            for uid, e in list(self.global_slides.items())[:20]:
                tags = []
                if e.get("smart_image"):
                    tags.append("SMART")
                elif e.get("use_vault_image") or e.get("media_url"):
                    tags.append("IMG")
                if e.get("ping_enabled"):
                    tags.append("PING")
                if e.get("praise_enabled"):
                    tags.append("PRAISE")
                tag_str = f" [{'+'.join(tags)}]" if tags else ""
                lines.append(f"`{e.get('name', uid)}`{tag_str}")
            extra = f" (+{len(self.global_slides) - 20} more)" if len(self.global_slides) > 20 else ""
            await self.flash_confirm(
                ctx.message,
                f"LIFETIME SLIDES ({len(self.global_slides)})",
                ", ".join(lines) + extra,
                delay=8.0,
            )

        @self.command(aliases=["unaislide"])
        async def unslide(ctx):
            """^unslide @u1 (or reply ^unslide) — removes ONLY specific target(s), never wipes all"""
            if not self.global_slides:
                return await self.flash_confirm(ctx.message, "UNSLIDE", "No active lifetime targets.")

            remove_ids: set[int] = {u.id for u in ctx.message.mentions if u.id != self.user.id}
            no_mentions = re.sub(r"<@!?\d+>", "", ctx.message.content)
            for raw_id in re.findall(r"\b\d{17,20}\b", no_mentions):
                remove_ids.add(int(raw_id))

            if not remove_ids and ctx.message.reference:
                ref = await self.safe_call(lambda: ctx.channel.fetch_message(ctx.message.reference.message_id), retries=2)
                if isinstance(ref, discord.Message) and ref.author.id != self.user.id:
                    remove_ids.add(ref.author.id)

            if not remove_ids:
                return await self.flash_confirm(
                    ctx.message,
                    "USAGE",
                    "Use `^unslide @user` (or reply to them) to remove one, or `^unslideall` to clear all.",
                    delay=3.5,
                )

            files_to_check: set[str] = set()
            removed_names = []
            for uid in remove_ids:
                removed = self.global_slides.pop(uid, None)
                if removed:
                    removed_names.append(removed["name"])
                    if removed.get("media_file"):
                        files_to_check.add(removed["media_file"])
                self.slide_user_last_ts.pop(uid, None)
            self.slide_typing = {k: v for k, v in self.slide_typing.items() if k[1] not in remove_ids}
            self.slide_latest = {k: v for k, v in self.slide_latest.items() if k[1] not in remove_ids}
            self._cleanup_unused_media(files_to_check)
            self._schedule_persist()

            if not removed_names:
                return await self.flash_confirm(ctx.message, "UNSLIDE", "Target(s) weren't locked.")
            await self.flash_confirm(
                ctx.message,
                "TARGET REMOVED",
                f"Removed `{', '.join(removed_names)}` | Still locked: `{len(self.global_slides)}`",
            )

        @self.command(aliases=["unaislideall"])
        async def unslideall(ctx):
            """^unslideall — clears ALL lifetime targets"""
            if not self.global_slides:
                return await self.flash_confirm(ctx.message, "UNSLIDE ALL", "No active lifetime targets.")
            files_to_check: set[str] = set()
            for entry in self.global_slides.values():
                if entry.get("media_file"):
                    files_to_check.add(entry["media_file"])
            self.global_slides.clear()
            self.slide_typing.clear()
            self.slide_latest.clear()
            self.slide_user_last_ts.clear()
            self._cleanup_unused_media(files_to_check)
            self._schedule_persist()
            await self.flash_confirm(ctx.message, "UNSLIDED ALL", "All lifetime targets cleared.")

        @self.command(aliases=["ar"])
        async def autoreact(ctx, *args):
            unique_emojis, raw_id_targets = parse_emoji_tokens(args)

            if not unique_emojis:
                return await self.flash_confirm(
                    ctx.message, "USAGE", "`^autoreact [@user] 💀 🔥 🤡` (leave out `@user` to react on yourself)"
                )

            targets = {u.id for u in ctx.message.mentions} | raw_id_targets
            if not targets and ctx.message.reference:
                ref = await self.safe_call(lambda: ctx.channel.fetch_message(ctx.message.reference.message_id), retries=2)
                if isinstance(ref, discord.Message):
                    targets.add(ref.author.id)

            if not targets:
                targets = {self.user.id}

            react_map = self.active_reacts.setdefault(ctx.channel.id, {})
            for uid in targets:
                react_map[uid] = list(unique_emojis)
            self._schedule_persist()

            emj_display = " ".join(unique_emojis)
            who = f"YOU (`{self.user.name}`)" if targets == {self.user.id} else f"`{len(targets)}` target(s)"
            await self.flash_confirm(ctx.message, "AUTOREACT ON (SAVED)", f"Reacting {emj_display} on {who}.")

        @self.command(aliases=["unar"])
        async def unautoreact(ctx, target: str = ""):
            react_map = self.active_reacts.get(ctx.channel.id)
            if not react_map:
                return await self.flash_confirm(ctx.message, "AUTOREACT", "Nothing active in this chat.")

            if target.lower().strip() in ("me", "self"):
                react_map.pop(self.user.id, None)
                if not react_map:
                    self.active_reacts.pop(ctx.channel.id, None)
                self._schedule_persist()
                return await self.flash_confirm(ctx.message, "AUTOREACT UPDATED", "Stopped auto-reacting on you.")

            remove_ids = {u.id for u in ctx.message.mentions}
            no_mentions = re.sub(r"<@!?\d+>", "", ctx.message.content)
            for raw_id in re.findall(r"\b\d{17,20}\b", no_mentions):
                remove_ids.add(int(raw_id))
            if not remove_ids and ctx.message.reference:
                ref = await self.safe_call(lambda: ctx.channel.fetch_message(ctx.message.reference.message_id), retries=2)
                if isinstance(ref, discord.Message):
                    remove_ids.add(ref.author.id)

            if remove_ids:
                for uid in remove_ids:
                    react_map.pop(uid, None)
                if not react_map:
                    self.active_reacts.pop(ctx.channel.id, None)
                self._schedule_persist()
                return await self.flash_confirm(ctx.message, "AUTOREACT UPDATED", "Removed targeted user(s).")

            self.active_reacts.pop(ctx.channel.id, None)
            self._schedule_persist()
            await self.flash_confirm(ctx.message, "AUTOREACT OFF", "Cleared all targets in this chat.")

        @self.command()
        async def animate(ctx, *, text: str = None):
            self.animate_enabled = True
            self._schedule_persist()
            await self.flash_confirm(
                ctx.message, "ANIMATE ON", "Your latest message morphs across 9 sleek fonts every 2.0–2.5s."
            )
            if text:
                await self.safe_call(lambda: ctx.send(text), retries=3)

        @self.command()
        async def unanimate(ctx):
            self.animate_enabled = False
            await self.stop_active_animation()
            self._schedule_persist()
            await self.flash_confirm(ctx.message, "ANIMATE OFF", "All font animations stopped cleanly.")

        @self.command()
        async def aura(ctx, *, text: str):
            safe_text = text.strip()[:900]
            styled_main = apply_font_preserving_specials(safe_text, "bolditalic")
            styled_sub = to_small_caps(safe_text)
            formatted = f"> ◈  {styled_main}  ◈\n> -# {styled_sub}"
            await self.safe_call(lambda: ctx.message.edit(content=formatted), retries=3)

        @self.command()
        async def guard(ctx, mode: str = "symbol", preset: str = "sym"):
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
            self.guard_mode = "off"
            self._schedule_persist()
            await self.flash_confirm(ctx.message, "GUARD OFF", "Account guard stopped.")

        @self.command()
        async def snipe(ctx, *, args: str = ""):
            """
            ^snipe -> reveal last deleted message in this channel
            ^snipe @user [or user_id] -> watch user GLOBALLY and drop anything they delete into ^vault
            ^snipe list | ^snipe off @user | ^snipe clear -> manage watched users
            """
            arg_str = args.strip()
            low = arg_str.lower()

            if low == "list":
                if not self.snipe_watch_users:
                    return await self.flash_confirm(ctx.message, "VAULT SNIPE WATCH", "No users being tracked. Use `^snipe @user`.")
                names = ", ".join(f"`{n}`" for n in list(self.snipe_watch_users.values())[:20])
                return await self.flash_confirm(
                    ctx.message,
                    f"VAULT SNIPE WATCH ({len(self.snipe_watch_users)})",
                    f"{names}\n> Buffered msgs: `{len(self.snipe_watch_cache)}` | Vault: `{self.vault_channel_id or 'NOT SET'}`",
                    delay=6.0,
                )

            if low in ("clear", "clearall", "off all"):
                self.snipe_watch_users.clear()
                self.snipe_watch_cache.clear()
                self._schedule_persist()
                return await self.flash_confirm(ctx.message, "VAULT SNIPE CLEARED", "Stopped tracking all users.")

            if low.startswith(("off ", "remove ", "del ", "stop ")):
                return await unsnipe(ctx, args=arg_str.split(None, 1)[1])

            # Check if user passed @mention(s), raw user ID(s), or replied with `^snipe track`
            target_map: dict[int, str] = {}
            for u in ctx.message.mentions:
                if u.id != self.user.id:
                    target_map[u.id] = u.display_name
            no_mentions = re.sub(r"<@!?\d+>", "", arg_str)
            for raw_id in re.findall(r"\b\d{17,20}\b", no_mentions):
                uid = int(raw_id)
                if uid != self.user.id and uid not in target_map:
                    cached = self.get_user(uid)
                    target_map[uid] = cached.display_name if cached else str(uid)
            if not target_map and low in ("track", "watch", "add") and ctx.message.reference:
                ref = await self.safe_call(lambda: ctx.channel.fetch_message(ctx.message.reference.message_id), retries=2)
                if isinstance(ref, discord.Message) and ref.author.id != self.user.id:
                    target_map[ref.author.id] = ref.author.display_name

            if target_map:
                for uid, uname in target_map.items():
                    self.snipe_watch_users[uid] = uname[:40]
                if len(self.snipe_watch_users) > 30:
                    oldest = next(iter(self.snipe_watch_users))
                    self.snipe_watch_users.pop(oldest, None)
                self._schedule_persist()
                added = ", ".join(target_map.values())
                vault_note = (
                    f"Deleted msgs anywhere -> Vault `{self.vault_channel_id}`"
                    if self.vault_channel_id
                    else "WARNING: Run `^vault` in your private channel first so drops can be sent!"
                )
                return await self.flash_confirm(
                    ctx.message,
                    "GLOBAL VAULT SNIPE LOCKED",
                    f"Tracking `{added}` (Total: `{len(self.snipe_watch_users)}`)\n> {vault_note}",
                    delay=3.5,
                )

            # Default behavior: reveal last deleted message in current channel
            data = self.sniped_msgs.get(ctx.channel.id)
            if not data:
                return await self.flash_confirm(ctx.message, "SNIPE", "Nothing deleted in this chat recently.")

            body = f"**{data['author']}** ({format_ago(data['time'])} ago):\n> {data['content']}"
            if data["attachment"]:
                body += f"\n> Media: {data['attachment']}"
            await self.flash_confirm(ctx.message, "SNIPED", body, delay=10.0)

        @self.command(aliases=["unwatchsnipe"])
        async def unsnipe(ctx, *, args: str = ""):
            """^unsnipe @user | ^unsnipe all — removes target(s) from global vault snipe watch"""
            if not self.snipe_watch_users:
                return await self.flash_confirm(ctx.message, "UNSNIPE", "No users are being vault-sniped.")

            if args.lower().strip() in ("all", "clear"):
                self.snipe_watch_users.clear()
                self.snipe_watch_cache.clear()
                self._schedule_persist()
                return await self.flash_confirm(ctx.message, "UNSNIPE ALL", "Cleared all global vault snipe targets.")

            remove_ids: set[int] = {u.id for u in ctx.message.mentions if u.id != self.user.id}
            no_mentions = re.sub(r"<@!?\d+>", "", args)
            for raw_id in re.findall(r"\b\d{17,20}\b", no_mentions):
                remove_ids.add(int(raw_id))
            if not remove_ids and ctx.message.reference:
                ref = await self.safe_call(lambda: ctx.channel.fetch_message(ctx.message.reference.message_id), retries=2)
                if isinstance(ref, discord.Message):
                    remove_ids.add(ref.author.id)

            if not remove_ids:
                return await self.flash_confirm(ctx.message, "USAGE", "`^unsnipe @user` or `^unsnipe all`.", delay=3.0)

            removed_names = []
            for uid in remove_ids:
                name = self.snipe_watch_users.pop(uid, None)
                if name:
                    removed_names.append(name)
            for mid in [m for m, r in self.snipe_watch_cache.items() if r.get("uid") in remove_ids]:
                self.snipe_watch_cache.pop(mid, None)
            self._schedule_persist()

            if not removed_names:
                return await self.flash_confirm(ctx.message, "UNSNIPE", "User wasn't on vault snipe watch.")
            await self.flash_confirm(
                ctx.message,
                "VAULT SNIPE REMOVED",
                f"Stopped tracking `{', '.join(removed_names)}` | Remaining: `{len(self.snipe_watch_users)}`",
            )

        @self.command(aliases=["esnipe"])
        async def editsnipe(ctx):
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
                ctx.message, "VC LOCKED", f"Connected to `{ch_id}` 24/7 (permanent rejoin saved)."
            )

        @self.command()
        async def unvc(ctx):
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
            prefix = "-# ↪ Forwarded\n" if self._is_dm_or_gc(ctx.channel) else ""
            panel = (
                f"{prefix}> **◈ ꜰᴏʀʙɪᴅ ᴅᴇʟᴜxᴇ ᴘʀɪᴍᴇ (`^`)**\n"
                "> ────────────────────\n"
                "> **^status `dnd|online`** — Switch red DND or green PC status\n"
                "> **^route `[direct|next|auto on|off]`** — Direct-first proxy failover monitor\n"
                "> **^agent on `[reason]`** / **^agent off** — FORBID AI AGENT\n"
                "> **^vault** — Lock vault channel & optional default image\n"
                "> **^aislide** / **^aislideping** `@u1` — Lifetime text packer\n"
                "> **^aislidepraise** / **^aislidepraiseping** `@u1` — Packer + FORBID closer\n"
                "> **^aislideimage** / **^aislideimageping** `@u1` — Packer + vault image\n"
                "> **^aislidesmart** / **^aislidesmartping** `@u1` — Image ONLY if target posts media\n"
                "> **^slides** / **^unslide `@u1`** / **^unslideall** — Manage lifetime targets\n"
                "> **^slidestyle `on|off`** — Toggle stylish `**bold**` on AI slides (off by default)\n"
                "> **^autoreact `[@u]` `<e1>`** / **^unautoreact** — Auto-react\n"
                "> **^animate** / **^unanimate** — Live 9-font message morph\n"
                "> **^aura `<text>`** — Luxury framed typographic drop\n"
                "> **^guard** / **^guard font `[preset|mix]`** / **^unguard** — Symbol shield\n"
                "> **^snipe** / **^snipe `@u`** / **^unsnipe `@u`** / **^editsnipe** — Local + global vault snipe\n"
                "> **^vc `<channel_id>`** / **^unvc** — 24/7 permanent VC lock\n"
                "> **^purge `<amount>`** — Delete your last N messages"
            )
            edited = await self.safe_call(lambda: ctx.message.edit(content=panel), retries=3)
            await asyncio.sleep(1.0 if edited else 0.4)
            await self.safe_call(lambda: ctx.message.delete(), retries=2)


# --- ULTRA-LOW-RAM / LOW-BANDWIDTH RENDER KEEP-ALIVE ---
async def health_check(_):
    return web.Response(text="OK")


async def status_check(_):
    ready_count = len(BOT_STATUS["ready_ids"])
    accounts = list(BOT_STATUS.get("accounts", {}).values())
    primary = accounts[0] if accounts else {}
    http_code = 200 if ready_count > 0 else 503
    route_mgr.sync_status()
    return web.json_response(
        {
            "status": "OK" if ready_count > 0 else "DEGRADED",
            "edition": "2027-prime",
            "ram_mb": get_rss_mb(),
            "ready": f"{ready_count}/{BOT_STATUS['total']}",
            "user": primary.get("user", "none"),
            "route": BOT_STATUS["route"],
            "proxies_ready": f"{BOT_STATUS['proxies_ready']}/{len(route_mgr.proxies)}",
            "direct_cooldown_s": BOT_STATUS["direct_cooldown_s"],
            "auto_failback": BOT_STATUS["auto_failback"],
            "proxy_low_bw": BOT_STATUS["proxy_low_bw"],
            "status_mode": primary.get("status_mode", "dnd"),
            "slide_style": primary.get("slide_style", "off"),
            "slides": sum(a.get("slides", 0) for a in accounts),
            "reacts": sum(a.get("reacts", 0) for a in accounts),
            "snipe_watch": sum(a.get("snipe_watch", 0) for a in accounts),
            "vault_img": primary.get("vault_img", False),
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
    """60s Anti-OOM Armor: trims glibc heap + Stage 1 Soft Trim (320MB) + Stage 2 Self-Heal (420MB)."""
    while True:
        await asyncio.sleep(60)
        trim_memory()
        rss = get_rss_mb()
        if rss >= RAM_RECYCLE_MB:
            print(f"[RAM SELF-HEAL] RSS={rss}MB >= {RAM_RECYCLE_MB}MB — recycling bot cleanly before 512MB OOM...", flush=True)
            for bot in list(ACTIVE_BOTS):
                try:
                    await bot.persist_state()
                    bot.soft_trim_caches()
                    bot.request_reconnect(delay=5.0, reason="RAM self-heal")
                except Exception as e:
                    print(f"[RAM SELF-HEAL WARN] {e}", flush=True)
            trim_memory()
        elif rss >= RAM_SOFT_TRIM_MB:
            print(f"[RAM SOFT-TRIM] RSS={rss}MB >= {RAM_SOFT_TRIM_MB}MB — flushing disposable caches...", flush=True)
            for bot in list(ACTIVE_BOTS):
                try:
                    bot.soft_trim_caches()
                except Exception:
                    pass
            print(f"[RAM SOFT-TRIM DONE] RSS now {get_rss_mb()}MB", flush=True)


async def _boot_watchdog(bot: DeluxeBot, start_task: asyncio.Task, timeout_s: float = 75.0):
    """Aborts a hung boot (dead proxy or silent library 429 sleep) so failover happens in seconds."""
    await asyncio.sleep(timeout_s)
    if not start_task.done() and not bot.is_ready() and not bot.is_closed():
        bot.trigger_route_failover(600.0, reason=f"boot timeout ({timeout_s:.0f}s)")


async def run_bot(token: str):
    retry_delay = 45
    while True:
        route_idx, wait_all = await route_mgr.select_clean_route()
        if wait_all > 0:
            BOT_STATUS["last_error"] = (
                f"All routes (Direct + {len(route_mgr.proxies)} proxies) blocked — "
                f"retrying {route_mgr.label_for(route_idx)} in {wait_all:.0f}s"
            )
            print(f"[ROUTE WAIT] {BOT_STATUS['last_error']}", flush=True)
            slept = 0.0
            while slept < wait_all and route_mgr.forced_next_idx is None:
                step = min(30.0, wait_all - slept)
                await asyncio.sleep(step)
                slept += step
            continue

        bot = DeluxeBot(route_idx=route_idx)
        ACTIVE_BOTS.add(bot)
        start_task = asyncio.create_task(bot.start(token))
        bot._start_task = start_task
        wd_task = asyncio.create_task(_boot_watchdog(bot, start_task, timeout_s=75.0))

        try:
            print(
                f"[BOOT] Logging into Discord Gateway via {route_mgr.label_for(route_idx)} "
                f"(backups={route_mgr.ready_proxy_count()}/{len(route_mgr.proxies)})...",
                flush=True,
            )
            await start_task
            if bot._force_reconnect:
                wait = getattr(bot, "_reconnect_delay", 5.0)
                print(f"[RECONNECT] Fresh IDENTIFY session in {wait:.0f}s...", flush=True)
                await asyncio.sleep(wait)
                continue
            return
        except asyncio.CancelledError:
            if bot._force_reconnect:
                try:
                    await bot.close()
                except Exception:
                    pass
                wait = getattr(bot, "_reconnect_delay", 3.0)
                print(f"[FAILOVER REBOOT] Switching route in {wait:.0f}s...", flush=True)
                await asyncio.sleep(wait)
                continue
            raise
        except discord.LoginFailure as e:
            BOT_STATUS["last_error"] = "Invalid/revoked token — update DISCORD_TOKENS in Render"
            print(f"[!] Invalid token (not retrying): {e}", file=sys.stderr, flush=True)
            try:
                await bot.close()
            except Exception:
                pass
            return
        except discord.ConnectionClosed as e:
            if getattr(e, "code", None) == 4004:
                BOT_STATUS["last_error"] = "Token revoked (4004) — update DISCORD_TOKENS in Render"
                print(f"[!] Gateway 4004 Authentication failed (not retrying): {e}", file=sys.stderr, flush=True)
                try:
                    await bot.close()
                except Exception:
                    pass
                return
            BOT_STATUS["last_error"] = f"Gateway closed ({getattr(e, 'code', '?')}) — retrying in 15s"
            print(f"[AUTO-RETRY] Gateway closed ({getattr(e, 'code', '?')}): {e}. Retrying in 15s...", file=sys.stderr, flush=True)
            try:
                await bot.close()
            except Exception:
                pass
            await asyncio.sleep(15)
            continue
        except discord.HTTPException as e:
            if e.status == 429:
                ra = getattr(e, "retry_after", None)
                park_s = max(300.0, float(ra)) if ra else 1800.0
                route_mgr.mark_blocked(route_idx, park_s, reason=f"startup HTTP 429 ({park_s:.0f}s)")
                BOT_STATUS["last_error"] = f"{route_mgr.label_for(route_idx)} hit 429 — rotating to backup"
                try:
                    await bot.close()
                except Exception:
                    pass
                await asyncio.sleep(3)
                continue
            if e.status >= 500:
                BOT_STATUS["last_error"] = f"HTTP {e.status} — auto-retrying in 20s"
                print(f"[AUTO-RETRY] Startup HTTP {e.status}. Retrying in 20s...", file=sys.stderr, flush=True)
                try:
                    await bot.close()
                except Exception:
                    pass
                await asyncio.sleep(20)
                continue
            BOT_STATUS["last_error"] = f"HTTP {e.status}: {str(e)[:120]}"
            print(f"[!] Bot HTTP error: {e}", file=sys.stderr, flush=True)
            return
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            if route_idx >= 0:
                route_mgr.mark_blocked(route_idx, 900.0, reason=f"proxy net err: {type(e).__name__}")
                wait = 3
            else:
                wait = 15
            BOT_STATUS["last_error"] = f"Network error ({type(e).__name__}) — retrying in {wait}s"
            print(f"[AUTO-RETRY] Network drop on {route_mgr.label_for(route_idx)}: {e}. Retrying in {wait}s...", file=sys.stderr, flush=True)
            try:
                await bot.close()
            except Exception:
                pass
            await asyncio.sleep(wait)
            continue
        except Exception as e:
            err_name = type(e).__name__
            if err_name == "RateLimited":
                ra = getattr(e, "retry_after", 1800.0)
                route_mgr.mark_blocked(route_idx, max(300.0, float(ra)), reason=f"RateLimited ({ra}s)")
                try:
                    await bot.close()
                except Exception:
                    pass
                await asyncio.sleep(3)
                continue
            BOT_STATUS["last_error"] = f"{err_name}: {str(e)[:160]}"
            print(f"[!] Bot start failed: {err_name}: {e}", file=sys.stderr, flush=True)
            traceback.print_exc(file=sys.stderr)
            try:
                await bot.close()
            except Exception:
                pass
            await asyncio.sleep(20)
            continue
        finally:
            if not wd_task.done():
                wd_task.cancel()
            ACTIVE_BOTS.discard(bot)
            trim_memory()


async def main():
    global http_session, sync_lock
    logging.basicConfig(level=logging.WARNING, stream=sys.stdout, format="[%(name)s] %(levelname)s: %(message)s")
    http_logger = logging.getLogger("discord.http")
    http_logger.setLevel(logging.WARNING)
    http_logger.addHandler(Cloudflare429LogHandler())
    sync_lock = asyncio.Lock()

    shutdown_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, shutdown_event.set)
        except NotImplementedError:
            pass

    connector = aiohttp.TCPConnector(
        limit=10,
        limit_per_host=5,
        ttl_dns_cache=600,
        keepalive_timeout=20,
        enable_cleanup_closed=True,
    )
    http_session = aiohttp.ClientSession(connector=connector)

    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_get("/status", status_check)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    print(
        f"[WEB] Listening on port {PORT} | Edition=2027-PRIME | "
        f"BackupProxies={len(route_mgr.proxies)} | LowBW={LOW_BW_MODE} | ProxySaver={route_mgr.proxy_low_bw} | AutoFailback={route_mgr.auto_failback}",
        flush=True,
    )

    gc_task = asyncio.create_task(global_gc_loop())
    bot_tasks: list[asyncio.Task] = []

    try:
        await sync_groq_models()

        tokens = [t.strip() for t in RAW_TOKENS.split(",") if t.strip()]
        BOT_STATUS["total"] = len(tokens)
        if not tokens:
            BOT_STATUS["last_error"] = "DISCORD_TOKENS is empty — add token in Render Environment"
            print("[STANDBY] DISCORD_TOKENS is empty. Waiting in standby mode...", flush=True)
        else:
            bot_tasks = [asyncio.create_task(run_bot(t)) for t in tokens]
            gather_fut = asyncio.gather(*bot_tasks, return_exceptions=True)
            wait_stop = asyncio.create_task(shutdown_event.wait())
            done, _ = await asyncio.wait({gather_fut, wait_stop}, return_when=asyncio.FIRST_COMPLETED)
            if not wait_stop.done():
                wait_stop.cancel()
            if gather_fut in done and not shutdown_event.is_set():
                print(
                    "[STANDBY] All bot runners stopped (update DISCORD_TOKENS in Render to restart). "
                    "HTTP server stays alive — zero crash loops.",
                    flush=True,
                )

        if not shutdown_event.is_set():
            await shutdown_event.wait()
    finally:
        gc_task.cancel()
        for t in bot_tasks:
            if not t.done():
                t.cancel()
        if bot_tasks:
            await asyncio.gather(*bot_tasks, return_exceptions=True)
        try:
            await gc_task
        except asyncio.CancelledError:
            pass
        if http_session and not http_session.closed:
            await http_session.close()
        await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
