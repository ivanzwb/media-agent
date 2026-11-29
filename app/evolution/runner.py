from __future__ import annotations

import json
import logging
import re
import threading
import unicodedata
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

from app.evolution.collection import (
    CANDIDATES_PER_SOURCE, FALLBACK_DAYS, GLOBAL_LIMIT, LOOKBACK_DAYS,
    MAX_PER_SOURCE, MAX_SOURCES, MIN_WINDOW_CANDIDATES,
    collect_with_budget, discover_round_candidates,
)
from app.evolution.discovery import (
    EXPLORE_ARTICLES, MAX_EXPLORE_TOPICS, MAX_HIGH_TOPICS,
    _is_relevant, canonical_source_url, discover_sources_for_topics,
    select_round_topics, source_domain,
)
from app.evolution.scoring import SCORE_VERSION, score_topics
from app.evolution.styles import resolve_evolution_style
from app.feeds import ORIGIN_EVOLUTION, SourceConfig, load_feeds
from app.pipeline.images import strip_image_prompts
from app.pipeline.rewriter import rewrite
from app.pipeline.sanitizer import load_words, sanitize_draft
from app.pipeline.score import grade_draft

logger = logging.getLogger(__name__)

_DEFAULT_JOB_LOCK = threading.Lock()
_ACTIONABLE_SOURCES = {"planned", "verified", "added", "updated"}


class EvolutionRunCancelled(Exception):
    pass


class EvolutionBusy(Exception):
    pass


@dataclass
class EvolutionRunOptions:
    mode: str = "execute"
    account_id: str = ""
    stat_window_days: int = 30
    max_articles: int = GLOBAL_LIMIT
    max_sources: int = MAX_SOURCES
    max_per_source: int = MAX_PER_SOURCE
    lookback_days: int = LOOKBACK_DAYS
    fallback_days: int = FALLBACK_DAYS
    min_window_candidates: int = MIN_WINDOW_CANDIDATES
    max_high_topics: int = MAX_HIGH_TOPICS
    max_explore_topics: int = MAX_EXPLORE_TOPICS
    explore_articles: int = EXPLORE_ARTICLES
    auto_discover_sources: bool = True
    source_timeout: float = 15.0
    body_timeout: float = 20.0

    def __post_init__(self) -> None:
        self.mode = str(self.mode).strip().lower().replace("-", "_")
        self.account_id = str(self.account_id or "").strip()
        for name in (
                "max_articles", "max_sources", "max_per_source", "stat_window_days",
                "lookback_days", "fallback_days", "min_window_candidates",
                "max_high_topics", "max_explore_topics", "explore_articles"):
            setattr(self, name, int(getattr(self, name)))
        self.source_timeout = float(self.source_timeout)
        self.body_timeout = float(self.body_timeout)

    def validate(self) -> None:
        if self.mode not in {"dry_run", "execute"}:
            raise ValueError("进化运行模式必须是 dry-run 或 execute")
        limits = {
            "stat_window_days": (1, 365),
            "max_articles": (1, GLOBAL_LIMIT),
            "max_sources": (1, MAX_SOURCES),
            "max_per_source": (1, MAX_PER_SOURCE),
            "lookback_days": (1, 365),
            "fallback_days": (1, 3650),
            "min_window_candidates": (0, GLOBAL_LIMIT),
            "max_high_topics": (0, MAX_HIGH_TOPICS),
            "max_explore_topics": (0, MAX_EXPLORE_TOPICS),
            "explore_articles": (0, 2),
            "source_timeout": (0.1, 300.0),
            "body_timeout": (0.1, 300.0),
        }
        for name, (minimum, maximum) in limits.items():
            value = getattr(self, name)
            if not minimum <= value <= maximum:
                raise ValueError(f"{name} 必须在 {minimum} 到 {maximum} 之间")
        if self.fallback_days < self.lookback_days:
            raise ValueError("扩大后的时间窗口不能小于初始窗口")
        if self.explore_articles > self.max_articles:
            raise ValueError("探索主题文章数不能超过全轮上限")

    def as_dict(self) -> dict:
        return asdict(self)


