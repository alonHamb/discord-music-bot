"""A small Discord music bot: slash commands, per-server queues, playback via yt-dlp + FFmpeg.

Plays YouTube and SoundCloud directly; Spotify and Apple Music songs are read from their links (streaming_links.py)
and matched to the best YouTube upload (matching.py).
"""

import asyncio
import json
import os
import queue
import random
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import discord
import yt_dlp
from discord import app_commands
from dotenv import load_dotenv

import matching
import platform_links
import sound_match
import streaming_links

load_dotenv(os.getenv("BOT_ENV_FILE"))  # the Windows installer points this at its settings file; default: .env
TOKEN = os.getenv("DISCORD_TOKEN")
GUILD_ID = os.getenv("GUILD_ID")  # optional: a server whose old server-only command copies get cleared


def find_exe(name: str) -> str | None:
    """Find a program on PATH, in ~/.deno/bin (Linux setup.sh), or where winget installs it on Windows."""
    if found := shutil.which(name):
        return found
    if (home_bin := Path.home() / f".{name}" / "bin" / name).is_file():
        return str(home_bin)
    winget = Path(os.getenv("LOCALAPPDATA", "")) / "Microsoft" / "WinGet"
    for candidate in [winget / "Links" / f"{name}.exe", *(winget / "Packages").glob(f"**/{name}.exe")]:
        if candidate.is_file():
            return str(candidate)
    return None


FFMPEG = os.getenv("FFMPEG_PATH") or find_exe("ffmpeg")
DENO = os.getenv("DENO_PATH") or find_exe("deno")
# YouTube needs a JS runtime to unlock formats. Deno is preferred; Node.js stands in where Deno has no build
# (e.g. 32-bit Alpine). yt-dlp only tries Deno unless told otherwise, so name the one we found.
if DENO:
    JS_RUNTIME = ("deno", DENO)
elif node := os.getenv("NODE_BIN") or find_exe("node"):
    JS_RUNTIME = ("node", node)
else:
    JS_RUNTIME = ("deno", None)

YDL_OPTIONS = {
    "format": "bestaudio/best",
    "noplaylist": True,  # a video link that's also in a playlist plays just that video
    "extract_flat": "in_playlist",  # list playlist/search entries without resolving each one (fast)
    "quiet": True,
    "default_search": "ytsearch",
    "source_address": "0.0.0.0",
    "js_runtimes": {JS_RUNTIME[0]: {"path": JS_RUNTIME[1]}},  # YouTube needs a JS runtime to unlock formats
}


# Recognizing forbidden sounds (/forbidden): FFmpeg's built-in Chromaprint, else the fpcalc program.
FINGERPRINT = sound_match.Fingerprinter(FFMPEG, os.getenv("FPCALC_PATH") or find_exe("fpcalc"))
CHECK_SECONDS = 20  # how much of each song is listened to before it plays, to compare with the forbidden sounds

PREFETCH_LEAD = 25  # seconds before a song ends to start preparing the next one
PREFETCH_POLL = 2  # how often (seconds) to check whether the playing song is that close to its end
# Play every song at about the same loudness (EBU R128 loudness normalization, as streaming services do); /volume
# then applies on top. -16 LUFS leaves headroom so volumes above 100% don't distort right away. Measured: songs
# that differed by ~20 dB end up within ~4 dB, for ~2% of a CPU core while playing.
NORMALIZE_FILTER = "loudnorm=I=-16:TP=-1.5:LRA=11"


