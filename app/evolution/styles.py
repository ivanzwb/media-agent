from __future__ import annotations

import json
import logging
import re
import unicodedata
from datetime import datetime, timezone
from statistics import median

from app.evolution.analysis import normalize_body, resolve_analysis_input
from app.evolution.models import TopicStyleProfile
from app.llm.base import LLMProvider
from app.models import slugify
from app.pipeline import styles as rewrite_styles
from app.pipeline.style_learner import analyse_samples
from app.pipeline.styles import RewriteStyle


logger = logging.getLogger(__name__)

MIN_SHADOW_COMPARISONS = 3
DEFAULT_MIN_SCORE = 60.0
DEFAULT_MIN_AGE_DAYS = 7
ANALYSIS_FIELDS = (
    "tone", "sentence_structure", "opening_hook", "paragraph_layout",
    "rhetoric", "title_pattern", "ending_pattern",
)


def _compact(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return re.sub(r"[^\w\u3400-\u9fff]+", "", text)


def _shingles(text: str, width: int = 12) -> set[str]:
    if len(text) < width:
        return {text} if text else set()
    return {text[index:index + width]
            for index in range(len(text) - width + 1)}


def validate_style_profile(style: dict, samples: list[dict]) -> None:
    if not isinstance(style, dict):
        raise ValueError("风格档案必须是对象")
    guidance = str(style.get("guidance") or "").strip()
    if not guidance:
        raise ValueError("风格档案缺少可执行指引")
    analysis = style.get("analysis")
    if not isinstance(analysis, dict):
        raise ValueError("风格分析必须是对象")
    texts = [
        str(style.get("name") or ""),
        str(style.get("description") or ""),
        str(style.get("prompt") or ""),
        guidance,
        *(str(analysis.get(field) or "") for field in ANALYSIS_FIELDS),
    ]
    joined = "\n".join(texts)
    if re.search(r"https?://|作者|笔者|本人|账号名|来源公众号", joined):
        raise ValueError("风格档案不能包含文章来源或作者身份")
    if re.search(r"\d{2,}", joined):
        raise ValueError("风格档案不能包含具体数据")
    compact = _compact(joined)
    profile_shingles = _shingles(compact)
    for sample in samples:
        title = _compact(sample.get("title"))
        if len(title) >= 4 and title in compact:
            raise ValueError("风格档案不能复制样本标题")
        source_name = _compact(sample.get("source_name"))
        if len(source_name) >= 3 and source_name in compact:
            raise ValueError("风格档案不能包含样本来源身份")
        content = str(sample.get("content") or "")
        compact_content = _compact(content)
        for sentence in re.split(r"[。！？!?\n]+", content):
            key = _compact(sentence)
            if len(key) >= 8 and key in compact:
                raise ValueError("风格档案不能复制样本原句")
        if len(compact_content) >= 12 \
                and _shingles(compact_content) & profile_shingles:
            raise ValueError("风格档案不能包含样本文本片段")


def _build_style(analysis: dict, topic_name: str, name: str = "") -> dict:
    guidance = str(analysis.get("style_guidance") or "").strip()
    if not guidance:
        raise ValueError("AI 返回的风格分析缺少可执行指引")
    style_name = (
        name.strip()
        or str(analysis.get("suggested_name") or "").strip()
        or f"{topic_name}主题风格"
    )
    description = str(analysis.get("description") or "").strip()
    prompt = str(analysis.get("system_prompt") or "").strip()
    if not prompt:
        prompt = (
            f"你是一位擅长「{style_name}」的中文编辑。"
            "只改变表达方式，不改变原文事实。"
        )
    return {
        "name": style_name,
        "description": description,
        "prompt": prompt,
        "guidance": guidance,
        "style_guidance": guidance,
        "instruction": rewrite_styles.build_learned_instruction(guidance),
        "analysis": {
            field: str(analysis.get(field) or "").strip()
            for field in ANALYSIS_FIELDS
        },
    }


def _normalise_samples(samples: list[dict]) -> list[dict]:
    if not isinstance(samples, list) or not 1 <= len(samples) <= 10:
        raise ValueError("请提供 1-10 篇风格样本")
    out = []
    for index, sample in enumerate(samples, 1):
        if not isinstance(sample, dict):
            raise ValueError(f"第 {index} 篇样本格式无效")
        content = normalize_body(sample.get("content"))
        if len(content) < 100:
            raise ValueError(f"第 {index} 篇样本正文过短（至少 100 字）")
        out.append({
            "title": str(sample.get("title") or f"样本 {index}").strip()[:200],
            "content": content[:12000],
            "source_name": str(sample.get("source_name") or "").strip(),
        })
    return out


def learn_topic_style(
        store, provider: LLMProvider, *, topic_id: str, topic_name: str,
        samples: list[dict], scope: dict | None = None,
        sample_article_ids: list[int] | None = None,
        sample_scores: list[float] | None = None,
        name: str = "") -> dict:
    samples = _normalise_samples(samples)
    analysis = analyse_samples(samples, provider)
    style = _build_style(analysis, topic_name, name)
    validate_style_profile(style, samples)
    version = store.next_topic_style_version(topic_id)
    profile_id = f"topic-style-{slugify(topic_id)}-v{version}"[:100]
    now = datetime.now(timezone.utc)
    profile = TopicStyleProfile(
        id=profile_id,
        topic_id=topic_id,
        name=style["name"],
        version=version,
        style=style,
        status="shadow",
        scope=dict(scope or {}),
        sample_article_ids=[
            int(item) for item in (sample_article_ids or [])],
        sample_scores=[
            float(item) for item in (sample_scores or [])],
        sample_count=len(samples),
        created_at=now,
    )
    store.save_topic_style_profile(profile)
    return store.get_topic_style_profile(profile_id)


def profile_to_rewrite_style(profile: dict) -> RewriteStyle:
    style = profile.get("style") or {}
    instruction = str(style.get("instruction") or "")
    if "{content}" not in instruction:
        raise ValueError("风格档案指令缺少 {content} 占位符")
    return RewriteStyle(
        id=profile["id"],
        name=profile["name"],
        description=str(style.get("description") or ""),
        prompt=str(style.get("prompt") or ""),
        instruction=instruction,
        is_builtin=False,
        is_default=False,
        examples=[],
        learned_from=[],
        origin="learned",
        analysis=dict(style.get("analysis") or {}),
    )


def resolve_evolution_style(store, topic_id: str, *,
                            shadow: bool = False) -> RewriteStyle | None:
    profile = (
        store.get_shadow_topic_style(topic_id) if shadow
        else store.get_active_topic_style(topic_id)
    )
    return profile_to_rewrite_style(profile) if profile else None


def collect_high_performing_samples(
        store, evidence: list[dict], *, min_score: float = DEFAULT_MIN_SCORE,
        min_age_days: int = DEFAULT_MIN_AGE_DAYS, limit: int = 6,
        proxy: str | None = None, timeout: float = 30.0,
        fetcher=None) -> tuple[list[dict], list[int], list[float]]:
    ordered = sorted(
        evidence,
        key=lambda item: (
            -float(item.get("score") or 0),
            int(item.get("published_content_id") or 0),
        ),
    )
    samples: list[dict] = []
    sample_ids: list[int] = []
    sample_scores: list[float] = []
    seen: set[int] = set()
    for item in ordered:
        content_id = int(item.get("published_content_id") or 0)
        score = float(item.get("score") or 0)
        if not content_id or content_id in seen:
            continue
        if score < min_score or int(item.get("age_days") or 0) < min_age_days:
            continue
        content = store.get_published_content(content_id)
        if not content:
            continue
        try:
            body, _source = resolve_analysis_input(
                store, content, fetcher=fetcher, proxy=proxy, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - skip one unusable sample
            logger.warning(
                "风格样本正文不可用：content_id=%s error=%s", content_id, exc)
            continue
        body = normalize_body(body)
        if len(body) < 100:
            continue
        seen.add(content_id)
        samples.append({
            "title": str(content["title"] or f"样本 {len(samples) + 1}"),
            "content": body[:12000],
        })
        sample_ids.append(content_id)
        sample_scores.append(round(score, 6))
        if len(samples) >= max(1, limit):
            break
    return samples, sample_ids, sample_scores


def learn_topic_style_from_evidence(
        store, provider: LLMProvider, *, topic_id: str, evidence: list[dict],
        topic_name: str = "", scope: dict | None = None,
        min_score: float = DEFAULT_MIN_SCORE,
        min_age_days: int = DEFAULT_MIN_AGE_DAYS,
        limit: int = 6, proxy: str | None = None, timeout: float = 30.0,
        fetcher=None) -> dict:
    samples, sample_ids, sample_scores = collect_high_performing_samples(
        store, evidence, min_score=min_score, min_age_days=min_age_days,
        limit=limit, proxy=proxy, timeout=timeout, fetcher=fetcher)
    if not samples:
        raise ValueError("没有达到门槛的成熟高表现样本")
    if not topic_name:
        topic_name = str(evidence[0].get("topic_name") or topic_id)
    if scope is None:
        scope = {
            "topic_id": topic_id,
            "main_topic_id": evidence[0].get("main_topic_id"),
            "content_format": evidence[0].get("content_format"),
        }
    return learn_topic_style(
        store, provider, topic_id=topic_id, topic_name=topic_name,
        samples=samples, scope=scope, sample_article_ids=sample_ids,
        sample_scores=sample_scores)


def shadow_comparison_readiness(store, profile: dict, *,
                                cutoff: datetime) -> dict:
    comparisons = store.list_style_comparisons(
        shadow_style_profile_id=profile["id"], limit=500)
    latest_by_article = {}
    for comparison in comparisons:
        finished_at = comparison.get("finished_at") or comparison["created_at"]
        if finished_at > cutoff.isoformat():
            continue
        article_id = int(comparison["article_id"])
        latest_by_article.setdefault(article_id, comparison)
    mature = [
        item for item in latest_by_article.values()
        if item["status"] == "completed"
        and item["baseline_quality_score"] is not None
        and item["shadow_quality_score"] is not None
    ]
    deltas = [
        float(item["shadow_quality_score"]) - float(item["baseline_quality_score"])
        for item in mature
    ]
    median_delta = median(deltas) if deltas else None
    created_at = datetime.fromisoformat(profile["created_at"])
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return {
        "comparison_count": len(latest_by_article),
        "mature_count": len(mature),
        "shadow_win_count": sum(delta > 0 for delta in deltas),
        "median_quality_delta": median_delta,
        "eligible": bool(
            profile["sample_count"] >= MIN_SHADOW_COMPARISONS
            and created_at <= cutoff
            and len(mature) >= MIN_SHADOW_COMPARISONS
            and median_delta is not None
            and median_delta > 0
        ),
    }


def style_profile_summary(profile: dict) -> dict:
    return {
        "id": profile["id"],
        "topic_id": profile["topic_id"],
        "name": profile["name"],
        "version": profile["version"],
        "status": profile["status"],
        "scope": profile["scope"],
        "sample_count": profile["sample_count"],
        "sample_scores": profile["sample_scores"],
        "created_at": profile["created_at"],
        "activated_at": profile["activated_at"],
    }