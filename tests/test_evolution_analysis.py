import json
import sqlite3
from datetime import date, datetime, timezone

import frontmatter
import pytest

from app.config import Config
from app.db import connect, init_db
from app.evolution import analysis as A
from app.evolution.models import PublishedContent
from app.feeds import FeedsConfig, Topic
from app.llm.providers.mock import MockProvider
from app.models import Article, Draft
from app.store import Store


def make_store(tmp_path):
    config = Config(data_dir=tmp_path, llm_provider="mock", image_provider="mock")
    config.ensure_dirs()
    conn = connect(config.db_path)
    init_db(conn)
    return config, Store(conn, config)


FEEDS = FeedsConfig(
    topics=[Topic("AI", ["人工智能"]), Topic("健康"), Topic("商业")],
    sources=[],
)


def article(index=1, **kwargs):
    values = dict(
        account_id="wx-test", msgid=f"msg-{index}", title=f"文章 {index}",
        content_url=f"https://mp.weixin.qq.com/s/{index}",
        ref_date=date(2026, 11, 1), source="import",
        imported_body_md="这是用于测试内容分析的一段正文。它描述了实际做法，也说明了适用边界。",
    )
    values.update(kwargs)
    return PublishedContent(**values)


def payload(topic="AI Agent", main_topic="AI"):
    return {
        "main_topic": main_topic,
        "topic": topic,
        "direction": "解释技术落地路径",
        "content_format": "实操指南",
        "audience": "产品从业者",
        "writing_features": {
            "tone": "克制、直接",
            "opening": "从具体问题切入",
            "structure": "问题、方案、边界",
            "sentence_structure": "短句与长句交替",
            "evidence": "案例对照",
            "title_pattern": "对象加收益",
            "ending": "给出行动建议",
        },
        "risk_flags": ["factual_claim"],
    }


class FixtureProvider:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = 0

    def chat(self, messages, **opts):
        self.calls += 1
        if self.responses:
            value = self.responses.pop(0)
            return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        prompt = messages[-1].content
        title, _, body = prompt.partition("正文：")
        selected = "AI Agent"
        for name in ("健康管理", "商业分析", "AI Agent", "智能体", "Agent 应用"):
            if name in title or name in body:
                selected = name
                break
        value = payload(selected)
        if "写法甲" in body:
            value["writing_features"].update({"tone": "冷静、克制", "opening": "先给结论"})
        elif "写法乙" in body:
            value["writing_features"].update({"tone": "轻快、对话感", "opening": "从场景提问"})
        else:
            value["writing_features"].update({"tone": "严肃、论证感", "opening": "从反例切入"})
        return json.dumps(value, ensure_ascii=False)


def test_schema_and_legacy_publication_migration(tmp_path):
    config, store = make_store(tmp_path)
    tables = {row["name"] for row in store.conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"content_analyses", "content_topics", "content_topic_aliases",
            "content_topic_candidates"} <= tables
    columns = {row["name"] for row in store.conn.execute(
        "PRAGMA table_info(published_contents)")}
    assert "imported_body_md" in columns


def test_existing_database_gains_analysis_tables_and_imported_body(tmp_path):
    path = tmp_path / "legacy.db"
    conn = connect(path)
    conn.execute("""CREATE TABLE published_contents (
        id INTEGER PRIMARY KEY, account_id TEXT NOT NULL, msgid TEXT,
        msg_data_id TEXT, article_index INTEGER, article_id TEXT,
        content_url TEXT, title TEXT NOT NULL, ref_date TEXT,
        linked_draft_id INTEGER, published_title_hash TEXT,
        published_body_hash TEXT, source TEXT NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        UNIQUE(account_id, msgid), UNIQUE(account_id, content_url))""")
    conn.commit()
    init_db(conn)
    store = Store(conn, Config(data_dir=tmp_path))
    content_id, _ = store.upsert_published_content(article())
    assert store.get_published_content(content_id)["imported_body_md"]
    assert store.get_current_content_analysis(content_id) is None


