from __future__ import annotations

import json
import time
from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.config import Config
from app.db import connect, init_db
from app.evolution.models import TopicStyleProfile
from app.evolution.settings import EvolutionSettings, save
from app.models import Article
from app.store import Store
from app.web.server import create_app


def make_app(tmp_path, *, pro=True):
    config = Config(
        data_dir=tmp_path, llm_provider="mock", image_provider="mock",
        wechat_appid="wx-test",
    )
    config.ensure_dirs()
    feeds = tmp_path / "feeds.yaml"
    feeds.write_text("topics: []\nsources: []\n", encoding="utf-8")
    app = create_app(config, feeds_path=feeds)
    app.state.license._dev = pro
    return app, config, feeds


def open_store(config):
    conn = connect(config.db_path)
    init_db(conn)
    return Store(conn, config)


def wait_task(client, task_id, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        response = client.get(f"/api/evolution/tasks/{task_id}")
        assert response.status_code == 200
        task = response.json()["task"]
        if task["status"] not in {"pending", "running"}:
            return task
        time.sleep(0.01)
    raise AssertionError("evolution task did not finish")


def test_evolution_settings_and_controls_require_pro(tmp_path):
    app, _config, _feeds = make_app(tmp_path, pro=False)
    with TestClient(app) as client:
        assert client.get("/api/evolution/status").status_code == 403
        assert client.get("/api/evolution/settings").status_code == 403
        assert client.put(
            "/api/evolution/settings", json={"max_articles": 10},
        ).status_code == 403
        assert client.post("/api/evolution/dry-run").status_code == 403
        assert client.post("/api/evolution/run").status_code == 403
        assert client.get("/api/evolution/style-comparisons").status_code == 403
        assert client.get("/api/evolution/style-comparisons/1").status_code == 403


def test_settings_persist_and_reject_frontend_bypass(tmp_path):
    app, config, _feeds = make_app(tmp_path)
    payload = EvolutionSettings(
        enabled=False, account_id="wx-test", max_articles=10,
        max_sources=5, max_per_source=3,
        stat_window_days=30, lookback_days=7, fallback_days=30,
    ).as_dict()
    with TestClient(app) as client:
        saved = client.put("/api/evolution/settings", json=payload)
        assert saved.status_code == 200
        assert saved.json()["settings"]["max_articles"] == 10
        assert client.get("/api/evolution/settings").json()["settings"] == payload

        rejected = client.put(
            "/api/evolution/settings", json={**payload, "max_articles": 11})
        assert rejected.status_code == 400
        assert "max_articles" in rejected.json()["error"]
        assert client.get("/api/evolution/settings").json()["settings"] == payload

    store = open_store(config)
    try:
        assert store.get_setting("evolution_max_articles") == "10"
    finally:
        store.conn.close()


def test_dry_run_uses_shared_runner_and_is_queryable(tmp_path):
    app, config, _feeds = make_app(tmp_path)
    with TestClient(app) as client:
        response = client.post("/api/evolution/dry-run")
        assert response.status_code == 202
        task = wait_task(client, response.json()["task"]["id"])
        assert task["status"] == "completed"
        assert task["result"]["mode"] == "dry_run"
        assert task["result"]["run_id"] > 0

        detail = client.get(f"/api/evolution/runs/{task['result']['run_id']}")
        assert detail.status_code == 200
        assert detail.json()["run"]["mode"] == "dry_run"

        status = client.get("/api/evolution/status")
        assert status.status_code == 200
        body = status.json()
        assert body["latest_run"]["id"] == task["result"]["run_id"]
        assert body["metrics"]["account_id"] == "wx-test"
        assert body["scheduler"]["jobs"][0]["kind"] == "sync"

    store = open_store(config)
    try:
        assert store.count_drafts() == 0
        assert store.conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0] == 0
    finally:
        store.conn.close()


