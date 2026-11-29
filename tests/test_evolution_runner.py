import hashlib
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from app.config import Config
from app.db import connect, init_db
from app.evolution import runner as R
from app.evolution.models import TopicStyleProfile
from app.feeds import SourceConfig
from app.llm.providers.mock import MockProvider
from app.models import Article, Draft
from app.store import Store


NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
TOPIC_ID = "topic-ai-agent"


def make_store(tmp_path):
    config = Config(data_dir=tmp_path, llm_provider="mock", image_provider="mock")
    config.ensure_dirs()
    conn = connect(config.db_path)
    init_db(conn)
    store = Store(conn, config)
    store.register_content_topic("main-ai", "AI", level="main")
    store.register_content_topic(
        TOPIC_ID, "AI Agent", parent_topic_id="main-ai")
    return config, store


def source(name="ai-source", *, topic="AI Agent"):
    return SourceConfig(
        name=name, type="rss", url=f"https://{name}.example.com/feed.xml",
        topics=[topic], mode="single")


def write_feeds(tmp_path, sources):
    path = tmp_path / "feeds.yaml"
    path.write_text(yaml.safe_dump({
        "topics": [{"name": "AI", "keywords": []}],
        "sources": [
            {"name": item.name, "type": item.type, "url": item.url,
             "topics": item.topics, "enabled": item.enabled}
            for item in sources
        ],
    }, allow_unicode=True), encoding="utf-8")
    return path


def feed_xml(name, count=20):
    items = []
    for index in range(count):
        published = NOW - timedelta(hours=index)
        items.append(
            "<item>"
            f"<title>AI Agent 文章 {index}</title>"
            f"<link>https://{name}.example.com/p/{index}</link>"
            f"<pubDate>{published.strftime('%a, %d %b %Y %H:%M:%S GMT')}</pubDate>"
            f"<description>AI Agent 的测试正文 {index}</description>"
            "</item>"
        )
    return (
        '<?xml version="1.0"?><rss version="2.0"><channel>'
        f"<title>{name}</title>{''.join(items)}</channel></rss>")


def article(url, index):
    paragraphs = ["AI Agent 文章说明流程、边界和可执行步骤。"]
    for segment in range(80):
        token = hashlib.sha256(f"{url}-{segment}".encode()).hexdigest()
        paragraphs.append(f"第 {segment} 段 {token}")
    content = "\n".join(paragraphs)
    return Article(
        title=f"AI Agent 文章 {index}", content_md=content, url=url,
        source_name="", source_type="", published_at=NOW - timedelta(hours=index),
        images=[], raw_summary=None, fetched_at=NOW)


def score_item(**overrides):
    item = {
        "score_kind": "topic_performance", "score_version": "1",
        "account_id": "wx-test", "topic_id": TOPIC_ID, "main_topic_id": "main-ai",
        "topic_name": "AI Agent", "age_bucket": 7, "content_format": "analysis",
        "window_start": "2026-11-01", "window_end": "2026-11-20",
        "sample_count": 3, "score": 82.0, "read_index": 0.9,
        "comment_index": 0.8, "share_index": 0.7, "finish_rate": 0.6,
        "confidence": 0.5, "status": "strengthen", "status_label": "加强",
        "weights": {"read_user": 0.6}, "explanation": {"article_ids": [1, 2, 3]},
        "input_hash": "score-hash",
    }
    item.update(overrides)
    return item


def install_scoring(monkeypatch, items):
    def fake_score(store, *, account_id="", persist=True, **_kwargs):
        if persist:
            store.replace_topic_scores(
                account_id, items, score_version="1",
                window_start="2026-11-01", window_end="2026-11-20")
        return {
            "score_version": "1", "weights": {"read_user": 0.6},
            "stat_window": {"start_date": "2026-11-01", "end_date": "2026-11-20"},
            "input_hash": items[0]["input_hash"] if items else "",
            "items": items, "evidence": {},
        }
    monkeypatch.setattr(R, "score_topics", fake_score)