def open_stream(url: str, fast: bool = True) -> subprocess.Popen:
    """Have yt-dlp download the audio to stdout. YouTube blocks FFmpeg fetching stream URLs directly (403).

    fast skips YouTube's TV client: YouTube often attaches an ad to it, and yt-dlp then sits through the ad in
    silence ("Sleeping 4 seconds as required by the site"). That cuts the time to first audio from ~8 s to ~2 s.
    """
    cmd = [sys.executable, "-m", "yt_dlp", "-q", "--no-warnings", "--no-playlist", "-f", "bestaudio/best", "-o", "-"]
    if JS_RUNTIME[1]:
        cmd += ["--js-runtimes", f"{JS_RUNTIME[0]}:{JS_RUNTIME[1]}"]
    if fast:
        cmd += ["--extractor-args", "youtube:player_client=default,-tv_samsung"]
    return subprocess.Popen(cmd + [url], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


class PipedFFmpegAudio(discord.FFmpegPCMAudio):
    """FFmpeg reading yt-dlp's output directly, like `yt-dlp | ffmpeg`.

    discord.py's own pipe=True copies the data through a helper thread, which crashes with a traceback whenever a
    song is stopped or skipped mid-copy (it writes to an FFmpeg that cleanup() already removed).
    """

    def __init__(self, downloader: subprocess.Popen, **kwargs):
        self._downloader = downloader
        super().__init__("pipe:0", **kwargs)  # pipe=False: no helper thread; stdin is swapped in below

    def _spawn_process(self, args, **kwargs):
        kwargs["stdin"] = self._downloader.stdout
        return super()._spawn_process(args, **kwargs)


class BufferedAudio(discord.AudioSource):
    """Decodes ahead in its own thread, keeping up to `ahead` 20 ms frames ready.

    discord.py starts its 20 ms send clock the moment play() is called. If the first audio then takes seconds to
    arrive (yt-dlp start-up), or the download stalls mid-song, it sends the whole backlog at once and Discord plays
    it sped up. So playback only starts once audio is buffered (wait_ready), and the buffer rides out short stalls.
    """

    def __init__(self, inner: discord.AudioSource, ahead: int = 250, start: float = 0, keep_head: int = 0):
        self._inner = inner
        self.start = start  # where in the song the audio begins (seconds), when resuming partway through
        # keep_head: also keep a copy of the first frames (for the forbidden-sound check), so the buffer has to hold
        # at least that many before playback starts.
        self._frames: queue.Queue[bytes] = queue.Queue(maxsize=max(ahead, keep_head))
        self._keep_head = keep_head
        self.head: list[bytes] = []
        self._head_done = threading.Event()
        self._stop = threading.Event()
        self._ended = threading.Event()
        self.frames_in = 0  # decoded so far
        self.frames_out = 0  # handed to Discord so far
        threading.Thread(target=self._fill, daemon=True, name="audio-buffer").start()

    @property
    def played_seconds(self) -> float:
        return self.start + self.frames_out * 0.02

    @property
    def failed(self) -> bool:
        """The stream ended without producing any audio (e.g. yt-dlp couldn't get the song)."""
        return self._ended.is_set() and self.frames_in == 0

    def _fill(self):
        while not self._stop.is_set():
            try:
                data = self._inner.read()
            except Exception:  # the stream was cleaned up under us (song skipped)
                data = b""
            if data:
                self.frames_in += 1
                if len(self.head) < self._keep_head:
                    self.head.append(data)
            if not data or len(self.head) >= self._keep_head:
                self._head_done.set()
            while not self._stop.is_set():
                try:
                    self._frames.put(data, timeout=0.5)
                    break
                except queue.Full:
                    continue
            if not data:
                self._ended.set()
                return

    def wait_ready(self, frames: int = 50, timeout: float = 60):
        """Block until `frames` (default 1 s) of audio are ready, the stream has ended, or `timeout` passes."""
        deadline = time.monotonic() + timeout
        while self._frames.qsize() < frames and not self._ended.is_set() and time.monotonic() < deadline:
            time.sleep(0.05)

    def wait_head(self, timeout: float = 120) -> bytes:
        """Block until the first `keep_head` frames are decoded (or the song ended), and return them as one PCM blob."""
        self._head_done.wait(timeout)
        head, self.head = b"".join(self.head), []
        return head

    def read(self) -> bytes:
        try:
            data = self._frames.get(timeout=30)  # buffer ran dry: wait, as an unbuffered stream would
        except queue.Empty:
            return b""  # nothing for 30 s: give up on this song
        if data:
            self.frames_out += 1
        return data

    def is_opus(self) -> bool:
        return False

    def cleanup(self):
        self._stop.set()
        self._inner.cleanup()


class Stream:
    """A song being downloaded and decoded (yt-dlp -> FFmpeg -> buffer), ready to hand to Discord."""

    def __init__(self, url: str, fast: bool = True, start: float = 0, check: bool = False):
        self.downloader = open_stream(url, fast)
        # Starting partway (resuming after a restart): FFmpeg reads the song from the beginning and drops the audio
        # before `start`, since a pipe can't seek.
        skip = f"-ss {start:.2f} " if start else ""
        self.audio = BufferedAudio(PipedFFmpegAudio(self.downloader, executable=FFMPEG, before_options="-loglevel error",
                                                    options=f"-vn {skip}-af {NORMALIZE_FILTER}"), start=start,
                                 keep_head=CHECK_SECONDS * 50 if check else 0)

    def close(self):
        self.audio.cleanup()
        self.downloader.kill()

    @classmethod
    async def open(cls, track: "Track", guild_id: int | None = None) -> "Stream":
        """Match the song if needed, start it, and wait until 1 s of audio is ready.

        With `guild_id`, raises Forbidden instead if the song is on that server's forbidden list: by its link, or
        (when there are forbidden sounds to compare with) by how its first CHECK_SECONDS sound.
        """
        if track.needs_match:
            await track.start_matching()
        if guild_id is not None and (entry := forbidden.known(guild_id, track)):
            raise Forbidden(entry)
        check = guild_id is not None and FINGERPRINT.available and forbidden.has_sounds(guild_id)
        start = track.resume_at
        stream = cls(track.page_url, start=start, check=check)
        await asyncio.to_thread(stream.audio.wait_ready)
        if stream.audio.failed:  # the fast way got nothing (YouTube hiccup): retry the usual, slower way
            stream.close()
            print(f"Fast start failed for {track.title!r}; retrying the slower way.")
            stream = cls(track.page_url, fast=False, start=start, check=check)
            await asyncio.to_thread(stream.audio.wait_ready)
        if check:
            head = await asyncio.to_thread(stream.audio.wait_head)
            try:
                entry = await forbidden.match_sound(guild_id, track, head)
            except Exception as e:
                print(f"Couldn't check {track.title!r} against the forbidden sounds: {e!r}")
                entry = None
            if entry:
                stream.close()
                raise Forbidden(entry)
        return stream


def close_when_done(task: asyncio.Task):
    """Close the Stream a preparing task produces, whenever it finishes (it can't be cancelled midway safely)."""
    def done(t: asyncio.Task):
        if not t.cancelled() and t.exception() is None:
            t.result().close()
    task.add_done_callback(done)


@dataclass
class Track:
    title: str
    page_url: str  # what yt-dlp plays: a URL, or a "ytsearch1:..." fallback for Spotify/Apple Music songs
    duration: int | None
    requested_by: str
    link: str | None = None  # the song's page on Spotify/Apple Music, shown instead of the search
    artist: str | None = None  # Spotify/Apple Music songs: matched to the best YouTube video before playing
    song: str | None = None
    _match: asyncio.Task | None = field(default=None, repr=False, compare=False)
    links: dict[str, str] | None = field(default=None, repr=False, compare=False)  # /playing's links, once looked up
    resume_at: float = field(default=0, repr=False, compare=False)  # start here (seconds): continuing after a restart

    @property
    def web_url(self) -> str | None:
        return self.link or (self.page_url if self.page_url.startswith("http") else None)

    @property
    def needs_match(self) -> bool:
        return self.song is not None and not self.page_url.startswith("http")

    def start_matching(self) -> asyncio.Task:
        """Find the best YouTube video for this song (once; later calls share the same lookup)."""
        if self._match is None:
            self._match = asyncio.create_task(self._find_match())
        return self._match

    async def _find_match(self):
        try:
            found = await matching.best_match(self.artist or "", self.song, self.duration, YDL_OPTIONS)
        except Exception as e:
            print(f"Matching failed for {self.title!r}: {e!r}")
            found = None
        if found:
            self.page_url = found[0]  # otherwise the "ytsearch1:" fallback plays YouTube's top result

    @property
    def length(self) -> str:
        return clock(self.duration) if self.duration else "?:??"


def songs(n: int) -> str:
    return f"{n} song" if n == 1 else f"{n} songs"


def clock(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


class GuildPlayer:
    def __init__(self):
        self.queue: deque[Track] = deque()
        self.current: Track | None = None
        self.volume = 1.0
        self.loop = "off"  # "off", "track" or "queue"
        self.skipping = False  # set by /skip so a looped track moves on
        self.replaying = False  # set by /replay so the current song plays again from the start
        self.prefetched: tuple[Track, asyncio.Task] | None = None  # the next song, being prepared ahead of time
        self.channel: discord.abc.Messageable | None = None  # where songs were last queued from: "Now playing" goes here
        self.announced: Track | None = None  # the last song announced, so a replay or looped song isn't announced again
        self.resume_paused = False  # continuing a song that was paused before a restart: start it paused
        # Someone disconnected the bot from this voice channel mid-song: the song is kept (paused) until /resume.
        self.kicked_from: discord.VoiceChannel | discord.StageChannel | None = None

    def reset(self):
        # Clearing current first keeps the after-callback from looping it back in.
        self.queue.clear()
        self.current = None
        self.kicked_from = None
        self.discard_prefetch()

    def peek_next(self) -> Track | None:
        """The song that will play after the current one, if nothing changes."""
        if self.loop == "track" and self.current:
            return self.current
        if self.queue:
            return self.queue[0]
        return self.current if self.loop == "queue" else None

    def take_prefetch(self, track: Track) -> asyncio.Task | None:
        """The prepared stream for `track`, if that's what was prepared; anything else is thrown away."""
        if self.prefetched and self.prefetched[0] is track:
            task, self.prefetched = self.prefetched[1], None
            return task
        self.discard_prefetch()
        return None

    def discard_prefetch(self):
        if self.prefetched:
            close_when_done(self.prefetched[1])
            self.prefetched = None


async def fetch_tracks(query: str, requester: str) -> tuple[list[Track], str | None]:
    """Resolve a URL or search into tracks. Returns (tracks, playlist title or None)."""
    if streaming_links.is_supported(query):
        # Spotify/Apple Music can't be streamed: keep each song's name and find it on YouTube when it plays.
        songs, collection = await streaming_links.resolve(query)
        tracks = [
            Track(title=s.search, page_url=f"ytsearch1:{s.search} audio", duration=s.duration, requested_by=requester,
                  link=s.link, artist=s.artist, song=s.title)
            for s in songs
        ]
        return tracks, collection

    with yt_dlp.YoutubeDL(YDL_OPTIONS) as ydl:
        info = await asyncio.to_thread(ydl.extract_info, query, download=False)

    playlist = None
    if "entries" in info:
        entries = [e for e in info["entries"] if e]
        if info.get("extractor_key", "").startswith("YoutubeSearch") or not query.startswith(("http://", "https://")):
            entries = entries[:1]  # a search: take the top result
        else:
            playlist = info.get("title") or "playlist"
            if any(not e.get("title") for e in entries):
                # SoundCloud's quick listing can omit titles: look each track up fully (slower, but rare).
                full_opts = dict(YDL_OPTIONS, extract_flat=False)
                with yt_dlp.YoutubeDL(full_opts) as ydl:
                    full = await asyncio.to_thread(ydl.extract_info, query, download=False)
                entries = [e for e in full.get("entries") or [] if e]
    else:
        entries = [info]

    tracks = [
        Track(
            title=e.get("title") or "Unknown",
            page_url=e.get("webpage_url") or e.get("url") or query,
            duration=e.get("duration"),
            requested_by=requester,
        )
        for e in entries
    ]
    if not tracks:
        raise ValueError("no results")
    return tracks, playlist


PLAYLISTS_FILE = Path(os.getenv("PLAYLISTS_FILE") or Path(__file__).with_name("playlists.json"))  # .deb sets it


class PlaylistStore:
    """Saved playlists, per server, kept in playlists.json: {guild_id: {key: {name, owner_id, tracks: [...]}}}."""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, dict[str, dict]] = json.loads(path.read_text("utf-8")) if path.exists() else {}

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), "utf-8")
        tmp.replace(self.path)  # atomic, so a crash mid-write can't corrupt the file

    def guild(self, guild_id: int) -> dict[str, dict]:
        return self.data.setdefault(str(guild_id), {})

    def get(self, guild_id: int, name: str) -> dict | None:
        return self.guild(guild_id).get(name.strip().lower())


playlists = PlaylistStore(PLAYLISTS_FILE)


class Forbidden(Exception):
    """The song about to play is on the server's forbidden list."""

    def __init__(self, entry: dict):
        super().__init__(entry["title"])
        self.entry = entry


def song_keys(t: Track) -> set[str]:
    """What identifies a song's upload: its YouTube video (however the link is written), else its links."""
    keys = set()
    for url in (t.page_url, t.link):
        if url and url.startswith("http"):
            m = platform_links.YOUTUBE_ID_RE.search(url)
            keys.add(f"youtube:{m.group(1)}" if m else url.strip())
    return keys