def test_style_comparison_status_list_and_detail(tmp_path):
    app, config, _feeds = make_app(tmp_path)
    store = open_store(config)
    try:
        store.register_content_topic("topic-ai", "AI")
        profile = TopicStyleProfile(
            id="style-shadow", topic_id="topic-ai", name="影子风格", version=1,
            status="shadow", sample_count=3, style={"instruction": "{content}"})
        store.save_topic_style_profile(profile)
        article = store.save_article(Article(
            title="候选文章", content_md="候选正文", url="https://example.com/a",
            source_name="来源", source_type="rss", published_at=None, images=[],
            raw_summary=None, fetched_at=datetime.now(timezone.utc)))
        run_id = store.create_evolution_run(mode="execute")
        comparison_id = store.create_style_comparison(
            evolution_run_id=run_id, article_id=article.id, topic_id="topic-ai",
            topic_score_id=None, baseline_style_profile_id=None,
            baseline_style={"id": "deep-tech"},
            shadow_style_profile_id=profile.id,
            shadow_style={"id": profile.id})
        store.update_style_comparison(
            comparison_id, status="completed", winner="shadow",
            baseline_quality_score=70, shadow_quality_score=78,
            baseline_output={"body_md": "当前风格正文"},
            shadow_output={"body_md": "影子风格正文"},
            finished_at=datetime.now(timezone.utc).isoformat())
    finally:
        store.conn.close()

    with TestClient(app) as client:
        status = client.get("/api/evolution/status").json()
        assert status["style_comparisons"] == {
            "total": 1, "completed": 1, "partial": 0, "failed": 0,
            "pending": 0, "shadow_wins": 1, "baseline_wins": 0, "ties": 0,
        }
        listing = client.get(
            "/api/evolution/style-comparisons",
            params={"evolution_run_id": run_id, "topic_id": "topic-ai",
                    "shadow_style_profile_id": profile.id, "status": "completed"})
        assert listing.status_code == 200
        assert listing.json()["summary"]["completed"] == 1
        assert len(listing.json()["items"]) == 1
        assert "baseline_output" not in listing.json()["items"][0]
        assert client.get("/api/evolution/style-comparisons").json()[
            "items"] == listing.json()["items"]
        assert client.get(
            "/api/evolution/style-comparisons",
            params={"status": "partial"}).json()["items"] == []
        assert client.get(
            "/api/evolution/style-comparisons",
            params={"status": "invalid"}).status_code == 400

        detail = client.get(f"/api/evolution/style-comparisons/{comparison_id}")
        assert detail.status_code == 200
        comparison = detail.json()["comparison"]
        assert comparison["baseline_output"]["body_md"] == "当前风格正文"
        assert comparison["shadow_output"]["body_md"] == "影子风格正文"
        assert comparison["winner"] == "shadow"
        assert client.get("/api/evolution/style-comparisons/999").status_code == 404


def test_execute_requires_analysis_and_uses_saved_limits(tmp_path, monkeypatch):
    app, config, _feeds = make_app(tmp_path)
    store = open_store(config)
    try:
        save(store, EvolutionSettings(max_articles=10))
        cycle = date.today().isoformat()
        for kind in ("sync", "analyze"):
            claimed, task, _ = store.claim_evolution_task(
                kind=kind, trigger="manual", cycle_key=cycle,
                lease_token=f"seed-{kind}")
            assert claimed
            assert store.finish_evolution_task(
                task["id"], lease_token=f"seed-{kind}", status="completed",
                result={"ok": True})
    finally:
        store.conn.close()

    captured = {}

    def fake_run(_store, _provider, *, feeds_path, options, **kwargs):
        captured["options"] = options
        return {
            "id": 123, "mode": options.mode, "status": "completed",
            "stats": {"drafted": 0}, "error": None,
        }

    monkeypatch.setattr("app.web.server.evolution_runner.run_evolution", fake_run)
    with TestClient(app) as client:
        blocked_cycle = "2000-01-01"
        blocked = client.post(
            "/api/evolution/tasks/evolve/run",
            json={"cycle_key": blocked_cycle, "request": {"mode": "execute"}},
        )
        assert blocked.status_code == 409

        response = client.post("/api/evolution/run")
        assert response.status_code == 202
        task = wait_task(client, response.json()["task"]["id"])
        assert task["status"] == "completed"
        assert captured["options"].mode == "execute"
        assert captured["options"].max_articles == 10


def test_stop_endpoint_marks_pending_run(tmp_path):
    app, config, _feeds = make_app(tmp_path)
    with TestClient(app) as client:
        store = open_store(config)
        try:
            run_id = store.create_evolution_run(mode="execute")
        finally:
            store.conn.close()
        response = client.post(f"/api/evolution/runs/{run_id}/stop")
        assert response.status_code == 200
        assert response.json()["cancel_requested"] is True
        assert client.post(f"/api/evolution/runs/{run_id}/stop").status_code == 409


def test_scheduler_has_three_ordered_jobs_when_enabled(tmp_path):
    app, _config, _feeds = make_app(tmp_path)
    store = open_store(_config)
    try:
        save(store, EvolutionSettings(enabled=True))
    finally:
        store.conn.close()
    with TestClient(app) as client:
        status = client.get("/api/evolution/status").json()
        scheduler = status["scheduler"]
        assert scheduler["enabled"] is True
        assert scheduler["running"] is True
        assert [job["kind"] for job in scheduler["jobs"]] == [
            "sync", "analyze", "evolve",
        ]
        assert all(job["next_run_at"] for job in scheduler["jobs"])


def test_restart_recovers_tasks_and_pending_runs(tmp_path):
    app, config, _feeds = make_app(tmp_path)
    store = open_store(config)
    try:
        claimed, task, _ = store.claim_evolution_task(
            kind="sync", trigger="scheduled", cycle_key="2026-11-27",
            lease_token="stale")
        assert claimed
        run_id = store.create_evolution_run(mode="execute")
    finally:
        store.conn.close()
    with TestClient(app) as client:
        task_response = client.get(f"/api/evolution/tasks/{task['id']}")
        assert task_response.json()["task"]["status"] == "interrupted"
        run_response = client.get(f"/api/evolution/runs/{run_id}")
        assert run_response.json()["run"]["status"] == "interrupted"


