import discord
from discord import app_commands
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
    "options": "-vn",
}

YTDL_OPTIONS = {
    "format": "bestaudio/best",
    "noplaylist": False,
    "quiet": True,
    "no_warnings": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
    "extract_flat": False,
    "postprocessors": [
        {
            "key": "FFmpegExtractAudio",
            "preferredcodec": "opus",
        }
    ],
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
auto_disconnect_tasks: dict[int, asyncio.Task] = {}
last_text_channel: dict[int, int] = {}
AUTO_DISCONNECT_SECONDS = 10 * 60


def get_queue(guild_id: int) -> deque:
    if guild_id not in queues:
        queues[guild_id] = deque()
    return queues[guild_id]


def make_queue_item(
    query: str, requester_id: int | None, requester_name: str | None
) -> dict:
    return {
        "query": query,
        "requester_id": requester_id,
        "requester_name": requester_name or "Unknown",
    }


def requester_label(item: dict) -> str:
    return item.get("requester_name") or "Unknown"


def requester_mention(item: dict) -> str:
    requester_id = item.get("requester_id")
    if requester_id:
        return f"<@{requester_id}>"
    return requester_label(item)


def format_progress_bar(elapsed: int, duration: int, length: int = 20) -> str:
    if not duration:
        return f"[{'-' * length}] {fmt_duration(elapsed)} / ?"
    ratio = min(max(elapsed / duration, 0), 1)
    filled = int(ratio * length)
    bar = "#" * filled + "-" * (length - filled)
    return f"[{bar}] {fmt_duration(elapsed)} / {fmt_duration(duration)}"


def compute_elapsed(np: dict, now: float) -> int:
    elapsed = np.get("elapsed", 0.0)
    if np.get("paused_at") is None:
        elapsed += now - np.get("started_at", now)
    return max(0, int(elapsed))


def cancel_auto_disconnect(guild_id: int) -> None:
    task = auto_disconnect_tasks.pop(guild_id, None)
    if task and not task.done():
        task.cancel()


def schedule_auto_disconnect(guild_id: int) -> None:
    cancel_auto_disconnect(guild_id)
    auto_disconnect_tasks[guild_id] = asyncio.create_task(
        _auto_disconnect_after(guild_id)
    )


async def _auto_disconnect_after(guild_id: int) -> None:
    try:
        await asyncio.sleep(AUTO_DISCONNECT_SECONDS)
        guild = bot.get_guild(guild_id)
        if not guild:
            return
        vc = guild.voice_client
        if not vc:
            return
        if vc.is_playing() or vc.is_paused() or get_queue(guild_id):
            return
        now_playing.pop(guild_id, None)
        loop_mode.pop(guild_id, None)
        await vc.disconnect()
        channel_id = last_text_channel.get(guild_id)
        channel = bot.get_channel(channel_id) if channel_id else None
        if channel:
            await channel.send("👋 Disconnected due to 10 minutes of inactivity.")
    except asyncio.CancelledError:
        return


# ─── Audio source ───────────────────────────────────────────────────────────
class YTDLSource(discord.PCMVolumeTransformer):
    def __init__(self, source, *, data, volume=1.0):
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
        return [
            cls(discord.FFmpegPCMAudio(filename, **FFMPEG_OPTIONS), data=data)
        ], False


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
        current = now_playing[guild_id]
        q.appendleft(
            make_queue_item(
                current["query"],
                current.get("requester_id"),
                current.get("requester_name"),
            )
        )
    elif mode == "queue" and guild_id in now_playing:
        current = now_playing[guild_id]
        q.append(
            make_queue_item(
                current["query"],
                current.get("requester_id"),
                current.get("requester_name"),
            )
        )

    if not q:
        now_playing.pop(guild_id, None)
        await ctx.send("✅ Queue finished. Use `!play` to add more songs.")
        schedule_auto_disconnect(guild_id)
        return

    item = q.popleft()
    await _play(
        ctx,
        item.get("query", ""),
        requester_id=item.get("requester_id"),
        requester_name=item.get("requester_name"),
    )


async def _play(
    ctx: commands.Context,
    query: str,
    requester_id: int | None = None,
    requester_name: str | None = None,
):
    guild_id = ctx.guild.id
    vc: discord.VoiceClient = ctx.voice_client
    cancel_auto_disconnect(guild_id)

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
            get_queue(guild_id).appendleft(
                make_queue_item(url, requester_id, requester_name)
            )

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

        await ctx.send(f"📋 Added **{len(entries)}** songs from playlist to queue.")
    else:
        source = entries[0]

    now_playing[guild_id] = {
        "title": source.title,
        "query": query,
        "source": source,
        "requester_id": requester_id,
        "requester_name": requester_name or "Unknown",
        "started_at": asyncio.get_running_loop().time(),
        "paused_at": None,
        "elapsed": 0.0,
    }

    embed = discord.Embed(
        title="🎵 Now Playing",
        description=f"[{source.title}]({source.url})",
        color=0x1DB954,
    )
    embed.add_field(name="Duration", value=fmt_duration(source.duration), inline=True)
    embed.add_field(name="Uploader", value=source.uploader, inline=True)
    embed.add_field(
        name="Requested by",
        value=requester_mention(now_playing[guild_id]),
        inline=True,
    )
    embed.add_field(
        name="Progress",
        value=format_progress_bar(0, source.duration),
        inline=False,
    )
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

    cancel_auto_disconnect(ctx.guild.id)

    vc = ctx.voice_client
    if vc is None:
        vc = await ctx.author.voice.channel.connect()
    elif vc.channel != ctx.author.voice.channel:
        await vc.move_to(ctx.author.voice.channel)

    if vc.is_playing() or vc.is_paused():
        get_queue(ctx.guild.id).append(
            make_queue_item(query, ctx.author.id, ctx.author.display_name)
        )
        await ctx.send(f"➕ Added to queue: `{query}`")
    else:
        await _play(
            ctx,
            query,
            requester_id=ctx.author.id,
            requester_name=ctx.author.display_name,
        )


@play.autocomplete("query")
async def play_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    if not current or current.startswith("http://") or current.startswith("https://"):
        return []
    if len(current) < 2:
        return []
    try:
        data = await asyncio.get_running_loop().run_in_executor(
            None, lambda: ytdl.extract_info(f"ytsearch5:{current}", download=False)
        )
    except Exception:
        return []
    entries = data.get("entries", [])
    choices: list[app_commands.Choice[str]] = []
    for entry in entries:
        title = entry.get("title") or "Result"
        url = entry.get("webpage_url") or entry.get("url") or ""
        if url and len(url) > 100:
            video_id = entry.get("id")
            if video_id:
                url = f"https://www.youtube.com/watch?v={video_id}"
        if not url:
            continue
        choices.append(app_commands.Choice(name=title[:100], value=url[:100]))
    return choices[:5]


@bot.hybrid_command(name="pause")
async def pause(ctx: commands.Context):
    """Pause playback."""
    vc = ctx.voice_client
    if vc and vc.is_playing():
        np = now_playing.get(ctx.guild.id)
        if np and np.get("paused_at") is None:
            now = asyncio.get_running_loop().time()
            np["elapsed"] = np.get("elapsed", 0.0) + (now - np.get("started_at", now))
            np["paused_at"] = now
        vc.pause()
        await ctx.send("⏸️ Paused.")
    else:
        await ctx.send("Nothing is playing.")


@bot.hybrid_command(name="resume", aliases=["r"])
async def resume(ctx: commands.Context):
    """Resume playback."""
    vc = ctx.voice_client
    if vc and vc.is_paused():
        np = now_playing.get(ctx.guild.id)
        if np and np.get("paused_at") is not None:
            np["started_at"] = asyncio.get_running_loop().time()
            np["paused_at"] = None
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
    cancel_auto_disconnect(guild_id)
    vc = ctx.voice_client
    if vc:
        vc.stop()
        schedule_auto_disconnect(guild_id)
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
        lines = [
            f"`{i + 1}.` {item.get('query', 'Unknown')} (by {requester_label(item)})"
            for i, item in enumerate(list(q)[:15])
        ]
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
    elapsed = compute_elapsed(np, asyncio.get_running_loop().time())
    embed = discord.Embed(
        title="🎵 Now Playing",
        description=f"[{source.title}]({source.url})",
        color=0x1DB954,
    )
    embed.add_field(name="Duration", value=fmt_duration(source.duration), inline=True)
    embed.add_field(name="Uploader", value=source.uploader, inline=True)
    embed.add_field(name="Requested by", value=requester_mention(np), inline=True)
    embed.add_field(
        name="Progress",
        value=format_progress_bar(elapsed, source.duration),
        inline=False,
    )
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
    await ctx.send(
        f"🗑️ Removed: `{removed.get('query', 'Unknown')}` (by {requester_label(removed)})"
    )


@bot.hybrid_command(name="leave", aliases=["dc", "disconnect"])
async def leave(ctx: commands.Context):
    """Disconnect from voice channel."""
    vc = ctx.voice_client
    if vc:
        queues.pop(ctx.guild.id, None)
        now_playing.pop(ctx.guild.id, None)
        cancel_auto_disconnect(ctx.guild.id)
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
        activity=discord.Activity(type=discord.ActivityType.listening, name="!help")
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


@bot.before_invoke
async def remember_channel(ctx: commands.Context) -> None:
    if ctx.guild and ctx.channel:
        last_text_channel[ctx.guild.id] = ctx.channel.id


# ─── Run ────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    if not TOKEN:
        raise ValueError("DISCORD_TOKEN not set in .env")
    bot.run(TOKEN)