class ForbiddenStore:
    """Sounds an admin forbade, per server, kept in forbidden.json: {guild_id: [{title, url, duration, added_by,
    fingerprint, keys}]}. `fingerprint` is the song's sound (sound_match.pack; None if it couldn't be analyzed) and
    `keys` the uploads known to be it: the one given, plus every other one recognized by its sound since."""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, list[dict]] = json.loads(path.read_text("utf-8")) if path.exists() else {}
        self._unpacked: dict[str, list[int]] = {}

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, ensure_ascii=False), "utf-8")
        tmp.replace(self.path)

    def guild(self, guild_id: int) -> list[dict]:
        return self.data.setdefault(str(guild_id), [])

    def fingerprint(self, entry: dict) -> list[int]:
        packed = entry.get("fingerprint")
        if not packed:
            return []
        if packed not in self._unpacked:
            self._unpacked[packed] = sound_match.unpack(packed)
        return self._unpacked[packed]

    def has_sounds(self, guild_id: int) -> bool:
        return any(e.get("fingerprint") for e in self.data.get(str(guild_id), []))

    def known(self, guild_id: int, track: Track) -> dict | None:
        """The entry this exact upload is known to be, if any (no download needed)."""
        keys = song_keys(track)
        return next((e for e in self.data.get(str(guild_id), []) if keys & set(e["keys"])), None)

    def same_sound(self, guild_id: int, fingerprint: list[int]) -> dict | None:
        return next((e for e in self.data.get(str(guild_id), [])
                     if (ref := self.fingerprint(e)) and sound_match.same_song(fingerprint, ref)), None)

    async def match_sound(self, guild_id: int, track: Track, head: bytes) -> dict | None:
        """The forbidden entry that `head` (48 kHz stereo PCM from the start of `track`) sounds like, if any.
        A match is remembered by its link, so that upload is caught at once next time."""
        if not head:
            return None
        fingerprint = await asyncio.to_thread(FINGERPRINT.from_pcm, head, 48000, 2)
        entry = await asyncio.to_thread(self.same_sound, guild_id, fingerprint) if fingerprint else None
        if entry:
            entry["keys"] = sorted(set(entry["keys"]) | song_keys(track))
            self.save()
            print(f"{track.title!r} sounds like the forbidden {entry['title']!r}.")
        return entry


forbidden = ForbiddenStore(PLAYLISTS_FILE.with_name("forbidden.json"))


def fingerprint_url(url: str) -> list[int]:
    """Download a song and fingerprint its sound (up to sound_match.REFERENCE_SECONDS). Blocking: run in a thread."""
    seconds = sound_match.REFERENCE_SECONDS
    for fast in (True, False):  # like Stream.open: the fast way sometimes gets nothing; then try the usual way
        downloader = open_stream(url, fast)
        decoder = subprocess.Popen(
            [FFMPEG, "-loglevel", "error", "-i", "pipe:0", "-vn", "-t", str(seconds), "-af", NORMALIZE_FILTER,
             "-f", "s16le", "-ar", "11025", "-ac", "1", "pipe:1"],
            stdin=downloader.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        downloader.stdout.close()  # the decoder has it now
        try:
            fingerprint = FINGERPRINT.from_stream(decoder.stdout, 11025, 1, seconds)
        finally:
            decoder.kill()
            downloader.kill()
        if fingerprint:
            return fingerprint
    return []


def track_to_dict(t: Track) -> dict:
    return {"title": t.title, "url": t.page_url, "duration": t.duration, "link": t.link, "artist": t.artist, "song": t.song}


def track_from_dict(d: dict, requester: str) -> Track:
    artist, song = d.get("artist"), d.get("song")
    if song is None and d["url"].startswith("ytsearch1:") and " - " in d["title"]:
        artist, song = d["title"].split(" - ", 1)  # saved before smart matching existed: "Artist - Title"
    return Track(title=d["title"], page_url=d["url"], duration=d.get("duration"), requested_by=requester,
                 link=d.get("link"), artist=artist, song=song)


# A saved playlist filled from a playlist link (YouTube, SoundCloud, Spotify, Apple Music) remembers the link in
# "sources", and its songs from there carry "source": <link>. Each /playlist play re-reads the links and brings those
# songs up to date; songs added by hand stay as they are, and songs removed with /playlist remove stay removed.

def track_key(d: dict) -> str:
    """What identifies a saved song between refreshes: its Spotify/Apple Music page, else what yt-dlp plays."""
    return d.get("link") or d["url"]


def is_link(text: str) -> bool:
    return text.strip().startswith(("http://", "https://"))


def add_source(pl: dict, url: str, title: str, tracks: list[Track]) -> list[dict]:
    """Remember `url` as one of the playlist's sources; returns the tracks as saved dicts, tagged with it."""
    url = url.strip()
    if not any(s["url"] == url for s in pl.setdefault("sources", [])):
        pl["sources"].append({"url": url, "title": title, "removed": []})
    return [dict(track_to_dict(t), source=url) for t in tracks]


async def refresh_from_sources(pl: dict, requester: str) -> list[str]:
    """Update the songs that came from playlist links to match those playlists now. Returns notes for the reply."""
    notes = []
    for src in pl.get("sources", []):
        url = src["url"]
        try:
            fresh, title = await fetch_tracks(url, requester)
        except Exception as e:
            notes.append(f"Couldn't check **{src['title']}** for changes (`{e}`), so its saved songs play.")
            continue
        src["title"] = title or src["title"]  # follow a rename
        old = [d for d in pl["tracks"] if d.get("source") == url]
        old_by_key = {track_key(d): d for d in old}
        skip = set(src.get("removed", []))
        new = []
        for t in fresh:
            d = dict(track_to_dict(t), source=url)
            if track_key(d) not in skip:
                new.append(old_by_key.get(track_key(d), d))  # keep the saved copy of songs it already had
        if [track_key(d) for d in new] == [track_key(d) for d in old]:
            continue
        added = sum(track_key(d) not in old_by_key for d in new)
        new_keys = {track_key(d) for d in new}
        removed = sum(k not in new_keys for k in old_by_key)
        # The source's songs go where its first song was; songs added by hand keep their places around them.
        first = next((i for i, d in enumerate(pl["tracks"]) if d.get("source") == url), len(pl["tracks"]))
        before = [d for d in pl["tracks"][:first] if d.get("source") != url]
        after = [d for d in pl["tracks"][first:] if d.get("source") != url]
        pl["tracks"] = before + new + after
        changes = [f"{songs(added)} added"] if added else []
        changes += [f"{songs(removed)} removed"] if removed else []
        notes.append(f"Updated from **{src['title']}**: {', '.join(changes) or 'new order'}.")
    return notes


class MusicBot(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.voice_states = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.players: dict[int, GuildPlayer] = {}
        self.shutting_down = False
        self.restored = False

    async def setup_hook(self):
        # Register the commands globally, for every server the bot is in (Discord applies changes within moments).
        await self.tree.sync()
        if GUILD_ID:
            # Older versions also registered a copy just in this server, so members saw every command twice.
            # Clear that copy (a no-op once it's gone).
            guild = discord.Object(id=int(GUILD_ID))
            self.tree.clear_commands(guild=guild)
            await self.tree.sync(guild=guild)
        # Save what's playing when asked to stop (systemd, Ctrl+C), so the next start continues where it left off.
        for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), lambda *_: self.loop.call_soon_threadsafe(self.shut_down))

    def shut_down(self):
        if self.shutting_down:
            return
        save_state()  # first: closing the connection ends the songs
        self.shutting_down = True
        print("Shutting down; saved what was playing.")
        asyncio.create_task(self.close())

    def player(self, guild_id: int) -> GuildPlayer:
        return self.players.setdefault(guild_id, GuildPlayer())

    def play_next(self, guild: discord.Guild, stopped_at: float = 0):
        if self.shutting_down:  # the song stopped because we're shutting down: keep the queue as it was saved
            return
        player = self.player(guild.id)
        finished, player.current = player.current, None
        if finished and not (guild.me.voice and guild.me.voice.channel):
            # It stopped because someone disconnected the bot (/leave and auto-leave clear `current` first): keep
            # the song where it was, like a pause, and wait for /resume to come back (see on_voice_state_update).
            finished.resume_at = max(0.0, stopped_at - 1)  # a second of overlap, so nothing is missed
            player.queue.appendleft(finished)
            player.skipping = player.replaying = False
            player.discard_prefetch()
            return
        if finished:
            if player.replaying:
                player.queue.appendleft(finished)
            elif player.loop == "track" and not player.skipping:
                player.queue.appendleft(finished)
            elif player.loop == "queue":
                player.queue.append(finished)
        player.skipping = player.replaying = False

        vc = guild.voice_client
        if not vc or not player.queue:
            player.current = None
            return
        track = player.current = player.queue.popleft()
        player.kicked_from = None
        if player.queue and player.queue[0].needs_match:
            player.queue[0].start_matching()  # get the next song ready while this one plays
        asyncio.create_task(self._prepare_and_play(guild, track))

    async def _prepare_and_play(self, guild: discord.Guild, track: Track):
        player = self.player(guild.id)

        def still_wanted() -> bool:  # skip, /stop or /leave may have happened while we were getting ready
            vc = guild.voice_client
            return player.current is track and vc is not None and not vc.is_playing() and not vc.is_paused()

        stream = None
        prepared = player.take_prefetch(track)
        try:
            if prepared:  # got ready while the previous song played: starts with no gap
                try:
                    stream = await prepared
                except Forbidden:
                    raise
                except Exception as e:
                    print(f"Preparing {track.title!r} ahead failed ({e!r}); starting it now instead.")
            if stream is None:
                stream = await Stream.open(track, guild.id)
        except Forbidden as f:
            if player.current is track:  # not skipped or stopped meanwhile
                self.skip_forbidden(guild, track, f.entry)
            return
        if not still_wanted():
            stream.close()
            return

        def after(err):
            stream.downloader.kill()  # stop downloading when the song ends or is skipped
            if err:
                print(f"Playback error: {err!r}")
            self.loop.call_soon_threadsafe(self.play_next, guild, stream.audio.played_seconds)

        guild.voice_client.play(discord.PCMVolumeTransformer(stream.audio, volume=player.volume), after=after)
        track.resume_at = 0  # a replay or loop starts from the beginning
        if player.resume_paused:
            player.resume_paused = False
            guild.voice_client.pause()
        asyncio.create_task(self._prefetch_near_end(guild, track, stream.audio))
        if player.announced is not track:
            player.announced = track
            asyncio.create_task(self._announce(player, track))

    def skip_forbidden(self, guild: discord.Guild, track: Track, entry: dict):
        """Move on from `track` (on the forbidden list) without playing it; it isn't looped or queued again."""
        player = self.player(guild.id)
        print(f"Skipped {track.title!r} in {guild.name}: forbidden ({entry['title']!r}).")
        player.current = None  # so play_next doesn't loop it back in
        player.discard_prefetch()
        like = "" if entry["title"] == track.title else f" (it's **{entry['title']}**)"
        if player.channel:
            asyncio.create_task(player.channel.send(
                f"Skipped **{track.title}**{like}: it's on this server's forbidden sounds list.",
                allowed_mentions=discord.AllowedMentions.none()))
        self.play_next(guild)

    async def _announce(self, player: GuildPlayer, track: Track):
        if not player.channel:
            return
        try:
            await player.channel.send(now_playing_text(track), allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as e:
            print(f"Couldn't announce {track.title!r}: {e!r}")

    async def _prefetch_near_end(self, guild: discord.Guild, track: Track, audio: BufferedAudio):
        """When the playing song is about to end, start preparing the next one so it follows with no gap."""
        player = self.player(guild.id)
        while player.current is track and guild.voice_client and (guild.voice_client.is_playing() or guild.voice_client.is_paused()):
            remaining = (track.duration or 0) - audio.played_seconds  # unknown length: prepare right away
            if remaining <= PREFETCH_LEAD:
                upcoming = player.peek_next()
                if upcoming and not player.prefetched:
                    player.prefetched = (upcoming, asyncio.create_task(Stream.open(upcoming, guild.id)))
                return
            await asyncio.sleep(PREFETCH_POLL)


bot = MusicBot()


# What's playing in each server, saved every few seconds and on shutdown, so a restart (or a crash) continues
# the same songs from the same spot. Kept next to playlists.json.
STATE_FILE = PLAYLISTS_FILE.with_name("state.json")
STATE_SAVE_EVERY = 5  # seconds
STATE_MAX_AGE = 3600  # seconds: after a longer break, start fresh instead of suddenly playing again
last_saved_state: str | None = None


def playback_state() -> dict:
    guilds = {}
    for guild in bot.guilds:
        player, vc = bot.players.get(guild.id), guild.voice_client
        if not player or not player.current or not vc or not vc.channel:
            continue
        source = vc.source
        audio = source.original if isinstance(source, discord.PCMVolumeTransformer) else None
        playing = isinstance(audio, BufferedAudio) and (vc.is_playing() or vc.is_paused())
        guilds[str(guild.id)] = {
            "voice_channel": vc.channel.id,
            "text_channel": getattr(player.channel, "id", None),
            "position": round(audio.played_seconds if playing else player.current.resume_at, 2),
            "paused": vc.is_paused() or (not playing and player.resume_paused),
            "loop": player.loop,
            "volume": player.volume,
            "tracks": [dict(track_to_dict(t), requested_by=t.requested_by) for t in [player.current, *player.queue]],
        }
    return guilds


def save_state():
    global last_saved_state
    text = json.dumps(playback_state(), ensure_ascii=False)
    if text == last_saved_state:
        return
    try:
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"saved_at": time.time(), "guilds": json.loads(text)}, indent=1, ensure_ascii=False), "utf-8")
        tmp.replace(STATE_FILE)
        last_saved_state = text
    except OSError as e:
        print(f"Couldn't save the playback state to {STATE_FILE}: {e!r}")


