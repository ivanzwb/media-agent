import time
from datetime import date, datetime, timezone

from fastapi.testclient import TestClient

from app.config import Config
from app.db import connect, init_db
from app.evolution import analytics as A
from app.evolution.identity import published_text_hash
from app.evolution.models import PublishedContent
from app.evolution.publications import save_wechat_publication
from app.models import Article, Draft
from app.store import Store
from app.web.server import create_app
from app.wechat.publish import WeChatPublishError


def make_store(tmp_path):
    config = Config(
        data_dir=tmp_path,
        llm_provider="mock",
        image_provider="mock",
        wechat_appid="wx-test",
    )
    config.ensure_dirs()
    conn = connect(config.db_path)
    init_db(conn)
    return config, Store(conn, config)


def seed(store):
    article = store.save_article(Article(
        title="来源文章", content_md="# 来源正文", url="https://example.com/source",
        source_name="来源", source_type="rss",
        published_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        images=[], raw_summary=None,
        fetched_at=datetime(2026, 11, 1, tzinfo=timezone.utc), topic="AI"))
    draft = store.save_draft(Draft(
        article_id=article.id, title_candidates=["原标题"],
        body_md="## 钩子\n正文内容", topic="AI", source_url=article.url,
        source_name=article.source_name, flagged_claims=[]))
    return article, draft


def make_client(tmp_path, pro=True):
    config, store = make_store(tmp_path)
    feeds = tmp_path / "feeds.yaml"
    feeds.write_text("topics:\n  - name: AI\n    keywords: [AI]\nsources: []\n",
                     encoding="utf-8")
    app = create_app(config, feeds_path=feeds)
    app.state.license._dev = pro
    return TestClient(app), store, config, feeds


def wait_for_status(client, draft_id):
    status = {}
    for _ in range(200):
        status = client.get(
            f"/api/draft/{draft_id}/publish/wechat/status").json()
        if status["done"]:
            return status
        time.sleep(0.01)
    raise AssertionError(status)


def csv_bytes(rows):
    header = "统计日期,发布时间,msgid,文章标题,文章链接,阅读人数,评论数\n"
    return (header + "\n".join(rows) + "\n").encode("utf-8-sig")


def test_publication_schema_migrates_existing_table(tmp_path):
    conn = connect(tmp_path / "old.db")
    conn.execute("""CREATE TABLE published_contents (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        account_id TEXT NOT NULL,
        msgid TEXT,
        msg_data_id TEXT,
        article_index INTEGER,
        article_id TEXT,
        content_url TEXT,
        title TEXT NOT NULL,
        ref_date TEXT,
        linked_draft_id INTEGER,
        published_title_hash TEXT,
        published_body_hash TEXT,
        source TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(account_id, msgid),
        UNIQUE(account_id, content_url)
    )""")
    init_db(conn)
    columns = {row["name"] for row in conn.execute(
        "PRAGMA table_info(published_contents)")}
    assert {
        "draft_media_id", "publish_id", "publish_status", "publish_error",
        "published_at", "publish_finished_at", "publish_detail_json",
    } <= columns


