import json
from datetime import date, datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.config import Config
from app.db import connect, init_db
from app.evolution import styles as S
from app.evolution.models import PublishedContent, TopicStyleProfile
from app.llm.providers.mock import MockProvider
from app.models import Article, Draft
from app.store import Store
from app.web.server import create_app


def make_store(tmp_path):
    config = Config(
        data_dir=tmp_path, llm_provider="mock", image_provider="mock")
    config.ensure_dirs()
    conn = connect(config.db_path)
    init_db(conn)
    store = Store(conn, config)
    store.register_content_topic("main-ai", "AI", level="main")
    store.register_content_topic(
        "subtopic-ai-agent", "AI Agent", parent_topic_id="main-ai")
    return config, store


def style_payload(**overrides):
    payload = {
        "suggested_name": "冷静实操风",
        "description": "冷静克制，先给结论再拆步骤",
        "tone": "冷静克制",
        "sentence_structure": "短句为主",
        "opening_hook": "先给结论",
        "paragraph_layout": "一段一个动作",
        "rhetoric": "少用比喻",
        "title_pattern": "对象加收益",
        "ending_pattern": "行动清单",
        "system_prompt": "你是一位冷静克制的中文编辑。",
        "style_guidance": "开门见山给结论，再分步骤说明做法，结尾给行动清单。",
    }
    payload.update(overrides)
    return payload


def provider(payload=None):
    return MockProvider([json.dumps(payload or style_payload(),
                                    ensure_ascii=False)])


def samples(count=3):
    return [
        {
            "title": f"AI Agent 实操复盘 {index}",
            "content": (
                f"第 {index} 篇样本记录团队如何拆解流程、验证边界并把结果写成清单。"
                "这段正文足够长，用来学习稳定的表达方式，而不是复制具体事实。"
                "每个步骤都从实际问题出发，说明条件和限制，最后给出下一步动作。"
                "作者在项目里先确认输入，再逐项核对输出，避免把猜测当成结论。"
                "遇到不确定的信息时先标记待验证，再安排下一轮检查，保持判断克制。"
                "整篇文字用短句推进，每段只讲一个动作，结尾回到读者可以执行的清单。"
            ),
        }
        for index in range(1, count + 1)
    ]


def test_learned_topic_style_defaults_to_shadow_and_maps_to_rewrite_style(tmp_path):
    _config, store = make_store(tmp_path)
    profile = S.learn_topic_style(
        store, provider(), topic_id="subtopic-ai-agent",
        topic_name="AI Agent", samples=samples(),
        sample_article_ids=[11, 12, 13], sample_scores=[88, 82, 75])

    assert profile["status"] == "shadow"
    assert profile["version"] == 1
    assert profile["sample_count"] == 3
    assert profile["sample_article_ids"] == [11, 12, 13]
    assert profile["sample_scores"] == [88, 82, 75]
    assert set(profile["style"]) >= {
        "name", "description", "prompt", "guidance", "instruction", "analysis"}
    serialized = json.dumps(profile["style"], ensure_ascii=False)
    assert "AI Agent 实操复盘" not in serialized
    assert "每个步骤都从实际问题出发" not in serialized
    assert store.get_active_topic_style("subtopic-ai-agent") is None
    assert store.get_shadow_topic_style("subtopic-ai-agent")["id"] == profile["id"]

    style = S.resolve_evolution_style(store, "subtopic-ai-agent", shadow=True)
    assert style is not None
    assert "{content}" in style.instruction
    assert style.examples == []
    assert style.id == profile["id"]


def test_learned_styles_stay_shadow_until_mature_comparisons_win(tmp_path):
    _config, store = make_store(tmp_path)
    store.set_setting("auto_activate_style", "1")
    first = S.learn_topic_style(
        store, provider(), topic_id="subtopic-ai-agent",
        topic_name="AI Agent", samples=samples(3))
    second = S.learn_topic_style(
        store, provider(), topic_id="subtopic-ai-agent",
        topic_name="AI Agent", samples=samples(3))

    assert first["status"] == "shadow"
    assert second["status"] == "shadow"
    assert second["version"] == 2
    assert store.get_active_topic_style("subtopic-ai-agent") is None

    small = S.learn_topic_style(
        store, provider(), topic_id="subtopic-ai-agent",
        topic_name="AI Agent", samples=samples(2))
    assert small["status"] == "shadow"

    store.activate_topic_style_profile(first["id"])
    assert store.get_active_topic_style("subtopic-ai-agent")["id"] == first["id"]
    assert S.resolve_evolution_style(
        store, "subtopic-ai-agent").id == first["id"]
    assert S.resolve_evolution_style(
        store, "subtopic-ai-agent", shadow=True).id == small["id"]


