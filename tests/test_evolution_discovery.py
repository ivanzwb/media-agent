from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.config import Config
from app.db import connect, init_db
from app.evolution import discovery as D
from app.feeds import (
    FeedsConfig, HEALTH_FAILING, HEALTH_HEALTHY, MANUAL_STATE_DEFAULT,
    MANUAL_STATE_DISABLED, MANUAL_STATE_EDITED, ORIGIN_EVOLUTION,
    ORIGIN_MANUAL, SourceConfig, load_feeds, save_feeds)
from app.store import Store
from app.web.server import create_app


NOW = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)

RSS = """<?xml version="1.0"?>
<rss version="2.0"><channel>
  <title>Acme AI Blog</title>
  <item>
    <title>AI Agent 最新落地进展</title>
    <link>https://acme.com/posts/agent</link>
    <pubDate>Mon, 02 Nov 2026 08:00:00 GMT</pubDate>
    <description>AI Agent 在业务流程中的实际应用和边界。</description>
  </item>
  <item>
    <title>AI Agent 团队如何选择工具</title>
    <link>https://acme.com/posts/tools</link>
    <pubDate>Tue, 03 Nov 2026 08:00:00 GMT</pubDate>
    <description>智能体工具选型的几个判断标准。</description>
  </item>
</channel></rss>
"""

UNRELATED_RSS = """<?xml version="1.0"?>
<rss version="2.0"><channel><title>Cooking</title>
  <item><title>本周家常菜谱</title><link>https://food.com/a</link>
  <pubDate>Mon, 02 Nov 2026 08:00:00 GMT</pubDate>
  <description>茄子与豆角的做法。</description></item>
</channel></rss>
"""


def score_item(topic_id, name, *, status="strengthen", score=80,
               confidence=0.6, main_topic_id="main-ai", age_bucket=7,
               sample_count=4):
    return {
        "account_id": "wx-test",
        "topic_id": topic_id,
        "topic_name": name,
        "main_topic_id": main_topic_id,
        "age_bucket": age_bucket,
        "content_format": "实操指南",
        "sample_count": sample_count,
        "score": score,
        "confidence": confidence,
        "status": status,
        "status_label": "加强" if status == "strengthen" else "探索",
    }


def plan_for(topic_name="AI Agent", topic_id="subtopic-ai-agent"):
    return {
        "topic_id": topic_id,
        "topic_name": topic_name,
        "main_topic_id": "main-ai",
        "kind": "strengthen",
        "article_quota": 10,
        "reason": "高分加强主题",
    }


def candidate(name, url, type_="rss"):
    return {"name": name, "url": url, "type": type_}


def no_network(url):
    raise AssertionError(f"不应请求网络：{url}")


def passthrough(url):
    return url


def test_select_topics_uses_two_boost_and_one_adjacent_explore():
    scores = [
        score_item("topic-a", "主题 A", score=88),
        score_item("topic-a", "主题 A", score=86, age_bucket=1),
        score_item("topic-b", "主题 B", score=82),
        score_item("topic-c", "主题 C", score=76),
        score_item("topic-x", "相邻探索", status="explore",
                   score=55, confidence=0.4, sample_count=2),
        score_item("topic-h", "无关探索", status="explore",
                   score=70, confidence=0.5, main_topic_id="main-health",
                   sample_count=2),
    ]
    plans = D.select_round_topics(scores)
    assert [plan["topic_id"] for plan in plans] == [
        "topic-a", "topic-b", "topic-x"]
    assert [plan["kind"] for plan in plans] == [
        "strengthen", "strengthen", "explore"]
    assert [plan["article_quota"] for plan in plans] == [4, 4, 2]
    assert sum(plan["article_quota"] for plan in plans) == 10


def test_explore_budget_is_shared_across_topics():
    scores = [
        score_item("topic-a", "主题 A", score=88),
        score_item("topic-b", "主题 B", score=82),
        score_item("topic-x", "探索一", status="explore",
                   score=55, confidence=0.4, sample_count=2),
        score_item("topic-y", "探索二", status="explore",
                   score=54, confidence=0.3, sample_count=1),
    ]
    plans = D.select_round_topics(scores, max_explore=2)
    explore = [plan for plan in plans if plan["kind"] == "explore"]
    assert [plan["article_quota"] for plan in explore] == [1, 1]
    assert sum(plan["article_quota"] for plan in plans) == 10


