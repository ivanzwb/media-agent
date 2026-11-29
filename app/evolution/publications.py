from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from app.evolution.identity import canonical_content_url, published_text_hash
from app.evolution.models import PublishedContent


TERMINAL_PUBLISH_STATUSES = {"draft", "published", "failed"}


def _row_value(row: Any, key: str, default: Any = None) -> Any:
    try:
        return row[key]
    except (IndexError, KeyError):
        return default


def save_wechat_publication(
        store, *, account_id: str, draft_id: int, result: dict,
        title: str, body_md: str, status: str, detail: dict | None = None,
        error: str | None = None, published_at: datetime | None = None,
        publish_finished_at: datetime | None = None,
        placeholder_id: int | None = None) -> list[int]:
    now = datetime.now(timezone.utc)
    published_at = published_at or now
    if publish_finished_at is None and (status in TERMINAL_PUBLISH_STATUSES or error):
        publish_finished_at = now
    entries: list[dict] = []
    if isinstance(detail, dict) and isinstance(detail.get("article_detail"), list):
        entries = [item for item in detail["article_detail"] if isinstance(item, dict)]
    if not entries and isinstance(detail, dict) and (
            detail.get("article_url") or detail.get("content_url")):
        entries = [detail]
    if not entries:
        entries = [{}]
    title_hash = published_text_hash(title)
    body_hash = published_text_hash(body_md)
    contents: list[PublishedContent] = []
    for position, item in enumerate(entries, 1):
        try:
            article_index = int(
                item.get("idx") or item.get("article_index") or position)
        except (TypeError, ValueError):
            article_index = position
        article_id = item.get("article_id")
        if not article_id and len(entries) == 1 and isinstance(detail, dict):
            article_id = detail.get("article_id")
        article_id = article_id or result.get("article_id")
        content_url = canonical_content_url(
            item.get("article_url") or item.get("content_url")
            or item.get("url") or result.get("article_url"))
        contents.append(PublishedContent(
            id=placeholder_id if position == 1 else None,
            account_id=account_id,
            title=str(item.get("title") or result.get("title") or title),
            ref_date=published_at.date(),
            msgid=item.get("msgid") or result.get("msgid"),
            msg_data_id=item.get("msg_data_id") or result.get("msg_data_id"),
            article_index=article_index,
            article_id=str(article_id).strip() if article_id else None,
            content_url=content_url,
            linked_draft_id=draft_id,
            published_title_hash=title_hash,
            published_body_hash=body_hash,
            source="system",
            draft_media_id=result.get("draft_media_id"),
            publish_id=result.get("publish_id"),
            publish_status=status,
            publish_error=error,
            published_at=published_at if status == "published" else None,
            publish_finished_at=publish_finished_at,
            publish_detail=detail,
        ))
    return store.upsert_published_contents_batch(contents)


def publication_status_dict(row: Any) -> dict:
    status = str(_row_value(row, "publish_status") or "unknown")
    error = _row_value(row, "publish_error")
    detail = None
    raw_detail = _row_value(row, "publish_detail_json")
    if raw_detail:
        try:
            detail = json.loads(raw_detail)
        except (TypeError, ValueError):
            detail = None
    mode = "draft" if status == "draft" else (
        "publish" if status != "unknown" else None)
    result = {
        "title": _row_value(row, "title"),
        "mode": mode,
        "draft_media_id": _row_value(row, "draft_media_id"),
        "publish_id": _row_value(row, "publish_id"),
        "article_id": _row_value(row, "article_id"),
        "article_url": _row_value(row, "content_url"),
        "published_content_id": _row_value(row, "id"),
    }
    if detail is not None:
        result["publish_detail"] = detail
    return {
        "running": False,
        "done": status in TERMINAL_PUBLISH_STATUSES or bool(error),
        "ok": status in {"draft", "published"},
        "mode": mode,
        "error": error,
        "result": result,
        "publish_status": status,
        "published_at": _row_value(row, "published_at"),
        "publish_finished_at": _row_value(row, "publish_finished_at"),
    }
