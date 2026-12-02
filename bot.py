import discord
import os
import asyncio
import time
import math
import random
import yt_dlp
import logging
import re
from dotenv import load_dotenv
from discord import Activity, ActivityType, Status
from yt_dlp.utils import sanitize_filename

logging.basicConfig(level=logging.ERROR)
logger = logging.getLogger("discord_bot")
logger.setLevel(logging.ERROR)

URL_RE = re.compile(r'^(https?://|www\.)', re.I)

# Configuration constants
INACTIVITY_TIMEOUT = 60  # seconds before disconnecting an inactive bot
MAX_AUDIO_DURATION_SECONDS = 10 * 60
PLAYLIST_ENTRY_LIMIT = 30
PLAYLIST_PREVIEW_LIMIT = 30
SEARCH_RESULT_LIMIT = 50
QUEUE_ITEM_KEY_SOURCE = "source"
QUEUE_ITEM_KEY_TITLE = "title"


def _get_stream_url(info):
    if not info:
        return None
    if isinstance(info, str):
        return info
    url = info.get("url")
    if url:
        return url
    formats = info.get("formats") or []
    for format_info in formats:
        if isinstance(format_info, dict) and format_info.get("url"):
            return format_info["url"]
    return info.get("webpage_url")


def _extract_metadata_from_entry(entry):
    if not isinstance(entry, dict):
        return None

    return {
        "title": entry.get("title") or "Unknown title",
        "description": entry.get("description") or "",
        "uploader": entry.get("uploader") or "Unknown",
        "duration": entry.get("duration") or 0,
        "views": entry.get("view_count") or "",
        "thumbnail": entry.get("thumbnail"),
        "url": _get_stream_url(entry),
    }


def _create_queue_item(metadata):
    return {
        QUEUE_ITEM_KEY_SOURCE: metadata["url"],
        QUEUE_ITEM_KEY_TITLE: sanitize_filename(metadata["title"]),
        "description": metadata.get("description", ""),
        "uploader": metadata.get("uploader", "Unknown"),
        "duration": metadata.get("duration"),
        "views": metadata.get("views", ""),
        "thumbnail": metadata.get("thumbnail"),
    }


def _get_playlist_entry_count(info):
    reported_count = info.get("playlist_count")
    if (
        not isinstance(reported_count, (int, float))
        or isinstance(reported_count, bool)
        or (isinstance(reported_count, float) and not math.isfinite(reported_count))
        or reported_count < 0
    ):
        reported_count = 0

    entries = info.get("entries") or []
    try:
        extracted_count = len(entries)
    except TypeError:
        extracted_count = 0
    return max(int(reported_count), extracted_count)


def _format_duration(seconds):
    if (
        not isinstance(seconds, (int, float))
        or isinstance(seconds, bool)
        or (isinstance(seconds, float) and not math.isfinite(seconds))
        or seconds < 0
    ):
        return "Unknown"
    total_seconds = math.ceil(seconds)
    minutes = total_seconds // 60
    remaining_seconds = total_seconds % 60
    return f"{minutes}:{remaining_seconds:02d}"


def _audio_duration_error(duration):
    if (
        not isinstance(duration, (int, float))
        or isinstance(duration, bool)
        or (isinstance(duration, float) and not math.isfinite(duration))
        or duration <= 0
    ):
        return "The track duration is unavailable; only tracks up to 10:00 are allowed."
    if duration > MAX_AUDIO_DURATION_SECONDS:
        return (
            f"The track is {_format_duration(duration)} long; "
            "the maximum allowed duration is 10:00."
        )
    return None


def _prepare_playlist_entries(entries):
    entries = list(entries or [])
    if len(entries) > PLAYLIST_ENTRY_LIMIT:
        return {
            "items": [],
            "preview": [],
            "failed_count": 0,
            "processed_count": 0,
            "remaining_count": len(entries),
            "hidden_count": 0,
            "entry_count": len(entries),
            "limit_exceeded": True,
        }

    queue_items = []
    preview_lines = []
    failed_count = 0
    processed_count = 0

    for index, entry in enumerate(entries, start=1):
        if len(queue_items) >= PLAYLIST_ENTRY_LIMIT:
            break
        processed_count = index

        error = None
        try:
            metadata = _extract_metadata_from_entry(entry)
        except Exception as exc:
            logger.exception("Failed to prepare playlist item %d.", index)
            metadata = None
            error = str(exc)

        if isinstance(entry, dict):
            error = error or entry.get("error")
        duration_error = (
            _audio_duration_error(metadata.get("duration"))
            if metadata
            else None
        )

        title = (
            metadata.get("title")
            if metadata
            else entry.get("title") if isinstance(entry, dict) else f"Video #{index}"
        )
        title = discord.utils.escape_markdown(str(title))[:60]

        if metadata and metadata.get("url") and not error and not duration_error:
            queue_items.append(_create_queue_item(metadata))
            status_line = f"✅ **{index}. {title}** — queued"
        else:
            failed_count += 1
            reason = error or duration_error or (
                "Audio URL not found" if metadata else "Metadata unavailable"
            )
            reason = re.sub(r"https?://\S+", "[link]", str(reason).splitlines()[0])
            status_line = (
                f"❌ **{index}. {title}** — "
                f"{discord.utils.escape_markdown(reason[:120])}"
            )

        if len(preview_lines) < PLAYLIST_PREVIEW_LIMIT:
            preview_lines.append(status_line)

    return {
        "items": queue_items,
        "preview": preview_lines,
        "failed_count": failed_count,
        "processed_count": processed_count,
        "remaining_count": len(entries) - processed_count,
        "hidden_count": processed_count - len(preview_lines),
        "entry_count": len(entries),
        "limit_exceeded": False,
    }