def test_publish_identifiers_and_hashes_survive_restart(tmp_path, monkeypatch):
    client, store, config, feeds = make_client(tmp_path)
    _, draft = seed(store)
    store.set_setting("wechat_appid", "wx-test")
    store.set_setting("wechat_appsecret", "secret")
    monkeypatch.setattr("app.web.server.localize_article",
                        lambda article, run_config, **kwargs: None)

    class FakeClient:
        pass

    monkeypatch.setattr("app.wechat.get_wechat_client", lambda cfg: FakeClient())

    def fake_publish(cli, cfg, meta, mode="draft", **kwargs):
        if mode == "draft":
            return {"ok": True, "draft_media_id": "DRAFT1",
                    "title": "原标题", "mode": mode}
        return {"ok": True, "draft_media_id": "DRAFT2", "publish_id": "PUB1",
                "title": "原标题", "mode": mode}

    monkeypatch.setattr("app.wechat.publish.publish_article", fake_publish)
    response = client.post(
        f"/drafts/{draft.id}/publish/wechat",
        data={"mode": "draft", "kind": "article"})
    assert response.status_code == 202
    draft_status = wait_for_status(client, draft.id)
    assert draft_status["result"]["draft_media_id"] == "DRAFT1"

    detail = {
        "publish_status": 0,
        "article_id": "ARTICLE1",
        "article_url": "https://mp.weixin.qq.com/s/published?scene=1#footer",
    }
    monkeypatch.setattr("app.wechat.publish.wait_for_publish",
                        lambda cli, publish_id, **kwargs: detail)
    response = client.post(
        f"/drafts/{draft.id}/publish/wechat",
        data={"mode": "publish", "kind": "article"})
    assert response.status_code == 202
    published = wait_for_status(client, draft.id)
    assert published["ok"] is True
    assert published["publish_status"] == "published"
    assert published["result"]["draft_media_id"] == "DRAFT2"
    assert published["result"]["publish_id"] == "PUB1"
    assert published["result"]["article_id"] == "ARTICLE1"
    assert published["result"]["article_url"] == "https://mp.weixin.qq.com/s/published"

    row = store.get_latest_wechat_publication(draft.id)
    title_hash = row["published_title_hash"]
    body_hash = row["published_body_hash"]
    assert title_hash == published_text_hash("原标题")
    assert body_hash == published_text_hash("## 钩子\n正文内容")

    store.update_draft_body(
        draft.id, ["新标题"], "## 新钩子\n新正文", title_cn="新标题")
    restarted_app = create_app(config, feeds_path=feeds)
    restarted_app.state.license._dev = True
    restarted = TestClient(restarted_app)
    restored = restarted.get(
        f"/api/draft/{draft.id}/publish/wechat/status").json()
    assert restored["ok"] is True
    assert restored["result"]["publish_id"] == "PUB1"
    assert restored["result"]["article_id"] == "ARTICLE1"
    assert restored["result"]["draft_media_id"] == "DRAFT2"
    persisted = store.get_latest_wechat_publication(draft.id)
    assert persisted["title"] == "原标题"
    assert persisted["published_title_hash"] == title_hash
    assert persisted["published_body_hash"] == body_hash


def test_terminal_publish_failure_survives_restart(tmp_path, monkeypatch):
    client, store, config, feeds = make_client(tmp_path)
    _, draft = seed(store)
    store.set_setting("wechat_appid", "wx-test")
    store.set_setting("wechat_appsecret", "secret")
    monkeypatch.setattr("app.web.server.localize_article",
                        lambda article, run_config, **kwargs: None)

    class FakeClient:
        pass

    monkeypatch.setattr("app.wechat.get_wechat_client", lambda cfg: FakeClient())
    monkeypatch.setattr("app.wechat.publish.publish_article",
                        lambda cli, cfg, meta, mode="draft", **kwargs: {
                            "ok": True, "draft_media_id": "DRAFT1",
                            "publish_id": "PUB9", "title": "原标题", "mode": mode})
    failure_detail = {"publish_status": 4, "errmsg": "content rejected"}

    def fail_publish(cli, publish_id, **kwargs):
        raise WeChatPublishError("微信发布失败：content rejected", failure_detail)

    monkeypatch.setattr("app.wechat.publish.wait_for_publish", fail_publish)
    response = client.post(
        f"/drafts/{draft.id}/publish/wechat",
        data={"mode": "publish", "kind": "article"})
    assert response.status_code == 202
    failed = wait_for_status(client, draft.id)
    assert failed["ok"] is False
    assert failed["publish_status"] == "failed"
    assert "content rejected" in failed["error"]

    restarted_app = create_app(config, feeds_path=feeds)
    restarted_app.state.license._dev = True
    restored = TestClient(restarted_app).get(
        f"/api/draft/{draft.id}/publish/wechat/status").json()
    assert restored["done"] is True
    assert restored["ok"] is False
    assert restored["publish_status"] == "failed"
    assert restored["result"]["publish_id"] == "PUB9"


