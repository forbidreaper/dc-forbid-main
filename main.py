import asyncio
import gc
import os
import random
import re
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

# --- VARIETY ENGINE (NON-REPETITIVE HUMAN HINGLISH) ---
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
    "4. Mix raw Indian street Hinglish slang (abe, chup kar, nikal, aukaat, rona band kar, shakal dekh, "
    "dimag ghutno mein, bhai tu rehne de, nalla, chapri, bakwas, clown, 2g brain, airball, cope).\n"
    "5. Follow the EXACT requested length and casing (ALL CAPS or lowercase). Output ONLY the roast line."
)

GUARD_TEXT_SYSTEM = (
    "You are a fast Discord automod protection filter analyzing the user's own chat message.\n"
    "Return ONLY ONE of these 3 exact outputs:\n"
    "1. SAFE — if clean with no bad words, slurs, or ban risk.\n"
    "2. DELETE — ONLY for severe account-termination risk (doxxing, CSAM, terrorism, self-harm/kys, explicit murder threats).\n"
    "3. PROTECT:<rewritten_message> — if it has any profanity, abuse, slurs, or automod-risky English/Hinglish words "
    "(even misspelled). Heavily mask ONLY those words using symbols/numbers (@, $, *, 0, 1, 3) and keep the rest unchanged."
)

GUARD_MEDIA_SYSTEM = (
    "Inspect this image/video frame and caption for Discord account ban risk. "
    "Reply UNSAFE only for explicit NSFW/nudity, extreme gore, self-harm, hate symbols, or illegal content. "
    "Otherwise reply SAFE. Output ONLY one word: SAFE or UNSAFE."
)

# --- HEAVY SYMBOLING ENGINE (MANDATORY ANTI-TRIGGER) ---
HEAVY_CHAR_MAP = {
    "a": "@", "e": "3", "i": "1", "o": "0", "s": "$", "u": "*", "t": "7"
}

