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
RAW_TOKENS = os.getenv("DISCORD_TOKENS", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip().strip('"').strip("'")
PORT = int(os.getenv("PORT", 8080))

# 70B for unmatched human Hinglish roasts; 8B for ultra-fast ~200ms guard
ROAST_MODEL = "llama-3.3-70b-versatile"
GUARD_MODEL = "llama-3.1-8b-instant"
VISION_MODEL = "meta-llama/llama-4-scout-17b-16e-instruct"

os.makedirs("/tmp/dlx_media", exist_ok=True)
http_session: aiohttp.ClientSession | None = None

# --- VARIETY ENGINE (PREVENTS REPETITIVE AI ROASTS) ---
ROAST_STYLES = [
    "pure Delhi street aggression, mock how pathetic their line was",
    "Mumbai tapori sarcasm, laugh at them like they are a joke",
    "ice-cold disrespect, act like they are completely irrelevant and invisible",
    "attack their IQ and typing, say their brain is lagging on 2G",
    "mock their desperation for attention and crying energy in chat",
    "treat them like a loud 10-year-old trying to act tough behind a screen",
    "savage deadpan dismissal, twist their own words back against them",
    "unhinged chaotic Hinglish packing, zero mercy, hit their ego directly",
    "roast their comeback as the weakest airball in server history",
    "call out how hard they are sweating just to type mid replies",
    "act disgusted that you even had to read their message",
    "mock them for getting cooked live in front of everyone in chat",
]

HINGLISH_PACK_SYSTEM = (
    "You are a ruthless Indian Discord chat packer roasting someone in raw Delhi/Mumbai Hinglish.\n"
    "STRICT RULES:\n"
    "1. Sound 100% like a real human packing in chat — NEVER robotic, NEVER polite, NEVER use quotes or hashtags.\n"
    "2. NEVER reuse cliché AI openers like 'bro really thought' or 'who let bro cook'. Invent fresh, savage Hinglish insults every time.\n"
    "3. Directly mock what they just wrote so it gets on their nerves.\n"
    "4. Heavily disguise harsh/trigger words using symbols and numbers (e.g. b$dk, ch*t1ya, m@d@rch0d, g@nd, l0du, f*ck, b1tch, r@nd1).\n"
    "5. Follow the EXACT requested length and casing (ALL CAPS or lowercase). Output ONLY the roast text."
)

GUARD_TEXT_SYSTEM = (
    "You are a Discord account safety & anti-automod AI.\n"
    "Analyze the user's message and output ONLY ONE of these 3 formats:\n"
    "1. SAFE -> if completely clean with no bad words or ban risk.\n"
    "2. DELETE -> ONLY if it has extreme instant-ban risk (doxxing, CSAM, terrorism, explicit kys/self-harm, real murder threats).\n"
    "3. PROTECT:<rewritten_message> -> if it has ANY profanity, abuse, slurs, or automod-risky English/Hinglish words "
    "(even misspelled). Heavily mask ONLY those risky words with symbols/numbers (@, $, *, 0, 1, 3) while keeping the rest identical."
)

GUARD_MEDIA_SYSTEM = (
    "You are a strict Discord ban-risk scanner. Inspect the image/video frame and caption. "
    "Reply UNSAFE only for explicit NSFW/nudity, extreme gore, self-harm, hate symbols, or illegal content. "
    "Otherwise reply SAFE. Output ONLY one word: SAFE or UNSAFE."
)

# --- HEAVY SYMBOLING ENGINE (ANTI-TRIGGER / ANTI-AUTOMOD) ---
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
    "bakchodi", "chinal", "chakka", "hijda", "nalla", "chhapri", "chapri"
}


def obfuscate_word(word: str, heavy: bool = True) -> str:
    """Applies heavy symbol swaps + zero-width space breaks to bypass Discord automod."""
    # Keep pings and mentions untouched
    if word.startswith(("@", "<@", "#", "http")):
        return word

    chars = list(word)
    out = []
    swapped = False
    for idx, ch in enumerate(chars):
        low = ch.lower()
        if low in HEAVY_CHAR_MAP and (heavy or idx > 0):
            # Swap vowels/key letters into symbols
            if idx % 2 == 1 or heavy:
                out.append(HEAVY_CHAR_MAP[low])
                swapped = True
            else:
                out.append(ch)
        else:
            out.append(ch)
        # Insert invisible zero-width space inside word so regex filters can't match
        if idx == 0 and len(chars) >= 3:
            out.append("\u200b")

    res = "".join(out)
    if not swapped and len(res) >= 3:
        res = res[0] + "\u200b*" + res[2:]
    return res


