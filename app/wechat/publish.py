"""Orchestrate publishing a Draft to a WeChat Official Account.

图文: markdown -> HTML, upload every image to WeChat, upload a cover as
permanent material (thumb), create a draft, optionally freepublish.
视频: upload the generated explainer mp4 as permanent material (10MB cap).
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

from app.platforms.image_compat import (
    ImageConversionError, prepare_platform_image)
from app.wechat.client import WeChatClient, WeChatError
from app.wechat.html import markdown_to_html, image_srcs, replace_image_srcs
from app.wechat.formatter import render_styled_html

logger = logging.getLogger(__name__)

_UPLOADIMG_MAX = 1_000_000      # media/uploadimg hard limit (<1MB)
_MATERIAL_IMG_MAX = 10_000_000  # add_material image limit (10MB)
_MATERIAL_VIDEO_MAX = 10_000_000  # add_material video limit (10MB, MP4)
_LOCAL_VIDEO_URL_RE = re.compile(
    r'(?<![A-Za-z0-9:/])(?:\.\./\.\./)?/?(?:media|videos)/'
    r'[^"\'()\s<>]+\.(?:mp4|webm|ogg|ogv|mov|m4v)(?:[?#][^"\'()\s<>]*)?',
    re.I,
)

_PUBLISH_STATUS_ERRORS = {
    2: "原创校验失败",
    3: "常规发布失败",
    4: "平台审核不通过",
    5: "发布成功后被用户删除",
    6: "发布成功后被平台封禁",
}


class WeChatPublishError(RuntimeError):
    def __init__(self, message: str, detail: dict):
        super().__init__(message)
        self.detail = detail


def wait_for_publish(client: WeChatClient, publish_id: str, *,
                     timeout: float = 300.0,
                     poll_interval: float = 2.0) -> dict:
    """Wait until WeChat's asynchronous free-publish task is terminal.

    ``freepublish/submit`` only acknowledges that the task was queued.  A
    publish is successful only after ``freepublish/get`` reports status 0.
    """
    deadline = time.monotonic() + timeout
    while True:
        detail = client.freepublish_get(publish_id)
        try:
            status = int(detail["publish_status"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError(
                f"微信发布状态响应无效（publish_id={publish_id}）：{detail}") from exc
        if status == 0:
            return detail
        if status != 1:
            reason = (detail.get("errmsg") or detail.get("message")
                      or _PUBLISH_STATUS_ERRORS.get(status, "未知发布失败"))
            fail_idx = detail.get("fail_idx")
            suffix = f"，失败文章序号：{fail_idx}" if fail_idx is not None else ""
            raise WeChatPublishError(
                f"微信发布失败（状态 {status}：{reason}{suffix}，"
                f"publish_id={publish_id}）", detail)
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"微信发布等待超时（publish_id={publish_id}）。任务可能仍在微信处理中，"
                "请稍后重试以继续查询，勿重复创建发布任务。")
        time.sleep(poll_interval)


def _absolutize_media(url: str) -> str:
    """Reverse of rewriter/localize _relativize_media.

    Drafts store image/asset URLs as relative filesystem paths so
    they work in external markdown editors.  Before sending to the
    WeChat API we must convert them back to absolute server paths
    so ``_resolve_to_file`` can find the local files.

    ``../../media/abc/pic.png`` → ``/media/abc/pic.png``
    ``../../images/abc.png``   → ``/images/abc.png``
    """
    if url.startswith("../../media/"):
        return f"/media/{url[len('../../media/'):]}"
    if url.startswith("../../images/"):
        return f"/images/{url[len('../../images/'):]}"
    return url


def _absolutize_body_md(md: str) -> str:
    """Replace all markdown image URLs in *md* with absolute paths."""
    def _sub(m):
        alt = m.group("alt")
        url = _absolutize_media(m.group("url"))
        return f"![{alt}]({url})"
    return re.sub(r'!\[(?P<alt>[^\]]*)\]\((?P<url>[^)]+)\)', _sub, md)


def _replace_local_video_urls(md: str, source_url: str | None) -> str:
    """Point local-only videos at the public source article for WeChat."""
    source_url = (source_url or "").strip()
    parsed = urlparse(source_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return md
    return _LOCAL_VIDEO_URL_RE.sub(lambda _match: source_url, md)


def _plain_text(md: str) -> str:
    txt = re.sub(r'!\[[^\]]*\]\([^)]*\)', '', md or '')       # images
    txt = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', txt)         # links
    txt = re.sub(r'[#*`>_\-]', '', txt)
    txt = re.sub(r'\s+', ' ', txt).strip()
    return txt


def _resolve_to_file(url: str, config) -> tuple[Path | None, bool]:
    """Resolve an image/media URL to a local file.

    Returns (path, is_temp). Handles local web paths (/media, /images,
    /videos) and best-effort download of remote http(s) images to a temp file.
    """
    if not url:
        return None, False
    if url.startswith("/media/"):
        from app.pipeline.localize import local_media_file
        return local_media_file(url, config), False
    if url.startswith("/images/"):
        p = (config.images_dir / url[len("/images/"):]).resolve()
        return (p if p.exists() else None), False
    if url.startswith("/videos/"):
        p = (config.videos_dir / url[len("/videos/"):]).resolve()
        return (p if p.exists() else None), False
    if url.startswith(("http://", "https://")):
        try:
            resp = httpx.get(url, timeout=30.0, follow_redirects=True)
            resp.raise_for_status()
            ext = Path(urlparse(url).path).suffix or ".jpg"
            fd, tmp = tempfile.mkstemp(suffix=ext)
            Path(tmp).write_bytes(resp.content)
            os.close(fd)
            return Path(tmp), True
        except Exception as exc:  # noqa: BLE001
            logger.warning("wechat: failed to download image %s: %s", url, exc)
            return None, False
    return None, False


def inline_images_base64(html: str, config, *,
                         platform: str = "wechat") -> str:
    """Replace images with platform-compatible base64 data URLs.

    Local and remote images are normalized to JPEG/PNG before embedding so
    copy-paste publishing does not depend on WebP/GIF/BMP/SVG support.
    """
    import base64
    import mimetypes
    mapping: dict[str, str] = {}
    for src in image_srcs(html):
        if src.startswith("data:"):
            continue
        path, is_temp = _resolve_to_file(src, config)
        if not (path and path.exists()):
            mapping[src] = ""       # drop broken image
            continue
        prepared = None
        try:
            prepared = prepare_platform_image(path, platform=platform)
            mime = (mimetypes.guess_type(str(prepared.path))[0]
                    or "image/jpeg")
            b64 = base64.b64encode(prepared.path.read_bytes()).decode("ascii")
            mapping[src] = f"data:{mime};base64,{b64}"
        except ImageConversionError as exc:
            logger.warning("%s image conversion failed for %s: %s",
                           platform, src, exc)
            mapping[src] = ""
        finally:
            if prepared and prepared.is_temp:
                try:
                    prepared.path.unlink()
                except OSError:
                    pass
        if is_temp:
            try:
                path.unlink()
            except OSError:
                pass
    return replace_image_srcs(html, mapping)


def _upload_body_image(client: WeChatClient, path: Path) -> str | None:
    """Upload one body image; returns a WeChat-hosted URL or None."""
    size = path.stat().st_size
    if size <= _UPLOADIMG_MAX:
        try:
            return client.upload_article_image(path)
        except WeChatError as exc:
            logger.warning("uploadimg failed (%s), trying add_material", exc)
    if size <= _MATERIAL_IMG_MAX:
        try:
            return client.add_material("image", path).get("url")
        except WeChatError as exc:
            logger.warning("add_material image failed for %s: %s", path, exc)
    else:
        logger.warning("image too large for WeChat (%d bytes): %s", size, path)
    return None


# WeChat shows the lead article's cover at 2.35:1 and crops that same picture
# to a square for every article under it, keeping the middle. So the canvas is
# 900x383, and anything that has to survive the crop is laid out inside the
# central 383x383 square.
COVER_W, COVER_H = 900, 383
COVER_SAFE = COVER_H
_COVER_FONTS = (
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
)


def _wrap_to_width(draw, text: str, font, limit: int) -> list[str]:
    """Break text into lines no wider than `limit` pixels."""
    lines: list[str] = []
    cur = ""
    for ch in text:
        test = cur + ch
        if cur and draw.textbbox((0, 0), test, font=font)[2] > limit:
            lines.append(cur)
            cur = ch
        else:
            cur = test
    if cur:
        lines.append(cur)
    return lines


def _placeholder_cover(title: str) -> Path | None:
    """Draw a cover for a draft that has no picture of its own.

    A flat colour gets rejected by WeChat's content filter, so this paints a
    gradient with a few accents. Returns None if PIL is unavailable.
    """
    try:
        from PIL import Image, ImageDraw, ImageFont
        w, h = COVER_W, COVER_H
        safe_left = (w - COVER_SAFE) // 2
        img = Image.new("RGB", (w, h))
        draw = ImageDraw.Draw(img)
        # Gradient background (deep blue → darker teal), one row at a time.
        for y in range(h):
            draw.line(
                [(0, y), (w, y)],
                fill=(int(10 + (y / h) * 20),
                      int(20 + (y / h) * 60),
                      int(50 + (y / h) * 40)))
        # Accents: a full-width bar plus glows sitting outside the safe area,
        # where the square crop will drop them without losing anything.
        draw.rectangle([0, 0, w, 3], fill=(0, 180, 160))
        for cx, cy, rad in ((w - 140, 90, 80), (120, h - 80, 60)):
            draw.ellipse([cx - rad, cy - rad, cx + rad, cy + rad],
                         fill=(28, 74, 96))

        text = (title or "Media Agent").strip()
        font = None
        for name in _COVER_FONTS:
            try:
                font = ImageFont.truetype(name, 40)
                break
            except (OSError, IOError):
                continue
        if font is None:
            draw.text((w / 2, h / 2), text[:24], fill=(240, 240, 240),
                      anchor="mm")
        else:
            # Wrap inside the safe square, then centre the block in it, so the
            # title reads whole in both the wide view and the square crop.
            lines = _wrap_to_width(draw, text, font, COVER_SAFE - 56)[:4]
            step = 54
            y_pos = (h - len(lines) * step) / 2
            for line in lines:
                bbox = draw.textbbox((0, 0), line, font=font)
                x_pos = safe_left + (COVER_SAFE - (bbox[2] - bbox[0])) / 2
                draw.text((x_pos + 2, y_pos + 2), line, fill=(0, 0, 0),
                          font=font)
                draw.text((x_pos, y_pos), line, fill=(240, 240, 240),
                          font=font)
                y_pos += step

        fd, tmp = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        img.save(tmp, "PNG")
        return Path(tmp)
    except Exception:
        logger.warning("placeholder cover failed", exc_info=True)
        return None


def publish_article(client: WeChatClient, config, meta: dict,
                    mode: str = "draft", theme: str = "default") -> dict:
    """Publish a draft's 图文 to WeChat.

    ``mode``: "draft" (push to 草稿箱, default) or "publish" (draft + freepublish).
    ``theme``: visual theme id (see formatter._WECHAT_THEMES).
    Returns a JSON-able result dict; raises WeChatError on API failure.
    """
    titles = meta.get("title_candidates") or []
    title = (meta.get("title_cn") or (titles[0] if titles else "")
             or "无标题").strip()[:64]
    body_md = meta.get("body_md", "")
    # Relative paths (../../media/…) → absolute for _resolve_to_file
    body_md = _absolutize_body_md(body_md)
    # WeChat readers cannot access this app's /media paths. Preserve a useful
    # "查看原视频" link by pointing local videos back to the source article.
    body_md = _replace_local_video_urls(body_md, meta.get("source_url"))
    # Themed, inline-styled HTML (spider-media style) for a polished 图文.
    html = render_styled_html(body_md, platform="wechat", theme=theme)

    # 1. Upload every body image, remap srcs.
    temps: list[Path] = []
    mapping: dict[str, str] = {}
    for src in image_srcs(html):
        path, is_temp = _resolve_to_file(src, config)
        if is_temp and path:
            temps.append(path)
        if not path:
            mapping[src] = ""
            continue
        try:
            prepared = prepare_platform_image(
                path, platform="wechat", max_bytes=_UPLOADIMG_MAX)
            if prepared.is_temp:
                temps.append(prepared.path)
            mapping[src] = _upload_body_image(client, prepared.path) or ""
        except ImageConversionError as exc:
            logger.warning("wechat body image conversion failed for %s: %s",
                           src, exc)
            mapping[src] = ""
    html = replace_image_srcs(html, mapping)

    # 2. Cover (thumb) — required by draft/add. Prefer draft.cover_image,
    #    else fall back to the first resolvable body image.
    thumb_media_id = None
    cover_error = ""
    cover_name = meta.get("cover_image")
    cover_path = None
    if cover_name:
        cand = (config.images_dir / cover_name).resolve()
        if cand.exists():
            cover_path = cand
    if cover_path is None:
        for src in image_srcs(markdown_to_html(body_md)):
            p, is_temp = _resolve_to_file(src, config)
            if p and p.exists():
                cover_path = p
                if is_temp:
                    temps.append(p)
                break

    # 3. Last resort: draw a cover, so the push doesn't fail when the draft
    #    has neither a cover of its own nor a usable body image.
    if cover_path is None:
        cover_path = _placeholder_cover(title)
        if cover_path is not None:
            temps.append(cover_path)

    if cover_path is not None:
        try:
            prepared_cover = prepare_platform_image(
                cover_path, platform="wechat",
                max_bytes=_MATERIAL_IMG_MAX)
            cover_path = prepared_cover.path
            if prepared_cover.is_temp:
                temps.append(prepared_cover.path)
        except ImageConversionError as exc:
            cover_error = f"封面格式转换失败：{exc}"
            logger.warning("wechat cover conversion failed: %s", exc)
            cover_path = None

    if cover_path is not None and cover_path.stat().st_size <= _MATERIAL_IMG_MAX:
        try:
            result = client.add_material("image", cover_path)
            thumb_media_id = result.get("media_id")
            if not thumb_media_id:
                logger.warning("add_material returned no media_id: %s", result)
                cover_error = "上传成功但未返回 media_id"
        except WeChatError as exc:
            logger.warning("cover upload failed: %s", exc)
            # Surface the WeChat error to the user
            cover_error = f"微信接口错误 {exc.errcode}: {exc.errmsg}"
    else:
        if cover_path is not None and cover_path.stat().st_size > _MATERIAL_IMG_MAX:
            cover_error = f"封面图片过大 ({cover_path.stat().st_size} bytes > 10MB 限制)"

    # cleanup temp downloads
    for t in temps:
        try:
            t.unlink()
        except OSError:
            pass

    if not thumb_media_id:
        msg = "缺少封面图：请先为草稿设置封面，或确保正文包含可用图片"
        if cover_error:
            msg += f"（{cover_error}）"
        return {"ok": False, "error": msg}

    article = {
        "title": title,
        "author": (config.wechat_author or "").strip(),
        # A written digest when the draft has one. Truncating the body puts
        # half a sentence on the share card, and the half it cuts is the hook.
        "digest": (meta.get("digest") or "").strip()[:120]
                  or _plain_text(body_md)[:120],
        "content": html,
        "thumb_media_id": thumb_media_id,
        "content_source_url": meta.get("source_url") or "",
        "need_open_comment": 1 if getattr(
            config, "wechat_open_comment", True) else 0,
        "only_fans_can_comment": 1 if getattr(
            config, "wechat_fans_only_comment", False) else 0,
    }
    draft_media_id = client.add_draft([article])
    result = {"ok": True, "draft_media_id": draft_media_id, "title": title,
              "mode": mode}
    if mode == "publish":
        result["publish_id"] = client.freepublish_submit(draft_media_id)
    return result


def upload_video(client: WeChatClient, config, draft_id: int,
                 meta: dict) -> dict:
    """Upload a draft's generated explainer video as permanent material.

    Note: the OA API cannot push a standalone video into the feed; this makes
    the video available in 素材库 for manual insertion / mass-send. For true
    video publishing use the 视频号 (Channels) API instead.
    """
    from app.pipeline.video import video_path
    mp4 = video_path(draft_id, config)
    if mp4 is None:
        return {"ok": False, "error": "尚未生成讲解视频，请先在视频页生成。"}
    size = mp4.stat().st_size
    if size > _MATERIAL_VIDEO_MAX:
        return {"ok": False,
                "error": f"视频 {size // 1_000_000}MB 超过公众号素材上限 10MB。"
                         "请缩短视频/降码率,或改用视频号(Channels)API。"}
    titles = meta.get("title_candidates") or []
    title = (meta.get("title_cn") or (titles[0] if titles else "")
             or "视频").strip()[:64]
    data = client.add_material("video", mp4, title=title,
                               introduction=_plain_text(meta.get("body_md",
                                                                 ""))[:120])
    return {"ok": True, "media_id": data.get("media_id"), "title": title,
            "note": "视频已上传到公众号素材库。OA 接口不支持将独立视频直接发到信息流，"
                    "请在公众号后台从素材库插入图文，或使用视频号。"}
