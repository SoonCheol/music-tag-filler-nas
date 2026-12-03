"""API request models shared by the application endpoints."""
from typing import List, Dict, Optional, Literal

import re
from pydantic import BaseModel, Field, ConfigDict, field_validator


class ScanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sub_path: str = ""
    paths: List[str] = Field(default_factory=list, max_length=200)
    recurse: bool = True
    only_empty: bool = True
    fill_lyrics: bool = False
    rename: bool = False
    use_fingerprint: bool = False
    search_mode: Literal["integrated", "itunes", "musicbrainz", "quick"] = "integrated"
    force: bool = False
    country: Optional[Literal["KR", "US", "JP", "CN", "TW", "HK", "GB", "DE", "FR"]] = None


class DeleteJobsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: List[str] = Field(min_length=1,max_length=1000)


TagField = Literal["title", "artist", "album", "albumartist", "track", "year", "genre"]


class SaveItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    expected_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    selection: Literal["auto", "manual", "edit", "none"]
    candidate_id: Optional[str] = None
    values: Dict[TagField, str] = Field(default_factory=dict)
    fields: List[TagField] = Field(default_factory=list)
    include_cover: bool = False
    cover_id: Optional[str] = None
    include_ids: bool = False
    save_artist_ids: bool = True
    manual_artist_ids: Optional[List[str]] = Field(default=None, max_length=10)
    manual_album_artist_ids: Optional[List[str]] = Field(default=None, max_length=10)
    lyrics_id: Optional[str] = None
    approve_manual_lyrics_mismatch: bool = False
    lyrics_text: Optional[str] = Field(default=None, max_length=30000)


class SaveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: Literal["current", "selected", "all"]
    paths: List[str]
    checked_paths: List[str] = Field(default_factory=list)
    items: List[SaveItem]
    save_cover: bool = True
    save_lyrics: bool = True
    only_empty: bool = True
    fill_lyrics: bool = False
    save_synced: bool = False
    create_lrc: bool = False
    rename: bool = False
    cover_max_px: Optional[int] = Field(default=None, ge=100, le=1000)
    artist_name_preference: Literal["original", "latin"] = "original"


class LyricsSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    expected_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    title: str = Field(max_length=4096)
    artist: str = Field(max_length=4096)
    force: bool = False
    candidate_id: Optional[str] = None


class RevertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: str = Field(pattern=r"^[0-9a-f]{64}$")


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    query: str = Field(default="", max_length=500)
    mode: Literal["text", "sound"] = "text"
    search_mode: Literal["integrated", "itunes", "musicbrainz", "quick"] = "integrated"
    preserve_candidate_id: Optional[str] = None
    country: Optional[Literal["KR", "US", "JP", "CN", "TW", "HK", "GB", "DE", "FR"]] = None
    use_fingerprint: bool = False
    expected_revision: Optional[str] = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class RenameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    stem: str = Field(max_length=255)
    expected_revision: str = Field(pattern=r"^[0-9a-f]{64}$")


class CandidateLyricsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    candidate_id: str
    expected_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    force: bool = False


class MaSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=200)
    field: Literal["all", "title", "artist", "albumartist", "filename"] = "all"
    limit: int = Field(default=100, ge=1, le=200)


MobileTagField = Literal['title', 'artist', 'album', 'albumartist', 'year', 'track', 'genre']
MOBILE_ID_KEYS = {'mb_recording_id', 'mb_artist_ids', 'mb_album_id', 'mb_album_artist_ids'}
MOBILE_COVER_LIMIT = 6 * 1024 * 1024


class MobileTrackTarget(BaseModel):
    model_config = ConfigDict(extra='forbid')
    provider_instance: str = Field(min_length=1, max_length=256)
    provider_item_id: str = Field(min_length=1, max_length=4096)


class MobileTrackRead(MobileTrackTarget):
    pass


class MobileTrackRefresh(MobileTrackTarget):
    library_uri: str = Field(min_length=1, max_length=512)
    expected_revision: str = Field(pattern=r'^[0-9a-f]{64}$')


class MobileTrackSave(MobileTrackRefresh):
    values: dict[MobileTagField, str] = Field(default_factory=dict, max_length=7)
    lyrics: str | None = Field(default=None, max_length=262144)
    cover_base64: str | None = Field(default=None, max_length=8 * 1024 * 1024)
    ids: dict[str, str | list[str]] = Field(default_factory=dict, max_length=4)

    @field_validator('values')
    @classmethod
    def validate_values(cls, value):
        if any(len(v) > 4096 or '\x00' in v for v in value.values()):
            raise ValueError('태그 값이 너무 길거나 잘못되었습니다')
        return value

    @field_validator('ids')
    @classmethod
    def validate_ids(cls, value):
        for key, data in value.items():
            if key not in MOBILE_ID_KEYS:
                raise ValueError('지원하지 않는 식별자')
            multiple = key in ('mb_artist_ids', 'mb_album_artist_ids')
            if multiple != isinstance(data, list):
                raise ValueError('잘못된 식별자 형식')
            items = data if multiple else [data]
            if not items or len(items) > 32 or any(
                not re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', item)
                for item in items
            ):
                raise ValueError('유효한 MusicBrainz UUID만 저장할 수 있습니다. 빈 값으로 삭제할 수 없습니다')
        return value
