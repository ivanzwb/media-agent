from __future__ import annotations

import hashlib
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


_TRACKING_PARAMS = {
    "from", "isappinstalled", "scene", "subscene", "clicktime", "enterid",
    "sessionid", "device", "key", "ascene", "devicetype", "version",
}


def canonical_content_url(value: Any) -> str | None:
    if value is None or str(value).strip() == "":
        return None
    text = str(value).strip().replace("&amp;", "&")
    parsed = urlsplit(text)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"文章链接不是有效的 HTTP(S) 地址：{value!r}")
    query = [(key, val) for key, val in parse_qsl(parsed.query, keep_blank_values=True)
             if key.lower() not in _TRACKING_PARAMS]
    return urlunsplit((
        parsed.scheme.lower(), parsed.netloc.lower(), parsed.path or "/",
        urlencode(sorted(query)), "",
    ))


def published_text_hash(value: Any) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()