def install_rewrite(monkeypatch, *, fail_index=None, fail_style=None):
    styles = []

    def fake_rewrite(article, provider, style=None, **_kwargs):
        style_id = getattr(style, "id", None)
        styles.append(style_id)
        index = int(article.url.rsplit("/", 1)[-1])
        if (index == fail_index and article.source_name == "ai-source-0") \
                or (fail_style is not None and style_id == fail_style):
            raise ValueError("单篇改写失败")
        return Draft(
            article_id=article.id or 0,
            title_candidates=[f"改写：{article.title}"],
            body_md="AI Agent 改写正文。" * 80,
            topic=article.topic or "AI Agent", source_url=article.url,
            source_name=article.source_name, digest="这是用于测试的完整摘要内容。")
    monkeypatch.setattr(R, "rewrite", fake_rewrite)
    monkeypatch.setattr("app.store._web_image_for_title", lambda *_args: None)
    return styles


def save_style_profile(store, profile_id, status):
    profile = TopicStyleProfile(
        id=profile_id, topic_id=TOPIC_ID, name=profile_id,
        version=store.next_topic_style_version(TOPIC_ID),
        status=status, sample_count=3, sample_article_ids=[1, 2, 3],
        sample_scores=[80, 82, 84], style={
            "name": profile_id, "description": "先结论后步骤",
            "prompt": "你是中文编辑。", "instruction": "请改写 {content}",
            "analysis": {},
        })
    store.save_topic_style_profile(profile)
    return profile


def no_candidates(_topic, _provider, **_kwargs):
    return []


def no_keywords(_topic, _provider, **_kwargs):
    return ["AI Agent", "智能体"]


def test_runner_uses_configured_stat_window(tmp_path, monkeypatch):
    _config, store = make_store(tmp_path)
    install_scoring(monkeypatch, [])
    captured = {}

    def fake_score(_store, **kwargs):
        captured.update(kwargs)
        return {"items": [], "evidence": {}, "stat_window": {}}

    monkeypatch.setattr(R, "score_topics", fake_score)
    R.run_evolution(
        store, MockProvider([]), feeds_path=write_feeds(tmp_path, []),
        options=R.EvolutionRunOptions(
            mode="dry_run", account_id="wx-test", stat_window_days=14),
        now=NOW)

    assert captured["start_date"] == "2026-11-07"
    assert captured["end_date"] == "2026-11-20"


def test_dry_run_has_no_article_body_or_persistence_side_effects(
        tmp_path, monkeypatch):
    _config, store = make_store(tmp_path)
    existing = source()
    planned = source("planned-source")
    feeds_path = write_feeds(tmp_path, [existing])
    before = feeds_path.read_bytes()
    save_style_profile(store, "style-shadow", "shadow")
    install_scoring(monkeypatch, [score_item()])
    feeds = {
        existing.url: feed_xml(existing.name),
        planned.url: feed_xml(planned.name),
    }
    body_calls = []

    def source_fn(_topic, _provider, **_kwargs):
        return [{
            "name": planned.name, "url": planned.url, "type": "rss",
        }]

    def source_fetcher(_url):
        raise AssertionError("dry-run 不应请求来源样本正文")

    run = R.run_evolution(
        store, MockProvider([]), feeds_path=feeds_path,
        options=R.EvolutionRunOptions(mode="dry_run", account_id="wx-test"),
        keyword_fn=no_keywords, source_fn=source_fn,
        source_fetcher=source_fetcher, fetch_text=feeds.__getitem__,
        fetcher=body_calls.append, now=NOW)

    assert run["status"] == "completed"
    assert run["mode"] == "dry_run"
    assert run["scores"]["items"][0]["topic_id"] == TOPIC_ID
    assert run["selection"][0]["article_quota"] == 10
    assert any(item["status"] == "planned"
               for item in run["sources"]["discovery"]["candidates"])
    assert run["stats"]["body_requested"] == 0
    assert run["stats"]["planned"] == 6
    assert len(run["articles"]) == 6
    assert all(item["status"] == "planned" for item in run["articles"])
    assert body_calls == []
    assert feeds_path.read_bytes() == before
    assert store.conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 0
    assert store.conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 0
    assert store.conn.execute("SELECT COUNT(*) FROM topic_scores").fetchone()[0] == 0
    assert store.conn.execute("SELECT COUNT(*) FROM evolution_runs").fetchone()[0] == 1
    assert store.conn.execute(
        "SELECT COUNT(*) FROM evolution_style_comparisons").fetchone()[0] == 0


