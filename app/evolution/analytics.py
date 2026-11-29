from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

from app.evolution.identity import canonical_content_url
from app.evolution.models import (
    MetricRecord, MetricSnapshot, PublishedContent, WechatCapability,
)
from app.wechat import WeChatError


WECHAT_METRICS_AVAILABLE_FROM = date(2025, 11, 1)
MAX_IMPORT_BYTES = 5 * 1024 * 1024
MAX_IMPORT_RECORDS = 10_000

_ALIASES = {
    "account_id": "account_id", "accountid": "account_id",
    "公众号id": "account_id", "公众号 ID": "account_id", "账号id": "account_id",
    "msgid": "msgid", "消息id": "msgid", "消息 ID": "msgid",
    "msg_data_id": "msg_data_id", "群发消息id": "msg_data_id",
    "article_index": "article_index", "图文序号": "article_index",
    "article_id": "article_id", "文章id": "article_id",
    "content_url": "content_url", "url": "content_url", "文章链接": "content_url",
    "永久链接": "content_url", "文章永久链接": "content_url",
    "title": "title", "标题": "title", "文章标题": "title",
    "ref_date": "ref_date", "发表日期": "ref_date", "发表时间": "ref_date",
    "发布时间": "ref_date", "publish_date": "ref_date",
    "stat_date": "stat_date", "统计日期": "stat_date", "日期": "stat_date",
    "read_user": "read_user", "阅读人数": "read_user", "阅读用户数": "read_user",
    "read_count": "read_count", "阅读次数": "read_count",
    "share_user": "share_user", "分享人数": "share_user",
    "share_count": "share_count", "分享次数": "share_count",
    "comment_count": "comment_count", "评论数": "comment_count",
    "留言数": "comment_count", "评论人数": "comment_count",
    "collection_user": "collection_user", "收藏人数": "collection_user",
    "collection_count": "collection_count", "收藏次数": "collection_count",
    "like_user": "like_user", "点赞人数": "like_user", "点赞数": "like_user",
    "zaikan_user": "zaikan_user", "看一看人数": "zaikan_user",
    "read_finish_rate": "read_finish_rate", "阅读完成率": "read_finish_rate",
    "read_delivery_rate": "read_delivery_rate", "送达阅读率": "read_delivery_rate",
    "read_avg_activetime": "read_avg_activetime", "平均阅读时长": "read_avg_activetime",
    "read_source_json": "read_source_json", "阅读来源": "read_source_json",
    "is_delay": "is_delay", "延迟": "is_delay", "数据延迟": "is_delay",
}
_PERMISSION_CODES = {48001, 40101, 40102, 40103, 40104, 40105}
_CREDENTIAL_CODES = {40001, 40013, 40014, 40125, 41001, 42001}
_RATE_LIMIT_CODES = {45009, 45011}


class MetricsValidationError(ValueError):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("；".join(errors[:20]))


def normalise_date(value: Any, field_name: str = "日期") -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if value is None or str(value).strip() == "":
        raise ValueError(f"{field_name}不能为空")
    text = str(value).strip()
    if re.fullmatch(r"\d{8}", text):
        return datetime.strptime(text, "%Y%m%d").date()
    if re.fullmatch(r"\d{10}|\d{13}", text):
        timestamp = int(text)
        if timestamp > 10_000_000_000:
            timestamp //= 1000
        return datetime.fromtimestamp(timestamp, tz=timezone.utc).date()
    match = re.fullmatch(r"(\d{4})\s*[年./-]\s*(\d{1,2})\s*[月./-]\s*(\d{1,2})\s*日?", text)
    if match:
        return date(*(int(part) for part in match.groups()))
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError as exc:
        raise ValueError(f"{field_name}格式无效：{value!r}") from exc


def _normalise_key(key: Any) -> str:
    text = str(key or "").replace("\ufeff", "").strip().lower()
    text = re.sub(r"[\s_\-]+", "", text)
    return text


_ALIASES = {_normalise_key(key): value for key, value in _ALIASES.items()}


def _normalise_row(row: dict) -> dict:
    result: dict[str, Any] = {}
    for key, value in row.items():
        normalised = _normalise_key(key)
        canonical = _ALIASES.get(normalised)
        if canonical:
            result[canonical] = value
    return result


