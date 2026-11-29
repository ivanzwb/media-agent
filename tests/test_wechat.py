import json
import types
from datetime import date
from pathlib import Path

import pytest
from PIL import Image

from app.wechat import html as H
from app.wechat import client as C
from app.wechat import publish as P


# ── html ───────────────────────────────────────────────────────────────────

def test_markdown_to_html_covers_common_blocks():
    md = ("# T\n\nIntro **b** *i* `c`.\n\n## S\n\n- a\n- b\n\n"
          "![alt](/images/p.png)\n\n> q\n\n[[VIDEO:0]]\n"
          '<iframe src="https://video.example/watch/1"></iframe>\n'
          "[▶ 视频链接](https://video.example/watch/1)\n")
    out = H.markdown_to_html(md)
    assert "<h1>T</h1>" in out and "<h2>S</h2>" in out
    assert "<strong>b</strong>" in out and "<em>i</em>" in out
    assert "<code>c</code>" in out
    assert "<ul>" in out and "<li>a</li>" in out
    assert '<img src="/images/p.png"' in out
    assert "<blockquote>q</blockquote>" in out
    assert "[[VIDEO" not in out and "<iframe" not in out
    assert out.count("▶ 查看原视频") == 1
    assert 'href="https://video.example/watch/1"' in out


def test_markdown_local_video_image_is_not_published_as_broken_link():
    out = H.markdown_to_html("![](/media/a/clip.mp4)")
    assert "<img" not in out
    assert "/media/a/clip.mp4" not in out
    assert "查看原视频" not in out


def test_local_video_uses_public_source_article_for_wechat():
    md = '<iframe src="../../media/a/clip.mp4"></iframe>'
    result = P._replace_local_video_urls(md, "https://example.com/article/1")
    out = H.markdown_to_html(result)
    assert 'href="https://example.com/article/1"' in out
    assert "../../media/" not in out
    remote = '<iframe src="https://cdn.example/media/clip.mp4"></iframe>'
    assert P._replace_local_video_urls(
        remote, "https://example.com/article/1") == remote


def test_wechat_drops_dangerous_video_url_and_keeps_adjacent_text():
    dangerous = H.markdown_to_html(
        '<iframe src="javascript:alert(1)"></iframe>')
    assert "javascript:" not in dangerous
    mixed = H.markdown_to_html(
        'Caption <iframe src="https://video.example/watch/1"></iframe>')
    assert "Caption" in mixed
    legitimate = H.markdown_to_html(
        "[▶ 播放介绍](https://example.com/intro)")
    assert "播放介绍" in legitimate
    assert 'href="https://example.com/intro"' in legitimate


def test_image_src_helpers():
    html = H.markdown_to_html("![](/images/a.png)\n\n![](/media/x/b.jpg)")
    assert H.image_srcs(html) == ["/images/a.png", "/media/x/b.jpg"]
    remapped = H.replace_image_srcs(html, {"/images/a.png": "https://w/a.png"})
    assert "https://w/a.png" in remapped
    dropped = H.replace_image_srcs(html, {"/images/a.png": ""})
    assert 'src="/images/a.png"' not in dropped


def test_replace_image_srcs_drops_whole_tag_no_leaked_attrs():
    """Dropping an image must remove the ENTIRE <img …> tag, not just the
    src="…" prefix (which left alt/style leaking as visible text on WeChat)."""
    html = ('<p><img src="x.svg" alt="" '
            'style="max-width:100%;display:block;"/><br/><strong>t</strong></p>')
    dropped = H.replace_image_srcs(html, {"x.svg": ""})
    assert "<img" not in dropped
    assert "alt=" not in dropped
    assert "style=" not in dropped
    assert "<strong>t</strong>" in dropped   # surrounding content preserved
    # replacement still rewrites the whole tag's src
    swapped = H.replace_image_srcs(html, {"x.svg": "https://w/y.png"})
    assert 'src="https://w/y.png"' in swapped
    assert "alt=" in swapped                  # other attrs kept on replace


