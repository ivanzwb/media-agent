import json
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.config import Config
from app.db import connect, init_db
from app.evolution import analytics as A
from app.store import Store
from app.web.server import create_app
from app.wechat import WeChatError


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


def official_payload(count=10, dates=("2026-11-02", "2026-11-03")):
    items = []
    for index in range(count):
        details = []
        for day_index, stat_date in enumerate(dates):
            details.append({
                "stat_date": stat_date,
                "int_page_read_user": 100 + index * 10 + day_index * 20,
                "int_page_read_count": 130 + index * 10 + day_index * 20,
                "share_user": 4 + index,
                "comment_count": index % 4,
                "fav_user": 2,
                "read_finish_rate": 0.62,
                "user_source": {"聊天会话": 40, "朋友圈": 20},
            })
        items.append({
            "msgid": f"batch-{index}_0",
            "msg_data_id": f"batch-{index}",
            "article_index": 0,
            "article_id": f"article-{index}",
            "content_url": f"https://mp.weixin.qq.com/s/{index}?scene=1#footer",
            "title": f"文章 {index}",
            "ref_date": "2026-11-01",
            "detail_list": details,
        })
    return {"list": items}


class FakeClient:
    def __init__(self, payload=None, error=None):
        self.payload = payload if payload is not None else official_payload()
        self.error = error
        self.dates = []

    def get_article_total_detail(self, stat_date):
        self.dates.append(stat_date)
        if self.error:
            raise self.error
        return self.payload


def csv_bytes(rows):
    header = (
        "统计日期,发布时间,msgid,文章标题,文章链接,阅读人数,评论数,"
        "分享人数,阅读完成率\n"
    )
    return (header + "\n".join(rows) + "\n").encode("utf-8-sig")