def _to_int(value: Any, field_name: str, *, required: bool = False,
            default: int | None = None, minimum: int = 0) -> int | None:
    if value is None or str(value).strip() == "":
        if required:
            raise ValueError(f"{field_name}不能为空")
        return default
    text = str(value).strip().replace(",", "")
    try:
        number = float(text)
    except ValueError as exc:
        raise ValueError(f"{field_name}必须是数字：{value!r}") from exc
    if not number.is_integer():
        raise ValueError(f"{field_name}必须是整数：{value!r}")
    result = int(number)
    if result < minimum:
        raise ValueError(f"{field_name}不能小于 {minimum}")
    return result


def _to_float(value: Any, field_name: str, *, rate: bool = False,
              default: float | None = None) -> float | None:
    if value is None or str(value).strip() == "":
        return default
    text = str(value).strip().replace(",", "")
    is_percent = text.endswith("%")
    if is_percent:
        text = text[:-1].strip()
    try:
        result = float(text)
    except ValueError as exc:
        raise ValueError(f"{field_name}必须是数字：{value!r}") from exc
    if is_percent or (rate and 1 < result <= 100):
        result /= 100
    if rate and not 0 <= result <= 1:
        raise ValueError(f"{field_name}必须在 0 到 1 之间")
    if result < 0:
        raise ValueError(f"{field_name}不能为负数")
    return result


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "是", "y"}


def split_msgid(msgid: Any, msg_data_id: Any = None,
                article_index: Any = None) -> tuple[str | None, str | None, int | None]:
    text = str(msgid or "").strip() or None
    data_id = str(msg_data_id or "").strip() or None
    index = _to_int(article_index, "图文序号", default=None)
    if text:
        match = re.fullmatch(r"(.+)_(\d+)", text)
        if match:
            data_id = data_id or match.group(1)
            if index is None:
                index = int(match.group(2))
    return text, data_id, index


