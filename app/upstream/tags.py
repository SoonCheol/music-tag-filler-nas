"""Tag reading, writing, backup and undo for mp3 / flac / m4a / ogg (mutagen).

Nothing here touches a file until write_file() or restore_backup() is
called. Before the first write, make_backup() stores the original tags AND
the raw bytes of the file's non-audio regions in <file>.tagbak.json, so
undo can rebuild the original file byte for byte. If the layout of the
file is not understood, the backup still holds the tag values and undo
falls back to rewriting those.
"""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import io
import json
import os
import re
import struct
import time
import zlib

import mutagen
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TRCK, TSO2, TSOP, TXXX, UFID, USLT, SYLT, ID3NoHeaderError
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
from mutagen.ogg import OggPage
from mutagen.oggvorbis import OggVorbis
from mutagen.oggopus import OggOpus

FORMATS = {".mp3": "MP3", ".flac": "FLAC", ".m4a": "M4A", ".ogg": "OGG", ".opus": "OPUS"}
SUPPORTED_EXTS = tuple(FORMATS)
FIELDS = ("title", "artist", "album", "album_artist", "year", "track", "genre")
BACKUP_SUFFIX = ".tagbak.json"
BACKUP_VERSION = 1
COVER_MAX_PX_DEFAULT = 1000
COVER_JPEG_QUALITY = 85
COVER_KEEP_LIMIT = 5 * 1024 * 1024  # larger covers are always re-encoded


class UnsupportedFile(Exception):
    pass


class FileLocked(Exception):
    """Read-only, in use, or otherwise not writable."""


class NoBackup(Exception):
    pass


class BrokenBackup(Exception):
    """An existing <file>.tagbak.json cannot be read: saving over it would leave no way back."""


class RenameFailed(FileLocked):
    """The file (with its backup) could not be renamed. ``backup`` is where the backup is now."""

    def __init__(self, path: str, backup: str) -> None:
        super().__init__(path)
        self.backup = backup


@dataclasses.dataclass
class Tags:
    title: str = ""
    artist: str = ""
    album: str = ""
    album_artist: str = ""
    year: str = ""
    track: str = ""
    genre: str = ""

    def as_dict(self) -> dict[str, str]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Tags":
        return cls(**{f: str(data.get(f) or "") for f in FIELDS})

    def is_empty(self) -> bool:
        return not (self.title or self.artist)


@dataclasses.dataclass
class Ids:
    """Identity of the artist, album and recording, written next to the display
    names so that a library organiser can group the same artist written in kanji,
    with or without a space, or romanised, by ID instead of by spelling. Tag
    names follow MusicBrainz Picard so other tools read them."""
    mb_artist_ids: list[str] = dataclasses.field(default_factory=list)
    mb_album_artist_ids: list[str] = dataclasses.field(default_factory=list)
    mb_album_id: str = ""  # release
    mb_recording_id: str = ""
    artist_sort: str = ""  # MusicBrainz sort-name, e.g. "Okada, Yukiko"
    album_artist_sort: str = ""
    itunes_artist_id: str = ""

    def as_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Ids":
        def lst(key: str) -> list[str]:
            value = data.get(key)
            return [str(v) for v in value if v] if isinstance(value, list) else []

        return cls(lst("mb_artist_ids"), lst("mb_album_artist_ids"), str(data.get("mb_album_id") or ""),
                   str(data.get("mb_recording_id") or ""), str(data.get("artist_sort") or ""),
                   str(data.get("album_artist_sort") or ""), str(data.get("itunes_artist_id") or ""))

    def is_empty(self) -> bool:
        return not any(dataclasses.astuple(self))

    def merged_over(self, base: "Ids") -> "Ids":
        """These values where present, the file's existing ones elsewhere."""
        return Ids(**{f.name: getattr(self, f.name) or getattr(base, f.name) for f in dataclasses.fields(self)})


@dataclasses.dataclass
class FileInfo:
    path: str
    fmt: str
    length: float  # seconds
    bitrate: int  # kbps
    sample_rate: int
    tags: Tags
    cover: bytes | None
    cover_mime: str
    ids: Ids = dataclasses.field(default_factory=Ids)
    lyrics: str = ""  # unsynced lyrics (USLT / LYRICS / ©lyr), "" when the file has none
    synced: list = dataclasses.field(default_factory=list)


# ------------------------------------------------------------------ files
def format_of(path: str) -> str | None:
    return FORMATS.get(os.path.splitext(path)[1].lower())


def collect_files(paths: list[str], recurse: bool = True) -> list[str]:
    """Expand folders, keep supported extensions, drop duplicates, keep order."""
    out: list[str] = []
    seen: set[str] = set()

    def add(p: str) -> None:
        key = os.path.normcase(os.path.abspath(p))
        if key not in seen and format_of(p):
            seen.add(key)
            out.append(os.path.abspath(p))

    for p in paths:
        if os.path.isdir(p):
            if recurse:
                for root, dirs, files in os.walk(p):
                    dirs.sort()
                    for name in sorted(files):
                        add(os.path.join(root, name))
            else:
                for name in sorted(os.listdir(p)):
                    full = os.path.join(p, name)
                    if os.path.isfile(full):
                        add(full)
        elif os.path.isfile(p):
            add(p)
    return out