def test_schema_creates_metric_tables(tmp_path):
    config, store = make_store(tmp_path)
    tables = {
        row["name"] for row in store.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {
        "published_contents", "content_metrics_daily",
        "metric_import_batches", "wechat_analytics_state",
    } <= tables


def test_official_fixture_maps_identity_metrics_and_source(tmp_path):
    _config, store = make_store(tmp_path)
    records = A.records_from_official(official_payload(1), "wx-test")
    assert len(records) == 2
    record = records[0]
    assert record.content.msgid == "batch-0_0"
    assert record.content.msg_data_id == "batch-0"
    assert record.content.article_index == 0
    assert record.content.content_url == "https://mp.weixin.qq.com/s/0"
    assert record.content.title == "文章 0"
    assert record.content.ref_date == date(2026, 11, 1)
    assert record.metrics.read_user == 100
    assert record.metrics.read_count == 130
    assert record.metrics.comment_count == 0
    assert record.metrics.age_days == 1
    assert record.metrics.read_source == {"聊天会话": 40, "朋友圈": 20}
    assert record.metrics.source == "official"


def test_sync_stores_two_days_for_ten_articles_idempotently(tmp_path):
    _config, store = make_store(tmp_path)
    client = FakeClient()
    first = A.sync_wechat_metrics(store, client, "wx-test", date(2026, 11, 2))
    second = A.sync_wechat_metrics(store, client, "wx-test", date(2026, 11, 2))

    assert first["ok"] is True
    assert first["records"] == 20
    assert first["inserted"] == 20
    assert second["records"] == 20
    assert second["unchanged"] == 20
    assert client.dates == [date(2026, 11, 2), date(2026, 11, 2)]
    assert store.metrics_overview("wx-test") == {
        "articles": 10,
        "snapshots": 20,
        "anomalies": 0,
        "latest_stat_date": "2026-11-03",
    }
    by_article = store.list_metric_snapshots(
        account_id="wx-test", published_content_id=1, limit=20)
    assert [row["stat_date"] for row in by_article] == ["2026-11-03", "2026-11-02"]


def test_csv_and_json_imports_and_duplicate_file_hash(tmp_path):
    _config, store = make_store(tmp_path)
    csv_raw = csv_bytes([
        "2026-11-02,2026-11-01,msg-a_0,标题 A,https://mp.weixin.qq.com/s/a?from=timeline,100,3,4,65%",
        "2026-11-03,2026-11-01,msg-a_0,标题 A,https://mp.weixin.qq.com/s/a,150,5,6,70%",
    ])
    first = A.import_metrics_file(store, "metrics.csv", csv_raw, "wx-test")
    duplicate = A.import_metrics_file(store, "metrics.csv", csv_raw, "wx-test")
    assert first["duplicate_file"] is False
    assert first["stats"]["records"] == 2
    assert duplicate["duplicate_file"] is True
    assert duplicate["id"] == first["id"]

    json_raw = json.dumps({"records": [{
        "account_id": "wx-test",
        "stat_date": "2026-11-02",
        "ref_date": "2026-11-01",
        "msgid": "msg-b_0",
        "title": "标题 B",
        "read_user": 80,
        "comment_count": 2,
        "share_user": 1,
        "read_finish_rate": "55%",
    }]}, ensure_ascii=False).encode("utf-8")
    imported = A.import_metrics_file(store, "metrics.json", json_raw, "wx-test")
    assert imported["stats"]["records"] == 1
    assert store.metrics_overview("wx-test")["articles"] == 2
    assert store.metrics_overview("wx-test")["snapshots"] == 3
    rows = store.list_metric_snapshots(account_id="wx-test", limit=20)
    row_a = next(row for row in rows if row["msgid"] == "msg-a_0"
                 and row["stat_date"] == "2026-11-02")
    assert row_a["content_url"] == "https://mp.weixin.qq.com/s/a"
    assert row_a["read_finish_rate"] == pytest.approx(0.65)


def test_official_shaped_json_file_is_still_marked_as_import(tmp_path):
    _config, store = make_store(tmp_path)
    raw = json.dumps(official_payload(1, ("2026-11-02",)), ensure_ascii=False).encode("utf-8")
    result = A.import_metrics_file(store, "official.json", raw, "wx-test")
    assert result["stats"]["records"] == 1
    row = store.list_metric_snapshots(account_id="wx-test")[0]
    assert row["source"] == "import"
    assert store.get_published_content(row["published_content_id"])["source"] == "import"


def test_import_rejects_another_account(tmp_path):
    _config, store = make_store(tmp_path)
    raw = json.dumps({"records": [{
        "account_id": "wx-other",
        "stat_date": "2026-11-02",
        "ref_date": "2026-11-01",
        "msgid": "msg-other_0",
        "title": "其他账号",
        "read_user": 10,
        "comment_count": 1,
    }]}, ensure_ascii=False).encode("utf-8")
    with pytest.raises(A.MetricsValidationError, match="账号 ID"):
        A.import_metrics_file(store, "other.json", raw, "wx-test")
    assert store.metrics_overview("wx-test")["snapshots"] == 0


def test_cumulative_decrease_marks_anomaly_and_keeps_high_value(tmp_path):
    _config, store = make_store(tmp_path)
    first = csv_bytes([
        "2026-11-02,2026-11-01,msg-a_0,标题 A,https://mp.weixin.qq.com/s/a,100,5,4,65%",
    ])
    second = csv_bytes([
        "2026-11-02,2026-11-01,msg-a_0,标题 A,https://mp.weixin.qq.com/s/a,90,4,4,60%",
    ])
    A.import_metrics_file(store, "first.csv", first, "wx-test")
    result = A.import_metrics_file(store, "second.csv", second, "wx-test")
    assert result["stats"]["anomalies"] == 1
    rows = store.list_metric_snapshots(account_id="wx-test")
    assert len(rows) == 1
    assert rows[0]["read_user"] == 100
    assert rows[0]["comment_count"] == 5
    assert rows[0]["is_anomaly"] is True
    assert rows[0]["anomaly_count"] == 1
    assert "read_user" in rows[0]["anomaly_reason"]


def test_matching_value_after_anomaly_clears_active_flag(tmp_path):
    _config, store = make_store(tmp_path)
    high = csv_bytes([
        "2026-11-02,2026-11-01,msg-a_0,标题 A,https://mp.weixin.qq.com/s/a,100,5,4,65%",
    ])
    low = csv_bytes([
        "2026-11-02,2026-11-01,msg-a_0,标题 A,https://mp.weixin.qq.com/s/a,90,4,4,60%",
    ])
    A.import_metrics_file(store, "high.csv", high, "wx-test")
    A.import_metrics_file(store, "low.csv", low, "wx-test")
    recovered = A.import_metrics_file(
        store, "recovered.csv", high + b"\n", "wx-test")
    assert recovered["stats"]["unchanged"] == 1
    row = store.list_metric_snapshots(account_id="wx-test")[0]
    assert row["read_user"] == 100
    assert row["is_anomaly"] is False
    assert row["anomaly_reason"] is None
    assert row["anomaly_count"] == 1


def test_official_lower_than_import_overrides_without_same_source_anomaly(tmp_path):
    _config, store = make_store(tmp_path)
    A.import_metrics_file(store, "import.csv", csv_bytes([
        "2026-11-02,2026-11-01,batch-0_0,文章 0,https://mp.weixin.qq.com/s/0,100,5,4,65%",
    ]), "wx-test")
    payload = official_payload(1, ("2026-11-02",))
    payload["list"][0]["detail_list"][0]["int_page_read_user"] = 50
    result = A.sync_wechat_metrics(
        store, FakeClient(payload), "wx-test", date(2026, 11, 2))
    assert result["updated"] == 1
    row = store.list_metric_snapshots(account_id="wx-test")[0]
    assert row["source"] == "official"
    assert row["read_user"] == 50
    assert row["is_anomaly"] is False


def test_official_snapshot_overrides_import_and_later_import_is_ignored(tmp_path):
    _config, store = make_store(tmp_path)
    A.import_metrics_file(store, "import.csv", csv_bytes([
        "2026-11-02,2026-11-01,batch-0_0,文章 0,https://mp.weixin.qq.com/s/0?scene=1,10,1,1,50%",
    ]), "wx-test")
    synced = A.sync_wechat_metrics(
        store, FakeClient(official_payload(1, ("2026-11-02",))),
        "wx-test", date(2026, 11, 2))
    assert synced["updated"] == 1
    ignored = A.import_metrics_file(store, "later.csv", csv_bytes([
        "2026-11-02,2026-11-01,batch-0_0,文章 0,https://mp.weixin.qq.com/s/0,30,3,2,80%",
    ]), "wx-test")
    assert ignored["stats"]["ignored"] == 1
    row = store.list_metric_snapshots(account_id="wx-test")[0]
    assert row["source"] == "official"
    assert row["read_user"] == 100


def test_permission_denied_capability_points_to_import(tmp_path):
    _config, store = make_store(tmp_path)
    capability = A.probe_wechat_capability(
        store, FakeClient(error=WeChatError(48001, "api unauthorized")),
        "wx-test", date(2026, 11, 2))
    assert capability.status == "permission_denied"
    assert capability.api_available is False
    assert "CSV/JSON" in capability.message
    assert store.get_wechat_analytics_state("wx-test")["status"] == "permission_denied"


def test_interface_not_open_is_distinct_from_permission_denied(tmp_path):
    _config, store = make_store(tmp_path)
    capability = A.probe_wechat_capability(
        store, FakeClient(error=WeChatError(48002, "接口未开放")),
        "wx-test", date(2026, 11, 2))
    assert capability.status == "api_unavailable"
    assert "CSV/JSON" in capability.message


def test_official_shaped_import_rejects_conflicting_duplicate(tmp_path):
    _config, store = make_store(tmp_path)
    payload = official_payload(1, ("2026-11-02",))
    duplicate = json.loads(json.dumps(payload["list"][0]))
    duplicate["detail_list"][0]["int_page_read_user"] = 999
    payload["list"].append(duplicate)
    with pytest.raises(A.MetricsValidationError, match="不同指标"):
        A.parse_metrics_import(
            "conflict.json", json.dumps(payload).encode("utf-8"), "wx-test")


def test_import_rejects_conflicting_duplicate_records(tmp_path):
    _config, store = make_store(tmp_path)
    raw = csv_bytes([
        "2026-11-02,2026-11-01,msg-a_0,标题 A,https://mp.weixin.qq.com/s/a,100,1,1,50%",
        "2026-11-02,2026-11-01,msg-a_0,标题 A,https://mp.weixin.qq.com/s/a,101,1,1,50%",
    ])
    with pytest.raises(A.MetricsValidationError, match="不同指标"):
        A.import_metrics_file(store, "conflict.csv", raw, "wx-test")
    assert store.metrics_overview("wx-test")["snapshots"] == 0


def make_client(tmp_path, pro=True):
    config = Config(
        data_dir=tmp_path,
        llm_provider="mock",
        image_provider="mock",
        wechat_appid="wx-test",
    )
    config.ensure_dirs()
    app = create_app(config)
    app.state.license._dev = pro
    return TestClient(app)


def test_metrics_api_gated_for_free_tier(tmp_path):
    client = make_client(tmp_path, pro=False)
    for path in ("/api/evolution/metrics/status", "/api/evolution/metrics",
                 "/api/wechat/metrics-template.csv"):
        response = client.get(path)
        assert response.status_code == 403
        assert response.json()["upgrade"] is True
    response = client.post("/api/evolution/sync-wechat", data={"stat_date": "2026-11-02"})
    assert response.status_code == 403


def test_metrics_status_import_query_and_template_api(tmp_path):
    client = make_client(tmp_path)
    status = client.get("/api/evolution/metrics/status")
    assert status.status_code == 200
    assert status.json()["account_id"] == "wx-test"
    assert status.json()["available_from"] == "2025-11-01"

    raw = csv_bytes([
        "2026-11-02,2026-11-01,msg-a_0,标题 A,https://mp.weixin.qq.com/s/a,100,3,4,65%",
    ])
    imported = client.post(
        "/api/wechat/import-metrics",
        files={"file": ("metrics.csv", raw, "text/csv")})
    assert imported.status_code == 200
    assert imported.json()["stats"]["records"] == 1

    duplicate = client.post(
        "/api/wechat/import-metrics",
        files={"file": ("metrics.csv", raw, "text/csv")})
    assert duplicate.json()["duplicate_file"] is True

    queried = client.get("/api/evolution/metrics", params={"limit": 10})
    assert queried.status_code == 200
    assert queried.json()["items"][0]["title"] == "标题 A"
    assert queried.json()["overview"]["snapshots"] == 1

    invalid = client.get("/api/evolution/metrics", params={"start_date": "bad"})
    assert invalid.status_code == 400
    template = client.get("/api/wechat/metrics-template.csv")
    assert template.status_code == 200
    assert "阅读人数" in template.content.decode("utf-8-sig")
    assert "metrics-template.csv" in template.headers["content-disposition"]


def test_sync_api_returns_permission_guidance_and_validates_date(tmp_path, monkeypatch):
    client = make_client(tmp_path)
    invalid = client.post(
        "/api/evolution/sync-wechat", data={"stat_date": "2025-10-31"})
    assert invalid.status_code == 400
    assert "2025-11-01" in invalid.json()["error"]

    monkeypatch.setattr(
        "app.wechat.get_wechat_client",
        lambda config: FakeClient(error=WeChatError(48001, "api unauthorized")))
    denied = client.post(
        "/api/evolution/sync-wechat", data={"stat_date": "2026-11-02"})
    assert denied.status_code == 400
    assert denied.json()["status"] == "permission_denied"
    assert "CSV/JSON" in denied.json()["message"]
