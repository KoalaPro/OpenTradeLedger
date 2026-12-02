"""Runtime configuration and user preference models (zero personal hardcodes)."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ModuleSettings(BaseModel):
    copy_watcher: bool = True
    copy_trading: bool = True
    stocks: bool = True


AlertKind = Literal["watch_slot", "watch_open", "watch_reduce", "watch_close", "watch_one_way", "account_close", "sync_error"]
ClockTime = Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]
BEIJING = timezone(timedelta(hours=8))


class NotificationPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    limit_hours: bool = False
    start: ClockTime = "08:00"
    end: ClockTime = "22:00"
    kinds: list[AlertKind] = Field(default_factory=lambda: list(get_args(AlertKind)))

    @model_validator(mode="after")
    def validate_window(self):
        if self.limit_hours and self.start == self.end:
            raise ValueError("Notification start and end must differ")
        return self

    def allows(self, kind: AlertKind, *, at_ms: int | None = None) -> bool:
        if kind not in self.kinds:
            return False
        if not self.limit_hours:
            return True
        instant = datetime.now(BEIJING) if at_ms is None else datetime.fromtimestamp(at_ms / 1000, BEIJING)
        local = instant.strftime("%H:%M")
        if self.start < self.end:
            return self.start <= local < self.end
        return local >= self.start or local < self.end


class NotificationSettings(BaseModel):
    bark_server_url: str = "https://api.day.app"
    bark_push_key: str = ""
    policy: NotificationPolicy = Field(default_factory=NotificationPolicy)


class UserPreferences(BaseModel):
    locale: Literal["zh-CN", "en"] = "zh-CN"
    theme: Literal["obsidian", "ocean", "light"] = "obsidian"
    polarity: Literal["cn", "global"] = "cn"
    display_currency: Literal["USDT", "USD", "CNY", "GBP", "EUR", "HKD", "JPY"] = "USDT"
    privacy_mode: bool = False
    update_check_enabled: bool = True
    goal_enabled: bool = False
    goal_target_usd: float | None = None
    goal_label: str = ""
    ai_base_url: str = ""
    ai_api_key: str = ""
    ai_model: str = ""
    outbound_proxy_url: str = ""
    watcher_interval_sec: int = 10
    watcher_trade_interval_sec: int = 30
    watcher_cooldown_sec: int = 180
    copy_watcher_targets: list[str] = Field(default_factory=list)
    modules: ModuleSettings = Field(default_factory=ModuleSettings)
    notifications: NotificationSettings = Field(default_factory=NotificationSettings)


class AppConfig(BaseModel):
    host: str = Field(default_factory=lambda: os.getenv("OTL_HOST", "127.0.0.1"))
    port: int = Field(default_factory=lambda: int(os.getenv("OTL_PORT", "8012")))
    data_dir: Path = Field(default_factory=lambda: Path(os.getenv("OTL_DATA_DIR", "./data")))
    demo_mode: bool = Field(
        default_factory=lambda: os.getenv("OTL_DEMO_MODE", "false").strip().lower() in {"1", "true", "yes"}
    )