def _open(path: str):
    fmt = format_of(path)
    if fmt is None:
        raise UnsupportedFile(path)
    try:
        if fmt == "MP3":
            return fmt, MP3(path)
        if fmt == "FLAC":
            return fmt, FLAC(path)
        if fmt == "M4A":
            return fmt, MP4(path)
        try:
            with open(path, "rb") as stream:
                codec = _ogg_codec(stream)
        except ValueError as exc:
            raise UnsupportedFile(f"{path}: {exc}") from exc
        if fmt == "OPUS" and codec != "OPUS":
            raise UnsupportedFile(f"{path}: not Ogg Opus")
        return ("OPUS", OggOpus(path)) if codec == "OPUS" else ("OGG", OggVorbis(path))
    except PermissionError as exc:
        raise FileLocked(path) from exc
    except mutagen.MutagenError as exc:
        # mutagen wraps the OSError it hit while opening; a locked file is not a bad file
        if _is_permission_error(exc):
            raise FileLocked(path) from exc
        raise UnsupportedFile(f"{path}: {exc}") from exc


def _is_permission_error(exc: BaseException) -> bool:
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, OSError) and cur.errno in (13, 30):
            return True
        inner = cur.args[0] if cur.args else None
        if isinstance(inner, OSError) and inner.errno in (13, 30):
            return True
        cur = cur.__cause__ or cur.__context__
    return "Errno 13" in str(exc) or "Permission denied" in str(exc)


def read_file(path: str) -> FileInfo:
    fmt, audio = _open(path)
    info = audio.info
    length = float(getattr(info, "length", 0.0) or 0.0)
    bitrate = int(round((getattr(info, "bitrate", 0) or 0) / 1000))
    rate = 48000 if fmt == "OPUS" else int(getattr(info, "sample_rate", 0) or 0)
    if fmt == "MP3":
        tags, cover, mime = _read_id3(audio.tags)
    elif fmt == "FLAC":
        tags, cover, mime = _read_vorbis(audio.tags)
        pic = _front_picture(audio.pictures)
        if pic is not None:
            cover, mime = pic.data, pic.mime
    elif fmt == "M4A":
        tags, cover, mime = _read_mp4(audio.tags)
    else:
        tags, cover, mime = _read_vorbis(audio.tags)
        cover, mime = _read_vorbis_picture(audio.tags) if cover is None else (cover, mime)
    return FileInfo(os.path.abspath(path), fmt, length, bitrate, rate, tags, cover, mime, _read_ids(fmt, audio.tags),
                    _read_lyrics(fmt, audio.tags), _read_synced(fmt, audio.tags))


def _read_synced(fmt, tg):
    if fmt != "MP3" or tg is None:
        return []
    return [(str(text), int(ms)) for frame in tg.getall("SYLT") if frame.format == 2 for text, ms in frame.text]


# ------------------------------------------------------------------ lyrics
# Written: USLT (mp3), LYRICS (flac/ogg), ©lyr (m4a). Read: also UNSYNCEDLYRICS,
# which Mp3tag and MediaMonkey write, so a file with lyrics from them counts as having lyrics.
_VORBIS_LYRICS_KEYS = ("lyrics", "unsyncedlyrics", "unsynced lyrics")


def _read_lyrics(fmt: str, tg) -> str:
    if tg is None:
        return ""
    try:
        if fmt == "MP3":
            for frame in tg.getall("USLT"):
                if str(frame.text).strip():
                    return str(frame.text)
            return ""
        if fmt == "M4A":
            value = tg.get("\xa9lyr")
            return str(value[0]) if value and str(value[0]).strip() else ""
        for key in _VORBIS_LYRICS_KEYS:
            value = tg.get(key)
            if value and str(value[0]).strip():
                return str(value[0])
    except (KeyError, IndexError, TypeError, ValueError):
        return ""
    return ""


def read_lyrics(path: str) -> str:
    """The lyrics text, read when it is shown, like read_cover()."""
    return read_file(path).lyrics


def _set_lyrics(fmt: str, tg, lyrics: str | None) -> None:
    """None: leave the file's lyrics alone. "": remove them. Text: replace them."""
    if lyrics is None:
        return
    text = lyrics.replace("\r\n", "\n").strip()
    if fmt == "MP3":
        tg.delall("USLT")
        if text:
            tg.add(USLT(encoding=3, lang="und", desc="", text=text))
    elif fmt == "M4A":
        if "\xa9lyr" in tg:
            del tg["\xa9lyr"]
        if text:
            tg["\xa9lyr"] = [text]
    else:
        for key in _VORBIS_LYRICS_KEYS:
            if key in tg:
                del tg[key]
        if text:
            tg["lyrics"] = [text]


# ------------------------------------------------------------------ identifiers
MB_UFID_OWNER = "http://musicbrainz.org"
_TXXX_ARTIST = "MusicBrainz Artist Id"
_TXXX_ALBUM_ARTIST = "MusicBrainz Album Artist Id"
_TXXX_ALBUM = "MusicBrainz Album Id"
_TXXX_ITUNES_ARTIST = "iTunes Artist Id"
_MP4_FREE = "----:com.apple.iTunes:"


def _split_ids(values) -> list[str]:
    out: list[str] = []
    for v in values or []:
        out.extend(p.strip() for p in str(v).replace(";", "/").split("/") if p.strip())
    return out


