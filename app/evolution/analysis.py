from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import re
import socket
import unicodedata
from types import SimpleNamespace
from urllib.parse import urljoin, urlsplit

import httpx

from app.evolution.models import ContentAnalysis
from app.evolution.identity import published_text_hash
from app.llm.base import Message
from app.llm.providers.mock import MockProvider
from app.pipeline.rewriter import _extract_json
from app.sources.extractor import extract_from_html
from app.store import Store

logger = logging.getLogger(__name__)

ANALYSIS_VERSION = 1
WRITING_FIELDS = (
    "tone", "opening", "structure", "sentence_structure",
    "evidence", "title_pattern", "ending",
)
RISK_FLAGS = {
    "factual_claim", "medical", "financial", "legal", "controversial", "unknown",
}

_DEFAULT_TOPIC = {
    "topic_id": "subtopic-ai-agent",
    "name": "AI Agent",
    "aliases": ("AI Agent", "智能体", "Agent 应用", "AI智能体", "agent"),
}


def _normalize(value: object) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or ""))).casefold()


def _topic_id(name: str, level: str) -> str:
    normalized = _normalize(name)
    stem = re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")
    if not stem:
        stem = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:12]
    return f"{level}-{stem}"[:100]


def sync_topic_catalog(store: Store, feeds_config=None) -> None:
    topic = _DEFAULT_TOPIC
    store.register_content_topic(
        topic["topic_id"], topic["name"], aliases=topic["aliases"])
    for item in getattr(feeds_config, "topics", []) or []:
        name = str(getattr(item, "name", "") or "").strip()
        if not name:
            continue
        topic_id = _topic_id(name, "main")
        store.register_content_topic(
            topic_id, name, level="main",
            aliases=tuple(getattr(item, "keywords", []) or []),
        )
        if _normalize(name) in {"ai", "人工智能", "ai人工智能"}:
            store.register_content_topic(
                _DEFAULT_TOPIC["topic_id"], _DEFAULT_TOPIC["name"],
                parent_topic_id=topic_id, aliases=_DEFAULT_TOPIC["aliases"],
            )
    store.conn.commit()