async def keep_saving_state():
    while not bot.shutting_down:
        save_state()
        await asyncio.sleep(STATE_SAVE_EVERY)


async def restore_state():
    """Rejoin each voice channel that was playing and continue the song where it was, with the rest of the queue."""
    try:
        saved = json.loads(STATE_FILE.read_text("utf-8")) if STATE_FILE.exists() else {}
    except (OSError, ValueError) as e:
        print(f"Couldn't read the saved playback state ({e!r}); starting fresh.")
        return
    if time.time() - saved.get("saved_at", 0) > STATE_MAX_AGE:
        return
    for guild_id, st in saved.get("guilds", {}).items():
        guild = bot.get_guild(int(guild_id))
        channel = guild.get_channel(st["voice_channel"]) if guild else None
        if not channel or not any(not m.bot for m in channel.members):
            continue  # gone, or nobody's listening anymore
        try:
            tracks = [track_from_dict(d, d.get("requested_by") or "someone") for d in st["tracks"]]
            if not tracks:
                continue
            text_channel = guild.get_channel(st["text_channel"]) if st.get("text_channel") else None

            async def send(msg: str, text_channel=text_channel):
                if text_channel:
                    await text_channel.send(msg)

            if await join_voice(channel, send) is None:
                continue
            player = bot.player(guild.id)
            player.queue = deque(tracks)
            player.loop, player.volume, player.channel = st.get("loop", "off"), st.get("volume", 1.0), text_channel
            player.resume_paused = st.get("paused", False)
            tracks[0].resume_at = max(0.0, st.get("position", 0) - 1)  # a second of overlap, so nothing is missed
            player.announced = tracks[0]  # it's continuing, not starting: no "Now playing" message
            bot.play_next(guild)
            print(f"Continuing {tracks[0].title!r} at {clock(tracks[0].resume_at)} in {guild.name} "
                  f"({len(tracks) - 1} more queued).")
        except Exception as e:
            print(f"Couldn't continue playing in {guild.name}: {e!r}")


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} (id {bot.user.id})")
    print(f"ffmpeg: {FFMPEG or 'NOT FOUND'} | JS runtime: {JS_RUNTIME[1] and ' '.join(JS_RUNTIME) or 'NOT FOUND'}"
          f" | sound matching: {FINGERPRINT.name}")
    if not bot.restored:  # on_ready also runs after every reconnect: restore only once
        bot.restored = True
        await restore_state()
        asyncio.create_task(keep_saving_state())


@bot.tree.error
async def on_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    # Always answer, so a crash never leaves Discord stuck on "thinking…".
    cause = getattr(error, "original", error)
    print(f"Error in /{interaction.command.name if interaction.command else '?'}: {cause!r}")
    msg = f"Something went wrong: `{cause}`"
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except discord.HTTPException:
        pass  # interaction expired or another bot instance already answered it


async def ensure_voice(interaction: discord.Interaction) -> discord.VoiceClient | None:
    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.followup.send("Join a voice channel first.")
        return None
    return await join_voice(interaction.user.voice.channel, interaction.followup.send)


