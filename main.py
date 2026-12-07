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

# --- PROMPTS ---
HINGLISH_PACK_PROMPT = (
    "You are a ruthless Indian Discord chat packer roasting someone in raw Delhi/Mumbai Hinglish. "
    "Rules:\n"
    "1. Always lowercase, 6 to 16 words max, completely natural human street Hinglish "
    "(e.g. abe, bsdk-style energy, chup kar, nikal, aukaat, rona band kar, teri shakal, bhai tu rehne de, clown).\n"
    "2. Sound 100% real and unhinged, NEVER like an AI, NEVER polite, NEVER use quotes or hashtags.\n"
    "3. Every reply must feel completely fresh and directly mock what they just said.\n"
    "4. Lightly disguise harsh words with subtle symbols or numbers (like b$dk, ch*tiya, g@nd, l0du, f*ck) "
    "so Discord automod does not flag the message."
)

TEXT_GUARD_PROMPT = (
    "You are an ultra-fast Discord account ban-risk filter. "
    "Only mark UNSAFE if the message has extreme ban-risk content (csam, doxxing, terrorism, "
    "severe self-harm encouragement, or unmasked hard slurs that trigger instant Discord termination). "
    "Normal swearing or disguised symbols are SAFE. Reply ONLY: SAFE or UNSAFE."
)

MEDIA_GUARD_PROMPT = (
    "You are a strict Discord account ban-risk scanner. Check both the attached image/frame and text. "
    "Only reply UNSAFE if it contains explicit nudity/NSFW, extreme gore, self-harm, illegal content, "
    "or instant-ban violations. Otherwise reply SAFE. Output ONLY one word: SAFE or UNSAFE."
)

# Fast local check so normal safe messages don't waste API calls or time
FAST_RISKY_PATTERN = re.compile(
    r"(kys|kill\s*your\s*self|doxx|ssn|credit\s*card|bomb\s*threat|n[i1!|]gg[e3a@]|f[a@4]gg[o0]t|r[a@4]pe|cp\b)",
    re.IGNORECASE,
)


# --- SYMBOL OBFUSCATION HELPER (BYPASSES BASIC AUTOMOD) ---
def apply_subtle_bypass(text: str) -> str:
    """Adds light, natural symbol swaps + invisible zero-width breaks on harsh words."""
    swaps = {
        "fuck": "f\u200buck",
        "bitch": "b\u200b1tch",
        "shit": "sh\u200b1t",
        "ass": "a\u200b$$",
        "chutiya": "ch\u200but1ya",
        "bsdk": "b\u200b$dk",
        "mc": "m\u200bc",
        "bc": "b\u200bc",
        "gaand": "g\u200ba@nd",
        "lodu": "l\u200b0du",
        "madarchod": "m\u200badarch0d",
        "behenchod": "b\u200behench0d",
    }
    def repl(match):
        word = match.group(0)
        return swaps.get(word.lower(), word)
    pattern = re.compile(r"\b(" + "|".join(swaps.keys()) + r")\b", re.IGNORECASE)
    return pattern.sub(repl, text)


# --- GROQ API HELPERS ---
async def groq_text(system: str, user: str, max_tokens: int = 55, temp: float = 0.95) -> str | None:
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
            timeout=aiohttp.ClientTimeout(total=8),
        ) as resp:
            if resp.status == 200:
                data = await resp.json()
                return data["choices"][0]["message"]["content"].strip()
    except Exception:
        return None
    return None


