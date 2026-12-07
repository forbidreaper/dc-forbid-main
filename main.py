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
GROQ_HEADERS = {
    "Authorization": f"Bearer {GROQ_API_KEY}",
    "Content-Type": "application/json",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
}

# Model fallback chains so a single rate-limit or refusal never kills the bot
ROAST_MODELS = [
    "llama-3.3-70b-versatile",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "llama-3.1-8b-instant",
]
GUARD_MODELS = [
    "llama-3.1-8b-instant",
    "llama-3.3-70b-versatile",
]
VISION_MODEL = "meta-llama/llama-4-scout-17b-16e-instruct"

os.makedirs("/tmp/dlx_media", exist_ok=True)
http_session: aiohttp.ClientSession | None = None

# --- VARIETY ENGINE (FRESH EVERY SINGLE TIME) ---
ROAST_STYLES = [
    "Delhi street sarcasm — roast how embarrassing their reply was",
    "Mumbai tapori banter — laugh at them like they are a walking meme",
    "ice-cold disrespect — treat them like an irrelevant NPC in chat",
    "roast their IQ and typing — say their brain is running on 2G network",
    "call out their crying and desperate attention-seeking energy",
    "treat them like a loud kid trying way too hard to act tough online",
    "twist their exact words back on them with ruthless deadpan disrespect",
    "chaotic Hinglish roast-battle packing that hits straight at their ego",
    "laugh at their comeback like it is the weakest airball in server history",
    "mock how hard they are sweating behind the screen just to drop mid lines",
    "act disgusted that anyone had to read what they just typed",
    "humiliate them for getting cooked live in front of the whole chat",
]

# Written to get 100% raw Hinglish heat WITHOUT triggering Llama safety refusals
HINGLISH_PACK_SYSTEM = (
    "You are a sharp, savage Indian Discord roast-battle champion writing comebacks in raw Delhi/Mumbai Hinglish.\n"
    "RULES:\n"
    "1. Sound 100% like a real teenager roasting in Discord chat — zero robotic tone, zero politeness, no quotes, no hashtags.\n"
    "2. Never reuse boring AI cliches like 'bro really thought' or 'who let bro cook'. Make every single line completely original.\n"
    "3. Directly mock what the opponent just typed so it gets right on their nerves.\n"
    "4. Use natural Indian street Hinglish slang (abe, chup kar, nikal, aukaat, rona band kar, shakal dekh, "
    "dimag ghutno mein, bhai tu rehne de, nalla, chapri, bakwas, clown, 2g brain, airball, cope).\n"
    "5. Strictly match the requested LENGTH and CASE (ALL CAPS or lowercase). Output ONLY the comeback line."
)