async def connect_voice(channel: discord.VoiceChannel | discord.StageChannel) -> discord.VoiceClient | None:
    """Connect to `channel`, trying a second time if Discord's voice server doesn't answer.
    Returns None if both attempts time out."""
    for attempt in (1, 2):
        try:
            return await channel.connect(self_deaf=True)
        except asyncio.TimeoutError:
            print(f"Voice connect timed out (attempt {attempt}) in guild {channel.guild.id}")
            # Clear any half-made connection so the retry (or the next /play) starts clean.
            leftover = channel.guild.voice_client
            if leftover is not None:
                try:
                    await leftover.disconnect(force=True)
                except Exception:
                    pass
    return None


async def join_voice(channel: discord.VoiceChannel | discord.StageChannel, send) -> discord.VoiceClient | None:
    """Connect to (or move to) `channel`. `send` reports problems back to whoever asked."""
    guild = channel.guild
    me = guild.me
    if not channel.permissions_for(me).speak:
        await send(
            f"I don't have the **Speak** permission in {channel.mention}. "
            "Give my role Speak in the channel or server settings, then try again."
        )
        return None
    vc = guild.voice_client
    if vc is None:
        vc = await connect_voice(channel)
        if vc is None:
            await send("Couldn't connect to voice (Discord didn't respond). Try again in a moment.")
            return None
    elif vc.channel != channel:
        await vc.move_to(channel)
    if isinstance(channel, discord.StageChannel):
        try:
            await me.edit(suppress=False)  # become a speaker on the stage
        except discord.HTTPException:
            await send("I'm only a listener on this stage. Invite me to speak, or use a normal voice channel.")
    if me.voice and me.voice.mute:
        await send("Heads up: I'm **server-muted**. Right-click me and untick Server Mute so you can hear me.")
    return vc


@bot.tree.command(description="Play a song/playlist link (YouTube, SoundCloud, Spotify, Apple Music) or search by name")
@app_commands.describe(query="Song/playlist link or search terms")
async def play(interaction: discord.Interaction, query: str):
    await play_request(interaction, query, shuffled=False)


@bot.tree.command(description="Like /play, but shuffle the playlist/album's songs before they play")
@app_commands.describe(query="Playlist/album link (a single song just plays)")
async def shuffleplay(interaction: discord.Interaction, query: str):
    await play_request(interaction, query, shuffled=True)


async def play_request(interaction: discord.Interaction, query: str, shuffled: bool):
    await interaction.response.defer()
    vc = await ensure_voice(interaction)
    if vc is None:
        return
    try:
        tracks, playlist = await fetch_tracks(query, interaction.user.display_name)
    except Exception as e:
        await interaction.followup.send(f"Couldn't load that: `{e}`")
        return
    await enqueue(interaction.guild, interaction.followup.send, tracks, playlist, interaction.channel, shuffled)


async def enqueue(guild: discord.Guild, send, tracks: list[Track], playlist: str | None,
                  channel: discord.abc.Messageable | None, shuffled: bool = False):
    """Add tracks to the queue, start playing if idle, and report back with `send`.
    Later songs are announced in `channel` as they start. `shuffled` shuffles the new tracks first."""
    allowed = [t for t in tracks if not forbidden.known(guild.id, t)]
    if len(allowed) < len(tracks):
        left_out = len(tracks) - len(allowed)
        await send(f"Left out **{songs(left_out)}** on this server's forbidden sounds list." if allowed or playlist
                   else "That song is on this server's forbidden sounds list, so it won't play.")
        if not allowed:
            return
        tracks = allowed
    if shuffled:
        tracks = random.sample(tracks, len(tracks))
    player = bot.player(guild.id)
    player.queue.extend(tracks)
    if channel:
        player.channel = channel
    starting = player.current is None  # a song being matched counts as playing
    if starting:
        bot.play_next(guild)
        player.announced = player.current  # this reply already says it's playing
    elif player.queue[0].needs_match:
        player.queue[0].start_matching()  # these may be next: get them ready now

    # Each thing gets its own message: what was added, then (if it's starting) the song now playing.
    if playlist:
        await send(f"Added **{songs(len(tracks))}** from **{playlist}**{', shuffled' if shuffled and len(tracks) > 1 else ''}.")
    elif not starting:
        await send(f"Queued **{tracks[0].title}** ({tracks[0].length}) at position {len(player.queue)}.")
    if starting and player.current:
        if player.current.needs_match:  # wait (briefly) for its YouTube video, so the message can show it
            await asyncio.wait({player.current.start_matching()}, timeout=10)
        await send(now_playing_text(player.current))


# These do the work behind both the slash commands and the nickname commands, and return the reply.
def do_skip(guild: discord.Guild) -> str:
    vc = guild.voice_client
    player = bot.player(guild.id)
    if not vc or not player.current:
        return "Nothing is playing."
    player.skipping = True
    if vc.is_playing() or vc.is_paused():
        vc.stop()  # triggers play_next via the after-callback
    else:
        bot.play_next(guild)  # the song was still being matched and hadn't started
    return "Skipped the song."


def do_replay(guild: discord.Guild) -> str:
    vc = guild.voice_client
    player = bot.player(guild.id)
    if not vc or not player.current:
        return "Nothing is playing."
    if not (vc.is_playing() or vc.is_paused()):
        return "The song is still starting, so it's already at the beginning."
    player.replaying = True
    vc.stop()  # play_next puts the song back at the front of the queue
    return f"Starting **{player.current.title}** over."


def do_pause(guild: discord.Guild) -> str:
    vc = guild.voice_client
    if vc and vc.is_playing():
        vc.pause()
        return "Paused."
    return "Nothing is playing."


async def do_resume(guild: discord.Guild, send, user: discord.Member | None = None) -> str:
    vc = guild.voice_client
    player = bot.player(guild.id)
    if not vc and player.kicked_from:
        # Disconnected mid-song: rejoin that channel (or the asker's, if it's gone) and continue the song.
        channel = guild.get_channel(player.kicked_from.id)
        if channel is None and user and user.voice:
            channel = user.voice.channel
        if channel is None:
            return "The voice channel I was in is gone. Join a voice channel and use /resume again."
        if await join_voice(channel, send) is None:
            return "Couldn't get back into voice, so the song is still paused."
        if player.current:  # it was still starting when I was disconnected: start it again
            player.queue.appendleft(player.current)
            player.current = None
        if not player.queue:
            player.kicked_from = None
            return "Nothing is paused."
        track = player.queue[0]
        bot.play_next(guild)
        return f"Back in {channel.mention}: resuming **{track.title}** at {clock(track.resume_at)}."
    if vc and vc.is_paused():
        vc.resume()
        return "Resumed."
    return "Nothing is paused."


def do_stop(guild: discord.Guild) -> str:
    bot.player(guild.id).reset()
    if guild.voice_client:
        guild.voice_client.stop()
    return "Stopped playback and cleared the queue."


def do_shuffle(guild: discord.Guild) -> str:
    player = bot.player(guild.id)
    if len(player.queue) < 2:
        return "The queue needs at least two songs to shuffle."
    tracks = list(player.queue)
    random.shuffle(tracks)
    player.queue = deque(tracks)
    return f"Shuffled {len(tracks)} songs."


def do_volume(guild: discord.Guild, level: int) -> str:
    player = bot.player(guild.id)
    player.volume = level / 100
    vc = guild.voice_client
    if vc and isinstance(vc.source, discord.PCMVolumeTransformer):
        vc.source.volume = player.volume
    return f"Volume set to {level}%."


async def do_leave(guild: discord.Guild) -> str:
    vc = guild.voice_client
    if not vc:
        return "I'm not in a voice channel."
    bot.player(guild.id).reset()
    await vc.disconnect()
    return "Goodbye!"


@bot.tree.command(description="Skip the current song")
async def skip(interaction: discord.Interaction):
    await interaction.response.send_message(do_skip(interaction.guild))


@bot.tree.command(description="Start the current song over from the beginning")
async def replay(interaction: discord.Interaction):
    await interaction.response.send_message(do_replay(interaction.guild))


@bot.tree.command(description="Pause playback")
async def pause(interaction: discord.Interaction):
    await interaction.response.send_message(do_pause(interaction.guild))


@bot.tree.command(description="Resume playback (also brings the bot back if it was disconnected mid-song)")
async def resume(interaction: discord.Interaction):
    await interaction.response.defer()  # rejoining voice can take a few seconds
    await interaction.followup.send(await do_resume(interaction.guild, interaction.followup.send, interaction.user))