# ── client (mocked httpx) ───────────────────────────────────────────────────

class _Resp:
    def __init__(self, payload):
        self._p = payload

    def raise_for_status(self):
        ...

    def json(self):
        return self._p


def _fake_httpx(routes, counter=None):
    mod = types.SimpleNamespace()

    def get(url, params=None, timeout=None):
        if url.endswith("/token"):
            if counter is not None:
                counter["token"] = counter.get("token", 0) + 1
            return _Resp({"access_token": "TOK", "expires_in": 7200})
        return _Resp({})

    def post(url, params=None, content=None, files=None, data=None,
             headers=None, timeout=None):
        for suffix, payload in routes.items():
            if url.endswith(suffix):
                return _Resp(payload)
        return _Resp({"errcode": 40001, "errmsg": "bad"})

    mod.get = get
    mod.post = post
    return mod


def test_client_token_is_cached(monkeypatch):
    counter = {}
    monkeypatch.setattr(C, "httpx", _fake_httpx({}, counter))
    cli = C.WeChatClient("appid", "secret")
    assert cli.access_token() == "TOK"
    assert cli.access_token() == "TOK"
    assert counter["token"] == 1   # second call served from cache


def test_client_upload_draft_publish(monkeypatch, tmp_path):
    monkeypatch.setattr(C, "httpx", _fake_httpx({
        "/media/uploadimg": {"url": "https://w/body.png"},
        "/material/add_material": {"media_id": "MID", "url": "https://w/c.png"},
        "/draft/add": {"media_id": "DRAFT1"},
        "/freepublish/submit": {"publish_id": 42},
    }))
    cli = C.WeChatClient("appid", "secret")
    img = tmp_path / "p.png"
    img.write_bytes(b"\x89PNG" + b"0" * 50)
    assert cli.upload_article_image(img) == "https://w/body.png"
    assert cli.add_material("image", img)["media_id"] == "MID"
    assert cli.add_draft([{"title": "t"}]) == "DRAFT1"
    assert cli.freepublish_submit("DRAFT1") == "42"


def test_client_analytics_use_one_day_and_comments_validate_count(monkeypatch):
    calls = []

    def get(url, params=None, timeout=None):
        if url.endswith("/token"):
            return _Resp({"access_token": "TOK", "expires_in": 7200})
        calls.append(("GET", url, params))
        return _Resp({"total_count": 1, "comment": []})

    def post(url, params=None, content=None, **kwargs):
        calls.append(("POST", url, json.loads(content.decode("utf-8"))))
        return _Resp({"list": []})

    monkeypatch.setattr(C, "httpx", types.SimpleNamespace(get=get, post=post))
    cli = C.WeChatClient("appid", "secret")
    assert cli.get_article_total_detail(date(2026, 11, 2)) == {"list": []}
    assert cli.get_article_read("2026-11-02") == {"list": []}
    assert cli.get_article_share("2026-11-02") == {"list": []}
    assert calls[0] == (
        "POST", f"{C._DATACUBE_API}/getarticletotaldetail",
        {"begin_date": "2026-11-02", "end_date": "2026-11-02"},
    )
    assert cli.list_comments("msg-data", 1, 0, 20)["total_count"] == 1
    comment_call = calls[-1]
    assert comment_call[0] == "GET"
    assert comment_call[1] == f"{C._API}/comment/list"
    assert comment_call[2]["msg_data_id"] == "msg-data"
    assert comment_call[2]["count"] == 20
    with pytest.raises(ValueError):
        cli.list_comments("msg-data", 1, 0, 51)


def test_client_raises_on_errcode(monkeypatch):
    monkeypatch.setattr(C, "httpx", _fake_httpx({}))
    cli = C.WeChatClient("appid", "secret")
    try:
        cli.freepublish_get("x")   # unmatched route -> errcode 40001
    except C.WeChatError as e:
        assert e.errcode == 40001
    else:
        raise AssertionError("expected WeChatError")


