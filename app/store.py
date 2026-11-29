from __future__ import annotations

import json
import sqlite3
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
import re

import frontmatter
import httpx

from app.config import Config
from app.evolution.models import MetricSnapshot, PublishedContent, WechatCapability
from app.models import Article, Draft, ArticleStatus, slugify as _slug
from app.pipeline.images import strip_image_prompts

_MD_IMG_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)")
_HTML_IMG_RE = re.compile(r'<img[^>]+src=["\']([^"\']+)["\']', re.I)
_VIDEO_PLACEHOLDER_RE = re.compile(r'\[\[(?:VID|VIDEO):\d+\]\]', re.I)


def _title_match_key(value: object) -> str:
    return re.sub(r"\s+", "", str(value or "")).casefold()


def _topic_match_key(value: object) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"\s+", "", normalized).casefold()


# Windows 不接受文件名里出现 <>:"/\|?*，也会悄悄丢掉结尾的点和空格，还留了
# 一批设备名（CON、NUL、COM1…）不许用。topic 不是我们写的——分类器给的、用户
# 加源时填的，都可能是一整个 URL，冒号一进来 mkdir 就报 WinError 267，整篇文章
# 存不下去。这里只保证「建得出来」，不追求好看。
_UNSAFE_IN_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_DEVICE_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{n}" for n in range(1, 10)),
    *(f"LPT{n}" for n in range(1, 10)),
})
# 目录名过长会顶到 Windows 的 MAX_PATH，而 topic 是 URL 时特别容易超。
_MAX_DIR_NAME = 80


def safe_dir_name(value: object, fallback: str = "uncategorized") -> str:
    """把任意字符串收拾成一个 Windows 和 POSIX 都建得出来的单层目录名。

    只剩点和空格的名字（``.``、``..``）会退回 *fallback*：那不只是难看，
    ``..`` 会把路径带出 data 目录。
    """
    name = _UNSAFE_IN_NAME.sub("_", str(value or "")).strip(" .")
    if not name:
        return fallback
    if name.split(".")[0].upper() in _WINDOWS_DEVICE_NAMES:
        name = f"_{name}"
    return name[:_MAX_DIR_NAME].strip(" .") or fallback


def _has_video(content_md: str, videos: list[str] | None = None) -> bool:
    if videos:
        return True
    content_md = content_md or ""
    if _VIDEO_PLACEHOLDER_RE.search(content_md):
        return True
    # Use the extractor's provider/extension-aware logic so maps, ads and other
    # non-video iframes do not receive a permanent video badge.
    from app.sources.extractor import _videos_from_html
    return bool(_videos_from_html(content_md))


def _cover_is_tiny(cover_name: str, images_dir: Path) -> bool:
    """Return True if the cover file exists but is too small (< 10KB)
    — likely a mock-generated placeholder that WeChat rejects."""
    p = (images_dir / cover_name).resolve()
    return p.exists() and p.stat().st_size < 10_000


def _first_body_image(body_md: str, images_dir: Path) -> str | None:
    """Extract the first image URL from markdown/HTML body and copy it to
    images_dir as a cover file.  Returns the filename (e.g. cover-xxx.jpg)
    or None."""
    # Find first image in body
    urls = _MD_IMG_RE.findall(body_md) + _HTML_IMG_RE.findall(body_md)
    src = urls[0] if urls else None
    if not src:
        return None

    # Resolve to a local file
    src_path: Path | None = None
    is_temp = False
    if "../" in src and "/media/" in src:
        # Relative path: ../../media/<hash>/img-N.jpg → data_dir/media/...
        # The draft is at data/drafts/<topic>/<file>.md
        # Going up 2 levels from there reaches data/
        src_path = Path("data") / "media" / src.split("/media/", 1)[1]
        if not src_path.exists():
            src_path = None
    elif src.startswith("/media/"):
        # /media/<hash>/img-N.jpg → data_dir/media/<hash>/img-N.jpg
        src_path = Path("data") / "media" / src[len("/media/"):].lstrip("/")
        if not src_path.exists():
            src_path = None
    elif src.startswith("/images/"):
        src_path = images_dir / src[len("/images/"):]
        if not src_path.exists():
            src_path = None
    elif src.startswith(("/videos/", "data:")):
        return None
    elif src.startswith(("http://", "https://")):
        # Download remote image
        try:
            resp = httpx.get(src, timeout=20, follow_redirects=True)
            resp.raise_for_status()
            ext = Path(urlparse(src).path).suffix or ".jpg"
            import tempfile, os
            fd, tmp = tempfile.mkstemp(suffix=ext)
            Path(tmp).write_bytes(resp.content)
            os.close(fd)
            src_path = Path(tmp)
            is_temp = True
        except Exception:
            return None
    else:
        return None

    if src_path is None or not src_path.exists():
        return None

    # Generate a unique cover name
    ext = src_path.suffix or ".jpg"
    import uuid
    name = f"cover-auto-{uuid.uuid4().hex[:8]}{ext}"
    dest = images_dir / name
    images_dir.mkdir(parents=True, exist_ok=True)
    import shutil
    shutil.copy2(str(src_path), str(dest))
    if is_temp:
        try:
            src_path.unlink()
        except OSError:
            pass
    return name


def _web_image_for_title(title: str, images_dir: Path) -> str | None:
    """Search the web for a relevant cover image when the article has none.
    Uses DuckDuckGo Images (via ddgs).  Returns the filename on success
    or None if no suitable image could be found."""
    try:
        from ddgs import DDGS
        query = f"{title} technology"
        with DDGS() as ddgs:
            results = list(ddgs.images(query, max_results=5))
    except Exception:
        return None
    if not results:
        return None
    # Try each result until one downloads successfully
    for r in results:
        img_url = r.get("image") or r.get("thumbnail")
        if not img_url:
            continue
        try:
            resp = httpx.get(img_url, timeout=15, follow_redirects=True,
                             headers={"User-Agent": "media-agent/0.1"})
            resp.raise_for_status()
            data = resp.content
            if len(data) < 2000:  # skip tiny/error images
                continue
            ext = Path(urlparse(img_url).path).suffix or ".jpg"
            import uuid
            name = f"cover-web-{uuid.uuid4().hex[:8]}{ext}"
            dest = images_dir / name
            images_dir.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            return name
        except Exception:
            continue
    return None


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


