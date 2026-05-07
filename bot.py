import discord
from discord.ext import commands
import yt_dlp
import asyncio
import os
from dotenv import load_dotenv
from collections import deque

load_dotenv()
TOKEN = os.getenv("DISCORD_TOKEN")

# ─── FFmpeg & yt-dlp options ───────────────────────────────────────────────
FFMPEG_OPTIONS = {
    "before_options": "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5",
    "options": "-vn -filter:a 'volume=0.5'",
}

YTDL_OPTIONS = {
    "format": "bestaudio/best",
    "noplaylist": False,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
    "extract_flat": False,
    "postprocessors": [{
        "key": "FFmpegExtractAudio",
        "preferredcodec": "opus",
    }],
}

ytdl = yt_dlp.YoutubeDL(YTDL_OPTIONS)

# ─── Bot setup ──────────────────────────────────────────────────────────────
intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)
synced = False

# Per-guild state
queues: dict[int, deque] = {}
now_playing: dict[int, dict] = {}
loop_mode: dict[int, str] = {}  # "none" | "song" | "queue"


def get_queue(guild_id: int) -> deque:
    if guild_id not in queues:
        queues[guild_id] = deque()
    return queues[guild_id]


# ─── Audio source ───────────────────────────────────────────────────────────
class YTDLSource(discord.PCMVolumeTransformer):
    def __init__(self, source, *, data, volume=0.5):
        super().__init__(source, volume)
        self.data = data
        self.title = data.get("title", "Unknown")
        self.url = data.get("webpage_url", "")
        self.duration = data.get("duration", 0)
        self.thumbnail = data.get("thumbnail", "")
        self.uploader = data.get("uploader", "Unknown")

    @classmethod
    async def from_url(cls, url, *, loop=None, stream=True):
        loop = loop or asyncio.get_event_loop()
        data = await loop.run_in_executor(
            None, lambda: ytdl.extract_info(url, download=not stream)
        )
        if "entries" in data:
            # Playlist — return list of entries
            return data["entries"], True
        filename = data["url"] if stream else ytdl.prepare_filename(data)
        return [cls(discord.FFmpegPCMAudio(filename, **FFMPEG_OPTIONS), data=data)], False


def fmt_duration(seconds: int) -> str:
    if not seconds:
        return "?"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


# ─── Playback logic ─────────────────────────────────────────────────────────
async def play_next(ctx: commands.Context):
    guild_id = ctx.guild.id
    q = get_queue(guild_id)
    mode = loop_mode.get(guild_id, "none")

    if mode == "song" and guild_id in now_playing:
        # Re-queue the current song at the front
        q.appendleft(now_playing[guild_id]["query"])
    elif mode == "queue" and guild_id in now_playing:
        q.append(now_playing[guild_id]["query"])

    if not q:
        now_playing.pop(guild_id, None)
        await ctx.send("✅ Queue finished. Use `!play` to add more songs.")
        return

    query = q.popleft()
    await _play(ctx, query)


async def _play(ctx: commands.Context, query: str):
    guild_id = ctx.guild.id
    vc: discord.VoiceClient = ctx.voice_client

    await ctx.send(f"🔍 Searching: `{query}`...")

    try:
        entries, is_playlist = await YTDLSource.from_url(query, stream=True)
    except Exception as e:
        await ctx.send(f"❌ Error fetching audio: `{e}`")
        await play_next(ctx)
        return

    if is_playlist:
        # Add all playlist entries to queue except the first
        first = entries[0]
        for entry in entries[1:]:
            url = entry.get("url") or entry.get("webpage_url", "")
            get_queue(guild_id).appendleft(url)

        # Play the first entry directly
        try:
            sources, _ = await YTDLSource.from_url(
                first.get("url") or first.get("webpage_url", ""), stream=True
            )
            source = sources[0]
        except Exception as e:
            await ctx.send(f"❌ Error playing first playlist item: `{e}`")
            await play_next(ctx)
            return

        await ctx.send(
            f"📋 Added **{len(entries)}** songs from playlist to queue."
        )
    else:
        source = entries[0]

    now_playing[guild_id] = {"title": source.title, "query": query, "source": source}

    embed = discord.Embed(
        title="🎵 Now Playing",
        description=f"[{source.title}]({source.url})",
        color=0x1DB954,
    )
    embed.add_field(name="Duration", value=fmt_duration(source.duration), inline=True)
    embed.add_field(name="Uploader", value=source.uploader, inline=True)
    if source.thumbnail:
        embed.set_thumbnail(url=source.thumbnail)
    await ctx.send(embed=embed)

    def after_play(error):
        if error:
            print(f"[Error] Player: {error}")
        asyncio.run_coroutine_threadsafe(play_next(ctx), bot.loop)

    vc.play(source, after=after_play)