def test_multi_article_placeholder_promotion_and_msgid_matching(tmp_path):
    _config, store = make_store(tmp_path)
    _, draft = seed(store)
    result = {"ok": True, "draft_media_id": "DRAFT-MULTI",
              "publish_id": "PUB-MULTI", "title": "多图文"}
    placeholder = save_wechat_publication(
        store, account_id="wx-test", draft_id=draft.id, result=result,
        title="多图文", body_md="正文", status="publishing")[0]
    detail = {
        "publish_status": 0,
        "article_detail": [
            {"idx": 1, "title": "第一篇", "article_url":
             "https://mp.weixin.qq.com/s/multi-1?from=timeline"},
            {"idx": 2, "title": "第二篇", "article_url":
             "https://mp.weixin.qq.com/s/multi-2?from=timeline"},
        ],
    }
    content_ids = save_wechat_publication(
        store, account_id="wx-test", draft_id=draft.id, result=result,
        title="多图文", body_md="正文", status="published", detail=detail,
        placeholder_id=placeholder)
    assert len(content_ids) == 2
    assert content_ids[0] == placeholder
    rows = store.list_published_contents("wx-test")
    assert len(rows) == 2
    assert sorted(row["article_index"] for row in rows) == [1, 2]

    payload = {"list": [
        {
            "msgid": f"batch-multi_{index}",
            "msg_data_id": "batch-multi",
            "article_index": index,
            "title": title,
            "content_url": url,
            "ref_date": "2026-11-01",
            "detail_list": [{
                "stat_date": "2026-11-02", "read_user": 100 + index,
                "comment_count": index,
            }],
        }
        for index, title, url in (
            (1, "第一篇", "https://mp.weixin.qq.com/s/multi-1"),
            (2, "第二篇", "https://mp.weixin.qq.com/s/multi-2"),
        )
    ]}

    class FakeClient:
        def get_article_total_detail(self, stat_date):
            return payload

    synced = A.sync_wechat_metrics(
        store, FakeClient(), "wx-test", date(2026, 11, 2))
    assert synced["inserted"] == 2
    rows = store.list_published_contents("wx-test")
    assert len(rows) == 2
    by_index = {row["article_index"]: row for row in rows}
    assert by_index[1]["msgid"] == "batch-multi_1"
    assert by_index[2]["msgid"] == "batch-multi_2"
    assert by_index[1]["publish_id"] == "PUB-MULTI"
    assert by_index[2]["publish_id"] == "PUB-MULTI"


def test_same_permanent_url_updates_existing_publication(tmp_path):
    _config, store = make_store(tmp_path)
    _, draft = seed(store)
    content_id, _ = store.upsert_published_content(PublishedContent(
        account_id="wx-test", title="原标题", ref_date=date(2026, 11, 1),
        content_url="https://mp.weixin.qq.com/s/published?scene=1",
        linked_draft_id=draft.id, source="system",
        published_title_hash=published_text_hash("原标题"),
        published_body_hash=published_text_hash("正文"),
        draft_media_id="DRAFT1", publish_id="PUB1",
        publish_status="published"))
    raw = csv_bytes([
        "2026-11-02,2026-11-01,batch_1,原标题,"
        "https://mp.weixin.qq.com/s/published?from=timeline#footer,100,3",
    ])
    A.import_metrics_file(store, "metrics.csv", raw, "wx-test")
    rows = store.list_published_contents("wx-test")
    assert len(rows) == 1
    assert rows[0]["id"] == content_id
    assert rows[0]["msgid"] == "batch_1"
    assert rows[0]["linked_draft_id"] == draft.id
    assert rows[0]["published_title_hash"] == published_text_hash("原标题")
    assert rows[0]["publish_status"] == "published"


def test_same_title_different_urls_only_create_candidates(tmp_path):
    client, store, _config, _feeds = make_client(tmp_path)
    _, draft = seed(store)
    raw = csv_bytes([
        "2026-11-02,2026-11-01,msg-a_1,原标题,"
        "https://mp.weixin.qq.com/s/a,100,3",
        "2026-11-02,2026-11-01,msg-b_1,原标题,"
        "https://mp.weixin.qq.com/s/b,200,4",
    ])
    A.import_metrics_file(store, "metrics.csv", raw, "wx-test")
    rows = store.list_published_contents("wx-test")
    assert len(rows) == 2
    assert all(row["linked_draft_id"] is None for row in rows)
    for row in rows:
        candidates = store.list_published_content_candidates(row["id"])
        assert [candidate["draft_id"] for candidate in candidates] == [draft.id]
        assert candidates[0]["reason"] == "title_exact"

    response = client.get("/api/evolution/published-contents/unmatched")
    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 2
    assert all(item["candidates"][0]["draft_id"] == draft.id for item in items)

    free_client, _store, _config, _feeds = make_client(tmp_path / "free", pro=False)
    denied = free_client.get("/api/evolution/published-contents/unmatched")
    assert denied.status_code == 403
    assert denied.json()["upgrade"] is True


def test_pending_publication_blocks_duplicate_submit(tmp_path, monkeypatch):
    client, store, _config, _feeds = make_client(tmp_path)
    _, draft = seed(store)
    store.set_setting("wechat_appid", "wx-test")
    store.set_setting("wechat_appsecret", "secret")
    save_wechat_publication(
        store, account_id="wx-test", draft_id=draft.id,
        result={"draft_media_id": "DRAFT1", "publish_id": "PUB1",
                "title": "原标题"},
        title="原标题", body_md="正文", status="publishing")

    class FakeClient:
        pass

    monkeypatch.setattr("app.wechat.get_wechat_client", lambda cfg: FakeClient())
    response = client.post(
        f"/drafts/{draft.id}/publish/wechat",
        data={"mode": "publish", "kind": "article"})
    assert response.status_code == 409
    assert response.json()["publish_id"] == "PUB1"