def _read_source(value: Any) -> Any:
    if value is None or value == "":
        return None
    if isinstance(value, (dict, list)):
        return value
    text = str(value).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def metric_raw_hash(snapshot: MetricSnapshot) -> str:
    payload = {
        "stat_date": snapshot.stat_date.isoformat(),
        "age_days": snapshot.age_days,
        "read_user": snapshot.read_user,
        "read_count": snapshot.read_count,
        "share_user": snapshot.share_user,
        "comment_count": snapshot.comment_count,
        "collection_user": snapshot.collection_user,
        "like_user": snapshot.like_user,
        "zaikan_user": snapshot.zaikan_user,
        "read_finish_rate": snapshot.read_finish_rate,
        "read_delivery_rate": snapshot.read_delivery_rate,
        "read_avg_activetime": snapshot.read_avg_activetime,
        "read_source": snapshot.read_source,
        "is_delay": snapshot.is_delay,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _build_record(row: dict, default_account_id: str, source: str,
                  import_batch_id: int | None = None) -> MetricRecord:
    account_id = str(row.get("account_id") or default_account_id or "").strip()
    title = str(row.get("title") or "").strip()
    if not account_id:
        raise ValueError("账号 ID 不能为空")
    if not title:
        raise ValueError("文章标题不能为空")
    msgid, msg_data_id, article_index = split_msgid(
        row.get("msgid"), row.get("msg_data_id"), row.get("article_index"))
    content_url = canonical_content_url(row.get("content_url"))
    if not msgid and not content_url:
        raise ValueError("文章链接和 msgid 至少填写一个")
    ref_date = normalise_date(row.get("ref_date"), "发表日期")
    stat_date = normalise_date(row.get("stat_date"), "统计日期")
    age_days = (stat_date - ref_date).days
    if age_days < 0:
        raise ValueError("统计日期不能早于发表日期")
    read_user = _to_int(row.get("read_user"), "阅读人数", required=True)
    comment_count = _to_int(row.get("comment_count"), "评论数", required=True)
    content = PublishedContent(
        account_id=account_id,
        title=title,
        ref_date=ref_date,
        msgid=msgid,
        msg_data_id=msg_data_id,
        article_index=article_index,
        article_id=str(row.get("article_id") or "").strip() or None,
        content_url=content_url,
        imported_body_md=str(row.get("body_md") or "").strip() or None,
        source=source,
    )
    snapshot = MetricSnapshot(
        published_content_id=0,
        stat_date=stat_date,
        age_days=age_days,
        read_user=int(read_user),
        comment_count=int(comment_count),
        read_count=_to_int(row.get("read_count"), "阅读次数"),
        share_user=_to_int(row.get("share_user"), "分享人数"),
        collection_user=_to_int(row.get("collection_user"), "收藏人数"),
        like_user=_to_int(row.get("like_user"), "点赞人数"),
        zaikan_user=_to_int(row.get("zaikan_user"), "看一看人数"),
        read_finish_rate=_to_float(row.get("read_finish_rate"), "阅读完成率", rate=True),
        read_delivery_rate=_to_float(row.get("read_delivery_rate"), "送达阅读率", rate=True),
        read_avg_activetime=_to_float(row.get("read_avg_activetime"), "平均阅读时长"),
        read_source=_read_source(row.get("read_source_json")),
        is_delay=_to_bool(row.get("is_delay")),
        source=source,
        import_batch_id=import_batch_id,
        fetched_at=datetime.now(timezone.utc),
    )
    snapshot.raw_hash = metric_raw_hash(snapshot)
    return MetricRecord(content=content, metrics=snapshot)


def _validate_record_batch(records: list[MetricRecord]) -> list[MetricRecord]:
    errors: list[str] = []
    if len(records) > MAX_IMPORT_RECORDS:
        errors.append(f"单次最多导入 {MAX_IMPORT_RECORDS} 条记录")
    unique: list[MetricRecord] = []
    seen: dict[tuple, MetricRecord] = {}
    for index, record in enumerate(records, 1):
        key = (
            record.content.account_id,
            record.content.msgid or record.content.content_url,
            record.metrics.stat_date,
        )
        previous = seen.get(key)
        if previous:
            if previous.metrics.raw_hash == record.metrics.raw_hash:
                continue
            errors.append(f"第 {index} 条记录：同一文章同一统计日期存在不同指标")
            continue
        seen[key] = record
        unique.append(record)
    if errors:
        raise MetricsValidationError(errors)
    return unique


def records_from_official(payload: dict | list, account_id: str,
                          source: str = "official") -> list[MetricRecord]:
    items = payload.get("list", []) if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        raise ValueError("微信统计响应中的 list 不是数组")
    records: list[MetricRecord] = []
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("微信统计响应包含无效文章记录")
        details = item.get("detail_list") or [item]
        if not isinstance(details, list):
            raise ValueError("微信统计响应中的 detail_list 不是数组")
        for detail in details:
            if not isinstance(detail, dict):
                raise ValueError("微信统计响应包含无效指标记录")
            read_user = detail.get("read_user")
            if read_user is None:
                read_user = detail.get("int_page_read_user")
            if read_user is None:
                read_user = detail.get("ori_page_read_user")
            read_count = detail.get("read_count")
            if read_count is None:
                read_count = detail.get("int_page_read_count")
            if read_count is None:
                read_count = detail.get("ori_page_read_count")
            collection_user = detail.get("collection_user")
            if collection_user is None:
                collection_user = detail.get("fav_user")
            row = {
                "account_id": account_id,
                "msgid": item.get("msgid"),
                "msg_data_id": item.get("msg_data_id"),
                "article_index": item.get("article_index"),
                "article_id": item.get("article_id"),
                "content_url": item.get("content_url") or item.get("url"),
                "title": item.get("title"),
                "ref_date": item.get("ref_date") or item.get("publish_time"),
                "stat_date": detail.get("stat_date") or item.get("stat_date")
                or item.get("ref_date"),
                "read_user": read_user,
                "read_count": read_count,
                "share_user": detail.get("share_user"),
                "comment_count": detail.get("comment_count", 0),
                "collection_user": collection_user,
                "like_user": detail.get("like_user"),
                "zaikan_user": detail.get("zaikan_user"),
                "read_finish_rate": detail.get("read_finish_rate"),
                "read_delivery_rate": detail.get("read_delivery_rate"),
                "read_avg_activetime": detail.get("read_avg_activetime"),
                "read_source_json": detail.get("read_source_json") or detail.get("user_source"),
                "is_delay": detail.get("is_delay", False),
            }
            records.append(_build_record(row, account_id, source))
    return records


def _decode_upload(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise MetricsValidationError(["文件编码必须是 UTF-8 或 GB18030"])


def parse_metrics_import(filename: str, raw: bytes,
                         default_account_id: str) -> list[MetricRecord]:
    suffix = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if suffix not in {"csv", "json"}:
        raise MetricsValidationError(["仅支持 .csv 或 .json 文件"])
    if not raw:
        raise MetricsValidationError(["文件内容不能为空"])
    if len(raw) > MAX_IMPORT_BYTES:
        raise MetricsValidationError(["导入文件不能超过 5MB"])
    text = _decode_upload(raw)
    rows: list[dict] = []
    errors: list[str] = []
    if suffix == "csv":
        try:
            reader = csv.DictReader(io.StringIO(text))
            if not reader.fieldnames:
                raise MetricsValidationError(["CSV 缺少表头"])
            for line_number, row in enumerate(reader, 2):
                if not any(str(value or "").strip() for value in row.values()):
                    continue
                try:
                    rows.append(_normalise_row(row))
                except Exception as exc:  # noqa: BLE001 - report row with context
                    errors.append(f"第 {line_number} 行：{exc}")
        except MetricsValidationError:
            raise
        except Exception as exc:  # noqa: BLE001 - surface CSV parser failures
            errors.append(f"CSV 解析失败：{exc}")
    else:
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise MetricsValidationError([f"JSON 解析失败：第 {exc.lineno} 行第 {exc.colno} 列"]) from exc
        if isinstance(payload, dict) and isinstance(payload.get("list"), list):
            try:
                records = records_from_official(
                    payload, default_account_id, source="import")
                return _validate_record_batch(records)
            except ValueError as exc:
                raise MetricsValidationError([str(exc)]) from exc
        if isinstance(payload, dict):
            default_account_id = str(
                payload.get("account_id") or default_account_id or "").strip()
            payload = payload.get("records", payload.get("data"))
        if not isinstance(payload, list):
            raise MetricsValidationError(["JSON 必须是记录数组，或包含 records/data 数组"])
        for index, row in enumerate(payload, 1):
            if not isinstance(row, dict):
                errors.append(f"第 {index} 条记录不是对象")
                continue
            try:
                rows.append(_normalise_row(row))
            except Exception as exc:  # noqa: BLE001 - report row with context
                errors.append(f"第 {index} 条记录：{exc}")
    records: list[MetricRecord] = []
    for index, row in enumerate(rows, 1):
        try:
            records.append(_build_record(row, default_account_id, "import"))
        except ValueError as exc:
            errors.append(f"第 {index} 条记录：{exc}")
    try:
        records = _validate_record_batch(records)
    except MetricsValidationError as exc:
        errors.extend(exc.errors)
    if errors:
        raise MetricsValidationError(errors)
    if not records:
        raise MetricsValidationError(["文件中没有可导入的有效记录"])
    return records


def import_metrics_file(store, filename: str, raw: bytes,
                        account_id: str) -> dict:
    account_id = (account_id or "").strip()
    file_hash = hashlib.sha256(raw).hexdigest()
    existing = store.get_metric_import_batch(account_id, file_hash)
    if existing:
        return {
            **store.metric_import_batch_dict(existing),
            "duplicate_file": True,
        }
    records = parse_metrics_import(filename, raw, account_id)
    mismatched = sorted({
        record.content.account_id for record in records
        if record.content.account_id != account_id
    })
    if mismatched:
        raise MetricsValidationError([
            f"文件中的账号 ID 与当前导入账号 {account_id} 不一致：{'、'.join(mismatched)}"
        ])
    batch_id = store.create_metric_import_batch(
        account_id=account_id, file_hash=file_hash, filename=filename,
        format=filename.rsplit(".", 1)[-1].lower())
    stats = {
        "records": len(records), "inserted": 0, "updated": 0,
        "unchanged": 0, "anomalies": 0, "ignored": 0,
        "articles": 0,
    }
    article_ids: set[int] = set()
    try:
        for record in records:
            content_id, created = store.upsert_published_content(record.content)
            article_ids.add(content_id)
            record.metrics.published_content_id = content_id
            record.metrics.import_batch_id = batch_id
            result = store.upsert_metric_snapshot(record.metrics)
            key = {"anomaly": "anomalies"}.get(result.status, result.status)
            stats[key if key in stats else "unchanged"] += 1
            if created:
                stats["articles"] += 1
        stats["articles"] = len(article_ids)
        store.finish_metric_import_batch(batch_id, stats=stats)
    except Exception as exc:  # noqa: BLE001 - persist failed batch before surfacing
        store.finish_metric_import_batch(batch_id, error=str(exc))
        raise
    batch = store.get_metric_import_batch(account_id, file_hash)
    return {**store.metric_import_batch_dict(batch), "duplicate_file": False}


def _classify_wechat_error(exc: WeChatError) -> tuple[str, bool, str]:
    code = exc.errcode
    message = exc.errmsg or ""
    lowered = message.lower()
    if (code in {48002, 48004, 48005} or "未开放" in message
            or "not enabled" in lowered or "not open" in lowered):
        return "api_unavailable", False, "当前账号尚未开放文章统计接口，可先使用 CSV/JSON 导入。"
    if code in _PERMISSION_CODES or "权限" in message or "unauthorized" in lowered:
        return "permission_denied", False, "当前账号没有文章统计接口权限，请使用公众号后台导出 CSV/JSON 导入。"
    if code in _CREDENTIAL_CODES:
        return "credentials_invalid", False, "微信凭据无效或已过期，请检查 AppID 和 AppSecret。"
    if code in _RATE_LIMIT_CODES:
        return "rate_limited", False, "微信接口调用过于频繁，请稍后重试。"
    return "api_error", False, f"微信统计接口调用失败：{message or code}"


def probe_wechat_capability(store, client, account_id: str,
                            stat_date: date | None = None) -> WechatCapability:
    stat_date = stat_date or (date.today() - timedelta(days=1))
    checked_at = datetime.now(timezone.utc)
    if client is None:
        capability = WechatCapability(
            account_id=account_id, status="unconfigured", api_available=False,
            message="尚未配置微信 AppID/AppSecret，可先使用 CSV/JSON 导入。",
            checked_at=checked_at, stat_date=stat_date)
        store.upsert_wechat_analytics_state(capability)
        return capability
    try:
        payload = client.get_article_total_detail(stat_date)
        records = records_from_official(payload, account_id)
        if records:
            capability = WechatCapability(
                account_id=account_id, status="available", api_available=True,
                message="官方文章统计接口可用。", checked_at=checked_at,
                stat_date=stat_date, payload=payload)
        else:
            capability = WechatCapability(
                account_id=account_id, status="no_data", api_available=True,
                message="接口可用，但该日期没有文章统计数据；历史数据可先导入。",
                checked_at=checked_at, stat_date=stat_date, payload=payload)
    except WeChatError as exc:
        status, available, message = _classify_wechat_error(exc)
        capability = WechatCapability(
            account_id=account_id, status=status, api_available=available,
            message=message, error_code=exc.errcode, checked_at=checked_at,
            stat_date=stat_date)
    except (httpx.HTTPError, OSError) as exc:
        capability = WechatCapability(
            account_id=account_id, status="network_error", api_available=False,
            message=f"无法连接微信统计接口：{exc}", checked_at=checked_at,
            stat_date=stat_date)
    except ValueError as exc:
        capability = WechatCapability(
            account_id=account_id, status="api_error", api_available=False,
            message=f"微信统计响应无法解析：{exc}", checked_at=checked_at,
            stat_date=stat_date)
    store.upsert_wechat_analytics_state(capability)
    return capability


def sync_wechat_metrics(store, client, account_id: str,
                        stat_date: date) -> dict:
    capability = probe_wechat_capability(store, client, account_id, stat_date)
    result = {
        "ok": capability.status in {"available", "no_data"},
        "status": capability.status,
        "api_available": capability.api_available,
        "message": capability.message,
        "stat_date": stat_date.isoformat(),
        "records": 0,
        "inserted": 0,
        "updated": 0,
        "unchanged": 0,
        "anomalies": 0,
    }
    if not result["ok"]:
        return result
    records = records_from_official(capability.payload, account_id)
    for record in records:
        content_id, _created = store.upsert_published_content(record.content)
        record.metrics.published_content_id = content_id
        write = store.upsert_metric_snapshot(record.metrics)
        result["records"] += 1
        key = {"anomaly": "anomalies"}.get(write.status, write.status)
        result[key if key in result else "unchanged"] += 1
    store.mark_wechat_sync_success(account_id, stat_date)
    result["message"] = (
        f"已同步 {len(records)} 条指标快照。" if records
        else capability.message)
    return result