def test_execute_enforces_budget_and_persists_full_attribution(
        tmp_path, monkeypatch):
    _config, store = make_store(tmp_path)
    items = [source(f"ai-source-{index}") for index in range(5)]
    feeds_path = write_feeds(tmp_path, items)
    feeds = {item.url: feed_xml(item.name) for item in items}
    install_scoring(monkeypatch, [score_item()])
    styles = install_rewrite(monkeypatch)
    profile = TopicStyleProfile(
        id="style-ai-v1", topic_id=TOPIC_ID, name="AI 实操风", version=1,
        status="active", sample_count=3, sample_article_ids=[1, 2, 3],
        sample_scores=[80, 82, 84], style={
            "name": "AI 实操风", "description": "先结论后步骤",
            "prompt": "你是中文编辑。", "instruction": "请改写 {content}",
            "analysis": {},
        })
    store.save_topic_style_profile(profile)
    body_calls = []

    def fetcher(url):
        body_calls.append(url)
        return article(url, int(url.rsplit("/", 1)[-1]))

    run = R.run_evolution(
        store, MockProvider([]), feeds_path=feeds_path,
        options=R.EvolutionRunOptions(account_id="wx-test"),
        keyword_fn=no_keywords, source_fn=no_candidates,
        fetch_text=feeds.__getitem__,
        fetcher=fetcher, now=NOW)

    assert run["status"] == "completed"
    assert len(body_calls) == 10
    assert run["stats"]["archived"] == 10, {
        key: run["stats"].get(key) for key in (
            "selected_count", "near_duplicate", "filtered", "quota_skipped",
            "rewrite_failed", "drafted", "stage_errors")}
    assert run["stats"]["drafted"] == 10
    assert sum(run["stats"]["selected_by_source"].values()) == 10
    assert max(run["stats"]["selected_by_source"].values()) <= 3
    assert len(run["articles"]) == 10
    assert set(styles) == {profile.id}
    assert run["styles"][profile.id]["version"] == 1
    assert run["sources"]["selected"][0]["name"] == items[0].name
    drafts = store.conn.execute("SELECT id FROM drafts ORDER BY id").fetchall()
    assert len(drafts) == 10
    for row in drafts:
        attribution = store.get_draft_evolution(row["id"])
        assert attribution["evolution_run_id"] == run["id"]
        assert attribution["topic_id"] == TOPIC_ID
        assert attribution["topic_score_id"] is not None
        assert attribution["style_profile_id"] == profile.id
        assert len(attribution["source_article_ids"]) == 1

    for item in items:
        feeds[item.url] = feed_xml(item.name, count=2)
    second = R.run_evolution(
        store, MockProvider([]), feeds_path=feeds_path,
        options=R.EvolutionRunOptions(account_id="wx-test"),
        keyword_fn=no_keywords, source_fn=no_candidates,
        fetch_text=feeds.__getitem__,
        fetcher=fetcher, now=NOW)
    assert second["status"] == "completed"
    assert second["stats"]["archived_skipped"] == 10
    assert second["stats"]["drafted"] == 0
    assert len(body_calls) == 10
    assert store.conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 10


