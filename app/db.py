from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    url TEXT NOT NULL,
    mode TEXT,
    topics TEXT,
    enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS articles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    source_name TEXT,
    source_type TEXT,
    topic TEXT,
    published_at TEXT,
    fetched_at TEXT NOT NULL,
    archive_path TEXT,
    has_video INTEGER,
    fingerprint TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'archived'
);
CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    article_id INTEGER NOT NULL,
    draft_path TEXT,
    cover_image TEXT,
    title_cn TEXT,
    status TEXT NOT NULL DEFAULT 'drafted',
    updated_at TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'rewrite',
    FOREIGN KEY(article_id) REFERENCES articles(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS draft_articles (
    draft_id INTEGER NOT NULL,
    article_id INTEGER NOT NULL,
    rank INTEGER NOT NULL DEFAULT 0,
    role TEXT NOT NULL DEFAULT 'source',
    PRIMARY KEY (draft_id, article_id),
    FOREIGN KEY(draft_id) REFERENCES drafts(id) ON DELETE CASCADE,
    FOREIGN KEY(article_id) REFERENCES articles(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    stats_json TEXT,
    status TEXT NOT NULL DEFAULT 'running'
);
CREATE TABLE IF NOT EXISTS evolution_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    stage TEXT NOT NULL DEFAULT 'pending',
    current INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    score_version TEXT NOT NULL DEFAULT '1',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    error TEXT,
    request_json TEXT NOT NULL DEFAULT '{}',
    scores_json TEXT NOT NULL DEFAULT '{}',
    selection_json TEXT NOT NULL DEFAULT '[]',
    sources_json TEXT NOT NULL DEFAULT '{}',
    articles_json TEXT NOT NULL DEFAULT '[]',
    styles_json TEXT NOT NULL DEFAULT '{}',
    stats_json TEXT NOT NULL DEFAULT '{}',
    logs_json TEXT NOT NULL DEFAULT '[]'
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_evolution_runs_one_running
    ON evolution_runs((1)) WHERE status='running';
CREATE TABLE IF NOT EXISTS evolution_task_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    trigger TEXT NOT NULL,
    cycle_key TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    stage TEXT NOT NULL DEFAULT 'pending',
    current INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    lease_token TEXT,
    started_at TEXT,
    finished_at TEXT,
    error TEXT,
    request_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(kind, cycle_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_evolution_tasks_one_running
    ON evolution_task_runs((1)) WHERE status='running';
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS operations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    op_type TEXT NOT NULL,
    target_id INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'running',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    logs TEXT DEFAULT '[]',
    error TEXT,
    stats_json TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS published_contents (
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
    draft_media_id TEXT,
    publish_id TEXT,
    publish_status TEXT NOT NULL DEFAULT 'unknown',
    publish_error TEXT,
    published_at TEXT,
    publish_finished_at TEXT,
    publish_detail_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(account_id, msgid),
    UNIQUE(account_id, content_url)
);
CREATE TABLE IF NOT EXISTS published_content_draft_candidates (
    published_content_id INTEGER NOT NULL,
    draft_id INTEGER NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    PRIMARY KEY(published_content_id, draft_id),
    FOREIGN KEY(published_content_id)
      REFERENCES published_contents(id) ON DELETE CASCADE,
    FOREIGN KEY(draft_id) REFERENCES drafts(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS draft_evolution (
    draft_id INTEGER PRIMARY KEY,
    evolution_run_id INTEGER NOT NULL,
    topic_id TEXT NOT NULL,
    topic_score_id INTEGER,
    style_profile_id TEXT,
    source_article_ids_json TEXT NOT NULL DEFAULT '[]',
    selection_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY(draft_id) REFERENCES drafts(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_draft_evolution_run
    ON draft_evolution(evolution_run_id, topic_id);
CREATE TABLE IF NOT EXISTS content_topics (
    topic_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    level TEXT NOT NULL DEFAULT 'subtopic',
    parent_topic_id TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    FOREIGN KEY(parent_topic_id) REFERENCES content_topics(topic_id)
);
CREATE TABLE IF NOT EXISTS content_topic_aliases (
    alias_key TEXT PRIMARY KEY,
    alias TEXT NOT NULL,
    topic_id TEXT NOT NULL,
    FOREIGN KEY(topic_id) REFERENCES content_topics(topic_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS content_topic_candidates (
    candidate_key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    analysis_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(analysis_id) REFERENCES content_analyses(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS content_analyses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    published_content_id INTEGER NOT NULL,
    body_hash TEXT NOT NULL,
    analysis_version INTEGER NOT NULL,
    topic_id TEXT,
    main_topic_id TEXT,
    candidate_key TEXT,
    direction TEXT NOT NULL DEFAULT '',
    content_format TEXT NOT NULL DEFAULT '',
    audience TEXT NOT NULL DEFAULT '',
    writing_features_json TEXT NOT NULL DEFAULT '{}',
    risk_flags_json TEXT NOT NULL DEFAULT '[]',
    model TEXT NOT NULL DEFAULT '',
    input_source TEXT NOT NULL,
    analysis_json TEXT NOT NULL,
    is_current INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    FOREIGN KEY(published_content_id)
      REFERENCES published_contents(id) ON DELETE CASCADE,
    FOREIGN KEY(topic_id) REFERENCES content_topics(topic_id),
    FOREIGN KEY(main_topic_id) REFERENCES content_topics(topic_id),
    FOREIGN KEY(candidate_key) REFERENCES content_topic_candidates(candidate_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_content_analyses_one_current
    ON content_analyses(published_content_id) WHERE is_current=1;
CREATE INDEX IF NOT EXISTS idx_content_analyses_topic
    ON content_analyses(topic_id, published_content_id);
CREATE TABLE IF NOT EXISTS topic_scores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    topic_id TEXT NOT NULL,
    main_topic_id TEXT,
    topic_name TEXT NOT NULL,
    age_bucket INTEGER NOT NULL,
    content_format TEXT NOT NULL,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    sample_count INTEGER NOT NULL,
    score REAL NOT NULL,
    read_index REAL NOT NULL,
    comment_index REAL NOT NULL,
    share_index REAL,
    finish_rate REAL,
    confidence REAL NOT NULL,
    status TEXT NOT NULL,
    score_version TEXT NOT NULL,
    weights_json TEXT NOT NULL,
    explanation_json TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    computed_at TEXT NOT NULL,
    FOREIGN KEY(topic_id) REFERENCES content_topics(topic_id),
    FOREIGN KEY(main_topic_id) REFERENCES content_topics(topic_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_topic_scores_identity
    ON topic_scores(account_id, topic_id, age_bucket, content_format,
                    window_start, window_end, score_version);
CREATE INDEX IF NOT EXISTS idx_topic_scores_ranking
    ON topic_scores(account_id, score_version, score DESC, confidence DESC);
CREATE TABLE IF NOT EXISTS topic_style_profiles (
    id TEXT PRIMARY KEY,
    topic_id TEXT NOT NULL,
    name TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'shadow',
    scope_json TEXT NOT NULL DEFAULT '{}',
    style_json TEXT NOT NULL,
    sample_article_ids_json TEXT NOT NULL DEFAULT '[]',
    sample_scores_json TEXT NOT NULL DEFAULT '[]',
    sample_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    activated_at TEXT,
    FOREIGN KEY(topic_id) REFERENCES content_topics(topic_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_topic_style_version
    ON topic_style_profiles(topic_id, version);
CREATE UNIQUE INDEX IF NOT EXISTS idx_topic_style_one_active
    ON topic_style_profiles(topic_id) WHERE status='active';
CREATE INDEX IF NOT EXISTS idx_topic_style_status
    ON topic_style_profiles(topic_id, status, version DESC);
CREATE TABLE IF NOT EXISTS evolution_style_comparisons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    evolution_run_id INTEGER NOT NULL,
    article_id INTEGER NOT NULL,
    draft_id INTEGER,
    topic_id TEXT NOT NULL,
    topic_score_id INTEGER,
    baseline_style_profile_id TEXT,
    baseline_style_json TEXT NOT NULL,
    shadow_style_profile_id TEXT NOT NULL,
    shadow_style_json TEXT NOT NULL,
    baseline_output_json TEXT NOT NULL DEFAULT '{}',
    shadow_output_json TEXT NOT NULL DEFAULT '{}',
    baseline_quality_score REAL,
    shadow_quality_score REAL,
    status TEXT NOT NULL DEFAULT 'pending',
    winner TEXT,
    baseline_error TEXT,
    shadow_error TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE(evolution_run_id, article_id),
    FOREIGN KEY(evolution_run_id) REFERENCES evolution_runs(id) ON DELETE CASCADE,
    FOREIGN KEY(article_id) REFERENCES articles(id) ON DELETE CASCADE,
    FOREIGN KEY(draft_id) REFERENCES drafts(id) ON DELETE SET NULL,
    FOREIGN KEY(shadow_style_profile_id)
      REFERENCES topic_style_profiles(id)
);
CREATE INDEX IF NOT EXISTS idx_style_comparisons_run
    ON evolution_style_comparisons(evolution_run_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_style_comparisons_shadow
    ON evolution_style_comparisons(shadow_style_profile_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_style_comparisons_topic
    ON evolution_style_comparisons(topic_id, id DESC);
CREATE TABLE IF NOT EXISTS content_metrics_daily (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    published_content_id INTEGER NOT NULL,
    stat_date TEXT NOT NULL,
    age_days INTEGER NOT NULL,
    read_user INTEGER,
    read_count INTEGER,
    share_user INTEGER,
    comment_count INTEGER,
    collection_user INTEGER,
    like_user INTEGER,
    zaikan_user INTEGER,
    read_finish_rate REAL,
    read_delivery_rate REAL,
    read_avg_activetime REAL,
    read_source_json TEXT,
    is_delay INTEGER NOT NULL DEFAULT 0,
    is_anomaly INTEGER NOT NULL DEFAULT 0,
    anomaly_reason TEXT,
    anomaly_count INTEGER NOT NULL DEFAULT 0,
    raw_hash TEXT NOT NULL,
    source TEXT NOT NULL,
    import_batch_id INTEGER,
    fetched_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    UNIQUE(published_content_id, stat_date),
    FOREIGN KEY(published_content_id)
      REFERENCES published_contents(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS metric_import_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    file_hash TEXT NOT NULL,
    filename TEXT,
    format TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    stats_json TEXT NOT NULL DEFAULT '{}',
    error TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE(account_id, file_hash)
);
CREATE TABLE IF NOT EXISTS wechat_analytics_state (
    account_id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    api_available INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    error_code INTEGER,
    available_from TEXT,
    last_attempt_at TEXT,
    last_success_at TEXT,
    last_stat_date TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS series (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    topic TEXT NOT NULL,
    lang TEXT NOT NULL DEFAULT 'zh',
    depth TEXT NOT NULL DEFAULT 'intermediate',
    parts INTEGER NOT NULL DEFAULT 5,
    style_id TEXT,
    ref_count INTEGER NOT NULL DEFAULT 5,
    engines TEXT NOT NULL DEFAULT '[]',
    knowledge_map TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    error TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS series_chapters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    series_id INTEGER NOT NULL,
    chapter_order INTEGER NOT NULL,
    title TEXT NOT NULL,
    scope TEXT,
    search_queries TEXT NOT NULL DEFAULT '[]',
    prerequisites TEXT NOT NULL DEFAULT '[]',
    preflight_hits INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    draft_id INTEGER,
    summary TEXT,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(series_id) REFERENCES series(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_series_chapters_series
    ON series_chapters(series_id, chapter_order);
"""

# 归档页按「发布时间，缺失则回退抓取时间」倒序翻页，索引必须建在同一个表达式
# 上，否则每翻一页都要把整张表排一遍。建在迁移之后：它们引用的列在很老的库
# 里可能是后补上的。
_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_articles_recency "
    "ON articles(COALESCE(published_at, fetched_at) DESC)",
    # 首列带上主题，主题筛选下的翻页同样不必重排，DISTINCT topic 也走它。
    "CREATE INDEX IF NOT EXISTS idx_articles_topic_recency "
    "ON articles(topic, COALESCE(published_at, fetched_at) DESC)",
    "CREATE INDEX IF NOT EXISTS idx_drafts_article ON drafts(article_id)",
    "CREATE INDEX IF NOT EXISTS idx_published_contents_account_date "
    "ON published_contents(account_id, ref_date DESC)",
    "CREATE INDEX IF NOT EXISTS idx_published_contents_draft "
    "ON published_contents(linked_draft_id, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_published_contents_publish "
    "ON published_contents(account_id, publish_id)",
    "CREATE INDEX IF NOT EXISTS idx_published_contents_draft_media "
    "ON published_contents(account_id, draft_media_id)",
    "CREATE INDEX IF NOT EXISTS idx_content_metrics_content_date "
    "ON content_metrics_daily(published_content_id, stat_date)",
    "CREATE INDEX IF NOT EXISTS idx_content_metrics_date "
    "ON content_metrics_daily(stat_date)",
    "CREATE INDEX IF NOT EXISTS idx_metric_imports_account "
    "ON metric_import_batches(account_id, created_at DESC)",
)


def connect(db_path: Path | str) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    publication_columns = {
        "draft_media_id": "TEXT",
        "publish_id": "TEXT",
        "publish_status": "TEXT NOT NULL DEFAULT 'unknown'",
        "publish_error": "TEXT",
        "published_at": "TEXT",
        "publish_finished_at": "TEXT",
        "publish_detail_json": "TEXT",
        "imported_body_md": "TEXT",
    }
    for column, definition in publication_columns.items():
        try:
            conn.execute(
                f"ALTER TABLE published_contents ADD COLUMN {column} {definition}")
        except sqlite3.OperationalError:
            pass
    # Migrate: add title_cn column if missing
    try:
        conn.execute("ALTER TABLE drafts ADD COLUMN title_cn TEXT")
    except sqlite3.OperationalError:
        pass  # column already exists
    # Migrate: drop platform column (no longer needed)
    try:
        conn.execute("ALTER TABLE drafts DROP COLUMN platform")
    except sqlite3.OperationalError:
        pass  # column may not exist (SQLite < 3.35 or already dropped)
    # Migrate: add score column
    try:
        conn.execute("ALTER TABLE drafts ADD COLUMN score REAL")
    except sqlite3.OperationalError:
        pass  # column already exists
    # Migrate: identify drafts generated from search-driven multi-source runs.
    try:
        conn.execute(
            "ALTER TABLE drafts ADD COLUMN origin TEXT NOT NULL DEFAULT 'rewrite'")
    except sqlite3.OperationalError:
        pass  # column already exists
    # Migrate: series created before the knowledge map existed.
    try:
        conn.execute("ALTER TABLE series ADD COLUMN knowledge_map TEXT")
    except sqlite3.OperationalError:
        pass  # column already exists
    # Migrate: search settings a single chapter needs to reproduce on a rerun.
    try:
        conn.execute(
            "ALTER TABLE series ADD COLUMN ref_count INTEGER NOT NULL DEFAULT 5")
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        conn.execute(
            "ALTER TABLE series ADD COLUMN engines TEXT NOT NULL DEFAULT '[]'")
    except sqlite3.OperationalError:
        pass  # column already exists
    # Migrate: chapters created before the outline could be reviewed.
    try:
        conn.execute(
            "ALTER TABLE series_chapters ADD COLUMN preflight_hits INTEGER")
    except sqlite3.OperationalError:
        pass  # column already exists
    # Migrate: link drafts that belong to a knowledge series. Ordering and
    # lookups run in SQL, so these two live in the table rather than the
    # markdown front-matter.
    try:
        conn.execute("ALTER TABLE drafts ADD COLUMN series_id INTEGER")
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        conn.execute("ALTER TABLE drafts ADD COLUMN series_order INTEGER")
    except sqlite3.OperationalError:
        pass  # column already exists
    # Migrate: cache whether an archived article contains video. Keep existing
    # rows NULL so the Store can lazily inspect their front-matter once.
    article_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(articles)").fetchall()
    }
    if "has_video" not in article_columns:
        conn.execute("ALTER TABLE articles ADD COLUMN has_video INTEGER")
    conn.execute("""CREATE TABLE IF NOT EXISTS draft_articles (
        draft_id INTEGER NOT NULL,
        article_id INTEGER NOT NULL,
        rank INTEGER NOT NULL DEFAULT 0,
        role TEXT NOT NULL DEFAULT 'source',
        PRIMARY KEY (draft_id, article_id),
        FOREIGN KEY(draft_id) REFERENCES drafts(id) ON DELETE CASCADE,
        FOREIGN KEY(article_id) REFERENCES articles(id) ON DELETE CASCADE
    )""")
    # Migrate: add operations table (for state that survives page refreshes)
    conn.execute("""CREATE TABLE IF NOT EXISTS operations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        op_type TEXT NOT NULL,
        target_id INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'running',
        started_at TEXT NOT NULL,
        finished_at TEXT,
        logs TEXT DEFAULT '[]',
        error TEXT,
        stats_json TEXT DEFAULT '{}'
    )""")
    # Migrate: set default github_mirror if not configured
    row = conn.execute(
        "SELECT value FROM settings WHERE key='github_mirror'"
    ).fetchone()
    if not row or not (row[0] or "").strip():
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            ("github_mirror", "https://ghproxy.net/"))
    # Migrate: set default huggingface_mirror if not configured
    row = conn.execute(
        "SELECT value FROM settings WHERE key='huggingface_mirror'"
    ).fetchone()
    if not row or not (row[0] or "").strip():
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            ("huggingface_mirror", "https://hf-mirror.com"))
    for statement in _INDEXES:
        try:
            conn.execute(statement)
        except sqlite3.OperationalError:
            pass  # table predates the columns the index reads
    conn.commit()


# ── Operations table helpers (persistent state across page refreshes) ──────

import json as _json
from datetime import datetime as _dt, timezone as _tz


def start_op(conn: sqlite3.Connection, op_type: str, target_id: int = 0) -> int:
    """Create a new operation record and return its ID."""
    now = _dt.now(_tz.utc).isoformat()
    cur = conn.execute(
        "INSERT INTO operations (op_type, target_id, started_at) VALUES (?, ?, ?)",
        (op_type, target_id, now),
    )
    conn.commit()
    return cur.lastrowid


def _op_log(conn: sqlite3.Connection, op_id: int, line: str) -> None:
    """Append a log line to an operation."""
    row = conn.execute(
        "SELECT logs FROM operations WHERE id=?", (op_id,)
    ).fetchone()
    if not row:
        return
    logs: list[str] = _json.loads(row[0] or "[]")
    logs.append(line)
    if len(logs) > 500:
        logs = logs[-500:]
    conn.execute(
        "UPDATE operations SET logs=? WHERE id=?",
        (_json.dumps(logs, ensure_ascii=False), op_id),
    )
    # Don't commit here — caller batches commits


def finish_op(conn: sqlite3.Connection, op_id: int,
              stats: dict | None = None) -> None:
    """Mark an operation as completed."""
    now = _dt.now(_tz.utc).isoformat()
    conn.execute(
        "UPDATE operations SET status='done', finished_at=?, stats_json=? WHERE id=?",
        (now, _json.dumps(stats or {}, ensure_ascii=False), op_id),
    )
    conn.commit()


def fail_op(conn: sqlite3.Connection, op_id: int, error: str) -> None:
    """Mark an operation as failed."""
    now = _dt.now(_tz.utc).isoformat()
    conn.execute(
        "UPDATE operations SET status='error', finished_at=?, error=? WHERE id=?",
        (now, error, op_id),
    )
    conn.commit()


def update_op(conn: sqlite3.Connection, op_id: int, *,
              stats: dict | None = None, target_id: int | None = None) -> None:
    assignments: list[str] = []
    params: list[object] = []
    if stats is not None:
        assignments.append("stats_json=?")
        params.append(_json.dumps(stats, ensure_ascii=False))
    if target_id is not None:
        assignments.append("target_id=?")
        params.append(target_id)
    if not assignments:
        return
    params.append(op_id)
    conn.execute(
        f"UPDATE operations SET {', '.join(assignments)} WHERE id=?", params)
    conn.commit()


def cancel_op(conn: sqlite3.Connection, op_id: int) -> None:
    now = _dt.now(_tz.utc).isoformat()
    conn.execute(
        "UPDATE operations SET status='cancelled', finished_at=?, "
        "error='cancelled' WHERE id=?",
        (now, op_id),
    )
    conn.commit()


def get_latest_op(conn: sqlite3.Connection, op_type: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM operations WHERE op_type=? ORDER BY id DESC LIMIT 1",
        (op_type,),
    ).fetchone()
    return _op_row_to_dict(row) if row else None


def get_running_ops(conn: sqlite3.Connection) -> list[dict]:
    """Return all currently running operations."""
    rows = conn.execute(
        "SELECT * FROM operations WHERE status='running' ORDER BY started_at"
    ).fetchall()
    return [_op_row_to_dict(r) for r in rows]


def recover_stale_ops(conn: sqlite3.Connection, max_age_seconds: int = 3600) -> int:
    """Mark stale running operations as failed on server startup.

    Operations that have been 'running' for longer than *max_age_seconds*
    (default 1 hour) are considered stale — the server must have crashed or
    restarted while they were in progress.  Returns the number of operations
    recovered.
    """
    from datetime import timedelta as _td
    cutoff = (_dt.now(_tz.utc) - _td(seconds=max_age_seconds)).isoformat()
    cur = conn.execute(
        "UPDATE operations SET status='error', finished_at=?, "
        "error='服务器重启时自动标记为失败' "
        "WHERE status='running' AND started_at < ?",
        (_dt.now(_tz.utc).isoformat(), cutoff),
    )
    conn.commit()
    return cur.rowcount


def get_op(conn: sqlite3.Connection, op_id: int) -> dict | None:
    """Return a single operation by ID."""
    row = conn.execute(
        "SELECT * FROM operations WHERE id=?", (op_id,)
    ).fetchone()
    return _op_row_to_dict(row) if row else None


def _op_row_to_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "type": row["op_type"],
        "target_id": row["target_id"],
        "status": row["status"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "logs": _json.loads(row["logs"] or "[]"),
        "error": row["error"],
        "stats": _json.loads(row["stats_json"] or "{}"),
    }
