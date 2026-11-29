from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app.config import Config
from app.db import connect, init_db
from app.evolution import scoring as S
from app.evolution.models import (
    ContentAnalysis, MetricSnapshot, PublishedContent)
from app.store import Store
from app.web.server import create_app


REF_DATE = date(2026, 10, 1)
_READ = object()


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
    store = Store(conn, config)
    store.register_content_topic("main-ai", "AI", level="main")
    store.register_content_topic(
        "subtopic-ai-agent", "AI Agent", parent_topic_id="main-ai")
    return config, store


def add_article(store, index, *, read_user, comment_count=None,
                share_user=_READ, finish_rate=0.5, ages=(7,),
                topic_id="subtopic-ai-agent", topic_name="AI Agent",
                content_format="实操指南", account_id="wx-test"):
    if comment_count is None:
        comment_count = read_user
    if share_user is _READ:
        share_user = read_user
    store.register_content_topic(
        topic_id, topic_name, parent_topic_id="main-ai")
    content_id, _ = store.upsert_published_content(PublishedContent(
        account_id=account_id,
        msgid=f"msg-{index}",
        title=f"评分文章 {index}",
        ref_date=REF_DATE,
        content_url=f"https://mp.weixin.qq.com/s/score-{index}",
        source="import",
    ))
    store.save_content_analysis(ContentAnalysis(
        published_content_id=content_id,
        body_hash=f"body-{index}",
        analysis_version=1,
        topic_id=topic_id,
        main_topic_id="main-ai",
        content_format=content_format,
        input_source="import",
        analysis_json={},
    ))
    for age in ages:
        store.upsert_metric_snapshot(MetricSnapshot(
            published_content_id=content_id,
            stat_date=REF_DATE + timedelta(days=age),
            age_days=age,
            read_user=read_user,
            comment_count=comment_count,
            share_user=share_user,
            read_finish_rate=finish_rate,
            raw_hash=f"{content_id}-{age}-{read_user}",
            source="import",
        ))
    return content_id


def make_client(tmp_path, pro=True):
    config, store = make_store(tmp_path)
    app = create_app(config)
    app.state.license._dev = pro
    return TestClient(app), store


def test_fixed_fixture_scores(tmp_path):
    _config, store = make_store(tmp_path)
    for index, read_user in enumerate((100, 1000, 10000), 1):
        add_article(
            store, index, read_user=read_user, ages=(1, 3, 7),
            finish_rate=0.6)
    result = S.score_topics(store)
    assert result["score_kind"] == "topic_performance"
    assert result["score_version"] == S.SCORE_VERSION == "1"
    assert len(result["input_hash"]) == 64
    item = next(
        item for item in result["items"] if item["age_bucket"] == 1)
    assert item["sample_count"] == 3
    assert item["score"] == 50.5
    assert item["confidence"] == 0.5
    assert item["status"] == "maintain"
    assert item["status_label"] == "维持"
    assert item["read_index"] == 0.5
    assert item["comment_index"] == 0.5
    assert item["share_index"] == 0.5
    assert item["finish_rate"] == 0.6
    assert item["window_start"] == "2026-10-02"
    assert item["window_end"] == "2026-10-08"

    key = ("wx-test", "subtopic-ai-agent", 1, "实操指南")
    articles = result["evidence"][key]
    assert [article["age_days"] for article in articles] == [1, 1, 1]
    assert all(article["cohort_size"] == 3 for article in articles)
    assert [article["score"] for article in articles] == pytest.approx(
        [22.166667, 50.5, 78.833333])
    assert {article["read_user"] for article in articles} == {100, 1000, 10000}
    assert [article["percentiles"]["read_user"] for article in articles] == \
        pytest.approx([1 / 6, 0.5, 5 / 6], abs=1e-6)


def test_one_outlier_does_not_lift_topic_median(tmp_path):
    _config, store = make_store(tmp_path)
    add_article(store, 1, read_user=100, finish_rate=0)
    add_article(store, 2, read_user=1000, finish_rate=0)
    add_article(store, 3, read_user=10000, finish_rate=1)
    result = S.score_topics(store)
    item = next(item for item in result["items"] if item["age_bucket"] == 7)
    articles = result["evidence"][
        ("wx-test", "subtopic-ai-agent", 7, "实操指南")]
    scores = [article["score"] for article in articles]
    assert max(scores) > 70
    assert item["score"] == pytest.approx(47.5)
    assert item["score"] < max(scores) - 20


@pytest.mark.parametrize(("high_count", "expected"), [
    (2, "explore"),
    (3, "strengthen"),
])
def test_small_samples_never_auto_strengthen(tmp_path, high_count, expected):
    _config, store = make_store(tmp_path)
    for index in range(1, high_count + 1):
        add_article(
            store, index, read_user=1000 + index * 100,
            finish_rate=0.9)
    for index in range(10, 13):
        add_article(
            store, index, read_user=100 * (index - 9), finish_rate=0.1,
            topic_id="subtopic-health", topic_name="健康")
    result = S.score_topics(store)
    high = next(
        item for item in result["items"]
        if item["sample_count"] == high_count and item["score"] > 70)
    assert high["status"] == expected
    if high_count == 3:
        low = next(
            item for item in result["items"]
            if item["sample_count"] == 3 and item["score"] < 45)
        assert low["status"] == "reduce"