@pytest.mark.parametrize(("overrides", "message"), [
    ({"style_guidance": "每个步骤都从实际问题出发，说明条件和限制"},
     "原句|片段"),
    ({"style_guidance": "样本发布于 2026 年，阅读表现很好"}, "具体数据"),
    ({"style_guidance": "本文作者亲历了整个流程并给出判断"}, "作者身份"),
    ({"style_guidance": "AI Agent 实操复盘 1 的写法值得复用"}, "标题"),
    ({"system_prompt": "你是 OpenAI 官方博客的编辑。"}, "来源身份"),
])
def test_style_profile_rejects_source_copies(tmp_path, overrides, message):
    _config, store = make_store(tmp_path)
    sample = samples(1)
    sample[0]["source_name"] = "OpenAI 官方博客"
    with pytest.raises(ValueError, match=message):
        S.learn_topic_style(
            store, provider(style_payload(**overrides)),
            topic_id="subtopic-ai-agent", topic_name="AI Agent",
            samples=sample)


def test_style_samples_come_from_mature_high_performers(tmp_path):
    _config, store = make_store(tmp_path)

    def content(index, score, age):
        content_id, _ = store.upsert_published_content(PublishedContent(
            account_id="wx-test", msgid=f"msg-{index}",
            title=f"高表现文章 {index}",
            ref_date=date(2026, 10, 1),
            source="import",
            imported_body_md=(
                f"第 {index} 篇高表现文章说明具体做法、适用条件和边界。"
                "内容足够长，可用于提炼表达方式，而不是照抄事实。"
                "开头直接给判断，中段拆成多个动作，每个动作写清输入和结果。"
                "遇到不确定的信息先标注待验证，再安排下一轮检查，保持判断克制。"
                "结尾给出下一步动作，并提醒读者检查自己的场景和限制。")))
        return {
            "published_content_id": content_id,
            "title": f"高表现文章 {index}",
            "score": score,
            "age_days": age,
            "topic_id": "subtopic-ai-agent",
            "topic_name": "AI Agent",
            "main_topic_id": "main-ai",
            "content_format": "实操指南",
        }

    evidence = [
        content(1, 90, 7),
        content(2, 75, 8),
        content(3, 50, 7),
        content(4, 95, 3),
    ]
    profile = S.learn_topic_style_from_evidence(
        store, provider(), topic_id="subtopic-ai-agent",
        evidence=evidence)
    assert profile["sample_count"] == 2
    assert profile["sample_article_ids"] == [
        evidence[0]["published_content_id"],
        evidence[1]["published_content_id"],
    ]
    assert profile["sample_scores"] == [90.0, 75.0]
    assert profile["status"] == "shadow"
    assert profile["scope"]["content_format"] == "实操指南"


def test_draft_attribution_roundtrip_and_api(tmp_path):
    config, store = make_store(tmp_path)
    profile = TopicStyleProfile(
        id="topic-style-subtopic-ai-agent-v1",
        topic_id="subtopic-ai-agent",
        name="冷静实操风",
        version=1,
        style={
            "name": "冷静实操风", "description": "冷静克制",
            "prompt": "你是冷静的编辑。", "instruction": "{content}",
            "guidance": "先给结论再拆步骤", "analysis": {},
        },
        status="shadow",
        sample_count=3,
        created_at=datetime.now(timezone.utc),
    )
    store.save_topic_style_profile(profile)
    article = store.save_article(Article(
        title="来源文章", content_md="# 正文", url="https://x.com/source",
        source_name="Source", source_type="rss",
        published_at=datetime(2026, 2, 1, tzinfo=timezone.utc), images=[],
        raw_summary=None, fetched_at=datetime(2026, 2, 2, tzinfo=timezone.utc),
        topic="AI"))
    draft = store.save_draft(Draft(
        article_id=article.id, title_candidates=["草稿标题"],
        body_md="正文内容", topic="AI", source_url=article.url,
        source_name=article.source_name, cover_image="cover.jpg",
        origin="evolution", evolution_run_id=9,
        evolution_topic_id="subtopic-ai-agent", topic_score_id=7,
        style_profile_id=profile.id, source_article_ids=[article.id],
        selection_reason="高分主题加强"))

    attribution = store.get_draft_evolution(draft.id)
    assert attribution["evolution_run_id"] == 9
    assert attribution["topic_id"] == "subtopic-ai-agent"
    assert attribution["topic_score_id"] == 7
    assert attribution["style_profile_id"] == profile.id
    assert attribution["source_article_ids"] == [article.id]
    assert attribution["selection_reason"] == "高分主题加强"
    assert attribution["style_profile"]["status"] == "shadow"

    body = store.read_draft_body(draft.id)
    assert body["evolution"]["evolution_run_id"] == 9
    assert body["evolution"]["source_article_ids"] == [article.id]

    app = create_app(config)
    app.state.license._dev = True
    client = TestClient(app)
    response = client.get(f"/api/draft/{draft.id}")
    assert response.status_code == 200
    assert response.json()["evolution"]["style_profile_id"] == profile.id
    assert response.json()["evolution"]["evolution_run_id"] == 9


def make_shadow_profile(store, profile_id="shadow-ready"):
    profile = TopicStyleProfile(
        id=profile_id, topic_id="subtopic-ai-agent", name="影子风格",
        version=store.next_topic_style_version("subtopic-ai-agent"),
        status="shadow", sample_count=3,
        style={"instruction": "{content}"},
        created_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
    )
    store.save_topic_style_profile(profile)
    return store.get_topic_style_profile(profile.id)


