from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from app.config import Config
from app.db import connect, init_db
from app.evolution import collection as C
from app.feeds import SourceConfig
from app.models import Article
from app.store import Store


NOW = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)


def make_store(tmp_path):
    config = Config(data_dir=tmp_path, llm_provider="mock", image_provider="mock")
    config.ensure_dirs()
    conn = connect(config.db_path)
    init_db(conn)
    return Store(conn, config)


def source(name, *, mode="list"):
    return SourceConfig(
        name=name, type="rss", url=f"https://{name}.example.com/feed.xml",
        topics=["AI"], mode=mode)


def feed_xml(name, count, *, base_hours=0):
    items = []
    for index in range(count):
        published = NOW - timedelta(hours=base_hours + index)
        items.append(
            "<item>"
            f"<title>{name} 文章 {index}</title>"
            f"<link>https://{name}.example.com/p/{index}</link>"
            f"<pubDate>{published.strftime('%a, %d %b %Y %H:%M:%S GMT')}</pubDate>"
            f"<description>{name} 的测试正文 {index}</description>"
            "</item>"
        )
    return (
        '<?xml version="1.0"?><rss version="2.0"><channel>'
        f"<title>{name}</title>{''.join(items)}</channel></rss>"
    )


def article(url, *, title="正文", content=None):
    if content is None:
        content = "\n".join(
            f"{url} 第 {index} 段不同的正文内容。" for index in range(80))
    return Article(
        title=title, content_md=content, url=url,
        source_name="", source_type="", published_at=None,
        images=[], raw_summary=None, fetched_at=NOW)


def test_discovery_selects_newest_across_five_sources():
    sources = [source(f"s{i}") for i in range(6)]
    feeds = {
        item.url: feed_xml(item.name, 10, base_hours=index * 10)
        for index, item in enumerate(sources)
    }
    result = C.discover_round_candidates(
        sources, fetch_text=feeds.__getitem__, now=NOW)

    assert result["stats"]["source_count"] == 5
    assert result["stats"]["candidate_count"] == 50
    assert result["stats"]["source_errors"] == []
    assert result["stats"]["within_budget"] == 10
    assert all(count <= 3 for count in result["stats"]["selected_by_source"].values())

    pairs = [
        (NOW - timedelta(hours=index * 10 + item), url)
        for index in range(5)
        for item, url in enumerate(
            f"https://s{index}.example.com/p/{item}" for item in range(10))
    ]
    pairs.sort(key=lambda pair: -pair[0].timestamp())
    counts: Counter[str] = Counter()
    expected: list[str] = []
    for _published, url in pairs:
        name = urlparse(url).netloc.split(".", 1)[0]
        if counts[name] >= 3:
            continue
        expected.append(url)
        counts[name] += 1
        if len(expected) >= 10:
            break
    assert [candidate.url for candidate in result["candidates"]] == expected


def test_only_selected_candidates_request_bodies(tmp_path):
    store = make_store(tmp_path)
    sources = [source(f"s{i}") for i in range(5)]
    feeds = {
        item.url: feed_xml(item.name, 10, base_hours=index * 10)
        for index, item in enumerate(sources)
    }
    calls = []

    def fetcher(url):
        calls.append(url)
        return article(url)

    result = C.collect_with_budget(
        sources, store, fetch_text=feeds.__getitem__, fetcher=fetcher,
        near_dedup=False, now=NOW)

    assert len(calls) == 10
    assert result["stats"]["candidate_count"] == 50
    assert result["stats"]["within_budget"] == 10
    assert result["stats"]["body_requested"] == 10
    assert result["stats"]["final_count"] == 10
    assert len(result["articles"]) == 10
    assert all(count <= 3 for count in result["stats"]["selected_by_source"].values())


def test_rss_candidate_discovery_disables_enrich(monkeypatch):
    calls = {}

    def fake_feed(url, name, **kwargs):
        calls.update(kwargs)
        return [article(f"https://{name}.example.com/p/1")]

    monkeypatch.setattr(C, "fetch_feed", fake_feed)
    candidates, error = C.discover_source_candidates(
        source("rssonly"), now=NOW)
    assert error is None
    assert len(candidates) == 1
    assert calls["enrich"] is False


def test_scrape_source_candidates_use_listing_titles_and_missing_dates():
    listing = """
    <html><body>
      <a href="/p/1">AI Agent 实战一</a>
      <a href="/p/2">AI Agent 实战二</a>
    </body></html>
    """
    item = SourceConfig(
        name="list", type="scrape", url="https://list.example.com/blog",
        topics=["AI"], mode="list")
    candidates, error = C.discover_source_candidates(
        item, fetch_text=lambda url: listing, now=NOW)
    assert error is None
    assert [candidate.title for candidate in candidates] == [
        "AI Agent 实战一", "AI Agent 实战二"]
    assert all(candidate.date_missing for candidate in candidates)


