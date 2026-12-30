"""EthOS NAS — Videos router request models (extracted in #197).

Pydantic schemas for ``/api/videos/*`` bodies, kept out of the router module
so it stays within the size budget. Field contracts are unchanged: unknown
keys are ignored on /config (newer clients) and forbidden elsewhere; numeric
fields may arrive as strings from older Android builds.
"""

import logging

from pydantic import BaseModel, Field

logger = logging.getLogger("ethos-nas.routers.video_station_models")


class VideoConfigRequest(BaseModel):
    """Library config. Roots/options/tmdb are sanitised by the handler."""

    model_config = {"extra": "ignore"}
    roots: list[str] = Field(default_factory=list)
    options: dict = Field(default_factory=dict)
    tmdb: dict | None = None


class ResumeRequest(BaseModel):
    """Playback position for one file (numbers may arrive as strings)."""

    model_config = {"extra": "forbid"}
    path: str = Field(min_length=1, max_length=4096)
    time: float = 0
    duration: float = 0


class MetadataRefreshRequest(BaseModel):
    """Batch refresh (no path) or a single file; `force` re-queries cache."""

    model_config = {"extra": "forbid"}
    path: str | None = Field(default=None, max_length=4096)
    force: bool = False


class HlsRequest(BaseModel):
    path: str
    t: float = 0.0
    a: int = 0
    q: str | None = None  # omitted = the account's saved playback preset (#161)
    # aac (default) | opus (browsers without AAC) | none (video only)
    acodec: str = "aac"


class RenderRequest(BaseModel):
    path: str
    q: str | None = None  # fast | balanced | original; omitted = the account default
    a: int = 0
    # The phone declares HEVC support (iPhone/Safari): "original" may then copy
    # the stream instead of re-encoding it for hours on the CPU.
    hevc: bool = False


class DownloadSettings(BaseModel):
    quality: str


class SubtitleFetchRequest(BaseModel):
    """One provider result to download for a video (issue #160)."""

    model_config = {"extra": "forbid"}
    path: str = Field(min_length=1, max_length=4096)
    id: str = Field(min_length=1, max_length=64)


class SubtitleOffsetRequest(BaseModel):
    """Set subtitle offset in seconds for a video."""

    model_config = {"extra": "forbid"}
    path: str = Field(min_length=1, max_length=4096)
    offset: float = 0.0


class ListUpdate(BaseModel):
    path: str
    add: bool = True
