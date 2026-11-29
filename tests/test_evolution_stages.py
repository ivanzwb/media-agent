from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from app.config import Config
from app.db import connect, init_db
from app.evolution import analytics, stages
from app.evolution.models import TopicStyleProfile
from app.evolution.service import EvolutionStageSkipped
from app.evolution.settings import EvolutionSettings
from app.evolution.stages import analyze_and_score_stage, sync_metrics_stage
from app.llm.providers.mock import MockProvider
from app.models import Article
from app.store import Store


def make_store(tmp_path):
    config = Config(data_dir=tmp_path, llm_provider="mock")
    config.ensure_dirs()
    conn = connect(config.db_path)
    init_db(conn)
    return config, Store(conn, config)


def seed_metrics(store):
    records = analytics.records_from_official({
        "list": [{
            "msgid": "batch-1_0", "msg_data_id": "batch-1",
            "article_index": 0, "article_id": "article-1",
            "content_url": "https://mp.weixin.qq.com/s/a",
            "title": "测试文章", "ref_date": "2026-11-01",
            "detail_list": [{
                "stat_date": "2026-11-02", "int_page_read_user": 100,
                "int_page_read_count": 120, "share_user": 3,
                "comment_count": 2,
            }],
        }],
    }, "wx-test")
    for record in records:
        content_id, _ = store.upsert_published_content(record.content)
        record.metrics.published_content_id = content_id
        store.upsert_metric_snapshot(record.metrics)


def test_no_metrics_skips_analysis_and_preserves_scores(tmp_path):
    _config, store = make_store(tmp_path)
    store.register_content_topic("topic-ai", "AI")
    store.replace_topic_scores(
        "wx-test", [{
            "account_id": "wx-test", "topic_id": "topic-ai",
            "topic_name": "AI", "age_bucket": 7,
            "content_format": "analysis", "sample_count": 3,
            "score": 80, "read_index": 0.8, "comment_index": 0.7,
            "confidence": 0.5, "status": "strengthen",
            "weights": {}, "explanation": {}, "input_hash": "old",
        }], score_version="1", window_start="2026-11-01",
        window_end="2026-11-20")
    with pytest.raises(EvolutionStageSkipped, match="真实指标"):
        analyze_and_score_stage(
            store, MockProvider([]), account_id="wx-test",
            settings=EvolutionSettings())
    assert len(store.list_topic_scores(account_id="wx-test")) == 1


def test_mock_provider_cannot_create_real_analysis(tmp_path):
    _config, store = make_store(tmp_path)
    seed_metrics(store)
    with pytest.raises(ValueError, match="模拟模型"):
        analyze_and_score_stage(
            store, MockProvider([]), account_id="wx-test",
            settings=EvolutionSettings())
    assert store.conn.execute(
        "SELECT COUNT(*) FROM content_analyses").fetchone()[0] == 0


def test_no_data_sync_returns_actionable_skip(tmp_path):
    _config, store = make_store(tmp_path)
    class EmptyClient:
        def get_article_total_detail(self, _stat_date):
            return {"list": []}

    result = sync_metrics_stage(
        store, EmptyClient(), account_id="wx-test",
        stat_date=date(2026, 11, 2))
    assert result["_task_status"] == "skipped"
    assert "CSV/JSON" in result["next_action"]


def save_style(store, profile_id, status, version):
    profile = TopicStyleProfile(
        id=profile_id, topic_id="topic-ai", name=profile_id,
        version=version, status=status, sample_count=3,
        sample_article_ids=[1, 2, 3], sample_scores=[80, 81, 82],
        style={"instruction": "{content}"},
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    store.save_topic_style_profile(profile)
    return profile


def add_comparison(store, profile, index, delta):
    run_id = store.create_evolution_run(mode="execute")
    article_id = store.save_article(Article(
        title=f"候选 {index}", content_md="候选正文",
        url=f"https://example.com/{profile.id}/{index}",
        source_name="Source", source_type="rss", published_at=None,
        images=[], raw_summary=None,
        fetched_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )).id
    comparison_id = store.create_style_comparison(
        evolution_run_id=run_id, article_id=article_id,
        topic_id="topic-ai", topic_score_id=None,
        baseline_style_profile_id="style-active",
        baseline_style={"instruction": "{content}"},
        shadow_style_profile_id=profile.id,
        shadow_style={"instruction": "{content}"},
    )
    store.update_style_comparison(
        comparison_id, status="completed",
        winner="shadow" if delta > 0 else "baseline",
        baseline_quality_score=70, shadow_quality_score=70 + delta,
        finished_at="2026-01-02T00:00:00+00:00",
    )


@pytest.mark.parametrize("auto_activate", [False, True])
def test_style_activation_requires_switch_and_mature_comparisons(
        tmp_path, monkeypatch, auto_activate):
    _config, store = make_store(tmp_path)
    store.register_content_topic("topic-ai", "AI")
    save_style(store, "style-active", "active", 1)
    ready = save_style(store, "style-ready", "shadow", 2)
    losing = save_style(store, "style-losing", "shadow", 3)
    for index in range(3):
        add_comparison(store, ready, index, 5)
        add_comparison(store, losing, index, -2)

    monkeypatch.setattr(
        stages, "collect_high_performing_samples",
        lambda *_args, **_kwargs: ([{"title": "样本"}], [1, 2, 3], [80, 81, 82]),
    )
    evidence = [{
        "topic_id": "topic-ai", "topic_name": "AI",
        "content_format": "analysis", "published_content_id": index + 1,
        "title": f"样本 {index + 1}", "score": 80,
    } for index in range(3)]

    result = stages._learn_styles(
        store, MockProvider([]), {"evidence": {"topic-ai": evidence}},
        settings=EvolutionSettings(auto_activate_style=auto_activate),
        proxy=None, progress=None,
    )

    assert store.get_topic_style_profile("style-active")["status"] == (
        "retired" if auto_activate else "active")
    assert store.get_topic_style_profile("style-ready")["status"] == (
        "active" if auto_activate else "shadow")
    assert store.get_topic_style_profile("style-losing")["status"] == "shadow"
    assert len(result["activated"]) == (1 if auto_activate else 0)