def test_seven_day_window_does_not_expand_when_five_candidates_exist():
    sources = [source("a"), source("b"), source("c"), source("d")]
    feeds = {
        sources[0].url: feed_xml("a", 2, base_hours=0),
        sources[1].url: feed_xml("b", 2, base_hours=0),
        sources[2].url: feed_xml("c", 1, base_hours=0),
        sources[3].url: feed_xml("d", 6, base_hours=20 * 24),
    }
    result = C.discover_round_candidates(
        sources, fetch_text=feeds.__getitem__, now=NOW)
    assert result["stats"]["window_days"] == 7
    assert result["stats"]["window_expanded"] is False
    assert result["stats"]["within_budget"] == 5
    assert all(
        candidate.effective_at() >= NOW - timedelta(days=7)
        for candidate in result["candidates"])


def test_window_expands_to_thirty_days_only_when_needed():
    sources = [source(name) for name in ("a", "b", "c", "d", "e")]
    feeds = {
        sources[0].url: feed_xml("a", 1, base_hours=0),
        sources[1].url: feed_xml("b", 1, base_hours=0),
        sources[2].url: feed_xml("c", 1, base_hours=0),
        sources[3].url: feed_xml("d", 1, base_hours=0),
        sources[4].url: feed_xml("e", 6, base_hours=20 * 24),
    }
    result = C.discover_round_candidates(
        sources, fetch_text=feeds.__getitem__, now=NOW)
    assert result["stats"]["window_days"] == 30
    assert result["stats"]["window_expanded"] is True
    assert "扩大到 30 天" in result["stats"]["window_reason"]
    assert result["stats"]["within_budget"] == 7


def test_archived_candidates_are_skipped_on_repeat(tmp_path):
    store = make_store(tmp_path)
    item = source("archive")
    feeds = {item.url: feed_xml("archive", 3, base_hours=0)}
    first = C.collect_with_budget(
        [item], store, fetch_text=feeds.__getitem__,
        fetcher=article, now=NOW)
    assert first["stats"]["final_count"] == 3
    for saved in first["articles"]:
        store.save_article(saved)

    calls = []
    second = C.collect_with_budget(
        [item], store, fetch_text=feeds.__getitem__,
        fetcher=lambda url: calls.append(url) or article(url), now=NOW)
    assert second["stats"]["archived_skipped"] == 3
    assert second["stats"]["within_budget"] == 0
    assert second["stats"]["body_requested"] == 0
    assert calls == []


def test_source_discovery_failure_does_not_block_other_sources():
    good = source("good")
    bad = source("bad")

    def fetch(url):
        if url == bad.url:
            raise RuntimeError("feed down")
        return feed_xml("good", 3, base_hours=0)

    result = C.discover_round_candidates(
        [bad, good], fetch_text=fetch, now=NOW)
    assert result["stats"]["source_errors"] == [{
        "source_name": "bad", "error": "feed down"}]
    assert result["stats"]["candidate_count"] == 3
    assert result["stats"]["within_budget"] == 3


def test_duplicate_urls_across_sources_are_counted_once():
    first = source("one")
    second = SourceConfig(
        name="two", type="rss", url=first.url, topics=["AI"])
    result = C.discover_round_candidates(
        [first, second],
        fetch_text=lambda url: feed_xml("one", 3, base_hours=0), now=NOW)
    assert result["stats"]["candidate_count"] == 6
    assert result["stats"]["duplicate_url"] == 3
    assert result["stats"]["within_budget"] == 3


def test_near_duplicate_bodies_are_collapsed(tmp_path):
    store = make_store(tmp_path)
    item = source("dup")
    feeds = {item.url: feed_xml("dup", 2, base_hours=0)}

    def fetcher(url):
        return article(url, title="同一个标题", content="同一段正文" * 200)

    result = C.collect_with_budget(
        [item], store, fetch_text=feeds.__getitem__,
        fetcher=fetcher, now=NOW)
    assert result["stats"]["body_requested"] == 2
    assert result["stats"]["near_duplicate"] == 1
    assert result["stats"]["final_count"] == 1


def test_body_failures_and_non_articles_have_separate_counts(tmp_path):
    store = make_store(tmp_path)
    item = source("failure")
    feeds = {item.url: feed_xml("failure", 3, base_hours=0)}

    def fetcher(url):
        if url.endswith("/1"):
            return None
        if url.endswith("/2"):
            raise RuntimeError("timeout")
        return article(url)

    result = C.collect_with_budget(
        [item], store, fetch_text=feeds.__getitem__,
        fetcher=fetcher, now=NOW)
    assert result["stats"]["body_requested"] == 3
    assert result["stats"]["body_failed"] == 1
    assert result["stats"]["non_article"] == 1
    assert result["stats"]["final_count"] == 1
    assert "timeout" in result["stats"]["errors"][0]["error"]


def test_post_filter_reports_filtered_count(tmp_path):
    store = make_store(tmp_path)
    item = source("filter")
    feeds = {item.url: feed_xml("filter", 3, base_hours=0)}
    result = C.collect_with_budget(
        [item], store, fetch_text=feeds.__getitem__,
        fetcher=article, post_filter=lambda articles: articles[:1], now=NOW)
    assert result["stats"]["filtered"] == 2
    assert result["stats"]["final_count"] == 1