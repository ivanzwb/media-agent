from __future__ import annotations

import re
from dataclasses import asdict, dataclass, fields

from app.evolution.collection import (
    FALLBACK_DAYS, GLOBAL_LIMIT, LOOKBACK_DAYS, MAX_PER_SOURCE, MAX_SOURCES,
)
from app.evolution.discovery import (
    EXPLORE_ARTICLES, MAX_EXPLORE_TOPICS, MAX_HIGH_TOPICS,
)


@dataclass
class EvolutionSettings:
    enabled: bool = False
    metrics_enabled: bool = True
    account_id: str = ""
    metrics_cron: str = "10 9 * * *"
    analysis_cron: str = "30 9 * * *"
    evolution_cron: str = "0 10 * * *"
    stat_window_days: int = 30
    max_articles: int = GLOBAL_LIMIT
    max_sources: int = MAX_SOURCES
    max_per_source: int = MAX_PER_SOURCE
    lookback_days: int = LOOKBACK_DAYS
    fallback_days: int = FALLBACK_DAYS
    max_high_topics: int = MAX_HIGH_TOPICS
    max_explore_topics: int = MAX_EXPLORE_TOPICS
    explore_articles: int = EXPLORE_ARTICLES
    auto_discover_sources: bool = True
    auto_activate_style: bool = False
    shadow_days: int = 7
    comment_retention_days: int = 90

    def validate(self) -> None:
        limits = {
            "stat_window_days": (1, 365),
            "max_articles": (1, GLOBAL_LIMIT),
            "max_sources": (1, MAX_SOURCES),
            "max_per_source": (1, MAX_PER_SOURCE),
            "lookback_days": (1, 365),
            "fallback_days": (1, 3650),
            "max_high_topics": (0, MAX_HIGH_TOPICS),
            "max_explore_topics": (0, MAX_EXPLORE_TOPICS),
            "explore_articles": (0, 2),
            "shadow_days": (0, 365),
            "comment_retention_days": (1, 3650),
        }
        for name, (minimum, maximum) in limits.items():
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) \
                    or not minimum <= value <= maximum:
                raise ValueError(f"{name} 必须是 {minimum} 到 {maximum} 之间的整数")
        if self.fallback_days < self.lookback_days:
            raise ValueError("扩大后的时间窗口不能小于初始窗口")
        if self.explore_articles > self.max_articles:
            raise ValueError("探索主题文章数不能超过全轮上限")
        if len(self.account_id) > 128:
            raise ValueError("账号 ID 不能超过 128 个字符")
        times = [
            _daily_minute(self.metrics_cron, "指标同步时间"),
            _daily_minute(self.analysis_cron, "分析评分时间"),
            _daily_minute(self.evolution_cron, "进化运行时间"),
        ]
        if not times[0] < times[1] < times[2]:
            raise ValueError("定时时间必须按指标同步、分析评分、进化运行依次排列")

    def as_dict(self) -> dict:
        return asdict(self)

    def store_values(self) -> dict[str, str]:
        values = {}
        for field in fields(self):
            value = getattr(self, field.name)
            if isinstance(value, bool):
                value = "1" if value else "0"
            values[setting_key(field.name)] = str(value)
        return values

    def run_options(self, *, mode: str, account_id: str = ""):
        from app.evolution.runner import EvolutionRunOptions

        return EvolutionRunOptions(
            mode=mode,
            account_id=account_id or self.account_id,
            stat_window_days=self.stat_window_days,
            max_articles=self.max_articles,
            max_sources=self.max_sources,
            max_per_source=self.max_per_source,
            lookback_days=self.lookback_days,
            fallback_days=self.fallback_days,
            max_high_topics=self.max_high_topics,
            max_explore_topics=self.max_explore_topics,
            explore_articles=self.explore_articles,
            auto_discover_sources=self.auto_discover_sources,
        )


def setting_key(name: str) -> str:
    return "auto_activate_style" if name == "auto_activate_style" else f"evolution_{name}"


def _daily_minute(value: object, label: str) -> int:
    text = str(value or "").strip()
    match = re.fullmatch(r"(\d{1,2})\s+(\d{1,2})\s+\*\s+\*\s+\*", text)
    if not match:
        raise ValueError(f"{label}必须是每天执行一次的五段 cron，例如 10 9 * * *")
    minute, hour = (int(part) for part in match.groups())
    if minute > 59 or hour > 23:
        raise ValueError(f"{label}超出有效范围")
    return hour * 60 + minute


def _bool(value: object, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ValueError("开关值必须是 true 或 false")


def _integer(value: object, default: int) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError("整数设置不能使用布尔值")
    try:
        return int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("设置必须是整数") from exc


def from_mapping(payload: dict, *, partial: bool = False) -> EvolutionSettings:
    defaults = EvolutionSettings()
    values = {}
    for field in fields(defaults):
        if partial and field.name not in payload:
            values[field.name] = getattr(defaults, field.name)
            continue
        raw = payload.get(field.name, getattr(defaults, field.name))
        if isinstance(getattr(defaults, field.name), bool):
            values[field.name] = _bool(raw, getattr(defaults, field.name))
        elif isinstance(getattr(defaults, field.name), int):
            values[field.name] = _integer(raw, getattr(defaults, field.name))
        else:
            values[field.name] = str(raw if raw is not None else "").strip()
    settings = EvolutionSettings(**values)
    settings.validate()
    return settings


def from_store(store) -> EvolutionSettings:
    defaults = EvolutionSettings()
    payload = {}
    for field in fields(defaults):
        value = store.get_setting(setting_key(field.name))
        if value is not None and value != "":
            payload[field.name] = value
    if not payload.get("account_id"):
        payload["account_id"] = (
            store.get_setting("wechat_appid", "")
            or getattr(store.config, "wechat_appid", "")
            or ""
        )
    settings = from_mapping(payload)
    return settings


def save(store, settings: EvolutionSettings) -> None:
    settings.validate()
    store.set_settings(settings.store_values())


def limits_dict() -> dict:
    return {
        "max_articles": GLOBAL_LIMIT,
        "max_sources": MAX_SOURCES,
        "max_per_source": MAX_PER_SOURCE,
        "lookback_days": 365,
        "fallback_days": 3650,
        "stat_window_days": 365,
        "max_high_topics": MAX_HIGH_TOPICS,
        "max_explore_topics": MAX_EXPLORE_TOPICS,
        "explore_articles": 2,
        "shadow_days": 365,
        "comment_retention_days": 3650,
    }