class Store:
    def __init__(self, conn: sqlite3.Connection, config: Config):
        self.conn = conn
        self.config = config

    def exists(self, fingerprint: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM articles WHERE fingerprint=?", (fingerprint,)
        ).fetchone()
        return row is not None

    def exists_by_title_source(self, title: str, source_name: str) -> bool:
        """Check if an article with the same title from the same source
        already exists — catches duplicates that differ by URL but not content."""
        row = self.conn.execute(
            "SELECT 1 FROM articles WHERE title=? AND source_name=?",
            (title, source_name),
        ).fetchone()
        return row is not None

    def _get_by_fingerprint(self, fingerprint: str):
        return self.conn.execute(
            "SELECT * FROM articles WHERE fingerprint=?", (fingerprint,)
        ).fetchone()

    def get_article_by_fingerprint(self, fingerprint: str) -> dict | None:
        row = self._get_by_fingerprint(fingerprint)
        return dict(row) if row else None

    def find_evolution_draft_by_article(self, article_id: int) -> int | None:
        row = self.conn.execute(
            """SELECT d.id FROM drafts d
               JOIN draft_articles da ON da.draft_id=d.id
               WHERE da.article_id=? AND d.origin='evolution'
               ORDER BY d.id LIMIT 1""", (article_id,),
        ).fetchone()
        return int(row["id"]) if row else None

    def save_article(self, article: Article) -> Article:
        existing = self._get_by_fingerprint(article.fingerprint())
        if existing:
            article.id = existing["id"]
            article.archive_path = existing["archive_path"]
            return article

        topic = article.topic or "uncategorized"
        topic_dir = safe_dir_name(topic)
        date = (article.published_at or article.fetched_at).strftime("%Y%m%d")
        slug = _slug(article.title)[:60]
        if slug == "untitled":
            slug = f"untitled-{article.fingerprint()[:8]}"
        rel = Path("archive") / topic_dir / f"{date}-{slug}.md"
        abs_path = self.config.data_dir / rel
        abs_path.parent.mkdir(parents=True, exist_ok=True)

        post = frontmatter.Post(article.content_md, **{
            "title": article.title,
            "url": article.url,
            "source_name": article.source_name,
            "source_type": article.source_type,
            "topic": topic,
            "published_at": _iso(article.published_at),
            "images": article.images,
            "videos": getattr(article, "videos", []) or [],
        })
        abs_path.write_text(frontmatter.dumps(post), encoding="utf-8")
        article.archive_path = str(rel).replace("\\", "/")

        cur = self.conn.execute(
            """INSERT INTO articles
            (title, url, source_name, source_type, topic, published_at,
             fetched_at, archive_path, has_video, fingerprint, status)
            VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (article.title, article.url, article.source_name, article.source_type,
             article.topic, _iso(article.published_at), _iso(article.fetched_at),
             article.archive_path,
             1 if _has_video(
                 article.content_md, getattr(article, "videos", []) or [])
             else 0,
             article.fingerprint(), ArticleStatus.ARCHIVED),
        )
        self.conn.commit()
        article.id = cur.lastrowid
        return article

    def set_topic(self, article_id: int, topic: str) -> None:
        self.conn.execute(
            "UPDATE articles SET topic=?, status=? WHERE id=?",
            (topic, ArticleStatus.CLASSIFIED, article_id))
        self.conn.commit()

    def save_draft(self, draft: Draft) -> Draft:
        # Internal cover-generation prompts are UI metadata, never article
        # content. Strip legacy blocks at the persistence boundary too.
        draft.body_md = strip_image_prompts(draft.body_md)
        topic = draft.topic or "uncategorized"
        topic_dir = safe_dir_name(topic)
        slug = _slug(draft.title_candidates[0] if draft.title_candidates
                     else "draft")[:60]
        rel = Path("drafts") / topic_dir / f"{draft.article_id}-{slug}.md"
        abs_path = self.config.data_dir / rel
        abs_path.parent.mkdir(parents=True, exist_ok=True)

        meta: dict[str, object] = {
            "title_candidates": draft.title_candidates,
            "topic": draft.topic,
            "source_url": draft.source_url,
            "source_name": draft.source_name,
            "cover_image": draft.cover_image,
            "flagged_claims": draft.flagged_claims,
            "sensitive_hits": getattr(draft, "sensitive_hits", []) or [],
            "status": draft.status,
            "origin": getattr(draft, "origin", "rewrite") or "rewrite",
        }
        if getattr(draft, "sources", None):
            meta["sources"] = draft.sources
        if getattr(draft, "citations", None):
            meta["citations"] = draft.citations
        if getattr(draft, "search_meta", None):
            meta["search_meta"] = draft.search_meta
        if getattr(draft, "series_part_label", ""):
            meta["series_part_label"] = draft.series_part_label
        if getattr(draft, "prerequisites", None):
            meta["prerequisites"] = draft.prerequisites
        if draft.title_cn:
            meta["title_cn"] = draft.title_cn
        if getattr(draft, "digest", ""):
            meta["digest"] = draft.digest
        if getattr(draft, "title_scores", None):
            meta["title_scores"] = draft.title_scores
        if draft.score is not None:
            meta["score"] = draft.score
        if getattr(draft, "evolution_run_id", None) is not None \
                and getattr(draft, "evolution_topic_id", None):
            meta["evolution"] = {
                "evolution_run_id": draft.evolution_run_id,
                "topic_id": draft.evolution_topic_id,
                "topic_score_id": getattr(draft, "topic_score_id", None),
                "style_profile_id": getattr(draft, "style_profile_id", None),
                "source_article_ids": list(
                    getattr(draft, "source_article_ids", None) or []),
                "selection_reason": getattr(draft, "selection_reason", "") or "",
            }

        # -- auto-cover: if no cover (or tiny mock placeholder < 10KB),
        #    use the first body image, then fall back to web search --
        if not draft.cover_image or _cover_is_tiny(
            draft.cover_image, self.config.images_dir):
            auto_cover = _first_body_image(
                draft.body_md, self.config.images_dir)
            if not auto_cover:
                # No body images → try web image search
                title = (draft.title_candidates[0]
                         if draft.title_candidates else "")
                auto_cover = _web_image_for_title(
                    title, self.config.images_dir)
            if auto_cover:
                draft.cover_image = auto_cover
            meta["cover_image"] = draft.cover_image

        post = frontmatter.Post(draft.body_md, **meta)
        abs_path.write_text(frontmatter.dumps(post), encoding="utf-8")
        draft.draft_path = str(rel).replace("\\", "/")

        now_iso = datetime.now(timezone.utc).isoformat()
        if getattr(draft, "id", None):
            self.conn.execute(
                """UPDATE drafts SET article_id=?, draft_path=?,
                   cover_image=?, title_cn=?, status=?, updated_at=?, score=?,
                   origin=?, series_id=?, series_order=?
                   WHERE id=?""",
                (draft.article_id, draft.draft_path,
                 draft.cover_image, draft.title_cn, draft.status,
                 now_iso, draft.score, getattr(draft, "origin", "rewrite"),
                 getattr(draft, "series_id", None),
                 getattr(draft, "series_order", None),
                 draft.id))
        else:
            cur = self.conn.execute(
                """INSERT INTO drafts
                (article_id, draft_path, cover_image, title_cn,
                 status, updated_at, score, origin, series_id, series_order)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (draft.article_id, draft.draft_path,
                 draft.cover_image, draft.title_cn, draft.status,
                 now_iso, draft.score, getattr(draft, "origin", "rewrite"),
                 getattr(draft, "series_id", None),
                 getattr(draft, "series_order", None)))
            draft.id = cur.lastrowid
        if draft.id is not None:
            self.conn.execute(
                "DELETE FROM draft_articles WHERE draft_id=?", (draft.id,))
            for index, source in enumerate(
                    getattr(draft, "sources", None) or [], 1):
                article_id = source.get("article_id") if isinstance(source, dict) else None
                if not article_id:
                    continue
                self.conn.execute(
                    """INSERT OR IGNORE INTO draft_articles
                       (draft_id, article_id, rank, role) VALUES (?, ?, ?, ?)""",
                    (draft.id, int(article_id),
                     int(source.get("rank") or index),
                     str(source.get("role") or "source")))
        if draft.id is not None \
                and getattr(draft, "evolution_run_id", None) is not None \
                and getattr(draft, "evolution_topic_id", None):
            self.save_draft_evolution(
                draft.id,
                evolution_run_id=int(draft.evolution_run_id),
                topic_id=str(draft.evolution_topic_id),
                topic_score_id=getattr(draft, "topic_score_id", None),
                style_profile_id=getattr(draft, "style_profile_id", None),
                source_article_ids=list(
                    getattr(draft, "source_article_ids", None) or []),
                selection_reason=getattr(draft, "selection_reason", "") or "",
                commit=False,
            )
        self.conn.commit()
        return draft

    def update_draft_score(self, draft_id: int, score: float) -> None:
        """Update the score for an existing draft."""
        self.conn.execute(
            "UPDATE drafts SET score=?, updated_at=? WHERE id=?",
            (score, datetime.now(timezone.utc).isoformat(), draft_id))
        self.conn.commit()
        # Also update the frontmatter in the markdown file
        row = self.get_draft(draft_id)
        if row and row["draft_path"]:
            abs_path = self.config.data_dir / row["draft_path"]
            if abs_path.exists():
                post = frontmatter.load(str(abs_path))
                post["score"] = score
                abs_path.write_text(frontmatter.dumps(post), encoding="utf-8")

    # ── knowledge series ─────────────────────────────────────────────────
    # Chapter rows are the single source of truth for a series run's progress:
    # the job outlives page refreshes and server restarts, so in-memory state
    # can only ever be a cache of these.

    def create_series(self, *, title: str, topic: str, lang: str, depth: str,
                      parts: int, style_id: str | None,
                      knowledge_map: str = "", ref_count: int = 5,
                      engines: list[str] | None = None,
                      status: str = "running") -> int:
        cur = self.conn.execute(
            """INSERT INTO series
               (title, topic, lang, depth, parts, style_id, ref_count, engines,
                knowledge_map, status, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (title, topic, lang, depth, int(parts), style_id, int(ref_count),
             json.dumps(list(engines or []), ensure_ascii=False),
             knowledge_map, status,
             datetime.now(timezone.utc).isoformat()))
        self.conn.commit()
        return int(cur.lastrowid)

    def mark_series_running(self, series_id: int) -> None:
        self.conn.execute(
            "UPDATE series SET status='running', error=NULL, finished_at=NULL"
            " WHERE id=?", (series_id,))
        self.conn.commit()

    def finish_series(self, series_id: int, status: str,
                      error: str | None = None) -> None:
        self.conn.execute(
            "UPDATE series SET status=?, error=?, finished_at=? WHERE id=?",
            (status, error, datetime.now(timezone.utc).isoformat(), series_id))
        self.conn.commit()

    def get_series(self, series_id: int):
        return self.conn.execute(
            "SELECT * FROM series WHERE id=?", (series_id,)).fetchone()

    def list_series(self, limit: int | None = None):
        sql = "SELECT * FROM series ORDER BY id DESC"
        params: list = []
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        return self.conn.execute(sql, params).fetchall()

    def latest_series(self):
        return self.conn.execute(
            "SELECT * FROM series ORDER BY id DESC LIMIT 1").fetchone()

    def add_chapters(self, series_id: int, chapters: list[dict]) -> list[int]:
        now_iso = datetime.now(timezone.utc).isoformat()
        ids: list[int] = []
        for index, chapter in enumerate(chapters, 1):
            cur = self.conn.execute(
                """INSERT INTO series_chapters
                   (series_id, chapter_order, title, scope, search_queries,
                    prerequisites, preflight_hits, status, updated_at)
                   VALUES (?,?,?,?,?,?,?,'pending',?)""",
                (series_id, index,
                 str(chapter.get("title") or f"第 {index} 章"),
                 str(chapter.get("scope") or ""),
                 json.dumps(chapter.get("search_queries") or [],
                            ensure_ascii=False),
                 json.dumps(chapter.get("prerequisites") or [],
                            ensure_ascii=False),
                 chapter.get("preflight_hits"),
                 now_iso))
            ids.append(int(cur.lastrowid))
        self.conn.commit()
        return ids

    def replace_chapters(self, series_id: int,
                         chapters: list[dict]) -> list[int]:
        """Swap in a reviewed outline, before any chapter has been written.

        Editing an outline is reordering as much as rewording, and chapter
        order is a column, so the rows are rebuilt rather than patched.
        """
        written = [row for row in self.list_chapters(series_id)
                   if row["draft_id"]]
        if written:
            raise ValueError("已经写出草稿的系列不能再改提纲")
        self.conn.execute(
            "DELETE FROM series_chapters WHERE series_id=?", (series_id,))
        self.conn.execute(
            "UPDATE series SET parts=? WHERE id=?", (len(chapters), series_id))
        return self.add_chapters(series_id, chapters)

    def list_chapters(self, series_id: int):
        return self.conn.execute(
            "SELECT * FROM series_chapters WHERE series_id=? "
            "ORDER BY chapter_order", (series_id,)).fetchall()

    def update_chapter(self, chapter_id: int, **fields) -> None:
        allowed = [key for key in ("status", "error", "draft_id", "summary")
                   if key in fields]
        if not allowed:
            return
        params = [fields[key] for key in allowed]
        params.append(datetime.now(timezone.utc).isoformat())
        params.append(chapter_id)
        self.conn.execute(
            f"UPDATE series_chapters SET {', '.join(f'{k}=?' for k in allowed)},"
            " updated_at=? WHERE id=?", params)
        self.conn.commit()

    def refresh_series_status(self, series_id: int) -> str:
        """Recompute a finished series' status from its chapter rows.

        Reruns change the picture after the run is over — a failed chapter can
        become the difference between "partial" and "done".
        """
        statuses = [row["status"] for row in self.list_chapters(series_id)]
        if not statuses:
            return "failed"
        if any(item in ("researching", "writing") for item in statuses):
            return "running"
        if not any(item == "done" for item in statuses):
            status = "failed"
        elif all(item == "done" for item in statuses):
            status = "done"
        else:
            status = "partial"
        self.finish_series(series_id, status)
        return status

    def series_source_urls(self, series_id: int,
                           exclude_draft_id: int | None = None) -> set[str]:
        """URLs the series' other chapters already cited."""
        sql = ("SELECT articles.url FROM draft_articles "
               "JOIN drafts ON drafts.id = draft_articles.draft_id "
               "JOIN articles ON articles.id = draft_articles.article_id "
               "WHERE drafts.series_id=?")
        params: list = [series_id]
        if exclude_draft_id is not None:
            sql += " AND drafts.id<>?"
            params.append(int(exclude_draft_id))
        return {row[0] for row in self.conn.execute(sql, params).fetchall()}

    def get_series_drafts(self, series_id: int):
        return self.conn.execute(
            "SELECT drafts.*, articles.title AS article_title "
            "FROM drafts LEFT JOIN articles ON articles.id = drafts.article_id "
            "WHERE drafts.series_id=? ORDER BY drafts.series_order",
            (series_id,)).fetchall()

    def article_video_flags(self, rows) -> dict[int, bool]:
        """Return video flags, lazily backfilling legacy rows in one commit."""
        flags: dict[int, bool] = {}
        updates: list[tuple[int, int]] = []
        for row in rows:
            cached = row["has_video"] if "has_video" in row.keys() else None
            if cached is None:
                meta = self.read_article_body(row["id"])
                has_video = _has_video(
                    meta.get("content_md", ""), meta.get("videos") or [])
                updates.append((1 if has_video else 0, row["id"]))
            else:
                has_video = bool(cached)
            flags[row["id"]] = has_video
        if updates:
            self.conn.executemany(
                "UPDATE articles SET has_video=? WHERE id=?", updates)
            self.conn.commit()
        return flags

    # ----- read/update helpers for the web UI -----

    def list_sources(self):
        rows = self.conn.execute(
            "SELECT DISTINCT source_name FROM articles WHERE source_name IS NOT NULL "
            "ORDER BY source_name").fetchall()
        return [r["source_name"] for r in rows]

    @staticmethod
    def _article_filter(topic: str | None,
                        source: str | None) -> tuple[str, list]:
        clauses = []
        params: list = []
        if topic:
            clauses.append("topic=?")
            params.append(topic)
        if source:
            clauses.append("source_name=?")
            params.append(source)
        return ("WHERE " + " AND ".join(clauses)) if clauses else "", params

    def list_articles(self, limit: int = 100, topic: str | None = None,
                      source: str | None = None, offset: int = 0):
        where, params = self._article_filter(topic, source)
        return self.conn.execute(
            f"SELECT * FROM articles {where} "
            "ORDER BY COALESCE(published_at, fetched_at) DESC "
            "LIMIT ? OFFSET ?",
            (*params, limit, offset)).fetchall()

    def count_articles(self, topic: str | None = None,
                       source: str | None = None) -> int:
        where, params = self._article_filter(topic, source)
        row = self.conn.execute(
            f"SELECT COUNT(*) AS n FROM articles {where}", params).fetchone()
        return int(row["n"]) if row else 0

    def get_article(self, article_id: int):
        return self.conn.execute(
            "SELECT * FROM articles WHERE id=?", (article_id,)).fetchone()

    def read_article_body(self, article_id: int) -> dict:
        """Read the archived markdown (front-matter + content) for an article."""
        row = self.get_article(article_id)
        if not row or not row["archive_path"]:
            return {}
        abs_path = self.config.data_dir / row["archive_path"]
        if not abs_path.exists():
            return {}
        post = frontmatter.load(str(abs_path))
        meta = dict(post.metadata)
        meta["content_md"] = post.content
        return meta

    def update_article_archive(self, article_id: int, content_md: str,
                               images: list[str], videos: list[str]) -> None:
        """Rewrite an archive's body + front-matter images/videos (after
        localizing media to local paths)."""
        row = self.get_article(article_id)
        if not row or not row["archive_path"]:
            return
        abs_path = self.config.data_dir / row["archive_path"]
        abs_path.parent.mkdir(parents=True, exist_ok=True)
        if abs_path.exists():
            post = frontmatter.load(str(abs_path))
            post["images"] = images
            post["videos"] = videos
            post.content = content_md
        else:
            # File missing (e.g. after refetch of a refetched article) —
            # recreate it from DB row metadata + new content.
            post = frontmatter.Post(content_md, **{
                "title": row["title"],
                "url": row["url"],
                "source_name": row["source_name"],
                "source_type": row["source_type"],
                "topic": row["topic"],
                "published_at": row["published_at"],
                "images": images,
                "videos": videos,
            })
        abs_path.write_text(frontmatter.dumps(post), encoding="utf-8")
        self.conn.execute(
            "UPDATE articles SET has_video=? WHERE id=?",
            (1 if _has_video(content_md, videos) else 0, article_id),
        )
        self.conn.commit()

    def drafts_by_article(self, article_ids=None) -> dict[int, int]:
        """Map article_id -> a draft id.

        Scoped to the articles being shown when ids are given: the archive
        page needs this for one screenful, not for every draft ever written.
        """
        if article_ids is not None:
            ids = [int(value) for value in article_ids]
            if not ids:
                return {}
            marks = ",".join("?" * len(ids))
            rows = self.conn.execute(
                f"SELECT id, article_id FROM drafts WHERE article_id IN ({marks}) "
                "ORDER BY id", ids).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT id, article_id FROM drafts ORDER BY id").fetchall()
        out: dict[int, int] = {}
        for r in rows:
            aid = r["article_id"]
            if aid not in out:
                out[aid] = r["id"]
        return out

    def get_draft_for_article(self, article_id: int):
        return self.conn.execute(
            "SELECT * FROM drafts WHERE article_id=? "
            "ORDER BY id DESC LIMIT 1", (article_id,)).fetchone()

    def delete_draft(self, draft_id: int) -> None:
        row = self.get_draft(draft_id)
        if not row:
            return
        # Commit DB delete FIRST, then clean up the file.
        # This prevents orphaned DB records (file gone but row remains)
        # when the commit fails after the file is already deleted.
        self.conn.execute("DELETE FROM drafts WHERE id=?", (draft_id,))
        self.conn.commit()
        # Best-effort file cleanup after DB record is safely removed.
        if row["draft_path"]:
            abs_path = self.config.data_dir / row["draft_path"]
            try:
                if abs_path.exists():
                    abs_path.unlink()
            except OSError:
                pass

    def delete_drafts(self, ids: list[int]) -> int:
        """Delete specific drafts (DB rows + their markdown files). Returns the
        number of drafts deleted."""
        if not ids:
            return 0
        deleted = 0
        for did in ids:
            row = self.get_draft(did)
            if not row:
                continue
            self.conn.execute("DELETE FROM drafts WHERE id=?", (did,))
            if row["draft_path"]:
                dp = self.config.data_dir / row["draft_path"]
                try:
                    if dp.exists():
                        dp.unlink()
                except OSError:
                    pass
            deleted += 1
        self.conn.commit()
        return deleted

    def delete_series(self, series_id: int) -> int:
        """Delete a knowledge series together with every draft it owns
        (DB rows + markdown files). Chapter rows cascade via the series FK.
        Returns the number of drafts deleted."""
        if self.get_series(series_id) is None:
            return 0
        draft_ids = [d["id"] for d in self.get_series_drafts(series_id)]
        deleted = self.delete_drafts(draft_ids) if draft_ids else 0
        self.conn.execute("DELETE FROM series WHERE id=?", (series_id,))
        self.conn.commit()
        return deleted

    def delete_articles(self, ids: list[int]) -> int:
        """Delete specific articles (and their dependent drafts) from the DB and
        remove their archive/draft files. Returns the number of articles deleted."""
        if not ids:
            return 0
        deleted = 0
        for aid in ids:
            art = self.get_article(aid)
            if not art:
                continue
            # Dependent drafts first (FK): remove rows + files.
            drows = self.conn.execute(
                "SELECT id, draft_path FROM drafts WHERE article_id=?",
                (aid,)).fetchall()
            for d in drows:
                self.conn.execute("DELETE FROM drafts WHERE id=?", (d["id"],))
                if d["draft_path"]:
                    dp = self.config.data_dir / d["draft_path"]
                    try:
                        if dp.exists():
                            dp.unlink()
                    except OSError:
                        pass
            self.conn.execute("DELETE FROM articles WHERE id=?", (aid,))
            if art["archive_path"]:
                ap = self.config.data_dir / art["archive_path"]
                try:
                    if ap.exists():
                        ap.unlink()
                except OSError:
                    pass
            deleted += 1
        self.conn.commit()
        return deleted

    def list_topics(self):
        rows = self.conn.execute(
            "SELECT DISTINCT topic FROM articles WHERE topic IS NOT NULL "
            "ORDER BY topic").fetchall()
        return [r["topic"] for r in rows]

    def list_drafts(self, status: str | None = None,
                    limit: int | None = None, offset: int = 0):
        sql = (
            "SELECT drafts.*, articles.published_at AS article_published_at, "
            "articles.title AS article_title, articles.url AS article_url "
            "FROM drafts "
            "LEFT JOIN articles ON articles.id = drafts.article_id"
        )
        params: list = []
        if status:
            sql += " WHERE drafts.status=?"
            params.append(status)
        sql += " ORDER BY drafts.updated_at DESC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            params.extend([int(limit), int(offset)])
        return self.conn.execute(sql, params).fetchall()

    def count_drafts(self, status: str | None = None) -> int:
        if status:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM drafts WHERE status=?", (status,)).fetchone()
        else:
            row = self.conn.execute("SELECT COUNT(*) FROM drafts").fetchone()
        return int(row[0]) if row else 0

    def get_draft(self, draft_id: int):
        return self.conn.execute(
            "SELECT * FROM drafts WHERE id=?", (draft_id,)).fetchone()

    def read_draft_body(self, draft_id: int) -> dict:
        row = self.get_draft(draft_id)
        if not row or not row["draft_path"]:
            return {}
        abs_path = self.config.data_dir / row["draft_path"]
        if not abs_path.exists():
            return {}
        post = frontmatter.load(str(abs_path))
        meta = dict(post.metadata)
        meta["body_md"] = strip_image_prompts(post.content)
        return meta

    def update_draft_body(self, draft_id: int, title_candidates: list[str],
                          body_md: str, status: str | None = None,
                          title_cn: str | None = None,
                          digest: str | None = None) -> None:
        row = self.get_draft(draft_id)
        if not row or not row["draft_path"]:
            return
        abs_path = self.config.data_dir / row["draft_path"]
        existing = frontmatter.load(str(abs_path)) if abs_path.exists() else \
            frontmatter.Post("")
        meta = dict(existing.metadata)
        meta["title_candidates"] = title_candidates
        # Scores are matched to candidates by their text, so an edited or
        # deleted candidate leaves an entry pointing at a title nobody can see.
        scores = meta.get("title_scores")
        if isinstance(scores, list):
            kept = [s for s in scores if isinstance(s, dict)
                    and s.get("title") in title_candidates]
            if kept:
                meta["title_scores"] = kept
            else:
                meta.pop("title_scores", None)
        if title_cn is not None:
            if title_cn:
                meta["title_cn"] = title_cn
            else:
                meta.pop("title_cn", None)
        if digest is not None:
            if digest:
                meta["digest"] = digest
            else:
                meta.pop("digest", None)
        new_status = status or meta.get("status") or row["status"]
        meta["status"] = new_status
        post = frontmatter.Post(strip_image_prompts(body_md), **meta)
        abs_path.parent.mkdir(parents=True, exist_ok=True)
        abs_path.write_text(frontmatter.dumps(post), encoding="utf-8")
        if title_cn is not None:
            self.conn.execute(
                "UPDATE drafts SET status=?, title_cn=?, updated_at=? WHERE id=?",
                (new_status, title_cn or None,
                 datetime.now(timezone.utc).isoformat(), draft_id))
        else:
            self.conn.execute(
                "UPDATE drafts SET status=?, updated_at=? WHERE id=?",
                (new_status,
                 datetime.now(timezone.utc).isoformat(), draft_id))
        self.conn.commit()

    def set_draft_status(self, draft_id: int, status: str) -> None:
        self.conn.execute(
            "UPDATE drafts SET status=?, updated_at=? WHERE id=?",
            (status, datetime.now(timezone.utc).isoformat(), draft_id))
        self.conn.commit()

    def set_draft_cover(self, draft_id: int, cover_image: str | None) -> None:
        self.conn.execute(
            "UPDATE drafts SET cover_image=?, updated_at=? WHERE id=?",
            (cover_image, datetime.now(timezone.utc).isoformat(), draft_id))
        self.conn.commit()
        row = self.get_draft(draft_id)
        if row and row["draft_path"]:
            abs_path = self.config.data_dir / row["draft_path"]
            if abs_path.exists():
                post = frontmatter.load(str(abs_path))
                post["cover_image"] = cover_image
                abs_path.write_text(frontmatter.dumps(post), encoding="utf-8")

    def record_run(self) -> int:
        cur = self.conn.execute(
            "INSERT INTO runs (started_at, status) VALUES (?, 'running')",
            (datetime.now(timezone.utc).isoformat(),))
        self.conn.commit()
        return cur.lastrowid

    def finish_run(self, run_id: int, stats_json: str,
                   status: str = "done") -> None:
        self.conn.execute(
            "UPDATE runs SET finished_at=?, stats_json=?, status=? WHERE id=?",
            (datetime.now(timezone.utc).isoformat(), stats_json, status, run_id))
        self.conn.commit()

    def list_runs(self, limit: int = 20):
        return self.conn.execute(
            "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?",
            (limit,)).fetchall()

    def create_evolution_run(self, *, mode: str, request: dict | None = None,
                             score_version: str = "1") -> int:
        if mode not in {"dry_run", "execute"}:
            raise ValueError("进化运行模式无效")
        cur = self.conn.execute(
            """INSERT INTO evolution_runs
               (mode, status, stage, score_version, started_at, request_json)
               VALUES (?, 'pending', 'pending', ?, ?, ?)""",
            (mode, score_version, datetime.now(timezone.utc).isoformat(),
             json.dumps(request or {}, ensure_ascii=False, allow_nan=False)),
        )
        self.conn.commit()
        return cur.lastrowid

    def claim_evolution_run(self, run_id: int) -> bool:
        try:
            cur = self.conn.execute(
                """UPDATE evolution_runs
                   SET status='running', stage='starting',
                       started_at=COALESCE(started_at, ?)
                   WHERE id=? AND status='pending'
                   AND NOT EXISTS (
                       SELECT 1 FROM evolution_runs WHERE status='running')""",
                (datetime.now(timezone.utc).isoformat(), run_id),
            )
        except sqlite3.IntegrityError:
            self.conn.rollback()
            return False
        self.conn.commit()
        return cur.rowcount == 1

    def update_evolution_run(
            self, run_id: int, *, stage: str | None = None,
            current: int | None = None, total: int | None = None,
            status: str | None = None, error: str | None = None,
            cancel_requested: bool | None = None,
            scores: dict | None = None, selection: list[dict] | None = None,
            sources: dict | None = None, articles: list[dict] | None = None,
            styles: dict | None = None, stats: dict | None = None,
            logs: list[dict] | None = None) -> None:
        values = {
            "stage": stage,
            "current": current,
            "total": total,
            "status": status,
            "error": error,
            "cancel_requested": int(cancel_requested)
            if cancel_requested is not None else None,
            "scores_json": json.dumps(scores, ensure_ascii=False, allow_nan=False)
            if scores is not None else None,
            "selection_json": json.dumps(
                selection, ensure_ascii=False, allow_nan=False)
            if selection is not None else None,
            "sources_json": json.dumps(sources, ensure_ascii=False, allow_nan=False)
            if sources is not None else None,
            "articles_json": json.dumps(
                articles, ensure_ascii=False, allow_nan=False)
            if articles is not None else None,
            "styles_json": json.dumps(styles, ensure_ascii=False, allow_nan=False)
            if styles is not None else None,
            "stats_json": json.dumps(stats, ensure_ascii=False, allow_nan=False)
            if stats is not None else None,
            "logs_json": json.dumps(logs, ensure_ascii=False, allow_nan=False)
            if logs is not None else None,
        }
        assignments = [f"{key}=?" for key, value in values.items()
                       if value is not None]
        params = [value for value in values.values() if value is not None]
        if not assignments:
            return
        params.append(run_id)
        self.conn.execute(
            f"UPDATE evolution_runs SET {', '.join(assignments)} WHERE id=?",
            params,
        )
        self.conn.commit()

    def finish_evolution_run(
            self, run_id: int, *, status: str, stats: dict | None = None,
            articles: list[dict] | None = None, styles: dict | None = None,
            sources: dict | None = None, error: str | None = None,
            logs: list[dict] | None = None) -> None:
        if status not in {"completed", "cancelled", "failed", "interrupted"}:
            raise ValueError("进化运行最终状态无效")
        values = {
            "status": status,
            "stage": "done" if status == "completed" else status,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "error": error,
            "stats_json": json.dumps(stats or {}, ensure_ascii=False, allow_nan=False),
            "articles_json": json.dumps(
                articles or [], ensure_ascii=False, allow_nan=False),
            "styles_json": json.dumps(styles or {}, ensure_ascii=False, allow_nan=False),
            "sources_json": json.dumps(sources or {}, ensure_ascii=False, allow_nan=False),
            "logs_json": json.dumps(logs or [], ensure_ascii=False, allow_nan=False),
        }
        self.conn.execute(
            """UPDATE evolution_runs SET status=?, stage=?, finished_at=?,
               error=?, stats_json=?, articles_json=?, styles_json=?,
               sources_json=?, logs_json=? WHERE id=?""",
            (*values.values(), run_id),
        )
        self.conn.commit()

    def request_evolution_stop(self, run_id: int) -> bool:
        cur = self.conn.execute(
            """UPDATE evolution_runs SET cancel_requested=1
               WHERE id=? AND status IN ('pending', 'running')
               AND cancel_requested=0""", (run_id,),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def evolution_run_stop_requested(self, run_id: int) -> bool:
        row = self.conn.execute(
            "SELECT cancel_requested FROM evolution_runs WHERE id=?", (run_id,),
        ).fetchone()
        return bool(row and row["cancel_requested"])

    @staticmethod
    def evolution_run_dict(row) -> dict | None:
        if row is None:
            return None
        data = dict(row)
        for key in (
                "request", "scores", "selection", "sources", "articles",
                "styles", "stats", "logs"):
            source = f"{key}_json"
            default = [] if key in {"selection", "articles", "logs"} else {}
            data[key] = json.loads(data.pop(source) or json.dumps(default))
        data["cancel_requested"] = bool(data["cancel_requested"])
        return data

    def get_evolution_run(self, run_id: int) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM evolution_runs WHERE id=?", (run_id,),
        ).fetchone()
        return self.evolution_run_dict(row)

    def get_latest_evolution_run(self) -> dict | None:
        row = self.conn.execute(
            """SELECT * FROM evolution_runs
               ORDER BY CASE status WHEN 'running' THEN 0
                                    WHEN 'pending' THEN 1 ELSE 2 END,
                        id DESC LIMIT 1"""
        ).fetchone()
        return self.evolution_run_dict(row)

    def list_evolution_runs(self, limit: int = 20) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM evolution_runs ORDER BY id DESC LIMIT ?",
            (max(1, min(int(limit), 100)),),
        ).fetchall()
        return [self.evolution_run_dict(row) for row in rows]

    @staticmethod
    def evolution_task_dict(row) -> dict | None:
        if row is None:
            return None
        data = dict(row)
        data["request"] = json.loads(data.pop("request_json") or "{}")
        data["result"] = json.loads(data.pop("result_json") or "{}")
        return data

    def get_evolution_task(self, task_id: int) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM evolution_task_runs WHERE id=?", (task_id,),
        ).fetchone()
        return self.evolution_task_dict(row)

    def get_evolution_task_by_cycle(self, kind: str, cycle_key: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM evolution_task_runs WHERE kind=? AND cycle_key=?",
            (kind, cycle_key),
        ).fetchone()
        return self.evolution_task_dict(row)

    def list_evolution_tasks(self, *, kind: str | None = None,
                             limit: int = 50) -> list[dict]:
        sql = "SELECT * FROM evolution_task_runs"
        params: list[object] = []
        if kind:
            sql += " WHERE kind=?"
            params.append(kind)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 200)))
        return [
            self.evolution_task_dict(row)
            for row in self.conn.execute(sql, params)
        ]

    def get_latest_evolution_task(self, kind: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM evolution_task_runs WHERE kind=? "
            "ORDER BY id DESC LIMIT 1", (kind,),
        ).fetchone()
        return self.evolution_task_dict(row)

    def claim_evolution_task(
            self, *, kind: str, trigger: str, cycle_key: str,
            request: dict | None = None, lease_token: str) -> tuple[bool, dict, str]:
        now = datetime.now(timezone.utc).isoformat()
        payload = json.dumps(request or {}, ensure_ascii=False, allow_nan=False)
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            self.conn.execute(
                """INSERT INTO evolution_task_runs
                   (kind, trigger, cycle_key, status, stage, request_json,
                    created_at, updated_at)
                   VALUES (?,?,?,'pending','pending',?,?,?)
                   ON CONFLICT(kind, cycle_key) DO NOTHING""",
                (kind, trigger, cycle_key, payload, now, now),
            )
            row = self.conn.execute(
                "SELECT * FROM evolution_task_runs WHERE kind=? AND cycle_key=?",
                (kind, cycle_key),
            ).fetchone()
            if row["status"] == "running":
                self.conn.commit()
                return False, self.evolution_task_dict(row), "running"
            if row["status"] == "completed":
                self.conn.commit()
                return False, self.evolution_task_dict(row), "completed"
            self.conn.execute(
                """UPDATE evolution_task_runs
                   SET status='running', stage='starting', trigger=?,
                       lease_token=?, started_at=?, finished_at=NULL,
                       error=NULL, result_json='{}', request_json=?,
                       current=0, total=0, updated_at=?
                   WHERE id=?""",
                (trigger, lease_token, now, payload, now, row["id"]),
            )
            claimed = self.conn.execute(
                "SELECT * FROM evolution_task_runs WHERE id=?", (row["id"],),
            ).fetchone()
            self.conn.commit()
            return True, self.evolution_task_dict(claimed), ""
        except sqlite3.IntegrityError:
            self.conn.rollback()
            return False, {}, "running"

    def update_evolution_task_progress(
            self, task_id: int, *, stage: str, current: int = 0,
            total: int = 0) -> None:
        self.conn.execute(
            """UPDATE evolution_task_runs
               SET stage=?, current=?, total=?, updated_at=? WHERE id=?""",
            (stage, max(0, int(current)), max(0, int(total)),
             datetime.now(timezone.utc).isoformat(), task_id),
        )
        self.conn.commit()

    def finish_evolution_task(
            self, task_id: int, *, lease_token: str, status: str,
            result: dict | None = None, error: str | None = None,
            stage: str | None = None) -> bool:
        if status not in {"completed", "failed", "skipped", "cancelled", "interrupted"}:
            raise ValueError("进化任务最终状态无效")
        now = datetime.now(timezone.utc).isoformat()
        cur = self.conn.execute(
            """UPDATE evolution_task_runs
               SET status=?, stage=?, finished_at=?, error=?, result_json=?,
                   lease_token=NULL, updated_at=?
               WHERE id=? AND status='running' AND lease_token=?""",
            (status, stage or ("done" if status == "completed" else status),
             now, error,
             json.dumps(result or {}, ensure_ascii=False, allow_nan=False),
             now, task_id, lease_token),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def skip_evolution_task(
            self, *, kind: str, cycle_key: str, trigger: str,
            request: dict | None = None, error: str) -> dict:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """INSERT INTO evolution_task_runs
               (kind, trigger, cycle_key, status, stage, error, request_json,
                created_at, updated_at, finished_at)
               VALUES (?,?,?,'skipped','skipped',?,?,?,?,?)
               ON CONFLICT(kind, cycle_key) DO UPDATE SET
                   status='skipped', stage='skipped', error=excluded.error,
                   trigger=excluded.trigger, request_json=excluded.request_json,
                   finished_at=excluded.finished_at, updated_at=excluded.updated_at
               WHERE evolution_task_runs.status NOT IN ('running','completed')""",
            (kind, trigger, cycle_key, error,
             json.dumps(request or {}, ensure_ascii=False, allow_nan=False),
             now, now, now),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT * FROM evolution_task_runs WHERE kind=? AND cycle_key=?",
            (kind, cycle_key),
        ).fetchone()
        return self.evolution_task_dict(row)

    def recover_interrupted_evolution_tasks(self) -> int:
        now = datetime.now(timezone.utc).isoformat()
        cur = self.conn.execute(
            """UPDATE evolution_task_runs
               SET status='interrupted', stage='interrupted', error=?,
                   lease_token=NULL, finished_at=?, updated_at=?
               WHERE status='running'""",
            ("服务重启时进化任务被中断", now, now),
        )
        self.conn.commit()
        return cur.rowcount

    def list_evolution_drafts(self, limit: int = 50) -> list[dict]:
        rows = self.conn.execute(
            """SELECT d.id, d.title_cn, d.status, d.updated_at, d.draft_path,
                      a.title AS article_title, a.url AS article_url,
                      e.topic_id, e.evolution_run_id, e.style_profile_id,
                      e.selection_reason
               FROM draft_evolution e
               JOIN drafts d ON d.id=e.draft_id
               LEFT JOIN articles a ON a.id=d.article_id
               ORDER BY d.updated_at DESC LIMIT ?""",
            (max(1, min(int(limit), 200)),),
        ).fetchall()
        return [dict(row) for row in rows]

    def recover_interrupted_evolution_runs(self) -> int:
        rows = self.conn.execute(
            "SELECT id, logs_json FROM evolution_runs "
            "WHERE status IN ('pending','running')"
        ).fetchall()
        if not rows:
            return 0
        now = datetime.now(timezone.utc).isoformat()
        for row in rows:
            logs = json.loads(row["logs_json"] or "[]")
            logs.append({
                "timestamp": now, "stage": "recovery",
                "detail": "服务重启，运行已中断且不会自动继续",
            })
            self.conn.execute(
                """UPDATE evolution_runs SET status='interrupted',
                   stage='interrupted', finished_at=?, cancel_requested=0,
                   error=?, logs_json=? WHERE id=?""",
                (now, "服务重启时进化运行被中断", json.dumps(
                    logs[-500:], ensure_ascii=False), row["id"]),
            )
        self.conn.commit()
        return len(rows)

    def dashboard_stats(self) -> dict:
        articles = self.conn.execute(
            "SELECT COUNT(*) AS c FROM articles").fetchone()["c"]
        drafts = self.conn.execute(
            "SELECT COUNT(*) AS c FROM drafts").fetchone()["c"]
        runs = self.conn.execute(
            "SELECT COUNT(*) AS c FROM runs").fetchone()["c"]
        return {"articles": articles, "drafts": drafts, "runs": runs}

    def get_setting(self, key: str, default=None):
        row = self.conn.execute(
            "SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value))
        self.conn.commit()

    def set_settings(self, values: dict[str, str]) -> None:
        try:
            self.conn.executemany(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                [(str(key), str(value)) for key, value in values.items()],
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def delete_setting(self, key: str) -> None:
        self.conn.execute("DELETE FROM settings WHERE key=?", (key,))
        self.conn.commit()

    # ── WeChat analytics and imported performance data ──────────────────

    def upsert_published_content(self, content: PublishedContent, *,
                                 commit: bool = True) -> tuple[int, bool]:
        from app.evolution.identity import canonical_content_url

        account_id = (content.account_id or "").strip()
        if not account_id:
            raise ValueError("账号 ID 不能为空")
        now = datetime.now(timezone.utc).isoformat()
        msgid = (content.msgid or "").strip() or None
        url = canonical_content_url(content.content_url)
        publish_id = (content.publish_id or "").strip() or None
        draft_media_id = (content.draft_media_id or "").strip() or None
        existing = None
        if content.id is not None:
            existing = self.get_published_content(int(content.id))
            if not existing or existing["account_id"] != account_id:
                raise ValueError("发布档案不存在或账号不匹配")
            conflicts = []
            params: list[object] = [account_id]
            if msgid:
                conflicts.append("msgid=?")
                params.append(msgid)
            if url:
                conflicts.append("content_url=?")
                params.append(url)
            if conflicts:
                params.append(int(content.id))
                rows = self.conn.execute(
                    "SELECT * FROM published_contents WHERE account_id=? AND "
                    f"({' OR '.join(conflicts)}) AND id<>?",
                    params,
                ).fetchall()
                if len(rows) > 1:
                    raise ValueError("msgid 和永久链接分别匹配到了不同文章")
                if rows:
                    raise ValueError("发布档案与现有文章身份冲突")
        else:
            clauses = []
            params = [account_id]
            if msgid:
                clauses.append("msgid=?")
                params.append(msgid)
            if url:
                clauses.append("content_url=?")
                params.append(url)
            if not clauses:
                if publish_id:
                    clauses.append("publish_id=?")
                    params.append(publish_id)
                elif draft_media_id:
                    clauses.append("draft_media_id=?")
                    params.append(draft_media_id)
            rows = self.conn.execute(
                f"SELECT * FROM published_contents WHERE account_id=? AND ({' OR '.join(clauses)})",
                params,
            ).fetchall() if clauses else []
            if len(rows) > 1:
                raise ValueError("msgid 和永久链接分别匹配到了不同文章")
            existing = rows[0] if rows else None
        if existing:
            if msgid and existing["msgid"] and existing["msgid"] != msgid:
                raise ValueError("永久链接已关联到其他 msgid")
            if url and existing["content_url"] \
                    and canonical_content_url(existing["content_url"]) != url:
                raise ValueError("msgid 已关联其他永久链接")
            source = "official" if content.source == "official" else (
                existing["source"] or content.source)
            if existing["source"] == "import" and content.source == "system":
                source = "system"
            publish_status = content.publish_status
            if publish_status == "unknown":
                publish_status = existing["publish_status"] or "unknown"
            values = (
                msgid or existing["msgid"],
                content.msg_data_id or existing["msg_data_id"],
                content.article_index if content.article_index is not None
                else existing["article_index"],
                content.article_id or existing["article_id"],
                url or existing["content_url"],
                content.title or existing["title"],
                content.ref_date.isoformat() if content.ref_date
                else existing["ref_date"],
                content.linked_draft_id if content.linked_draft_id is not None
                else existing["linked_draft_id"],
                content.published_title_hash or existing["published_title_hash"],
                content.published_body_hash or existing["published_body_hash"],
                source,
                draft_media_id or existing["draft_media_id"],
                publish_id or existing["publish_id"],
                publish_status,
                content.publish_error if content.publish_error is not None
                else existing["publish_error"],
                content.published_at.isoformat() if content.published_at
                else existing["published_at"],
                content.publish_finished_at.isoformat()
                if content.publish_finished_at else existing["publish_finished_at"],
                json.dumps(content.publish_detail, ensure_ascii=False, sort_keys=True)
                if content.publish_detail is not None else existing["publish_detail_json"],
                content.imported_body_md if content.imported_body_md is not None
                else existing["imported_body_md"],
                now,
                existing["id"],
            )
            self.conn.execute(
                """UPDATE published_contents SET
                   msgid=?, msg_data_id=?, article_index=?, article_id=?,
                   content_url=?, title=?, ref_date=?, linked_draft_id=?,
                   published_title_hash=?, published_body_hash=?, source=?,
                   draft_media_id=?, publish_id=?, publish_status=?, publish_error=?,
                   published_at=?, publish_finished_at=?, publish_detail_json=?,
                   imported_body_md=?, updated_at=? WHERE id=?""",
                values,
            )
            content_id = int(existing["id"])
            created = False
        else:
            cur = self.conn.execute(
                """INSERT INTO published_contents
                   (account_id, msgid, msg_data_id, article_index, article_id,
                    content_url, title, ref_date, linked_draft_id,
                    published_title_hash, published_body_hash, source,
                    draft_media_id, publish_id, publish_status, publish_error,
                    published_at, publish_finished_at, publish_detail_json,
                    imported_body_md, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    account_id, msgid, content.msg_data_id,
                    content.article_index, content.article_id, url, content.title,
                    content.ref_date.isoformat() if content.ref_date else None,
                    content.linked_draft_id, content.published_title_hash,
                    content.published_body_hash, content.source,
                    draft_media_id, publish_id, content.publish_status,
                    content.publish_error,
                    content.published_at.isoformat() if content.published_at else None,
                    content.publish_finished_at.isoformat()
                    if content.publish_finished_at else None,
                    json.dumps(content.publish_detail, ensure_ascii=False, sort_keys=True)
                    if content.publish_detail is not None else None,
                    content.imported_body_md,
                    now, now,
                ),
            )
            content_id = int(cur.lastrowid)
            created = True
        self._refresh_published_content_candidates(content_id)
        if commit:
            self.conn.commit()
        return content_id, created

    def upsert_published_contents_batch(
            self, contents: list[PublishedContent]) -> list[int]:
        try:
            content_ids = [
                self.upsert_published_content(content, commit=False)[0]
                for content in contents
            ]
            self.conn.commit()
            return content_ids
        except Exception:
            self.conn.rollback()
            raise

    def _refresh_published_content_candidates(self, content_id: int) -> None:
        row = self.get_published_content(content_id)
        if not row:
            return
        if row["linked_draft_id"]:
            self.conn.execute(
                "DELETE FROM published_content_draft_candidates "
                "WHERE published_content_id=?", (content_id,))
            return
        title_key = _title_match_key(row["title"])
        if not title_key:
            return
        matched: list[int] = []
        for draft in self.list_drafts(limit=1000):
            body = self.read_draft_body(int(draft["id"]))
            titles = list(body.get("title_candidates") or [])
            if body.get("title_cn"):
                titles.append(body["title_cn"])
            if title_key not in {_title_match_key(title) for title in titles}:
                continue
            draft_id = int(draft["id"])
            matched.append(draft_id)
            self.conn.execute(
                """INSERT OR IGNORE INTO published_content_draft_candidates
                   (published_content_id, draft_id, reason, status, created_at)
                   VALUES (?,?,?,?,?)""",
                (content_id, draft_id, "title_exact", "pending",
                 datetime.now(timezone.utc).isoformat()),
            )
        if matched:
            placeholders = ",".join("?" for _ in matched)
            self.conn.execute(
                "DELETE FROM published_content_draft_candidates "
                "WHERE published_content_id=? AND draft_id NOT IN "
                f"({placeholders})",
                (content_id, *matched),
            )
        else:
            self.conn.execute(
                "DELETE FROM published_content_draft_candidates "
                "WHERE published_content_id=?", (content_id,))

    def upsert_metric_snapshot(self, snapshot: MetricSnapshot):
        from app.evolution.models import MetricWriteResult

        now = datetime.now(timezone.utc)
        fetched_at = snapshot.fetched_at or now
        existing = self.conn.execute(
            "SELECT * FROM content_metrics_daily "
            "WHERE published_content_id=? AND stat_date=?",
            (snapshot.published_content_id, snapshot.stat_date.isoformat()),
        ).fetchone()
        if existing and existing["source"] == "official" and snapshot.source != "official":
            return MetricWriteResult(
                "ignored", int(existing["id"]), snapshot.published_content_id)
        if existing and existing["raw_hash"] == snapshot.raw_hash \
                and not (snapshot.source == "official" and existing["source"] != "official"):
            self.conn.execute(
                """UPDATE content_metrics_daily SET last_seen_at=?, is_anomaly=0,
                   anomaly_reason=NULL WHERE id=?""",
                (now.isoformat(), existing["id"]),
            )
            self.conn.commit()
            return MetricWriteResult(
                "unchanged", int(existing["id"]), snapshot.published_content_id)

        decreased: list[str] = []
        for field in ("read_user", "read_count", "share_user", "comment_count",
                      "collection_user", "like_user", "zaikan_user"):
            old_value = existing[field] if existing else None
            new_value = getattr(snapshot, field)
            if old_value is not None and new_value is not None and new_value < old_value:
                decreased.append(field)
        official_overrides_import = bool(
            existing and snapshot.source == "official" and existing["source"] != "official")
        if existing and decreased and not official_overrides_import:
            reason = "累计指标下降：" + "、".join(decreased)
            self.conn.execute(
                """UPDATE content_metrics_daily SET is_anomaly=1,
                   anomaly_reason=?, anomaly_count=anomaly_count+1,
                   last_seen_at=? WHERE id=?""",
                (reason, now.isoformat(), existing["id"]),
            )
            self.conn.commit()
            return MetricWriteResult(
                "anomaly", int(existing["id"]), snapshot.published_content_id)
        if official_overrides_import:
            decreased = []

        read_source_json = (
            json.dumps(snapshot.read_source, ensure_ascii=False, sort_keys=True)
            if snapshot.read_source is not None else None)
        values = (
            snapshot.age_days, snapshot.read_user, snapshot.read_count,
            snapshot.share_user, snapshot.comment_count, snapshot.collection_user,
            snapshot.like_user, snapshot.zaikan_user, snapshot.read_finish_rate,
            snapshot.read_delivery_rate, snapshot.read_avg_activetime,
            read_source_json, 1 if snapshot.is_delay else 0,
            1 if decreased else 0,
            "累计指标下降：" + "、".join(decreased) if decreased else None,
            (existing["anomaly_count"] if existing else 0),
            snapshot.raw_hash, snapshot.source, snapshot.import_batch_id,
            fetched_at.isoformat(), now.isoformat(),
        )
        if existing:
            self.conn.execute(
                """UPDATE content_metrics_daily SET
                   age_days=?, read_user=?, read_count=?, share_user=?,
                   comment_count=?, collection_user=?, like_user=?, zaikan_user=?,
                   read_finish_rate=?, read_delivery_rate=?, read_avg_activetime=?,
                   read_source_json=?, is_delay=?, is_anomaly=?, anomaly_reason=?,
                   anomaly_count=?, raw_hash=?, source=?, import_batch_id=?,
                   fetched_at=?, last_seen_at=? WHERE id=?""",
                (*values, existing["id"]),
            )
            self.conn.commit()
            return MetricWriteResult(
                "updated", int(existing["id"]), snapshot.published_content_id)
        cur = self.conn.execute(
            """INSERT INTO content_metrics_daily
               (published_content_id, stat_date, age_days, read_user, read_count,
                share_user, comment_count, collection_user, like_user, zaikan_user,
                read_finish_rate, read_delivery_rate, read_avg_activetime,
                read_source_json, is_delay, is_anomaly, anomaly_reason,
                anomaly_count, raw_hash, source, import_batch_id, fetched_at,
                last_seen_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                snapshot.published_content_id, snapshot.stat_date.isoformat(),
                *values,
            ),
        )
        self.conn.commit()
        return MetricWriteResult(
            "inserted", int(cur.lastrowid), snapshot.published_content_id)

    def get_published_content(self, content_id: int):
        return self.conn.execute(
            "SELECT * FROM published_contents WHERE id=?", (content_id,)
        ).fetchone()

    def list_published_contents(self, account_id: str | None = None,
                                limit: int = 200):
        sql = "SELECT * FROM published_contents"
        params: list[object] = []
        if account_id:
            sql += " WHERE account_id=?"
            params.append(account_id)
        sql += " ORDER BY COALESCE(ref_date, created_at) DESC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        return self.conn.execute(sql, params).fetchall()

    def get_latest_wechat_publication(self, draft_id: int):
        return self.conn.execute(
            "SELECT * FROM published_contents WHERE linked_draft_id=? "
            "ORDER BY id DESC LIMIT 1", (int(draft_id),)
        ).fetchone()

    def list_published_content_candidates(self, content_id: int):
        return self.conn.execute(
            """SELECT c.published_content_id, c.draft_id, c.reason, c.status,
                      c.created_at, d.title_cn, d.status AS draft_status,
                      d.updated_at AS draft_updated_at
               FROM published_content_draft_candidates c
               JOIN drafts d ON d.id=c.draft_id
               WHERE c.published_content_id=?
               ORDER BY d.updated_at DESC, d.id DESC""",
            (int(content_id),),
        ).fetchall()

    def list_unmatched_published_contents(self, *, account_id: str | None = None,
                                          limit: int = 200):
        sql = (
            "SELECT p.* FROM published_contents p "
            "LEFT JOIN drafts d ON d.id=p.linked_draft_id "
            "WHERE p.linked_draft_id IS NULL OR d.id IS NULL"
        )
        params: list[object] = []
        if account_id:
            sql += " AND p.account_id=?"
            params.append(account_id)
        sql += " ORDER BY COALESCE(p.ref_date, p.created_at) DESC, p.id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        return self.conn.execute(sql, params).fetchall()

    def list_metric_snapshots(self, *, account_id: str | None = None,
                              published_content_id: int | None = None,
                              start_date: str | None = None,
                              end_date: str | None = None,
                              limit: int = 200):
        sql = (
            "SELECT m.*, p.account_id, p.msgid, p.content_url, p.title, "
            "p.ref_date, p.linked_draft_id FROM content_metrics_daily m "
            "JOIN published_contents p ON p.id=m.published_content_id"
        )
        clauses = []
        params: list[object] = []
        if account_id:
            clauses.append("p.account_id=?")
            params.append(account_id)
        if published_content_id is not None:
            clauses.append("m.published_content_id=?")
            params.append(published_content_id)
        if start_date:
            clauses.append("m.stat_date>=?")
            params.append(start_date)
        if end_date:
            clauses.append("m.stat_date<=?")
            params.append(end_date)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY m.stat_date DESC, m.published_content_id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 1000)))
        return [self._metric_row_to_dict(row) for row in self.conn.execute(sql, params)]

    def metrics_overview(self, account_id: str | None = None) -> dict:
        where = " WHERE account_id=?" if account_id else ""
        params = (account_id,) if account_id else ()
        contents = self.conn.execute(
            "SELECT COUNT(*) FROM published_contents" + where, params
        ).fetchone()[0]
        if account_id:
            snapshots = self.conn.execute(
                "SELECT COUNT(*) FROM content_metrics_daily m "
                "JOIN published_contents p ON p.id=m.published_content_id "
                "WHERE p.account_id=?", (account_id,)
            ).fetchone()[0]
            anomalies = self.conn.execute(
                "SELECT COUNT(*) FROM content_metrics_daily m "
                "JOIN published_contents p ON p.id=m.published_content_id "
                "WHERE p.account_id=? AND m.is_anomaly=1", (account_id,)
            ).fetchone()[0]
            latest = self.conn.execute(
                "SELECT MAX(m.stat_date) FROM content_metrics_daily m "
                "JOIN published_contents p ON p.id=m.published_content_id "
                "WHERE p.account_id=?", (account_id,)
            ).fetchone()[0]
        else:
            snapshots = self.conn.execute(
                "SELECT COUNT(*) FROM content_metrics_daily").fetchone()[0]
            anomalies = self.conn.execute(
                "SELECT COUNT(*) FROM content_metrics_daily WHERE is_anomaly=1"
            ).fetchone()[0]
            latest = self.conn.execute(
                "SELECT MAX(stat_date) FROM content_metrics_daily").fetchone()[0]
        return {
            "articles": int(contents), "snapshots": int(snapshots),
            "anomalies": int(anomalies), "latest_stat_date": latest,
        }

    def create_metric_import_batch(self, *, account_id: str, file_hash: str,
                                   filename: str, format: str) -> int:
        cur = self.conn.execute(
            """INSERT INTO metric_import_batches
               (account_id, file_hash, filename, format, created_at)
               VALUES (?,?,?,?,?)""",
            (account_id, file_hash, filename, format,
             datetime.now(timezone.utc).isoformat()),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_metric_import_batch(self, account_id: str, file_hash: str):
        return self.conn.execute(
            "SELECT * FROM metric_import_batches WHERE account_id=? AND file_hash=?",
            (account_id, file_hash),
        ).fetchone()

    def get_latest_metric_import(self, account_id: str | None = None):
        if account_id:
            return self.conn.execute(
                "SELECT * FROM metric_import_batches WHERE account_id=? "
                "ORDER BY id DESC LIMIT 1", (account_id,)
            ).fetchone()
        return self.conn.execute(
            "SELECT * FROM metric_import_batches ORDER BY id DESC LIMIT 1"
        ).fetchone()

    def finish_metric_import_batch(self, batch_id: int, *,
                                   stats: dict | None = None,
                                   error: str | None = None) -> None:
        self.conn.execute(
            """UPDATE metric_import_batches SET status=?, stats_json=?, error=?,
               finished_at=? WHERE id=?""",
            (
                "error" if error else "done",
                json.dumps(stats or {}, ensure_ascii=False), error,
                datetime.now(timezone.utc).isoformat(), batch_id,
            ),
        )
        self.conn.commit()

    def metric_import_batch_dict(self, row) -> dict:
        if not row:
            return {}
        return {
            "id": row["id"], "account_id": row["account_id"],
            "filename": row["filename"], "format": row["format"],
            "status": row["status"], "stats": json.loads(row["stats_json"] or "{}"),
            "error": row["error"], "created_at": row["created_at"],
            "finished_at": row["finished_at"],
        }

    def get_wechat_analytics_state(self, account_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM wechat_analytics_state WHERE account_id=?",
            (account_id,),
        ).fetchone()
        return dict(row) if row else None

    def upsert_wechat_analytics_state(self, capability: WechatCapability) -> None:
        existing = self.get_wechat_analytics_state(capability.account_id) or {}
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """INSERT INTO wechat_analytics_state
               (account_id, status, api_available, message, error_code,
                available_from, last_attempt_at, last_success_at,
                last_stat_date, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(account_id) DO UPDATE SET
                 status=excluded.status, api_available=excluded.api_available,
                 message=excluded.message, error_code=excluded.error_code,
                 available_from=excluded.available_from,
                 last_attempt_at=excluded.last_attempt_at,
                 last_success_at=COALESCE(wechat_analytics_state.last_success_at,
                                          excluded.last_success_at),
                 last_stat_date=COALESCE(wechat_analytics_state.last_stat_date,
                                         excluded.last_stat_date),
                 updated_at=excluded.updated_at""",
            (
                capability.account_id, capability.status,
                1 if capability.api_available else 0, capability.message,
                capability.error_code, capability.available_from,
                capability.checked_at.isoformat() if capability.checked_at else now,
                existing.get("last_success_at"), existing.get("last_stat_date"), now,
            ),
        )
        self.conn.commit()

    def mark_wechat_sync_success(self, account_id: str, stat_date) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """UPDATE wechat_analytics_state SET last_success_at=?,
               last_stat_date=?, updated_at=? WHERE account_id=?""",
            (now, stat_date.isoformat(), now, account_id),
        )
        self.conn.commit()

    @staticmethod
    def _metric_row_to_dict(row) -> dict:
        result = dict(row)
        result["read_source"] = json.loads(result.pop("read_source_json") or "null")
        result["is_delay"] = bool(result["is_delay"])
        result["is_anomaly"] = bool(result["is_anomaly"])
        return result

    def list_scoring_snapshots(self, *, account_id: str | None = None,
                               start_date: str | None = None,
                               end_date: str | None = None):
        sql = (
            """SELECT p.id AS published_content_id, p.account_id, p.title,
                      p.content_url, p.ref_date, p.published_at,
                      a.id AS analysis_id, a.analysis_version, a.topic_id,
                      a.main_topic_id, a.content_format,
                      t.name AS topic_name,
                      m.id AS metric_id, m.stat_date, m.age_days,
                      m.read_user, m.comment_count, m.share_user,
                      m.read_finish_rate, m.is_delay, m.is_anomaly,
                      m.anomaly_reason, m.raw_hash, m.source
               FROM content_metrics_daily m
               JOIN published_contents p ON p.id=m.published_content_id
               JOIN content_analyses a
                 ON a.published_content_id=p.id AND a.is_current=1
               JOIN content_topics t ON t.topic_id=a.topic_id AND t.active=1
               WHERE a.topic_id IS NOT NULL"""
        )
        params: list[object] = []
        if account_id:
            sql += " AND p.account_id=?"
            params.append(account_id)
        if start_date:
            sql += " AND m.stat_date>=?"
            params.append(start_date)
        if end_date:
            sql += " AND m.stat_date<=?"
            params.append(end_date)
        sql += " ORDER BY p.id, m.age_days, m.stat_date, m.id"
        return self.conn.execute(sql, params).fetchall()

    def replace_topic_scores(self, account_id: str, scores: list[dict], *,
                             score_version: str,
                             replace_all_windows: bool = False,
                             window_start: str | None = None,
                             window_end: str | None = None) -> None:
        if window_start is None:
            window_start = scores[0].get("window_start", "") if scores else ""
        if window_end is None:
            window_end = scores[0].get("window_end", "") if scores else ""
        try:
            sql = "DELETE FROM topic_scores WHERE score_version=?"
            params: list[object] = [score_version]
            if account_id:
                sql += " AND account_id=?"
                params.append(account_id)
            if not replace_all_windows:
                sql += " AND window_start=? AND window_end=?"
                params.extend((window_start, window_end))
            self.conn.execute(sql, params)
            now = datetime.now(timezone.utc).isoformat()
            self.conn.executemany(
                """INSERT INTO topic_scores
                   (account_id, topic_id, main_topic_id, topic_name,
                    age_bucket, content_format, window_start, window_end,
                    sample_count, score, read_index, comment_index,
                    share_index, finish_rate, confidence, status,
                    score_version, weights_json, explanation_json,
                    input_hash, computed_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                [
                    (
                        item["account_id"], item["topic_id"],
                        item.get("main_topic_id"), item["topic_name"],
                        item["age_bucket"], item["content_format"],
                        item.get("window_start") or "",
                        item.get("window_end") or "",
                        item["sample_count"], item["score"],
                        item["read_index"], item["comment_index"],
                        item.get("share_index"), item.get("finish_rate"),
                        item["confidence"], item["status"], score_version,
                        json.dumps(item["weights"], ensure_ascii=False,
                                   sort_keys=True, allow_nan=False),
                        json.dumps(item["explanation"], ensure_ascii=False,
                                   sort_keys=True, allow_nan=False),
                        item["input_hash"], now,
                    )
                    for item in scores
                ],
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def list_topic_scores(self, *, account_id: str | None = None,
                          age_bucket: int | None = None,
                          content_format: str | None = None,
                          score_version: str = "1",
                          limit: int = 200):
        sql = "SELECT * FROM topic_scores WHERE score_version=?"
        params: list[object] = [score_version]
        if account_id:
            sql += " AND account_id=?"
            params.append(account_id)
        if age_bucket is not None:
            sql += " AND age_bucket=?"
            params.append(age_bucket)
        if content_format:
            sql += " AND content_format=?"
            params.append(content_format)
        sql += (" ORDER BY score DESC, confidence DESC, "
                "topic_name COLLATE NOCASE, age_bucket, content_format, "
                "account_id LIMIT ?")
        params.append(max(1, min(int(limit), 1000)))
        return [self.topic_score_dict(row) for row in self.conn.execute(sql, params)]

    @staticmethod
    def topic_score_dict(row) -> dict:
        data = dict(row)
        data["weights"] = json.loads(data.pop("weights_json"))
        data["explanation"] = json.loads(data.pop("explanation_json"))
        data["window_start"] = data["window_start"] or None
        data["window_end"] = data["window_end"] or None
        return data

    def next_topic_style_version(self, topic_id: str) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM topic_style_profiles "
            "WHERE topic_id=?", (topic_id,),
        ).fetchone()
        return int(row[0]) + 1

    def save_topic_style_profile(self, profile) -> str:
        from app.evolution.models import TopicStyleProfile

        if not isinstance(profile, TopicStyleProfile):
            raise TypeError("profile 必须是 TopicStyleProfile")
        if profile.status not in {"shadow", "active", "retired"}:
            raise ValueError("风格档案状态无效")
        json.dumps(profile.style, ensure_ascii=False, allow_nan=False)
        json.dumps(profile.scope, ensure_ascii=False, allow_nan=False)
        now = datetime.now(timezone.utc)
        created_at = (profile.created_at or now).isoformat()
        activated_at = (
            (profile.activated_at or now).isoformat()
            if profile.status == "active" else (
                profile.activated_at.isoformat()
                if profile.activated_at else None))
        try:
            if profile.status == "active":
                self.conn.execute(
                    """UPDATE topic_style_profiles SET status='retired'
                       WHERE topic_id=? AND status='active' AND id<>?""",
                    (profile.topic_id, profile.id),
                )
            self.conn.execute(
                """INSERT INTO topic_style_profiles
                   (id, topic_id, name, version, status, scope_json,
                    style_json, sample_article_ids_json,
                    sample_scores_json, sample_count, created_at, activated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                     name=excluded.name, version=excluded.version,
                     status=excluded.status, scope_json=excluded.scope_json,
                     style_json=excluded.style_json,
                     sample_article_ids_json=excluded.sample_article_ids_json,
                     sample_scores_json=excluded.sample_scores_json,
                     sample_count=excluded.sample_count,
                     activated_at=excluded.activated_at""",
                (
                    profile.id, profile.topic_id, profile.name, profile.version,
                    profile.status,
                    json.dumps(profile.scope, ensure_ascii=False, sort_keys=True),
                    json.dumps(profile.style, ensure_ascii=False, sort_keys=True),
                    json.dumps(profile.sample_article_ids, ensure_ascii=False),
                    json.dumps(profile.sample_scores, ensure_ascii=False),
                    profile.sample_count, created_at, activated_at,
                ),
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return profile.id

    @staticmethod
    def topic_style_profile_dict(row) -> dict:
        data = dict(row)
        data["scope"] = json.loads(data.pop("scope_json"))
        data["style"] = json.loads(data.pop("style_json"))
        data["sample_article_ids"] = json.loads(
            data.pop("sample_article_ids_json"))
        data["sample_scores"] = json.loads(data.pop("sample_scores_json"))
        return data

    def get_topic_style_profile(self, profile_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM topic_style_profiles WHERE id=?", (profile_id,),
        ).fetchone()
        return self.topic_style_profile_dict(row) if row else None

    def list_topic_style_profiles(
            self, *, topic_id: str | None = None,
            status: str | None = None, limit: int = 100) -> list[dict]:
        sql = "SELECT * FROM topic_style_profiles"
        clauses = []
        params: list[object] = []
        if topic_id:
            clauses.append("topic_id=?")
            params.append(topic_id)
        if status:
            clauses.append("status=?")
            params.append(status)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY topic_id, version DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        return [
            self.topic_style_profile_dict(row)
            for row in self.conn.execute(sql, params)
        ]

    def get_active_topic_style(self, topic_id: str) -> dict | None:
        row = self.conn.execute(
            """SELECT * FROM topic_style_profiles
               WHERE topic_id=? AND status='active'
               ORDER BY version DESC LIMIT 1""", (topic_id,),
        ).fetchone()
        return self.topic_style_profile_dict(row) if row else None

    def get_shadow_topic_style(self, topic_id: str) -> dict | None:
        row = self.conn.execute(
            """SELECT * FROM topic_style_profiles
               WHERE topic_id=? AND status='shadow'
               ORDER BY version DESC LIMIT 1""", (topic_id,),
        ).fetchone()
        return self.topic_style_profile_dict(row) if row else None

    def activate_topic_style_profile(self, profile_id: str) -> dict | None:
        profile = self.get_topic_style_profile(profile_id)
        if profile is None:
            raise ValueError("风格档案不存在")
        now = datetime.now(timezone.utc).isoformat()
        try:
            self.conn.execute(
                """UPDATE topic_style_profiles SET status='retired'
                   WHERE topic_id=? AND status='active' AND id<>?""",
                (profile["topic_id"], profile_id),
            )
            self.conn.execute(
                """UPDATE topic_style_profiles SET status='active',
                   activated_at=COALESCE(activated_at, ?) WHERE id=?""",
                (now, profile_id),
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return self.get_topic_style_profile(profile_id)

    def create_style_comparison(
            self, *, evolution_run_id: int, article_id: int, topic_id: str,
            topic_score_id: int | None, baseline_style_profile_id: str | None,
            baseline_style: dict, shadow_style_profile_id: str,
            shadow_style: dict) -> int:
        now = datetime.now(timezone.utc).isoformat()
        cur = self.conn.execute(
            """INSERT INTO evolution_style_comparisons
               (evolution_run_id, article_id, topic_id, topic_score_id,
                baseline_style_profile_id, baseline_style_json,
                shadow_style_profile_id, shadow_style_json, created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                evolution_run_id, article_id, topic_id, topic_score_id,
                baseline_style_profile_id,
                json.dumps(baseline_style, ensure_ascii=False, sort_keys=True,
                           allow_nan=False),
                shadow_style_profile_id,
                json.dumps(shadow_style, ensure_ascii=False, sort_keys=True,
                           allow_nan=False),
                now,
            ),
        )
        self.conn.commit()
        return cur.lastrowid

    @staticmethod
    def style_comparison_dict(row, *, include_output: bool = True) -> dict:
        data = dict(row)
        data["baseline_style"] = json.loads(data.pop("baseline_style_json"))
        data["shadow_style"] = json.loads(data.pop("shadow_style_json"))
        for side in ("baseline", "shadow"):
            key = f"{side}_output_json"
            data[f"{side}_output"] = json.loads(data.pop(key) or "{}")
            if not include_output:
                data.pop(f"{side}_output")
        return data

    def update_style_comparison(self, comparison_id: int, **fields) -> dict | None:
        allowed = {
            "draft_id", "baseline_output", "shadow_output",
            "baseline_quality_score", "shadow_quality_score", "status",
            "winner", "baseline_error", "shadow_error", "finished_at",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"未知对照字段：{', '.join(sorted(unknown))}")
        values = {}
        for key, value in fields.items():
            column = f"{key}_json" if key in {"baseline_output", "shadow_output"} else key
            values[column] = (
                json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
                if key in {"baseline_output", "shadow_output"} else value)
        if values:
            self.conn.execute(
                f"UPDATE evolution_style_comparisons SET "
                f"{', '.join(f'{key}=?' for key in values)} WHERE id=?",
                (*values.values(), comparison_id),
            )
            self.conn.commit()
        return self.get_style_comparison(comparison_id)

    def get_style_comparison(self, comparison_id: int) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM evolution_style_comparisons WHERE id=?",
            (comparison_id,),
        ).fetchone()
        return self.style_comparison_dict(row) if row else None

    def list_style_comparisons(
            self, *, evolution_run_id: int | None = None,
            topic_id: str | None = None,
            shadow_style_profile_id: str | None = None,
            status: str | None = None,
            limit: int = 50, include_output: bool = False) -> list[dict]:
        sql = "SELECT * FROM evolution_style_comparisons"
        clauses = []
        params: list[object] = []
        for column, value in (
                ("evolution_run_id", evolution_run_id),
                ("topic_id", topic_id),
                ("shadow_style_profile_id", shadow_style_profile_id),
                ("status", status)):
            if value is not None:
                clauses.append(f"{column}=?")
                params.append(value)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 500)))
        return [
            self.style_comparison_dict(row, include_output=include_output)
            for row in self.conn.execute(sql, params)
        ]

    def style_comparison_summary(self) -> dict:
        row = self.conn.execute(
            """SELECT COUNT(*) AS total,
               COALESCE(SUM(status='completed'), 0) AS completed,
               COALESCE(SUM(status='partial'), 0) AS partial,
               COALESCE(SUM(status='failed'), 0) AS failed,
               COALESCE(SUM(status='pending'), 0) AS pending,
               COALESCE(SUM(winner='shadow'), 0) AS shadow_wins,
               COALESCE(SUM(winner='baseline'), 0) AS baseline_wins,
               COALESCE(SUM(winner='tie'), 0) AS ties
               FROM evolution_style_comparisons"""
        ).fetchone()
        return dict(row)

    def save_draft_evolution(
            self, draft_id: int, *, evolution_run_id: int, topic_id: str,
            topic_score_id: int | None = None,
            style_profile_id: str | None = None,
            source_article_ids: list[int] | None = None,
            selection_reason: str = "", commit: bool = True) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """INSERT INTO draft_evolution
               (draft_id, evolution_run_id, topic_id, topic_score_id,
                style_profile_id, source_article_ids_json,
                selection_reason, created_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(draft_id) DO UPDATE SET
                 evolution_run_id=excluded.evolution_run_id,
                 topic_id=excluded.topic_id,
                 topic_score_id=excluded.topic_score_id,
                 style_profile_id=excluded.style_profile_id,
                 source_article_ids_json=excluded.source_article_ids_json,
                 selection_reason=excluded.selection_reason""",
            (
                draft_id, evolution_run_id, topic_id, topic_score_id,
                style_profile_id,
                json.dumps(source_article_ids or [], ensure_ascii=False),
                selection_reason, now,
            ),
        )
        if commit:
            self.conn.commit()

    def get_draft_evolution(self, draft_id: int) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM draft_evolution WHERE draft_id=?", (draft_id,),
        ).fetchone()
        if not row:
            return None
        data = dict(row)
        data["source_article_ids"] = json.loads(
            data.pop("source_article_ids_json") or "[]")
        if data.get("style_profile_id"):
            profile = self.get_topic_style_profile(data["style_profile_id"])
            data["style_profile"] = (
                {
                    "id": profile["id"], "name": profile["name"],
                    "version": profile["version"], "status": profile["status"],
                    "scope": profile["scope"],
                } if profile else None
            )
        return data

    # ----- clear helpers -----

    def clear_articles(self) -> int:
        """Delete all articles (and dependent drafts) from DB and remove files."""
        import shutil
        # Drafts depend on articles via FK — delete them first
        draft_count = self.conn.execute("SELECT COUNT(*) AS c FROM drafts").fetchone()["c"]
        self.conn.execute("DELETE FROM drafts")
        count = self.conn.execute("SELECT COUNT(*) AS c FROM articles").fetchone()["c"]
        self.conn.execute("DELETE FROM articles")
        self.conn.commit()
        # Remove file trees
        for sub in ("archive", "drafts"):
            d = self.config.data_dir / sub
            if d.exists():
                shutil.rmtree(str(d))
                d.mkdir(parents=True, exist_ok=True)
        return count + draft_count

    def clear_drafts(self) -> int:
        """Delete all drafts from DB and remove draft files."""
        import shutil
        count = self.conn.execute("SELECT COUNT(*) AS c FROM drafts").fetchone()["c"]
        self.conn.execute("DELETE FROM drafts")
        self.conn.commit()
        drafts_dir = self.config.data_dir / "drafts"
        if drafts_dir.exists():
            shutil.rmtree(str(drafts_dir))
            drafts_dir.mkdir(parents=True, exist_ok=True)
        return count

    def clear_runs(self) -> int:
        """Delete all run history records."""
        count = self.conn.execute("SELECT COUNT(*) AS c FROM runs").fetchone()["c"]
        self.conn.execute("DELETE FROM runs")
        self.conn.commit()
        return count

    def register_content_topic(self, topic_id: str, name: str, *,
                              level: str = "subtopic",
                              parent_topic_id: str | None = None,
                              aliases: tuple[str, ...] = ()) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """INSERT INTO content_topics
               (topic_id, name, level, parent_topic_id, active, created_at)
               VALUES (?,?,?,?,1,?)
               ON CONFLICT(topic_id) DO UPDATE SET
                 name=excluded.name, level=excluded.level,
                 parent_topic_id=COALESCE(excluded.parent_topic_id,
                                          content_topics.parent_topic_id),
                 active=1""",
            (topic_id, name, level, parent_topic_id, now),
        )
        self._register_content_topic_aliases(topic_id, (name, *aliases))

    def _register_content_topic_aliases(self, topic_id: str,
                                        aliases: tuple[str, ...]) -> None:
        for alias in aliases:
            normalized = _topic_match_key(alias)
            if not normalized:
                continue
            self.conn.execute(
                """INSERT INTO content_topic_aliases (alias_key, alias, topic_id)
                   VALUES (?,?,?) ON CONFLICT(alias_key) DO NOTHING""",
                (normalized, str(alias).strip(), topic_id),
            )

    def get_content_topic(self, topic_id: str):
        return self.conn.execute(
            "SELECT * FROM content_topics WHERE topic_id=? AND active=1",
            (topic_id,),
        ).fetchone()

    def resolve_content_topic(self, value: object):
        key = _topic_match_key(value)
        if not key:
            return None
        return self.conn.execute(
            """SELECT t.* FROM content_topics t
               JOIN content_topic_aliases a ON a.topic_id=t.topic_id
               WHERE a.alias_key=? AND t.active=1""",
            (key,),
        ).fetchone()

    def save_content_analysis(self, analysis) -> int:
        from app.evolution.models import ContentAnalysis

        if not isinstance(analysis, ContentAnalysis):
            raise TypeError("analysis 必须是 ContentAnalysis")
        for payload in (analysis.writing_features, analysis.analysis_json):
            json.dumps(payload, ensure_ascii=False, allow_nan=False)
        json.dumps(analysis.risk_flags, ensure_ascii=False, allow_nan=False)
        now = datetime.now(timezone.utc)
        analysis.created_at = analysis.created_at or now
        try:
            self.conn.execute(
                "UPDATE content_analyses SET is_current=0 "
                "WHERE published_content_id=? AND is_current=1",
                (analysis.published_content_id,),
            )
            cur = self.conn.execute(
                """INSERT INTO content_analyses
                   (published_content_id, body_hash, analysis_version, topic_id,
                    main_topic_id, candidate_key, direction, content_format,
                    audience, writing_features_json, risk_flags_json, model,
                    input_source, analysis_json, is_current, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)""",
                (
                    analysis.published_content_id, analysis.body_hash,
                    analysis.analysis_version, analysis.topic_id,
                    analysis.main_topic_id, analysis.candidate_key,
                    analysis.direction, analysis.content_format, analysis.audience,
                    json.dumps(analysis.writing_features, ensure_ascii=False,
                               sort_keys=True),
                    json.dumps(analysis.risk_flags, ensure_ascii=False),
                    analysis.model, analysis.input_source,
                    json.dumps(analysis.analysis_json, ensure_ascii=False,
                               sort_keys=True),
                    analysis.created_at.isoformat(),
                ),
            )
            analysis.id = int(cur.lastrowid)
            if analysis.candidate_key:
                self.conn.execute(
                    """UPDATE content_topic_candidates SET analysis_id=?,
                       updated_at=? WHERE candidate_key=? AND status='pending'""",
                    (analysis.id, now.isoformat(), analysis.candidate_key),
                )
            self.conn.commit()
            return analysis.id
        except Exception:
            self.conn.rollback()
            raise

    def get_current_content_analysis(self, published_content_id: int):
        return self.conn.execute(
            "SELECT * FROM content_analyses WHERE published_content_id=? "
            "AND is_current=1", (published_content_id,),
        ).fetchone()

    def content_analysis_dict(self, row) -> dict:
        data = dict(row)
        data["writing_features"] = json.loads(data["writing_features_json"])
        data["risk_flags"] = json.loads(data["risk_flags_json"])
        data["analysis_json"] = json.loads(data["analysis_json"])
        return data

    def upsert_content_topic_candidate(self, name: str, *,
                                       commit: bool = True) -> str:
        key = _topic_match_key(name)
        if not key:
            raise ValueError("待确认主题不能为空")
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """INSERT INTO content_topic_candidates
               (candidate_key, name, status, created_at, updated_at)
               VALUES (?,?,'pending',?,?)
               ON CONFLICT(candidate_key) DO UPDATE SET updated_at=excluded.updated_at""",
            (key, str(name).strip(), now, now),
        )
        if commit:
            self.conn.commit()
        return key

    def list_content_topic_candidates(self, status: str = "pending"):
        return self.conn.execute(
            "SELECT * FROM content_topic_candidates WHERE status=? "
            "ORDER BY updated_at DESC, candidate_key", (status,),
        ).fetchall()

    def resolve_content_topic_candidate(self, candidate_key: str, *,
                                       approve: bool) -> str | None:
        candidate = self.conn.execute(
            "SELECT * FROM content_topic_candidates WHERE candidate_key=?",
            (candidate_key,),
        ).fetchone()
        if not candidate:
            raise ValueError("待确认主题不存在")
        topic_id = None
        parent_topic_id = None
        if candidate["analysis_id"]:
            parent = self.conn.execute(
                "SELECT main_topic_id FROM content_analyses WHERE id=?",
                (candidate["analysis_id"],),
            ).fetchone()
            parent_topic_id = parent["main_topic_id"] if parent else None
        try:
            self.conn.execute("BEGIN")
            if approve:
                import hashlib
                from app.models import slugify

                name = candidate["name"]
                stem = slugify(name)
                if stem == "untitled":
                    stem += "-" + hashlib.sha256(
                        name.encode("utf-8")).hexdigest()[:12]
                topic_id = f"subtopic-{stem}"[:100]
                existing = self.get_content_topic(topic_id)
                if existing and _topic_match_key(existing["name"]) != _topic_match_key(name):
                    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]
                    topic_id = f"subtopic-{stem}-{digest}"[:100]
                self.conn.execute(
                    """INSERT INTO content_topics
                       (topic_id, name, level, parent_topic_id, active, created_at)
                       VALUES (?,?,'subtopic',?,1,?)
                       ON CONFLICT(topic_id) DO UPDATE SET
                         name=excluded.name, active=1""",
                    (topic_id, name, parent_topic_id, candidate["created_at"]),
                )
                self._register_content_topic_aliases(topic_id, (name,))
                self.conn.execute(
                    """UPDATE content_analyses SET topic_id=?, candidate_key=NULL
                       WHERE candidate_key=? AND is_current=1""",
                    (topic_id, candidate_key),
                )
            self.conn.execute(
                "UPDATE content_topic_candidates SET status=?, updated_at=? "
                "WHERE candidate_key=?",
                ("approved" if approve else "rejected",
                 datetime.now(timezone.utc).isoformat(), candidate_key),
            )
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return topic_id