def _read_ids(fmt: str, tg) -> Ids:
    if tg is None:
        return Ids()
    if fmt == "MP3":
        txxx = {f.desc: list(f.text) for f in tg.getall("TXXX")}
        rec = ""
        for f in tg.getall("UFID"):
            if f.owner == MB_UFID_OWNER:
                rec = bytes(f.data).decode("ascii", "replace")
        return Ids(_split_ids(txxx.get(_TXXX_ARTIST)), _split_ids(txxx.get(_TXXX_ALBUM_ARTIST)),
                   "".join(_split_ids(txxx.get(_TXXX_ALBUM))[:1]), rec, _text(tg.get("TSOP")), _text(tg.get("TSO2")),
                   "".join(_split_ids(txxx.get(_TXXX_ITUNES_ARTIST))[:1]))
    if fmt == "M4A":
        def free(name: str) -> list[str]:
            return [bytes(v).decode("utf-8", "replace") for v in tg.get(_MP4_FREE + name) or []]

        def plain(key: str) -> str:
            v = tg.get(key)
            return str(v[0]) if v else ""

        return Ids(free(_TXXX_ARTIST), free(_TXXX_ALBUM_ARTIST), "".join(free(_TXXX_ALBUM)[:1]),
                   "".join(free("MusicBrainz Track Id")[:1]), plain("soar"), plain("soaa"),
                   "".join(free(_TXXX_ITUNES_ARTIST)[:1]))
    # Vorbis comments (FLAC, OGG)
    def many(key: str) -> list[str]:
        return [str(v) for v in tg.get(key) or [] if v]

    return Ids(many("musicbrainz_artistid"), many("musicbrainz_albumartistid"), _first(tg, "musicbrainz_albumid"),
               _first(tg, "musicbrainz_trackid"), _first(tg, "artistsort"), _first(tg, "albumartistsort"),
               _first(tg, "itunes_artistid"))


def _set_ids_id3(id3: ID3, ids: Ids) -> None:
    """Write the whole identity set after any required version conversion."""
    def txxx(desc: str, values: list[str]) -> None:
        id3.delall("TXXX:" + desc)
        if values:
            id3.add(TXXX(encoding=1, desc=desc, text=["/".join(values)]))

    txxx(_TXXX_ARTIST, ids.mb_artist_ids)
    txxx(_TXXX_ALBUM_ARTIST, ids.mb_album_artist_ids)
    txxx(_TXXX_ALBUM, [ids.mb_album_id] if ids.mb_album_id else [])
    txxx(_TXXX_ITUNES_ARTIST, [ids.itunes_artist_id] if ids.itunes_artist_id else [])
    id3.delall("UFID:" + MB_UFID_OWNER)
    if ids.mb_recording_id:  # the recording ID lives in UFID, as Picard and beets expect
        id3.add(UFID(owner=MB_UFID_OWNER, data=ids.mb_recording_id.encode("ascii", "ignore")))
    for key, cls, value in (("TSOP", TSOP, ids.artist_sort), ("TSO2", TSO2, ids.album_artist_sort)):
        id3.delall(key)
        if value:
            id3.add(cls(encoding=1, text=[value]))


def _set_ids_vorbis(vc, ids: Ids) -> None:
    mapping = {
        "musicbrainz_artistid": ids.mb_artist_ids, "musicbrainz_albumartistid": ids.mb_album_artist_ids,
        "musicbrainz_albumid": [ids.mb_album_id], "musicbrainz_trackid": [ids.mb_recording_id],
        "artistsort": [ids.artist_sort], "albumartistsort": [ids.album_artist_sort],
        "itunes_artistid": [ids.itunes_artist_id],
    }
    for key, values in mapping.items():
        values = [v for v in values if v]
        if key in vc:
            del vc[key]
        if values:
            vc[key] = values


def _set_ids_mp4(tg, ids: Ids) -> None:
    free = {
        _TXXX_ARTIST: ids.mb_artist_ids, _TXXX_ALBUM_ARTIST: ids.mb_album_artist_ids,
        _TXXX_ALBUM: [ids.mb_album_id], "MusicBrainz Track Id": [ids.mb_recording_id],
        _TXXX_ITUNES_ARTIST: [ids.itunes_artist_id],
    }
    for name, values in free.items():
        key = _MP4_FREE + name
        values = [v for v in values if v]
        if key in tg:
            del tg[key]
        if values:
            tg[key] = [MP4FreeForm(v.encode("utf-8")) for v in values]
    for key, value in (("soar", ids.artist_sort), ("soaa", ids.album_artist_sort)):
        if key in tg:
            del tg[key]
        if value:
            tg[key] = [value]


def _final_ids(fmt: str, tg, ids: "Ids | None", replace: bool) -> Ids:
    """What the file should hold after this write: the given set as is (replace,
    used by undo), or merged over what the file already has."""
    existing = _read_ids(fmt, tg)
    if ids is None:
        return existing
    return ids if replace else ids.merged_over(existing)


def read_cover(path: str) -> tuple[bytes | None, str]:
    """Just the front cover, read when it is needed for display or saving, so a
    long file list does not keep every cover's bytes in memory."""
    info = read_file(path)
    return info.cover, info.cover_mime


def _text(frame) -> str:
    try:
        return str(frame.text[0]) if frame is not None and frame.text else ""
    except (AttributeError, IndexError):
        return ""


def _read_id3(id3) -> tuple[Tags, bytes | None, str]:
    if id3 is None:
        return Tags(), None, ""
    tags = Tags(
        title=_text(id3.get("TIT2")),
        artist=_text(id3.get("TPE1")),
        album=_text(id3.get("TALB")),
        album_artist=_text(id3.get("TPE2")),
        year=_text(id3.get("TDRC")) or _text(id3.get("TYER")),
        track=_text(id3.get("TRCK")),
        genre=_text(id3.get("TCON")),
    )
    # some rips carry several front covers; show the front one with the most pixels (largest data)
    pics = [f for f in id3.values() if f.FrameID == "APIC"]
    pics.sort(key=lambda f: (0 if getattr(f, "type", 0) == 3 else 1, -len(f.data or b"")))
    if pics:
        return tags, bytes(pics[0].data), str(pics[0].mime or "")
    return tags, None, ""


