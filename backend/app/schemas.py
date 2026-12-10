"""Pydantic schemas for request/response payloads."""

from __future__ import annotations

from pydantic import BaseModel, Field


class LoginRequest(BaseModel):
    username: str
    password: str


class PasswordChangeRequest(BaseModel):
    old_password: str
    new_password: str = Field(min_length=8)


class EventCreateRequest(BaseModel):
    name: str
    start_ts: str
    end_ts: str
    latest_add_time: str | None = None
    active_playlist_id: str
    location_lat: float
    location_lng: float
    timezone: str
    budget_day1_min: int = 10
    budget_following_days_min: int = 5
    max_song_min: int = 8
    bonus_min_min: int = 2
    bonus_max_min: int = 5
    bonus_per_day: int = 1
    add_after_sunrise: bool = True
    gaming_required: bool = True
    budget_reset_mode: str = "additive"
    sunrise_source: str = "api"


class EventUpdateRequest(BaseModel):
    name: str | None = None
    start_ts: str | None = None
    end_ts: str | None = None
    latest_add_time: str | None = None
    active_playlist_id: str | None = None
    location_lat: float | None = None
    location_lng: float | None = None
    timezone: str | None = None


class EventConfigUpdateRequest(BaseModel):
    budget_day1_min: int | None = None
    budget_following_days_min: int | None = None
    max_song_min: int | None = None
    bonus_min_min: int | None = None
    bonus_max_min: int | None = None
    bonus_per_day: int | None = None
    add_after_sunrise: bool | None = None
    gaming_required: bool | None = None
    budget_reset_mode: str | None = None
    sunrise_source: str | None = None


class UserCreateRequest(BaseModel):
    username: str
    password: str = Field(min_length=8)
    role: str = "user"


class UserUpdateRequest(BaseModel):
    password: str | None = Field(default=None, min_length=8)
    role: str | None = None


class LoginDisabledRequest(BaseModel):
    disabled: bool


class LockdownRequest(BaseModel):
    enabled: bool


class BudgetCorrectionRequest(BaseModel):
    delta_sec: int
    comment: str = Field(min_length=1)


class GamingSessionRequest(BaseModel):
    user_ids: list[int]
    bonus_min: int | None = None  # None = "kein Bonus" (ANF-022)


class SongSubmitRequest(BaseModel):
    spotify_track_id: str | None = None
    link: str | None = None
    overrides: list[str] | None = None
    override_comment: str | None = None


class AdminSongAddRequest(BaseModel):
    spotify_track_id: str | None = None
    link: str | None = None
    privileged: bool = False
    added_by_user_id: int | None = None
    overrides: list[str] | None = None
    override_comment: str | None = None


class AssignRequest(BaseModel):
    user_id: int
    override_comment: str | None = None


class ReorderRequest(BaseModel):
    song_id: int
    new_position: int


class AuthorizeRequest(BaseModel):
    account: str
    redirected_url: str


class PlaybackActionRequest(BaseModel):
    args: dict | None = None