def test_select_topics_returns_empty_without_boosted_topic():
    assert D.select_round_topics([
        score_item("topic-x", "探索", status="explore", sample_count=2)
    ]) == []


def test_search_directions_keep_three_to_five_terms():
    directions = D.build_search_directions(
        "AI Agent", object(),
        keyword_fn=lambda topic, provider, limit: [
            "AI Agent", "智能体", "Agent 应用", "工具调用", "记忆", "评测"])
    assert 3 <= len(directions) <= 5
    assert directions[0] == "AI Agent"
    fallback = D.build_search_directions(
        "AI Agent", object(),
        keyword_fn=lambda topic, provider, limit: [])
    assert 3 <= len(fallback) <= 5


def test_rss_candidate_verifies_and_persists_metadata(tmp_path):
    feeds = tmp_path / "feeds.yaml"
    save_feeds(FeedsConfig(topics=[], sources=[]), feeds)
    pages = {"https://acme.com/feed": RSS}
    report = D.discover_sources_for_topics(
        feeds, object(), [score_item("subtopic-ai-agent", "AI Agent")],
        fetcher=pages.__getitem__, validator=passthrough,
        keyword_fn=lambda topic, provider, limit: ["智能体", "AI Agent 应用"],
        source_fn=lambda topic, provider, limit: [
            candidate("Acme AI", "https://acme.com/feed")],
        now=NOW)

    assert report["added"] == 1
    assert report["candidates"][0]["status"] == "added"
    cfg = load_feeds(feeds)
    assert len(cfg.sources) == 1
    source = cfg.sources[0]
    assert source.origin == ORIGIN_EVOLUTION
    assert source.manual_state == MANUAL_STATE_DEFAULT
    assert source.url == "https://acme.com/feed"
    assert source.topics == ["AI Agent"]
    assert source.recommended_topics == ["AI Agent"]
    assert source.first_verified_at == NOW.isoformat()
    assert source.success_rate == 1.0
    assert source.success_count == 1
    assert source.health_status == HEALTH_HEALTHY
    assert len(report["candidates"][0]["samples"]) == 2


def test_rss_verification_does_not_enrich_article_bodies(tmp_path, monkeypatch):
    feeds = tmp_path / "feeds.yaml"
    save_feeds(FeedsConfig(topics=[], sources=[]), feeds)
    captured = {}
    real_parse = D.parse_feed

    def fake_parse(text, name, **kwargs):
        captured.update(kwargs)
        return real_parse(text, name, **kwargs)

    monkeypatch.setattr(D, "parse_feed", fake_parse)
    D.discover_sources_for_topics(
        feeds, object(), [score_item("subtopic-ai-agent", "AI Agent")],
        fetcher=lambda url: RSS, validator=passthrough,
        keyword_fn=lambda topic, provider, limit: ["智能体"],
        source_fn=lambda topic, provider, limit: [
            candidate("Acme", "https://acme.com/feed")],
        now=NOW)

    assert captured["enrich"] is False


def test_same_domain_variants_are_not_added_twice(tmp_path):
    feeds = tmp_path / "feeds.yaml"
    save_feeds(FeedsConfig(topics=[], sources=[]), feeds)
    pages = {
        "https://acme.com/feed": RSS,
        "https://www.acme.com/rss.xml": RSS,
    }
    calls = []

    def fetch(url):
        calls.append(url)
        return pages[url]

    report = D.discover_sources_for_topics(
        feeds, object(), [score_item("subtopic-ai-agent", "AI Agent")],
        fetcher=fetch, validator=passthrough,
        keyword_fn=lambda topic, provider, limit: ["智能体"],
        source_fn=lambda topic, provider, limit: [
            candidate("Acme", "https://acme.com/feed"),
            candidate("Acme WWW", "https://www.acme.com/rss.xml"),
        ],
        now=NOW)

    assert report["added"] == 1
    assert report["duplicate_domain"] == 1
    assert len(load_feeds(feeds).sources) == 1
    assert len(calls) == 1


