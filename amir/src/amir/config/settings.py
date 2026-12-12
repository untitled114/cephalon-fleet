"""Validated settings: TOML file for configuration, environment for the token."""

import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from amir.cycles.model import NEXT_STATE, WORLD_STATES

_STRICT = ConfigDict(extra="forbid", frozen=True)
_DAY_MINUTES = 24 * 60
_WEEK_MINUTES = 7 * 24 * 60
_YEAR_HOURS = 365 * 24  # no hours field is worth more than a year
_WEEK_HOURS = 7 * 24

_RUNTIME_ID_FIELDS = (
    "guild_id",
    "voice_channel_id",
    "news_channel_id",
    "cycles_channel_id",
    "voice_log_channel_id",
)


class ConfigError(Exception):
    """Invalid configuration. Problems hold messages and dotted locations only, never values."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


class _Model(BaseModel):
    model_config = _STRICT


class DiscordSettings(_Model):
    guild_id: int = Field(0, ge=0)
    voice_channel_id: int = Field(0, ge=0)
    news_channel_id: int = Field(0, ge=0)
    cycles_channel_id: int = Field(0, ge=0)
    voice_log_channel_id: int = Field(0, ge=0)
    notification_role_id: int = Field(0, ge=0)
    rotations_channel_id: int = Field(0, ge=0)
    owner_user_id: int = Field(0, ge=0)  # operator DMs (failing sources, unnamed missions); 0: none


class PublishingSettings(_Model):
    enabled: bool = False


class VoiceSettings(_Model):
    greetings_dir: str = "assets/greetings"
    ffmpeg_path: str = "ffmpeg"
    audio_filter: str = "loudnorm=I=-16:TP=-1.5:LRA=11"
    leave_grace_seconds: int = Field(60, ge=0)
    greeting_expiry_seconds: int = Field(30, ge=1)
    queue_capacity: int = Field(5, ge=1)
    rejoin_window_seconds: int = Field(120, ge=0)
    greet_on_rejoin: bool = False
    announce_joins: bool = True
    announce_leaves: bool = True
    announce_moves: bool = True
    connect_timeout_seconds: int = Field(15, ge=1)
    reconnect_max_attempts: int = Field(5, ge=1)
    exclude_channel_ids: list[int] = []
    follow_settle_seconds: int = Field(30, ge=0)


class NewsSourceSettings(_Model):
    id: str = Field(min_length=1)
    kind: Literal["forum_rss", "steam_news", "patch_notes", "news_page", "ingame_news"]
    label: str = Field(min_length=1)
    url: str = Field(min_length=1)
    interval_seconds: int = Field(ge=1)
    enabled: bool = True
    pages_per_poll: int = Field(3, ge=0)  # new items whose own page is read


class NewsSettings(_Model):
    exclude_title_keywords: list[str] = [
        "baro ki'teer",
        "soundtrack",
        "single release",
        "tennogen",
        "battlekit",
        "bundle",
        "merch",
        "plush",
        "alienware",
        "giveaway",
        "ticket",
        "sale",
        "vote",
    ]
    role_ping_categories: list[str] = []
    failing_alert_minutes: int = Field(60, ge=1)
    watch_interval_seconds: int = Field(60, ge=1)
    sources: list[NewsSourceSettings] = []

    @field_validator("sources")
    @classmethod
    def _unique_ids(cls, value: list[NewsSourceSettings]) -> list[NewsSourceSettings]:
        """Dedup and baseline state are keyed by source id, so two sources may not share one."""
        seen: set[str] = set()
        repeats: list[str] = []
        for index, source in enumerate(value):
            if source.id in seen:
                repeats.append(str(index))
            seen.add(source.id)
        if repeats:
            raise ValueError(f"ids must be unique; repeated at index {', '.join(repeats)}")
        return value


class WorldStateSettings(_Model):
    official_url: str = "https://api.warframe.com/cdn/worldState.php"
    wfcd_url: str = "https://api.warframestat.us/pc"
    items_url: str = "https://api.warframestat.us/items/?only=uniqueName,name"
    interval_seconds: int = Field(300, ge=1)
    flip_refresh_delay_seconds: int = Field(5, ge=0)
    items_refresh_hours: int = Field(24, ge=1)
    # The official export: its index is checked this often, and when it changed these manifests
    # are read for their names.
    export_index_url: str = "https://content.warframe.com/PublicExport/index_en.txt.lzma"
    export_manifest_url: str = "https://content.warframe.com/PublicExport/Manifest/"
    export_check_minutes: int = Field(60, ge=1)
    # Mission types the community table lacks, by their code, named from Warframe's patch notes
    # on release day (Update 45: Basalt is Convoy).
    mission_names: dict[str, str] = {"MT_CONVOY_DEFENSE": "Convoy"}
    export_manifests: list[str] = [
        "ExportWarframes",
        "ExportWeapons",
        "ExportUpgrades",
        "ExportResources",
        "ExportCustoms",
        "ExportFlavour",
        "ExportSentinels",
        "ExportGear",
        "ExportKeys",
        "ExportDrones",
        "ExportRelicArcane",
        "ExportFusionBundles",
        "ExportSortieRewards",
        "ExportRegions",
        "ExportRecipes",
    ]


class CyclesSettings(_Model):
    worlds: list[str] = ["cetus", "vallis", "cambion"]
    durations: dict[str, int] = {
        "day": 6000,
        "night": 3000,
        "warm": 400,
        "cold": 1200,
        "fass": 6000,
        "vome": 3000,
        "joy": 7200,
        "anger": 7200,
        "envy": 7200,
        "sorrow": 7200,
        "fear": 7200,
    }

    @field_validator("durations")
    @classmethod
    def _positive(cls, value: dict[str, int]) -> dict[str, int]:
        bad = sorted(k for k, v in value.items() if v < 1)
        if bad:
            raise ValueError(f"durations must be positive seconds: {', '.join(bad)}")
        return value

    @model_validator(mode="after")
    def _chain_is_whole(self) -> Self:
        """Every world is one the code knows, and every state a configured world can reach has a
        length: a partial list must refuse to start, not fail on the first roll."""
        unknown = sorted(set(self.worlds) - WORLD_STATES.keys())
        if unknown:
            raise ValueError(f"cycles.worlds: unknown world(s): {', '.join(unknown)}")
        missing: list[str] = []
        for world in self.worlds:
            for start in WORLD_STATES[world]:
                for state in self._reach(start):
                    if state not in self.durations and state not in missing:
                        missing.append(state)
        if missing:
            raise ValueError(f"cycles.durations: no length for state(s): {', '.join(missing)}")
        return self

    @staticmethod
    def _reach(start: str) -> list[str]:
        """The states from `start` round the chain, each once."""
        seen = [start]
        while NEXT_STATE[seen[-1]] not in seen:
            seen.append(NEXT_STATE[seen[-1]])
        return seen


class BaroSettings(_Model):
    warn_before_arrival_hours: int = Field(72, ge=0)
    warn_before_departure_hours: int = Field(10, ge=0)


class AlertsSettings(_Model):
    enabled: bool = False
    # Never blank: only include_untagged lets untagged alerts in.
    tags: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]] = [
        "LotusGift"
    ]
    # The tags of known events: never posted, unless they are in `tags` as well.
    event_tags: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]] = [
        "JadeShadows",
        "RoadToTauEvent",
        "WaterFight",
    ]
    # A tag in neither list, and no tag: posted if it runs this long, and only so many sets of one
    # such tag, or of none, in any seven days.
    unknown_min_run_hours: int = Field(12, ge=1, le=366 * 24)
    unknown_weekly_sets: int = Field(5, ge=1)
    include_untagged: bool = True
    last_call_hours: int = Field(24, ge=0, le=_YEAR_HOURS)
    last_call_min_run_hours: int = Field(72, ge=0, le=_YEAR_HOURS)
    last_call_until_hours: int = Field(1, ge=0, le=_YEAR_HOURS)
    late_min_hours: int = Field(1, ge=0, le=_YEAR_HOURS)
    requeue_hours: int = Field(1, ge=1, le=_WEEK_HOURS)
    # How many messages back the channel is searched for a post that may have landed.
    search_limit: int = Field(200, ge=1)
    edit_give_up_days: int = Field(7, ge=1, le=365)

    @model_validator(mode="after")
    def _window_is_open(self) -> Self:
        if self.last_call_until_hours > self.last_call_hours:
            raise ValueError("last_call_until_hours must not be more than last_call_hours")
        return self


class RotationsSettings(_Model):
    enabled: bool = False
    # How long into the week the post waits for Teshin's part.
    wait_minutes: int = Field(60, ge=0)
    late_min_hours: int = Field(1, ge=0, le=_YEAR_HOURS)
    requeue_hours: int = Field(1, ge=1, le=_WEEK_HOURS)
    # How many messages back the channel is searched for a post that may have landed.
    search_limit: int = Field(200, ge=1)
    # Acrithis's weekly offers, from a wiki page that players keep.
    acrithis: bool = False
    acrithis_url: str = "https://wiki.warframe.com/w/Acrithis/Current_Offerings"
    acrithis_poll_minutes: int = Field(60, ge=15, le=_DAY_MINUTES)
    # How long a report must have stood unedited before it is shown.
    acrithis_settle_minutes: int = Field(60, ge=0, le=_DAY_MINUTES)
    # The offers known so far; how many of the five must be among them.
    acrithis_known: list[str] = [
        "Kuva",
        "Forma",
        "Melee Riven Mod",
        "Pistol Riven Mod",
        "Rifle Riven Mod",
        "Shotgun Riven Mod",
        "Companion Weapon Riven Mod",
        "Primary Arcane Adapter",
        "Secondary Arcane Adapter",
        "Exilus Warframe Adapter",
        "Exilus Weapon Adapter",
        "Orokin Catalyst",
        "Orokin Reactor",
    ]
    acrithis_min_known: int = Field(4, ge=1, le=5)
    # Descendia's rewards, a line each, shown every week (from The Old Peace's patch notes and the
    # wiki); [] shows no Descendia part.
    descendia: list[str] = [
        "**Normal:** 3x 10,000 credits, 2,500 Endo, 50 Vosfor, 25 Ignia, 5 Maphica, Arcanes; 1 "
        "Forma, 1 Arcane Adapter.",
        "",
        "**Steel Path:** 75 Ignia, 15 Maphica, Arcanes, 25 Steel Essence, Forma, Riven Mod, "
        "Arcane Adapter, 3-day booster, 1 Catalyst, 1 Reactor, 1 Omni Forma, 1 Eidolon Lens, 1 "
        "Archon Shard (Crimson, Azure or Amber)",
    ]

    @field_validator("acrithis_url")
    @classmethod
    def _acrithis_over_https(cls, value: str) -> str:
        if not re.fullmatch(r"https://[^\s()<>\[\]]+", value):
            raise ValueError("must be a plain https URL")
        return value

    @model_validator(mode="after")
    def _wait_ends_in_time(self) -> Self:
        """A week without Teshin must still be posted before it is too late to."""
        if self.wait_minutes + 60 * self.late_min_hours >= _WEEK_MINUTES:
            raise ValueError("wait_minutes and late_min_hours together must be less than a week")
        return self


class HttpSettings(_Model):
    connect_timeout_seconds: int = Field(10, ge=1)
    read_timeout_seconds: int = Field(30, ge=1)
    max_retries: int = Field(3, ge=0)
    max_response_bytes: int = Field(5_000_000, ge=1)
    user_agent: str = "AmirBeckett/0.3 (+Discord bot)"


class StorageSettings(_Model):
    db_path: str = "data/amir.sqlite3"


class LoggingSettings(_Model):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    heartbeat_path: str = "data/heartbeat"
    voice_debug: bool = False


class Settings(_Model):
    discord: DiscordSettings = DiscordSettings()
    publishing: PublishingSettings = PublishingSettings()
    voice: VoiceSettings = VoiceSettings()
    news: NewsSettings = NewsSettings()
    worldstate: WorldStateSettings = WorldStateSettings()
    cycles: CyclesSettings = CyclesSettings()
    baro: BaroSettings = BaroSettings()
    alerts: AlertsSettings = AlertsSettings()
    rotations: RotationsSettings = RotationsSettings()
    http: HttpSettings = HttpSettings()
    storage: StorageSettings = StorageSettings()
    logging: LoggingSettings = LoggingSettings()
    token: SecretStr

    def missing_runtime_ids(self) -> list[str]:
        """Dotted names of required Discord IDs that are still 0."""
        return [f"discord.{n}" for n in _RUNTIME_ID_FIELDS if getattr(self.discord, n) == 0]


def default_config_path(environ: Mapping[str, str]) -> Path:
    return Path(environ.get("AMIR_CONFIG", "config/amir.toml"))


def _dotted(loc: tuple[int | str, ...]) -> str:
    return ".".join(str(part) for part in loc) or "<root>"


def load_settings(path: Path, environ: Mapping[str, str]) -> Settings:
    problems: list[str] = []
    name = Path(path).name  # problems name the file, never where it lives
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError:
        raise ConfigError([f"config file not found: {name}"]) from None
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__  # strerror never includes the path
        raise ConfigError([f"config file {name} cannot be read: {reason}"]) from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError([f"config file {name} is not valid TOML: {exc}"]) from None
    except UnicodeDecodeError as exc:
        raise ConfigError([f"config file {name} is not valid UTF-8 (byte {exc.start})"]) from None

    if "token" in data:
        problems.append("token: must not be set in the config file; use DISCORD_TOKEN")
        data = {k: v for k, v in data.items() if k != "token"}

    token = environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        problems.append("DISCORD_TOKEN: environment variable is required")

    try:
        settings = Settings.model_validate({**data, "token": token or "unset"})
    except ValidationError as exc:
        problems.extend(f"{_dotted(e['loc'])}: {e['msg']}" for e in exc.errors())
    if problems:
        raise ConfigError(problems)
    return settings