def test_ten_fixture_articles_are_reproducible_and_cached(tmp_path):
    _config, store = make_store(tmp_path)
    ids = []
    names = ("智能体", "Agent 应用", "AI Agent", "健康管理", "商业分析",
             "智能体", "AI Agent", "健康管理", "商业分析", "Agent 应用")
    for index, name in enumerate(names):
        style = ("写法甲", "写法乙", "写法丙")[index % 3]
        body = (f"{name}的第 {index + 1} 篇测试正文，采用{style}。"
                "它说明实际做法、适用条件和阅读边界，用来验证结构化分析。")
        content_id, _ = store.upsert_published_content(article(
            index, title=name, imported_body_md=body))
        ids.append(content_id)
    def no_fetch(url, title, **kwargs):
        return None

    provider = FixtureProvider()
    first = A.analyze_published_contents(
        store, provider, content_ids=ids, feeds_config=FEEDS, model_name="fixture",
        fetcher=no_fetch)
    second = A.analyze_published_contents(
        store, provider, content_ids=ids, feeds_config=FEEDS, model_name="fixture",
        fetcher=no_fetch)

    assert first["analyzed"] == 10
    assert first["failed"] == 0
    assert second["cached"] == 10
    assert provider.calls == 10
    hashes = set()
    styles = set()
    for content_id in ids:
        row = store.get_current_content_analysis(content_id)
        assert row is not None
        data = store.content_analysis_dict(row)
        hashes.add(data["body_hash"])
        styles.add(data["writing_features"]["tone"])
        assert set(data["writing_features"]) == set(A.WRITING_FIELDS)
        assert data["analysis_version"] == A.ANALYSIS_VERSION
        content = store.get_published_content(content_id)
        assert data["body_hash"] == A.published_text_hash(
            A.normalize_body(content["imported_body_md"]))
    assert len(hashes) == 10
    assert len(styles) == 3
    agent_ids = {store.resolve_content_topic(name)["topic_id"]
                 for name in ("AI Agent", "智能体", "Agent 应用")}
    assert len(agent_ids) == 1


def test_topic_aliases_and_parent_survive_catalog_resync(tmp_path):
    _config, store = make_store(tmp_path)
    feeds = FeedsConfig(topics=[Topic("AI", ["人工智能", "AI Agent"])], sources=[])
    A.sync_topic_catalog(store, feeds)
    A.sync_topic_catalog(store)
    assert store.resolve_content_topic("AI Agent")["topic_id"] == "subtopic-ai-agent"
    assert store.resolve_content_topic("ＡＩ　Ａｇｅｎｔ")["topic_id"] == "subtopic-ai-agent"
    assert store.resolve_content_topic("智能体")["topic_id"] == "subtopic-ai-agent"
    assert store.resolve_content_topic("人工智能")["level"] == "main"
    assert store.get_content_topic("subtopic-ai-agent")["parent_topic_id"] == \
        store.resolve_content_topic("AI")["topic_id"]


def test_candidate_topic_ids_do_not_collide_after_slug_cleanup(tmp_path):
    _config, store = make_store(tmp_path)
    first = store.upsert_content_topic_candidate("C++")
    second = store.upsert_content_topic_candidate("C#")
    first_id = store.resolve_content_topic_candidate(first, approve=True)
    second_id = store.resolve_content_topic_candidate(second, approve=True)
    assert first_id != second_id
    assert store.get_content_topic(first_id)["name"] == "C++"
    assert store.get_content_topic(second_id)["name"] == "C#"


