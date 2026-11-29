from __future__ import annotations

import threading

import pytest

from app.config import Config
from app.db import connect, init_db
from app.evolution.service import (
    EvolutionTaskBusy, EvolutionTaskComplete, EvolutionTaskDependency,
    EvolutionTaskService,
)
from app.evolution.settings import EvolutionSettings, from_store, save
from app.store import Store


def make_store(tmp_path):
    config = Config(data_dir=tmp_path, llm_provider="mock")
    config.ensure_dirs()
    conn = connect(config.db_path)
    init_db(conn)
    return config, Store(conn, config)


def store_factory(config):
    def factory():
        conn = connect(config.db_path)
        init_db(conn)
        return Store(conn, config)
    return factory


def wait_for(predicate, timeout=2.0):
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("condition was not met")


def test_settings_persist_and_enforce_hard_limits(tmp_path):
    _config, store = make_store(tmp_path)
    settings = EvolutionSettings(
        enabled=True, max_articles=10, max_sources=5, max_per_source=3,
        metrics_cron="10 9 * * *", analysis_cron="30 9 * * *",
        evolution_cron="0 10 * * *",
    )
    save(store, settings)
    assert from_store(store).as_dict() == settings.as_dict()
    assert settings.run_options(mode="execute").stat_window_days == 30

    for payload in (
        {"max_articles": 11},
        {"max_sources": 6},
        {"max_per_source": 4},
        {"metrics_cron": "30 9 * * *", "analysis_cron": "10 9 * * *"},
        {"fallback_days": 6, "lookback_days": 7},
    ):
        candidate = EvolutionSettings(**{**settings.as_dict(), **payload})
        with pytest.raises(ValueError):
            candidate.validate()

    store.set_setting("evolution_max_articles", "11")
    with pytest.raises(ValueError, match="max_articles"):
        from_store(store)


def test_analysis_and_evolution_require_previous_stage(tmp_path):
    config, store = make_store(tmp_path)
    service = EvolutionTaskService(
        store_factory(config), {"sync": lambda *_args: {"ok": True}},
        threading.Lock())
    with pytest.raises(EvolutionTaskDependency, match="指标同步"):
        service.trigger("analyze", cycle_key="2026-11-27")
    sync = service.trigger("sync", cycle_key="2026-11-27")
    assert sync["status"] == "completed"
    with pytest.raises(EvolutionTaskComplete):
        service.trigger("sync", cycle_key="2026-11-27")
    with pytest.raises(EvolutionTaskDependency, match="分析评分"):
        service.trigger("evolve", cycle_key="2026-11-27")


def test_background_task_is_single_flight(tmp_path):
    config, store = make_store(tmp_path)
    entered = threading.Event()
    release = threading.Event()

    def handler(_store, _task, _progress):
        entered.set()
        assert release.wait(2)
        return {"records": 1}

    service = EvolutionTaskService(
        store_factory(config), {"sync": handler}, threading.Lock())
    task = service.trigger(
        "sync", cycle_key="2026-11-27", background=True)
    assert entered.wait(2)
    with pytest.raises(EvolutionTaskBusy):
        service.trigger("sync", cycle_key="2026-11-27")
    release.set()
    finished = wait_for(
        lambda: service.get_task(task["id"])
        if service.get_task(task["id"])["status"] != "running" else None)
    assert finished["status"] == "completed"
    assert finished["result"]["records"] == 1


def test_restart_recovery_fences_old_worker(tmp_path):
    config, store = make_store(tmp_path)
    claimed, first, _ = store.claim_evolution_task(
        kind="sync", trigger="scheduled", cycle_key="2026-11-27",
        lease_token="old-token")
    assert claimed
    assert store.recover_interrupted_evolution_tasks() == 1
    assert store.get_evolution_task(first["id"])["status"] == "interrupted"

    claimed, second, _ = store.claim_evolution_task(
        kind="sync", trigger="retry", cycle_key="2026-11-27",
        lease_token="new-token")
    assert claimed
    assert store.finish_evolution_task(
        first["id"], lease_token="old-token", status="completed") is False
    assert store.finish_evolution_task(
        second["id"], lease_token="new-token", status="completed") is True