def test_shadow_comparisons_keep_one_formal_draft_per_candidate(tmp_path, monkeypatch):
    _config, store = make_store(tmp_path)
    items = [source(f"ai-source-{index}") for index in range(5)]
    feeds_path = write_feeds(tmp_path, items)
    install_scoring(monkeypatch, [score_item()])
    active = save_style_profile(store, "style-active", "active")
    shadow = save_style_profile(store, "style-shadow", "shadow")
    calls = []

    def fake_rewrite(article, provider, style=None, **_kwargs):
        style_id = style.id
        calls.append((article.url, style_id))
        body = f"{style_id} 正文。" * 80
        if style_id == shadow.id:
            body += '\n\n:::image-prompt\n内部封面提示\n:::'
        return Draft(
            article_id=article.id, title_candidates=[f"{style_id}：{article.title}"],
            body_md=body, topic=article.topic, source_url=article.url,
            source_name=article.source_name, digest="用于质量评分的完整摘要内容。")

    monkeypatch.setattr(R, "rewrite", fake_rewrite)
    monkeypatch.setattr("app.store._web_image_for_title", lambda *_args: None)
    feeds = {source.url: feed_xml(source.name) for source in items}
    run = R.run_evolution(
        store, MockProvider([]), feeds_path=feeds_path,
        options=R.EvolutionRunOptions(account_id="wx-test"),
        keyword_fn=no_keywords, source_fn=no_candidates,
        fetch_text=feeds.__getitem__,
        fetcher=lambda url: article(url, int(url.rsplit("/", 1)[-1])), now=NOW)

    assert run["status"] == "completed"
    assert run["stats"]["drafted"] == 10
    assert run["stats"]["style_comparisons"] == 10
    assert run["stats"]["style_comparisons_completed"] == 10
    assert len(calls) == 20
    assert {style_id for _url, style_id in calls} == {active.id, shadow.id}
    assert store.conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 10
    comparisons = store.list_style_comparisons(
        evolution_run_id=run["id"], include_output=True)
    assert len(comparisons) == 10
    for comparison in comparisons:
        assert comparison["status"] == "completed"
        assert comparison["baseline_style"]["id"] == active.id
        assert comparison["shadow_style"]["id"] == shadow.id
        assert comparison["baseline_quality_score"] is not None
        assert comparison["shadow_quality_score"] is not None
        assert comparison["winner"] in {"baseline", "shadow", "tie"}
        assert comparison["baseline_output"]["body_md"].startswith(active.id)
        assert comparison["shadow_output"]["body_md"].startswith(shadow.id)
        assert "image-prompt" not in comparison["shadow_output"]["body_md"]
        attribution = store.get_draft_evolution(comparison["draft_id"])
        assert attribution["style_profile_id"] == active.id

    feeds = {src.url: feed_xml(src.name) for src in items}
    for src in items:
        feeds[src.url] = feed_xml(src.name, count=2)
    repeated = R.run_evolution(
        store, MockProvider([]), feeds_path=feeds_path,
        options=R.EvolutionRunOptions(account_id="wx-test"),
        keyword_fn=no_keywords, source_fn=no_candidates,
        fetch_text=feeds.__getitem__,
        fetcher=lambda url: article(url, int(url.rsplit("/", 1)[-1])), now=NOW)
    assert repeated["stats"]["archived_skipped"] > 0
    assert repeated["stats"]["style_comparisons"] == 0
    assert len(calls) == 20
    assert store.conn.execute(
        "SELECT COUNT(*) FROM evolution_style_comparisons").fetchone()[0] == 10


def test_existing_evolution_draft_skips_shadow_comparison(tmp_path, monkeypatch):
    _config, store = make_store(tmp_path)
    item = source()
    feeds_path = write_feeds(tmp_path, [item])
    install_scoring(monkeypatch, [score_item()])
    save_style_profile(store, "style-shadow", "shadow")
    saved = store.save_article(article(item.url + "/0", 0))
    saved.source_name = item.name
    store.conn.execute("UPDATE articles SET source_name=? WHERE id=?", (item.name, saved.id))
    store.conn.commit()
    previous_run = store.create_evolution_run(mode="execute")
    draft = store.save_draft(Draft(
        article_id=saved.id, title_candidates=["已有草稿"], body_md="已有正文",
        topic="AI Agent", source_url=saved.url, source_name=item.name,
        origin="evolution", sources=[{"article_id": saved.id, "rank": 1}]))
    store.save_draft_evolution(
        draft.id, evolution_run_id=previous_run, topic_id=TOPIC_ID)
    monkeypatch.setattr(R, "collect_with_budget", lambda **_kwargs: {
        "articles": [saved], "stats": {},
    })
    styles = install_rewrite(monkeypatch)

    run = R.run_evolution(
        store, MockProvider([]), feeds_path=feeds_path,
        options=R.EvolutionRunOptions(account_id="wx-test"),
        keyword_fn=no_keywords, source_fn=no_candidates, now=NOW)

    assert run["status"] == "completed"
    assert run["stats"]["duplicate_drafts"] == 1, (run["stats"], run["articles"])
    assert run["stats"]["style_comparisons"] == 0
    assert styles == []
    assert store.list_style_comparisons(evolution_run_id=run["id"]) == []