def _first(vc, key: str) -> str:
    try:
        values = vc.get(key) if vc is not None else None
        return str(values[0]) if values else ""
    except (KeyError, IndexError, TypeError):
        return ""


def _read_vorbis(vc) -> tuple[Tags, bytes | None, str]:
    tags = Tags(
        title=_first(vc, "title"),
        artist=_first(vc, "artist"),
        album=_first(vc, "album"),
        album_artist=_first(vc, "albumartist"),
        year=_first(vc, "date"),
        track=_first(vc, "tracknumber"),
        genre=_first(vc, "genre"),
    )
    return tags, None, ""


def _read_vorbis_picture(vc) -> tuple[bytes | None, str]:
    for b64 in (vc.get("metadata_block_picture") or []) if vc is not None else []:
        try:
            pic = Picture(base64.b64decode(b64))
        except Exception:
            continue
        if pic.data:
            return bytes(pic.data), str(pic.mime or "")
    return None, ""


def _front_picture(pictures) -> Picture | None:
    if not pictures:
        return None
    return sorted(pictures, key=lambda p: 0 if p.type == 3 else 1)[0]


def _read_mp4(mp4) -> tuple[Tags, bytes | None, str]:
    if mp4 is None:
        return Tags(), None, ""

    def s(key: str) -> str:
        v = mp4.get(key)
        return str(v[0]) if v else ""

    track = ""
    trkn = mp4.get("trkn")
    if trkn and isinstance(trkn[0], (tuple, list)) and trkn[0]:
        n, total = (list(trkn[0]) + [0, 0])[:2]
        track = f"{n}/{total}" if total else str(n) if n else ""
    tags = Tags(
        title=s("\xa9nam"), artist=s("\xa9ART"), album=s("\xa9alb"), album_artist=s("aART"),
        year=s("\xa9day"), track=track, genre=s("\xa9gen"),
    )
    covr = mp4.get("covr")
    if covr:
        fmt = getattr(covr[0], "imageformat", MP4Cover.FORMAT_JPEG)
        return tags, bytes(covr[0]), "image/png" if fmt == MP4Cover.FORMAT_PNG else "image/jpeg"
    return tags, None, ""


# ------------------------------------------------------------------ writing
def write_file(path: str, tags: Tags, cover: bytes | None = None, cover_mime: str = "image/jpeg",
               ids: Ids | None = None, replace_ids: bool = False, lyrics: str | None = None, fields: set[str] | None = None, synced: str | None = None) -> None:
    """Write the seven text fields; replace the cover when `cover` is given.
    Empty text fields are removed from the file. `ids` adds the identity tags
    (kept as they are when None); replace_ids makes the file hold exactly `ids`.
    `fields`: None writes all text fields; a set updates only those named fields.
    `lyrics`: None keeps the file's lyrics, "" removes them, text replaces them."""
    # No delete semantics: missing/empty data always preserves all embedded pictures.
    if cover is None or cover == b"" or cover == "":
        cover = None
    else:
        from PIL import Image
        with Image.open(io.BytesIO(cover)) as image:
            image.verify()
    fmt, audio = _open(path)
    try:
        if fmt == "MP3":
            _write_id3(audio, tags, cover, cover_mime, ids, replace_ids, lyrics, fields, synced)
        elif fmt == "FLAC":
            _write_flac(audio, tags, cover, cover_mime, ids, replace_ids, lyrics, fields)
        elif fmt == "M4A":
            _write_mp4(audio, tags, cover, cover_mime, ids, replace_ids, lyrics, fields)
        else:
            _write_ogg(audio, tags, cover, cover_mime, ids, replace_ids, lyrics, fields)
    except PermissionError as exc:
        raise FileLocked(path) from exc
    except OSError as exc:
        if getattr(exc, "winerror", None) in (5, 32, 33) or exc.errno in (13, 30):
            raise FileLocked(path) from exc
        raise
    except mutagen.MutagenError as exc:
        raise FileLocked(f"{path}: {exc}") from exc


def _write_id3(mp3: MP3, tags: Tags, cover: bytes | None, mime: str, ids: Ids | None = None,
               replace_ids: bool = False, lyrics: str | None = None, fields: set[str] | None = None, synced: str | None = None) -> None:
    version = 3 if mp3.tags is not None and mp3.tags.version[:2] == (2, 3) else 4
    if mp3.tags is None:
        mp3.add_tags()
    id3: ID3 = mp3.tags
    final_ids = _final_ids("MP3", id3, ids, replace_ids)
    frames = {
        "TIT2": (TIT2, tags.title), "TPE1": (TPE1, tags.artist), "TALB": (TALB, tags.album),
        "TPE2": (TPE2, tags.album_artist), "TDRC": (TDRC, tags.year), "TRCK": (TRCK, tags.track),
        "TCON": (TCON, tags.genre),
    }
    field_names = dict(zip(frames, ("title", "artist", "album", "album_artist", "year", "track", "genre")))
    for key, (cls, value) in frames.items():
        if fields is not None and field_names[key] not in fields:
            continue
        id3.delall(key)
        if value:
            id3.add(cls(encoding=3, text=[value]))
    if fields is None or "year" in fields:
        id3.delall("TYER")  # TDRC becomes TYER when converting to v2.3
    if cover is not None:
        id3.delall("APIC")
        id3.add(APIC(encoding=0, mime=mime, type=3, desc="Cover", data=cover))
    _set_lyrics("MP3", id3, lyrics)
    if synced:
        from .search_lyrics import synced_lines
        lines = synced_lines(synced)
        if lines:
            id3.delall("SYLT")
            id3.add(SYLT(encoding=1, lang="und", format=2, type=1, desc="LRCLIB", text=lines))
    preserved_sort = [frame for key in ("TSOP", "TSO2") for frame in id3.getall(key)] if ids is None else []
    if version == 3:
        id3.update_to_v23()
    if ids is not None:
        _set_ids_id3(id3, final_ids)
    else:
        # v2.3 conversion removes these existing sort frames: retain their original objects.
        for frame in preserved_sort:
            id3.add(frame)
    # Null separators retain existing multi-value v2.3 text without joining it.
    mp3.save(v2_version=version, v1=1, v23_sep=None)