# ─── Commands ───────────────────────────────────────────────────────────────
@bot.hybrid_command(name="play", aliases=["p"])
async def play(ctx: commands.Context, *, query: str):
    """Play a YouTube song or playlist (URL or search term)."""
    if not ctx.author.voice:
        return await ctx.send("❌ Join a voice channel first.")

    vc = ctx.voice_client
    if vc is None:
        vc = await ctx.author.voice.channel.connect()
    elif vc.channel != ctx.author.voice.channel:
        await vc.move_to(ctx.author.voice.channel)

    if vc.is_playing() or vc.is_paused():
        get_queue(ctx.guild.id).append(query)
        await ctx.send(f"➕ Added to queue: `{query}`")
    else:
        await _play(ctx, query)


@bot.hybrid_command(name="pause")
async def pause(ctx: commands.Context):
    """Pause playback."""
    vc = ctx.voice_client
    if vc and vc.is_playing():
        vc.pause()
        await ctx.send("⏸️ Paused.")
    else:
        await ctx.send("Nothing is playing.")


@bot.hybrid_command(name="resume", aliases=["r"])
async def resume(ctx: commands.Context):
    """Resume playback."""
    vc = ctx.voice_client
    if vc and vc.is_paused():
        vc.resume()
        await ctx.send("▶️ Resumed.")
    else:
        await ctx.send("Nothing is paused.")


@bot.hybrid_command(name="skip", aliases=["s"])
async def skip(ctx: commands.Context):
    """Skip the current song."""
    vc = ctx.voice_client
    if vc and (vc.is_playing() or vc.is_paused()):
        vc.stop()
        await ctx.send("⏭️ Skipped.")
    else:
        await ctx.send("Nothing to skip.")


@bot.hybrid_command(name="stop")
async def stop(ctx: commands.Context):
    """Stop playback and clear the queue."""
    guild_id = ctx.guild.id
    queues.pop(guild_id, None)
    now_playing.pop(guild_id, None)
    loop_mode.pop(guild_id, None)
    vc = ctx.voice_client
    if vc:
        vc.stop()
    await ctx.send("⏹️ Stopped and queue cleared.")


@bot.hybrid_command(name="queue", aliases=["q"])
async def queue(ctx: commands.Context):
    """Show the current queue."""
    guild_id = ctx.guild.id
    q = get_queue(guild_id)
    np = now_playing.get(guild_id)
    mode = loop_mode.get(guild_id, "none")

    embed = discord.Embed(title="🎶 Queue", color=0x1DB954)
    embed.add_field(name="Loop", value=mode.capitalize(), inline=True)

    if np:
        embed.add_field(
            name="Now Playing",
            value=f"🎵 {np['title']}",
            inline=False,
        )

    if q:
        lines = [f"`{i+1}.` {item}" for i, item in enumerate(list(q)[:15])]
        if len(q) > 15:
            lines.append(f"… and {len(q) - 15} more")
        embed.add_field(name="Up Next", value="\n".join(lines), inline=False)
    else:
        embed.add_field(name="Up Next", value="Queue is empty", inline=False)

    await ctx.send(embed=embed)


@bot.hybrid_command(name="nowplaying", aliases=["np"])
async def nowplaying(ctx: commands.Context):
    """Show the currently playing song."""
    np = now_playing.get(ctx.guild.id)
    if not np:
        return await ctx.send("Nothing is playing right now.")
    source = np["source"]
    embed = discord.Embed(
        title="🎵 Now Playing",
        description=f"[{source.title}]({source.url})",
        color=0x1DB954,
    )
    embed.add_field(name="Duration", value=fmt_duration(source.duration), inline=True)
    embed.add_field(name="Uploader", value=source.uploader, inline=True)
    if source.thumbnail:
        embed.set_thumbnail(url=source.thumbnail)
    await ctx.send(embed=embed)