def heavy_symbolize(text: str, force_roast_mode: bool = False, force_caps: bool = False) -> str:
    """
    Heavily symbolizes all known English/Hinglish trigger words.
    In roast mode, guarantees at least 2-3 words are heavily symbolized no matter what.
    """
    tokens = text.split(" ")
    new_tokens = []
    symbolized_count = 0

    for tok in tokens:
        clean = re.sub(r"[^a-zA-Z]", "", tok).lower()
        if clean in HEAVY_WORDS:
            new_tokens.append(obfuscate_word(tok, heavy=True))
            symbolized_count += 1
        else:
            new_tokens.append(tok)

    # Guarantee heavy symboling in every roast even if AI used mild words
    if force_roast_mode and symbolized_count < 2:
        candidates = [
            i for i, t in enumerate(new_tokens)
            if len(re.sub(r"[^a-zA-Z]", "", t)) >= 4 and not t.startswith(("@", "<@", "#"))
        ]
        random.shuffle(candidates)
        for i in candidates[: max(2 - symbolized_count, 1)]:
            new_tokens[i] = obfuscate_word(new_tokens[i], heavy=True)

    result = " ".join(new_tokens)
    if force_caps:
        # Preserve lowercase @everyone / @here so Discord actually pings
        result = result.upper()
        result = result.replace("@EVERYONE", "@everyone").replace("@HERE", "@here")
    return result


async def groq_chat(
    model: str,
    system: str,
    user: str,
    max_tokens: int = 90,
    temp: float = 0.9,
) -> str | None:
    if not GROQ_API_KEY:
        print("[GROQ ERROR] GROQ_API_KEY is empty!")
        return None
    if not http_session:
        return None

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
            "https://api.groq.com/openai/v1/chat/completions",
            json=payload,
            headers={
                "Authorization": f"Bearer {GROQ_API_KEY}",
                "Content-Type": "application/json",
            },
            timeout=aiohttp.ClientTimeout(total=12),
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                text = data["choices"][0]["message"]["content"].strip()
                # Reject Llama safety refusals so they never get sent in chat
                if text.lower().startswith(("i cannot", "i can't", "sorry, i", "as an ai")):
                    print(f"[GROQ REFUSAL on {model}]: {text}")
                    return None
                return text
            else:
                err = await resp.text()
                print(f"[GROQ HTTP {resp.status} on {model}]: {err[:250]}")
                return None
    except Exception as e:
        print(f"[GROQ EXCEPTION on {model}]: {e}")
        return None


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
            "https://api.groq.com/openai/v1/chat/completions",
            json=payload,
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                return "UNSAFE" in data["choices"][0]["message"]["content"].strip().upper()
    except Exception:
        return False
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


