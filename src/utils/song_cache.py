"""
Local Suno audio cache: songs/{uuid}.mp3

Discord uploads are renamed to the Suno clip UUID so metadata from the
clip API stays aligned with the playable file on disk.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

import discord

logger = logging.getLogger(__name__)

SONGS_DIR = Path(os.getenv("SUNO_SONGS_DIR", "songs"))
MIN_CACHE_BYTES = int(os.getenv("SUNO_SONG_CACHE_MIN_BYTES", "20000"))
# Soft cap below Discord's typical upload limit; Discord enforces the hard cap.
MAX_UPLOAD_BYTES = int(os.getenv("SUNO_SONG_CACHE_MAX_BYTES", str(25 * 1024 * 1024)))

_UUID_RE = re.compile(
    r"(?:^|/)([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)

_AUDIO_EXTS = {".mp3", ".m4a", ".wav", ".ogg", ".flac", ".aac", ".opus", ".webm"}
_AUDIO_CONTENT_TYPES = {
    "audio/mpeg",
    "audio/mp3",
    "audio/mp4",
    "audio/m4a",
    "audio/x-m4a",
    "audio/wav",
    "audio/x-wav",
    "audio/ogg",
    "audio/flac",
    "audio/aac",
    "audio/opus",
    "audio/webm",
    "application/octet-stream",  # Discord sometimes sends this for mp3
}


class SongCacheError(ValueError):
    """User-facing cache / upload error."""


def local_path_for(uuid: str) -> Path:
    return SONGS_DIR / f"{uuid}.mp3"


def extract_uuid(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    text = str(value).strip()
    if re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
        text,
    ):
        return text.lower()
    m = _UUID_RE.search(text)
    return m.group(1).lower() if m else None


def is_cached(uuid: str) -> bool:
    path = local_path_for(uuid)
    try:
        return path.is_file() and path.stat().st_size >= MIN_CACHE_BYTES
    except OSError:
        return False


def cached_path_str(uuid: str) -> Optional[str]:
    if is_cached(uuid):
        return str(local_path_for(uuid))
    return None


def list_cached_uuids() -> list[str]:
    """UUIDs that already have a valid songs/{uuid}.mp3 on disk."""
    try:
        if not SONGS_DIR.is_dir():
            return []
        found: list[str] = []
        for path in SONGS_DIR.glob("*.mp3"):
            uid = extract_uuid(path.stem)
            if uid and is_cached(uid):
                found.append(uid)
        return found
    except OSError:
        return []


def uuid_from_song(song: dict) -> Optional[str]:
    for key in ("song_id", "id", "suno_url", "_original_url", "url", "video_url", "page", "page_url"):
        uid = extract_uuid(song.get(key) if isinstance(song, dict) else None)
        if uid:
            return uid
    return None


def attachment_from_message(message) -> Optional[discord.Attachment]:
    """First audio attachment on a prefix-command message, if any."""
    if message is None:
        return None
    for att in getattr(message, "attachments", None) or []:
        name = (att.filename or "").lower()
        ctype = (att.content_type or "").lower()
        if Path(name).suffix in _AUDIO_EXTS or ctype.startswith("audio/"):
            return att
    return None


async def ensure_suno_mp3(
    uuid: str,
    file: Optional[discord.Attachment],
    *,
    command_hint: str = "/play",
) -> str:
    """
    Save `file` if given, then require songs/{uuid}.mp3 to exist.

    Returns the local path string. Raises SongCacheError if the track is
    still missing after an optional upload.
    """
    uid = extract_uuid(uuid)
    if not uid:
        raise SongCacheError("Invalid Suno song id.")

    if file is not None:
        await save_attachment(uid, file)

    local = cached_path_str(uid)
    if local:
        return local

    raise SongCacheError(
        "Suno no longer allows direct streaming.\n\n"
        f"Use **`{command_hint}`**, paste the Suno link, and **upload the MP3** "
        "(download it from Suno first). "
        "It will be saved as `songs/{uuid}.mp3` and reused next time."
    )


def looks_like_suno(value_or_song) -> bool:
    if isinstance(value_or_song, dict):
        hay = " ".join(
            str(value_or_song.get(k) or "")
            for k in ("suno_url", "url", "_original_url", "video_url", "page", "page_url")
        ).lower()
        return (
            "suno.com" in hay
            or "suno.ai" in hay
            or "studio-api" in hay
            or hay.startswith("songs/")
            or bool(value_or_song.get("suno_url"))
        )
    text = str(value_or_song or "").lower()
    return "suno.com" in text or "suno.ai" in text or "studio-api" in text


def _sniff_ext(data: bytes) -> str:
    if len(data) >= 3 and data[:3] == b"ID3":
        return ".mp3"
    if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
        return ".mp3"
    if len(data) >= 4 and data[:4] == b"fLaC":
        return ".flac"
    if len(data) >= 4 and data[:4] == b"OggS":
        return ".ogg"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return ".m4a"
    if len(data) >= 4 and data[:4] == b"RIFF":
        return ".wav"
    return ".bin"


def _ffmpeg_to_mp3(src: Path, dest: Path) -> None:
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(src),
        "-vn",
        "-codec:a",
        "libmp3lame",
        "-q:a",
        "2",
        str(dest),
    ]
    subprocess.run(cmd, check=True, timeout=180, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _write_mp3_atomic(data: bytes, dest: Path) -> Path:
    SONGS_DIR.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    ext = _sniff_ext(data)
    try:
        if ext == ".mp3":
            part.write_bytes(data)
        else:
            with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
                tmp.write(data)
                tmp_path = Path(tmp.name)
            try:
                _ffmpeg_to_mp3(tmp_path, part)
            finally:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

        if not part.is_file() or part.stat().st_size < MIN_CACHE_BYTES:
            raise SongCacheError(
                f"Saved audio looks too small ({part.stat().st_size if part.is_file() else 0} bytes)."
            )
        os.replace(part, dest)
        return dest
    except SongCacheError:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    except Exception as e:
        try:
            part.unlink(missing_ok=True)
        except OSError:
            pass
        raise SongCacheError(f"Failed to store audio as MP3: {e}") from e


def _attachment_looks_audio(attachment: discord.Attachment) -> bool:
    name = (attachment.filename or "").lower()
    ext = Path(name).suffix
    ctype = (attachment.content_type or "").split(";")[0].strip().lower()
    if ext in _AUDIO_EXTS:
        return True
    if ctype in _AUDIO_CONTENT_TYPES or ctype.startswith("audio/"):
        return True
    return False


async def save_attachment(uuid: str, attachment: discord.Attachment) -> Path:
    """
    Download a Discord attachment and store it as songs/{uuid}.mp3.
    Non-mp3 audio is converted with ffmpeg.
    """
    uid = extract_uuid(uuid)
    if not uid:
        raise SongCacheError("Invalid Suno song id.")

    if attachment.size and attachment.size > MAX_UPLOAD_BYTES:
        raise SongCacheError(
            f"File is too large ({attachment.size // (1024 * 1024)}MB). "
            f"Max is {MAX_UPLOAD_BYTES // (1024 * 1024)}MB."
        )

    if not _attachment_looks_audio(attachment):
        raise SongCacheError(
            f"`{attachment.filename}` does not look like an audio file. "
            "Please upload an MP3 (or M4A/WAV/OGG/FLAC)."
        )

    dest = local_path_for(uid)
    SONGS_DIR.mkdir(parents=True, exist_ok=True)

    # Download to a temp file first (streamed by discord.py).
    suffix = Path(attachment.filename or "upload.bin").suffix or ".bin"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp_path = Path(tmp.name)

    try:
        await attachment.save(fp=tmp_path)
        data = tmp_path.read_bytes()
        if len(data) < MIN_CACHE_BYTES:
            raise SongCacheError("Uploaded file is too small to be a song.")
        path = _write_mp3_atomic(data, dest)
        logger.info(
            "[song_cache] saved %s (%d bytes) from %s",
            path,
            path.stat().st_size,
            attachment.filename,
        )
        return path
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
