from __future__ import annotations

import ipaddress
import re
import socket
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import (
    parse_qsl, urlencode, urljoin, urlsplit, urlunsplit)

import httpx

from app.llm.base import LLMProvider
from app.models import Article
from app.feeds import (
    HEALTH_FAILING, HEALTH_HEALTHY, MANUAL_STATE_DEFAULT, ORIGIN_EVOLUTION,
    SourceConfig, load_feeds, update_feeds,
)
from app.pipeline.recommender import suggest_keywords, suggest_sources
from app.sources.extractor import extract_from_html
from app.sources.rss import parse_feed
from app.sources.scraper import discover_links


MAX_HIGH_TOPICS = 2
MAX_EXPLORE_TOPICS = 1
ROUND_ARTICLES = 10
EXPLORE_ARTICLES = 2
CANDIDATES_PER_TOPIC = 8
SAMPLE_LIMIT = 3
MAX_REDIRECTS = 6
MAX_FETCH_BYTES = 2_000_000

_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm", "ref", "ref_src", "spm",
}


def _validate_public_url(url: str) -> str:
    value = str(url or "").strip()
    if any(ord(char) < 32 or char in " \t\r\n" for char in value):
        raise ValueError("来源地址包含空白或控制字符")
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("来源地址不是有效的 http(s) URL")
    if parsed.username or parsed.password:
        raise ValueError("来源地址不能包含用户名或密码")
    host = parsed.hostname.casefold().rstrip(".")
    if host == "localhost" or host.endswith((".local", ".internal")):
        raise ValueError("来源地址不能指向本机或内网")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return value
    if address.is_private or address.is_loopback or address.is_link_local \
            or address.is_reserved or address.is_unspecified:
        raise ValueError("来源地址不能指向本机或内网")
    return value


