from __future__ import annotations

import time
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.config import Config
from app.db import connect, get_op, init_db, start_op
from app.models import Article, Draft
from app.pipeline.search_create import SearchCreateCancelled
from app.store import Store
from app.web.server import create_app


def make_client(tmp_path, *, pro: bool) -> TestClient:
    config = Config(data_dir=tmp_path, llm_provider="mock")
    config.ensure_dirs()
    feeds = tmp_path / "feeds.yaml"
    feeds.write_text("topics: []\nsources: []\n", encoding="utf-8")
    app = create_app(config, feeds_path=feeds)
    app.state.license._dev = pro
    return TestClient(app)


def wait_terminal(client: TestClient, timeout: float = 2.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = client.get("/api/search-create/status").json()
        if not state["running"]:
            return state
        time.sleep(0.01)
    raise AssertionError("search-create did not reach a terminal state")


def valid_payload() -> dict:
    return {
        "topic": "AI agents",
        "lang": "bilingual",
        "depth": "beginner",
        "time_range_days": 30,
        "ref_count": 5,
        "style_id": "deep-tech",
        "engines": ["duckduckgo", "google"],
    }


def test_search_create_requires_pro(tmp_path):
    client = make_client(tmp_path, pro=False)
    response = client.post("/api/search-create", json=valid_payload())
    assert response.status_code == 403
    assert response.json()["upgrade"] is True


def test_search_create_validates_request(tmp_path):
    client = make_client(tmp_path, pro=True)
    response = client.post(
        "/api/search-create",
        json={**valid_payload(), "ref_count": 7})
    assert response.status_code == 400
    bad_engine = client.post(
        "/api/search-create",
        json={**valid_payload(), "engines": ["yandex"]})
    assert bad_engine.status_code == 400
    bad_depth = client.post(
        "/api/search-create",
        json={**valid_payload(), "depth": "expert"})
    assert bad_depth.status_code == 400


def test_search_create_start_and_status(tmp_path, monkeypatch):
    captured = {}

    def fake_run(store, provider, options, **kwargs):
        captured["options"] = options
        captured["kwargs"] = kwargs
        kwargs["progress"]({
            "stage": "synthesize", "detail": "正在综合",
            "current": 1, "total": 1, "stats": {"kept": 3},
        })
        return {"draft_id": 42, "stats": {"draft_id": 42, "kept": 3}}

    monkeypatch.setattr("app.web.server.run_search_create", fake_run)
    client = make_client(tmp_path, pro=True)
    response = client.post("/api/search-create", json=valid_payload())
    assert response.status_code == 200
    state = wait_terminal(client)
    assert state["status"] == "done"
    assert state["draft_id"] == 42
    assert state["stats"]["kept"] == 3
    assert state["request"]["lang"] == "bilingual"
    assert state["request"]["engines"] == ["duckduckgo", "google"]
    assert captured["options"].style_id == "deep-tech"
    assert captured["options"].time_range_days == 30
    assert captured["options"].depth == "beginner"
    assert state["request"]["depth"] == "beginner"
    assert captured["kwargs"]["seo_tags_enabled"] is True
    assert captured["kwargs"]["promotion_footer"] == ""
    assert "最佳" in captured["kwargs"]["sensitive_words"]


def test_search_create_single_flight_and_cancel(tmp_path, monkeypatch):
    def fake_run(store, provider, options, **kwargs):
        while not kwargs["should_stop"]():
            time.sleep(0.01)
        raise SearchCreateCancelled()

    monkeypatch.setattr("app.web.server.run_search_create", fake_run)
    client = make_client(tmp_path, pro=True)
    assert client.post(
        "/api/search-create", json=valid_payload()).status_code == 200
    assert client.post(
        "/api/search-create", json=valid_payload()).status_code == 409
    blocked_run = client.post("/run")
    assert blocked_run.status_code == 200
    assert blocked_run.json()["started"] is False
    assert client.post("/api/search-create/cancel").status_code == 200
    state = wait_terminal(client)
    assert state["status"] == "cancelled"
    assert state["error"] is None
    assert client.post("/run").json()["started"] is True


def test_cancel_after_restart_clears_stale_db_op(tmp_path):
    """A search-create run interrupted by a server restart leaves a stale
    'running' op in the DB. The status endpoint rebuilds from it, so cancel
    must clear it instead of refusing with 409."""
    client = make_client(tmp_path, pro=True)
    config = Config(data_dir=tmp_path)
    conn = connect(config.db_path)
    init_db(conn)
    op_id = start_op(conn, "search_create", 0)
    conn.close()

    # A fresh app over the same data directory stands in for a restart.
    restarted = make_client(tmp_path, pro=True)
    state = restarted.get("/api/search-create/status").json()
    assert state["running"] is True
    assert state["status"] == "running"

    response = restarted.post("/api/search-create/cancel")
    assert response.status_code == 200
    assert response.json()["cancel_requested"] is True

    conn = connect(config.db_path)
    try:
        op = get_op(conn, op_id)
    finally:
        conn.close()
    assert op is not None
    assert op["status"] == "cancelled"

    state = restarted.get("/api/search-create/status").json()
    assert state["running"] is False
    assert state["status"] == "cancelled"


def test_draft_api_returns_search_source_metadata(tmp_path, monkeypatch):
    monkeypatch.setattr("app.store._web_image_for_title", lambda *args: None)
    client = make_client(tmp_path, pro=True)
    config = Config(data_dir=tmp_path)
    conn = connect(config.db_path)
    init_db(conn)
    store = Store(conn, config)
    source = store.save_article(Article(
        title="Source", content_md="facts", url="https://source.test/a",
        source_name="Source", source_type="scrape",
        published_at=datetime.now(timezone.utc), images=[],
        raw_summary=None, fetched_at=datetime.now(timezone.utc), topic="AI"))
    draft = store.save_draft(Draft(
        article_id=source.id, title_candidates=["Search draft"],
        body_md="## body", topic="AI", source_url=source.url,
        source_name=source.source_name, origin="search_create",
        sources=[{"article_id": source.id, "title": source.title,
                  "url": source.url, "rank": 1, "role": "primary"}],
        citations=[{"claim": "facts", "source_indexes": [1]}],
        search_meta={"queries": ["AI"]},
    ))
    response = client.get(f"/api/draft/{draft.id}")
    assert response.status_code == 200
    data = response.json()
    assert data["origin"] == "search_create"
    assert data["sources"][0]["url"] == source.url
    assert data["citations"][0]["source_indexes"] == [1]
    assert data["search_meta"]["queries"] == ["AI"]