def test_unrelated_samples_are_rejected(tmp_path):
    feeds = tmp_path / "feeds.yaml"
    save_feeds(FeedsConfig(topics=[], sources=[]), feeds)
    report = D.discover_sources_for_topics(
        feeds, object(), [score_item("subtopic-ai-agent", "AI Agent")],
        fetcher=lambda url: UNRELATED_RSS,
        validator=passthrough,
        keyword_fn=lambda topic, provider, limit: ["智能体"],
        source_fn=lambda topic, provider, limit: [
            candidate("Food", "https://food.com/feed")],
        now=NOW)

    assert report["added"] == 0
    assert report["rejected"] == 1
    assert "不相关" in report["candidates"][0]["reason"]
    assert load_feeds(feeds).sources == []


def test_login_page_is_rejected(tmp_path):
    feeds = tmp_path / "feeds.yaml"
    save_feeds(FeedsConfig(topics=[], sources=[]), feeds)
    login = "<html><body><a href='/login'>登录</a><a href='/about'>关于</a></body></html>"
    report = D.discover_sources_for_topics(
        feeds, object(), [score_item("subtopic-ai-agent", "AI Agent")],
        fetcher=lambda url: login, validator=passthrough,
        keyword_fn=lambda topic, provider, limit: ["智能体"],
        source_fn=lambda topic, provider, limit: [
            candidate("Login", "https://login.com/blog", "scrape"),
        ],
        now=NOW)

    assert report["added"] == 0
    assert report["rejected"] == 1
    assert load_feeds(feeds).sources == []


def test_private_source_url_is_rejected_before_fetch(tmp_path):
    feeds = tmp_path / "feeds.yaml"
    save_feeds(FeedsConfig(topics=[], sources=[]), feeds)
    report = D.discover_sources_for_topics(
        feeds, object(), [score_item("subtopic-ai-agent", "AI Agent")],
        fetcher=no_network,
        keyword_fn=lambda topic, provider, limit: ["智能体"],
        source_fn=lambda topic, provider, limit: [
            candidate("Local", "http://127.0.0.1/feed", "rss"),
        ],
        now=NOW)

    assert report["added"] == 0
    assert report["rejected"] == 1
    assert "本机或内网" in report["candidates"][0]["reason"]


def test_private_resolved_address_is_rejected(monkeypatch):
    monkeypatch.setattr(
        D.socket, "getaddrinfo",
        lambda *args, **kwargs: [
            (2, 1, 6, "", ("10.0.0.7", 443))])
    with pytest.raises(ValueError, match="本机或内网"):
        D._validate_resolved_url("https://example.com/feed")


def test_manual_disabled_source_is_never_restored(tmp_path):
    feeds = tmp_path / "feeds.yaml"
    save_feeds(FeedsConfig(
        topics=[],
        sources=[SourceConfig(
            name="Manual", type="rss", url="https://manual.com/feed",
            topics=["人工"], enabled=False)],
    ), feeds)
    report = D.discover_sources_for_topics(
        feeds, object(), [score_item("subtopic-ai-agent", "AI Agent")],
        fetcher=no_network, validator=no_network,
        keyword_fn=lambda topic, provider, limit: ["智能体"],
        source_fn=lambda topic, provider, limit: [
            candidate("Manual", "https://www.manual.com/rss.xml")],
        now=NOW)

    assert report["protected"] == 1
    source = load_feeds(feeds).sources[0]
    assert source.origin == ORIGIN_MANUAL
    assert source.enabled is False
    assert source.url == "https://manual.com/feed"


def test_unreported_disabled_evolution_source_is_treated_as_manual(tmp_path):
    feeds = tmp_path / "feeds.yaml"
    save_feeds(FeedsConfig(
        topics=[],
        sources=[SourceConfig(
            name="Auto", type="rss", url="https://auto.com/feed",
            enabled=False, origin=ORIGIN_EVOLUTION)],
    ), feeds)
    report = D.discover_sources_for_topics(
        feeds, object(), [score_item("subtopic-ai-agent", "AI Agent")],
        fetcher=no_network, validator=no_network,
        keyword_fn=lambda topic, provider, limit: ["智能体"],
        source_fn=lambda topic, provider, limit: [
            candidate("Auto", "https://auto.com/feed")],
        now=NOW)

    assert report["protected"] == 1
    assert load_feeds(feeds).sources[0].enabled is False