def _validate_resolved_url(url: str) -> str:
    _validate_public_url(url)
    parsed = urlsplit(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        addresses = socket.getaddrinfo(
            parsed.hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"来源域名无法解析：{parsed.hostname}") from exc
    if not addresses:
        raise ValueError(f"来源域名无法解析：{parsed.hostname}")
    for address in addresses:
        ip = ipaddress.ip_address(address[4][0].split("%", 1)[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local \
                or ip.is_reserved or ip.is_unspecified:
            raise ValueError("来源地址不能指向本机或内网")
    return url


def source_domain(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").casefold().rstrip(".")
    except ValueError:
        return ""
    if host.startswith("www."):
        host = host[4:]
    return host


def canonical_source_url(url: str) -> str:
    parsed = urlsplit(str(url or "").strip())
    host = (parsed.hostname or "").casefold().rstrip(".")
    if ":" in host:
        host = f"[{host}]"
    port = parsed.port
    if port and not (
            (parsed.scheme == "https" and port == 443)
            or (parsed.scheme == "http" and port == 80)):
        host = f"{host}:{port}"
    query = [
        (key, value) for key, value in parse_qsl(
            parsed.query, keep_blank_values=True)
        if key.casefold() not in _TRACKING_PARAMS
    ]
    return urlunsplit((
        parsed.scheme.lower() or "https",
        host,
        parsed.path.rstrip("/") or "/",
        urlencode(sorted(query)),
        "",
    ))


def _fetch_public_text(url: str, *, timeout: float = 12.0,
                       proxy: str | None = None,
                       max_bytes: int = MAX_FETCH_BYTES) -> str:
    headers = {"User-Agent": "Mozilla/5.0 (compatible; media-agent/0.2)"}
    current = url
    with httpx.Client(
            timeout=timeout, proxy=proxy, headers=headers) as client:
        for _ in range(MAX_REDIRECTS):
            current = _validate_resolved_url(current)
            with client.stream(
                    "GET", current, follow_redirects=False) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        raise ValueError("来源重定向缺少目标地址")
                    current = urljoin(current, location)
                    continue
                response.raise_for_status()
                raw = bytearray()
                for chunk in response.iter_bytes():
                    remaining = max_bytes - len(raw)
                    if remaining <= 0:
                        break
                    raw.extend(chunk[:remaining])
                encoding = response.encoding or "utf-8"
                try:
                    return bytes(raw).decode(encoding, errors="replace")
                except LookupError:
                    return bytes(raw).decode("utf-8", errors="replace")
    raise ValueError("来源重定向次数过多")


def _ordered_unique(values) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value or "").strip()
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            out.append(text)
    return out


def select_round_topics(
        score_items: list[dict], *, max_high: int = MAX_HIGH_TOPICS,
        max_explore: int = MAX_EXPLORE_TOPICS,
        round_articles: int = ROUND_ARTICLES,
        explore_articles: int = EXPLORE_ARTICLES) -> list[dict]:
    if not score_items or round_articles <= 0:
        return []
    best: dict[tuple[str, str], dict] = {}
    for item in score_items:
        topic_id = str(item.get("topic_id") or "").strip()
        if not topic_id:
            continue
        key = (str(item.get("account_id") or ""), topic_id)
        rank = (
            item.get("status") == "strengthen",
            int(item.get("age_bucket") or 0) == 7,
            float(item.get("confidence") or 0),
            float(item.get("score") or 0),
        )
        current = best.get(key)
        if current is None or rank > (
                current.get("status") == "strengthen",
                int(current.get("age_bucket") or 0) == 7,
                float(current.get("confidence") or 0),
                float(current.get("score") or 0)):
            best[key] = item

    high = [item for item in best.values()
            if item.get("status") == "strengthen"]
    high.sort(key=lambda item: (
        -float(item.get("score") or 0),
        -float(item.get("confidence") or 0),
        str(item.get("topic_name") or ""),
    ))
    high = high[:max(0, max_high)]
    if not high:
        return []

    high_ids = {str(item.get("topic_id")) for item in high}
    high_parents = {
        str(item.get("main_topic_id"))
        for item in high if item.get("main_topic_id")
    }
    explore_pool = [
        item for item in best.values()
        if item.get("status") == "explore"
        and str(item.get("topic_id")) not in high_ids
    ]
    adjacent = [
        item for item in explore_pool
        if str(item.get("main_topic_id") or "") in high_parents
    ]
    explore_pool = adjacent or explore_pool
    explore_pool.sort(key=lambda item: (
        -float(item.get("score") or 0),
        -float(item.get("confidence") or 0),
        str(item.get("topic_name") or ""),
    ))
    explore = explore_pool[:max(0, max_explore)]

    explore_budget = (
        min(max(0, explore_articles), round_articles) if explore else 0)
    explore_base, explore_extra = divmod(
        explore_budget, len(explore) or 1)
    remaining = round_articles - explore_budget
    base, extra = divmod(remaining, len(high))
    plans: list[dict] = []
    for index, item in enumerate(high):
        plan = dict(item)
        plan.update({
            "kind": "strengthen",
            "article_quota": base + (1 if index < extra else 0),
            "reason": (
                f"高分加强主题：评分 {float(item.get('score') or 0):.1f}，"
                f"置信度 {float(item.get('confidence') or 0):.2f}"
            ),
        })
        plans.append(plan)
    for index, item in enumerate(explore):
        plan = dict(item)
        quota = explore_base + (1 if index < explore_extra else 0)
        plan.update({
            "kind": "explore",
            "article_quota": quota,
            "reason": (
                f"相邻探索主题：样本 {int(item.get('sample_count') or 0)} 篇，"
                f"本轮最多 {quota} 篇"
            ),
        })
        plans.append(plan)
    return plans


def build_search_directions(topic_name: str, provider: LLMProvider, *,
                            limit: int = 5, keyword_fn=None) -> list[str]:
    topic_name = str(topic_name or "").strip()
    if not topic_name:
        return []
    keyword_fn = keyword_fn or suggest_keywords
    try:
        raw = keyword_fn(topic_name, provider, limit=max(3, limit))
    except Exception:  # noqa: BLE001 - generation failure must not stop discovery
        raw = []
    values = [topic_name, *(raw if isinstance(raw, list) else [])]
    for suffix in ("最新进展", "应用案例", "代表机构", "风险与争议"):
        if len(_ordered_unique(values)) >= 3:
            break
        values.append(f"{topic_name}{suffix}")
    return _ordered_unique(values)[:max(3, min(5, limit))]


def _match_key(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"\s+", " ", text).strip().casefold()


def _is_relevant(samples: list[Article], terms: list[str]) -> tuple[bool, str]:
    haystack = _match_key("\n".join(
        f"{article.title}\n{(article.content_md or article.raw_summary or '')[:3000]}"
        for article in samples[:SAMPLE_LIMIT]
    ))
    for term in terms:
        key = _match_key(term)
        if len(key) < 2:
            continue
        if key.isascii() and len(key) <= 3:
            pattern = rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])"
            if re.search(pattern, haystack):
                return True, term
        elif key in haystack:
            return True, term
    return False, ""


def _sample_payload(article: Article) -> dict:
    return {
        "title": article.title,
        "url": article.url,
        "published_at": (
            article.published_at.isoformat()
            if article.published_at else None
        ),
        "summary": re.sub(
            r"\s+", " ", article.content_md or article.raw_summary or ""
        ).strip()[:300],
    }


def _scrape_samples(url: str, html: str, source_name: str, *,
                    limit: int, get_text) -> list[Article]:
    links = discover_links(html, url)[:max(1, limit * 2)]
    samples: list[Article] = []
    now = datetime.now(timezone.utc)
    for link in links:
        try:
            page = get_text(link)
            data = extract_from_html(page, url=link)
        except Exception:  # noqa: BLE001 - try the next sample link
            continue
        if not data.get("title") or not data.get("content_md") \
                or not data.get("published_at"):
            continue
        samples.append(Article(
            title=str(data["title"]),
            content_md=str(data["content_md"]),
            url=link,
            source_name=source_name,
            source_type="scrape",
            published_at=data.get("published_at"),
            images=data.get("images") or [],
            raw_summary=None,
            fetched_at=now,
            videos=data.get("videos") or [],
        ))
        if len(samples) >= limit:
            break
    return samples


def verify_source_candidate(
        candidate: dict, plan: dict, directions: list[str], *,
        fetcher=None, validator=None, proxy: str | None = None,
        timeout: float = 12.0, max_samples: int = SAMPLE_LIMIT) -> dict:
    url = str(candidate.get("url") or "").strip()
    name = str(candidate.get("name") or "").strip() or source_domain(url)
    source_type = str(candidate.get("type") or "").strip().lower()
    if source_type not in {"rss", "scrape"}:
        source_type = "rss" if re.search(
            r"(?:rss|feed|atom|\.xml)(?:$|[/?])", url, re.I) else "scrape"
    validate = validator or _validate_resolved_url

    def get_text(target: str) -> str:
        validate(target)
        if fetcher is not None:
            return fetcher(target)
        return _fetch_public_text(
            target, timeout=timeout, proxy=proxy)

    base = {
        "topic_id": plan.get("topic_id"),
        "topic_name": plan.get("topic_name"),
        "name": name,
        "url": url,
        "type": source_type,
        "domain": source_domain(url),
    }
    try:
        canonical = canonical_source_url(url)
        text = get_text(url)
        if source_type == "rss":
            samples = parse_feed(
                text, name, enrich=False, render_js=False, proxy=proxy)
        else:
            samples = _scrape_samples(
                url, text, name, limit=max_samples, get_text=get_text)
        dated = [
            article for article in samples
            if article.title and article.url and article.published_at
        ]
        if not dated:
            raise ValueError("样本中没有包含标题、链接和发布时间的文章")
        relevant, matched = _is_relevant(
            dated[:max_samples], [plan.get("topic_name"), *directions])
        if not relevant:
            raise ValueError("样本内容与推荐主题不相关")
        return {
            **base,
            "url": canonical,
            "ok": True,
            "status": "verified",
            "reason": f"验证通过：{len(dated[:max_samples])} 个样本命中“{matched}”",
            "samples": [
                _sample_payload(article) for article in dated[:max_samples]
            ],
        }
    except Exception as exc:  # noqa: BLE001 - one bad source must not stop others
        return {
            **base,
            "ok": False,
            "status": "rejected",
            "reason": f"验证失败：{exc}",
            "samples": [],
        }


def _is_protected(source: SourceConfig) -> bool:
    if source.origin != ORIGIN_EVOLUTION \
            or source.manual_state != MANUAL_STATE_DEFAULT:
        return True
    return (
        not source.enabled
        and source.failure_count == 0
        and source.consecutive_failures == 0
    )


def _success_rate(success: int, failure: int) -> float | None:
    total = success + failure
    return success / total if total else None


def _add_unique(values: list[str], extra: list[str]) -> None:
    existing = {str(value).casefold() for value in values}
    for value in extra:
        text = str(value or "").strip()
        if text and text.casefold() not in existing:
            values.append(text)
            existing.add(text.casefold())


def _mark_success(source: SourceConfig, plan: dict, now: str) -> None:
    source.last_verified_at = now
    source.last_success_at = now
    source.success_count += 1
    source.consecutive_failures = 0
    source.success_rate = _success_rate(
        source.success_count, source.failure_count)
    source.health_status = HEALTH_HEALTHY
    source.last_error = ""
    if not source.first_verified_at:
        source.first_verified_at = now
    if source.origin == ORIGIN_EVOLUTION \
            and source.manual_state == MANUAL_STATE_DEFAULT:
        source.enabled = True
        _add_unique(source.topics, [plan.get("topic_name")])
        _add_unique(
            source.recommended_topics, [plan.get("topic_name")])
        if not source.recommend_reason:
            source.recommend_reason = str(plan.get("reason") or "")[:500]


def _mark_failure(source: SourceConfig, reason: str, now: str) -> None:
    source.last_verified_at = now
    source.last_failure_at = now
    source.failure_count += 1
    source.consecutive_failures += 1
    source.success_rate = _success_rate(
        source.success_count, source.failure_count)
    source.health_status = HEALTH_FAILING
    source.last_error = str(reason or "")[:500]


def _apply_results(feeds_path: Path, accepted: list[dict],
                   failed: list[dict], now: str) -> dict[str, str]:
    outcomes: dict[str, str] = {}

    def modifier(cfg):
        existing_by_domain: dict[str, SourceConfig] = {}
        for source in cfg.sources:
            existing_by_domain.setdefault(
                source_domain(source.url), source)
        for result in accepted:
            domain = result["domain"]
            plan = result["plan"]
            existing = existing_by_domain.get(domain)
            if existing is not None:
                if _is_protected(existing):
                    outcomes[domain] = "protected"
                    continue
                _mark_success(existing, plan, now)
                outcomes[domain] = "updated"
                continue
            source = SourceConfig(
                name=result["name"][:200],
                type=result["type"],
                url=result["url"],
                topics=[str(plan.get("topic_name") or "").strip()],
                mode="list" if result["type"] == "scrape" else "single",
                enabled=True,
                origin=ORIGIN_EVOLUTION,
                recommended_topics=[
                    str(plan.get("topic_name") or "").strip()],
                recommend_reason=str(plan.get("reason") or "")[:500],
                first_verified_at=now,
                last_verified_at=now,
                last_success_at=now,
                success_count=1,
                success_rate=1.0,
                health_status=HEALTH_HEALTHY,
            )
            cfg.sources.append(source)
            existing_by_domain[domain] = source
            outcomes[domain] = "added"
        for result in failed:
            domain = result["domain"]
            existing = existing_by_domain.get(domain)
            if existing is not None and not _is_protected(existing):
                _mark_failure(existing, result["reason"], now)
                outcomes[domain] = "health_failed"

    update_feeds(feeds_path, modifier)
    return outcomes


def discover_sources_for_topics(
        feeds_path: Path | str, provider: LLMProvider,
        score_items: list[dict], *, proxy: str | None = None,
        timeout: float = 12.0,
        max_candidates_per_topic: int = CANDIDATES_PER_TOPIC,
        max_high_topics: int = MAX_HIGH_TOPICS,
        max_explore_topics: int = MAX_EXPLORE_TOPICS,
        round_articles: int = ROUND_ARTICLES,
        explore_articles: int = EXPLORE_ARTICLES,
        fetcher=None, validator=None, keyword_fn=None, source_fn=None,
        now: datetime | None = None, apply: bool = True,
        verify: bool = True) -> dict:
    feeds_path = Path(feeds_path)
    plans = select_round_topics(
        score_items, max_high=max_high_topics,
        max_explore=max_explore_topics,
        round_articles=round_articles,
        explore_articles=explore_articles)
    report = {
        "plans": [],
        "candidates": [],
        "added": 0,
        "updated": 0,
        "protected": 0,
        "rejected": 0,
        "duplicate_domain": 0,
        "health_failed": 0,
        "planned": 0,
    }
    if not plans:
        return report

    cfg = load_feeds(feeds_path)
    existing_by_domain: dict[str, SourceConfig] = {}
    for source in cfg.sources:
        existing_by_domain.setdefault(source_domain(source.url), source)
    keyword_fn = keyword_fn or suggest_keywords
    source_fn = source_fn or suggest_sources
    accepted: list[dict] = []
    failed: list[dict] = []
    seen_domains: set[str] = set()
    timestamp = (now or datetime.now(timezone.utc)).isoformat()

    for plan in plans:
        directions = build_search_directions(
            str(plan.get("topic_name") or ""), provider,
            keyword_fn=keyword_fn)
        plan_report = {
            "topic_id": plan.get("topic_id"),
            "topic_name": plan.get("topic_name"),
            "main_topic_id": plan.get("main_topic_id"),
            "kind": plan.get("kind"),
            "score": plan.get("score"),
            "confidence": plan.get("confidence"),
            "status": plan.get("status"),
            "article_quota": plan.get("article_quota"),
            "reason": plan.get("reason"),
            "directions": directions,
        }
        report["plans"].append(plan_report)
        try:
            candidates = source_fn(
                str(plan.get("topic_name") or ""), provider,
                limit=max_candidates_per_topic) or []
        except Exception as exc:  # noqa: BLE001
            plan_report["error"] = f"候选生成失败：{exc}"
            continue
        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            url = str(candidate.get("url") or "").strip()
            domain = source_domain(url)
            if not domain:
                report["candidates"].append({
                    "topic_id": plan.get("topic_id"),
                    "topic_name": plan.get("topic_name"),
                    "name": candidate.get("name"),
                    "url": url,
                    "domain": "",
                    "status": "rejected",
                    "reason": "来源地址无效",
                })
                continue
            if domain in seen_domains:
                report["candidates"].append({
                    "topic_id": plan.get("topic_id"),
                    "topic_name": plan.get("topic_name"),
                    "name": candidate.get("name"),
                    "url": url,
                    "domain": domain,
                    "status": "duplicate_domain",
                    "reason": "同域名候选已处理",
                })
                continue
            existing = existing_by_domain.get(domain)
            if existing is not None and _is_protected(existing):
                seen_domains.add(domain)
                report["candidates"].append({
                    "topic_id": plan.get("topic_id"),
                    "topic_name": plan.get("topic_name"),
                    "name": candidate.get("name"),
                    "url": url,
                    "domain": domain,
                    "status": "protected",
                    "reason": "来源被人工禁用或修改，不自动覆盖",
                })
                continue
            seen_domains.add(domain)
            if not verify:
                report["candidates"].append({
                    "topic_id": plan.get("topic_id"),
                    "topic_name": plan.get("topic_name"),
                    "name": candidate.get("name"),
                    "url": url,
                    "domain": domain,
                    "type": str(candidate.get("type") or "scrape"),
                    "status": "planned",
                    "reason": "dry-run 候选来源，正式运行时再验证",
                    "samples": [],
                })
                continue
            verification = verify_source_candidate(
                candidate, plan, directions, fetcher=fetcher,
                validator=validator, proxy=proxy, timeout=timeout)
            verification["plan"] = plan
            item = {
                "topic_id": plan.get("topic_id"),
                "topic_name": plan.get("topic_name"),
                "name": verification["name"],
                "url": verification["url"],
                "domain": verification["domain"],
                "type": verification["type"],
                "status": verification["status"],
                "reason": verification["reason"],
                "samples": verification["samples"],
            }
            if verification["ok"]:
                accepted.append(verification)
            else:
                failed.append(verification)
            report["candidates"].append(item)

    outcomes = _apply_results(feeds_path, accepted, failed, timestamp) \
        if apply and (accepted or failed) else {}
    for item in report["candidates"]:
        outcome = outcomes.get(item["domain"])
        if item["status"] == "verified" and outcome:
            item["status"] = outcome
        elif item["status"] == "rejected" and outcome == "health_failed":
            item["status"] = "health_failed"
        if item["status"] == "rejected":
            report["rejected"] += 1
        elif item["status"] == "protected":
            report["protected"] += 1
        elif item["status"] == "duplicate_domain":
            report["duplicate_domain"] += 1
        elif item["status"] == "added":
            report["added"] += 1
        elif item["status"] == "updated":
            report["updated"] += 1
        elif item["status"] == "health_failed":
            report["health_failed"] += 1
        elif item["status"] == "planned":
            report["planned"] += 1
    return report