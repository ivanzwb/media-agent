from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime
from statistics import median


SCORE_VERSION = "1"
AGE_BUCKETS = (1, 3, 7)
WEIGHTS = {
    "read_user": 0.60,
    "smoothed_comment_rate": 0.25,
    "share_rate": 0.10,
    "read_finish_rate": 0.05,
}
STATUS_LABELS = {
    "strengthen": "加强",
    "maintain": "维持",
    "reduce": "降低",
    "explore": "探索",
}
MIN_AUTO_BOOST_SAMPLES = 3


def normalize_content_format(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip().casefold()
    return text or "未分类"


def _iso_date(value: object) -> str:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return str(value or "").strip()[:10]


def _select_snapshots(rows) -> list[tuple[int, object]]:
    by_content: dict[int, list[object]] = defaultdict(list)
    for row in rows:
        by_content[int(row["published_content_id"])].append(row)
    selected: list[tuple[int, object]] = []
    for bucket in AGE_BUCKETS:
        for content_id in sorted(by_content):
            candidates = [
                row for row in by_content[content_id]
                if int(row["age_days"]) >= bucket
            ]
            if candidates:
                row = min(
                    candidates,
                    key=lambda item: (
                        int(item["age_days"]), str(item["stat_date"]),
                        int(item["metric_id"]),
                    ),
                )
                selected.append((bucket, row))
    return selected


def _resolve_window(selected, start: str, end: str) -> tuple[str, str]:
    if start and end and start > end:
        raise ValueError("开始日期不能晚于结束日期")
    dates = sorted(str(row["stat_date"]) for _bucket, row in selected)
    if start and end:
        return start, end
    if start:
        return start, dates[-1] if dates else start
    if end:
        return dates[0] if dates else end, end
    if dates:
        return dates[0], dates[-1]
    return "", ""


def _midrank(values: list[float], value: float) -> float:
    return (
        sum(item < value for item in values)
        + 0.5 * sum(item == value for item in values)
    ) / len(values)


def _metric_values(row) -> dict:
    read_user = float(row["read_user"])
    comment_count = float(row["comment_count"])
    share_user = row["share_user"]
    return {
        "read_user": read_user,
        "smoothed_comment_rate": (comment_count + 1.0) / (read_user + 50.0),
        "share_rate": (
            float(share_user) / max(read_user, 1.0)
            if share_user is not None else None
        ),
        "read_finish_rate": row["read_finish_rate"],
    }


def _score_cohort(entries: list[tuple[int, object]], *,
                  window_start: str, window_end: str):
    values = [_metric_values(row) for _bucket, row in entries]
    percentile_values = {
        "read_user": [item["read_user"] for item in values],
        "smoothed_comment_rate": [
            item["smoothed_comment_rate"] for item in values
        ],
        "share_rate": [
            item["share_rate"] for item in values
            if item["share_rate"] is not None
        ],
    }
    scored = []
    for (bucket, row), metrics in zip(entries, values):
        percentiles = {}
        for name, cohort_values in percentile_values.items():
            value = metrics[name]
            percentiles[name] = (
                _midrank(cohort_values, float(value))
                if value is not None else None
            )
        contributions = {}
        normalized_weights = {}
        numerator = 0.0
        available_weight = 0.0
        missing = []
        for name, weight in WEIGHTS.items():
            value = metrics[name]
            if value is None:
                missing.append(name)
                continue
            if name == "read_finish_rate":
                metric_value = float(value)
            else:
                metric_value = float(percentiles[name])
            numerator += weight * metric_value
            available_weight += weight
            contributions[name] = weight
            normalized_weights[name] = weight
        score = 100.0 * numerator / available_weight
        for name in contributions:
            contributions[name] = round(
                100.0 * contributions[name] * (
                    float(metrics[name]) if name == "read_finish_rate"
                    else float(percentiles[name])
                ) / available_weight,
                6,
            )
            normalized_weights[name] = round(
                normalized_weights[name] / available_weight, 6)
        evidence = {
            "score_kind": "topic_performance",
            "account_id": row["account_id"],
            "published_content_id": int(row["published_content_id"]),
            "title": row["title"],
            "content_url": row["content_url"],
            "published_at": row["published_at"] or row["ref_date"],
            "analysis_id": int(row["analysis_id"]),
            "analysis_version": int(row["analysis_version"]),
            "topic_id": row["topic_id"],
            "main_topic_id": row["main_topic_id"],
            "topic_name": row["topic_name"],
            "content_format": normalize_content_format(row["content_format"]),
            "target_age_days": bucket,
            "age_days": int(row["age_days"]),
            "snapshot_id": int(row["metric_id"]),
            "stat_date": row["stat_date"],
            "read_user": int(row["read_user"]),
            "comment_count": int(row["comment_count"]),
            "share_user": row["share_user"],
            "read_finish_rate": row["read_finish_rate"],
            "smoothed_comment_rate": round(
                metrics["smoothed_comment_rate"], 10),
            "share_rate": (
                round(metrics["share_rate"], 10)
                if metrics["share_rate"] is not None else None
            ),
            "percentiles": {
                name: round(value, 6) if value is not None else None
                for name, value in percentiles.items()
            },
            "score": round(score, 6),
            "weighted_contributions": contributions,
            "normalized_weights": normalized_weights,
            "missing_metrics": missing,
            "cohort_size": len(entries),
            "cohort": {
                "account_id": row["account_id"],
                "target_age_days": bucket,
                "actual_age_days": int(row["age_days"]),
                "content_format": normalize_content_format(
                    row["content_format"]),
                "window_start": window_start or None,
                "window_end": window_end or None,
            },
            "is_delay": bool(row["is_delay"]),
            "is_anomaly": bool(row["is_anomaly"]),
            "anomaly_reason": row["anomaly_reason"],
            "source": row["source"],
            "raw_hash": row["raw_hash"],
        }
        scored.append((evidence, score))
    return scored


def _median_or_none(values):
    present = [float(value) for value in values if value is not None]
    return round(median(present), 6) if present else None


def _input_hash(selected, *, account_id: str, window_start: str,
                window_end: str) -> str:
    rows = []
    for bucket, row in selected:
        rows.append([
            bucket, row["account_id"], row["published_content_id"],
            row["analysis_id"], row["analysis_version"], row["topic_id"],
            row["main_topic_id"], row["topic_name"], row["content_format"],
            row["metric_id"], row["stat_date"], row["age_days"],
            row["read_user"], row["comment_count"], row["share_user"],
            row["read_finish_rate"], row["is_anomaly"], row["anomaly_reason"],
            row["source"],
        ])
    payload = {
        "score_version": SCORE_VERSION,
        "weights": WEIGHTS,
        "age_buckets": AGE_BUCKETS,
        "account_id": account_id,
        "window_start": window_start,
        "window_end": window_end,
        "rows": rows,
    }
    raw = json.dumps(
        payload, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def score_topics(store, *, account_id: str = "",
                 start_date=None, end_date=None,
                 persist: bool = True) -> dict:
    account_id = str(account_id or "").strip()
    start = _iso_date(start_date)
    end = _iso_date(end_date)
    if start and end and start > end:
        raise ValueError("开始日期不能晚于结束日期")
    rows = store.list_scoring_snapshots(
        account_id=account_id or None, start_date=start or None,
        end_date=end or None)
    selected = _select_snapshots(rows)
    window_start, window_end = _resolve_window(selected, start, end)
    input_hash = _input_hash(
        selected, account_id=account_id, window_start=window_start,
        window_end=window_end)

    cohorts: dict[tuple, list[tuple[int, object]]] = defaultdict(list)
    for bucket, row in selected:
        key = (
            row["account_id"], bucket, int(row["age_days"]),
            normalize_content_format(row["content_format"]),
            window_start, window_end,
        )
        cohorts[key].append((bucket, row))

    evidence_by_topic: dict[tuple, list[dict]] = defaultdict(list)
    for key in sorted(cohorts):
        scored = _score_cohort(
            cohorts[key], window_start=window_start, window_end=window_end)
        for evidence, _raw_score in scored:
            topic_key = (
                evidence["account_id"], evidence["topic_id"], key[1], key[3],
            )
            evidence_by_topic[topic_key].append(evidence)

    items = []
    for (row_account_id, topic_id, bucket, content_format) in sorted(
            evidence_by_topic):
        articles = sorted(
            evidence_by_topic[(row_account_id, topic_id, bucket, content_format)],
            key=lambda item: item["published_content_id"],
        )
        sample_count = len(articles)
        topic_score = round(median(item["score"] for item in articles), 6)
        confidence = round(sample_count / (sample_count + 3), 6)
        if sample_count < MIN_AUTO_BOOST_SAMPLES:
            status = "explore"
        elif topic_score >= 70:
            status = "strengthen"
        elif topic_score >= 45:
            status = "maintain"
        else:
            status = "reduce"
        age_groups = Counter(item["age_days"] for item in articles)
        explanation = {
            "method": "cohort_midrank_median",
            "formula": (
                "100 * sum(weight * metric_value) / "
                "sum(available_weights)"
            ),
            "weights": dict(WEIGHTS),
            "cohort_dimensions": [
                "account_id", "target_age_days", "actual_age_days",
                "content_format", "window_start", "window_end",
            ],
            "aggregation": "median",
            "confidence_formula": "n / (n + 3)",
            "minimum_auto_boost_samples": MIN_AUTO_BOOST_SAMPLES,
            "article_ids": [item["published_content_id"] for item in articles],
            "actual_age_groups": [
                {"age_days": age, "sample_count": count}
                for age, count in sorted(age_groups.items())
            ],
            "aggregate_indices": (
                "read/comment/share indices are medians of article "
                "percentiles; finish_rate is the median observed rate"
            ),
        }
        first = articles[0]
        items.append({
            "score_kind": "topic_performance",
            "score_version": SCORE_VERSION,
            "account_id": row_account_id,
            "topic_id": topic_id,
            "main_topic_id": first["main_topic_id"],
            "topic_name": first["topic_name"],
            "age_bucket": bucket,
            "content_format": content_format,
            "window_start": window_start or None,
            "window_end": window_end or None,
            "sample_count": sample_count,
            "score": topic_score,
            "read_index": _median_or_none(
                item["percentiles"]["read_user"] for item in articles),
            "comment_index": _median_or_none(
                item["percentiles"]["smoothed_comment_rate"]
                for item in articles),
            "share_index": _median_or_none(
                item["percentiles"]["share_rate"] for item in articles),
            "finish_rate": _median_or_none(
                item["read_finish_rate"] for item in articles),
            "confidence": confidence,
            "status": status,
            "status_label": STATUS_LABELS[status],
            "weights": dict(WEIGHTS),
            "explanation": explanation,
            "input_hash": input_hash,
        })

    items.sort(key=lambda item: (
        -item["score"], -item["confidence"], item["topic_name"].casefold(),
        item["age_bucket"], item["content_format"], item["account_id"],
    ))
    if persist:
        store.replace_topic_scores(
            account_id, items, score_version=SCORE_VERSION,
            replace_all_windows=not (start or end),
            window_start=window_start, window_end=window_end)
    return {
        "score_kind": "topic_performance",
        "score_version": SCORE_VERSION,
        "age_buckets": list(AGE_BUCKETS),
        "weights": dict(WEIGHTS),
        "stat_window": {
            "start_date": window_start or None,
            "end_date": window_end or None,
        },
        "input_hash": input_hash,
        "items": items,
        "evidence": dict(evidence_by_topic),
    }