def _remove_failed_item_from_queue(state, item):
    if state.get("now_playing") is item:
        state["now_playing"] = None
    state["queue"][:] = [
        queued_item for queued_item in state["queue"] if queued_item is not item
    ]


def _get_next_queue_item(state):
    if state.get("mode") == "one":
        return state.get("now_playing") or next(
            iter(state.get("queue") or []), None
        )
    available_queue = _get_available_queue_items(state)
    return available_queue[0] if available_queue else None


def _get_available_queue_items(state):
    queue = state.get("queue") or []
    current = state.get("now_playing")
    if state.get("mode") == "all" and current is not None:
        return [item for item in queue if item is not current]
    return list(queue)


def _promote_queue_item(queue, position):
    if position < 1 or position > len(queue):
        return None
    item = queue.pop(position - 1)
    queue.insert(0, item)
    return item


def _promote_last_queue_item(state):
    available_queue = _get_available_queue_items(state)
    if not available_queue:
        return None

    item = available_queue[-1]
    queue = state["queue"]
    position = max(
        index + 1
        for index, queued_item in enumerate(queue)
        if queued_item is item
    )
    promoted_item = _promote_queue_item(queue, position)
    if state.get("mode") == "one":
        state["now_playing"] = None
    return promoted_item


def _delete_queue_item(queue, position):
    if position < 1 or position > len(queue):
        return None
    return queue.pop(position - 1)


def _append_queue_items(queue, items):
    items = list(items)
    if not items:
        return None
    start_position = len(queue) + 1
    queue.extend(items)
    return start_position


def _shuffle_queue(queue):
    if len(queue) <= 2:
        return False
    random.shuffle(queue)
    return True


async def _connect_voice_channel(channel, current_vc=None):
    voice_client = getattr(channel.guild, "voice_client", None) or current_vc
    if voice_client and voice_client.is_connected():
        return voice_client

    if voice_client:
        try:
            await voice_client.disconnect(force=True)
        except Exception:
            logger.exception(
                "Failed to disconnect stale voice client; clearing it before reconnect"
            )
            voice_client.cleanup()

    return await channel.connect()