# --- MULTI-TOKEN ENGINE ---
class DeluxeBot(commands.Bot):
    def __init__(self):
        super().__init__(
            command_prefix="^",
            self_bot=True,
            help_command=None,
            chunk_guilds_at_startup=False,  # Saves ~80% Gateway bandwidth
            max_messages=40,                # Prevents RAM creep / OOM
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
        """Universal quote-block panel (works in ALL servers without causing automod timeouts)."""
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

    async def _run_cool_animation(self, msg: discord.Message, full_text: str):
        """Glitch-erase + live cursor typewriter reveal (rate-limit safe)."""
        self.animate_current = (msg, full_text)
        n = len(full_text)
        if n <= 1:
            return

        step = max(1, n // 6)
        down_lens = list(range(n - step, 0, -step))
        if not down_lens or down_lens[-1] != 1:
            down_lens.append(1)
        up_lens = list(range(1 + step, n, step))

        glitch_tails = ("▓", "▒", "░")
        try:
            while True:
                # Phase 1: Glitch-erase down
                for idx, length in enumerate(down_lens):
                    await asyncio.sleep(1.25)
                    tail = glitch_tails[idx % len(glitch_tails)]
                    chunk = full_text[:length].rstrip() or full_text[0]
                    await msg.edit(content=f"{chunk}{tail}")

                # Phase 2: Typewriter rebuild with glowing cursor
                for length in up_lens:
                    await asyncio.sleep(1.25)
                    chunk = full_text[:length].rstrip() or full_text[0]
                    await msg.edit(content=f"{chunk} ▌")

                # Phase 3: Clean lock
                await asyncio.sleep(1.25)
                await msg.edit(content=full_text)
                await asyncio.sleep(2.2)
        except asyncio.CancelledError:
            raise
        except discord.HTTPException:
            pass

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
        """AI-powered guard with heavy symboling + media ban-risk deletion."""
        text = message.content.strip()

        # 1. Scan attached image/MP4 via zero-download URL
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

        # 2. AI analysis via Groq
        verdict = await groq_chat(GUARD_MODEL, GUARD_TEXT_SYSTEM, text, max_tokens=180, temp=0.1)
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
                # Double-layer with heavy_symbolize so nothing slips past automod
                final_protected = heavy_symbolize(ai_protected, force_roast_mode=False)
                if final_protected and final_protected != text:
                    try:
                        await message.edit(content=final_protected)
                        return False, final_protected
                    except discord.HTTPException:
                        return False, text

        # 3. Local heavy-symbol fallback if AI timed out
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
                len_guide, max_tok = "short & lethal (6 to 11 words)", 55
            elif wc <= 18:
                len_guide, max_tok = f"medium pack ({wc} to {wc + 6} words)", 105
            else:
                len_guide, max_tok = f"heavy multi-line pack ({wc} to {wc + 12} words)", min(240, wc * 3 + 35)

            style = random.choice(ROAST_STYLES)
            recent_lines = "\n".join(f"- {r}" for r in slide["recent"][-8:]) or "none"

            user_prompt = (
                f"Target wrote: {clean_msg}\n"
                f"Vibe/Angle: {style}\n"
                f"Length: {len_guide}\n"
                f"Case: {'ALL CAPS' if is_caps else 'all lowercase'}\n"
                f"BANNED (do NOT repeat any words/openers from these recent roasts):\n{recent_lines}"
            )

            await asyncio.sleep(random.uniform(0.45, 1.0))

            async with message.channel.typing():
                # Primary: 70B for raw human variety; Fallback: 8B
                roast = await groq_chat(
                    ROAST_MODEL, HINGLISH_PACK_SYSTEM, user_prompt, max_tokens=max_tok, temp=0.95
                )
                if not roast:
                    roast = await groq_chat(
                        GUARD_MODEL, HINGLISH_PACK_SYSTEM, user_prompt, max_tokens=max_tok, temp=0.95
                    )
                if not roast:
                    print("[AISLIDE] Both Groq models failed — check Render logs above.")
                    return

                roast = re.sub(r"^#{1,3}\s+", "", roast).strip()
                # Mandatory heavy symboling on every single roast
                roast = heavy_symbolize(roast, force_roast_mode=True, force_caps=is_caps)

                slide["recent"].append(roast)
                if len(slide["recent"]) > 12:
                    slide["recent"].pop(0)

                ping = random.choice(["@everyone ", "@here "]) if random.random() < 0.25 else ""
                final_text = f"{header_prefix}{ping}{roast}"

                await asyncio.sleep(min(3.5, max(1.1, len(roast) * random.uniform(0.032, 0.05))))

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
                self.animate_task = asyncio.create_task(self._run_cool_animation(message, final_text))
            return

        slide = self.active_slides.get(message.channel.id)
        if slide and message.author.id in slide["targets"]:
            asyncio.create_task(self._process_aislide_reply(message, slide))

    def _register_commands(self):
        @self.command()
        async def testai(ctx):
            """^testai — verifies Groq API connection live"""
            res = await groq_chat(ROAST_MODEL, "Reply in 5 words in Hinglish.", "say hi", max_tokens=25, temp=0.8)
            if res:
                await self.flash_confirm(ctx.message, "GROQ LIVE", f"70B replied: `{res}`", delay=4.0)
            else:
                await self.flash_confirm(ctx.message, "GROQ FAILED", "Check Render logs for exact HTTP error.", delay=4.0)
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
            await self.flash_confirm(ctx.message, f"SLIDED • {mode}", f"Locked on `{names}` ({len(entry['targets'])} active)")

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
            """^animate — toggles glitch-cursor animation on every message you send"""
            self.animate_enabled = True
            await self.flash_confirm(ctx.message, "ANIMATE ON", "Latest message now animates automatically.")
            if text:
                await self.stop_active_animation()
                sent = await ctx.send(text)
                self.animate_task = asyncio.create_task(self._run_cool_animation(sent, text))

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
            ch = self.get_channel(ch_id) or await self.fetch_channel(ch_id)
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
            await self.flash_confirm(ctx.message, "GUARD ON", "AI heavy-symbol protection & media shield active.")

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
                "> **^aislide @u1 @u2** — Hinglish AI packer matching CAPS, `#`, length + heavy symbols (attach PNG/MP4 to include media)\n"
                "> **^unaislide** — Stop aislide & clear media\n"
                "> **^animate** — Glitch-cursor animation on your latest message (stops previous)\n"
                "> **^unanimate** — Stop all active animations\n"
                "> **^guard** — AI heavy-symbol protector + unsafe text/media auto-delete\n"
                "> **^unguard** — Turn off guard\n"
                "> **^vc `<channel_id>`** — 24/7 zero-bandwidth VC lock\n"
                "> **^unvc** — Disconnect from VC\n"
                "> **^purge `<amount>`** — Delete your last messages/images in this server, DM, or GC"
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