def test_actual_age_and_content_format_are_separate_cohorts(tmp_path):
    _config, store = make_store(tmp_path)
    add_article(store, 1, read_user=100, ages=(7,))
    add_article(store, 2, read_user=200, ages=(8,))
    add_article(store, 3, read_user=300, ages=(9,))
    add_article(store, 4, read_user=400, ages=(7,),
                content_format="观点评论")
    result = S.score_topics(store)
    guide = next(
        item for item in result["items"]
        if item["content_format"] == "实操指南" and item["age_bucket"] == 7)
    opinion = next(
        item for item in result["items"]
        if item["content_format"] == "观点评论")
    assert guide["sample_count"] == 3
    assert opinion["sample_count"] == 1
    articles = result["evidence"][
        ("wx-test", "subtopic-ai-agent", 7, "实操指南")]
    assert [article["age_days"] for article in articles] == [7, 8, 9]
    assert all(article["cohort_size"] == 1 for article in articles)
    assert all(article["score"] == 50.0 for article in articles)


def test_same_topic_in_different_accounts_uses_separate_cohorts(tmp_path):
    _config, store = make_store(tmp_path)
    add_article(store, 1, read_user=100, account_id="wx-a")
    add_article(store, 2, read_user=1000, account_id="wx-b")
    result = S.score_topics(store)
    assert {item["account_id"] for item in result["items"]} == {"wx-a", "wx-b"}
    assert all(item["sample_count"] == 1 for item in result["items"])
    articles = [
        article
        for evidence in result["evidence"].values()
        for article in evidence
    ]
    assert {article["cohort"]["account_id"] for article in articles} == {
        "wx-a", "wx-b"}


def test_topic_score_schema_keeps_audit_fields(tmp_path):
    _config, store = make_store(tmp_path)
    columns = {
        row["name"] for row in store.conn.execute(
            "PRAGMA table_info(topic_scores)")
    }
    assert {
        "account_id", "topic_id", "main_topic_id", "topic_name",
        "age_bucket", "content_format", "window_start", "window_end",
        "sample_count", "score", "read_index", "comment_index",
        "share_index", "finish_rate", "confidence", "status",
        "score_version", "weights_json", "explanation_json", "input_hash",
        "computed_at",
    } <= columns


def test_missing_target_age_uses_first_later_snapshot(tmp_path):
    _config, store = make_store(tmp_path)
    add_article(store, 1, read_user=100, ages=(2, 4, 8))
    result = S.score_topics(store)
    actual = {}
    for (_account, _topic, bucket, _format), articles in result["evidence"].items():
        actual[bucket] = articles[0]["age_days"]
    assert actual == {1: 2, 3: 4, 7: 8}
    assert result["stat_window"] == {
        "start_date": "2026-10-03", "end_date": "2026-10-09"}


def test_explicit_stat_window_filters_snapshots(tmp_path):
    _config, store = make_store(tmp_path)
    add_article(store, 1, read_user=100, ages=(1, 3, 7))
    result = S.score_topics(
        store, start_date="2026-10-04", end_date="2026-10-08")
    assert result["stat_window"] == {
        "start_date": "2026-10-04", "end_date": "2026-10-08"}
    actual = {
        bucket: articles[0]["age_days"]
        for (_account, _topic, bucket, _format), articles
        in result["evidence"].items()
    }
    assert actual == {1: 3, 3: 3, 7: 7}


@pytest.mark.parametrize(("finish_rate", "expected"), [
    (None, 50.0),
    (0.8, 51.666667),
])
def test_missing_metrics_reweight_available_metrics(
        tmp_path, finish_rate, expected):
    _config, store = make_store(tmp_path)
    add_article(
        store, 1, read_user=100, comment_count=2, share_user=None,
        finish_rate=finish_rate)
    result = S.score_topics(store)
    item = result["items"][0]
    article = result["evidence"][
        ("wx-test", "subtopic-ai-agent", 7, "实操指南")][0]
    assert item["score"] == expected
    assert "share_rate" in article["missing_metrics"]
    if finish_rate is None:
        assert "read_finish_rate" in article["missing_metrics"]
    assert pytest.approx(sum(article["normalized_weights"].values())) == 1.0


