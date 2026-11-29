from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any


@dataclass
class PublishedContent:
    account_id: str
    title: str
    ref_date: date | None = None
    msgid: str | None = None
    msg_data_id: str | None = None
    article_index: int | None = None
    article_id: str | None = None
    content_url: str | None = None
    linked_draft_id: int | None = None
    published_title_hash: str | None = None
    published_body_hash: str | None = None
    source: str = "official"
    draft_media_id: str | None = None
    publish_id: str | None = None
    publish_status: str = "unknown"
    publish_error: str | None = None
    published_at: datetime | None = None
    publish_finished_at: datetime | None = None
    publish_detail: dict | None = None
    imported_body_md: str | None = None
    id: int | None = None


@dataclass
class MetricSnapshot:
    published_content_id: int
    stat_date: date
    age_days: int
    read_user: int
    comment_count: int
    read_count: int | None = None
    share_user: int | None = None
    collection_user: int | None = None
    like_user: int | None = None
    zaikan_user: int | None = None
    read_finish_rate: float | None = None
    read_delivery_rate: float | None = None
    read_avg_activetime: float | None = None
    read_source: Any = None
    is_delay: bool = False
    raw_hash: str = ""
    source: str = "official"
    import_batch_id: int | None = None
    fetched_at: datetime | None = None
    id: int | None = None


@dataclass
class MetricRecord:
    content: PublishedContent
    metrics: MetricSnapshot


@dataclass
class MetricWriteResult:
    status: str
    snapshot_id: int
    published_content_id: int
    created_content: bool = False


@dataclass
class ContentAnalysis:
    published_content_id: int
    body_hash: str
    analysis_version: int
    topic_id: str | None = None
    main_topic_id: str | None = None
    candidate_key: str | None = None
    direction: str = ""
    content_format: str = ""
    audience: str = ""
    writing_features: dict = field(default_factory=dict)
    risk_flags: list[str] = field(default_factory=list)
    model: str = ""
    input_source: str = "draft"
    analysis_json: dict = field(default_factory=dict)
    created_at: datetime | None = None
    id: int | None = None


@dataclass
class TopicStyleProfile:
    id: str
    topic_id: str
    name: str
    version: int
    style: dict
    status: str = "shadow"
    scope: dict = field(default_factory=dict)
    sample_article_ids: list[int] = field(default_factory=list)
    sample_scores: list[float] = field(default_factory=list)
    sample_count: int = 0
    created_at: datetime | None = None
    activated_at: datetime | None = None


@dataclass
class WechatCapability:
    account_id: str
    status: str
    api_available: bool
    message: str
    error_code: int | None = None
    available_from: str = "2025-11-01"
    checked_at: datetime | None = None
    stat_date: date | None = None
    payload: dict = field(default_factory=dict, repr=False)