def normalize_body(value: object) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).replace("\r\n", "\n")
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _validate_public_url(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("文章永久链接无效")
    host = parsed.hostname.lower()
    if host == "localhost" or host.endswith((".local", ".internal")):
        raise ValueError("文章永久链接不能指向本机或内网")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return url
    if address.is_private or address.is_loopback or address.is_link_local \
            or address.is_reserved or address.is_unspecified:
        raise ValueError("文章永久链接不能指向本机或内网")
    return url


def _validate_resolved_url(url: str) -> str:
    _validate_public_url(url)
    parsed = urlsplit(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    addresses = socket.getaddrinfo(
        parsed.hostname, port, type=socket.SOCK_STREAM)
    if not addresses:
        raise ValueError("文章永久链接域名无法解析")
    for address in addresses:
        ip = ipaddress.ip_address(address[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local \
                or ip.is_reserved or ip.is_unspecified:
            raise ValueError("文章永久链接不能指向本机或内网")
    return url


def _fetch_public_article(url: str, title: str, *, timeout: float = 30.0,
                          proxy: str | None = None):
    current = url
    headers = {"User-Agent": "Mozilla/5.0 (compatible; media-agent/0.2)"}
    with httpx.Client(timeout=timeout, proxy=proxy, headers=headers) as client:
        for _ in range(6):
            current = _validate_resolved_url(current)
            response = client.get(current, follow_redirects=False)
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                if not location:
                    raise ValueError("文章链接重定向缺少目标地址")
                current = urljoin(current, location)
                continue
            response.raise_for_status()
            data = extract_from_html(response.text, url=current)
            return SimpleNamespace(content_md=data.get("content_md") or "")
    raise ValueError("文章链接重定向次数过多")


def resolve_analysis_input(store: Store, content, *, fetcher=None,
                           proxy: str | None = None,
                           timeout: float = 30.0) -> tuple[str, str]:
    draft_id = content["linked_draft_id"]
    if draft_id:
        body = normalize_body(store.read_draft_body(int(draft_id)).get("body_md"))
        if body:
            return body, "draft"
    fetch_error = None
    url = content["content_url"]
    if url:
        try:
            fetch = fetcher or _fetch_public_article
            article = fetch(_validate_public_url(url), content["title"],
                              timeout=timeout, proxy=proxy)
            body = normalize_body(getattr(article, "content_md", ""))
            if body:
                return body, "url"
        except Exception as exc:  # noqa: BLE001 - one bad URL must not stop a batch
            fetch_error = exc
            logger.warning("分析正文抓取失败：content_id=%s error=%s",
                           content["id"], exc)
    body = normalize_body(content["imported_body_md"])
    if body:
        return body, "import"
    if fetch_error is not None:
        raise ValueError(f"正文抓取失败：{fetch_error}") from fetch_error
    raise ValueError("未找到可分析的正文")


def _text(value: object, limit: int, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"分析字段 {field} 必须是字符串")
    value = " ".join(value.split())
    if not value or len(value) > limit:
        raise ValueError(f"分析字段 {field} 为空或超过长度限制")
    return value


def validate_analysis(raw: object, *, title: str, body: str,
                      store: Store) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("分析结果必须是 JSON 对象")
    features_raw = raw.get("writing_features")
    if not isinstance(features_raw, dict):
        raise ValueError("writing_features 必须是对象")
    features = {
        field: _text(features_raw.get(field), 180, f"writing_features.{field}")
        for field in WRITING_FIELDS
    }
    risks_raw = raw.get("risk_flags")
    if not isinstance(risks_raw, list) or len(risks_raw) > 10:
        raise ValueError("risk_flags 必须是数组")
    risks = []
    for item in risks_raw:
        if item not in RISK_FLAGS:
            raise ValueError(f"未知风险标记：{item!r}")
        if item not in risks:
            risks.append(item)
    direction = _text(raw.get("direction"), 240, "direction")
    content_format = _text(raw.get("content_format"), 80, "content_format")
    audience = _text(raw.get("audience"), 80, "audience")
    output_text = "\n".join((*features.values(), direction))
    compact_output = _normalize(output_text)
    if re.search(r"\d", output_text):
        raise ValueError("写法输出不能包含具体数据")
    if re.search(r"作者|笔者|本人|账号名|公众号名称", output_text):
        raise ValueError("写法输出不能包含作者身份")
    for sentence in re.split(r"[。！？!?\n]+", body):
        sentence = re.sub(r"^[#>*\-\s]+", "", sentence).strip()
        if len(sentence) >= 8 and _normalize(sentence) in compact_output:
            raise ValueError("写法输出不能复制原文整句")
    title_key = _normalize(title)
    if len(title_key) >= 4 and title_key in compact_output:
        raise ValueError("写法输出不能复制文章标题")

    topic_name = _text(raw.get("topic"), 80, "topic")
    main_name = raw.get("main_topic") or ""
    if main_name:
        main_name = _text(main_name, 80, "main_topic")
    main = store.resolve_content_topic(main_name) if main_name else None
    topic = store.resolve_content_topic(topic_name)
    candidate_key = None
    if topic is None:
        candidate_key = store.upsert_content_topic_candidate(topic_name, commit=False)
    return {
        "topic_id": topic["topic_id"] if topic else None,
        "main_topic_id": main["topic_id"] if main else None,
        "candidate_key": candidate_key,
        "direction": direction,
        "content_format": content_format,
        "audience": audience,
        "writing_features": features,
        "risk_flags": risks,
        "analysis_json": {
            "main_topic": main_name,
            "topic": topic_name,
            "direction": direction,
            "content_format": content_format,
            "audience": audience,
            "writing_features": features,
            "risk_flags": risks,
        },
    }


def _prompt(title: str, body: str, store: Store) -> str:
    rows = store.conn.execute(
        "SELECT topic_id, name FROM content_topics WHERE active=1 "
        "ORDER BY level, name LIMIT 100").fetchall()
    topics = [{"topic_id": row["topic_id"], "name": row["name"]} for row in rows]
    schema = {
        "main_topic": "已有主主题名称，无法判断填空字符串",
        "topic": "已有主题名称或待确认细分主题名称",
        "direction": "一句话内容方向",
        "content_format": "内容形式",
        "audience": "目标受众",
        "writing_features": {field: "可复用的写法特征" for field in WRITING_FIELDS},
        "risk_flags": ["factual_claim", "medical", "financial", "legal",
                       "controversial", "unknown"],
    }
    return (
        "分析这篇公众号文章，只输出严格 JSON。主题只能从词表选择；确实没有"
        "对应项时，topic 写简短的新主题名，不要创造 topic_id。\n"
        f"主题词表：{json.dumps(topics, ensure_ascii=False)}\n"
        "写法只描述语气、开头、结构、句式、证据方式、标题模式和结尾方式，"
        "不得复制原文整句或标题，不得包含具体数字、事实数据或作者身份。\n"
        f"输出结构：{json.dumps(schema, ensure_ascii=False)}\n"
        f"标题：{title}\n正文：\n{body[:16000]}"
    )


def analyze_published_content(store: Store, content_id: int, provider, *,
                              feeds_config=None, fetcher=None,
                              proxy: str | None = None, model_name: str = "",
                              force: bool = False,
                              _catalog_ready: bool = False) -> dict:
    if not _catalog_ready:
        sync_topic_catalog(store, feeds_config)
    content = store.get_published_content(content_id)
    if not content:
        raise ValueError("发布文章不存在")
    if isinstance(provider, MockProvider) and not model_name:
        raise ValueError("模拟模型不能生成真实内容画像")
    body, input_source = resolve_analysis_input(
        store, content, fetcher=fetcher, proxy=proxy)
    if len(body) < 20:
        raise ValueError("正文过短，无法生成可靠分析")
    body_hash = published_text_hash(normalize_body(body))
    current = store.get_current_content_analysis(content_id)
    if not force and current and current["body_hash"] == body_hash \
            and int(current["analysis_version"]) == ANALYSIS_VERSION:
        return {"status": "cached", "analysis": store.content_analysis_dict(current)}
    raw_text = provider.chat([
        Message(role="system", content="你是内容编辑，输出可复现的严格 JSON 画像。"),
        Message(role="user", content=_prompt(content["title"], body, store)),
    ])
    parsed = _extract_json(raw_text)
    values = validate_analysis(parsed, title=content["title"], body=body, store=store)
    analysis = ContentAnalysis(
        published_content_id=content_id,
        body_hash=body_hash,
        analysis_version=ANALYSIS_VERSION,
        input_source=input_source,
        model=model_name or type(provider).__name__,
        **values,
    )
    analysis_id = store.save_content_analysis(analysis)
    return {
        "status": "analyzed",
        "analysis": store.content_analysis_dict(
            store.get_current_content_analysis(content_id)),
        "analysis_id": analysis_id,
    }


def analyze_published_contents(store: Store, provider, *,
                               content_ids: list[int] | None = None,
                               feeds_config=None, fetcher=None,
                               proxy: str | None = None,
                               model_name: str = "", force: bool = False) -> dict:
    sync_topic_catalog(store, feeds_config)
    if isinstance(provider, MockProvider) and not model_name:
        raise ValueError("模拟模型不能生成真实内容画像")
    if content_ids is None:
        content_ids = [int(row["id"]) for row in store.list_published_contents()]
    results = []
    for content_id in content_ids:
        try:
            result = analyze_published_content(
                store, content_id, provider, fetcher=fetcher, proxy=proxy,
                model_name=model_name, force=force, _catalog_ready=True)
            results.append({"content_id": content_id, **result})
        except Exception as exc:  # noqa: BLE001 - isolate failures per article
            logger.warning("内容分析失败：content_id=%s error=%s", content_id, exc)
            results.append({"content_id": content_id, "status": "failed",
                            "error": str(exc)})
    return {
        "total": len(results),
        "analyzed": sum(item["status"] == "analyzed" for item in results),
        "cached": sum(item["status"] == "cached" for item in results),
        "failed": sum(item["status"] == "failed" for item in results),
        "results": results,
    }