def test_anomaly_snapshot_keeps_stored_value_in_evidence(tmp_path):
    _config, store = make_store(tmp_path)
    content_id = add_article(
        store, 1, read_user=1000, share_user=100, finish_rate=0.5)
    store.upsert_metric_snapshot(MetricSnapshot(
        published_content_id=content_id,
        stat_date=REF_DATE + timedelta(days=7),
        age_days=7,
        read_user=100,
        comment_count=100,
        share_user=100,
        read_finish_rate=0.5,
        raw_hash="decreased",
        source="import",
    ))
    result = S.score_topics(store)
    article = result["evidence"][
        ("wx-test", "subtopic-ai-agent", 7, "实操指南")][0]
    assert article["read_user"] == 1000
    assert article["is_anomaly"] is True
    assert "累计指标下降" in article["anomaly_reason"]


def test_repeated_scoring_is_identical_and_persisted(tmp_path):
    _config, store = make_store(tmp_path)
    for index, read_user in enumerate((100, 1000, 10000), 1):
        add_article(store, index, read_user=read_user, ages=(1, 3, 7),
                    finish_rate=0.6)
    first = S.score_topics(store)
    second = S.score_topics(store)
    assert first["items"] == second["items"]
    assert first["evidence"] == second["evidence"]
    assert first["input_hash"] == second["input_hash"]
    stored = store.list_topic_scores(age_bucket=3)
    assert len(stored) == 1
    assert stored[0]["score"] == 50.5
    assert stored[0]["score_version"] == "1"
    assert stored[0]["window_start"] == "2026-10-02"
    assert stored[0]["window_end"] == "2026-10-08"


def test_empty_explicit_window_clears_previous_scores(tmp_path):
    _config, store = make_store(tmp_path)
    add_article(store, 1, read_user=100, ages=(3,))
    window = {"start_date": "2026-10-04", "end_date": "2026-10-08"}
    S.score_topics(store, **window)
    assert len(store.list_topic_scores()) == 2
    store.conn.execute("DELETE FROM content_metrics_daily")
    store.conn.commit()
    S.score_topics(store, **window)
    assert store.list_topic_scores() == []


def test_scoring_reads_more_than_default_metric_page(tmp_path):
    _config, store = make_store(tmp_path)
    add_article(store, 1, read_user=100, ages=tuple(range(0, 201)))
    assert len(store.list_metric_snapshots(
        account_id="wx-test", limit=1000)) == 201
    rows = store.list_scoring_snapshots(account_id="wx-test")
    assert len(rows) == 201
    result = S.score_topics(store)
    assert {key[2] for key in result["evidence"]} == {1, 3, 7}


def test_scores_api_and_evidence_api(tmp_path):
    client, store = make_client(tmp_path)
    for index, read_user in enumerate((100, 1000, 10000), 1):
        add_article(store, index, read_user=read_user, ages=(7,),
                    finish_rate=0.6)
    response = client.get("/api/evolution/scores", params={"age_bucket": 7})
    assert response.status_code == 200
    data = response.json()
    assert data["score_kind"] == "topic_performance"
    assert data["account_id"] == "wx-test"
    assert data["total"] == 1
    item = data["items"][0]
    assert item["topic_id"] == "subtopic-ai-agent"
    assert item["score"] == 50.5
    assert item["sample_count"] == 3

    evidence = client.get(
        "/api/evolution/topics/subtopic-ai-agent/evidence",
        params={"age_bucket": 7})
    assert evidence.status_code == 200
    group = evidence.json()["groups"][0]
    assert len(evidence.json()["items"]) == 3
    assert evidence.json()["score"] == 50.5
    assert evidence.json()["explanation"]["aggregation"] == "median"
    assert group["content_format"] == "实操指南"
    assert len(group["articles"]) == 3
    article = group["articles"][0]
    assert {
        "read_user", "comment_count", "age_days", "percentiles", "score",
    } <= set(article)
    assert article["cohort"]["actual_age_days"] == 7

    invalid_bucket = client.get(
        "/api/evolution/scores", params={"age_bucket": 2})
    assert invalid_bucket.status_code == 400
    invalid_evidence_bucket = client.get(
        "/api/evolution/topics/subtopic-ai-agent/evidence",
        params={"age_bucket": 2})
    assert invalid_evidence_bucket.status_code == 400
    all_buckets = client.get(
        "/api/evolution/topics/subtopic-ai-agent/evidence")
    assert all_buckets.status_code == 200
    assert all_buckets.json()["total_groups"] == 3
    assert {group["age_bucket"] for group in all_buckets.json()["groups"]} == {
        1, 3, 7}
    invalid_dates = client.get(
        "/api/evolution/scores",
        params={"start_date": "2026-11-02", "end_date": "2026-11-01"})
    assert invalid_dates.status_code == 400
    missing = client.get(
        "/api/evolution/topics/unknown/evidence", params={"age_bucket": 7})
    assert missing.status_code == 404


def test_score_apis_are_pro_only(tmp_path):
    client, _store = make_client(tmp_path, pro=False)
    for path in ("/api/evolution/scores",
                 "/api/evolution/topics/subtopic-ai-agent/evidence"):
        response = client.get(path)
        assert response.status_code == 403
        assert response.json()["upgrade"] is True