@bot.hybrid_command(name="volume", aliases=["vol"])
async def volume(ctx: commands.Context, vol: int):
    """Set the volume (0–100)."""
    vc = ctx.voice_client
    if not vc or not vc.is_playing():
        return await ctx.send("Nothing is playing.")
    if not 0 <= vol <= 100:
        return await ctx.send("Volume must be between 0 and 100.")
    vc.source.volume = vol / 100
    await ctx.send(f"🔊 Volume set to **{vol}%**.")


@bot.hybrid_command(name="loop")
async def loop(ctx: commands.Context, mode: str = "song"):
    """Loop: `song`, `queue`, or `off`."""
    mode = mode.lower()
    if mode not in ("song", "queue", "off"):
        return await ctx.send("Usage: `!loop song` | `!loop queue` | `!loop off`")
    loop_mode[ctx.guild.id] = "none" if mode == "off" else mode
    icons = {"song": "🔂", "queue": "🔁", "off": "➡️"}
    await ctx.send(f"{icons[mode]} Loop set to **{mode}**.")


@bot.hybrid_command(name="shuffle")
async def shuffle(ctx: commands.Context):
    """Shuffle the queue."""
    import random
    guild_id = ctx.guild.id
    q = get_queue(guild_id)
    if not q:
        return await ctx.send("Queue is empty.")
    lst = list(q)
    random.shuffle(lst)
    queues[guild_id] = deque(lst)
    await ctx.send("🔀 Queue shuffled.")


@bot.hybrid_command(name="clear")
async def clear(ctx: commands.Context):
    """Clear the queue without stopping the current song."""
    queues[ctx.guild.id] = deque()
    await ctx.send("🗑️ Queue cleared.")


@bot.hybrid_command(name="remove")
async def remove(ctx: commands.Context, index: int):
    """Remove a song from the queue by its position."""
    q = get_queue(ctx.guild.id)
    if index < 1 or index > len(q):
        return await ctx.send(f"Invalid index. Queue has {len(q)} items.")
    lst = list(q)
    removed = lst.pop(index - 1)
    queues[ctx.guild.id] = deque(lst)
    await ctx.send(f"🗑️ Removed: `{removed}`")


@bot.hybrid_command(name="leave", aliases=["dc", "disconnect"])
async def leave(ctx: commands.Context):
    """Disconnect from voice channel."""
    vc = ctx.voice_client
    if vc:
        queues.pop(ctx.guild.id, None)
        now_playing.pop(ctx.guild.id, None)
        await vc.disconnect()
        await ctx.send("👋 Disconnected.")
    else:
        await ctx.send("I'm not in a voice channel.")


@bot.hybrid_command(name="help")
async def help_cmd(ctx: commands.Context):
    """Show all commands."""
    embed = discord.Embed(
        title="🎵 Music Bot Commands",
        color=0x1DB954,
        description="Prefix: `!`",
    )
    cmds = [
        ("!play <query/URL>", "Play a song or playlist (search or YouTube URL)"),
        ("!pause", "Pause playback"),
        ("!resume", "Resume playback"),
        ("!skip", "Skip current song"),
        ("!stop", "Stop and clear queue"),
        ("!queue", "Show the queue"),
        ("!nowplaying", "Show current song"),
        ("!volume <0-100>", "Set volume"),
        ("!loop <song|queue|off>", "Toggle loop mode"),
        ("!shuffle", "Shuffle the queue"),
        ("!clear", "Clear the queue"),
        ("!remove <#>", "Remove a song from queue"),
        ("!leave", "Disconnect from voice"),
    ]
    for name, value in cmds:
        embed.add_field(name=name, value=value, inline=False)
    await ctx.send(embed=embed)


# ─── Events ─────────────────────────────────────────────────────────────────
@bot.event
async def on_ready():
    global synced
    if not synced:
        await bot.tree.sync()
        synced = True
    print(f"✅ Logged in as {bot.user} ({bot.user.id})")
    await bot.change_presence(
        activity=discord.Activity(
            type=discord.ActivityType.listening, name="!help"
        )
    )


@bot.event
async def on_command_error(ctx: commands.Context, error):
    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send(f"❌ Missing argument. Try `!help`.")
    elif isinstance(error, commands.CommandNotFound):
        pass  # silently ignore unknown commands
    else:
        await ctx.send(f"❌ `{error}`")
        raise error


# ─── Run ────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    if not TOKEN:
        raise ValueError("DISCORD_TOKEN not set in .env")
    bot.run(TOKEN)