@bot.tree.command(description="Stop playback and clear the queue")
async def stop(interaction: discord.Interaction):
    await interaction.response.send_message(do_stop(interaction.guild))


@bot.tree.command(description="Shuffle the upcoming songs")
async def shuffle(interaction: discord.Interaction):
    await interaction.response.send_message(do_shuffle(interaction.guild))


LOOP_LABELS = {"off": "Looping is off", "track": "Looping the current song", "queue": "Looping the whole queue"}


@bot.tree.command(description="Loop the current song or the whole queue")
@app_commands.describe(mode="What to repeat")
@app_commands.choices(mode=[
    app_commands.Choice(name="Current song", value="track"),
    app_commands.Choice(name="Whole queue", value="queue"),
    app_commands.Choice(name="Off", value="off"),
])
async def loop(interaction: discord.Interaction, mode: app_commands.Choice[str]):
    bot.player(interaction.guild.id).loop = mode.value
    await interaction.response.send_message(LOOP_LABELS[mode.value] + ".")


@bot.tree.command(name="queue", description="Show the song queue")
async def show_queue(interaction: discord.Interaction):
    player = bot.player(interaction.guild.id)
    if not player.current and not player.queue:
        return await interaction.response.send_message("The queue is empty.")
    lines = []
    if player.current:
        lines.append(f"**Now:** {player.current.title} ({player.current.length})")
    for i, t in enumerate(list(player.queue)[:10], 1):
        lines.append(f"`{i}.` {t.title} ({t.length}) — {t.requested_by}")
    if len(player.queue) > 10:
        lines.append(f"...and {len(player.queue) - 10} more.")
    if player.loop != "off":
        lines.append(LOOP_LABELS[player.loop])
    await interaction.response.send_message("\n".join(lines))


def youtube_url(t: Track) -> str | None:
    """The YouTube video being played, if it is one (Spotify/Apple Music songs once matched)."""
    m = platform_links.YOUTUBE_ID_RE.search(t.page_url)
    return f"https://www.youtube.com/watch?v={m.group(1)}" if m else None


def now_playing_text(t: Track) -> str:
    """The song line shown by /nowplaying and when a song starts. The YouTube link is left bare so Discord shows
    the video's player under the message; other links stay in <> so they add no preview of their own."""
    msg = f"**{t.title}** ({t.length}), requested by {t.requested_by}"
    yt = youtube_url(t)
    if t.web_url and (not yt or t.link):
        msg += f"\n<{t.web_url}>"
    if yt:
        msg += f"\n{yt}"
    return msg


@bot.tree.command(description="Show the current song")
async def nowplaying(interaction: discord.Interaction):
    t = bot.player(interaction.guild.id).current
    if not t:
        return await interaction.response.send_message("Nothing is playing.")
    await interaction.response.send_message(now_playing_text(t))


@bot.tree.command(description="Show the current song with links to it on YouTube, Spotify, Apple Music and more")
async def playing(interaction: discord.Interaction):
    t = bot.player(interaction.guild.id).current
    if not t:
        return await interaction.response.send_message("Nothing is playing.")
    await interaction.response.defer(thinking=True)
    if t.needs_match:  # a Spotify/Apple Music song still being matched: its YouTube video is part of the answer
        await asyncio.wait({t.start_matching()}, timeout=10)
    links = t.links or await platform_links.find_links(t.title, t.page_url, t.link, t.artist, t.song, t.duration)
    if not t.needs_match:  # once matched, the links don't change: look them up only once per song
        t.links = links

    vc = interaction.guild.voice_client
    source = vc.source if vc else None
    audio = source.original if isinstance(source, discord.PCMVolumeTransformer) else None
    position = f"{clock(audio.played_seconds)} / " if isinstance(audio, BufferedAudio) else ""
    paused = " (paused)" if vc and vc.is_paused() else ""
    lines = [f"**{t.title}**", f"{position}{t.length}{paused}, requested by {t.requested_by}"]
    if links:
        # Only the YouTube link is left bare, so Discord shows the video's player under the message.
        lines.append(" · ".join(f"[{name}]({url})" if name == "YouTube" else f"[{name}](<{url}>)"
                                for name, url in links.items()))
    await interaction.followup.send("\n".join(lines))


@bot.tree.command(description="Set the volume (0-200, default 100)")
@app_commands.describe(level="Volume percent; above 100 boosts quiet songs")
async def volume(interaction: discord.Interaction, level: app_commands.Range[int, 0, 200]):
    await interaction.response.send_message(do_volume(interaction.guild, level))


@bot.tree.command(description="Disconnect the bot from voice")
async def leave(interaction: discord.Interaction):
    await interaction.response.send_message(await do_leave(interaction.guild))


playlist_group = app_commands.Group(name="playlist", description="Saved playlists for this server")


async def playlist_name_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    names = sorted(p["name"] for p in playlists.guild(interaction.guild_id).values())
    return [app_commands.Choice(name=n, value=n) for n in names if current.lower() in n.lower()][:25]


async def playlist_position_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
    pl = playlists.get(interaction.guild_id, interaction.namespace.name or "")
    if not pl:
        return []
    choices = [(i, f"{i}. {t['title']}") for i, t in enumerate(pl["tracks"], 1)]
    return [app_commands.Choice(name=label[:100], value=i) for i, label in choices if current.lower() in label.lower()][:25]


async def missing_playlist(interaction: discord.Interaction, name: str):
    msg = f"There's no playlist called **{name}**. See them all with `/playlist list`."
    if interaction.response.is_done():
        await interaction.followup.send(msg)
    else:
        await interaction.response.send_message(msg, ephemeral=True)


@playlist_group.command(name="create", description="Create a playlist: empty, or a copy of a playlist link kept in sync")
@app_commands.describe(name="Playlist name",
                       link="Optional playlist link (YouTube, SoundCloud, Spotify, Apple Music): its songs, updated each play")
async def playlist_create(interaction: discord.Interaction, name: app_commands.Range[str, 1, 50], link: str | None = None):
    name = name.strip()
    if playlists.get(interaction.guild_id, name):
        return await interaction.response.send_message(f"A playlist called **{name}** already exists.", ephemeral=True)
    pl = {"name": name, "owner_id": interaction.user.id, "tracks": []}
    if not link:
        playlists.guild(interaction.guild_id)[name.lower()] = pl
        playlists.save()
        return await interaction.response.send_message(f"Created the playlist **{name}**. Add songs to it with `/playlist add`.")
    if not is_link(link):
        return await interaction.response.send_message("`link` has to be a playlist link (starting with https://).", ephemeral=True)
    await interaction.response.defer()
    try:
        tracks, source = await fetch_tracks(link, interaction.user.display_name)
    except Exception as e:
        return await interaction.followup.send(f"Couldn't load that: `{e}`")
    if not source:
        return await interaction.followup.send("That's a single song, not a playlist. Create the playlist without a link, "
                                               "then add songs with `/playlist add`.")
    pl["tracks"] = add_source(pl, link, source, tracks)
    playlists.guild(interaction.guild_id)[name.lower()] = pl
    playlists.save()
    await interaction.followup.send(f"Created **{name}** with **{songs(len(pl['tracks']))}** from **{source}**. "
                                    f"It picks up changes to **{source}** every time it's played.")


@playlist_group.command(name="add", description="Add a song (or a YouTube playlist) to a saved playlist")
@app_commands.describe(name="Playlist to add to", song="URL or search terms; leave empty to add the song playing now")
@app_commands.autocomplete(name=playlist_name_autocomplete)
async def playlist_add(interaction: discord.Interaction, name: str, song: str | None = None):
    pl = playlists.get(interaction.guild_id, name)
    if not pl:
        return await missing_playlist(interaction, name)
    if song is None:
        current = bot.player(interaction.guild_id).current
        if not current:
            return await interaction.response.send_message("Nothing is playing. Give me a song to add.", ephemeral=True)
        tracks, source = [current], None
        await interaction.response.defer()
    else:
        await interaction.response.defer()
        try:
            tracks, source = await fetch_tracks(song, interaction.user.display_name)
        except Exception as e:
            return await interaction.followup.send(f"Couldn't load that: `{e}`")

    synced = bool(source and song and is_link(song))  # a playlist link: keep these songs in sync with it
    if synced and any(s["url"] == song.strip() for s in pl.get("sources", [])):
        notes = await refresh_from_sources(pl, interaction.user.display_name)
        playlists.save()
        return await interaction.followup.send(f"**{pl['name']}** already follows **{source}**; it updates every time "
                                               f"it's played. {' '.join(notes) or 'No changes right now.'}")
    pl["tracks"].extend(add_source(pl, song, source, tracks) if synced else (track_to_dict(t) for t in tracks))
    playlists.save()
    if synced:
        await interaction.followup.send(f"Added **{songs(len(tracks))}** from **{source}** to **{pl['name']}** (now "
                                        f"{songs(len(pl['tracks']))}). They update with **{source}** every time it's played.")
    elif source or len(tracks) > 1:
        await interaction.followup.send(f"Added **{songs(len(tracks))}** to **{pl['name']}**. It now has {songs(len(pl['tracks']))}.")
    else:
        await interaction.followup.send(f"Added **{tracks[0].title}** to **{pl['name']}** at position {len(pl['tracks'])}.")