@contextmanager
def _job_guard(job_lock=None):
    lock = job_lock or _DEFAULT_JOB_LOCK
    if not lock.acquire(blocking=False):
        raise EvolutionBusy("已有重型任务正在进行")
    try:
        yield
    finally:
        lock.release()


def _now(value: datetime | None = None) -> datetime:
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _plan_key(plan: dict) -> tuple[str, str]:
    return str(plan.get("account_id") or ""), str(plan.get("topic_id") or "")


def _topic_key(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"\s+", "", text).casefold()


def _source_matches(source: SourceConfig, plan: dict) -> bool:
    names = {
        _topic_key(value)
        for value in [plan.get("topic_name"), *source.topics,
                      *source.recommended_topics]
        if _topic_key(value)
    }
    topic_names = {_topic_key(plan.get("topic_name"))}
    return bool(topic_names & names)


def _candidate_source(item: dict) -> SourceConfig:
    url = canonical_source_url(str(item.get("url") or ""))
    source_type = str(item.get("type") or "").lower()
    if source_type not in {"rss", "scrape"}:
        source_type = "rss" if re.search(
            r"(?:rss|feed|atom|\.xml)(?:$|[/?])", url, re.I) else "scrape"
    topic_name = str(item.get("topic_name") or "").strip()
    return SourceConfig(
        name=str(item.get("name") or source_domain(url) or url)[:200],
        type=source_type,
        url=url,
        topics=[topic_name] if topic_name else [],
        mode="list" if source_type == "scrape" else "single",
        enabled=True,
        origin=ORIGIN_EVOLUTION,
        recommended_topics=[topic_name] if topic_name else [],
        recommend_reason=str(item.get("reason") or "")[:500],
    )


def _select_sources(feeds_path, plans: list[dict], report: dict,
                    max_sources: int) -> tuple[list[SourceConfig], dict, dict]:
    configured = load_feeds(feeds_path)
    sources = list(configured.sources)
    known_domains = {source_domain(source.url) for source in sources}
    for item in report.get("candidates", []):
        if item.get("status") not in _ACTIONABLE_SOURCES:
            continue
        domain = str(item.get("domain") or source_domain(item.get("url", "")))
        if not domain or domain in known_domains:
            continue
        sources.append(_candidate_source(item))
        known_domains.add(domain)

    by_plan: list[list[SourceConfig]] = []
    for plan in plans:
        matches = [
            source for source in sources
            if source.enabled and _source_matches(source, plan)
        ]
        matches.sort(key=lambda source: (
            -(source.success_rate if source.success_rate is not None else -1),
            source.name.casefold(), source.url,
        ))
        by_plan.append(matches)

    selected: list[SourceConfig] = []
    assignments: dict[str, dict] = {}
    positions = [0] * len(plans)
    while len(selected) < max_sources:
        added = False
        for index, plan in enumerate(plans):
            if len(selected) >= max_sources:
                break
            matches = by_plan[index]
            position = positions[index]
            if position >= len(matches):
                continue
            source = matches[position]
            positions[index] += 1
            if source.url in assignments:
                continue
            selected.append(source)
            assignments[source.url] = plan
            added = True
        if not added:
            break
    by_name = {source.name: assignments[source.url] for source in selected}
    snapshot = {
        "selected": [asdict(source) for source in selected],
        "discovery": report,
    }
    return selected, by_name, snapshot


def _resolve_score_ids(store, plans: list[dict]) -> None:
    persisted = store.list_topic_scores(limit=1000)
    for plan in plans:
        match = next((item for item in persisted if (
            str(item.get("account_id") or "") == str(plan.get("account_id") or "")
            and item.get("topic_id") == plan.get("topic_id")
            and int(item.get("age_bucket") or 0) == int(plan.get("age_bucket") or 0)
            and item.get("content_format") == plan.get("content_format")
            and item.get("score_version") == plan.get("score_version", SCORE_VERSION)
            and item.get("input_hash") == plan.get("input_hash")
        )), None)
        plan["topic_score_id"] = match["id"] if match else None


