"""Pydantic schemas for request/response payloads."""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator, model_validator

from .services.reset_time import RESET_MODES, parse_fixed_time
from .services.volume import VOLUME_CHANNELS, VOLUME_MODES

PASSWORD_MIN_LENGTH = 8
PASSWORD_RULE_TEXT = f"Mindestens {PASSWORD_MIN_LENGTH} Zeichen"


def validate_reset_mode(value: str) -> str:
    if value not in RESET_MODES:
        raise ValueError(f"Unbekannter Reset-Termin-Modus: {value}")
    return value


def validate_fixed_time(value: str | None) -> str | None:
    if value is not None and parse_fixed_time(value) is None:
        raise ValueError("Feste Uhrzeit muss das Format hh:mm haben (00:00-23:59)")
    return value


# D-558: valid add_mode values of EventConfig.add_mode
ADD_MODES = ("standard", "bossfight", "bleifuss", "vorbeben", "nachbeben", "good_night", "wake_up")


def validate_password_strength(value: str) -> str:
    if len(value) < PASSWORD_MIN_LENGTH:
        raise ValueError(f"Passwort muss mindestens {PASSWORD_MIN_LENGTH} Zeichen lang sein")
    return value


class LoginRequest(BaseModel):
    username: str
    password: str


class PasswordChangeRequest(BaseModel):
    old_password: str
    new_password: str
    new_password_repeat: str

    @field_validator("new_password")
    @classmethod
    def _pw_strength(cls, v: str) -> str:
        return validate_password_strength(v)

    @model_validator(mode="after")
    def _pw_match(self):
        if self.new_password != self.new_password_repeat:
            raise ValueError("Die Passwörter stimmen nicht überein")
        return self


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
    sunrise_source: str = "sunrise"  # block 12: reset mode, default sunrise
    reset_fixed_time: str | None = None  # block 12: hh:mm for the "fixed" mode

    @field_validator("sunrise_source")
    @classmethod
    def _reset_mode(cls, v: str) -> str:
        return validate_reset_mode(v)

    @field_validator("reset_fixed_time")
    @classmethod
    def _fixed_time(cls, v: str | None) -> str | None:
        return validate_fixed_time(v)


class EventUpdateRequest(BaseModel):
    name: str | None = None
    start_ts: str | None = None
    end_ts: str | None = None
    latest_add_time: str | None = None
    active_playlist_id: str | None = None
    location_lat: float | None = None
    location_lng: float | None = None
    timezone: str | None = None
    sunrise_source: str | None = None  # block 12: reset mode change via the event form
    reset_fixed_time: str | None = None  # block 12: hh:mm for the "fixed" mode

    @field_validator("sunrise_source")
    @classmethod
    def _reset_mode(cls, v: str | None) -> str | None:
        return validate_reset_mode(v) if v is not None else v

    @field_validator("reset_fixed_time")
    @classmethod
    def _fixed_time(cls, v: str | None) -> str | None:
        return validate_fixed_time(v)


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
    sunrise_source: str | None = None  # block 12: reset mode
    reset_fixed_time: str | None = None  # block 12: hh:mm for the "fixed" mode
    add_mode: str | None = None  # D-558: song-add position mode
    volume_mode: str | None = None  # volume slider mode on the public page (everyone|admin|schedule)

    @field_validator("add_mode")
    @classmethod
    def _add_mode(cls, v: str | None) -> str | None:
        if v is not None and v not in ADD_MODES:
            raise ValueError(f"Unbekannter Zugabe-Modus: {v}")
        return v

    @field_validator("volume_mode")
    @classmethod
    def _volume_mode(cls, v: str | None) -> str | None:
        if v is not None and v not in VOLUME_MODES:
            raise ValueError(f"Unbekannter Lautstärke-Modus: {v}")
        return v

    @field_validator("sunrise_source")
    @classmethod
    def _reset_mode(cls, v: str | None) -> str | None:
        return validate_reset_mode(v) if v is not None else v

    @field_validator("reset_fixed_time")
    @classmethod
    def _fixed_time(cls, v: str | None) -> str | None:
        return validate_fixed_time(v)


class UserCreateRequest(BaseModel):
    username: str
    password: str
    password_repeat: str
    role: str | None = None  # None -> default role from roles table
    display_name: str | None = None  # E4: optional display name at creation time

    @field_validator("password")
    @classmethod
    def _pw_strength(cls, v: str) -> str:
        return validate_password_strength(v)

    @model_validator(mode="after")
    def _pw_match(self):
        if self.password != self.password_repeat:
            raise ValueError("Die Passwörter stimmen nicht überein")
        return self


class UserUpdateRequest(BaseModel):
    password: str | None = None
    password_repeat: str | None = None
    role: str | None = None
    display_name: str | None = None

    @field_validator("password")
    @classmethod
    def _pw_strength(cls, v: str | None) -> str | None:
        if v is not None:
            return validate_password_strength(v)
        return v

    @model_validator(mode="after")
    def _pw_match(self):
        if self.password is not None and self.password != self.password_repeat:
            raise ValueError("Die Passwörter stimmen nicht überein")
        return self


class ProfileUpdateRequest(BaseModel):
    display_name: str | None = None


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


class ReAddRequest(BaseModel):
    # B4: user_id null -> privileged re-add; otherwise the chosen user is charged
    # the normal budget like a fresh add
    user_id: int | None = None
    override_comment: str | None = None


class ReorderRequest(BaseModel):
    song_id: int
    new_position: int


class ShuffleRequest(BaseModel):
    """D-551: optional body of POST /api/admin/playlist/shuffle - the shuffle mode
    (default "random", backwards compatible with a missing body); invalid -> 422."""

    mode: str = "random"

    @field_validator("mode")
    @classmethod
    def _mode(cls, v: str) -> str:
        from .services.shuffle_modes import SHUFFLE_MODES

        if v not in SHUFFLE_MODES:
            raise ValueError(f"Unbekannter Shuffle-Modus: {v}")
        return v


class AutoShuffleRequest(BaseModel):
    enabled: bool  # MOD-399 (D-089)


class AuthorizeRequest(BaseModel):
    account: str
    redirected_url: str


class PlaybackActionRequest(BaseModel):
    args: dict | None = None


class VolumeSchedulePoint(BaseModel):
    minute: int = Field(ge=0, le=1439)  # minute of the event day
    percent: int = Field(ge=0, le=100)


class VolumeScheduleUpdateRequest(BaseModel):
    points: list[VolumeSchedulePoint]

    @model_validator(mode="after")
    def _unique_minutes(self):
        minutes = [p.minute for p in self.points]
        if len(minutes) != len(set(minutes)):
            raise ValueError("Jede Minute darf nur einmal vorkommen")
        return self


class VolumeChannelRequest(BaseModel):
    channel: str

    @field_validator("channel")
    @classmethod
    def _channel(cls, v: str) -> str:
        if v not in VOLUME_CHANNELS:
            raise ValueError(f"Unbekannter Lautstärke-Kanal: {v}")
        return v


class PublicVolumeRequest(BaseModel):
    percent: int = Field(ge=0, le=100)