def test_get_wechat_client_requires_credentials():
    cfg = types.SimpleNamespace(wechat_appid="", wechat_appsecret="")
    assert C.get_wechat_client(cfg) is None
    cfg2 = types.SimpleNamespace(wechat_appid="a", wechat_appsecret="b")
    assert C.get_wechat_client(cfg2) is not None


# ── publish orchestration (dummy client) ────────────────────────────────────

class _DummyClient:
    def __init__(self):
        self.drafts = []
        self.published = []
        self.uploaded_images = []
        self.material_paths = []

    def upload_article_image(self, path):
        self.uploaded_images.append(Path(path))
        return "https://w/body-" + Path(path).name

    def add_material(self, mtype, path, title=None, introduction=None):
        self.material_paths.append(Path(path))
        return {"media_id": "COVER", "url": "https://w/c.png"}

    def add_draft(self, articles):
        self.drafts.append(articles)
        return "DRAFTX"

    def freepublish_submit(self, media_id):
        self.published.append(media_id)
        return "PUB1"


def _cfg(tmp_path):
    (tmp_path / "images").mkdir(exist_ok=True)
    (tmp_path / "videos").mkdir(exist_ok=True)
    return types.SimpleNamespace(
        images_dir=tmp_path / "images", videos_dir=tmp_path / "videos",
        media_dir=tmp_path / "media", wechat_author="作者")


def test_publish_article_draft_and_publish(tmp_path):
    cfg = _cfg(tmp_path)
    Image.new("RGB", (200, 120), "blue").save(
        cfg.images_dir / "pic.png", "PNG")
    Image.new("RGB", (900, 500), "green").save(
        cfg.images_dir / "cover.png", "PNG")
    meta = {"title_candidates": ["原"], "title_cn": "中文标题",
            "body_md": "# H\n\n正文 **强**\n\n![](/images/pic.png)\n",
            "cover_image": "cover.png", "source_url": "https://x.com/a"}
    cli = _DummyClient()
    res = P.publish_article(cli, cfg, meta, mode="draft")
    assert res["ok"] and res["draft_media_id"] == "DRAFTX"
    assert res["title"] == "中文标题"
    art = cli.drafts[0][0]
    assert art["thumb_media_id"] == "COVER"
    assert "https://w/body-pic.png" in art["content"]
    assert "publish_id" not in res

    res2 = P.publish_article(cli, cfg, meta, mode="publish")
    assert res2["publish_id"] == "PUB1"


def test_publish_converts_body_and_cover_webp(tmp_path):
    cfg = _cfg(tmp_path)
    Image.new("RGB", (240, 160), "blue").save(
        cfg.images_dir / "body.webp", "WEBP")
    Image.new("RGB", (900, 500), "green").save(
        cfg.images_dir / "cover.webp", "WEBP")
    meta = {
        "title_candidates": ["格式转换"],
        "body_md": "正文\n\n![](/images/body.webp)",
        "cover_image": "cover.webp",
    }
    client = _DummyClient()
    result = P.publish_article(client, cfg, meta)
    assert result["ok"] is True
    assert client.uploaded_images[0].suffix == ".jpg"
    assert client.material_paths[0].suffix == ".jpg"
    assert "https://w/body-media-agent-publish-" in (
        client.drafts[0][0]["content"])


def test_inline_images_converts_for_manual_platform_publish(tmp_path):
    cfg = _cfg(tmp_path)
    Image.new("RGB", (160, 90), "purple").save(
        cfg.images_dir / "manual.webp", "WEBP")
    html = '<p><img src="/images/manual.webp" alt="image"/></p>'
    result = P.inline_images_base64(html, cfg, platform="toutiao")
    assert "data:image/jpeg;base64," in result
    assert "manual.webp" not in result