HEAVY_WORDS = {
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


def obfuscate_word(word: str) -> str:
    """Applies heavy symbol substitution + zero-width space break to beat automod."""
    if word.startswith(("@", "<@", "#", "http")):
        return word

    chars = list(word)
    out = []
    swapped = False
    for idx, ch in enumerate(chars):
        low = ch.lower()
        if low in HEAVY_CHAR_MAP:
            out.append(HEAVY_CHAR_MAP[low])
            swapped = True
        else:
            out.append(ch)
        if idx == 0 and len(chars) >= 3:
            out.append("\u200b")

    res = "".join(out)
    if not swapped and len(res) >= 3:
        res = res[0] + "\u200b*" + res[2:]
    return res


def heavy_symbolize(text: str, force_roast_mode: bool = False, force_caps: bool = False) -> str:
    """Heavily symbolizes all risky words; in roast mode guarantees 3+ symbolized words."""
    tokens = text.split(" ")
    new_tokens = []
    sym_count = 0

    for tok in tokens:
        clean = re.sub(r"[^a-zA-Z]", "", tok).lower()
        if clean in HEAVY_WORDS:
            new_tokens.append(obfuscate_word(tok))
            sym_count += 1
        else:
            new_tokens.append(tok)

    if force_roast_mode and sym_count < 3:
        candidates = [
            i for i, t in enumerate(new_tokens)
            if len(re.sub(r"[^a-zA-Z]", "", t)) >= 4
            and "\u200b" not in t
            and not t.startswith(("@", "<@", "#", "http"))
        ]
        random.shuffle(candidates)
        for i in candidates[: max(3 - sym_count, 1)]:
            new_tokens[i] = obfuscate_word(new_tokens[i])

    result = " ".join(new_tokens)
    if force_caps:
        result = result.upper()
        result = result.replace("@EVERYONE", "@everyone").replace("@HERE", "@here")
    return result


# --- LIVE GROQ MODEL AUTO-SYNC & REQUEST ENGINE ---
async def sync_groq_models() -> tuple[bool, str]:
    """Pulls live accessible models directly from your Groq account so 404s never happen."""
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
                return 0  # Best Hinglish + supports reasoning_effort="none"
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
                return 0  # Instant in non-thinking mode
            if "gpt-oss-20b" in m:
                return 1  # ~1000 tps
            if "gpt-oss-120b" in m:
                return 2
            return 3

        ROAST_MODELS = sorted(chat_models, key=roast_rank)[:4]
        GUARD_MODELS = sorted(chat_models, key=guard_rank)[:3]
        vision_list = [mid for mid in chat_models if any(v in mid.lower() for v in VISION_HINTS)]
        VISION_MODEL = vision_list[0] if vision_list else ""

        print(f"[GROQ SYNC OK] Roast={ROAST_MODELS} | Guard={GUARD_MODELS} | Vision={VISION_MODEL or 'None'}")
        return True, ""


def _build_groq_payload(model: str, messages: list, max_out: int, temp: float, is_roast: bool = False) -> dict:
    """Applies model-specific Groq tuning (Qwen3.8 non-thinking, GPT-OSS low reasoning)."""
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
        # GPT-OSS counts reasoning tokens inside max_completion_tokens
        payload["max_completion_tokens"] = max(max_out + 280, 420)
    else:
        payload["max_completion_tokens"] = max_out

    return payload


async def groq_request(
    mode: str,
    system: str,
    user: str,
    max_tokens: int = 110,
    temp: float = 0.9,
) -> tuple[str | None, str, str]:
    """
    Returns (reply_text, model_used, error_reason).
    mode = 'roast' or 'guard'. Auto-syncs models if empty and fails over cleanly.
    """
    models = ROAST_MODELS if mode == "roast" else GUARD_MODELS
    if not models:
        ok, err = await sync_groq_models()
        if not ok:
            return None, "", err
        models = ROAST_MODELS if mode == "roast" else GUARD_MODELS

    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]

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
                        print(f"[GROQ EMPTY] {model} returned blank content")
                        continue
                    low = text.lower()
                    if low.startswith(("i cannot", "i can't", "sorry, i", "as an ai", "i apologize")):
                        last_err = f"Refusal on {model}"
                        print(f"[GROQ REFUSAL] {model}: {text[:90]}")
                        continue
                    return text, model, ""
                else:
                    body = (await resp.text())[:220].replace("\n", " ")
                    last_err = f"HTTP {resp.status} ({model}): {body}"
                    print(f"[GROQ ERROR] {last_err}")
                    if resp.status == 401:
                        return None, model, f"HTTP 401 Invalid GROQ_API_KEY"
        except Exception as e:
            last_err = f"{type(e).__name__} ({model}): {e}"
            print(f"[GROQ EXCEPTION] {last_err}")

    return None, "", last_err