def id3_preserved_frames(path: str, fields: set[str], *, cover=False,
                         lyrics=False, synced=False, ids=False):
    """Compare decoded frame payloads, allowing only serialization encoding changes.

    Mutagen normalizes v2.2/v2.3 frames to v2.4 on read. Comparing that same
    representation on both sides avoids version-specific date frame aliases.
    Lists remain lists: losing or joining an unselected text value fails.
    """
    import copy
    audio = MP3(path)
    if audio.tags is None:
        return {}, []
    excluded = {key for field, key in {
        "title": "TIT2", "artist": "TPE1", "album": "TALB",
        "album_artist": "TPE2", "year": "TDRC", "track": "TRCK",
        "genre": "TCON"}.items() if field in fields}
    excluded.update(key for key, changed in (("APIC", cover), ("USLT", lyrics),
                                            ("SYLT", synced)) if changed)
    identity_keys = {"TXXX:" + name for name in (
        _TXXX_ARTIST, _TXXX_ALBUM_ARTIST, _TXXX_ALBUM, _TXXX_ITUNES_ARTIST)}
    identity_keys.update({"UFID:http://musicbrainz.org", "TSOP", "TSO2"})
    result = {}
    for key, frame in audio.tags.items():
        if frame.FrameID in excluded or (ids and key in identity_keys):
            continue
        payload = copy.deepcopy(vars(frame))
        payload.pop("encoding", None)
        result[key] = payload
    return result, list(audio.tags.unknown_frames)


def _vorbis_set(vc, tags: Tags, fields: set[str] | None = None) -> None:
    mapping = {
        "title": tags.title, "artist": tags.artist, "album": tags.album, "albumartist": tags.album_artist,
        "date": tags.year, "tracknumber": tags.track, "genre": tags.genre,
    }
    field_names = {"albumartist": "album_artist", "date": "year", "tracknumber": "track"}
    for key, value in mapping.items():
        if fields is not None and field_names.get(key, key) not in fields:
            continue
        if key in vc:
            del vc[key]
        if value:
            vc[key] = [value]


def _picture(cover: bytes, mime: str) -> Picture:
    pic = Picture()
    pic.type = 3
    pic.mime = mime
    pic.desc = "Cover"
    pic.data = cover
    try:
        from PIL import Image

        with Image.open(io.BytesIO(cover)) as im:
            pic.width, pic.height = im.size
            pic.depth = 24 if im.mode in ("RGB", "YCbCr") else 32 if im.mode == "RGBA" else 8
    except Exception:
        pass
    return pic


def _write_flac(flac: FLAC, tags: Tags, cover: bytes | None, mime: str, ids: Ids | None = None,
                replace_ids: bool = False, lyrics: str | None = None, fields: set[str] | None = None) -> None:
    if flac.tags is None:
        flac.add_tags()
    _vorbis_set(flac.tags, tags, fields)
    _set_lyrics("FLAC", flac.tags, lyrics)
    if ids is not None:
        _set_ids_vorbis(flac.tags, _final_ids("FLAC", flac.tags, ids, replace_ids))
    if cover is not None:
        flac.clear_pictures()
        flac.add_picture(_picture(cover, mime))
    flac.save()


def _write_ogg(ogg: OggVorbis | OggOpus, tags: Tags, cover: bytes | None, mime: str, ids: Ids | None = None,
               replace_ids: bool = False, lyrics: str | None = None, fields: set[str] | None = None) -> None:
    if ogg.tags is None:
        ogg.add_tags()
    _vorbis_set(ogg.tags, tags, fields)
    _set_lyrics("OGG", ogg.tags, lyrics)
    if ids is not None:
        _set_ids_vorbis(ogg.tags, _final_ids("OGG", ogg.tags, ids, replace_ids))
    if cover is not None:
        if "metadata_block_picture" in ogg.tags:
            del ogg.tags["metadata_block_picture"]
        ogg.tags["metadata_block_picture"] = [base64.b64encode(_picture(cover, mime).write()).decode("ascii")]
    ogg.save()