def test_wait_for_publish_requires_terminal_success():
    class Client:
        statuses = iter([
            {"publish_status": 1},
            {"publish_status": 0, "article_id": "ARTICLE1"},
        ])

        def freepublish_get(self, publish_id):
            assert publish_id == "PUB1"
            return next(self.statuses)

    detail = P.wait_for_publish(Client(), "PUB1", poll_interval=0)
    assert detail["article_id"] == "ARTICLE1"


def test_wait_for_publish_surfaces_terminal_detail():
    class Client:
        def freepublish_get(self, publish_id):
            return {"publish_status": 4, "errmsg": "sensitive content",
                    "fail_idx": [0]}

    try:
        P.wait_for_publish(Client(), "PUB9", poll_interval=0)
    except RuntimeError as exc:
        message = str(exc)
        assert "sensitive content" in message
        assert "PUB9" in message
        assert "[0]" in message
    else:
        raise AssertionError("expected terminal publish failure")


def test_publish_article_errors_without_cover(tmp_path):
    cfg = _cfg(tmp_path)
    meta = {"title_candidates": ["t"], "body_md": "no images here",
            "cover_image": None}
    res = P.publish_article(_DummyClient(), cfg, meta, mode="draft")
    # With the PIL fallback, publish now succeeds even without a real
    # cover — a placeholder is auto-generated.
    assert res["ok"] is True


# ── digest ─────────────────────────────────────────────────────────────────

def _publish_with(tmp_path, meta_extra=None, **cfg_extra):
    cfg = _cfg(tmp_path)
    for key, value in cfg_extra.items():
        setattr(cfg, key, value)
    Image.new("RGB", (900, 383), "green").save(
        cfg.images_dir / "cover.png", "PNG")
    meta = {"title_candidates": ["标题"], "cover_image": "cover.png",
            "body_md": "正文第一段，写得很长很长很长。\n\n第二段。\n"}
    meta.update(meta_extra or {})
    client = _DummyClient()
    assert P.publish_article(client, cfg, meta)["ok"] is True
    return client.drafts[0][0]


def test_publish_prefers_the_written_digest(tmp_path):
    article = _publish_with(tmp_path, {"digest": "这是人工写好的摘要。"})
    assert article["digest"] == "这是人工写好的摘要。"


def test_publish_falls_back_to_the_opening_when_no_digest(tmp_path):
    article = _publish_with(tmp_path, {"digest": "   "})
    assert article["digest"].startswith("正文第一段")


def test_publish_trims_an_overlong_digest(tmp_path):
    article = _publish_with(tmp_path, {"digest": "字" * 300})
    assert len(article["digest"]) == 120


# ── comments ───────────────────────────────────────────────────────────────

def test_comments_are_open_unless_turned_off(tmp_path):
    article = _publish_with(tmp_path)
    assert article["need_open_comment"] == 1
    assert article["only_fans_can_comment"] == 0


def test_comments_follow_the_setting(tmp_path):
    off = _publish_with(tmp_path, wechat_open_comment=False)
    assert off["need_open_comment"] == 0
    fans = _publish_with(tmp_path, wechat_open_comment=True,
                         wechat_fans_only_comment=True)
    assert fans["need_open_comment"] == 1
    assert fans["only_fans_can_comment"] == 1


# ── placeholder cover ──────────────────────────────────────────────────────

def test_placeholder_cover_is_the_shape_wechat_asks_for():
    path = P._placeholder_cover("一个不算短的中文标题用来测试换行")
    assert path is not None
    try:
        with Image.open(path) as img:
            assert img.size == (900, 383)
    finally:
        path.unlink()


def test_placeholder_cover_keeps_the_title_inside_the_square_crop():
    """The lead cover is cropped to a centre square below the fold, so a
    title that spills past the safe area disappears there."""
    path = P._placeholder_cover("标题" * 24)
    assert path is not None
    try:
        with Image.open(path) as img:
            left = (P.COVER_W - P.COVER_SAFE) // 2
            square = img.crop((left, 0, left + P.COVER_SAFE, P.COVER_H))
            outside = img.crop((0, 0, left, P.COVER_H))
        # Text is drawn near-white; the gradient and accents stay dark.
        def bright(region):
            return sum(region.convert("L").histogram()[201:])
        assert bright(square) > 0
        assert bright(outside) == 0
    finally:
        path.unlink()