def _allocate(items, source_plans: dict[str, dict], plans: list[dict]):
    quotas = {_plan_key(plan): int(plan.get("article_quota") or 0) for plan in plans}
    used: dict[tuple[str, str], int] = {}
    explore_used = 0
    allocations = []
    filtered = 0
    quota_skipped = 0
    for item in items:
        plan = source_plans.get(item.source_name)
        if plan is None:
            filtered += 1
            continue
        terms = [str(plan.get("topic_name") or ""),
                 *(plan.get("directions") or [])]
        relevant, _matched = _is_relevant([item], terms)
        if not relevant:
            filtered += 1
            continue
        key = _plan_key(plan)
        if used.get(key, 0) >= quotas.get(key, 0):
            quota_skipped += 1
            continue
        if plan.get("kind") == "explore" and explore_used >= 2:
            quota_skipped += 1
            continue
        used[key] = used.get(key, 0) + 1
        if plan.get("kind") == "explore":
            explore_used += 1
        allocations.append((item, plan))
    return allocations, filtered, quota_skipped


def _article_snapshot(article, plan: dict, status: str, **extra) -> dict:
    published_at = article.published_at
    return {
        "url": article.url,
        "fingerprint": article.fingerprint(),
        "title": article.title,
        "source_name": article.source_name,
        "published_at": published_at.isoformat() if published_at else None,
        "topic_id": plan.get("topic_id"),
        "topic_name": plan.get("topic_name"),
        "topic_score_id": plan.get("topic_score_id"),
        "status": status,
        **extra,
    }


def _remember_style(state: dict, profile: dict | None, fallback_style) -> str | None:
    if profile is not None:
        style_id = str(profile["id"])
        state["styles"][style_id] = {"kind": "topic_profile", **profile}
        return style_id
    style_id = str(getattr(fallback_style, "id", None) or "deep-tech")
    if style_id not in state["styles"]:
        payload = {
            "kind": "fallback",
            "id": style_id,
            "name": str(getattr(fallback_style, "name", "默认深度科技报道")),
        }
        if fallback_style is not None and hasattr(fallback_style, "to_public"):
            payload.update(fallback_style.to_public())
        state["styles"][style_id] = payload
    return None


def _style_snapshot(style, profile: dict | None = None) -> dict:
    if profile is not None:
        payload = profile.get("style") or {}
        return {
            "kind": "topic_profile", "id": profile["id"],
            "name": profile["name"], "version": profile["version"],
            "description": str(payload.get("description") or ""),
            "prompt": str(payload.get("prompt") or ""),
            "instruction": str(payload.get("instruction") or ""),
            "analysis": dict(payload.get("analysis") or {}),
        }
    if style is not None and hasattr(style, "to_public"):
        return {"kind": "fallback", **style.to_public()}
    return {
        "kind": "fallback", "id": "deep-tech",
        "name": "默认深度科技报道", "builtin_default": True,
    }


def _prepare_evolution_draft(
        draft, article, plan: dict, run_id: int,
        style_profile_id: str | None, style) -> None:
    draft.origin = "evolution"
    draft.topic = str(plan.get("topic_name") or "")
    draft.evolution_run_id = run_id
    draft.evolution_topic_id = str(plan.get("topic_id") or "")
    draft.topic_score_id = plan.get("topic_score_id")
    draft.style_profile_id = style_profile_id
    draft.source_article_ids = [article.id]
    draft.selection_reason = str(plan.get("reason") or "")
    draft.sources = [{
        "article_id": article.id,
        "title": article.title,
        "url": article.url,
        "source_name": article.source_name,
        "published_at": article.published_at.isoformat()
        if article.published_at else None,
        "rank": 1, "role": "primary",
    }]
    draft.search_meta = {
        "evolution_run_id": run_id,
        "topic_score_id": plan.get("topic_score_id"),
        "style_profile_id": style_profile_id,
        "rewrite_style_id": getattr(style, "id", "deep-tech"),
        "source_fingerprint": article.fingerprint(),
    }


def _draft_output_snapshot(draft, grade=None, quality_error: str = "") -> dict:
    output = {
        "title_candidates": list(draft.title_candidates or []),
        "title_scores": list(draft.title_scores or []),
        "digest": draft.digest or "",
        "body_md": draft.body_md or "",
        "flagged_claims": list(draft.flagged_claims or []),
        "sensitive_hits": list(getattr(draft, "sensitive_hits", None) or []),
        "topic": draft.topic,
        "source_url": draft.source_url,
        "source_name": draft.source_name,
    }
    if grade is not None:
        output["quality"] = asdict(grade)
        output["quality_score"] = grade.score
    if quality_error:
        output["quality_error"] = quality_error
    return output