def _write_mp4(mp4: MP4, tags: Tags, cover: bytes | None, mime: str, ids: Ids | None = None,
               replace_ids: bool = False, lyrics: str | None = None, fields: set[str] | None = None) -> None:
    if mp4.tags is None:
        mp4.add_tags()
    _set_lyrics("M4A", mp4.tags, lyrics)
    if ids is not None:
        _set_ids_mp4(mp4.tags, _final_ids("M4A", mp4.tags, ids, replace_ids))
    mapping = {
        "\xa9nam": tags.title, "\xa9ART": tags.artist, "\xa9alb": tags.album, "aART": tags.album_artist,
        "\xa9day": tags.year, "\xa9gen": tags.genre,
    }
    field_names = dict(zip(mapping, ("title", "artist", "album", "album_artist", "year", "genre")))
    for key, value in mapping.items():
        if fields is not None and field_names[key] not in fields:
            continue
        if key in mp4.tags:
            del mp4.tags[key]
        if value:
            mp4.tags[key] = [value]
    if fields is None or "track" in fields:
        if "trkn" in mp4.tags:
            del mp4.tags["trkn"]
        n, total = parse_track(tags.track)
        if n:
            mp4.tags["trkn"] = [(n, total)]
    if cover is not None:
        fmt = MP4Cover.FORMAT_PNG if mime == "image/png" else MP4Cover.FORMAT_JPEG
        mp4.tags["covr"] = [MP4Cover(cover, imageformat=fmt)]
    mp4.save()


def parse_track(text: str) -> tuple[int, int]:
    m = re.match(r"\s*(\d+)\s*(?:/\s*(\d+))?", text or "")
    if not m:
        return 0, 0
    return int(m.group(1)), int(m.group(2) or 0)


# ------------------------------------------------------------------ cover
def prepare_cover(data: bytes, max_px: int = COVER_MAX_PX_DEFAULT, quality: int = COVER_JPEG_QUALITY) -> tuple[bytes, str]:
    """JPEG no larger than max_px on the long side. Small JPEGs pass through untouched."""
    from PIL import Image

    with Image.open(io.BytesIO(data)) as im:
        im.load()
        is_jpeg = (im.format or "").upper() == "JPEG"
        if is_jpeg and max(im.size) <= max_px and len(data) <= COVER_KEEP_LIMIT:
            return data, "image/jpeg"
        out = im.convert("RGB")
        if max(out.size) > max_px:
            out.thumbnail((max_px, max_px), Image.LANCZOS)
        buf = io.BytesIO()
        out.save(buf, "JPEG", quality=quality, optimize=True)
        return buf.getvalue(), "image/jpeg"


# ------------------------------------------------------------------ rename
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_filename(text: str) -> str:
    text = _BAD_CHARS.sub("_", text).strip(" .")
    return text[:120] if text else ""


def rename_target(path: str, tags: Tags) -> str | None:
    """'Artist - Title.ext' beside the file, or None when the tags do not allow one."""
    if not tags.title:
        return None
    stem = safe_filename(f"{tags.artist} - {tags.title}" if tags.artist else tags.title)
    if not stem:
        return None
    folder, name = os.path.split(path)
    ext = os.path.splitext(name)[1]
    if os.path.normcase(stem + ext) == os.path.normcase(name):
        return None
    target = os.path.join(folder, stem + ext)
    n = 2
    # a leftover backup under that name may be someone's only original: never write over it
    while os.path.exists(target) or os.path.exists(backup_path(target)) or os.path.lexists(os.path.splitext(target)[0] + ".lrc"):
        target = os.path.join(folder, f"{stem} ({n}){ext}")
        n += 1
    return target


def rename_file(path: str, target: str) -> str:
    """Rename the file and its backup together, or neither: undo finds the backup
    by the file's name. Raises RenameFailed with both left under the old name."""
    old_backup, new_backup = backup_path(path), backup_path(target)
    has_backup = os.path.exists(old_backup)
    if has_backup:
        try:
            os.replace(old_backup, new_backup)
        except OSError as exc:
            raise RenameFailed(path, old_backup) from exc
    try:
        os.replace(path, target)
    except OSError as exc:
        if not has_backup:
            raise RenameFailed(path, old_backup) from exc
        try:
            os.replace(new_backup, old_backup)  # put the backup back beside the file
        except OSError:
            raise RenameFailed(path, new_backup) from exc  # say where it really is
        raise RenameFailed(path, old_backup) from exc
    return target


# ------------------------------------------------------------------ backup / undo
def backup_path(path: str) -> str:
    return path + BACKUP_SUFFIX


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_backup(path: str, overwrite: bool = False) -> str:
    """Write <file>.tagbak.json unless it already exists (the first backup is the original)."""
    target = backup_path(path)
    if os.path.exists(target) and not overwrite:
        try:
            load_backup(path)  # the original must still be readable before anything is written
        except NoBackup as exc:
            raise BrokenBackup(target) from exc
        return target
    fmt = format_of(path)
    if fmt is None:
        raise UnsupportedFile(path)
    info = read_file(path)
    with open(path, "rb") as f:
        raw = f.read()
    record = {
        "version": BACKUP_VERSION,
        "file": os.path.basename(path),
        "format": fmt,
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "size": len(raw),
        "sha256": sha256_bytes(raw),
        "tags": info.tags.as_dict(),
        "ids": info.ids.as_dict(),
        "lyrics": info.lyrics,  # restored on tag-level undo; backups without this key leave lyrics alone
        "cover": {"mime": info.cover_mime, "b64": base64.b64encode(info.cover).decode("ascii")} if info.cover else None,
        "layout": None,
    }
    try:
        head_end, tail_start, extra = _layout(raw, fmt)
        # ID3 padding and duplicate pictures make the head region up to a few MB;
        # zlib shrinks the padding to nothing, so the backup stays near cover size.
        record["layout"] = {
            "head_z": base64.b64encode(zlib.compress(raw[:head_end], 6)).decode("ascii"),
            "tail_z": base64.b64encode(zlib.compress(raw[tail_start:], 6)).decode("ascii"),
            "audio_len": tail_start - head_end,
            **extra,
        }
    except (ValueError, struct.error):
        pass  # undo will fall back to tag values
    tmp = target + ".part"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False)
        os.replace(tmp, target)
    except OSError as exc:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise FileLocked(target) from exc
    return target


