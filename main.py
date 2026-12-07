import asyncio
import gc
import os
import random
import re
import time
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
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
PORT = int(os.getenv("PORT", 8080))

TEXT_MODEL = "llama-3.1-8b-instant"
VISION_MODEL = "meta-llama/llama-4-scout-17b-16e-instruct"

os.makedirs("/tmp/dlx_media", exist_ok=True)
http_session: aiohttp.ClientSession | None = None

ROAST_ANGLES = [
    "mock their weak comeback and zero braincells",
    "roast their desperation for attention in chat",
    "destroy their ego and act like they are completely irrelevant",
    "laugh at how hard they are trying to sound tough",
    "call out their crying/coping energy ruthlessly",
    "treat them like a clueless kid who shouldn't be talking",
]

# --- PROMPTS ---
HINGLISH_PACK_SYSTEM = (
    "You are a ruthless Indian Discord chat packer roasting someone in raw Delhi/Mumbai Hinglish. "
    "You MUST sound 100% like a real human packing in VC/chat — NEVER robotic, NEVER polite, "
    "NEVER use quotes, bullet points, or AI phrasing.\n"
    "Rules:\n"
    "1. Directly attack what they just said so it gets on their nerves.\n"
    "2. Mix natural Indian Hinglish slang (abe, chup kar, nikal, aukaat, rona band kar, "
    "dimag ghutno mein, bhai tu rehne de, shakal dekh, b$dk, ch*tiya, l0du, g@nd, f*ck).\n"
    "3. Always disguise harsh/trigger words with symbols (*, $, @, 0, 1) so Discord automod cannot flag it.\n"
    "4. Strictly follow the requested LENGTH and CASE (ALL CAPS or lowercase) given in the user prompt.\n"
    "5. Output ONLY the roast text itself — no prefixes, no explanations."
)

GUARD_TEXT_SYSTEM = (
    "You are an ultra-fast Discord account protection engine analyzing the user's own message.\n"
    "Classify into exactly ONE of 3 outputs:\n"
    "1. If completely clean and safe -> reply ONLY: SAFE\n"
    "2. If it contains extreme instant-ban violations (doxxing, CSAM, terrorism, severe self-harm/kys, "
    "explicit real-world murder threats, or extreme hate-speech slurs) -> reply ONLY: DELETE\n"
    "3. If it contains bad words, profanity, slurs, or automod-risky Hindi/Hinglish/English words "
    "(like fuck, bitch, shit, bsdk, madarchod, behenchod, chutiya, gaand, randi, lodu, etc.) -> "
    "rewrite ONLY the risky words using subtle symbol/number tricks (like f*ck, b$dk, ch*tiya, m@darch0d, g@nd) "
    "while keeping the exact rest of the message identical, and reply ONLY in this format:\n"
    "PROTECT:<the protected message>"
)

GUARD_MEDIA_SYSTEM = (
    "You are a strict Discord account ban-risk scanner. Inspect the image/video frame and any caption. "
    "Reply UNSAFE only if it has explicit nudity/NSFW, extreme gore, self-harm, hate symbols, or "
    "instant-ban content. Otherwise reply SAFE. Output ONLY one word: SAFE or UNSAFE."
)

# Subtle anti-trigger symbol + zero-width bypass map
BYPASS_SWAPS = {
    "fuck": "f\u200b*ck",
    "fucking": "f\u200b*cking",
    "fucker": "f\u200b*cker",
    "bitch": "b\u200b1tch",
    "shit": "sh\u200b1t",
    "asshole": "a\u200b$$hole",
    "chutiya": "ch\u200b*tiya",
    "chutiye": "ch\u200b*tiye",
    "bsdk": "b\u200b$dk",
    "bhosdike": "bh\u200b0sdike",
    "madarchod": "m\u200b@darch0d",
    "behenchod": "b\u200behench0d",
    "bhenchod": "bh\u200bench0d",
    "gaand": "g\u200b@nd",
    "gand": "g\u200b@nd",
    "lodu": "l\u200b0du",
    "laude": "l\u200b@ude",
    "randi": "r\u200b@ndi",
    "mc": "m\u200bc",
    "bc": "b\u200bc",
}
BYPASS_REGEX = re.compile(r"\b(" + "|".join(BYPASS_SWAPS.keys()) + r")\b", re.IGNORECASE)


def apply_anti_trigger(text: str, force_caps: bool = False) -> str:
    """Applies subtle symbol + zero-width obfuscation while preserving casing."""
    def repl(match):
        w = match.group(0)
        swapped = BYPASS_SWAPS.get(w.lower(), w)
        return swapped.upper() if (force_caps or w.isupper()) else swapped

    out = BYPASS_REGEX.sub(repl, text)
    return out.upper() if force_caps else out