def run_bot():
    load_dotenv()
    TOKEN = os.getenv('lalin')
    if not TOKEN:
        logger.error("Environment variable 'lalin' (TOKEN) not found.")
        return

    intents = discord.Intents.all()
    intents.message_content = True
    client = discord.Client(intents=intents)
    activity_watchdog_task = None

    @client.event
    async def on_ready():
        nonlocal activity_watchdog_task
        await client.change_presence(
            status=Status.online,
            activity=Activity(type=ActivityType.listening, name="|help")
        )
        logger.info(f'Logged in as {client.user}')
        if activity_watchdog_task is None or activity_watchdog_task.done():
            activity_watchdog_task = client.loop.create_task(activity_watchdog())

    # per-guild state
    states = {}  # guild_id -> {"queue": [], "lock": asyncio.Lock(), "mode": "none", "now_playing": None, "vc": None}

    # yt-dlp options optimized for streaming (no extract/encode)
    yt_dl_options = {
        "format": "bestaudio[ext=webm]/bestaudio[ext=m4a]/bestaudio/best",
        "default_search": "auto",
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": True,
        "outtmpl": "%(title)s.%(ext)s",
        "prefer_ffmpeg": True,
        "noplaylist": False,
    }
    ytdl = yt_dlp.YoutubeDL(yt_dl_options)
    playlist_probe_ytdl = yt_dlp.YoutubeDL(
        {
            **yt_dl_options,
            "extract_flat": "in_playlist",
            "lazy_playlist": True,
            "playlistend": PLAYLIST_ENTRY_LIMIT + 1,
        }
    )
    playlist_details_ytdl = yt_dlp.YoutubeDL(
        {
            **yt_dl_options,
            "playlistend": PLAYLIST_ENTRY_LIMIT,
        }
    )

    ffmpeg_options = {
        'before_options': '-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5',
        'options': '-vn -filter:a "volume=0.25,crystalizer=i=0.3:c=0,alimiter=limit=0.9:attack=5:release=200:level=disabled"'
    }

    def _ensure_state(guild_id):
        s = states.get(guild_id)
        if not s:
            s = {
                "queue": [],
                "lock": asyncio.Lock(),
                "mode": "none",
                "now_playing": None,
                "pending_play_count": 0,
                "vc": None,
                "channel_id": None,
                "notify_channel_id": None,
                "inactive_since": None,
                "should_reconnect": False,
            }
            states[guild_id] = s
        return s

    def _create_player(stream_url):
        return discord.FFmpegOpusAudio(stream_url, **ffmpeg_options)

    async def _notify_channel(guild_id, content):
        state = states.get(guild_id)
        if not state:
            return
        channel_id = state.get("notify_channel_id")
        if not channel_id:
            return
        channel = client.get_channel(channel_id)
        if channel:
            try:
                await channel.send(content)
            except Exception:
                logger.exception("Failed to send notification message")

    async def _send_command_embed(channel, title, description, color):
        embed = discord.Embed(title=title, description=description, color=color)
        await channel.send(embed=embed)

    async def _send_no_queued_tracks(channel):
        await _send_command_embed(
            channel,
            "📭 No queued tracks",
            "There is no queued track to play next.",
            discord.Color.orange(),
        )

    async def _send_duration_limit_error(channel, title, error):
        safe_title = discord.utils.escape_markdown(str(title or "Unknown track"))[:180]
        await _send_command_embed(
            channel,
            "❌ Track rejected",
            f"**{safe_title}** was not queued. {error}",
            discord.Color.red(),
        )

    async def _send_playlist_limit_error(channel, entry_count):
        await _send_command_embed(
            channel,
            "❌ Playlist limit exceeded",
            (
                f"This playlist has at least {entry_count} tracks. "
                f"The maximum is {PLAYLIST_ENTRY_LIMIT}; no tracks were added."
            ),
            discord.Color.red(),
        )

    async def _send_playlist_preview(channel, title, result):
        preview_lines = result["preview"]
        page_size = 10
        pages = [
            preview_lines[index:index + page_size]
            for index in range(0, len(preview_lines), page_size)
        ] or [["ℹ️ No playlist items could be checked."]]
        page_count = len(pages)
        safe_title = discord.utils.escape_markdown(str(title or "Playlist"))[:180]

        for page_number, page in enumerate(pages, start=1):
            embed = discord.Embed(
                title=f"📋 Playlist preview: {safe_title}",
                description="\n".join(page),
                color=discord.Color.blurple(),
            )
            embed.add_field(
                name="Summary",
                value=(
                    f"✅ Queued: **{len(result['items'])}**\n"
                    f"❌ Skipped: **{result['failed_count']}**"
                ),
                inline=False,
            )

            notes = []
            if result["remaining_count"]:
                notes.append(
                    f"{result['remaining_count']} item(s) were not processed because "
                    f"of the {PLAYLIST_ENTRY_LIMIT}-track limit."
                )
            if result["hidden_count"]:
                notes.append(
                    f"{result['hidden_count']} additional status(es) are not shown."
                )
            if notes:
                embed.add_field(
                    name="Notes",
                    value="\n".join(notes),
                    inline=False,
                )
            if page_count > 1:
                embed.set_footer(text=f"Halaman {page_number}/{page_count}")
            await channel.send(embed=embed)

    async def activity_watchdog():
        try:
            while True:
                for guild_id, s in list(states.items()):
                    vc = s.get("vc")
                    channel = getattr(vc, "channel", None) if vc else None
                    if not channel and s.get("channel_id"):
                        channel = client.get_channel(s.get("channel_id"))

                    # If voice client is disconnected but we should reconnect, try it.
                    if s.get("should_reconnect") and s.get("channel_id") and (not vc or not getattr(vc, "is_connected", lambda: False)()):
                        if channel:
                            try:
                                logger.info(f"Attempting to reconnect voice for guild {guild_id} to channel {channel.id}")
                                new_vc = await _connect_voice_channel(channel, vc)
                                s["vc"] = new_vc
                                vc = new_vc
                                if (s.get("now_playing") or s.get("queue")) and not vc.is_playing():
                                    client.loop.call_soon_threadsafe(play_next_song, guild_id)
                                await _notify_channel(guild_id, "✅ The bot reconnected after losing its internet connection.")
                            except Exception:
                                logger.exception("Reconnect to voice channel failed; will retry shortly")
                                continue

                    non_bot_members = []
                    if channel:
                        non_bot_members = [m for m in channel.members if not m.bot]

                    has_listeners = bool(non_bot_members)

                    if has_listeners:
                        s["inactive_since"] = None
                        continue

                    # No users in voice channel; start idle timer
                    if s.get("inactive_since") is None:
                        s["inactive_since"] = time.time()
                        continue

                    elapsed = time.time() - s.get("inactive_since", 0)
                    if elapsed >= INACTIVITY_TIMEOUT:
                        if vc:
                            try:
                                await vc.disconnect()
                            except Exception:
                                logger.exception("Error disconnecting inactive voice client")
                        logger.debug(f"Disconnected voice in guild {guild_id} due to {INACTIVITY_TIMEOUT}s no-users timeout")
                        await _notify_channel(guild_id, f"⏹️ Bot automatically disconnected due to no users in voice channel for {INACTIVITY_TIMEOUT} seconds.")
                        s["vc"] = None
                        s["channel_id"] = None
                        s["notify_channel_id"] = None
                        s["queue"] = []
                        s["now_playing"] = None
                        s["mode"] = "none"
                        s["inactive_since"] = None
                        s["should_reconnect"] = False
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            return
        except Exception:
            logger.exception("Error in activity_watchdog")

    def _is_url(text):
        return bool(URL_RE.match(text))

    def _create_metadata_embed(title, description, uploader, duration, views, thumbnail, is_playlist=False):
        """Create a discord embed for video/playlist metadata."""
        prefix = "Playlist Preview" if is_playlist else ""
        embed = discord.Embed(
            title=f"{prefix} 「** {title} **」".strip(),
            description=(description[:2048] if description else ""),
            color=discord.Color.blue()
        )
        embed.add_field(name="Channel", value=uploader or "Unknown", inline=True)
        embed.add_field(name="Duration", value=_format_duration(duration), inline=True)
        embed.add_field(name="Views", value=str(views or ""), inline=True)
        if thumbnail:
            embed.set_thumbnail(url=thumbnail)
        return embed

    def _is_url(text):
        return bool(URL_RE.match(text))

    async def _extract_info_safe(query, downloader=None):
        loop = asyncio.get_event_loop()
        downloader = downloader or ytdl
        try:
            data = await loop.run_in_executor(
                None,
                lambda: downloader.extract_info(query, download=False),
            )
            return data
        except yt_dlp.utils.DownloadError as de:
            logger.error(f"yt-dlp download error: {de}")
            return {"error": str(de)}
        except Exception as e:
            logger.exception("Unexpected error extracting info")
            return {"error": str(e)}

    async def _extract_info_for_play(state, query, downloader=None):
        state["pending_play_count"] += 1
        try:
            return await _extract_info_safe(query, downloader)
        finally:
            state["pending_play_count"] -= 1

    def play_next_song(guild_id):
        item = None
        try:
            s = states.get(guild_id)
            if not s:
                logger.info(f"No state for guild {guild_id}")
                return

            q = s["queue"]
            mode = s.get("mode", "none")
            vc = s.get("vc")

            if not q and mode != "one":
                # Keep the voice connection open for a short idle timeout instead of disconnecting immediately.
                s["now_playing"] = None
                logger.info(f"Queue empty for guild {guild_id}. Waiting for inactivity timeout before disconnect.")
                return

            if not vc or not getattr(vc, "is_connected", lambda: False)():
                logger.info(f"No voice client for guild {guild_id}. Clearing queue.")
                s["queue"] = []
                s["now_playing"] = None
                return

            if vc.is_playing():
                logger.debug("Voice client is already playing.")
                return

            if mode == "one" and s.get("now_playing"):
                item = s["now_playing"]
            else:
                if not q:
                    s["now_playing"] = None
                    if mode == "all" and q == []:
                        logger.info(f"Queue empty for guild {guild_id} with loop all.")
                        return
                    return
                item = q.pop(0)
                if mode == "all":
                    q.append(item)

            s["now_playing"] = item
            stream_url = item.get(QUEUE_ITEM_KEY_SOURCE)
            if not stream_url:
                _skip_failed_item(guild_id, item, "audio source URL is missing")
                return

            player = _create_player(stream_url)

            def _after(err):
                if err:
                    _skip_failed_item(guild_id, item, err)
                    return
                try:
                    client.loop.call_soon_threadsafe(play_next_song, guild_id)
                except Exception as e:
                    logger.exception(f"Error scheduling next song: {e}")

            vc.play(player, after=_after)
            logger.info(f"Playing: {item.get(QUEUE_ITEM_KEY_TITLE,'Unknown')} in guild {guild_id}")
        except Exception as exc:
            logger.exception("Error in play_next_song")
            if item is not None:
                _skip_failed_item(guild_id, item, exc)

    def _skip_failed_item(guild_id, item, error):
        def advance_after_failure():
            current_state = states.get(guild_id)
            if not current_state:
                return

            _remove_failed_item_from_queue(current_state, item)

            title = discord.utils.escape_markdown(
                item.get(QUEUE_ITEM_KEY_TITLE, "Unknown track")
            )
            logger.warning(
                "Skipping failed playlist item '%s' in guild %s: %s",
                title,
                guild_id,
                error,
            )
            client.loop.create_task(
                _notify_channel(
                    guild_id,
                    f"⚠️ **{title}** could not be played and was skipped. The queue will continue.",
                )
            )
            play_next_song(guild_id)

        try:
            client.loop.call_soon_threadsafe(advance_after_failure)
        except Exception:
            logger.exception("Failed to schedule failed-item handling")

    @client.event
    async def on_message(message):
        if message.author.bot:
            return

        content = message.content.strip()
        if not content:
            return

        # HELP
        if content.startswith("|help"):
            try:
                embed = discord.Embed(
                    title="🎧 Lalin Control Panel",
                    description=(
                        "Choose a command below to control music playback. "
                        "Tracks are limited to 10:00; playlists may contain up to 30 tracks."
                    ),
                    color=discord.Color.blurple(),
                )
                embed.add_field(
                    name="🎵 Playback",
                    value=(
                        "`|play <title/URL>` — play or queue a track\n"
                        "`|skip` — skip the current track\n"
                        "`|back` — play the last queued track next\n"
                        "`|shuffle` — shuffle the upcoming tracks (3+)\n"
                        "`|pause` — pause playback\n"
                        "`|resume` — resume playback\n"
                        "`|stop` — stop playback and clear the queue"
                    ),
                    inline=False,
                )
                embed.add_field(
                    name="📚 Queue & loop",
                    value=(
                        "`|queue` — view the current track and queue\n"
                        "`|playlist <number>` — play a queued track next\n"
                        "`|delete <number>` — remove a queued track\n"
                        "`|now` — view the current track status\n"
                        "`|loop none|one|all` — set the repeat mode"
                    ),
                    inline=False,
                )
                embed.set_footer(text="Send commands in a server text channel.")
                await message.channel.send(embed=embed)
            except Exception:
                logger.exception("Error on help")
            return

        # PLAY
        if content == "|play" or content.startswith("|play "):

            if not message.author.voice or not message.author.voice.channel:
                await message.channel.send("You must be connected to a voice channel to use |play.")
                return

            guild_id = message.guild.id
            state = _ensure_state(guild_id)

            try:
                async with state["lock"]:
                    vc = state.get("vc")
                    if not vc or not getattr(vc, "is_connected", lambda: False)():
                        if not state["queue"] and not state.get("now_playing"):
                            state["mode"] = "none"
                        vc = await _connect_voice_channel(
                            message.author.voice.channel,
                            message.guild.voice_client or vc,
                        )
                    state["vc"] = vc
                    voice_channel = getattr(vc, "channel", None)
                    state["channel_id"] = (
                        voice_channel.id
                        if voice_channel
                        else message.author.voice.channel.id
                    )
                    state["notify_channel_id"] = message.channel.id
                    state["should_reconnect"] = True
                    state["inactive_since"] = None
            except Exception:
                logger.exception("Voice connect error")
                vc = state.get("vc")
                if not vc or not getattr(vc, "is_connected", lambda: False)():
                    vc = message.guild.voice_client
                if vc and getattr(vc, "is_connected", lambda: False)():
                    state["vc"] = vc
                    state["channel_id"] = vc.channel.id
                    state["notify_channel_id"] = message.channel.id
                    state["should_reconnect"] = True
                    state["inactive_since"] = None
                else:
                    await message.channel.send("Failed to connect to voice channel.")
                    return

            parts = content.split(maxsplit=1)
            if len(parts) < 2:
                await message.channel.send("Usage: |play <url or search term>")
                return
            query = parts[1].strip()
            
            if not query:
                await message.channel.send("Please provide a URL or search term.")
                return

            data = await _extract_info_for_play(
                state,
                query,
                playlist_probe_ytdl if _is_url(query) else ytdl,
            )
            if not data:
                await message.channel.send("Failed to retrieve information for that query.")
                return
            if isinstance(data, dict) and data.get("error"):
                await message.channel.send(f"Error fetching info: {data.get('error')}")
                return

            entries = data.get("entries") if isinstance(data, dict) else None
            added_count = 0
            queue_start_position = None

            # If input is URL, prefer top-level metadata from data
            if _is_url(query):
                is_playlist = isinstance(data, dict) and (
                    entries is not None or data.get("_type") == "playlist"
                )
                if isinstance(data, dict) and data.get("title") and not is_playlist:
                    meta = _extract_metadata_from_entry(data)
                    if meta and meta["url"]:
                        duration_error = _audio_duration_error(meta["duration"])
                        if duration_error:
                            await _send_duration_limit_error(
                                message.channel, meta["title"], duration_error
                            )
                            return
                        async with state["lock"]:
                            queue_start_position = _append_queue_items(
                                state["queue"], [_create_queue_item(meta)]
                            )
                            added_count = 1

                        embed = _create_metadata_embed(
                            meta["title"], meta["description"], meta["uploader"],
                            meta["duration"], meta["views"], meta["thumbnail"]
                        )
                        await message.channel.send(embed=embed)
                    else:
                        await message.channel.send(
                            "Could not extract an audio URL from the provided link."
                        )
                        return
                elif is_playlist:
                    probe_count = _get_playlist_entry_count(data)
                    if probe_count > PLAYLIST_ENTRY_LIMIT:
                        await _send_playlist_limit_error(
                            message.channel, probe_count
                        )
                        return

                    detailed_data = await _extract_info_for_play(
                        state, query, playlist_details_ytdl
                    )
                    if (
                        not isinstance(detailed_data, dict)
                        or detailed_data.get("error")
                        or detailed_data.get("entries") is None
                    ):
                        error = (
                            detailed_data.get("error")
                            if isinstance(detailed_data, dict)
                            else "Playlist details were not returned."
                        )
                        await _send_command_embed(
                            message.channel,
                            "❌ Could not inspect playlist",
                            str(error),
                            discord.Color.red(),
                        )
                        return

                    detailed_count = _get_playlist_entry_count(detailed_data)
                    if detailed_count > PLAYLIST_ENTRY_LIMIT:
                        await _send_playlist_limit_error(
                            message.channel, detailed_count
                        )
                        return

                    playlist_result = _prepare_playlist_entries(
                        detailed_data["entries"]
                    )
                    if playlist_result["limit_exceeded"]:
                        await _send_playlist_limit_error(
                            message.channel, playlist_result["entry_count"]
                        )
                        return
                    async with state["lock"]:
                        queue_start_position = _append_queue_items(
                            state["queue"], playlist_result["items"]
                        )
                    added_count = len(playlist_result["items"])
                    await _send_playlist_preview(
                        message.channel,
                        detailed_data.get("title") or data.get("title"),
                        playlist_result,
                    )

            # If input is search term, show metadata for first result and add entries
            else:
                if entries:
                    search_items = []
                    duration_rejections = []
                    for entry in list(entries)[:SEARCH_RESULT_LIMIT]:
                        meta = _extract_metadata_from_entry(entry)
                        if not meta or not meta["url"]:
                            continue
                        duration_error = _audio_duration_error(meta["duration"])
                        if duration_error:
                            duration_rejections.append((meta["title"], duration_error))
                        else:
                            search_items.append(meta)

                    if search_items:
                        first_valid = search_items[0]
                        embed = _create_metadata_embed(
                            first_valid["title"], first_valid["description"], first_valid["uploader"],
                            first_valid["duration"], first_valid["views"], first_valid["thumbnail"]
                        )
                        async with state["lock"]:
                            queue_start_position = _append_queue_items(
                                state["queue"],
                                (
                                    _create_queue_item(meta)
                                    for meta in search_items
                                ),
                            )
                        added_count = len(search_items)
                        await message.channel.send(embed=embed)

                        if duration_rejections:
                            rejected_title, rejection_reason = duration_rejections[0]
                            await _send_command_embed(
                                message.channel,
                                "⚠️ Search results skipped",
                                (
                                    f"{len(duration_rejections)} result(s) were rejected "
                                    "because they exceeded or did not have a verifiable "
                                    "10:00 duration limit.\n"
                                    f"Example: **{discord.utils.escape_markdown(rejected_title)}** — "
                                    f"{rejection_reason}"
                                ),
                                discord.Color.orange(),
                            )
                    elif duration_rejections:
                        rejected_title, rejection_reason = duration_rejections[0]
                        await _send_command_embed(
                            message.channel,
                            "❌ No playable search results",
                            (
                                f"{len(duration_rejections)} result(s) were rejected by "
                                "the 10:00 duration limit.\n"
                                f"**{discord.utils.escape_markdown(rejected_title)}** — "
                                f"{rejection_reason}"
                            ),
                            discord.Color.red(),
                        )
                        return
                    else:
                        # fallback single item
                        meta = _extract_metadata_from_entry(data)
                        if meta and meta["url"]:
                            duration_error = _audio_duration_error(meta["duration"])
                            if duration_error:
                                await _send_duration_limit_error(
                                    message.channel, meta["title"], duration_error
                                )
                                return
                            async with state["lock"]:
                                queue_start_position = _append_queue_items(
                                    state["queue"], [_create_queue_item(meta)]
                                )
                                added_count = 1
                        else:
                            await message.channel.send("Could not extract audio URL from the provided link.")
                            return
                else:
                    # single item result from search
                    meta = _extract_metadata_from_entry(data)
                    if not meta or not meta["url"]:
                        await message.channel.send("Could not extract audio URL from the search result.")
                        return
                    duration_error = _audio_duration_error(meta["duration"])
                    if duration_error:
                        await _send_duration_limit_error(
                            message.channel, meta["title"], duration_error
                        )
                        return
                    async with state["lock"]:
                        queue_start_position = _append_queue_items(
                            state["queue"], [_create_queue_item(meta)]
                        )
                        added_count = 1

            # ensure default mode
            state["mode"] = state.get("mode", "none")

            # start playback if idle
            vc = state.get("vc")
            if vc and not vc.is_playing():
                client.loop.call_soon_threadsafe(play_next_song, guild_id)

            if added_count and queue_start_position is not None:
                last_position = queue_start_position + added_count - 1
                if added_count == 1:
                    position_text = f"position #{queue_start_position}"
                    track_text = "track"
                else:
                    position_text = (
                        f"positions #{queue_start_position}-#{last_position}"
                    )
                    track_text = "tracks"
                await message.channel.send(
                    f"Added {added_count} {track_text} to the queue at {position_text}."
                )
            else:
                await message.channel.send(
                    "No playable tracks were added to the queue."
                )

        # SKIP
        elif content.startswith("|skip"):
            try:
                gid = message.guild.id
                state = states.get(gid)
                vc = state.get("vc") if state else None
                if not vc or not (vc.is_playing() or vc.is_paused()):
                    await _send_command_embed(
                        message.channel,
                        "⏭️ Nothing to skip",
                        "No track is currently playing.",
                        discord.Color.orange(),
                    )
                    return

                item = state.get("now_playing") or {}
                title = discord.utils.escape_markdown(
                    item.get(QUEUE_ITEM_KEY_TITLE, "Current track")
                )
                async with state["lock"]:
                    has_queued_tracks = bool(_get_available_queue_items(state))
                    next_item = (
                        _get_next_queue_item(state)
                        if has_queued_tracks
                        else None
                    )
                    if next_item and state.get("mode") == "all":
                        next_position = next(
                            index + 1
                            for index, queued_item in enumerate(state["queue"])
                            if queued_item is next_item
                        )
                        _promote_queue_item(state["queue"], next_position)
                if not has_queued_tracks or next_item is None:
                    await _send_no_queued_tracks(message.channel)
                    return

                vc.stop()
                client.loop.call_soon_threadsafe(play_next_song, gid)
                next_title = next_item.get(
                    QUEUE_ITEM_KEY_TITLE, "Unknown track"
                )
                embed = _create_metadata_embed(
                    next_title,
                    next_item.get("description", ""),
                    next_item.get("uploader", "Unknown"),
                    next_item.get("duration"),
                    next_item.get("views", ""),
                    next_item.get("thumbnail"),
                )
                await message.channel.send(
                    content=f"⏭️ Skipped **{title}**. Up next:",
                    embed=embed,
                )
            except Exception:
                logger.exception("Error on skip")
                await _send_command_embed(
                    message.channel,
                    "❌ Could not skip track",
                    "An error occurred while skipping the track.",
                    discord.Color.red(),
                )

        # PLAY THE LAST QUEUED ITEM NEXT
        elif content == "|back":
            try:
                gid = message.guild.id
                state = states.get(gid)
                vc = state.get("vc") if state else None
                if not vc or not (vc.is_playing() or vc.is_paused()):
                    await _send_command_embed(
                        message.channel,
                        "⏮️ Nothing is playing",
                        "No track is currently playing.",
                        discord.Color.orange(),
                    )
                    return

                async with state["lock"]:
                    next_item = _promote_last_queue_item(state)
                if next_item is None:
                    await _send_no_queued_tracks(message.channel)
                    return

                vc.stop()
                client.loop.call_soon_threadsafe(play_next_song, gid)

                embed = _create_metadata_embed(
                    next_item.get(QUEUE_ITEM_KEY_TITLE, "Unknown track"),
                    next_item.get("description", ""),
                    next_item.get("uploader", "Unknown"),
                    next_item.get("duration"),
                    next_item.get("views", ""),
                    next_item.get("thumbnail"),
                )
                await message.channel.send(
                    content="⏮️ Playing the last queued track next:",
                    embed=embed,
                )
            except Exception:
                logger.exception("Error on back")
                await _send_command_embed(
                    message.channel,
                    "❌ Could not play the last queued track",
                    "An error occurred while changing the playback order.",
                    discord.Color.red(),
                )

        # SHUFFLE THE UPCOMING QUEUE
        elif content == "|shuffle":
            try:
                gid = message.guild.id
                state = states.get(gid)
                if not state:
                    await _send_command_embed(
                        message.channel,
                        "🔀 Not enough queued tracks",
                        "Add at least 3 upcoming tracks before shuffling.",
                        discord.Color.orange(),
                    )
                    return

                async with state["lock"]:
                    queue_count = len(state["queue"])
                    shuffled = _shuffle_queue(state["queue"])
                if not shuffled:
                    await _send_command_embed(
                        message.channel,
                        "🔀 Not enough queued tracks",
                        "Add at least 3 upcoming tracks before shuffling.",
                        discord.Color.orange(),
                    )
                    return

                await _send_command_embed(
                    message.channel,
                    "🔀 Queue shuffled",
                    f"Shuffled {queue_count} upcoming tracks.",
                    discord.Color.blurple(),
                )
            except Exception:
                logger.exception("Error on shuffle")
                await _send_command_embed(
                    message.channel,
                    "❌ Could not shuffle queue",
                    "An error occurred while shuffling the queue.",
                    discord.Color.red(),
                )

        # PLAY A QUEUED ITEM
        elif content == "|playlist" or content.startswith("|playlist "):
            try:
                parts = content.split()
                if len(parts) != 2:
                    await _send_command_embed(
                        message.channel,
                        "ℹ️ Select a queued track",
                        "Use `|playlist <number>` with a number shown by `|queue`.",
                        discord.Color.blurple(),
                    )
                    return

                try:
                    position = int(parts[1])
                except ValueError:
                    position = 0

                gid = message.guild.id
                state = states.get(gid)
                if not state or not state["queue"]:
                    await _send_command_embed(
                        message.channel,
                        "📭 Queue is empty",
                        "Add tracks with `|play <title or URL>` first.",
                        discord.Color.orange(),
                    )
                    return

                vc = state.get("vc")
                if not vc or not getattr(vc, "is_connected", lambda: False)():
                    await _send_command_embed(
                        message.channel,
                        "🔇 Bot is not connected",
                        "Use `|play` from a voice channel before selecting a queued track.",
                        discord.Color.orange(),
                    )
                    return

                async with state["lock"]:
                    selected_item = _promote_queue_item(state["queue"], position)
                    queue_length = len(state["queue"])
                    if selected_item:
                        state["now_playing"] = None

                if not selected_item:
                    await _send_command_embed(
                        message.channel,
                        "❌ Invalid queue position",
                        (
                            f"Choose a number from 1 to {queue_length} using "
                            "`|playlist <number>`."
                        ),
                        discord.Color.orange(),
                    )
                    return

                if vc.is_playing() or vc.is_paused():
                    vc.stop()
                client.loop.call_soon_threadsafe(play_next_song, gid)

                embed = _create_metadata_embed(
                    selected_item.get(QUEUE_ITEM_KEY_TITLE, "Unknown track"),
                    selected_item.get("description", ""),
                    selected_item.get("uploader", "Unknown"),
                    selected_item.get("duration"),
                    selected_item.get("views", ""),
                    selected_item.get("thumbnail"),
                )
                await message.channel.send(
                    content=f"🔢 Selected queue item #{position}. Starting now:",
                    embed=embed,
                )
            except Exception:
                logger.exception("Error selecting a queued track")
                await _send_command_embed(
                    message.channel,
                    "❌ Could not select queued track",
                    "An error occurred while selecting the queue item.",
                    discord.Color.red(),
                )

        # DELETE A QUEUED ITEM
        elif content == "|delete" or content.startswith("|delete "):
            try:
                parts = content.split()
                if len(parts) != 2:
                    await _send_command_embed(
                        message.channel,
                        "🗑️ Select a queued track",
                        "Use `|delete <number>` with a number shown by `|queue`.",
                        discord.Color.blurple(),
                    )
                    return

                try:
                    position = int(parts[1])
                except ValueError:
                    position = 0

                state = states.get(message.guild.id)
                if not state:
                    await _send_command_embed(
                        message.channel,
                        "📭 Queue is empty",
                        "There are no queued tracks to remove.",
                        discord.Color.orange(),
                    )
                    return

                async with state["lock"]:
                    queue_length = len(state["queue"])
                    removed_item = _delete_queue_item(
                        state["queue"], position
                    )

                if queue_length == 0:
                    await _send_command_embed(
                        message.channel,
                        "📭 Queue is empty",
                        "There are no queued tracks to remove.",
                        discord.Color.orange(),
                    )
                    return
                if removed_item is None:
                    await _send_command_embed(
                        message.channel,
                        "❌ Invalid queue position",
                        f"Choose a number from 1 to {queue_length} using `|queue`.",
                        discord.Color.orange(),
                    )
                    return

                title = discord.utils.escape_markdown(
                    removed_item.get(QUEUE_ITEM_KEY_TITLE, "Unknown track")
                )
                await _send_command_embed(
                    message.channel,
                    "🗑️ Track removed",
                    f"Removed **{title}** from the queue at position #{position}.",
                    discord.Color.green(),
                )
            except Exception:
                logger.exception("Error deleting a queued track")
                await _send_command_embed(
                    message.channel,
                    "❌ Could not delete queued track",
                    "An error occurred while removing the queued track.",
                    discord.Color.red(),
                )

        # PAUSE
        elif content.startswith("|pause"):
            try:
                gid = message.guild.id
                state = states.get(gid)
                vc = state.get("vc") if state else None
                if vc and vc.is_playing():
                    item = state.get("now_playing") or {}
                    title = discord.utils.escape_markdown(
                        item.get(QUEUE_ITEM_KEY_TITLE, "Current track")
                    )
                    vc.pause()
                    await _send_command_embed(
                        message.channel,
                        "⏸️ Playback paused",
                        f"**{title}** is paused. Use `|resume` to continue.",
                        discord.Color.orange(),
                    )
                else:
                    await _send_command_embed(
                        message.channel,
                        "⏸️ Nothing to pause",
                        "No track is currently playing.",
                        discord.Color.orange(),
                    )
            except Exception:
                logger.exception("Error on pause")
                await _send_command_embed(
                    message.channel,
                    "❌ Could not pause track",
                    "An error occurred while pausing playback.",
                    discord.Color.red(),
                )

        # RESUME
        elif content.startswith("|resume"):
            try:
                gid = message.guild.id
                state = states.get(gid)
                vc = state.get("vc") if state else None
                if vc and vc.is_paused():
                    item = state.get("now_playing") or {}
                    title = discord.utils.escape_markdown(
                        item.get(QUEUE_ITEM_KEY_TITLE, "Current track")
                    )
                    vc.resume()
                    await _send_command_embed(
                        message.channel,
                        "▶️ Playback resumed",
                        f"**{title}** is playing again.",
                        discord.Color.green(),
                    )
                else:
                    await _send_command_embed(
                        message.channel,
                        "▶️ No paused playback",
                        "Use `|pause` while a track is playing.",
                        discord.Color.orange(),
                    )
            except Exception:
                logger.exception("Error on resume")
                await _send_command_embed(
                    message.channel,
                    "❌ Could not resume playback",
                    "An error occurred while resuming playback.",
                    discord.Color.red(),
                )

        # STOP
        elif content.startswith("|stop"):
            try:
                gid = message.guild.id
                state = states.get(gid)
                if not state:
                    await _send_command_embed(
                        message.channel,
                        "⏹️ Nothing is playing",
                        "There is no active music session to stop.",
                        discord.Color.orange(),
                    )
                    return

                vc = state.get("vc")
                if not vc and not state["queue"] and not state.get("now_playing"):
                    await _send_command_embed(
                        message.channel,
                        "⏹️ Playback is already stopped",
                        "There is no active track or queue.",
                        discord.Color.orange(),
                    )
                    return

                async with state["lock"]:
                    state["queue"] = []
                    state["now_playing"] = None
                    state["mode"] = "none"
                    state["inactive_since"] = None
                    if vc and getattr(vc, "is_connected", lambda: False)():
                        vc.stop()

                await _send_command_embed(
                    message.channel,
                    "⏹️ Playback stopped",
                    "The current track and queue have been cleared.",
                    discord.Color.red(),
                )
            except Exception:
                logger.exception("Error on stop")
                await _send_command_embed(
                    message.channel,
                    "❌ Could not stop playback",
                    "An error occurred while stopping the bot.",
                    discord.Color.red(),
                )

        # LOOP
        elif content.startswith("|loop"):
            try:
                parts = content.split(maxsplit=1)
                mode = "none"
                if len(parts) > 1:
                    arg = parts[1].strip().lower()
                    if arg in ("none", "one", "all"):
                        mode = arg
                    else:
                        await _send_command_embed(
                            message.channel,
                            "🔁 Unknown loop mode",
                            "Choose one of: `none`, `one`, or `all`.",
                            discord.Color.orange(),
                        )
                        return
                gid = message.guild.id
                state = _ensure_state(gid)
                state["mode"] = mode
                loop_messages = {
                    "none": (
                        "➡️ Loop disabled",
                        "The queue will not repeat.",
                    ),
                    "one": (
                        "🔂 Track loop enabled",
                        "The current track will repeat.",
                    ),
                    "all": (
                        "🔁 Queue loop enabled",
                        "The queue will repeat after the last track.",
                    ),
                }
                title, description = loop_messages[mode]
                await _send_command_embed(
                    message.channel,
                    title,
                    description,
                    discord.Color.blurple(),
                )
            except Exception:
                logger.exception("Error on loop command")
                await _send_command_embed(
                    message.channel,
                    "❌ Could not change loop mode",
                    "An error occurred while updating the loop setting.",
                    discord.Color.red(),
                )

        # QUEUE
        elif content.startswith("|queue"):
            try:
                gid = message.guild.id
                state = states.get(gid)
                q = state["queue"] if state else []
                current = state.get("now_playing") if state else None
                if not q and not current:
                    await _send_command_embed(
                        message.channel,
                        "📭 Queue is empty",
                        "Add a track with `|play <title or URL>`.",
                        discord.Color.orange(),
                    )
                    return

                lines = []
                if current:
                    current_title = discord.utils.escape_markdown(
                        current.get(QUEUE_ITEM_KEY_TITLE, "Unknown track")
                    )
                    lines.extend(["▶️ **Now playing**", current_title])
                if q:
                    lines.append("\n📌 **Next Song**")
                    lines.extend(
                        f"`{index}.` "
                        f"{discord.utils.escape_markdown(item.get(QUEUE_ITEM_KEY_TITLE, 'Unknown track'))}"
                        for index, item in enumerate(q[:10], start=1)
                    )
                    if len(q) > 10:
                        lines.append(f"…and {len(q) - 10} more track(s).")
                elif current:
                    lines.append("\n✨ No upcoming tracks.")

                embed = discord.Embed(
                    title="📜 Music queue",
                    description="\n".join(lines),
                    color=discord.Color.green(),
                )
                embed.set_footer(
                    text=f"{len(q)} track(s) queued · Loop mode: {state.get('mode', 'none')}"
                )
                await message.channel.send(embed=embed)
            except Exception:
                logger.exception("Error on queue")
                await _send_command_embed(
                    message.channel,
                    "❌ Could not load queue",
                    "An error occurred while reading the queue.",
                    discord.Color.red(),
                )

        # NOW
        elif content.startswith("|now"):
            try:
                gid = message.guild.id
                state = states.get(gid)
                item = state.get("now_playing") if state else None
                heading = "🎶 Now playing"
                status = None
                if not item:
                    queue = state.get("queue", []) if state else []
                    if queue:
                        item = queue[0]
                        heading = "🎵 Up next"
                        status = "⏳ Waiting to start"
                    elif state and state.get("pending_play_count", 0):
                        await _send_command_embed(
                            message.channel,
                            "⏳ Preparing track",
                            "The requested track is still being inspected.",
                            discord.Color.blurple(),
                        )
                        return
                if not item:
                    await _send_command_embed(
                        message.channel,
                        "🎵 Nothing is playing",
                        "Use `|play <title or URL>` to get started.",
                        discord.Color.orange(),
                    )
                    return

                vc = state.get("vc")
                if status is None:
                    status = "⏸️ Paused" if vc and vc.is_paused() else "▶️ Playing"
                title = discord.utils.escape_markdown(
                    item.get(QUEUE_ITEM_KEY_TITLE, "Unknown track")
                )
                embed = discord.Embed(
                    title=heading,
                    description=f"**{title}**",
                    color=discord.Color.purple(),
                )
                embed.add_field(name="Status", value=status, inline=True)
                embed.add_field(
                    name="Queue",
                    value=f"{len(state['queue'])} track(s) queued",
                    inline=True,
                )
                embed.add_field(
                    name="Loop",
                    value=state.get("mode", "none"),
                    inline=True,
                )
                await message.channel.send(embed=embed)
            except Exception:
                logger.exception("Error on now")
                await _send_command_embed(
                    message.channel,
                    "❌ Could not load track status",
                    "An error occurred while reading playback status.",
                    discord.Color.red(),
                )

    client.run(TOKEN)

if __name__ == "__main__":
    run_bot()