def run_evolution(
        store, provider, *, feeds_path, options: EvolutionRunOptions | None = None,
        fallback_style=None, progress=None, should_stop=None,
        fetch_text=None, fetcher=None, source_fetcher=None, validator=None,
        keyword_fn=None, source_fn=None, rewrite_gate=None,
        job_lock=None, now: datetime | None = None) -> dict:
    options = options or EvolutionRunOptions()
    options.validate()
    now = _now(now)
    with _job_guard(job_lock):
        run_id = store.create_evolution_run(
            mode=options.mode, request=options.as_dict(),
            score_version=SCORE_VERSION)
        if not store.claim_evolution_run(run_id):
            raise EvolutionBusy("进化运行已被其他进程启动")
        state = {
            "stats": {
                "max_articles": options.max_articles,
                "max_sources": options.max_sources,
                "max_per_source": options.max_per_source,
                "archived": 0, "drafted": 0, "rewrite_requested": 0,
                "rewrite_failed": 0, "duplicate_drafts": 0,
                "style_comparisons": 0, "style_comparisons_completed": 0,
                "style_comparisons_partial": 0, "style_comparisons_failed": 0,
                "shadow_rewrite_requested": 0, "shadow_rewrite_failed": 0,
                "stage_errors": [],
            },
            "articles": [], "styles": {}, "scores": {}, "selection": [],
            "sources": {}, "logs": [],
        }

        def emit(stage: str, detail: str, *, current: int | None = None,
                 total: int | None = None, stats: dict | None = None) -> None:
            if stats:
                state["stats"].update(stats)
            timestamp = datetime.now(timezone.utc).isoformat()
            state["logs"].append({
                "timestamp": timestamp, "stage": stage, "detail": detail})
            del state["logs"][:-500]
            store.update_evolution_run(
                run_id, stage=stage,
                current=state["stats"].get("current", 0)
                if current is None else current,
                total=state["stats"].get("total", 0)
                if total is None else total,
                scores=state["scores"], selection=state["selection"],
                sources=state["sources"], articles=state["articles"],
                styles=state["styles"], stats=state["stats"],
                logs=state["logs"],
            )
            if progress is not None:
                progress({
                    "run_id": run_id, "mode": options.mode, "stage": stage,
                    "detail": detail,
                    "current": state["stats"].get("current", 0)
                    if current is None else current,
                    "total": state["stats"].get("total", 0)
                    if total is None else total,
                    "stats": dict(state["stats"]),
                })

        def add_error(stage: str, error: object, url: str = "") -> None:
            message = str(error)
            state["stats"]["stage_errors"].append({
                "stage": stage, "url": url, "error": message})
            emit(stage, f"{stage} 失败：{message}")

        def check_stop() -> None:
            if (should_stop is not None and should_stop()) \
                    or store.evolution_run_stop_requested(run_id):
                raise EvolutionRunCancelled("进化运行已停止")

        status = "completed"
        error = None
        try:
            check_stop()
            emit("score", "正在计算主题表现评分", current=0, total=1)
            end = now.date()
            start = end - timedelta(days=options.stat_window_days - 1)
            score_result = score_topics(
                store, account_id=options.account_id,
                start_date=start.isoformat(), end_date=end.isoformat(),
                persist=options.mode == "execute")
            state["scores"] = {
                "score_version": score_result.get("score_version", SCORE_VERSION),
                "weights": score_result.get("weights", {}),
                "stat_window": score_result.get("stat_window", {}),
                "input_hash": score_result.get("input_hash", ""),
                "items": score_result.get("items", []),
            }
            plans = select_round_topics(
                score_result.get("items", []),
                max_high=options.max_high_topics,
                max_explore=options.max_explore_topics,
                round_articles=options.max_articles,
                explore_articles=options.explore_articles)
            report = {"plans": [], "candidates": []}
            if plans and options.auto_discover_sources:
                emit("discover_sources", "正在发现并验证主题来源",
                     current=1, total=1)
                report = discover_sources_for_topics(
                    feeds_path, provider, score_result.get("items", []),
                    proxy=store.config.fetch_proxy,
                    timeout=options.source_timeout,
                    max_high_topics=options.max_high_topics,
                    max_explore_topics=options.max_explore_topics,
                    round_articles=options.max_articles,
                    explore_articles=options.explore_articles,
                    fetcher=source_fetcher, validator=validator,
                    keyword_fn=keyword_fn, source_fn=source_fn, now=now,
                    apply=options.mode == "execute",
                    verify=options.mode == "execute")
            reported_plans = {
                str(item.get("topic_id") or ""): item
                for item in report.get("plans", [])
            }
            for plan in plans:
                reported = reported_plans.get(str(plan.get("topic_id") or ""), {})
                plan["directions"] = list(reported.get("directions") or [])
            if options.mode == "execute":
                _resolve_score_ids(store, plans)
            state["selection"] = plans
            emit("select", f"已选择 {len(plans)} 个主题", current=1, total=1)

            if not plans:
                state["stats"]["skip_reason"] = "没有达到加强门槛的主题"
                emit("done", state["stats"]["skip_reason"], current=1, total=1)
            else:
                check_stop()
                sources, source_plans, source_snapshot = _select_sources(
                    feeds_path, plans, report, options.max_sources)
                state["sources"] = source_snapshot
                emit("sources", f"本轮计划使用 {len(sources)} 个来源",
                     current=len(sources), total=options.max_sources)
                common = {
                    "sources": sources, "store": store, "fetch_text": fetch_text,
                    "proxy": store.config.fetch_proxy,
                    "timeout": options.source_timeout,
                    "max_candidates_per_source": CANDIDATES_PER_SOURCE,
                    "max_sources": options.max_sources,
                    "lookback_days": options.lookback_days,
                    "fallback_days": options.fallback_days,
                    "min_window_candidates": options.min_window_candidates,
                    "global_limit": options.max_articles,
                    "per_source_limit": options.max_per_source, "now": now,
                }
                if options.mode == "dry_run":
                    check_stop()
                    result = discover_round_candidates(**common)
                    state["stats"].update(result["stats"])
                    allocations, filtered, quota_skipped = _allocate(
                        result["candidates"], source_plans, plans)
                    state["stats"].update({
                        "body_requested": 0, "body_fetched": 0,
                        "body_failed": 0, "non_article": 0,
                        "near_duplicate": 0, "filtered": filtered,
                        "quota_skipped": quota_skipped,
                        "final_count": len(allocations), "planned": len(allocations),
                    })
                    state["articles"] = [
                        _article_snapshot(item, plan, "planned")
                        for item, plan in allocations
                    ]
                    emit("collect", f"dry-run 计划抓取 {len(allocations)} 篇",
                         current=len(allocations), total=len(allocations))
                    emit("done", "dry-run 完成，未写入来源、文章或草稿",
                         current=len(allocations), total=len(allocations))
                else:
                    check_stop()
                    emit("collect", "正在发现候选并执行全轮抓取预算",
                         current=0, total=options.max_articles)
                    result = collect_with_budget(
                        **common, fetcher=fetcher,
                        body_timeout=options.body_timeout)
                    state["stats"].update(result["stats"])
                    allocations, filtered, quota_skipped = _allocate(
                        result["articles"], source_plans, plans)
                    state["stats"].update({
                        "filtered": filtered + int(result["stats"].get("filtered", 0)),
                        "quota_skipped": quota_skipped,
                        "selected_count": len(allocations),
                    })
                    emit("collect", f"正文抓取完成，有效文章 {len(allocations)} 篇",
                         current=len(allocations), total=len(allocations))
                    check_stop()
                    sensitive_words = load_words(store.config)
                    for index, (article, plan) in enumerate(allocations, 1):
                        check_stop()
                        record = _article_snapshot(article, plan, "processing")
                        state["articles"].append(record)
                        emit("rewrite", f"正在改写第 {index}/{len(allocations)} 篇",
                             current=index - 1, total=len(allocations))
                        try:
                            existing = store.get_article_by_fingerprint(
                                article.fingerprint())
                            if existing is None:
                                article.topic = str(plan.get("topic_name") or "")
                                saved_article = store.save_article(article)
                                state["stats"]["archived"] += 1
                            else:
                                saved_article = article
                                saved_article.id = int(existing["id"])
                                saved_article.archive_path = existing["archive_path"]
                                state["stats"]["archived_skipped"] = (
                                    state["stats"].get("archived_skipped", 0) + 1)
                            record["article_id"] = saved_article.id
                            duplicate_id = store.find_evolution_draft_by_article(
                                saved_article.id)
                            if duplicate_id is not None:
                                record.update(status="duplicate", draft_id=duplicate_id)
                                state["stats"]["duplicate_drafts"] += 1
                                emit("rewrite", "已有进化草稿，跳过重复改写",
                                     current=index, total=len(allocations))
                                continue
                            if rewrite_gate is not None and not rewrite_gate():
                                record.update(status="skipped", reason="改写额度已用完")
                                emit("rewrite", "改写额度已用完，保留已归档文章",
                                     current=index, total=len(allocations))
                                break
                            topic_id = str(plan.get("topic_id") or "")
                            profile = store.get_active_topic_style(topic_id)
                            style_profile_id = _remember_style(
                                state, profile, fallback_style)
                            style = resolve_evolution_style(store, topic_id) \
                                if profile else fallback_style
                            shadow_profile = store.get_shadow_topic_style(topic_id)
                            comparison_id = None
                            shadow_style = None
                            if shadow_profile is not None:
                                _remember_style(state, shadow_profile, None)
                                comparison_id = store.create_style_comparison(
                                    evolution_run_id=run_id,
                                    article_id=saved_article.id, topic_id=topic_id,
                                    topic_score_id=plan.get("topic_score_id"),
                                    baseline_style_profile_id=style_profile_id,
                                    baseline_style=_style_snapshot(style, profile),
                                    shadow_style_profile_id=shadow_profile["id"],
                                    shadow_style=_style_snapshot(None, shadow_profile),
                                )
                                record["style_comparison_id"] = comparison_id
                                state["stats"]["style_comparisons"] += 1
                                state["stats"]["shadow_rewrite_requested"] += 1

                            baseline_output = None
                            baseline_error = None
                            saved_draft = None
                            state["stats"]["rewrite_requested"] += 1
                            try:
                                draft = rewrite(
                                    saved_article, provider, style=style,
                                    promotion_footer=store.config.promotion_footer,
                                    seo_tags_enabled=store.config.seo_tags_enabled)
                                _prepare_evolution_draft(
                                    draft, saved_article, plan, run_id,
                                    style_profile_id, style)
                                sanitize_draft(draft, sensitive_words)
                                baseline_output = _draft_output_snapshot(draft)
                                saved_draft = store.save_draft(draft)
                                baseline_output = _draft_output_snapshot(draft)
                                record.update(
                                    status="drafted", draft_id=saved_draft.id,
                                    style_profile_id=style_profile_id)
                                state["stats"]["drafted"] += 1
                                try:
                                    grade = grade_draft(
                                        draft, published_at=saved_article.published_at,
                                        promotion_footer=store.config.promotion_footer or "")
                                    store.update_draft_score(saved_draft.id, grade.score)
                                    record["draft_score"] = grade.score
                                    baseline_output = _draft_output_snapshot(draft, grade)
                                except Exception as exc:  # noqa: BLE001
                                    baseline_output = _draft_output_snapshot(
                                        draft, quality_error=str(exc))
                                    add_error("grade", exc, saved_article.url)
                            except EvolutionRunCancelled:
                                raise
                            except Exception as exc:  # noqa: BLE001
                                baseline_error = str(exc)
                                record.update(status="failed", error=baseline_error)
                                state["stats"]["rewrite_failed"] += 1
                                add_error("rewrite", exc, article.url)

                            if comparison_id is not None:
                                shadow_output = None
                                shadow_error = None
                                try:
                                    shadow_style = resolve_evolution_style(
                                        store, topic_id, shadow=True)
                                    if shadow_style is None:
                                        raise ValueError("影子风格档案已不可用")
                                    shadow_draft = rewrite(
                                        saved_article, provider, style=shadow_style,
                                        promotion_footer=store.config.promotion_footer,
                                        seo_tags_enabled=store.config.seo_tags_enabled)
                                    _prepare_evolution_draft(
                                        shadow_draft, saved_article, plan, run_id,
                                        shadow_profile["id"], shadow_style)
                                    sanitize_draft(shadow_draft, sensitive_words)
                                    shadow_draft.body_md = strip_image_prompts(
                                        shadow_draft.body_md)
                                    shadow_output = _draft_output_snapshot(shadow_draft)
                                    try:
                                        shadow_grade = grade_draft(
                                            shadow_draft,
                                            published_at=saved_article.published_at,
                                            promotion_footer=(
                                                store.config.promotion_footer or ""))
                                        shadow_output = _draft_output_snapshot(
                                            shadow_draft, shadow_grade)
                                    except Exception as exc:  # noqa: BLE001
                                        shadow_output = _draft_output_snapshot(
                                            shadow_draft, quality_error=str(exc))
                                        add_error("shadow_grade", exc, article.url)
                                except EvolutionRunCancelled:
                                    raise
                                except Exception as exc:  # noqa: BLE001
                                    shadow_error = str(exc)
                                    state["stats"]["shadow_rewrite_failed"] += 1
                                    add_error("shadow_rewrite", exc, article.url)

                                baseline_score = (
                                    baseline_output.get("quality_score")
                                    if baseline_output else None)
                                shadow_score = (
                                    shadow_output.get("quality_score")
                                    if shadow_output else None)
                                if baseline_score is not None and shadow_score is not None:
                                    comparison_status = "completed"
                                    winner = (
                                        "shadow" if shadow_score > baseline_score
                                        else "baseline" if baseline_score > shadow_score
                                        else "tie")
                                    state["stats"]["style_comparisons_completed"] += 1
                                elif baseline_output is not None or shadow_output is not None:
                                    comparison_status = "partial"
                                    winner = None
                                    state["stats"]["style_comparisons_partial"] += 1
                                else:
                                    comparison_status = "failed"
                                    winner = None
                                    state["stats"]["style_comparisons_failed"] += 1
                                store.update_style_comparison(
                                    comparison_id,
                                    draft_id=saved_draft.id if saved_draft else None,
                                    baseline_output=baseline_output or {},
                                    shadow_output=shadow_output or {},
                                    baseline_quality_score=baseline_score,
                                    shadow_quality_score=shadow_score,
                                    status=comparison_status, winner=winner,
                                    baseline_error=baseline_error,
                                    shadow_error=shadow_error,
                                    finished_at=datetime.now(timezone.utc).isoformat(),
                                )
                                record["comparison_status"] = comparison_status
                                if baseline_error and shadow_output is not None:
                                    record.update(
                                        status="partial", error=baseline_error)

                            if saved_draft is not None:
                                emit("rewrite", f"已生成草稿 #{saved_draft.id}",
                                     current=index, total=len(allocations))
                            elif baseline_error:
                                emit("rewrite", "本篇失败，继续处理其他候选",
                                     current=index, total=len(allocations))
                        except EvolutionRunCancelled:
                            raise
                        except Exception as exc:  # noqa: BLE001
                            record.update(status="failed", error=str(exc))
                            state["stats"]["rewrite_failed"] += 1
                            add_error("rewrite", exc, article.url)
                            emit("rewrite", "本篇失败，继续处理其他候选",
                                 current=index, total=len(allocations))
                    check_stop()
                    emit("done", f"进化运行完成，生成 {state['stats']['drafted']} 篇草稿",
                         current=len(allocations), total=len(allocations))
        except EvolutionRunCancelled as exc:
            status = "cancelled"
            error = str(exc)
            emit("cancelled", error)
        except Exception as exc:  # noqa: BLE001
            status = "failed"
            error = str(exc)
            logger.exception("evolution run %s failed", run_id)
            try:
                add_error("run", exc)
            except Exception:  # noqa: BLE001
                pass
        store.finish_evolution_run(
            run_id, status=status, stats=state["stats"],
            articles=state["articles"], styles=state["styles"],
            sources=state["sources"], error=error, logs=state["logs"])
        return store.get_evolution_run(run_id)