def load_backup(path: str) -> dict:
    target = backup_path(path)
    try:
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        raise NoBackup(target) from exc
    if not isinstance(data, dict) or not isinstance(data.get("tags"), dict):
        raise NoBackup(target)
    return data


def restore_backup(path: str) -> bool:
    """Put the original tags back. Returns True when the file is byte-identical
    to the original, False when only the tag values could be restored."""
    record = load_backup(path)
    fmt = format_of(path)
    layout = record.get("layout")
    if fmt and isinstance(layout, dict) and fmt == record.get("format"):
        try:
            with open(path, "rb") as f:
                current = f.read()
            audio = _audio_bytes(current, fmt, layout)
            if audio is not None and len(audio) == layout.get("audio_len"):
                rebuilt = _layout_bytes(layout, "head") + audio + _layout_bytes(layout, "tail")
                if sha256_bytes(rebuilt) == record.get("sha256"):
                    _atomic_write(path, rebuilt)
                    return True
        except (OSError, ValueError, struct.error, KeyError) as exc:
            if isinstance(exc, PermissionError):
                raise FileLocked(path) from exc
    cover = record.get("cover")
    data = base64.b64decode(cover["b64"]) if isinstance(cover, dict) and cover.get("b64") else None
    mime = str(cover.get("mime") or "image/jpeg") if isinstance(cover, dict) else "image/jpeg"
    saved_ids = record.get("ids")
    saved_lyrics = record.get("lyrics")
    write_file(path, Tags.from_dict(record["tags"]), data, mime,
               Ids.from_dict(saved_ids) if isinstance(saved_ids, dict) else None, replace_ids=True,
               lyrics=saved_lyrics if isinstance(saved_lyrics, str) else None)
    if data is None:
        _remove_cover(path)
    return False


def _layout_bytes(layout: dict, part: str) -> bytes:
    """Backups written before compression hold `<part>_b64`; newer ones `<part>_z`."""
    if f"{part}_z" in layout:
        return zlib.decompress(base64.b64decode(layout[f"{part}_z"]))
    return base64.b64decode(layout[f"{part}_b64"])


def _remove_cover(path: str) -> None:
    fmt, audio = _open(path)
    if fmt == "MP3" and audio.tags is not None:
        audio.tags.delall("APIC")
        version = 3 if audio.tags.version[:2] == (2, 3) else 4
        audio.save(v2_version=version, v1=1, v23_sep=None)
    elif fmt == "FLAC":
        audio.clear_pictures()
        audio.save()
    elif fmt == "M4A" and audio.tags is not None and "covr" in audio.tags:
        del audio.tags["covr"]
        audio.save()
    elif fmt in ("OGG", "OPUS") and audio.tags is not None and "metadata_block_picture" in audio.tags:
        del audio.tags["metadata_block_picture"]
        audio.save()


def _atomic_write(path: str, data: bytes) -> None:
    tmp = path + ".part"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except OSError as exc:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise FileLocked(path) from exc


# ------------------------------------------------------------------ byte layout
def _layout(raw: bytes, fmt: str) -> tuple[int, int, dict]:
    """(head_end, tail_start, extra): the audio region is raw[head_end:tail_start]
    and is the part mutagen never rewrites."""
    if fmt == "MP3":
        head = _skip_id3v2(raw, 0)
        tail = len(raw) - 128 if len(raw) >= 128 and raw[-128:-125] == b"TAG" else len(raw)
        return head, max(head, tail), {}
    if fmt == "FLAC":
        pos = _skip_id3v2(raw, 0)
        if raw[pos:pos + 4] != b"fLaC":
            raise ValueError("no fLaC marker")
        pos += 4
        while True:
            if pos + 4 > len(raw):
                raise ValueError("truncated metadata")
            flag = raw[pos]
            size = int.from_bytes(raw[pos + 1:pos + 4], "big")
            pos += 4 + size
            if flag & 0x80:
                break
        return pos, len(raw), {}
    if fmt == "M4A":
        atoms = _top_atoms(raw)
        mdats = [a for a in atoms if a[0] == b"mdat"]
        if len(mdats) != 1:
            raise ValueError("need exactly one mdat")
        _, start, header_len, end = mdats[0]
        return start + header_len, end, {}
    if fmt in ("OGG", "OPUS"):
        try:
            codec = _ogg_codec(io.BytesIO(raw))
        except mutagen.MutagenError as exc:
            raise ValueError("invalid Ogg identification page") from exc
        if codec == "OPUS":
            return _opus_layout(raw)
        if fmt == "OPUS":
            raise ValueError("not Ogg Opus")
        head_end, next_seq = _ogg_header_end(raw)
        return head_end, len(raw), {"ogg_first_seq": next_seq}
    raise ValueError(fmt)


def _audio_bytes(current: bytes, fmt: str, layout: dict) -> bytes | None:
    head_end, tail_start, current_layout = _layout(current, fmt)
    if "opus_head" in layout or "opus_head" in current_layout:
        return _opus_audio_bytes(current, head_end, layout, current_layout)
    audio = current[head_end:tail_start]
    if fmt != "OGG":
        return audio
    # mutagen renumbers the pages after the headers when the header page count
    # changes; put the original sequence numbers back so the bytes match again.
    seq = int(layout.get("ogg_first_seq", 0))
    fileobj = io.BytesIO(audio)
    out = io.BytesIO()
    while True:
        try:
            page = OggPage(fileobj)
        except EOFError:
            break
        page.sequence = seq
        seq += 1
        out.write(page.write())
    return out.getvalue()