GUARD_TEXT_SYSTEM = (
    "You are a fast Discord automod protection filter analyzing the user's own chat message.\n"
    "Return ONLY one of these 3 exact outputs:\n"
    "1. SAFE — if the message has no profanity, slurs, or ban risk.\n"
    "2. DELETE — ONLY if it contains severe account-termination content (doxxing, CSAM, terrorism, self-harm/kys, real violence threats).\n"
    "3. PROTECT:<rewritten_message> — if it has any profanity, bad words, or automod-risky English/Hinglish words "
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
    """Heavy symbol swap + zero-width space break to defeat Discord automod."""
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
    """Applies heavy symboling to all trigger words; in roast mode guarantees 3+ symbolized words."""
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


# --- GROQ API ENGINE (WITH REAL ERROR REPORTING & MODEL FALLBACK) ---
async def groq_request(
    models: list[str],
    system: str,
    user: str,
    max_tokens: int = 90,
    temp: float = 0.9,
) -> tuple[str | None, str]:
    """Returns (reply_text, error_reason). Automatically chains fallback models."""
    if not GROQ_API_KEY:
        return None, "GROQ_API_KEY env var is missing/empty"
    if not http_session or http_session.closed:
        return None, "HTTP session not initialized"

    last_err = "Unknown error"
    for model in models:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens,
            "temperature": min(temp, 1.0),
        }
        try:
            async with http_session.post(
                GROQ_URL,
                json=payload,
                headers=GROQ_HEADERS,
                timeout=aiohttp.ClientTimeout(total=12),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    text = data["choices"][0]["message"]["content"].strip()
                    low = text.lower()
                    if low.startswith(("i cannot", "i can't", "sorry, i", "as an ai", "i apologize")):
                        last_err = f"Model refusal on {model}"
                        print(f"[GROQ REFUSAL] {model}: {text[:100]}")
                        continue
                    return text, ""
                else:
                    body = (await resp.text())[:220].replace("\n", " ")
                    last_err = f"HTTP {resp.status} ({model}): {body}"
                    print(f"[GROQ ERROR] {last_err}")
                    # 401 = bad API key, no point retrying other models
                    if resp.status == 401:
                        return None, f"HTTP 401 Invalid GROQ_API_KEY: {body[:100]}"
        except Exception as e:
            last_err = f"Exception ({model}): {type(e).__name__}: {e}"
            print(f"[GROQ EXCEPTION] {last_err}")

    return None, last_err


async def groq_vision_unsafe(image_url: str, caption: str = "") -> bool:
    if not GROQ_API_KEY or not http_session:
        return False
    prompt = GUARD_MEDIA_SYSTEM + (f"\nCaption: {caption}" if caption else "")
    payload = {
        "model": VISION_MODEL,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": image_url}},
                ],
            }
        ],
        "max_tokens": 5,
        "temperature": 0.0,
    }
    try:
        async with http_session.post(
            GROQ_URL,
            json=payload,
            headers=GROQ_HEADERS,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                return "UNSAFE" in data["choices"][0]["message"]["content"].strip().upper()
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
            chunk_guilds_at_startup=False,  # Saves ~80% Gateway bandwidth
            max_messages=40,                # Prevents RAM growth / OOM
        )
        self.active_slides: dict[int, dict] = {}
        self.slide_locks: dict[int, asyncio.Lock] = {}
        self.vc_target: tuple[int | None, int] | None = None
        self.guard_enabled: bool = False

        # Live ^animate state
        self.animate_enabled: bool = False
        self.animate_task: asyncio.Task | None = None
        self.animate_current: tuple[discord.Message, str] | None = None

        self._register_commands()

    async def flash_confirm(self, msg: discord.Message, title: str, body: str, delay: float = 2.0):
        """Universal quote-block panel (zero server automod timeouts)."""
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
        Cool rate-limit-safe loop:
        1. Glitch-dissolve erase down (▓▒░)
        2. Cyber-decode sweep (scrambled symbols decoding into real letters + ▌ cursor)
        3. Clean lock pause before next cycle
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

                # Stage 2: Matrix cyber-decode left-to-right
                for length in decode_lens:
                    await asyncio.sleep(1.25)
                    decoded = full_text[:length]
                    rem_len = min(4, n - length)
                    scrambled = "".join(random.choice(cipher_chars) for _ in range(rem_len))
                    await msg.edit(content=f"{decoded}{scrambled} ▌")

                # Stage 3: Clean final lock
                await asyncio.sleep(1.25)
                await msg.edit(content=full_text)
                await asyncio.sleep(2.4)
        except asyncio.CancelledError:
            raise
        except discord.HTTPException:
            self.animate_current = None

    async def join_vc_raw(self, guild_id: int | None, channel_id: int | None):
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
        """AI-powered guard with heavy symboling + unsafe media auto-delete."""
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

        verdict, _ = await groq_request(GUARD_MODELS, GUARD_TEXT_SYSTEM, text, max_tokens=180, temp=0.1)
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

        # Local heavy-symbol safety net
        local_check = heavy_symbolize(text, force_roast_mode=False)
        if local_check != text:
            try:
                await message.edit(content=local_check)
                return False, local_check
            except discord.HTTPException:
                pass

        return False, text

    async def _process_aislide_reply(self, message: discord.Message, slide: dict):
        lock = self.slide_locks.setdefault(message.channel.id, asyncio.Lock())
        async with lock:
            if message.channel.id not in self.active_slides:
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
                len_guide, max_tok = "short & punchy (6 to 11 words)", 55
            elif wc <= 18:
                len_guide, max_tok = f"medium pack ({wc} to {wc + 6} words)", 110
            else:
                len_guide, max_tok = f"heavy multi-line pack ({wc} to {wc + 12} words)", min(240, wc * 3 + 35)

            style = random.choice(ROAST_STYLES)
            recent_lines = "\n".join(f"- {r}" for r in slide["recent"][-8:]) or "none"

            user_prompt = (
                f"Opponent said: {clean_msg}\n"
                f"Roast angle: {style}\n"
                f"Length: {len_guide}\n"
                f"Case: {'ALL CAPS' if is_caps else 'all lowercase'}\n"
                f"DO NOT repeat words or openers from:\n{recent_lines}"
            )

            await asyncio.sleep(random.uniform(0.45, 0.95))

            async with message.channel.typing():
                roast, err = await groq_request(
                    ROAST_MODELS, HINGLISH_PACK_SYSTEM, user_prompt, max_tokens=max_tok, temp=0.95
                )
                if not roast:
                    print(f"[AISLIDE ERROR] All Groq models failed: {err}")
                    return

                roast = re.sub(r"^#{1,3}\s+", "", roast).strip().strip('"').strip("'")
                # Mandatory heavy symboling on every roast
                roast = heavy_symbolize(roast, force_roast_mode=True, force_caps=is_caps)

                slide["recent"].append(roast)
                if len(slide["recent"]) > 12:
                    slide["recent"].pop(0)

                ping = random.choice(["@everyone ", "@here "]) if random.random() < 0.25 else ""
                final_text = f"{header_prefix}{ping}{roast}"

                await asyncio.sleep(min(3.4, max(1.1, len(roast) * random.uniform(0.032, 0.05))))

            file_to_send = None
            media_path = slide.get("media")
            if media_path and os.path.exists(media_path):
                file_to_send = discord.File(media_path)

            try:
                await message.reply(content=final_text, file=file_to_send, mention_author=False)
            except discord.HTTPException:
                pass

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
            """^testai — tests Groq live and prints exact error if it fails"""
            res, err = await groq_request(
                ROAST_MODELS,
                "Reply in 5 words in Hinglish.",
                "say hi",
                max_tokens=25,
                temp=0.8,
            )
            if res:
                await self.flash_confirm(ctx.message, "GROQ LIVE", f"Reply: `{res}`", delay=5.0)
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
            if removed and removed.get("media") and os.path.exists(removed["media"]):
                try:
                    os.remove(removed["media"])
                except OSError:
                    pass
            await self.flash_confirm(ctx.message, "UNSLIDED", "Target lock and media cleared.")

        @self.command()
        async def animate(ctx, *, text: str = None):
            """^animate — toggles cyber-decode + glitch animation on every message you send"""
            self.animate_enabled = True
            await self.flash_confirm(ctx.message, "ANIMATE ON", "Cyber-decode animation active on latest message.")
            if text:
                await ctx.send(text)  # on_message picks this up cleanly with zero double-task race

        @self.command()
        async def unanimate(ctx):
            """^unanimate — stops all animations cleanly"""
            self.animate_enabled = False
            await self.stop_active_animation()
            await self.flash_confirm(ctx.message, "ANIMATE OFF", "All animations stopped.")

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
            """^unvc — leaves locked VC"""
            if not self.vc_target:
                return await self.flash_confirm(ctx.message, "VC", "Not connected to any locked VC.")
            guild_id, _ = self.vc_target
            self.vc_target = None
            await self.join_vc_raw(guild_id, None)
            await self.flash_confirm(ctx.message, "UNVC", "Disconnected cleanly.")

        @self.command()
        async def guard(ctx):
            """^guard — AI auto-protection with heavy symboling + unsafe media delete"""
            self.guard_enabled = True
            await self.flash_confirm(ctx.message, "GUARD ON", "AI heavy-symbol shield & media guard active.")

        @self.command()
        async def unguard(ctx):
            """^unguard — turns off AI guard"""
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
            """^help — clean universal quote panel (no automod timeouts)"""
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
                "> **^testai** — Live Groq API health check"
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
    global http_session
    http_session = aiohttp.ClientSession()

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
