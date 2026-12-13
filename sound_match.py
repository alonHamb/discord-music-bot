"""Recognize a song by its sound, so a forbidden song is caught whichever upload of it is played.

Uses Chromaprint, the audio fingerprint behind AcoustID: FFmpeg's built-in "chromaprint" output where FFmpeg has it
(BtbN and Gyan "full" builds on Windows, Debian), otherwise the fpcalc program (Alpine: apk add chromaprint).
Both give the same fingerprints. A fingerprint is about 8 numbers per second of audio, each describing the notes
heard at that moment; two recordings of the same song give mostly the same numbers, whatever the file format,
volume or upload, while different songs agree on only about half of their bits.
"""

import array
import base64
import shutil
import subprocess
import sys

ITEMS_PER_SECOND = 11025 / 1365  # Chromaprint resamples to 11025 Hz and makes one item every 1365 samples (~8.1/s)
MATCH_BIT_ERRORS = 0.30  # same song: usually under 0.2; different songs: about 0.5
MIN_OVERLAP = 80  # items (~10 s) that must line up before a comparison counts

# Fingerprinting the sound a server wants to forbid: this much of it, at most (keeps long videos quick).
REFERENCE_SECONDS = 600


def _ffmpeg_has_chromaprint(ffmpeg: str) -> bool:
    try:
        out = subprocess.run([ffmpeg, "-hide_banner", "-h", "muxer=chromaprint"], capture_output=True, text=True,
                             timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return "Muxer chromaprint" in out


class Fingerprinter:
    """Turns raw 16-bit PCM audio into a Chromaprint fingerprint (a list of 32-bit numbers)."""

    def __init__(self, ffmpeg: str | None, fpcalc: str | None):
        self.ffmpeg = ffmpeg if ffmpeg and _ffmpeg_has_chromaprint(ffmpeg) else None
        self.fpcalc = fpcalc if not self.ffmpeg else None
        self.available = bool(self.ffmpeg or self.fpcalc)

    @property
    def name(self) -> str:
        if self.ffmpeg:
            return "FFmpeg chromaprint"
        return f"fpcalc {self.fpcalc}" if self.fpcalc else "NOT FOUND (install chromaprint)"

    def command(self, rate: int, channels: int, seconds: int) -> list[str]:
        """The command that reads s16le PCM on stdin and writes the fingerprint to stdout."""
        if self.ffmpeg:
            return [self.ffmpeg, "-loglevel", "error", "-f", "s16le", "-ar", str(rate), "-ac", str(channels),
                    "-i", "pipe:0", "-t", str(seconds), "-f", "chromaprint", "-fp_format", "raw", "pipe:1"]
        return [self.fpcalc, "-raw", "-format", "s16le", "-rate", str(rate), "-channels", str(channels),
                "-length", str(seconds), "-"]

    def parse(self, out: bytes) -> list[int]:
        if self.ffmpeg:
            items = array.array("I")
            items.frombytes(out[: len(out) // 4 * 4])
            if sys.byteorder == "big":
                items.byteswap()
            return items.tolist()
        for line in out.decode("ascii", "replace").splitlines():
            if line.startswith("FINGERPRINT="):
                return [int(x) & 0xFFFFFFFF for x in line[12:].split(",") if x.strip()]
        return []

    def from_pcm(self, pcm: bytes, rate: int, channels: int) -> list[int]:
        """Fingerprint audio already in memory (blocking: run it in a thread)."""
        seconds = len(pcm) // (2 * channels * rate) + 1
        done = subprocess.run(self.command(rate, channels, seconds), input=pcm, capture_output=True, timeout=120)
        return self.parse(done.stdout)

    def from_stream(self, stream, rate: int, channels: int, seconds: int) -> list[int]:
        """Fingerprint audio read from a pipe (blocking: run it in a thread)."""
        done = subprocess.run(self.command(rate, channels, seconds), stdin=stream, capture_output=True, timeout=900)
        return self.parse(done.stdout)


def find_fpcalc() -> str | None:
    return shutil.which("fpcalc")


def bit_errors(query: list[int], reference: list[int]) -> tuple[float, float]:
    """How differently `query` sounds from the closest-matching stretch of `reference`.

    Returns (share of differing bits at the best alignment, where in `reference` that is, in seconds). The query can
    start anywhere in the reference (a song resumed partway, a video with a longer intro), so every alignment that
    overlaps by at least MIN_OVERLAP items is tried; candidate alignments come from items that agree exactly (which
    plenty of them do for the same recording), so this stays fast even for long songs.
    """
    if not query or not reference:
        return 1.0, 0.0
    need = min(MIN_OVERLAP, len(query), len(reference))
    # Exact agreement on the top 20 bits votes for an alignment: reference item j ~ query item i -> offset j - i.
    positions: dict[int, list[int]] = {}
    for j, item in enumerate(reference):
        positions.setdefault(item >> 12, []).append(j)
    votes: dict[int, int] = {}
    for i, item in enumerate(query):
        for j in positions.get(item >> 12, ()):
            votes[j - i] = votes.get(j - i, 0) + 1
    candidates = {o + d for o, _ in sorted(votes.items(), key=lambda v: -v[1])[:8] for d in (-2, -1, 0, 1, 2)}
    candidates.add(0)

    best, best_offset = 1.0, 0
    for offset in candidates:
        lo, hi = max(0, -offset), min(len(query), len(reference) - offset)
        if hi - lo < need:
            continue
        errors = sum((query[i] ^ reference[i + offset]).bit_count() for i in range(lo, hi))
        share = errors / (32 * (hi - lo))
        if share < best:
            best, best_offset = share, offset
    return best, best_offset / ITEMS_PER_SECOND


def same_song(query: list[int], reference: list[int]) -> bool:
    return bit_errors(query, reference)[0] <= MATCH_BIT_ERRORS


def pack(items: list[int]) -> str:
    """A fingerprint as compact text for JSON (base64 of little-endian 32-bit numbers)."""
    data = array.array("I", items)
    if sys.byteorder == "big":
        data.byteswap()
    return base64.b64encode(data.tobytes()).decode("ascii")


def unpack(text: str) -> list[int]:
    data = array.array("I")
    data.frombytes(base64.b64decode(text))
    if sys.byteorder == "big":
        data.byteswap()
    return data.tolist()