@playlist_group.command(name="remove", description="Remove a song from a saved playlist")
@app_commands.describe(name="Playlist to remove from", position="The song to remove (start typing its name or number)")
@app_commands.autocomplete(name=playlist_name_autocomplete, position=playlist_position_autocomplete)
async def playlist_remove(interaction: discord.Interaction, name: str, position: int):
    pl = playlists.get(interaction.guild_id, name)
    if not pl:
        return await missing_playlist(interaction, name)
    if not pl["tracks"]:
        return await interaction.response.send_message(f"**{pl['name']}** is empty.", ephemeral=True)
    if not 1 <= position <= len(pl["tracks"]):
        return await interaction.response.send_message(
            f"**{pl['name']}** has {songs(len(pl['tracks']))}. Pick a number from 1 to {len(pl['tracks'])}.", ephemeral=True
        )
    removed = pl["tracks"].pop(position - 1)
    for src in pl.get("sources", []):  # came from a playlist link: don't bring it back on the next update
        if src["url"] == removed.get("source"):
            src.setdefault("removed", []).append(track_key(removed))
    playlists.save()
    await interaction.response.send_message(f"Removed **{removed['title']}** from **{pl['name']}**.")


@playlist_group.command(name="play", description="Queue a saved playlist")
@app_commands.describe(name="Playlist to play", shuffle="Shuffle the songs first")
@app_commands.autocomplete(name=playlist_name_autocomplete)
async def playlist_play(interaction: discord.Interaction, name: str, shuffle: bool = False):
    pl = playlists.get(interaction.guild_id, name)
    if not pl:
        return await missing_playlist(interaction, name)
    if not pl["tracks"] and not pl.get("sources"):
        return await interaction.response.send_message(f"**{pl['name']}** is empty. Add songs to it with `/playlist add`.", ephemeral=True)
    await interaction.response.defer()
    vc = await ensure_voice(interaction)
    if vc is None:
        return
    for note in await refresh_from_sources(pl, interaction.user.display_name):
        await interaction.followup.send(note)
    playlists.save()
    if not pl["tracks"]:
        return await interaction.followup.send(f"**{pl['name']}** is empty now.")
    tracks = [track_from_dict(d, interaction.user.display_name) for d in pl["tracks"]]
    await enqueue(interaction.guild, interaction.followup.send, tracks, pl["name"], interaction.channel, shuffle)


@playlist_group.command(name="show", description="Show the songs in a saved playlist")
@app_commands.describe(name="Playlist to show")
@app_commands.autocomplete(name=playlist_name_autocomplete)
async def playlist_show(interaction: discord.Interaction, name: str):
    pl = playlists.get(interaction.guild_id, name)
    if not pl:
        return await missing_playlist(interaction, name)
    tracks = [track_from_dict(d, "") for d in pl["tracks"]]
    lines = [f"**{pl['name']}**: {songs(len(tracks))}, made by <@{pl['owner_id']}>"]
    lines += [f"Follows [{s['title']}](<{s['url']}>): updated every time it's played" for s in pl.get("sources", [])]
    lines += [f"`{i}.` {t.title[:70]} ({t.length})" for i, t in enumerate(tracks[:20], 1)]  # stay under Discord's 2000 chars
    if len(tracks) > 20:
        lines.append(f"...and {len(tracks) - 20} more.")
    if not tracks:
        lines.append("It's empty. Add songs to it with `/playlist add`.")
    await interaction.response.send_message("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())


@playlist_group.command(name="list", description="List this server's saved playlists")
async def playlist_list(interaction: discord.Interaction):
    pls = sorted(playlists.guild(interaction.guild_id).values(), key=lambda p: p["name"].lower())
    if not pls:
        return await interaction.response.send_message("There are no playlists yet. Make one with `/playlist create`.")
    lines = ["**Playlists**"] + [f"**{p['name']}**: {songs(len(p['tracks']))}" for p in pls]
    await interaction.response.send_message("\n".join(lines))


@playlist_group.command(name="delete", description="Delete a saved playlist (only its creator or a server manager can)")
@app_commands.describe(name="Playlist to delete")
@app_commands.autocomplete(name=playlist_name_autocomplete)
async def playlist_delete(interaction: discord.Interaction, name: str):
    pl = playlists.get(interaction.guild_id, name)
    if not pl:
        return await missing_playlist(interaction, name)
    if interaction.user.id != pl["owner_id"] and not interaction.user.guild_permissions.manage_guild:
        return await interaction.response.send_message(
            f"Only <@{pl['owner_id']}> or a server manager can delete **{pl['name']}**.",
            ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )
    del playlists.guild(interaction.guild_id)[pl["name"].lower()]
    playlists.save()
    await interaction.response.send_message(f"Deleted the playlist **{pl['name']}**.")


bot.tree.add_command(playlist_group)


# Admins only: Discord hides these from everyone else (a server can change that in Server Settings → Integrations,
# so each command checks too).
forbidden_group = app_commands.Group(name="forbidden", description="Sounds this server never plays (admins only)",
                                     guild_only=True, default_permissions=discord.Permissions(administrator=True))


async def not_admin(interaction: discord.Interaction) -> bool:
    if interaction.user.guild_permissions.administrator:
        return False
    await interaction.response.send_message("Only server admins can change the forbidden sounds.", ephemeral=True)
    return True


async def forbidden_position_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[int]]:
    choices = [(i, f"{i}. {e['title']}") for i, e in enumerate(forbidden.guild(interaction.guild_id), 1)]
    return [app_commands.Choice(name=label[:100], value=i) for i, label in choices if current.lower() in label.lower()][:25]


@forbidden_group.command(name="add", description="Analyze a song's sound and never play it here, from any link or playlist")
@app_commands.describe(link="Link to the song (YouTube, SoundCloud, Spotify, Apple Music) or search terms")
async def forbidden_add(interaction: discord.Interaction, link: str):
    if await not_admin(interaction):
        return
    await interaction.response.defer(thinking=True)
    try:
        tracks, collection = await fetch_tracks(link, interaction.user.display_name)
    except Exception as e:
        return await interaction.followup.send(f"Couldn't load that: `{e}`")
    if collection and len(tracks) > 1:
        return await interaction.followup.send("That's a playlist. Give me one song's link.")
    track = tracks[0]
    if track.needs_match:  # Spotify/Apple Music: analyze the YouTube upload that would play
        await track.start_matching()
    guild_id = interaction.guild_id
    if entry := forbidden.known(guild_id, track):
        return await interaction.followup.send(f"**{entry['title']}** is already forbidden.")

    fingerprint = await asyncio.to_thread(fingerprint_url, track.page_url) if FINGERPRINT.available else []
    if FINGERPRINT.available and not fingerprint:
        return await interaction.followup.send(f"Couldn't get the sound of **{track.title}**, so nothing was added. "
                                               "Try again, or try another link to it.")
    if fingerprint and (entry := await asyncio.to_thread(forbidden.same_sound, guild_id, fingerprint)):
        entry["keys"] = sorted(set(entry["keys"]) | song_keys(track))
        forbidden.save()
        return await interaction.followup.send(f"That sounds like **{entry['title']}**, which is already forbidden. "
                                               "I'll skip this link too.")
    forbidden.guild(guild_id).append({
        "title": track.title, "url": track.web_url or link.strip(), "duration": track.duration,
        "added_by": interaction.user.id, "fingerprint": sound_match.pack(fingerprint) if fingerprint else None,
        "keys": sorted(song_keys(track)),
    })
    forbidden.save()
    how = ("Any upload of it that sounds the same is skipped too, also in playlists." if fingerprint else
           "This bot can't analyze sound (it needs Chromaprint: install `chromaprint`/fpcalc, or an FFmpeg built "
           "with it), so only this exact link is skipped.")
    msg = f"Forbidden **{track.title}** ({track.length}). {how}"
    player = bot.player(guild_id)
    if player.current and forbidden.known(guild_id, player.current):
        do_skip(interaction.guild)
        msg += " It was playing, so I skipped it."
    await interaction.followup.send(msg)


