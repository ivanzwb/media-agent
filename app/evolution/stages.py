from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from app.evolution import analytics, scoring
from app.evolution.analysis import analyze_published_contents
from app.evolution.service import EvolutionStageSkipped
from app.evolution.styles import (
    collect_high_performing_samples,
    learn_topic_style,
    shadow_comparison_readiness,
    style_profile_summary,
)
from app.llm.providers.mock import MockProvider


def sync_metrics_stage(
        store, client, *, account_id: str, stat_date: date,
        progress=None) -> dict:
    if progress:
        progress("sync", 0, 1)
    if not account_id:
        raise EvolutionStageSkipped(
            "请先配置微信 AppID 或导入账号 ID",
            {"next_action": "配置微信 AppID 或导入 CSV/JSON"})
    result = analytics.sync_wechat_metrics(
        store, client, account_id, stat_date)
    if not result.get("ok"):
        return {
            **result,
            "_task_status": "failed",
            "_error": result.get("message") or "微信指标同步失败",
            "next_action": "检查微信接口权限与凭据，或导入 CSV/JSON",
        }
    if result.get("status") == "no_data" or not result.get("records"):
        return {
            **result,
            "_task_status": "skipped",
            "next_action": "确认账号已发布文章，或从公众号后台导入 CSV/JSON",
        }
    if progress:
        progress("sync", 1, 1)
    return result


def analyze_and_score_stage(
        store, provider, *, account_id: str, settings, feeds_config=None,
        proxy: str | None = None, model_name: str = "", progress=None) -> dict:
    if progress:
        progress("analyze", 0, 1)
    overview = store.metrics_overview(account_id or None)
    if not overview.get("snapshots"):
        raise EvolutionStageSkipped(
            "还没有真实指标快照，已保留现有主题评分",
            {"next_action": "先同步微信数据或导入 CSV/JSON"})
    contents = store.list_published_contents(account_id or None, limit=1000)
    if not contents:
        raise EvolutionStageSkipped(
            "还没有可分析的发布文章",
            {"next_action": "先完成发布身份关联或导入文章指标"})
    if isinstance(provider, MockProvider):
        raise ValueError("模拟模型不能生成真实内容画像，请配置真实 LLM 后再分析")

    analysis = analyze_published_contents(
        store, provider,
        content_ids=[int(row["id"]) for row in contents],
        feeds_config=feeds_config, proxy=proxy, model_name=model_name)
    if not analysis["analyzed"] and not analysis["cached"]:
        first_error = next(
            (item.get("error") for item in analysis["results"]
             if item.get("status") == "failed"),
            "没有成功生成内容画像",
        )
        raise RuntimeError(f"文章分析失败：{first_error}")
    if progress:
        progress("score", analysis["analyzed"] + analysis["cached"],
                 analysis["total"])
    end = date.today()
    start = end - timedelta(days=settings.stat_window_days - 1)
    score_result = scoring.score_topics(
        store, account_id=account_id,
        start_date=start.isoformat(), end_date=end.isoformat(), persist=False)
    if not score_result["items"]:
        raise EvolutionStageSkipped(
            "暂无符合统计窗口和年龄分桶的评分证据，已保留现有主题评分",
            {"next_action": "等待文章成熟或调整统计窗口后重试"})
    score_result = scoring.score_topics(
        store, account_id=account_id,
        start_date=start.isoformat(), end_date=end.isoformat(), persist=True)

    styles = _learn_styles(
        store, provider, score_result, settings=settings,
        proxy=proxy, progress=progress)
    if progress:
        progress("done", 1, 1)
    return {
        "analysis": analysis,
        "scores": {
            "score_version": score_result["score_version"],
            "stat_window": score_result["stat_window"],
            "input_hash": score_result["input_hash"],
            "total": len(score_result["items"]),
            "items": score_result["items"],
            "persisted": bool(score_result["items"]),
        },
        "styles": styles,
    }


def _learn_styles(store, provider, score_result: dict, *, settings,
                  proxy: str | None, progress) -> dict:
    groups: dict[tuple[str, str], list[dict]] = {}
    for evidence in score_result.get("evidence", {}).values():
        for item in evidence:
            topic_id = str(item.get("topic_id") or "")
            content_format = str(item.get("content_format") or "")
            if topic_id:
                groups.setdefault((topic_id, content_format), []).append(item)
    existing = {
        (profile["topic_id"], tuple(sorted(profile["sample_article_ids"])))
        for profile in store.list_topic_style_profiles(limit=500)
    }
    created = []
    errors = []
    skipped = 0
    ordered = sorted(
        groups.items(),
        key=lambda pair: max(float(item.get("score") or 0) for item in pair[1]),
        reverse=True,
    )
    for (topic_id, content_format), evidence in ordered:
        if progress:
            progress("learn_styles", len(created), len(ordered))
        try:
            samples, sample_ids, sample_scores = collect_high_performing_samples(
                store, evidence, min_score=60, min_age_days=7, limit=6,
                proxy=proxy)
            signature = (topic_id, tuple(sorted(sample_ids)))
            if not samples or signature in existing:
                skipped += 1
                continue
            first = evidence[0]
            profile = learn_topic_style(
                store, provider, topic_id=topic_id,
                topic_name=str(first.get("topic_name") or topic_id),
                samples=samples, sample_article_ids=sample_ids,
                sample_scores=sample_scores,
                scope={
                    "topic_id": topic_id,
                    "main_topic_id": first.get("main_topic_id"),
                    "content_format": content_format,
                    "account_id": first.get("account_id"),
                },
            )
            existing.add(signature)
            created.append(style_profile_summary(profile))
        except Exception as exc:
            errors.append({"topic_id": topic_id, "error": str(exc)})

    activated = []
    if settings.auto_activate_style:
        cutoff = datetime.now(timezone.utc) - timedelta(days=settings.shadow_days)
        for profile in store.list_topic_style_profiles(status="shadow", limit=500):
            readiness = shadow_comparison_readiness(store, profile, cutoff=cutoff)
            if not readiness["eligible"]:
                continue
            active = store.activate_topic_style_profile(profile["id"])
            if active:
                activated.append(style_profile_summary(active))
    return {
        "created": created,
        "activated": activated,
        "skipped": skipped,
        "errors": errors,
    }