def test_manual_edits_are_not_overwritten(tmp_path):
    feeds = tmp_path / "feeds.yaml"
    save_feeds(FeedsConfig(
        topics=[],
        sources=[SourceConfig(
            name="手工名称", type="rss", url="https://auto.com/feed",
            topics=["手选主题"], enabled=False, origin=ORIGIN_EVOLUTION,
            manual_state=MANUAL_STATE_EDITED)],
    ), feeds)
    report = D.discover_sources_for_topics(
        feeds, object(), [score_item("subtopic-ai-agent", "AI Agent")],
        fetcher=no_network, validator=no_network,
        keyword_fn=lambda topic, provider, limit: ["智能体"],
        source_fn=lambda topic, provider, limit: [
            candidate("覆盖名称", "https://auto.com/feed")],
        now=NOW)

    assert report["protected"] == 1
    source = load_feeds(feeds).sources[0]
    assert source.name == "手工名称"
    assert source.topics == ["手选主题"]
    assert source.enabled is False
    assert source.manual_state == MANUAL_STATE_EDITED


def test_one_failed_candidate_does_not_block_others(tmp_path):
    feeds = tmp_path / "feeds.yaml"
    save_feeds(FeedsConfig(topics=[], sources=[]), feeds)
    pages = {"https://good.com/feed": RSS}

    def fetch(url):
        if url not in pages:
            raise RuntimeError("unreachable")
        return pages[url]

    report = D.discover_sources_for_topics(
        feeds, object(), [score_item("subtopic-ai-agent", "AI Agent")],
        fetcher=fetch, validator=passthrough,
        keyword_fn=lambda topic, provider, limit: ["智能体"],
        source_fn=lambda topic, provider, limit: [
            candidate("Bad", "https://bad.com/feed"),
            candidate("Good", "https://good.com/feed"),
        ],
        now=NOW)

    assert report["rejected"] == 1
    assert report["added"] == 1
    assert "unreachable" in report["candidates"][0]["reason"]
    urls = [source.url for source in load_feeds(feeds).sources]
    assert urls == ["https://good.com/feed"]


def test_evolution_source_failure_is_recorded_not_disabled(tmp_path):
    feeds = tmp_path / "feeds.yaml"
    save_feeds(FeedsConfig(
        topics=[],
        sources=[SourceConfig(
            name="Auto", type="rss", url="https://auto.com/feed",
            enabled=True, origin=ORIGIN_EVOLUTION, success_count=2,
            success_rate=1.0, health_status=HEALTH_HEALTHY)],
    ), feeds)
    report = D.discover_sources_for_topics(
        feeds, object(), [score_item("subtopic-ai-agent", "AI Agent")],
        fetcher=no_network, validator=passthrough,
        keyword_fn=lambda topic, provider, limit: ["智能体"],
        source_fn=lambda topic, provider, limit: [
            candidate("Auto", "https://auto.com/feed")],
        now=NOW)

    assert report["health_failed"] == 1
    source = load_feeds(feeds).sources[0]
    assert source.enabled is True
    assert source.failure_count == 1
    assert source.consecutive_failures == 1
    assert source.success_rate == pytest.approx(2 / 3)
    assert source.health_status == HEALTH_FAILING
    assert "不应请求网络" in source.last_error


def test_successful_recheck_recovers_auto_disabled_source(tmp_path):
    feeds = tmp_path / "feeds.yaml"
    save_feeds(FeedsConfig(
        topics=[],
        sources=[SourceConfig(
            name="Auto", type="rss", url="https://auto.com/feed",
            enabled=False, origin=ORIGIN_EVOLUTION, failure_count=1,
            consecutive_failures=1, success_rate=0.0,
            health_status=HEALTH_FAILING)],
    ), feeds)
    report = D.discover_sources_for_topics(
        feeds, object(), [score_item("subtopic-ai-agent", "AI Agent")],
        fetcher=lambda url: RSS, validator=passthrough,
        keyword_fn=lambda topic, provider, limit: ["智能体"],
        source_fn=lambda topic, provider, limit: [
            candidate("Auto", "https://auto.com/feed")],
        now=NOW)

    assert report["updated"] == 1
    source = load_feeds(feeds).sources[0]
    assert source.enabled is True
    assert source.consecutive_failures == 0
    assert source.success_count == 1
    assert source.success_rate == 0.5
    assert source.health_status == HEALTH_HEALTHY