def test_shadow_side_failures_do_not_block_formal_drafts(tmp_path, monkeypatch):
    _config, store = make_store(tmp_path)
    item = source()
    feeds_path = write_feeds(tmp_path, [item])
    install_scoring(monkeypatch, [score_item()])
    active = save_style_profile(store, "style-active", "active")
    shadow = save_style_profile(store, "style-shadow", "shadow")

    def fake_rewrite(article, provider, style=None, **_kwargs):
        index = int(article.url.rsplit("/", 1)[-1])
        if (index == 0 and style.id == active.id) \
                or (index == 1 and style.id == shadow.id):
            raise ValueError("单侧改写失败")
        return Draft(
            article_id=article.id, title_candidates=[f"{style.id}：文章 {index}"],
            body_md="AI Agent 改写正文。" * 80, topic=article.topic,
            source_url=article.url, source_name=article.source_name,
            digest="用于质量评分的完整摘要内容。")

    from app.pipeline.score import grade_draft as real_grade_draft

    def fake_grade(draft, **kwargs):
        if "文章 2" in draft.title_candidates[0]:
            raise ValueError("质量评分失败")
        return real_grade_draft(draft, **kwargs)

    monkeypatch.setattr(R, "rewrite", fake_rewrite)
    monkeypatch.setattr(R, "grade_draft", fake_grade)
    monkeypatch.setattr("app.store._web_image_for_title", lambda *_args: None)
    run = R.run_evolution(
        store, MockProvider([]), feeds_path=feeds_path,
        options=R.EvolutionRunOptions(account_id="wx-test"),
        keyword_fn=no_keywords, source_fn=no_candidates,
        fetch_text={item.url: feed_xml(item.name, count=3)}.__getitem__,
        fetcher=lambda url: article(url, int(url.rsplit("/", 1)[-1])), now=NOW)

    assert run["status"] == "completed"
    assert run["stats"]["drafted"] == 2
    assert run["stats"]["rewrite_failed"] == 1
    assert run["stats"]["shadow_rewrite_failed"] == 1
    assert run["stats"]["style_comparisons_partial"] == 3
    assert store.conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0] == 2
    comparisons = store.list_style_comparisons(evolution_run_id=run["id"])
    assert len(comparisons) == 3
    assert all(item["status"] == "partial" for item in comparisons)
    assert sum(bool(item["baseline_error"]) for item in comparisons) == 1
    assert sum(bool(item["shadow_error"]) for item in comparisons) == 1
    assert {error["stage"] for error in run["stats"]["stage_errors"]} == {
        "rewrite", "shadow_rewrite", "grade", "shadow_grade"}


def test_single_fetch_and_rewrite_failures_do_not_stop_other_candidates(
        tmp_path, monkeypatch):
    _config, store = make_store(tmp_path)
    items = [source(f"ai-source-{index}") for index in range(5)]
    feeds_path = write_feeds(tmp_path, items)
    feeds = {item.url: feed_xml(item.name) for item in items}
    install_scoring(monkeypatch, [score_item()])
    install_rewrite(monkeypatch, fail_index=0)

    def fetcher(url):
        index = int(url.rsplit("/", 1)[-1])
        if url.startswith("https://ai-source-0.example.com/") and index == 1:
            raise ValueError("单篇抓取失败")
        return article(url, index)

    run = R.run_evolution(
        store, MockProvider([]), feeds_path=feeds_path,
        options=R.EvolutionRunOptions(account_id="wx-test"),
        keyword_fn=no_keywords, source_fn=no_candidates,
        fetch_text=feeds.__getitem__,
        fetcher=fetcher, now=NOW)

    assert run["status"] == "completed"
    assert run["stats"]["body_failed"] == 1
    assert run["stats"]["archived"] == 9
    assert run["stats"]["rewrite_failed"] == 1
    assert run["stats"]["drafted"] == 8
    assert {error["stage"] for error in run["stats"]["stage_errors"]} == {
        "rewrite"}
    assert len(run["stats"]["stage_errors"]) == 1