def _skip_id3v2(raw: bytes, pos: int) -> int:
    while raw[pos:pos + 3] == b"ID3" and len(raw) >= pos + 10:
        flags = raw[pos + 5]
        size = _syncsafe(raw[pos + 6:pos + 10])
        pos += 10 + size + (10 if flags & 0x10 else 0)
    return pos


def _syncsafe(b: bytes) -> int:
    return (b[0] << 21) | (b[1] << 14) | (b[2] << 7) | b[3]


def _top_atoms(raw: bytes) -> list[tuple[bytes, int, int, int]]:
    """[(type, offset, header_len, end)] for the top-level MP4 atoms."""
    atoms = []
    pos = 0
    n = len(raw)
    while pos + 8 <= n:
        size = struct.unpack(">I", raw[pos:pos + 4])[0]
        kind = raw[pos + 4:pos + 8]
        header = 8
        if size == 1:
            if pos + 16 > n:
                raise ValueError("truncated atom")
            size = struct.unpack(">Q", raw[pos + 8:pos + 16])[0]
            header = 16
        elif size == 0:
            size = n - pos
        if size < header or pos + size > n:
            raise ValueError("bad atom size")
        atoms.append((kind, pos, header, pos + size))
        pos += size
    if pos != n:
        raise ValueError("trailing bytes")
    return atoms


def _ogg_codec(fileobj) -> str:
    """Recognize the identification packet, not the filename or a comment."""
    try:
        first = OggPage(fileobj)
    except EOFError as exc:
        raise ValueError("missing Ogg identification page") from exc
    if not first.first or first.continued or not first.packets:
        raise ValueError("invalid Ogg identification page")
    packet = first.packets[0]
    if packet.startswith(b"OpusHead"):
        return "OPUS"
    if packet.startswith(b"\x01vorbis"):
        return "OGG"
    raise ValueError("unsupported Ogg codec")


def _opus_page(fileobj, raw):
    try:
        page = OggPage(fileobj)
    except mutagen.MutagenError as exc:
        raise ValueError("invalid Opus page") from exc
    if not page.packets or page.write() != raw[page.offset:fileobj.tell()]:
        raise ValueError("invalid Opus page or CRC")
    return page


def _opus_layout(raw: bytes) -> tuple[int, int, dict]:
    """Only single-stream Ogg Opus with separated, intact header pages."""
    fileobj = io.BytesIO(raw)
    try:
        head = _opus_page(fileobj, raw)
        if (not head.first or head.last or head.continued or not head.complete
                or head.sequence != 0 or head.position != 0 or len(head.packets) != 1
                or not head.packets[0].startswith(b"OpusHead") or len(head.packets[0]) < 19):
            raise ValueError("invalid OpusHead page")
        seq = 1
        while True:
            page = _opus_page(fileobj, raw)
            if (page.serial != head.serial or page.sequence != seq or page.first or page.last
                    or page.continued != (seq > 1) or len(page.packets) != 1):
                raise ValueError("invalid or mixed OpusTags page")
            if seq == 1 and not page.packets[0].startswith(b"OpusTags"):
                raise ValueError("missing OpusTags packet")
            if page.position != (0 if page.complete else -1):
                raise ValueError("invalid OpusTags granule position")
            seq += 1
            if page.complete:
                break
        if fileobj.tell() == len(raw):
            raise ValueError("missing Opus audio pages")
        return fileobj.tell(), len(raw), {"ogg_first_seq": seq,
                "opus_head": head.packets[0].hex(), "opus_serial": head.serial}
    except EOFError as exc:
        raise ValueError("truncated Opus headers") from exc


def _opus_audio_bytes(current: bytes, head_end: int, original_layout: dict, current_layout: dict) -> bytes:
    if (original_layout.get("opus_head") != current_layout.get("opus_head")
            or original_layout.get("opus_serial") != current_layout.get("opus_serial")):
        raise ValueError("Opus identification packet or stream changed")
    fileobj = io.BytesIO(current)
    fileobj.seek(head_end)
    out = io.BytesIO()
    seq = current_layout["ogg_first_seq"]
    normalized = original_layout["ogg_first_seq"]
    continued = False
    eos = False
    while fileobj.tell() < len(current):
        page = _opus_page(fileobj, current)
        if (eos or page.first or page.serial != current_layout["opus_serial"]
                or page.sequence != seq or page.continued != continued):
            raise ValueError("chained, multiplexed or invalid Opus audio stream")
        eos = page.last
        continued = not page.complete
        seq += 1
        page.sequence = normalized
        normalized += 1
        out.write(page.write())
    if not eos or continued:
        raise ValueError("incomplete Opus audio stream")
    return out.getvalue()


def _ogg_header_end(raw: bytes) -> tuple[int, int]:
    """Offset after the pages holding the three Vorbis header packets, and the
    sequence number of the first audio page."""
    fileobj = io.BytesIO(raw)
    completed = 0
    serial = None
    while completed < 3:
        try:
            page = OggPage(fileobj)
        except EOFError as exc:
            raise ValueError("no vorbis headers") from exc
        if serial is None:
            serial = page.serial
        if page.serial != serial:
            raise ValueError("multiplexed ogg")
        completed += len(page.packets) - (0 if page.complete else 1)
        last = page
    return fileobj.tell(), last.sequence + 1