@forbidden_group.command(name="list", description="Show the sounds this server never plays")
async def forbidden_list(interaction: discord.Interaction):
    if await not_admin(interaction):
        return
    entries = forbidden.guild(interaction.guild_id)
    if not entries:
        return await interaction.response.send_message("Nothing is forbidden. Add a song with `/forbidden add`.",
                                                       ephemeral=True)
    lines = [f"**Forbidden sounds**: {songs(len(entries))}"]
    for i, e in enumerate(entries[:20], 1):
        length = clock(e["duration"]) if e.get("duration") else "?:??"
        sound = "" if e.get("fingerprint") else ", exact link only"
        lines.append(f"`{i}.` [{e['title'][:70]}](<{e['url']}>) ({length}{sound}), added by <@{e['added_by']}>")
    if len(entries) > 20:
        lines.append(f"...and {len(entries) - 20} more.")
    await interaction.response.send_message("\n".join(lines), ephemeral=True,
                                            allowed_mentions=discord.AllowedMentions.none())


@forbidden_group.command(name="remove", description="Allow a forbidden sound again")
@app_commands.describe(position="The sound to allow again (start typing its name or number)")
@app_commands.autocomplete(position=forbidden_position_autocomplete)
async def forbidden_remove(interaction: discord.Interaction, position: int):
    if await not_admin(interaction):
        return
    entries = forbidden.guild(interaction.guild_id)
    if not 1 <= position <= len(entries):
        return await interaction.response.send_message(
            f"Pick a number from the list (`/forbidden list`)." if entries else "Nothing is forbidden.", ephemeral=True)
    removed = entries.pop(position - 1)
    forbidden.save()
    await interaction.response.send_message(f"**{removed['title']}** can play again.")


bot.tree.add_command(forbidden_group)


@bot.tree.command(name="help", description="List the bot's commands")
async def show_help(interaction: discord.Interaction):
    lines = []
    for c in sorted(bot.tree.get_commands(), key=lambda c: c.name):
        subs = c.commands if isinstance(c, app_commands.Group) else [c]
        lines += [f"`/{s.qualified_name}` — {s.description}" for s in subs]
    await interaction.response.send_message("**Music commands**\n" + "\n".join(lines), ephemeral=True)


# Nickname commands: rename the bot to "/skip", "/play lofi", "/volume 50"... and it runs the command, then puts its
# nickname back. Only people allowed to change the bot's nickname (Manage Nicknames, with a role above the bot's)
# can do this. With View Audit Log the bot also knows who renamed it: needed for "/play" when it isn't in voice yet.
NICK_PREFIX = "/"
NICK_COMMANDS = "play <song>, shuffleplay <playlist>, skip, replay, pause, resume, stop, shuffle, loop <song|queue|off>, volume <0-200>, leave"
LOOP_WORDS = {"song": "track", "track": "track", "one": "track", "queue": "queue", "all": "queue", "off": "off"}
home_nicks: dict[int, str | None] = {}  # per server: the bot's real nickname, to put back after a command


async def who_renamed_me(guild: discord.Guild) -> discord.Member | None:
    if not guild.me.guild_permissions.view_audit_log:
        return None
    for attempt in range(2):  # the audit log entry can show up a moment after the rename
        try:
            async for entry in guild.audit_logs(limit=5, action=discord.AuditLogAction.member_update):
                recent = (discord.utils.utcnow() - entry.created_at).total_seconds() < 30
                if entry.target and entry.target.id == bot.user.id and recent:
                    return guild.get_member(entry.user.id) or entry.user
        except discord.HTTPException:
            return None
        await asyncio.sleep(1)
    return None


def nick_reply_channel(guild: discord.Guild) -> discord.abc.Messageable | None:
    """Where to answer a nickname command: the voice channel's chat if the bot is in one, else the server's main channel."""
    vc = guild.voice_client
    candidates = [vc.channel if vc else None, guild.system_channel, *guild.text_channels]
    return next((c for c in candidates if c and c.permissions_for(guild.me).send_messages), None)


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    if after.id != bot.user.id or after.nick == before.nick:
        return
    guild = after.guild
    if not (before.nick or "").startswith(NICK_PREFIX):
        home_nicks[guild.id] = before.nick
    if not (after.nick or "").startswith(NICK_PREFIX):
        return  # an ordinary rename (or our own reset): leave it alone

    command = after.nick[len(NICK_PREFIX):].strip()
    try:
        await guild.me.edit(nick=home_nicks.get(guild.id))
    except discord.HTTPException as e:
        print(f"Couldn't put my nickname back in {guild.name} (give me Change Nickname): {e!r}")

    renamer = await who_renamed_me(guild)
    channel = nick_reply_channel(guild)
    by = f"{renamer.display_name} via nickname" if renamer else "Nickname command"
    print(f"{by} in {guild.name}: {command!r}")

    async def send(msg: str):
        if channel:
            try:
                await channel.send(f"*{by}:* {msg}", allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    name, _, arg = command.partition(" ")
    name, arg = name.lower(), arg.strip()
    simple = {"skip": do_skip, "replay": do_replay, "pause": do_pause, "stop": do_stop, "shuffle": do_shuffle}
    try:
        if name in simple:
            await send(simple[name](guild))
        elif name == "resume":
            await send(await do_resume(guild, send, renamer if isinstance(renamer, discord.Member) else None))
        elif name == "leave":
            await send(await do_leave(guild))
        elif name == "volume":
            if not arg.isdigit() or not 0 <= int(arg) <= 200:
                return await send("Give a volume from 0 to 200, for example `/volume 50`.")
            await send(do_volume(guild, int(arg)))
        elif name == "loop":
            mode = LOOP_WORDS.get(arg.lower())
            if not mode:
                return await send("What should I loop? Use `/loop song`, `/loop queue` or `/loop off`.")
            bot.player(guild.id).loop = mode
            await send(LOOP_LABELS[mode] + ".")
        elif name in ("play", "shuffleplay"):
            if not arg:
                return await send(f"What should I play? For example: `/{name} never gonna give you up`.")
            renamer_voice = getattr(renamer, "voice", None)
            channel_to_join = renamer_voice.channel if renamer_voice else (guild.voice_client.channel if guild.voice_client else None)
            if channel_to_join is None:
                return await send("Join a voice channel first. (If you're in one, give me **View Audit Log** so I can see who renamed me.)")
            if await join_voice(channel_to_join, send) is None:
                return
            try:
                tracks, playlist = await fetch_tracks(arg, renamer.display_name if renamer else "nickname")
            except Exception as e:
                return await send(f"Couldn't load that: `{e}`")
            await enqueue(guild, send, tracks, playlist, channel, shuffled=name == "shuffleplay")
        else:
            await send(f"I don't know `{NICK_PREFIX}{name}`. Nickname commands: {NICK_COMMANDS}.")
    except Exception as e:
        print(f"Error in nickname command {command!r}: {e!r}")
        await send(f"Something went wrong: `{e}`")


@bot.event
async def on_voice_state_update(member: discord.Member, before, after):
    player = bot.player(member.guild.id)
    if member.id == bot.user.id and before.channel and not after.channel:
        # Disconnected by someone else (/leave and auto-leave clear the queue first, so they don't land here).
        # play_next keeps the song and its spot; remember the channel so /resume can come back to it.
        if bot.shutting_down or not (player.current or player.queue):
            return
        player.kicked_from = before.channel
        track = player.current or player.queue[0]
        print(f"Disconnected from {before.channel} in {member.guild.name}; paused {track.title!r} until /resume.")
        if player.channel:
            try:
                await player.channel.send(f"I was disconnected from {before.channel.mention}, so **{track.title}** "
                                          "is paused. Use `/resume` to bring me back.")
            except discord.HTTPException:
                pass
        return
    # Leave when everyone else has left the channel.
    vc = member.guild.voice_client
    if vc and before.channel == vc.channel and all(m.bot for m in vc.channel.members):
        bot.player(member.guild.id).reset()
        await vc.disconnect()


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("Set DISCORD_TOKEN in .env (see .env.example)")
    if not FFMPEG:
        raise SystemExit("FFmpeg not found. Install it (winget install Gyan.FFmpeg) or set FFMPEG_PATH in .env")
    bot.run(TOKEN)