def test_placeholder_cover_is_not_a_flat_colour():
    """WeChat's filter rejects single-colour images."""
    path = P._placeholder_cover("测试")
    try:
        with Image.open(path) as img:
            assert len(img.convert("RGB").getcolors(maxcolors=100000)) > 8
    finally:
        path.unlink()


def test_upload_video_missing(tmp_path):
    cfg = _cfg(tmp_path)
    res = P.upload_video(_DummyClient(), cfg, 7, {"title_candidates": ["t"],
                                                  "body_md": "x"})
    assert res["ok"] is False and "视频" in res["error"]


# ── 视频号 (Channels) caption ────────────────────────────────────────────────

class _JsonProvider:
    def __init__(self, payload):
        self.payload = payload

    def chat(self, messages, **k):
        return self.payload


def test_channels_caption_from_llm():
    from app.wechat.channels import build_channels_caption
    prov = _JsonProvider('{"title":"震撼短标题","description":"口语化简介。",'
                         '"hashtags":["AI","科技前沿"]}')
    meta = {"title_candidates": ["原"], "body_md": "正文", "topic": "AI"}
    cap = build_channels_caption(meta, prov)
    assert cap["title"] == "震撼短标题"
    assert "口语化简介" in cap["description"]
    assert cap["hashtags"] == ["#AI", "#科技前沿"]  # '#' auto-prefixed
    assert "#AI" in cap["caption"]


def test_channels_caption_fallback_without_llm():
    from app.wechat.channels import build_channels_caption
    meta = {"title_cn": "中文标题", "body_md": "# H\n\n" + "正文内容 " * 30,
            "topic": "科技"}
    cap = build_channels_caption(meta, None)
    assert cap["title"] == "中文标题"
    assert cap["description"]                    # derived from body
    assert cap["hashtags"] == ["#科技"]


# ═══════════════════════════════════════════════════════════════════
# _absolutize_media / _absolutize_body_md
# ═══════════════════════════════════════════════════════════════════

def test_absolutize_media_converts_relative_paths():
    from app.wechat.publish import _absolutize_media
    assert _absolutize_media("../../media/abc/pic.png") == "/media/abc/pic.png"
    assert _absolutize_media("../../images/logo.png") == "/images/logo.png"


def test_absolutize_media_passes_absolute_paths():
    from app.wechat.publish import _absolutize_media
    assert _absolutize_media("/media/abc/pic.png") == "/media/abc/pic.png"
    assert _absolutize_media("/images/logo.png") == "/images/logo.png"
    assert _absolutize_media("https://cdn.example.com/img.png") \
        == "https://cdn.example.com/img.png"


def test_absolutize_body_md_converts_all_images():
    from app.wechat.publish import _absolutize_body_md
    md = ("# Title\n\n"
          "![](../../media/abc/pic.png)\n\n"
          "Some text with ![alt](/images/logo.png) inline\n\n"
          "![](../../media/xyz/other.jpg \"title\")\n")
    out = _absolutize_body_md(md)
    assert "/media/abc/pic.png" in out
    assert "/images/logo.png" in out
    assert "/media/xyz/other.jpg" in out
    assert "../../media/" not in out


def test_absolutize_body_md_no_images():
    from app.wechat.publish import _absolutize_body_md
    md = "# Just a heading\n\nSome plain text with no images.\n"
    assert _absolutize_body_md(md) == md


def test_absolutize_body_md_http_images_unchanged():
    from app.wechat.publish import _absolutize_body_md
    md = "![alt](https://cdn.example.com/img.png)"
    assert _absolutize_body_md(md) == md
