from __future__ import annotations

import html as html_lib
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote, urljoin, urlparse

from app.evolution.discovery import _fetch_public_text
from app.feeds import SourceConfig
from app.models import Article
from app.sources.dedup import dedup_near_content
from app.sources.extractor import extract_from_html
from app.sources.feed_discovery import sitemap_urls
from app.sources.rss import fetch_feed, parse_feed
from app.sources.scraper import _is_article_content, discover_links


MAX_SOURCES = 5
MAX_PER_SOURCE = 3
GLOBAL_LIMIT = 10
LOOKBACK_DAYS = 7
FALLBACK_DAYS = 30
MIN_WINDOW_CANDIDATES = 5
CANDIDATES_PER_SOURCE = 30

_ANCHOR_RE = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.I | re.S)
_HREF_RE = re.compile(
    r"""href\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.I)
_GENERIC_LINK_TEXT = {
    "read more", "more", "learn more", "click here",
    "阅读全文", "查看更多", "更多",
}


@dataclass
class CandidateArticle(Article):
    date_missing: bool = False

    def effective_at(self) -> datetime:
        value = self.published_at or self.fetched_at
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


def _now(value: datetime | None = None) -> datetime:
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _title_from_url(url: str) -> str:
    parsed = urlparse(url)
    slug = unquote(parsed.path.rstrip("/").rsplit("/", 1)[-1])
    title = re.sub(r"[-_]+", " ", slug).strip()
    return title[:200] or parsed.netloc


def _anchor_titles(html: str, base_url: str) -> dict[str, str]:
    titles: dict[str, str] = {}
    for match in _ANCHOR_RE.finditer(html):
        attrs, inner = match.groups()
        href_match = _HREF_RE.search(attrs)
        if not href_match:
            continue
        href = (href_match.group(1) or href_match.group(2)
                or href_match.group(3) or "").strip()
        if not href or href.startswith(("#", "mailto:", "javascript:",
                                        "tel:", "data:")):
            continue
        text = html_lib.unescape(re.sub(r"<[^>]+>", " ", inner))
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) < 2 or text.casefold() in _GENERIC_LINK_TEXT:
            continue
        absolute = urljoin(base_url, href).rstrip("/")
        titles.setdefault(absolute, text[:200])
    return titles


def _as_candidate(article: Article) -> CandidateArticle:
    return CandidateArticle(
        title=article.title,
        content_md=article.content_md,
        url=article.url,
        source_name=article.source_name,
        source_type=article.source_type,
        published_at=article.published_at,
        images=article.images,
        raw_summary=article.raw_summary,
        fetched_at=article.fetched_at,
        videos=article.videos,
        date_missing=article.published_at is None,
    )


def discover_source_candidates(
        source: SourceConfig, *, fetch_text=None, proxy: str | None = None,
        timeout: float = 15.0, max_candidates: int = CANDIDATES_PER_SOURCE,
        now: datetime | None = None) -> tuple[list[CandidateArticle], str | None]:
    now = _now(now)

    def load(url: str) -> str:
        if fetch_text is not None:
            return fetch_text(url)
        return _fetch_public_text(url, timeout=timeout, proxy=proxy)

    try:
        if source.type == "rss":
            if fetch_text is not None:
                articles = parse_feed(
                    load(source.url), source.name, enrich=False,
                    render_js=False, proxy=proxy)
            else:
                articles = fetch_feed(
                    source.url, source.name, timeout=timeout,
                    render_js=source.render_js, proxy=proxy, enrich=False)
            candidates = [
                _as_candidate(article) for article in articles
                if article.title and article.url
            ]
            return candidates[:max_candidates], None

        if source.type != "scrape":
            return [], f"不支持的来源类型：{source.type}"

        if source.mode != "list":
            return [CandidateArticle(
                title=_title_from_url(source.url),
                content_md="",
                url=source.url,
                source_name=source.name,
                source_type="scrape",
                published_at=None,
                images=[],
                raw_summary=None,
                fetched_at=now,
                date_missing=True,
            )][:max_candidates], None

        page = load(source.url)
        titles = _anchor_titles(page, source.url)
        links = discover_links(
            page, source.url, include_pattern=source.include_pattern,
            exclude_pattern=source.exclude_pattern)
        if not links:
            links = sitemap_urls(
                source.url, load, include_pattern=source.include_pattern)
        candidates = []
        for link in links[:max_candidates]:
            if source.exclude_pattern and source.exclude_pattern in link:
                continue
            candidates.append(CandidateArticle(
                title=titles.get(link.rstrip("/")) or _title_from_url(link),
                content_md="",
                url=link,
                source_name=source.name,
                source_type="scrape",
                published_at=None,
                images=[],
                raw_summary=None,
                fetched_at=now,
                date_missing=True,
            ))
        return candidates, None
    except Exception as exc:  # noqa: BLE001 - one source failure must not stop others
        return [], str(exc)


def _in_window(candidates: list[CandidateArticle], days: int,
               now: datetime) -> list[CandidateArticle]:
    cutoff = now - timedelta(days=days)
    return [
        candidate for candidate in candidates
        if candidate.effective_at() >= cutoff
    ]


def discover_round_candidates(
        sources, store=None, *, fetch_text=None, proxy: str | None = None,
        timeout: float = 15.0,
        max_candidates_per_source: int = CANDIDATES_PER_SOURCE,
        max_sources: int = MAX_SOURCES,
        lookback_days: int = LOOKBACK_DAYS,
        fallback_days: int = FALLBACK_DAYS,
        min_window_candidates: int = MIN_WINDOW_CANDIDATES,
        global_limit: int = GLOBAL_LIMIT,
        per_source_limit: int = MAX_PER_SOURCE,
        now: datetime | None = None) -> dict:
    now = _now(now)
    selected_sources = list(sources)[:max(0, max_sources)]
    stats = {
        "source_count": len(selected_sources),
        "source_errors": [],
        "candidate_count": 0,
        "duplicate_url": 0,
        "archived_skipped": 0,
        "date_missing": 0,
        "window_days": lookback_days,
        "window_expanded": False,
        "window_reason": "",
        "window_candidates": 0,
        "within_budget": 0,
        "budget_date_missing": 0,
        "selected_by_source": {},
    }
    discovered: list[CandidateArticle] = []
    for source in selected_sources:
        candidates, error = discover_source_candidates(
            source, fetch_text=fetch_text, proxy=proxy, timeout=timeout,
            max_candidates=max_candidates_per_source, now=now)
        if error:
            stats["source_errors"].append({
                "source_name": source.name, "error": error})
            continue
        discovered.extend(candidates)
    stats["candidate_count"] = len(discovered)

    unique: list[CandidateArticle] = []
    seen_urls: set[str] = set()
    for candidate in discovered:
        fingerprint = candidate.fingerprint()
        if fingerprint in seen_urls:
            stats["duplicate_url"] += 1
            continue
        if store is not None and (
                store.exists(fingerprint)
                or store.exists_by_title_source(
                    candidate.title, candidate.source_name)):
            stats["archived_skipped"] += 1
            continue
        seen_urls.add(fingerprint)
        unique.append(candidate)
        if candidate.date_missing:
            stats["date_missing"] += 1

    first_window = _in_window(unique, lookback_days, now)
    window = first_window
    if len(first_window) < min_window_candidates \
            and fallback_days > lookback_days:
        window = _in_window(unique, fallback_days, now)
        stats["window_days"] = fallback_days
        stats["window_expanded"] = True
        stats["window_reason"] = (
            f"{lookback_days} 天内去重后只有 {len(first_window)} 篇，"
            f"不足 {min_window_candidates} 篇，扩大到 {fallback_days} 天"
        )
    stats["window_candidates"] = len(window)

    window.sort(key=lambda candidate: (
        -candidate.effective_at().timestamp(),
        candidate.title.casefold(),
        candidate.source_name.casefold(),
        candidate.url,
    ))
    per_source: Counter[str] = Counter()
    selected: list[CandidateArticle] = []
    for candidate in window:
        if len(selected) >= global_limit:
            break
        if per_source[candidate.source_name] >= per_source_limit:
            continue
        selected.append(candidate)
        per_source[candidate.source_name] += 1
    stats["within_budget"] = len(selected)
    stats["budget_date_missing"] = sum(
        1 for candidate in selected if candidate.date_missing)
    stats["selected_by_source"] = dict(per_source)
    return {"candidates": selected, "stats": stats}


def _default_fetch_article(candidate: CandidateArticle, *, proxy: str | None,
                           timeout: float, now: datetime) -> Article | None:
    page = _fetch_public_text(
        candidate.url, timeout=timeout, proxy=proxy)
    data = extract_from_html(page, url=candidate.url)
    if not _is_article_content(data):
        return None
    return Article(
        title=str(data.get("title") or candidate.title),
        content_md=str(data.get("content_md") or ""),
        url=candidate.url,
        source_name=candidate.source_name,
        source_type=candidate.source_type,
        published_at=candidate.published_at or data.get("published_at"),
        images=data.get("images") or [],
        raw_summary=candidate.raw_summary,
        fetched_at=now,
        videos=data.get("videos") or [],
    )


def fetch_selected_candidates(
        candidates: list[CandidateArticle], *, fetcher=None,
        proxy: str | None = None, timeout: float = 20.0,
        near_dedup: bool = True, post_filter=None,
        now: datetime | None = None) -> dict:
    now = _now(now)
    stats = {
        "body_requested": len(candidates),
        "body_fetched": 0,
        "body_failed": 0,
        "non_article": 0,
        "near_duplicate": 0,
        "filtered": 0,
        "filter_error": "",
        "final_count": 0,
        "errors": [],
    }
    articles: list[Article] = []
    for candidate in candidates:
        try:
            article = (
                fetcher(candidate.url) if fetcher is not None
                else _default_fetch_article(
                    candidate, proxy=proxy, timeout=timeout, now=now)
            )
        except Exception as exc:  # noqa: BLE001 - one page must not stop the batch
            stats["body_failed"] += 1
            stats["errors"].append({
                "url": candidate.url, "error": str(exc)})
            continue
        if article is None or not (article.content_md or "").strip():
            stats["non_article"] += 1
            continue
        article.title = article.title or candidate.title
        article.url = article.url or candidate.url
        article.source_name = article.source_name or candidate.source_name
        article.source_type = article.source_type or candidate.source_type
        if article.published_at is None:
            article.published_at = candidate.published_at
        if article.raw_summary is None:
            article.raw_summary = candidate.raw_summary
        if article.fetched_at is None:
            article.fetched_at = now
        articles.append(article)
    stats["body_fetched"] = len(articles)

    if near_dedup:
        before = len(articles)
        articles = dedup_near_content(articles)
        stats["near_duplicate"] = before - len(articles)
    if post_filter is not None:
        before = len(articles)
        try:
            articles = list(post_filter(articles))
        except Exception as exc:  # noqa: BLE001 - fail open on a filter error
            stats["filter_error"] = str(exc)
        else:
            stats["filtered"] = before - len(articles)
    stats["final_count"] = len(articles)
    return {"articles": articles, "stats": stats}


def collect_with_budget(
        sources, store=None, *, fetch_text=None, fetcher=None,
        proxy: str | None = None, timeout: float = 15.0,
        body_timeout: float = 20.0,
        max_candidates_per_source: int = CANDIDATES_PER_SOURCE,
        max_sources: int = MAX_SOURCES,
        lookback_days: int = LOOKBACK_DAYS,
        fallback_days: int = FALLBACK_DAYS,
        min_window_candidates: int = MIN_WINDOW_CANDIDATES,
        global_limit: int = GLOBAL_LIMIT,
        per_source_limit: int = MAX_PER_SOURCE,
        near_dedup: bool = True, post_filter=None,
        now: datetime | None = None) -> dict:
    now = _now(now)
    discovery = discover_round_candidates(
        sources, store, fetch_text=fetch_text, proxy=proxy, timeout=timeout,
        max_candidates_per_source=max_candidates_per_source,
        max_sources=max_sources, lookback_days=lookback_days,
        fallback_days=fallback_days,
        min_window_candidates=min_window_candidates,
        global_limit=global_limit, per_source_limit=per_source_limit, now=now)
    fetched = fetch_selected_candidates(
        discovery["candidates"], fetcher=fetcher, proxy=proxy,
        timeout=body_timeout, near_dedup=near_dedup,
        post_filter=post_filter, now=now)
    stats = {**discovery["stats"], **fetched["stats"]}
    return {
        "articles": fetched["articles"],
        "candidates": discovery["candidates"],
        "stats": stats,
    }