async def groq_vision_unsafe(image_url: str, caption: str = "") -> bool:
    """Zero-download image/MP4 safety scan using Groq's active vision model (Qwen3.8-27B)."""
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
        self.vc_target: tuple[int | None, int] | None = None
        self.guard_enabled: bool = False

        # Live ^animate state
        self.animate_enabled: bool = False
        self.animate_task: asyncio.Task | None = None
        self.animate_current: tuple[discord.Message, str] | None = None

        self._register_commands()

    async def flash_confirm(self, msg: discord.Message, title: str, body: str, delay: float = 2.0):
        """Universal quote-block panel (works in ALL servers with zero automod timeouts)."""
        content = f"> **» {title}**\n> {body}"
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
        """
        Glitch-Dissolve -> Matrix Cyber-Decode -> Typewriter Cursor -> Clean Lock.
        Rate-limit safe (1.25s spacing). Automatically restores text when stopped.
        """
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
                # Stage 1: Glitch dissolve down
                for idx, length in enumerate(down_lens):
                    await asyncio.sleep(1.25)
                    tail = glitch_blocks[idx % len(glitch_blocks)]
                    chunk = full_text[:length].rstrip() or full_text[0]
                    await msg.edit(content=f"{chunk} {tail}")

                # Stage 2: Matrix cyber-decode sweep
                for length in decode_lens:
                    await asyncio.sleep(1.25)
                    decoded = full_text[:length]
                    rem_len = min(4, n - length)
                    scrambled = "".join(random.choice(cipher_chars) for _ in range(rem_len))
                    await msg.edit(content=f"{decoded}{scrambled} ▌")

                # Stage 3: Clean lock
                await asyncio.sleep(1.25)
                await msg.edit(content=full_text)
                await asyncio.sleep(2.4)
        except asyncio.CancelledError:
            raise
        except discord.HTTPException:
            self.animate_current = None

    async def join_vc_raw(self, guild_id: int | None, channel_id: int | None):
        """Raw Gateway Opcode 4: 24/7 VC connection with 0 UDP bandwidth and 0 PyNaCl RAM."""
        if self.ws:
            await self.ws.voice_state(guild_id, channel_id, self_mute=True, self_deaf=True)

    async def on_ready(self):
        await self.change_presence(status=discord.Status.online)
        if self.vc_target:
            await self.join_vc_raw(*self.vc_target)
        if not self.keep_online_loop.is_running():
            self.keep_online_loop.start()
        print(f"[+] 24/7 Online: {self.user} ({self.user.id})")

    async def on_resumed(self):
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

    @tasks.loop(minutes=20)
    async def keep_online_loop(self):
        if self.is_ready():
            await self.change_presence(status=discord.Status.online)

    async def _handle_guard(self, message: discord.Message) -> tuple[bool, str]:
        """AI-powered guard with heavy symboling + unsafe image/MP4 auto-delete."""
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

        verdict, _, _ = await groq_request("guard", GUARD_TEXT_SYSTEM, text, max_tokens=180, temp=0.1)
        if verdict:
            upper = verdict.upper()
            if upper.startswith("DELETE"):
                try:
                    await message.delete()
                except discord.HTTPException:
                    pass
                return True, ""
            if upper.startswith("PROTECT:"):
                ai_protected = verdict.split(":", 1)[1].strip()
                final_protected = heavy_symbolize(ai_protected, force_roast_mode=False)
                if final_protected and final_protected != text:
                    try:
                        await message.edit(content=final_protected)
                        return False, final_protected
                    except discord.HTTPException:
                        return False, text

        # Local heavy-symbol fallback
        local_check = heavy_symbolize(text, force_roast_mode=False)
        if local_check != text:
            try:
                await message.edit(content=local_check)
                return False, local_check
            except discord.HTTPException:
                pass

        return False, text

    async def _process_aislide_reply(self, message: discord.Message, slide: dict):
        ch_id = message.channel.id
        # Anti-OOM cap: prevents 500-message spam raids from flooding memory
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
                    roast, used_model, err = await groq_request(
                        "roast", HINGLISH_PACK_SYSTEM, user_prompt, max_tokens=max_tok, temp=0.95
                    )
                    if not roast:
                        print(f"[AISLIDE ERROR] Groq failed: {err}")
                        return

                    roast = re.sub(r"^#{1,3}\s+", "", roast).strip().strip('"').strip("'")
                    roast = heavy_symbolize(roast, force_roast_mode=True, force_caps=is_caps)

                    slide["recent"].append(roast)
                    if len(slide["recent"]) > 12:
                        slide["recent"].pop(0)

                    ping = random.choice(["@everyone ", "@here "]) if random.random() < 0.25 else ""
                    final_text = f"{header_prefix}{ping}{roast}"

                    await asyncio.sleep(min(3.2, max(1.0, len(roast) * random.uniform(0.03, 0.048))))

                file_to_send = None
                media_path = slide.get("media")
                if media_path and os.path.exists(media_path):
                    file_to_send = discord.File(media_path)

                try:
                    await message.reply(content=final_text, file=file_to_send, mention_author=False)
                except discord.HTTPException:
                    pass
        finally:
            self.slide_pending[ch_id] = max(0, self.slide_pending.get(ch_id, 1) - 1)

    async def on_message(self, message: discord.Message):
        if message.author.id == self.user.id:
            if message.content.startswith("^"):
                await self.process_commands(message)
                return

            final_text = message.content
            if self.guard_enabled:
                deleted, final_text = await self._handle_guard(message)
                if deleted:
                    return

            if self.animate_enabled and final_text.strip():
                await self.stop_active_animation()
                self.animate_task = asyncio.create_task(self._run_cyber_animation(message, final_text))
            return

        slide = self.active_slides.get(message.channel.id)
        if slide and message.author.id in slide["targets"]:
            asyncio.create_task(self._process_aislide_reply(message, slide))

    def _register_commands(self):
        @self.command()
        async def testai(ctx):
            """^testai — syncs live Groq models & verifies real AI output"""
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

        @self.command()
        async def aislide(ctx):
            """^aislide @u1 @u2 (attach optional PNG/MP4)"""
            targets = {u.id for u in ctx.message.mentions if u.id != self.user.id}
            if not targets:
                return await self.flash_confirm(ctx.message, "ERROR", "Mention at least one `@user`.")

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
                ctx.channel.id, {"targets": set(), "media": None, "recent": []}
            )
            entry["targets"].update(targets)
            if media_path:
                entry["media"] = media_path

            names = ", ".join(u.display_name for u in ctx.message.mentions if u.id != self.user.id)
            mode = "MEDIA + PACK" if entry["media"] else "HINGLISH PACK"
            await self.flash_confirm(
                ctx.message, f"SLIDED • {mode}", f"Locked on `{names}` ({len(entry['targets'])} active)"
            )

        @self.command()
        async def unaislide(ctx):
            """^unaislide — stops aislide and clears media"""
            removed = self.active_slides.pop(ctx.channel.id, None)
            self.slide_pending.pop(ctx.channel.id, None)
            if removed and removed.get("media") and os.path.exists(removed["media"]):
                try:
                    os.remove(removed["media"])
                except OSError:
                    pass
            await self.flash_confirm(ctx.message, "UNSLIDED", "Target lock and media cleared.")

        @self.command()
        async def animate(ctx, *, text: str = None):
            """^animate — toggles glitch-dissolve & cyber-decode animation on your latest message"""
            self.animate_enabled = True
            await self.flash_confirm(ctx.message, "ANIMATE ON", "Cyber-decode active on your latest message.")
            if text:
                await ctx.send(text)  # on_message picks this up cleanly (zero double-task race)

        @self.command()
        async def unanimate(ctx):
            """^unanimate — stops all active animations cleanly"""
            self.animate_enabled = False
            await self.stop_active_animation()
            await self.flash_confirm(ctx.message, "ANIMATE OFF", "All animations stopped cleanly.")

        @self.command()
        async def vc(ctx, raw_channel: str):
            """^vc <channel_id> — stays in VC 24/7 with zero bandwidth"""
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
            await self.flash_confirm(ctx.message, "VC LOCKED", f"Connected to `{ch_id}` 24/7.")

        @self.command()
        async def unvc(ctx):
            """^unvc — disconnects from locked VC"""
            if not self.vc_target:
                return await self.flash_confirm(ctx.message, "VC", "Not connected to any locked VC.")
            guild_id, _ = self.vc_target
            self.vc_target = None
            await self.join_vc_raw(guild_id, None)
            await self.flash_confirm(ctx.message, "UNVC", "Disconnected cleanly.")

        @self.command()
        async def guard(ctx):
            """^guard — AI heavy-symbol shield + unsafe image/MP4 auto-delete"""
            self.guard_enabled = True
            await self.flash_confirm(ctx.message, "GUARD ON", "AI heavy-symbol shield & media guard active.")

        @self.command()
        async def unguard(ctx):
            """^unguard — disables AI guard"""
            self.guard_enabled = False
            await self.flash_confirm(ctx.message, "GUARD OFF", "Account guard stopped.")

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
            """^help — clean universal quote panel (zero automod timeouts)"""
            panel = (
                "> **» DELUXE PANEL (`^`)**\n"
                "> \n"
                "> **^aislide @u1 @u2** — Hinglish AI packer matching CAPS, `#`, length + heavy symbols (attach PNG/MP4 for media)\n"
                "> **^unaislide** — Stop aislide & clear media\n"
                "> **^animate** — Glitch-dissolve & cyber-decode animation on your latest message\n"
                "> **^unanimate** — Stop all active animations\n"
                "> **^guard** — AI heavy-symbol protector + unsafe text/media auto-delete\n"
                "> **^unguard** — Turn off guard\n"
                "> **^vc `<channel_id>`** — 24/7 zero-bandwidth VC lock\n"
                "> **^unvc** — Disconnect from VC\n"
                "> **^purge `<amount>`** — Delete your last messages/images in this server, DM, or GC\n"
                "> **^testai** — Sync live Groq models & test AI"
            )
            try:
                await ctx.message.edit(content=panel)
                await asyncio.sleep(12.0)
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