def test_stop_preserves_progress_and_prevents_next_article(tmp_path, monkeypatch):
    _config, store = make_store(tmp_path)
    item = source()
    feeds_path = write_feeds(tmp_path, [item])
    install_scoring(monkeypatch, [score_item()])
    install_rewrite(monkeypatch)
    stopped = False

    def progress(event):
        nonlocal stopped
        if event["stage"] == "rewrite" and event["detail"].startswith("已生成草稿"):
            stopped = True

    run = R.run_evolution(
        store, MockProvider([]), feeds_path=feeds_path,
        options=R.EvolutionRunOptions(account_id="wx-test"),
        keyword_fn=no_keywords, source_fn=no_candidates,
        fetch_text={item.url: feed_xml(item.name)}.__getitem__,
        fetcher=lambda url: article(url, int(url.rsplit("/", 1)[-1])),
        progress=progress, should_stop=lambda: stopped, now=NOW)

    assert run["status"] == "cancelled"
    assert run["stats"]["archived"] == 1
    assert run["stats"]["drafted"] == 1
    assert run["finished_at"] is not None
    assert run["logs"][-1]["stage"] == "cancelled"
    assert store.get_evolution_run(run["id"])["status"] == "cancelled"


def test_restart_marks_running_record_interrupted_with_log(tmp_path):
    _config, store = make_store(tmp_path)
    run_id = store.create_evolution_run(mode="execute")
    assert store.claim_evolution_run(run_id)
    store.update_evolution_run(run_id, stage="collect", current=3, total=10)

    assert store.recover_interrupted_evolution_runs() == 1
    run = store.get_evolution_run(run_id)
    assert run["status"] == "interrupted"
    assert run["stage"] == "interrupted"
    assert run["current"] == 3
    assert run["finished_at"] is not None
    assert "服务重启" in run["error"]
    assert run["logs"][-1]["stage"] == "recovery"


def test_database_stop_request_is_observed(tmp_path, monkeypatch):
    _config, store = make_store(tmp_path)
    item = source()
    feeds_path = write_feeds(tmp_path, [item])
    install_scoring(monkeypatch, [score_item()])
    install_rewrite(monkeypatch)
    requested = False

    def progress(event):
        nonlocal requested
        if event["stage"] == "collect" and not requested:
            requested = True
            assert store.request_evolution_stop(event["run_id"])

    run = R.run_evolution(
        store, MockProvider([]), feeds_path=feeds_path,
        options=R.EvolutionRunOptions(account_id="wx-test"),
        keyword_fn=no_keywords, source_fn=no_candidates,
        fetch_text={item.url: feed_xml(item.name)}.__getitem__,
        fetcher=lambda url: article(url, int(url.rsplit("/", 1)[-1])),
        progress=progress, now=NOW)

    assert requested
    assert run["status"] == "cancelled"
    assert run["stats"].get("archived", 0) == 0
    assert run["stats"].get("drafted", 0) == 0


def test_external_heavy_job_lock_prevents_duplicate_execution(tmp_path):
    _config, store = make_store(tmp_path)
    feeds_path = write_feeds(tmp_path, [])
    lock = threading.Lock()
    lock.acquire()
    try:
        with pytest.raises(R.EvolutionBusy):
            R.run_evolution(
                store, MockProvider([]), feeds_path=feeds_path,
                options=R.EvolutionRunOptions(), job_lock=lock)
    finally:
        lock.release()
    assert store.list_evolution_runs() == []