# --- GROQ API HELPERS ---
async def groq_text(system: str, user: str, max_tokens: int = 80, temp: float = 0.95) -> str | None:
    if not GROQ_API_KEY or not http_session:
        return None
    payload = {
        "model": TEXT_MODEL,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "max_tokens": max_tokens,
        "temperature": temp,
    }
    try:
        async with http_session.post(
            "https://api.groq.com/openai/v1/chat/completions",
            json=payload,
            headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
            timeout=aiohttp.ClientTimeout(total=9),
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                return data["choices"][0]["message"]["content"].strip()
    except Exception:
        return None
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
        # {channel_id: {"targets": set(user_ids), "media": str | None, "recent": list[str]}}
        self.active_slides: dict[int, dict] = {}
        # Per-channel lock ensures EVERY target message is answered in order (zero skips)
        self.slide_locks: dict[int, asyncio.Lock] = {}
        self.vc_target: tuple[int | None, int] | None = None
        self.guard_enabled: bool = False

        # Live ^animate state
        self.animate_enabled: bool = False
        self.animate_task: asyncio.Task | None = None
        self.animate_current: tuple[discord.Message, str] | None = None

        self._register_commands()

    async def flash_confirm(self, msg: discord.Message, title: str, body: str, delay: float = 2.0):
        try:
            await msg.edit(content=f"-# ↪ Forwarded\n> **{title}**\n> {body}")
            await asyncio.sleep(delay)
            await msg.delete()
        except discord.HTTPException:
            pass

    async def stop_active_animation(self):
        """Cancels current animation cleanly and restores the full original text."""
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

    async def _run_letter_animation(self, msg: discord.Message, full_text: str):
        """Loops erasing letters down and bringing them back one-by-one safely."""
        self.animate_current = (msg, full_text)
        n = len(full_text)
        if n <= 1:
            return

        # Step size keeps short text 1-char-at-a-time and long text smooth without 429 bans
        step = max(1, n // 7)
        # Build erase frames: full -> shorter -> 1 char
        down_lengths = list(range(n - step, 0, -step))
        if not down_lengths or down_lengths[-1] != 1:
            down_lengths.append(1)
        # Build rebuild frames: 1 char -> longer -> full
        up_lengths = list(range(1 + step, n, step)) + [n]

        try:
            while True:
                for length in down_lengths:
                    await asyncio.sleep(1.25)
                    frame = full_text[:length].rstrip() or full_text[0]
                    await msg.edit(content=frame)

                for length in up_lengths:
                    await asyncio.sleep(1.25)
                    frame = full_text[:length].rstrip() or full_text[0]
                    await msg.edit(content=frame)

                await asyncio.sleep(1.8)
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
        """
        Returns (was_deleted, final_text).
        - Deletes if media is unsafe OR text is extreme ban-risk.
        - Edits in-place with symbol tricks if text has bad/automod words.
        """
        text = message.content.strip()

        # 1. Check attached image/MP4 first (zero-download URL scan)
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

        # 2. AI text guard (fast ~200ms on llama-3.1-8b-instant)
        verdict = await groq_text(GUARD_TEXT_SYSTEM, text, max_tokens=160, temp=0.1)
        if verdict:
            upper = verdict.upper()
            if upper.startswith("DELETE"):
                try:
                    await message.delete()
                except discord.HTTPException:
                    pass
                return True, ""
            if upper.startswith("PROTECT:"):
                protected = verdict.split(":", 1)[1].strip()
                if protected and protected != text:
                    try:
                        await message.edit(content=protected)
                        return False, protected
                    except discord.HTTPException:
                        return False, text

        # 3. Local safety net if any known swear slipped past AI
        if BYPASS_REGEX.search(text):
            protected = apply_anti_trigger(text)
            if protected != text:
                try:
                    await message.edit(content=protected)
                    return False, protected
                except discord.HTTPException:
                    pass

        return False, text

    async def _process_aislide_reply(self, message: discord.Message, slide: dict):
        lock = self.slide_locks.setdefault(message.channel.id, asyncio.Lock())
        async with lock:
            # Verify aislide wasn't turned off while waiting in queue
            if message.channel.id not in self.active_slides:
                return

            raw = message.content.strip()
            # 1. Detect Discord header (#, ##, ###)
            hdr_match = re.match(r"^(#{1,3})\s+(.*)$", raw, re.DOTALL)
            header_prefix = ""
            clean_msg = raw
            if hdr_match:
                header_prefix = f"{hdr_match.group(1)} "
                clean_msg = hdr_match.group(2).strip()

            if not clean_msg:
                clean_msg = "[sent an image/meme]"

            # 2. Detect ALL CAPS style
            alpha_chars = [c for c in clean_msg if c.isalpha()]
            is_caps = len(alpha_chars) >= 3 and (
                sum(1 for c in alpha_chars if c.isupper()) / len(alpha_chars)
            ) >= 0.65

            # 3. Mirror message length dynamically
            wc = len(clean_msg.split())
            if wc <= 5:
                len_guide = "very short and punchy (5 to 10 words)"
                max_tok = 45
            elif wc <= 18:
                len_guide = f"medium length (around {wc} to {wc + 5} words)"
                max_tok = 90
            else:
                len_guide = f"long, heavy multi-sentence pack (around {wc} to {wc + 12} words)"
                max_tok = min(220, wc * 3 + 30)

            case_guide = "WRITE ENTIRELY IN ALL CAPS" if is_caps else "write in all lowercase"
            angle = random.choice(ROAST_ANGLES)
            recent_lines = " | ".join(slide["recent"][-5:]) if slide["recent"] else "none"

            user_prompt = (
                f"Target wrote: {clean_msg}\n"
                f"Required length: {len_guide}\n"
                f"Required case: {case_guide}\n"
                f"Roast angle: {angle}\n"
                f"Do NOT repeat any phrase or structure from: {recent_lines}"
            )

            await asyncio.sleep(random.uniform(0.5, 1.1))

            async with message.channel.typing():
                roast = await groq_text(HINGLISH_PACK_SYSTEM, user_prompt, max_tokens=max_tok, temp=0.98)
                if not roast:
                    roast = random.choice([
                        "abe chup kar tera dimaag ghutno mein hai kya 💀",
                        "bhai tu rehne de tere se nahi hoga airball fr",
                        "itna rona band kar aukaat dekh apni pehle 😭",
                    ])

                # Strip accidental leading # from AI so we don't double-apply
                roast = re.sub(r"^#{1,3}\s+", "", roast).strip()
                roast = apply_anti_trigger(roast, force_caps=is_caps)

                slide["recent"].append(roast)
                if len(slide["recent"]) > 10:
                    slide["recent"].pop(0)

                # ~25% chance to drop lowercase @everyone or @here (must be lowercase to ping!)
                ping = random.choice(["@everyone ", "@here "]) if random.random() < 0.25 else ""
                final_text = f"{header_prefix}{ping}{roast}"

                # Realistic typing time scaled to message size
                await asyncio.sleep(min(3.6, max(1.2, len(roast) * random.uniform(0.035, 0.055))))

            file_to_send = None
            media_path = slide.get("media")
            if media_path and os.path.exists(media_path):
                file_to_send = discord.File(media_path)

            try:
                await message.reply(content=final_text, file=file_to_send, mention_author=False)
            except discord.HTTPException:
                pass

    async def on_message(self, message: discord.Message):
        # --- YOUR OWN MESSAGES ---
        if message.author.id == self.user.id:
            if message.content.startswith("^"):
                await self.process_commands(message)
                return

            final_text = message.content

            # Run ^guard first if enabled
            if self.guard_enabled:
                deleted, final_text = await self._handle_guard(message)
                if deleted:
                    return

            # Run live ^animate on your latest message (stops previous animation)
            if self.animate_enabled and final_text.strip():
                await self.stop_active_animation()
                self.animate_task = asyncio.create_task(
                    self._run_letter_animation(message, final_text)
                )
            return

        # --- TARGETED USERS (^aislide — ZERO SKIPS) ---
        slide = self.active_slides.get(message.channel.id)
        if slide and message.author.id in slide["targets"]:
            asyncio.create_task(self._process_aislide_reply(message, slide))

    def _register_commands(self):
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
            """^unaislide — stops text & media aislide in this channel"""
            removed = self.active_slides.pop(ctx.channel.id, None)
            if removed and removed.get("media") and os.path.exists(removed["media"]):
                try:
                    os.remove(removed["media"])
                except OSError:
                    pass
            await self.flash_confirm(ctx.message, "UNSLIDED", "Target lock and media cleared.")

        @self.command()
        async def animate(ctx, *, text: str = None):
            """^animate (toggles live animation for every message you send) OR ^animate <text>"""
            self.animate_enabled = True
            await self.flash_confirm(
                ctx.message, "ANIMATE ON", "Your latest message will now animate automatically."
            )
            if text:
                await self.stop_active_animation()
                sent = await ctx.send(text)
                self.animate_task = asyncio.create_task(self._run_letter_animation(sent, text))

        @self.command()
        async def unanimate(ctx):
            """^unanimate — stops all active animations and restores text"""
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
            """^guard — auto-protects bad words with symbols & deletes severe/unsafe text or media"""
            self.guard_enabled = True
            await self.flash_confirm(
                ctx.message, "GUARD ON", "Auto-protecting bad words & blocking unsafe media."
            )

        @self.command()
        async def unguard(ctx):
            """^unguard — stops AI safety guard"""
            self.guard_enabled = False
            await self.flash_confirm(ctx.message, "GUARD OFF", "Account safety guard stopped.")

        @self.command()
        async def purge(ctx, amount: int = 10):
            """^purge <amount> — deletes your last <amount> messages/images in any Server, DM, or GC"""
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
            """^help — clean forwarded-style command panel"""
            panel = (
                "-# ↪ Forwarded\n"
                "> **DELUXE PANEL (`^`)**\n"
                "> \n"
                "> **^aislide @u1 @u2** — Hinglish roast packer matching CAPS, `#`, and length (attach PNG/MP4 to include media)\n"
                "> **^unaislide** — Stop aislide and clear media in this chat\n"
                "> **^animate** — Auto-animate every message you send (latest message stops previous)\n"
                "> **^unanimate** — Stop all active animations\n"
                "> **^guard** — Auto-mask bad words with symbols & delete severe ban-risk text/media\n"
                "> **^unguard** — Turn off safety guard\n"
                "> **^vc `<channel_id>`** — Stay connected to a VC 24/7\n"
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