async def groq_vision_unsafe(image_url: str, caption_text: str = "") -> bool:
    """Zero-bandwidth scan: sends Discord CDN URL directly to Groq without downloading on Render."""
    if not GROQ_API_KEY or not http_session:
        return False
    prompt = MEDIA_GUARD_PROMPT
    if caption_text:
        prompt += f"\nAccompanying text: {caption_text}"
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
            help_command=None,              # Replaced with clean custom ^help
            chunk_guilds_at_startup=False,  # Saves ~80% Gateway bandwidth
            max_messages=40,                # Prevents RAM growth / OOM
        )
        # {channel_id: {"targets": set(user_ids), "media": str | None, "recent": list[str]}}
        self.active_slides: dict[int, dict] = {}
        self.reply_cooldowns: dict[tuple[int, int], float] = {}
        self.vc_target: tuple[int | None, int] | None = None
        self.guard_enabled: bool = False
        self._register_commands()

    async def flash_confirm(self, msg: discord.Message, text: str, delay: float = 1.8):
        try:
            await msg.edit(content=f"-# ↪ Forwarded\n> {text}")
            await asyncio.sleep(delay)
            await msg.delete()
        except discord.HTTPException:
            pass

    async def join_vc_raw(self, guild_id: int | None, channel_id: int | None):
        """Raw Gateway Opcode 4: 24/7 VC connection with ~0 KB/s bandwidth and 0 PyNaCl RAM."""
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
        now = time.time()
        for k in [k for k, ts in self.reply_cooldowns.items() if now - ts > 120]:
            self.reply_cooldowns.pop(k, None)

    async def on_message(self, message: discord.Message):
        # --- YOUR OWN MESSAGES ---
        if message.author.id == self.user.id:
            if message.content.startswith("^"):
                await self.process_commands(message)
                return

            # Fast auto-safety guard (^guard / ^unguard)
            if self.guard_enabled:
                text = message.content.strip()
                # 1. If image/MP4 attached, scan image + text together via zero-download URL
                if message.attachments:
                    for att in message.attachments:
                        scan_url = get_scan_url(att)
                        if scan_url and await groq_vision_unsafe(scan_url, text):
                            try:
                                await message.delete()
                            except discord.HTTPException:
                                pass
                            return
                # 2. Fast text-only check: regex pre-filter first (0ms), AI only if suspicious
                elif text and FAST_RISKY_PATTERN.search(text):
                    verdict = await groq_text(TEXT_GUARD_PROMPT, text, max_tokens=5, temp=0.0)
                    if verdict and "UNSAFE" in verdict.upper():
                        try:
                            await message.delete()
                        except discord.HTTPException:
                            pass
            return

        # --- ^aislide AUTO-PACKER ---
        slide = self.active_slides.get(message.channel.id)
        if not slide or message.author.id not in slide["targets"]:
            return

        key = (message.channel.id, message.author.id)
        now = time.time()
        if now - self.reply_cooldowns.get(key, 0) < 4.5:
            return
        self.reply_cooldowns[key] = now

        their_msg = message.content.strip() or "[sent a meme/image]"
        recent_str = " | ".join(slide["recent"][-3:]) if slide["recent"] else "none"

        # Small human reaction pause before typing starts
        await asyncio.sleep(random.uniform(0.7, 1.6))

        async with message.channel.typing():
            roast = await groq_text(
                HINGLISH_PACK_PROMPT,
                f"Target said: {their_msg}\nAvoid repeating these recent lines: {recent_str}",
                max_tokens=55,
                temp=0.98,
            )
            if not roast:
                roast = random.choice([
                    "abe chup kar tera dimaag ghutno mein hai kya 💀",
                    "bhai tu rehne de tere se nahi hoga airball fr",
                    "itna rona band kar aukaat dekh apni pehle 😭",
                ])

            roast = apply_subtle_bypass(roast)
            slide["recent"].append(roast)
            if len(slide["recent"]) > 6:
                slide["recent"].pop(0)

            # ~25% chance to drop @everyone or @here for extra chaos
            ping_prefix = ""
            if random.random() < 0.25:
                ping_prefix = random.choice(["@everyone ", "@here "])

            final_text = f"{ping_prefix}{roast}"

            # Realistic typing duration
            await asyncio.sleep(min(3.8, max(1.4, len(roast) * random.uniform(0.045, 0.065))))

        file_to_send = None
        media_path = slide.get("media")
        if media_path and os.path.exists(media_path):
            file_to_send = discord.File(media_path)

        try:
            await message.reply(content=final_text, file=file_to_send, mention_author=False)
        except discord.HTTPException:
            pass

    def _register_commands(self):
        @self.command()
        async def aislide(ctx):
            """^aislide @u1 @u2 (attach optional PNG/MP4 to send with every roast)"""
            targets = {u.id for u in ctx.message.mentions if u.id != self.user.id}
            if not targets:
                return await self.flash_confirm(ctx.message, "**ERROR** • mention at least one `@user`")

            # Grab attached PNG/MP4 from the command itself or a replied message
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
            if att:
                # Cap cached file at 8 MB to protect Render disk & bandwidth
                if att.size <= 8 * 1024 * 1024:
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
            mode = "MEDIA + ROAST" if entry["media"] else "ROAST"
            await self.flash_confirm(
                ctx.message, f"**SLIDED ({mode})** • `{names}` ({len(entry['targets'])} locked)"
            )

        @self.command()
        async def unaislide(ctx):
            """^unaislide — stops both text and media aislide in this channel"""
            removed = self.active_slides.pop(ctx.channel.id, None)
            if removed and removed.get("media") and os.path.exists(removed["media"]):
                try:
                    os.remove(removed["media"])
                except OSError:
                    pass
            await self.flash_confirm(ctx.message, "**UNSLIDED** • stopped and cleared")

        @self.command()
        async def animate(ctx, *, text: str):
            """^animate <message> — confirms, deletes both, then animates word-by-word"""
            confirm = await ctx.send("-# ↪ Forwarded\n> **ANIMATING** • starting...")
            await asyncio.sleep(1.0)
            try:
                await ctx.message.delete()
                await confirm.delete()
            except discord.HTTPException:
                pass

            words = text.split()
            if not words:
                return

            msg = await ctx.send(words[0])
            current = words[0]
            # Animate word-by-word with safe 1.25s spacing to avoid 429 flags
            for word in words[1:12]:
                await asyncio.sleep(1.25)
                current = f"{current} {word}"
                try:
                    await msg.edit(content=current)
                except discord.HTTPException:
                    break

            # If message had more than 12 words, finish cleanly in one final edit
            if len(words) > 12:
                await asyncio.sleep(1.25)
                try:
                    await msg.edit(content=text)
                except discord.HTTPException:
                    pass

        @self.command()
        async def vc(ctx, raw_channel: str):
            """^vc <channel_id> — stays in VC 24/7 with zero bandwidth"""
            digits = re.sub(r"\D", "", raw_channel)
            if not digits:
                return await self.flash_confirm(ctx.message, "**ERROR** • pass a valid VC ID")

            ch_id = int(digits)
            ch = self.get_channel(ch_id)
            if ch is None:
                try:
                    ch = await self.fetch_channel(ch_id)
                except discord.HTTPException:
                    return await self.flash_confirm(ctx.message, "**ERROR** • VC not found")

            guild_id = ch.guild.id if hasattr(ch, "guild") and ch.guild else None
            self.vc_target = (guild_id, ch_id)
            await self.join_vc_raw(guild_id, ch_id)
            await self.flash_confirm(ctx.message, f"**VC LOCKED** • connected to `{ch_id}`")

        @self.command()
        async def unvc(ctx):
            """^unvc — leaves locked VC"""
            if not self.vc_target:
                return await self.flash_confirm(ctx.message, "**VC** • not connected")
            guild_id, _ = self.vc_target
            self.vc_target = None
            await self.join_vc_raw(guild_id, None)
            await self.flash_confirm(ctx.message, "**UNVC** • disconnected")

        @self.command()
        async def guard(ctx):
            """^guard — enables fast AI text + image safety auto-delete"""
            self.guard_enabled = True
            await self.flash_confirm(ctx.message, "**GUARD ON** • scanning text & media")

        @self.command()
        async def unguard(ctx):
            """^unguard — disables auto-safety scanner"""
            self.guard_enabled = False
            await self.flash_confirm(ctx.message, "**GUARD OFF** • scanner stopped")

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
            """^help — clean normal-text command list (auto-deletes after 10s)"""
            panel = (
                "**Commands (`^`)**\n\n"
                "**^aislide @user1 @user2** — Hinglish AI roast packer (attach a PNG/MP4 to send it with every roast)\n"
                "**^unaislide** — Stop aislide and clear attached media in this chat\n"
                "**^animate <text>** — Confirm, clear, and animate your message word by word\n"
                "**^vc <channel_id>** — Connect to a VC 24/7 until stopped\n"
                "**^unvc** — Disconnect from the locked VC\n"
                "**^guard** — Auto-scan your text and images and delete if unsafe\n"
                "**^unguard** — Stop the safety scanner\n"
                "**^purge <amount>** — Delete your last messages and images in this server, DM, or GC\n"
                "**^help** — Show this panel"
            )
            try:
                await ctx.message.edit(content=panel)
                await asyncio.sleep(10.0)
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