@pytest.mark.parametrize("overrides", [
    {"max_articles": 11}, {"max_sources": 6}, {"max_per_source": 4},
    {"lookback_days": 40, "fallback_days": 30},
])
def test_options_reject_limits_above_hard_caps(overrides):
    with pytest.raises(ValueError):
        R.EvolutionRunOptions(**overrides).validate()


def test_only_one_evolution_run_can_be_claimed(tmp_path):
    _config, store = make_store(tmp_path)
    first = store.create_evolution_run(mode="dry_run")
    second = store.create_evolution_run(mode="dry_run")

    assert store.claim_evolution_run(first) is True
    assert store.claim_evolution_run(second) is False
    assert store.claim_evolution_run(first) is False
    assert store.get_evolution_run(second)["status"] == "pending"


def test_stop_request_survives_reopening_the_database(tmp_path):
    config, store = make_store(tmp_path)
    run_id = store.create_evolution_run(mode="execute")
    assert store.claim_evolution_run(run_id)
    assert store.request_evolution_stop(run_id) is True
    assert store.request_evolution_stop(run_id) is False
    store.conn.close()

    conn = connect(config.db_path)
    reopened = Store(conn, config)
    assert reopened.evolution_run_stop_requested(run_id) is True
    reopened.conn.close()


def test_explore_topics_share_a_two_article_cap():
    plans = [
        {"account_id": "wx-test", "topic_id": "high", "kind": "strengthen",
         "article_quota": 8},
        {"account_id": "wx-test", "topic_id": "explore-a", "kind": "explore",
         "topic_name": "探索 A", "directions": ["方向 A"], "article_quota": 1},
        {"account_id": "wx-test", "topic_id": "explore-b", "kind": "explore",
         "topic_name": "探索 B", "directions": ["方向 B"], "article_quota": 1},
    ]
    source_plans = {
        "source-a": plans[1], "source-b": plans[2], "high-source": plans[0],
    }
    items = [
        Article(
            title=f"探索 {label.upper()} 文章 {index}", content_md="正文",
            url=f"https://{label}.example.com/{index}",
            source_name=f"source-{label}", source_type="rss", published_at=NOW,
            images=[], raw_summary=None, fetched_at=NOW)
        for label in ("a", "b") for index in range(3)
    ]

    allocated, filtered, quota_skipped = R._allocate(items, source_plans, plans)

    assert filtered == 0
    assert quota_skipped == 4
    assert len(allocated) == 2
    assert all(plan["kind"] == "explore" for _item, plan in allocated)


def test_run_without_strengthen_topics_records_skip_reason(tmp_path, monkeypatch):
    _config, store = make_store(tmp_path)
    feeds_path = write_feeds(tmp_path, [])
    install_scoring(monkeypatch, [score_item(status="explore", sample_count=1)])

    run = R.run_evolution(
        store, MockProvider([]), feeds_path=feeds_path,
        options=R.EvolutionRunOptions(mode="dry_run", account_id="wx-test"),
        keyword_fn=no_keywords, source_fn=no_candidates, now=NOW)

    assert run["status"] == "completed"
    assert run["stats"]["skip_reason"] == "没有达到加强门槛的主题"
    assert run["articles"] == []


def test_run_snapshots_are_independent_of_later_configuration(tmp_path, monkeypatch):
    _config, store = make_store(tmp_path)
    item = source()
    feeds_path = write_feeds(tmp_path, [item])
    install_scoring(monkeypatch, [score_item()])
    run = R.run_evolution(
        store, MockProvider([]), feeds_path=feeds_path,
        options=R.EvolutionRunOptions(mode="dry_run", account_id="wx-test"),
        keyword_fn=no_keywords, source_fn=no_candidates,
        fetch_text={item.url: feed_xml(item.name)}.__getitem__, now=NOW)
    snapshot = json.dumps(run["sources"], ensure_ascii=False, sort_keys=True)

    write_feeds(tmp_path, [])
    store.set_setting("rewrite_style", "changed")
    assert json.dumps(
        store.get_evolution_run(run["id"])["sources"],
        ensure_ascii=False, sort_keys=True) == snapshot