def test_unknown_topic_waits_for_approval(tmp_path):
    _config, store = make_store(tmp_path)
    content_id, _ = store.upsert_published_content(article(title="新材料"))
    provider = FixtureProvider([payload("固态电池", "AI")])
    result = A.analyze_published_contents(
        store, provider, content_ids=[content_id], feeds_config=FEEDS,
        fetcher=lambda *args, **kwargs: None, model_name="fixture")
    assert result["analyzed"] == 1
    row = store.get_current_content_analysis(content_id)
    assert row["topic_id"] is None
    assert row["candidate_key"]
    candidates = store.list_content_topic_candidates()
    assert [item["name"] for item in candidates] == ["固态电池"]
    assert store.get_content_topic(row["candidate_key"]) is None

    topic_id = store.resolve_content_topic_candidate(row["candidate_key"], approve=True)
    updated = store.get_current_content_analysis(content_id)
    assert updated["topic_id"] == topic_id
    assert updated["candidate_key"] is None
    assert store.resolve_content_topic("固态电池")["topic_id"] == topic_id
    assert store.get_content_topic(topic_id)["parent_topic_id"] == \
        store.resolve_content_topic("AI")["topic_id"]


def test_invalid_json_preserves_existing_valid_analysis(tmp_path):
    _config, store = make_store(tmp_path)
    content_id, _ = store.upsert_published_content(article())
    A.analyze_published_contents(
        store, FixtureProvider(), content_ids=[content_id], feeds_config=FEEDS,
        fetcher=lambda *args, **kwargs: None, model_name="fixture")
    before = dict(store.get_current_content_analysis(content_id))
    result = A.analyze_published_contents(
        store, FixtureProvider(["not json"]), content_ids=[content_id],
        feeds_config=FEEDS, fetcher=lambda *args, **kwargs: None,
        model_name="fixture", force=False)
    assert result["failed"] == 0
    assert dict(store.get_current_content_analysis(content_id)) == before

    with pytest.raises(ValueError, match="JSON"):
        A.analyze_published_content(
            store, content_id, FixtureProvider(["not json"]), force=True)
    assert dict(store.get_current_content_analysis(content_id)) == before


@pytest.mark.parametrize("change", [
    {"tone": "阅读量达到 12345"},
    {"tone": "本文作者亲自实践"},
    {"tone": "这是用于测试内容分析的一段正文"},
])
def test_style_output_rejects_data_identity_and_source_copy(tmp_path, change):
    _config, store = make_store(tmp_path)
    content_id, _ = store.upsert_published_content(article())
    value = payload()
    value["writing_features"].update(change)
    result = A.analyze_published_contents(
        store, FixtureProvider([value]), content_ids=[content_id],
        feeds_config=FEEDS, fetcher=lambda *args, **kwargs: None,
        model_name="fixture")
    assert result["failed"] == 1
    assert store.get_current_content_analysis(content_id) is None


def test_input_priority_draft_then_url_then_import(tmp_path):
    config, store = make_store(tmp_path)
    content_id, _ = store.upsert_published_content(article())
    calls = []

    def fetcher(url, title, **kwargs):
        calls.append(url)
        return type("Page", (), {"content_md": "从永久链接抓到的正文内容，长度足够完成测试。"})()

    result = A.analyze_published_content(
        store, content_id, FixtureProvider(), feeds_config=FEEDS,
        fetcher=fetcher, model_name="fixture")
    assert result["analysis"]["input_source"] == "url"
    assert calls == ["https://mp.weixin.qq.com/s/1"]

    source = store.save_article(Article(
        title="原稿", content_md="正文", url="https://example.com/source",
        source_name="测试", source_type="rss", published_at=None, images=[],
        raw_summary=None, fetched_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        topic="AI"))
    draft = store.save_draft(Draft(
        article_id=source.id, title_candidates=["关联草稿"], body_md="占位",
        topic="AI", source_url="https://example.com/source", source_name="测试"))
    path = config.data_dir / "drafts" / "linked.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(frontmatter.dumps(frontmatter.Post(
        "关联草稿正文优先用于分析，内容长度也足够进行测试。",
        title_candidates=["关联草稿"])), encoding="utf-8")
    store.conn.execute("UPDATE drafts SET draft_path=? WHERE id=?",
                       ("drafts/linked.md", draft.id))
    store.upsert_published_content(article(linked_draft_id=draft.id))
    store.conn.commit()
    result = A.analyze_published_content(
        store, content_id, FixtureProvider(), feeds_config=FEEDS,
        fetcher=fetcher, model_name="fixture", force=True)
    assert result["analysis"]["input_source"] == "draft"
    assert len(calls) == 1