def test_existing_auto_source_matches_domain_variant(tmp_path):
    feeds = tmp_path / "feeds.yaml"
    save_feeds(FeedsConfig(
        topics=[],
        sources=[SourceConfig(
            name="Auto", type="rss", url="https://auto.com/feed",
            origin=ORIGIN_EVOLUTION)],
    ), feeds)
    report = D.discover_sources_for_topics(
        feeds, object(), [score_item("subtopic-ai-agent", "AI Agent")],
        fetcher=lambda url: RSS, validator=passthrough,
        keyword_fn=lambda topic, provider, limit: ["智能体"],
        source_fn=lambda topic, provider, limit: [
            candidate("Auto", "https://www.auto.com/rss.xml")],
        now=NOW)

    assert report["updated"] == 1
    sources = load_feeds(feeds).sources
    assert len(sources) == 1
    assert sources[0].url == "https://auto.com/feed"
    assert sources[0].name == "Auto"


def test_source_health_fields_roundtrip(tmp_path):
    feeds = tmp_path / "feeds.yaml"
    source = SourceConfig(
        name="Auto", type="rss", url="https://auto.com/feed",
        enabled=True, origin=ORIGIN_EVOLUTION,
        recommended_topics=["AI Agent"],
        recommend_reason="高分主题",
        first_verified_at="2026-11-10T09:00:00+00:00",
        last_verified_at="2026-11-11T09:00:00+00:00",
        last_success_at="2026-11-11T09:00:00+00:00",
        last_failure_at="2026-11-09T09:00:00+00:00",
        success_count=3, failure_count=1, consecutive_failures=0,
        success_rate=0.75, health_status=HEALTH_HEALTHY,
        last_error="previous error",
    )
    save_feeds(FeedsConfig(topics=[], sources=[source]), feeds)
    loaded = load_feeds(feeds).sources[0]
    assert loaded.origin == ORIGIN_EVOLUTION
    assert loaded.recommended_topics == ["AI Agent"]
    assert loaded.recommend_reason == "高分主题"
    assert loaded.first_verified_at == source.first_verified_at
    assert loaded.last_failure_at == source.last_failure_at
    assert loaded.success_count == 3
    assert loaded.failure_count == 1
    assert loaded.success_rate == 0.75
    assert loaded.health_status == HEALTH_HEALTHY
    assert loaded.last_error == "previous error"


def test_source_toggle_and_edit_mark_manual_state(tmp_path):
    config = Config(
        data_dir=tmp_path, llm_provider="mock", image_provider="mock")
    config.ensure_dirs()
    conn = connect(config.db_path)
    init_db(conn)
    Store(conn, config)
    feeds = tmp_path / "feeds.yaml"
    save_feeds(FeedsConfig(
        topics=[],
        sources=[SourceConfig(
            name="Auto", type="rss", url="https://auto.com/feed",
            origin=ORIGIN_EVOLUTION)],
    ), feeds)
    client = TestClient(create_app(config, feeds_path=feeds))

    toggled = client.post(
        "/sources/toggle", data={"url": "https://auto.com/feed"},
        follow_redirects=False)
    assert toggled.status_code == 303
    source = load_feeds(feeds).sources[0]
    assert source.enabled is False
    assert source.manual_state == MANUAL_STATE_DISABLED

    edited = client.post(
        "/sources/edit",
        data={
            "url": "https://auto.com/feed", "name": "改名",
            "type": "rss", "topics": "AI", "mode": "single",
            "max_pages": "1", "new_url": "",
        },
        follow_redirects=False)
    assert edited.status_code == 303
    source = load_feeds(feeds).sources[0]
    assert source.name == "改名"
    assert source.manual_state == MANUAL_STATE_EDITED
    assert source.enabled is False
    api = client.get("/api/feeds").json()
    assert api["sources"][0]["origin"] == ORIGIN_EVOLUTION
    assert api["sources"][0]["manual_state"] == MANUAL_STATE_EDITED