def add_comparison(store, profile, index, *, delta=5, status="completed",
                   finished_at="2026-11-10T00:00:00+00:00", article_id=None):
    run_id = store.create_evolution_run(mode="execute")
    if article_id is None:
        article_id = store.save_article(Article(
            title=f"候选 {index}", content_md="候选正文", url=f"https://x.com/{index}",
            source_name="Source", source_type="rss", published_at=None,
            images=[], raw_summary=None,
            fetched_at=datetime(2026, 11, 10, tzinfo=timezone.utc))).id
    comparison_id = store.create_style_comparison(
        evolution_run_id=run_id, article_id=article_id,
        topic_id=profile["topic_id"], topic_score_id=None,
        baseline_style_profile_id=None, baseline_style={"id": "deep-tech"},
        shadow_style_profile_id=profile["id"],
        shadow_style={"id": profile["id"]},
    )
    store.update_style_comparison(
        comparison_id, status=status, winner="shadow" if delta > 0 else "baseline",
        baseline_quality_score=70, shadow_quality_score=70 + delta,
        baseline_output={"quality_score": 70},
        shadow_output={"quality_score": 70 + delta},
        finished_at=finished_at,
    )
    return comparison_id


def test_style_comparison_store_roundtrip_and_filters(tmp_path):
    _config, store = make_store(tmp_path)
    first = make_shadow_profile(store, "shadow-first")
    second = make_shadow_profile(store, "shadow-second")
    first_id = add_comparison(store, first, 0)
    second_id = add_comparison(store, second, 1)
    run_id = store.get_style_comparison(first_id)["evolution_run_id"]

    summary = store.list_style_comparisons(evolution_run_id=run_id)
    assert len(summary) == 1
    assert summary[0]["id"] == first_id
    assert "baseline_output" not in summary[0]
    assert "shadow_output" not in summary[0]
    detail = store.get_style_comparison(first_id)
    assert detail["baseline_output"]["quality_score"] == 70
    assert detail["shadow_output"]["quality_score"] == 75
    assert len(store.list_style_comparisons(
        shadow_style_profile_id=second["id"])) == 1
    assert store.list_style_comparisons(topic_id="missing") == []
    assert store.list_style_comparisons(limit=1)[0]["id"] == second_id
    with pytest.raises(ValueError, match="未知对照字段"):
        store.update_style_comparison(first_id, status="completed", unknown=True)
    assert store.get_style_comparison(first_id) == detail


def test_shadow_readiness_requires_three_mature_distinct_winners(tmp_path):
    _config, store = make_store(tmp_path)
    profile = make_shadow_profile(store)
    cutoff = datetime(2026, 11, 20, tzinfo=timezone.utc)

    assert S.shadow_comparison_readiness(store, profile, cutoff=cutoff)["eligible"] is False
    for index in range(2):
        add_comparison(store, profile, index)
    assert S.shadow_comparison_readiness(store, profile, cutoff=cutoff)["mature_count"] == 2
    assert S.shadow_comparison_readiness(store, profile, cutoff=cutoff)["eligible"] is False

    add_comparison(store, profile, 2)
    ready = S.shadow_comparison_readiness(store, profile, cutoff=cutoff)
    assert ready["eligible"] is True
    assert ready["mature_count"] == 3
    assert ready["median_quality_delta"] == 5


def test_shadow_readiness_rejects_losses_partial_and_recent_results(tmp_path):
    _config, store = make_store(tmp_path)
    cutoff = datetime(2026, 11, 20, tzinfo=timezone.utc)
    losing = make_shadow_profile(store, "shadow-losing")
    for index in range(3):
        add_comparison(store, losing, index, delta=-2)
    assert S.shadow_comparison_readiness(store, losing, cutoff=cutoff)["eligible"] is False

    partial = make_shadow_profile(store, "shadow-partial")
    for index in range(3):
        add_comparison(store, partial, index, status="partial")
    assert S.shadow_comparison_readiness(store, partial, cutoff=cutoff)["eligible"] is False

    recent = make_shadow_profile(store, "shadow-recent")
    for index in range(3):
        add_comparison(
            store, recent, index, finished_at="2026-11-19T00:00:00+00:00")
    assert S.shadow_comparison_readiness(
        store, recent, cutoff=datetime(2026, 11, 15, tzinfo=timezone.utc)
    )["eligible"] is False


def test_shadow_readiness_counts_each_source_article_once(tmp_path):
    _config, store = make_store(tmp_path)
    profile = make_shadow_profile(store)
    add_comparison(store, profile, 0)
    article_id = store.conn.execute("SELECT article_id FROM evolution_style_comparisons").fetchone()[0]
    add_comparison(store, profile, 1, article_id=article_id)
    add_comparison(store, profile, 2, article_id=article_id)

    readiness = S.shadow_comparison_readiness(
        store, profile, cutoff=datetime(2026, 11, 20, tzinfo=timezone.utc))
    assert readiness["comparison_count"] == 1
    assert readiness["mature_count"] == 1
    assert readiness["eligible"] is False