def test_failed_url_falls_back_to_import_and_isolated_failure(tmp_path):
    _config, store = make_store(tmp_path)
    first, _ = store.upsert_published_content(article(1))
    second, _ = store.upsert_published_content(
        article(2, imported_body_md=None))

    def failed(url, title, **kwargs):
        raise RuntimeError("network down")

    result = A.analyze_published_contents(
        store, FixtureProvider(), content_ids=[first, second], feeds_config=FEEDS,
        fetcher=failed, model_name="fixture")
    assert result["analyzed"] == 1
    assert result["failed"] == 1
    assert result["results"][0]["analysis"]["input_source"] == "import"
    assert "network down" in result["results"][1]["error"]


def test_single_analysis_syncs_supplied_catalog(tmp_path):
    _config, store = make_store(tmp_path)
    content_id, _ = store.upsert_published_content(article())
    feeds = FeedsConfig(topics=[Topic("自定义主题")], sources=[])
    result = A.analyze_published_content(
        store, content_id, FixtureProvider([payload("自定义主题", "自定义主题")]),
        feeds_config=feeds, fetcher=lambda *args, **kwargs: None,
        model_name="fixture")
    assert result["analysis"]["topic_id"] == store.resolve_content_topic(
        "自定义主题")["topic_id"]
    assert store.list_content_topic_candidates() == []


def test_public_fetch_rejects_private_dns_and_checks_redirects(tmp_path, monkeypatch):
    monkeypatch.setattr(
        A.socket, "getaddrinfo",
        lambda *args, **kwargs: [(2, 1, 6, "", ("127.0.0.1", 443))])
    with pytest.raises(ValueError, match="内网"):
        A._fetch_public_article("https://public.example/article", "文章")

    checked = []
    monkeypatch.setattr(A, "_validate_resolved_url", lambda url: checked.append(url) or url)
    monkeypatch.setattr(A, "extract_from_html", lambda *args, **kwargs: {
        "content_md": "重定向后的正文内容足够长，可以用于测试安全抓取。"})

    class Response:
        def __init__(self, status, location="", text=""):
            self.status_code = status
            self.headers = {"location": location} if location else {}
            self.text = text

        def raise_for_status(self):
            return None

    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, follow_redirects):
            assert follow_redirects is False
            if url.endswith("/start"):
                return Response(302, "/final")
            return Response(200, text="<html><body>正文</body></html>")

    monkeypatch.setattr(A.httpx, "Client", Client)
    result = A._fetch_public_article("https://public.example/start", "文章")
    assert result.content_md
    assert checked == ["https://public.example/start", "https://public.example/final"]


def test_failed_analysis_save_rolls_back_new_candidate(tmp_path, monkeypatch):
    config, store = make_store(tmp_path)
    content_id, _ = store.upsert_published_content(article(title="新主题"))
    original = store.save_content_analysis

    def fail_save(analysis):
        analysis.published_content_id = -1
        return original(analysis)

    monkeypatch.setattr(store, "save_content_analysis", fail_save)
    with pytest.raises(sqlite3.IntegrityError):
        A.analyze_published_content(
            store, content_id, FixtureProvider([payload("待确认新主题", "")]),
            feeds_config=FEEDS, fetcher=lambda *args, **kwargs: None,
            model_name="fixture")
    conn = connect(config.db_path)
    assert conn.execute("SELECT COUNT(*) FROM content_topic_candidates").fetchone()[0] == 0


def test_mock_provider_is_not_a_real_profile(tmp_path):
    _config, store = make_store(tmp_path)
    content_id, _ = store.upsert_published_content(article())
    with pytest.raises(ValueError, match="模拟模型"):
        A.analyze_published_content(store, content_id, MockProvider())