def test_manual_sync_ignores_automatic_sync_toggle(tmp_path, monkeypatch):
    app, _config, _feeds = make_app(tmp_path)
    store = open_store(_config)
    try:
        save(store, EvolutionSettings(metrics_enabled=False))
    finally:
        store.conn.close()

    class EmptyClient:
        def get_article_total_detail(self, _stat_date):
            return {"list": []}

    monkeypatch.setattr("app.wechat.get_wechat_client", lambda _config: EmptyClient())
    with TestClient(app) as client:
        response = client.post(
            "/api/evolution/sync-wechat",
            data={"stat_date": "2026-11-02", "account_id": "wx-manual"},
        )
        assert response.status_code == 200
        assert response.json()["status"] == "no_data"


def test_evolution_account_overrides_legacy_wechat_account(tmp_path):
    app, config, _feeds = make_app(tmp_path)
    store = open_store(config)
    try:
        save(store, EvolutionSettings(account_id="wx-evolution"))
    finally:
        store.conn.close()
    with TestClient(app) as client:
        metrics = client.get("/api/evolution/metrics/status").json()
        assert metrics["account_id"] == "wx-evolution"
        explicit = client.get(
            "/api/evolution/metrics/status", params={"account_id": "wx-explicit"}
        ).json()
        assert explicit["account_id"] == "wx-explicit"


def test_import_rejects_invalid_evolution_settings_without_partial_writes(tmp_path):
    app, config, feeds = make_app(tmp_path)
    store = open_store(config)
    try:
        save(store, EvolutionSettings(max_articles=10))
        store.set_setting("schedule_cron", "0 8 * * *")
    finally:
        store.conn.close()
    original_feeds = feeds.read_bytes()
    payload = {
        "feeds": {"topics": [{"name": "AI", "keywords": ["机器人"]}], "sources": []},
        "settings": {"evolution_max_articles": "11", "schedule_cron": "0 12 * * *"},
    }
    with TestClient(app) as client:
        response = client.post(
            "/import", files={"file": ("config.json", json.dumps(payload), "application/json")},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert "import_error=2" in response.headers["location"]
        assert feeds.read_bytes() == original_feeds

    store = open_store(config)
    try:
        assert store.get_setting("evolution_max_articles") == "10"
        assert store.get_setting("schedule_cron") == "0 8 * * *"
    finally:
        store.conn.close()


@pytest.mark.parametrize("invalid_settings", ["bad", [], "", 0, False])
def test_import_rejects_non_object_settings_without_partial_writes(
        tmp_path, invalid_settings):
    app, config, feeds = make_app(tmp_path)
    store = open_store(config)
    try:
        save(store, EvolutionSettings(max_articles=10))
    finally:
        store.conn.close()
    original_feeds = feeds.read_bytes()
    payload = {
        "feeds": {"topics": [{"name": "AI", "keywords": ["机器人"]}], "sources": []},
        "settings": invalid_settings,
    }
    with TestClient(app) as client:
        response = client.post(
            "/import",
            files={"file": ("config.json", json.dumps(payload), "application/json")},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert "import_error=2" in response.headers["location"]
        assert feeds.read_bytes() == original_feeds

    store = open_store(config)
    try:
        assert store.get_setting("evolution_max_articles") == "10"
    finally:
        store.conn.close()


def test_import_success_reloads_evolution_scheduler(tmp_path):
    app, config, _feeds = make_app(tmp_path)
    payload = {"feeds": {}, "settings": {"evolution_enabled": "1"}}
    with TestClient(app) as client:
        assert client.get("/api/evolution/status").json()["scheduler"]["running"] is False
        response = client.post(
            "/import", files={"file": ("config.json", json.dumps(payload), "application/json")},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert client.get("/api/evolution/status").json()["scheduler"]["running"] is True


def test_license_changes_reload_evolution_scheduler(tmp_path):
    app, _config, _feeds = make_app(tmp_path)
    store = open_store(_config)
    try:
        save(store, EvolutionSettings(enabled=True))
    finally:
        store.conn.close()
    with TestClient(app) as client:
        assert client.get("/api/evolution/status").json()["scheduler"]["running"] is True
        original = app.state.license.deactivate

        def deactivate_without_license():
            original()
            app.state.license._dev = False

        app.state.license.deactivate = deactivate_without_license
        assert client.post("/api/license/deactivate").status_code == 200
        assert client.get("/api/evolution/status").status_code == 403
        assert getattr(app.state, "evolution_scheduler", None) is None

        def activate_with_license(_key):
            app.state.license._dev = True
            return True, "ok"

        app.state.license.activate = activate_with_license
        assert client.post(
            "/api/license/activate", data={"key": "test"}
        ).status_code == 200
        assert client.get("/api/evolution/status").json()["scheduler"]["running"] is True
