#!/usr/bin/env python3
"""Telegram 频道静态镜像生成器（全量历史 + 完整 UI）。

抓取 https://t.me/s/<CHANNEL>，按 ?before=<id> 翻页拿全量历史，
生成静态 HTML / 归档页 / 搜索索引 / RSS / JSON Feed，
供 GitHub Pages 或任意静态托管使用，不依赖 Cloudflare Pages 或 SSR。

用法:
    python generate.py --channel ixicxx --out docs --site-url https://tg.ixic.eu.org
    python generate.py --source fixtures/telegram.html --out docs   # 离线自测
    python generate.py --source fixtures/page1.html --pages fixtures/page2.html ... --out docs

增量策略:
    - 每次抓第一页；有 cache/posts.json 且无新消息时直接复用全量缓存（每 15 分钟仅 1 次请求）
    - 首次运行或检测到新消息时，自动按 before 翻抓补全历史，最多 --max-pages 页
    - 在线抓取全失败时用 cache/posts.json 全量快照兜底；解析到 0 条时拒绝覆盖站点
    - --check-only 模式仅抓第一页比对指纹，无变化则跳过全站构建，避免空转
"""

import argparse
import email.utils
import hashlib
import html
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bs4 import BeautifulSoup

try:
    from PIL import Image  # 响应式 WebP 缩略图 + 读取原图尺寸（防 CLS）
except ImportError:
    Image = None
try:
    from pypinyin import Style as PyStyle, lazy_pinyin  # 搜索索引拼音/首字母
except ImportError:
    lazy_pinyin = None
    PyStyle = None

DEFAULT_HOSTS = ["t.me", "telegram.dog", "telegram.me"]
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ALLOWED_TAGS = {
    "a", "b", "strong", "i", "em", "u", "s", "br", "code", "pre",
    "blockquote", "ul", "ol", "li", "p", "span", "tg-spoiler",
}
HOME_PAGE_SIZE = 20  # 默认每页展示条数：/ 与 /page/2/ ... 保持原链接不变
PAGE_SIZES = [20, 50, 100, 200, 0]  # 可选每页条数，0 表示全部单页展示
URL_RE = re.compile(r"https?://[^\s<>\"'）)】\]，,。；;]+")
TAG_RE = re.compile(r"#([^\s#<>\"'/]{1,24})")
PUNCT_TAIL = ".,!?;:。！？，、；：）)]】»”’"


def sanitize_html(fragment: str) -> str:
    """清理 Telegram 消息 HTML，只保留安全标签与 http(s) 链接。"""
    soup = BeautifulSoup(fragment, "html.parser")
    for node in list(soup.find_all(True)):
        if node.name not in ALLOWED_TAGS:
            node.decompose()
            continue
        for attr in list(node.attrs):
            # 不保留 class：避免 Telegram 消息里的样式类污染本站组件
            if attr.startswith("on") or attr not in {"href", "title"}:
                del node.attrs[attr]
        if node.name == "a":
            href = node.get("href", "")
            if href.startswith("/"):
                href = "https://t.me" + href
            if not href.startswith(("http://", "https://")):
                node.unwrap()
            else:
                node["href"] = href
                node["rel"] = "noopener noreferrer"
                node["target"] = "_blank"
    return str(soup)


def extract_before(soup: BeautifulSoup) -> str:
    """从 t.me 页面提取下一页 before 参数（更早的消息 ID）。"""
    more = soup.select_one(".tme_messages_more[data-before]")
    if more and more.get("data-before", "").isdigit():
        return more["data-before"]
    prev = soup.select_one('link[rel="prev"][href]')
    if prev:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(prev["href"]).query)
        if qs.get("before") and qs["before"][0].isdigit():
            return qs["before"][0]
    return ""


def parse_channel(raw_html: str, channel: str) -> dict:
    """解析 t.me/s/<channel> 单页，返回频道信息、消息列表（最新在前）与翻页游标。"""
    soup = BeautifulSoup(raw_html, "html.parser")
    title_el = soup.select_one(".tgme_channel_info_header_title")
    desc_el = soup.select_one(".tgme_channel_info_description")
    wraps = soup.select(".tgme_channel_history .tgme_widget_message_wrap")
    if not wraps:
        wraps = soup.select(".tgme_widget_message_wrap")

    posts = []
    for wrap in wraps:
        msg = wrap.select_one(".tgme_widget_message")
        if not msg or "service_message" in (msg.get("class") or []):
            continue
        data_post = msg.get("data-post", "")
        pid = data_post.rsplit("/", 1)[-1] if "/" in data_post else data_post
        if not pid.isdigit():
            continue
        time_el = msg.select_one(".tgme_widget_message_date time")
        dt = time_el.get("datetime", "") if time_el else ""
        text_el = msg.select_one(".tgme_widget_message_text")
        content = sanitize_html(text_el.decode_contents()) if text_el else ""
        plain = text_el.get_text(" ", strip=True) if text_el else ""

        photos = []
        for photo in msg.select(".tgme_widget_message_photo_wrap"):
            match = re.search(r"""url\(['"]?(.*?)['"]?\)""", photo.get("style", ""))
            if match:
                photos.append(match.group(1))

        if not content and not photos:
            continue
        posts.append({
            "id": pid,
            "datetime": dt,
            "content": content,
            "text": plain,
            "photos": photos,
            "url": f"https://t.me/{channel}/{pid}",
        })

    posts.sort(key=lambda p: int(p["id"]), reverse=True)
    return {
        "channel": channel,
        "title": title_el.get_text(strip=True) if title_el else channel,
        "description": desc_el.get_text(" ", strip=True) if desc_el else "",
        "posts": posts,
        "next_before": extract_before(soup),
    }


def fetch_source(channel: str, hosts: list[str], timeout: int, before: str = "") -> tuple[str, str]:
    """轮换多个 Telegram 前端域名抓取单页，返回 (原始 HTML, 来源 URL)。"""
    errors = []
    for host in hosts:
        url = f"https://{host}/s/{channel}" + (f"?before={before}" if before else "")
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                    "Accept": "text/html,application/xhtml+xml",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
            parsed = parse_channel(raw, channel)
            if parsed["posts"]:
                return raw, url
            errors.append(f"{host}: 页面无有效消息（可能限流）")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            errors.append(f"{host}: {exc}")
    raise RuntimeError("所有 Telegram 前端抓取失败 -> " + "; ".join(errors))


MEDIA_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/avif": ".avif",
}
MAX_MEDIA_BYTES = 20 * 1024 * 1024
MEDIA_FETCH_BUDGET = 60.0  # 单张图片本地化总时间预算（秒），避免坏图拖慢整次构建


def media_key(url: str) -> str:
    """图片 URL 的稳定哈希，用作本地文件名。"""
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]


def _media_candidates(url: str) -> list[str]:
    """Telegram 的 cdn1..cdn5.telesco.pe 指向同一批文件，单节点失败可轮换。"""
    out = [url]
    m = re.match(r"^(https?://)cdn\d+(\.telesco\.pe/.*)$", url)
    if m:
        for n in range(1, 6):
            alt = f"{m.group(1)}cdn{n}{m.group(2)}"
            if alt != url:
                out.append(alt)
    return out


MEDIA_HEADERS = {
    "User-Agent": USER_AGENT,
    "Referer": "https://t.me/",
    "Origin": "https://t.me",
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


def stable_media_key(post_id: str, idx: int) -> str:
    """稳定媒体文件名：按 (消息ID, 图片序号)，Telegram 轮换签名 URL 也不影响缓存复用。"""
    return f"p{post_id}-{idx}"


def _sniff_image_ext(data: bytes) -> str:
    """按魔数识别图片格式，部分 CDN 返回 application/octet-stream 也能落盘。"""
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[4:12] in (b"ftypavif", b"ftypavis"):
        return ".avif"
    return ""


def _download_bytes(candidate: str, timeout: int) -> tuple[bytes, str]:
    """下载单个图片候选地址，校验内容确为图片并返回 (bytes, 扩展名)。"""
    req = urllib.request.Request(candidate, headers=MEDIA_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ctype = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
        data = resp.read(MAX_MEDIA_BYTES + 1)
    if not data:
        raise RuntimeError("响应为空")
    if len(data) > MAX_MEDIA_BYTES:
        raise RuntimeError(f"超过大小上限 {len(data)} bytes")
    ext = _sniff_image_ext(data) or MEDIA_EXT.get(ctype, "")
    if not ext:
        raise RuntimeError(f"非图片响应 Content-Type={ctype or '空'}")
    return data, ext


def _proxy_urls(url: str) -> list[str]:
    """公共图片代理兜底：CI 出口被 Telegram CDN 拒绝（403/404/超时）时换网络抓取。"""
    no_scheme = urllib.parse.quote(url.split("://", 1)[-1], safe="")
    full = urllib.parse.quote(url, safe="")
    return [
        f"https://images.weserv.nl/?url={no_scheme}",
        f"https://api.allorigins.win/raw?url={full}",
        f"https://api.codetabs.com/v1/proxy?quest={full}",
    ]


def _embed_media_urls(channel: str, post_id: str, timeout: int) -> list[str]:
    """从单条消息的 embed 页重新解析图片 URL（Telegram 每次加载会轮换签名路径）。"""
    if not channel or not post_id:
        return []
    try:
        req = urllib.request.Request(
            f"https://t.me/{channel}/{post_id}?embed=1&mode=tme",
            headers={"User-Agent": USER_AGENT, "Accept-Language": "zh-CN,zh;q=0.9"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            doc = resp.read(2 * 1024 * 1024).decode("utf-8", "ignore")
    except Exception:
        return []
    out: list[str] = []
    for u in re.findall(r"""https://cdn\d+\.telesco\.pe/file/[^\s"')<>]+""", doc):
        u = u.replace("&amp;", "&")
        if u not in out:
            out.append(u)
    return out


def _fetch_one_media(
    key: str, url: str, media_dir: Path, timeout: int, channel: str = "", post_id: str = ""
) -> tuple[str, str]:
    """下载单张图片并写入稳定文件名 key.*；命中缓存直接复用。返回 (local_url, error)。"""
    for part in media_dir.glob(key + ".*.part"):
        try:
            part.unlink()
        except OSError:
            pass
    # 缓存命中优先选 WebP 主图（排序确定），跳过 .part 与空文件
    for existing in sorted(
        media_dir.glob(key + ".*"),
        key=lambda p: (0 if p.suffix.lower() == ".webp" else 1, p.name),
    ):
        if existing.suffix == ".part" or existing.stat().st_size == 0:
            continue
        return f"/media/{existing.name}", ""
    errors: list[str] = []
    per_try = max(5, min(timeout, 10))
    # 单张图片总时间预算：CDN 整体超时时避免单个坏图把整次构建拖到超时
    deadline = time.monotonic() + MEDIA_FETCH_BUDGET

    def attempt(candidate: str, label: str) -> str:
        if time.monotonic() >= deadline:
            return ""
        try:
            data, ext = _download_bytes(candidate, per_try)
            target = media_dir / (key + ext)
            tmp = target.with_name(target.name + ".part")
            tmp.write_bytes(data)
            tmp.replace(target)
            return f"/media/{target.name}"
        except Exception as exc:
            errors.append(f"{label}:{str(exc)[:60]}")
            return ""

    # 1) 原始地址 + cdn1..5 轮换；每个重试一次，抵御瞬时 404 / 节点未同步
    for candidate in _media_candidates(url):
        if time.monotonic() >= deadline:
            break
        label = candidate.split("/")[2]
        for round_no in (1, 2):
            local = attempt(candidate, f"{label}#{round_no}")
            if local:
                return local, ""
            if round_no == 1 and time.monotonic() < deadline:
                time.sleep(0.8)
    # 2) 重新解析 embed 页拿新签名 URL，再做节点轮换
    embed = _embed_media_urls(channel, post_id, per_try) if time.monotonic() < deadline else []
    for idx, alt in enumerate(embed):
        if time.monotonic() >= deadline:
            break
        local = attempt(alt, f"embed{idx}")
        if local:
            return local, ""
        for host in ("cdn1", "cdn2", "cdn3", "cdn4", "cdn5"):
            variant = re.sub(r"https://cdn\d+\.telesco\.pe", f"https://{host}.telesco.pe", alt)
            if variant == alt:
                continue
            local = attempt(variant, f"embed{idx}-{host}")
            if local:
                return local, ""
    # 3) 公共图片代理兜底
    for target in [url] + embed:
        if time.monotonic() >= deadline:
            break
        for prox in _proxy_urls(target):
            local = attempt(prox, "proxy")
            if local:
                return local, ""
    if time.monotonic() >= deadline:
        errors.append("time budget exceeded")
    return "", "; ".join(errors[:10])


def ensure_responsive(orig_path: Path) -> dict:
    """读取原图宽高（防 CLS）、全尺寸转 WebP 并生成 480/960px 缩略图，返回媒体元数据。"""
    local = f"/media/{orig_path.name}"
    meta = {"orig": local, "w480": "", "w960": "", "w": 0, "h": 0}
    if Image is None or not orig_path.is_file():
        return meta
    to_remove = None
    try:
        with Image.open(orig_path) as im:
            w, h = im.size
            meta["w"], meta["h"] = w, h
            # GIF/WebP/APNG 动图不生成静态 WebP，避免动图变静图
            if getattr(im, "is_animated", False) or (im.format or "").upper() == "GIF":
                return meta
            im.seek(0)
            rgb = im.convert("RGB") if im.mode not in ("RGB", "L") else im
            # 全尺寸 WebP 替换 jpg/png：作为 srcset 最大档与灯箱原图，显著减小站点体积
            if orig_path.suffix.lower() in (".jpg", ".jpeg", ".png"):
                full = orig_path.with_name(orig_path.stem + ".webp")
                if not full.is_file():
                    tmp_full = full.with_suffix(".webp.part")
                    rgb.save(tmp_full, format="WEBP", quality=86, method=4)
                    tmp_full.replace(full)
                meta["orig"] = f"/media/{full.name}"
                to_remove = orig_path
            for width, key in ((480, "w480"), (960, "w960")):
                if w <= width:
                    continue
                target = orig_path.with_name(f"{orig_path.stem}-{width}.webp")
                tmp = target.with_suffix(".webp.part")
                if not target.is_file():
                    ratio = width / w
                    thumb = rgb.resize((width, max(1, round(h * ratio))), Image.Resampling.LANCZOS)
                    thumb.save(tmp, format="WEBP", quality=82, method=4)
                    tmp.replace(target)
                meta[key] = f"/media/{target.name}"
    except Exception as exc:
        print(f"[warn] 缩略图生成失败 {orig_path.name}: {exc}", file=sys.stderr)
    # 文件句柄关闭后再删除原 jpg/png，兼容 Windows
    if to_remove is not None and meta["orig"].endswith(".webp"):
        try:
            to_remove.unlink()
        except OSError:
            pass
    return meta


def migrate_legacy_media(out_dir: Path, media_dir: Path, posts: list[dict]) -> int:
    """把旧版按 URL 哈希命名的媒体复制为稳定文件名 p<id>-<idx>.*，避免重建时丢图。"""
    if not media_dir.is_dir() or not out_dir.is_dir():
        return 0
    copied = 0
    for p in posts:
        html_path = out_dir / "posts" / f"{p['id']}.html"
        if not html_path.is_file():
            continue
        try:
            txt = html_path.read_text(encoding="utf-8")
        except OSError:
            continue
        found = re.findall(r'data-full="(/media/[^"]+)"', txt)
        for idx, orig in enumerate(found):
            src = media_dir / orig.rsplit("/", 1)[-1]
            if not src.is_file():
                continue
            stem, suffix = src.stem, src.suffix
            base = stable_media_key(p["id"], idx)
            if stem == base:
                continue
            dst = media_dir / (base + suffix)
            if not dst.exists():
                try:
                    shutil.copy2(src, dst)
                    copied += 1
                except OSError:
                    pass
            for width in (480, 960):
                thumb = media_dir / f"{stem}-{width}.webp"
                tdst = media_dir / f"{base}-{width}.webp"
                if thumb.is_file() and not tdst.exists():
                    try:
                        shutil.copy2(thumb, tdst)
                    except OSError:
                        pass
    return copied


def download_media(
    items: list[tuple[str, str]], media_dir: Path, timeout: int = 25, channel: str = ""
) -> dict[str, dict]:
    """并发本地化图片。items 为 [(稳定key, url)]，返回 {稳定key: 媒体元数据}。"""
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for key, url in items:
        if not key or key in seen or not url.startswith(("http://", "https://")):
            continue
        seen.add(key)
        pairs.append((key, url))
    if not pairs:
        return {}
    media_dir.mkdir(parents=True, exist_ok=True)

    def work(key: str, url: str) -> tuple[str, str, str]:
        post_id = key[1:].split("-", 1)[0] if key.startswith("p") else ""
        local, err = _fetch_one_media(key, url, media_dir, timeout, channel, post_id)
        return key, local, err

    mapping: dict[str, dict] = {}
    failures: list[tuple[str, str]] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(work, k, u) for k, u in pairs]
        for future in as_completed(futures):
            key, local, err = future.result()
            if local:
                mapping[key] = ensure_responsive(media_dir / local.rsplit("/", 1)[-1])
            else:
                failures.append((key, err))
    print(f"[info] 图片本地化: {len(mapping)}/{len(pairs)} 成功 ({len(failures)} 失败) -> {media_dir}", flush=True)
    for key, err in sorted(failures)[:10]:
        print(f"[warn] 图片 {key} 本地化失败，保留原始链接: {err}", flush=True)
    return mapping


def format_post_time(dt: str) -> tuple[str, str, str]:
    """把 ISO 时间转成 (日期标签, 时刻, 完整标题)，时区 Asia/Shanghai。"""
    if not dt:
        return "", "", ""
    try:
        parsed = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        # 无时区字符串统一按 UTC 处理，避免 Windows 与 Linux Actions 相差 8 小时
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        local = parsed.astimezone(timezone(offset=timedelta(hours=8)))
        weekday = "周" + "一二三四五六日"[local.weekday()]
        return (
            f"{local.year}-{local.month:02d}-{local.day:02d} {weekday}",
            f"{local:%H:%M}",
            f"{local.year}年{local.month}月{local.day}日 {weekday} {local:%H:%M}",
        )
    except ValueError:
        return dt, "", dt


def post_month(dt: str) -> str:
    """取文章所属月份 YYYY-MM，用于归档分组。"""
    if not dt:
        return "未知日期"
    try:
        parsed = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        # 无时区字符串统一按 UTC 处理，避免 Windows 与 Linux Actions 相差 8 小时
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        local = parsed.astimezone(timezone(offset=timedelta(hours=8)))
        return f"{local.year}-{local.month:02d}"
    except ValueError:
        return "未知日期"


def post_title(post: dict) -> str:
    """取文章标题：正文首行截断，纯图片用 #ID。"""
    first = post["text"].splitlines()[0].strip() if post["text"] else ""
    return first[:120] if first else f"#{post['id']}"


STYLE = """
/* Apple HIG / apple.com 风格：SF 字体栈、克制留白、内容优先、无装饰性阴影 */
:root {
  color-scheme:light;
  --bg:#ffffff; --bg-subtle:#f5f5f7; --fill:#f5f5f7; --fill-hover:#ebebef;
  --fg:#1d1d1f; --fg-secondary:#6e6e73; --fg-tertiary:#86868b;
  --link:#0066cc; --accent:#0071e3; --line:#d2d2d7; --line-soft:#e8e8ed;
  --nav-bg:rgba(251,251,253,.82); --mark:#ffe8b3;
}
@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    color-scheme:dark;
    --bg:#000000; --bg-subtle:#161617; --fill:#1d1d1f; --fill-hover:#2c2c2e;
    --fg:#f5f5f7; --fg-secondary:#a1a1a6; --fg-tertiary:#86868b;
    --link:#2997ff; --accent:#2997ff; --line:#38383a; --line-soft:#2c2c2e;
    --nav-bg:rgba(22,22,23,.82); --mark:#5c421d;
  }
}
:root[data-theme="dark"] {
  color-scheme:dark;
  --bg:#000000; --bg-subtle:#161617; --fill:#1d1d1f; --fill-hover:#2c2c2e;
  --fg:#f5f5f7; --fg-secondary:#a1a1a6; --fg-tertiary:#86868b;
  --link:#2997ff; --accent:#2997ff; --line:#38383a; --line-soft:#2c2c2e;
  --nav-bg:rgba(22,22,23,.82); --mark:#5c421d;
}
* { box-sizing:border-box; }
html { scroll-behavior:smooth; }
body { margin:0; background:var(--bg); color:var(--fg);
  font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","SF Pro Display","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
  font-size:17px; line-height:1.58; -webkit-font-smoothing:antialiased; }
:focus-visible { outline:2px solid var(--accent); outline-offset:3px; }
a { color:var(--link); text-decoration:none; }
a:hover { text-decoration:underline; }
p a, li a, blockquote a { text-decoration:underline; text-underline-offset:3px; }
#wrapper { max-width:980px; margin:0 auto; padding:0 22px 80px; }

/* 全局导航条：apple.com 44px 磨砂栏 */
.global-nav { position:sticky; top:0; z-index:30;
  background:var(--nav-bg); backdrop-filter:saturate(180%) blur(20px);
  -webkit-backdrop-filter:saturate(180%) blur(20px); border-bottom:1px solid var(--line-soft); }
.global-nav-inner { max-width:980px; margin:0 auto; height:44px; padding:0 22px;
  display:flex; align-items:center; justify-content:space-between; gap:24px; }
.global-nav a { font-size:12px; color:var(--fg-secondary); white-space:nowrap; }
.global-nav a:hover, .global-nav a.active { color:var(--fg); text-decoration:none; }
.site-nav { display:flex; align-items:center; gap:26px; }

/* 页面头部：大标题 + 简介 + Apple 分段控件 */
.page-head { padding:56px 0 36px; border-bottom:1px solid var(--line-soft); }
.brand-row { display:flex; align-items:center; justify-content:space-between; gap:16px; }
h1 { font-size:32px; font-weight:600; letter-spacing:-.022em; line-height:1.15; margin:0; }
h1 a { color:var(--fg); }
h1 a:hover { text-decoration:none; }
.site-desc { color:var(--fg-secondary); font-size:17px; margin:10px 0 0; }
.site-stat { font-size:13px; color:var(--fg-tertiary); margin-right:14px; white-space:nowrap; }
.header-actions { display:flex; align-items:center; gap:10px; }
.segmented { display:inline-flex; background:var(--fill); border-radius:9px; padding:2px; }
.segmented button { font:inherit; min-height:30px; padding:0 12px; border:0; border-radius:7px;
  background:transparent; color:var(--fg); font-size:12px; cursor:pointer; }
.segmented button[aria-pressed="true"] { background:var(--bg); box-shadow:0 1px 3px rgba(0,0,0,.12); }
.segmented button:hover:not([aria-pressed="true"]) { color:var(--fg-secondary); }

/* 搜索：iOS 风格圆角输入框 */
.search-panel { margin:32px 0 12px; }
.search-wrap { position:relative; display:flex; align-items:center; }
.search-icon { position:absolute; left:14px; color:var(--fg-tertiary); font-size:1.05rem; pointer-events:none; }
.search-input { width:100%; min-height:44px; padding:10px 68px 10px 40px; font:inherit; font-size:15px;
  color:var(--fg); background:var(--fill); border:1px solid transparent;
  border-radius:12px; outline:none; transition:background .16s,border-color .16s,box-shadow .16s; }
.search-input::placeholder { color:var(--fg-tertiary); }
/* 隐藏 WebKit 原生清除按钮，避免与自定义 ✕ 重复 */
.search-input::-webkit-search-cancel-button,
.search-input::-webkit-search-decoration { -webkit-appearance:none; appearance:none; }
.search-input:focus { background:var(--bg); border-color:var(--accent);
  box-shadow:0 0 0 3px color-mix(in srgb, var(--accent) 22%, transparent); }
.search-kbd { position:absolute; right:13px; font-size:11px; color:var(--fg-tertiary);
  border:1px solid var(--line); border-radius:4px; padding:1px 6px; pointer-events:none; }
.search-clear { position:absolute; right:40px; width:26px; height:26px; border:0; border-radius:50%;
  background:var(--fg-tertiary); color:var(--bg); cursor:pointer; font-size:.72rem; line-height:26px; }
.search-meta { font-size:13px; color:var(--fg-secondary); margin:8px 2px 0; }
#search-hits { margin-top:12px; border-top:1px solid var(--line-soft); }
.hit { display:block; padding:14px 12px; border-bottom:1px solid var(--line-soft); }
.hit:hover { background:var(--bg-subtle); text-decoration:none; }
.hit-title { display:block; font-size:16px; font-weight:500; color:var(--fg); }
.hit:hover .hit-title { color:var(--link); }
.hit-meta { font-size:12px; color:var(--fg-tertiary); }
.hit-snippet { display:block; font-size:14px; color:var(--fg-secondary); margin-top:3px; }
mark { background:var(--mark); color:inherit; border-radius:3px; padding:0 2px; }

/* 内容列表：极细分隔线 + 充足留白，无卡片阴影 */
.list-heading { font-size:21px; font-weight:600; letter-spacing:-.018em;
  margin:44px 0 8px; display:flex; flex-wrap:wrap; gap:12px; align-items:baseline; }
.list-heading .count-chip { font-size:13px; font-weight:400; color:var(--fg-tertiary); letter-spacing:0; }
.item { display:grid; grid-template-columns:150px 1fr; gap:28px;
  padding:32px 0; border-bottom:1px solid var(--line-soft); }
.time-box { color:var(--fg-secondary); font-size:13px; line-height:1.45; font-variant-numeric:tabular-nums; }
.time-box time { display:flex; flex-direction:column; color:var(--fg-secondary); }
.time-box .t-clock { font-size:13px; color:var(--fg-tertiary); margin-top:3px; }
.text-box { overflow-wrap:anywhere; min-width:0; }
.text-box p { margin:0 0 14px; }
.text-box a { overflow-wrap:anywhere; }
.text-box img { max-width:100%; height:auto; display:block; margin:20px 0; }
.text-box blockquote { margin:16px 0; padding:2px 0 2px 14px;
  border-left:2px solid var(--line); color:var(--fg-secondary); }
.text-box pre { background:var(--bg-subtle); border-radius:10px;
  padding:12px 14px; overflow-x:auto; font-size:14px; }
.photo-btn { display:block; width:100%; padding:0; margin:20px 0; border:0;
  background:var(--bg-subtle); cursor:zoom-in; border-radius:18px; overflow:hidden; }
.photo-btn img { width:100%; height:auto; max-height:560px; margin:0; object-fit:contain;
  display:block; border-radius:18px; }
.post-nav { margin-top:18px; font-size:13px; color:var(--fg-tertiary);
  display:flex; flex-wrap:wrap; gap:14px; align-items:center; }
.post-nav a { color:var(--fg-tertiary); }
.post-nav a:hover { color:var(--link); }
.post-nav .id-chip { font-variant-numeric:tabular-nums; }
.share-btn { min-height:36px; padding:0 14px; border:1px solid var(--line);
  border-radius:980px; background:var(--bg-subtle); color:var(--link);
  font:inherit; font-size:13px; cursor:pointer; }
.share-btn:hover { background:var(--fill-hover); }
.share-btn:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
@media (max-width:600px) { .share-btn { min-height:44px; } }
.kbd-active { box-shadow:0 0 0 2px var(--accent); border-radius:12px; }

/* 灯箱：全屏深色磨砂 + 44px 控制按钮（HIG 最小点击目标） */
.lightbox { position:fixed; inset:0; padding:0; border:0; background:transparent; z-index:1000;
  width:100vw; height:100vh; max-width:100vw; max-height:100vh; margin:0; overflow:hidden;
  display:flex; align-items:center; justify-content:center; }
.lightbox[popover] { display:none; }
.lightbox[popover]:popover-open, .lightbox.open { display:flex; }
.lightbox::backdrop { background:rgba(0,0,0,.9); backdrop-filter:blur(20px); -webkit-backdrop-filter:blur(20px); }
.lb-img { display:block; max-width:92vw; max-height:86vh; width:auto; height:auto; object-fit:contain; }
.lb-close, .lb-nav { position:fixed; border:0; border-radius:50%; background:rgba(255,255,255,.14);
  color:#fff; cursor:pointer; font:inherit; transition:background .16s; }
.lb-close:hover, .lb-nav:hover { background:rgba(255,255,255,.28); }
.lb-close { top:20px; right:20px; width:44px; height:44px; font-size:1.1rem; line-height:44px; }
.lb-nav { top:50%; transform:translateY(-50%); width:44px; height:44px; font-size:1.5rem; line-height:40px; }
.lb-prev { left:20px; } .lb-next { right:20px; }
.lb-nav[hidden] { display:none; }
.lb-count { position:fixed; bottom:24px; left:50%; transform:translateX(-50%);
  font-size:13px; color:rgba(255,255,255,.8); background:rgba(255,255,255,.12);
  padding:4px 14px; border-radius:999px; }

/* 分页：胶囊数字 + 极细顶线 */
.page-bar { margin:44px 0 0; padding:28px 0 0; border-top:1px solid var(--line-soft); text-align:center; }
.page-bar .pg-info { color:var(--fg-tertiary); font-size:13px; margin:0 0 16px; }
.pg-links { display:flex; flex-wrap:wrap; justify-content:center; align-items:center; gap:6px; }
.pg-btn, .pg-num { display:inline-flex; align-items:center; justify-content:center;
  min-width:36px; height:36px; padding:0 13px; border:0; border-radius:980px;
  font-size:14px; color:var(--fg-secondary); background:transparent; }
.pg-btn:hover, .pg-num:hover { background:var(--fill); color:var(--fg); text-decoration:none; }
.pg-num.cur, .pg-num.cur:hover { background:var(--accent); color:#fff; }
.pg-btn.disabled { opacity:.35; pointer-events:none; }
.pg-dots { color:var(--fg-tertiary); padding:0 4px; }
.page-bar .pg-archive { display:inline-block; margin-top:18px; font-size:13px; color:var(--link); }
.page-bar .pg-archive:hover { text-decoration:underline; }
/* 每页条数选择：原生 select，贴合 iOS 滚轮与 Apple HIG 触控尺寸 */
.pg-size-row { display:flex; justify-content:center; align-items:center; gap:8px;
  margin:0 0 16px; font-size:13px; color:var(--fg-tertiary); }
.pg-size-select { appearance:none; -webkit-appearance:none; min-height:36px; padding:0 30px 0 12px;
  font:inherit; font-size:13px; color:var(--fg); background:var(--fill) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='10' height='6' viewBox='0 0 10 6'%3E%3Cpath d='M1 1l4 4 4-4' fill='none' stroke='%236e6e73' stroke-width='1.4' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E") no-repeat right 11px center;
  border:0; border-radius:980px; cursor:pointer; outline:none; }
.pg-size-select:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
@media (max-width:600px) {
  .pg-size-select { min-height:44px; }
}

/* 独立文章页 */
.post-header { margin:44px 0 8px; padding-bottom:24px; border-bottom:1px solid var(--line-soft); }
.post-header .back-link { display:inline-block; font-size:14px; color:var(--link); margin-bottom:14px; }
.post-header h2 { font-size:34px; font-weight:600; letter-spacing:-.022em; line-height:1.2; margin:0 0 12px; }
.post-header .time { font-size:13px; color:var(--fg-tertiary); }
.pager { display:grid; grid-template-columns:1fr 1fr; gap:16px;
  margin:44px 0 0; padding-top:24px; border-top:1px solid var(--line-soft); }
.pager a { display:block; padding:18px 20px; background:var(--bg-subtle);
  border-radius:18px; font-size:15px; color:var(--fg); }
.pager a:hover { background:var(--fill-hover); text-decoration:none; }
.pager a span { display:block; font-size:12px; color:var(--fg-secondary); margin-bottom:4px; }
.pager .next { text-align:right; }

/* 归档页 */
.month-nav { display:flex; flex-wrap:wrap; gap:8px; margin:0 0 36px; }
.month-nav a { font-size:13px; font-variant-numeric:tabular-nums; padding:6px 13px;
  border-radius:980px; background:var(--bg-subtle); color:var(--fg-secondary); }
.month-nav a:hover { background:var(--fill-hover); color:var(--fg); text-decoration:none; }
.archive-month { margin:0 0 40px; scroll-margin-top:76px; }
.archive-month summary { display:flex; align-items:center; gap:10px; cursor:pointer;
  list-style:none; padding:0 0 10px; border-bottom:1px solid var(--line-soft);
  font-size:24px; font-weight:600; letter-spacing:-.018em; color:var(--fg); }
.archive-month summary::-webkit-details-marker { display:none; }
.archive-month summary::before { content:'▸'; font-size:14px; color:var(--fg-tertiary);
  transition:transform .16s; }
.archive-month[open] summary::before { transform:rotate(90deg); }
.month-name { font-variant-numeric:tabular-nums; }
.month-count { font-size:12px; font-weight:500; letter-spacing:0;
  padding:2px 10px; border-radius:980px; background:var(--bg-subtle); color:var(--fg-secondary); }
.archive-row { display:flex; gap:16px; align-items:baseline; padding:10px 8px;
  border-bottom:1px solid var(--line-soft); font-size:15px; }
.archive-row:hover { background:var(--bg-subtle); }
.archive-row .day { color:var(--fg-tertiary); font-size:13px; min-width:82px; font-variant-numeric:tabular-nums; }
.archive-row .anon { margin-left:auto; color:var(--fg-tertiary); font-size:13px; }

/* 话题 / 链接导航：延续归档的克制列表，胶囊计数 */
.nav-count { font-size:11px; color:var(--fg-tertiary); margin-left:5px; font-variant-numeric:tabular-nums; }
.link-filter-wrap { margin:0 0 28px; }
.link-filter-wrap .search-input { min-height:40px; font-size:14px; }
.link-row { align-items:center; gap:12px; }
.link-url { min-width:0; overflow-wrap:anywhere; font-size:14px; }
.link-row[hidden], .link-group[hidden] { display:none; }

/* 相关文章：无阴影双列卡片 */
.related { margin:44px 0 0; padding-top:28px; border-top:1px solid var(--line-soft); }
.related-heading { font-size:21px; font-weight:600; letter-spacing:-.018em; margin:0 0 18px; }
.related-grid { display:grid; grid-template-columns:repeat(2, minmax(0, 1fr)); gap:12px; }
.related-card { display:flex; flex-direction:column; gap:6px; padding:18px 20px;
  background:var(--bg-subtle); border-radius:18px; color:var(--fg); }
.related-card:hover { background:var(--fill-hover); text-decoration:none; }
.related-meta { font-size:12px; color:var(--fg-tertiary); font-variant-numeric:tabular-nums; }
.related-title { font-size:15px; font-weight:500; line-height:1.4;
  display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; }

/* 页脚：apple.com 小字多列 */
footer { margin-top:72px; padding:24px 0 40px; border-top:1px solid var(--line-soft);
  color:var(--fg-tertiary); font-size:12px; line-height:1.6; }
.footer-links { display:flex; flex-wrap:wrap; gap:8px 22px; margin-bottom:10px; }
footer a { color:var(--fg-secondary); }
footer a:hover { color:var(--fg); }

.to-top { position:fixed; right:20px; bottom:22px; z-index:15; width:44px; height:44px;
  padding:0; border:1px solid var(--line-soft); border-radius:50%; font:inherit; font-size:1.1rem;
  color:var(--fg-secondary); background:var(--nav-bg); backdrop-filter:blur(12px);
  opacity:0; pointer-events:none; transform:translateY(8px); transition:opacity .2s,transform .2s; }
.to-top.show { opacity:1; pointer-events:auto; transform:translateY(0); }
.to-top:hover { color:var(--fg); }

@media (max-width:620px) {
  #wrapper { padding:0 18px 60px; }
  .global-nav-inner { padding:0 18px; gap:12px; overflow-x:auto;
    -webkit-overflow-scrolling:touch; scrollbar-width:none; }
  .global-nav-inner::-webkit-scrollbar { display:none; }
  .global-nav-inner > a, .site-nav { flex:0 0 auto; }
  .site-nav { gap:16px; }
  .page-head { padding:36px 0 24px; }
  h1 { font-size:28px; }
  .site-desc { font-size:15px; }
  .site-stat { display:none; }
  .item { grid-template-columns:1fr; gap:8px; padding:24px 0; }
  .time-box time { flex-direction:row; gap:8px; align-items:baseline; }
  .time-box .t-clock { margin-top:0; }
  .search-kbd { display:none; }
  .search-input { padding-right:38px; }
  .photo-btn, .photo-btn img { border-radius:14px; }
  .photo-btn img { max-height:420px; }
  .post-header h2 { font-size:26px; }
  .pager { grid-template-columns:1fr; }
  .archive-row .day { min-width:68px; }
  .related-grid { grid-template-columns:1fr; }
}
@media (prefers-reduced-motion: reduce) {
  html { scroll-behavior:auto; }
  *, *::before, *::after { transition-duration:.01ms !important; animation-duration:.01ms !important; }
}
"""


SEARCH_JS = r"""
(function () {
  var input = document.getElementById('q');
  var box = document.getElementById('search-hits');
  var meta = document.getElementById('search-meta');
  var clearBtn = document.getElementById('search-clear');
  var hideIds = (document.body.getAttribute('data-hide-on-search') || '').split(',').filter(Boolean);
  var indexUrl = document.body.getAttribute('data-index') || 'search-index.json';
  var fromPath = location.pathname;
  if (!/^\/(page\/\d+|per\/\d+(\/\d+)?|all|archive|topics|links)?\/?$/.test(fromPath)) fromPath = '';
  var data = null, timer = null, loading = false;
  // 安全高亮：用 DOM 文本节点 + <mark> 构造，避免 innerHTML 注入；支持多关键词
  function escapeRe(s) { return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'); }
  function appendHighlight(parent, text, terms) {
    // 长词优先，避免「中 中国」时把「中国」拆成「中」+「国」
    var ordered = terms.slice().sort(function (a, b) { return b.length - a.length; });
    var re = new RegExp('(' + ordered.map(escapeRe).join('|') + ')', 'gi');
    text.split(re).forEach(function (part) {
      if (!part) return;
      if (terms.some(function (t) { return part.toLocaleLowerCase() === t; })) {
        var mark = document.createElement('mark');
        mark.textContent = part;
        parent.appendChild(mark);
      } else {
        parent.appendChild(document.createTextNode(part));
      }
    });
  }
  function snippet(text, terms) {
    var lower = text.toLocaleLowerCase();
    var idx = -1, len = 0;
    terms.forEach(function (t) {
      var p = lower.indexOf(t);
      if (p !== -1 && (idx === -1 || p < idx)) { idx = p; len = t.length; }
    });
    if (idx < 0) return text.slice(0, 120);
    var start = Math.max(0, idx - 40);
    var end = Math.min(text.length, idx + len + 80);
    return (start ? '…' : '') + text.slice(start, end) + (end < text.length ? '…' : '');
  }
  function clearView() {
    box.hidden = true; box.textContent = '';
    hideIds.forEach(function (id) { var el = document.getElementById(id); if (el) el.hidden = false; });
    if (meta) meta.textContent = '';
    if (clearBtn) clearBtn.hidden = true;
  }
  function run(q) {
    q = q.trim().toLocaleLowerCase();
    if (!q) { clearView(); return; }
    if (clearBtn) clearBtn.hidden = false;
    if (data) { render(q); return; }
    if (loading) return; // 加载完成后统一以输入框当前值为准渲染，避免过期结果
    loading = true;
    if (meta) meta.textContent = '正在加载搜索索引…';
    fetch(indexUrl).then(function (r) {
      if (!r.ok) throw new Error('bad status');
      return r.json();
    }).then(function (j) {
      data = j.items || []; loading = false;
      // 以输入框当前值为准：加载期间清空输入时不再渲染过期结果
      var cur = input.value.trim().toLocaleLowerCase();
      if (!cur) { clearView(); return; }
      render(cur);
    }).catch(function () {
      loading = false;
      if (meta) meta.textContent = '搜索索引加载失败，请刷新重试';
    });
  }
  function render(q) {
    var terms = q.trim().split(/\s+/).filter(Boolean);
    var hits = data.filter(function (p) {
      var hay = (p.id + ' ' + p.title + ' ' + p.text + ' ' + (p.pinyin || '')).toLocaleLowerCase();
      return terms.every(function (t) { return hay.indexOf(t) !== -1; });
    });
    hideIds.forEach(function (id) { var el = document.getElementById(id); if (el) el.hidden = true; });
    box.textContent = '';
    if (meta) meta.textContent = '找到 ' + hits.length + ' 条结果' + (hits.length > 100 ? '（显示前 100 条）' : '');
    if (!hits.length) {
      var empty = document.createElement('p');
      empty.className = 'search-meta'; empty.textContent = '没有匹配的文章';
      box.appendChild(empty); box.hidden = false; return;
    }
    hits.slice(0, 100).forEach(function (p) {
      var a = document.createElement('a');
      a.className = 'hit';
      a.href = p.href + (fromPath ? '?from=' + encodeURIComponent(fromPath) : '');
      var t = document.createElement('span'); t.className = 'hit-title';
      appendHighlight(t, p.title || ('#' + p.id), terms);
      var m = document.createElement('span'); m.className = 'hit-meta';
      m.textContent = (p.date || '') + ' · #' + p.id;
      var s = document.createElement('span'); s.className = 'hit-snippet';
      appendHighlight(s, snippet(p.text || '', terms), terms);
      a.appendChild(t); a.appendChild(m); a.appendChild(s);
      box.appendChild(a);
    });
    box.hidden = false;
  }
  input.addEventListener('input', function () {
    clearTimeout(timer); timer = setTimeout(function () { run(input.value); }, 120);
  });
  if (clearBtn) clearBtn.addEventListener('click', function () {
    input.value = ''; clearView(); input.focus();
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === '/' && !e.ctrlKey && !e.metaKey && !e.altKey) {
      var tag = (document.activeElement && document.activeElement.tagName) || '';
      if (tag !== 'INPUT' && tag !== 'TEXTAREA') { e.preventDefault(); input.focus(); }
    } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault(); input.focus(); input.select();
    } else if (e.key === 'Escape' && document.activeElement === input) {
      input.value = ''; clearView(); input.blur();
    }
  });
})();
"""

UI_JS = r"""
(function () {
  // 1. Apple HIG 分段控件：自动 / 浅色 / 深色，localStorage 持久化
  var seg = document.getElementById('theme-seg');
  function current() {
    var v = null;
    try { v = localStorage.getItem('ixic-theme'); } catch (e) {}
    return (v === 'light' || v === 'dark') ? v : 'auto';
  }
  function applyTheme(mode) {
    if (mode === 'auto') document.documentElement.removeAttribute('data-theme');
    else document.documentElement.setAttribute('data-theme', mode);
    try { localStorage.setItem('ixic-theme', mode); } catch (e) {}
    if (seg) seg.querySelectorAll('button[data-mode]').forEach(function (b) {
      b.setAttribute('aria-pressed', b.getAttribute('data-mode') === mode ? 'true' : 'false');
    });
  }
  applyTheme(current());
  if (seg) seg.addEventListener('click', function (e) {
    var b = e.target.closest('button[data-mode]');
    if (b) applyTheme(b.getAttribute('data-mode'));
  });

  // 2. 返回顶部按钮
  var topBtn = document.getElementById('to-top');
  if (topBtn) {
    var onScroll = function () { topBtn.classList.toggle('show', window.scrollY > 400); };
    window.addEventListener('scroll', onScroll, { passive: true });
    onScroll();
    topBtn.addEventListener('click', function () {
      window.scrollTo({ top: 0, behavior: 'smooth' });
    });
  }

  // 3. 多图灯箱：按 post 分组，支持左右切换 / 键盘 / 点击背景关闭；不支持 Popover API 的旧浏览器走 .open 类降级
  var activePopover = null, activeBtns = [], activeIdx = 0;
  function canPopover(el) { return !!el && typeof el.showPopover === 'function'; }
  function isOpen(el) {
    if (!el) return false;
    if (typeof el.matches === 'function') {
      try { if (el.matches(':popover-open')) return true; } catch (err) {}
    }
    return el.classList.contains('open');
  }
  function closeBox(el) {
    if (!el) return;
    if (canPopover(el)) { try { el.hidePopover(); } catch (err) {} }
    el.classList.remove('open');
    var img = el.querySelector('.lb-img');
    if (img) img.style.transform = '';
  }
  function showAt(idx) {
    if (!activePopover || !activeBtns.length) return;
    activeIdx = (idx + activeBtns.length) % activeBtns.length;
    var img = activePopover.querySelector('.lb-img');
    var src = activeBtns[activeIdx].getAttribute('data-full') ||
              activeBtns[activeIdx].querySelector('img').getAttribute('src');
    var alt = activeBtns[activeIdx].querySelector('img').getAttribute('alt') || '';
    img.src = src; img.alt = alt;
    var count = activePopover.querySelector('.lb-count');
    if (count) count.textContent = activeBtns.length > 1 ? (activeIdx + 1) + ' / ' + activeBtns.length : '';
    var prev = activePopover.querySelector('.lb-prev');
    var next = activePopover.querySelector('.lb-next');
    if (prev) prev.hidden = activeBtns.length < 2;
    if (next) next.hidden = activeBtns.length < 2;
  }
  document.addEventListener('click', function (e) {
    var trigger = e.target.closest('.photo-btn[data-lb]');
    if (trigger) {
      var id = trigger.getAttribute('data-lb');
      var box = document.getElementById(id);
      activePopover = box;
      activeBtns = Array.prototype.slice.call(document.querySelectorAll('.photo-btn[data-lb="' + id + '"]'));
      showAt(activeBtns.indexOf(trigger));
      if (!canPopover(box)) box.classList.add('open');
      return;
    }
    var nav = e.target.closest('.lb-nav');
    if (nav && activePopover) {
      e.preventDefault();
      showAt(activeIdx + (nav.classList.contains('lb-next') ? 1 : -1));
      return;
    }
    if (e.target.closest('.lb-close') && !canPopover(activePopover)) {
      closeBox(activePopover);
      return;
    }
    // 点击图片外的空白区域关闭灯箱
    if (e.target.classList && e.target.classList.contains('lightbox') && activePopover) {
      closeBox(activePopover);
    }
  });
  document.addEventListener('keydown', function (e) {
    if (!isOpen(activePopover)) return;
    if (e.key === 'ArrowLeft') { e.preventDefault(); showAt(activeIdx - 1); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); showAt(activeIdx + 1); }
    else if (e.key === 'Escape' && !canPopover(activePopover)) closeBox(activePopover);
  });
  // 触屏手势：左右滑动切图，双指缩放
  var touchStart = null, pinchStart = 0;
  document.addEventListener('touchstart', function (e) {
    if (!isOpen(activePopover)) return;
    if (e.touches.length === 2) {
      var dx = e.touches[0].clientX - e.touches[1].clientX;
      var dy = e.touches[0].clientY - e.touches[1].clientY;
      pinchStart = Math.sqrt(dx * dx + dy * dy);
      touchStart = null;
    } else if (e.touches.length === 1) {
      touchStart = { x: e.touches[0].clientX, y: e.touches[0].clientY };
      pinchStart = 0;
    }
  }, { passive: true });
  document.addEventListener('touchmove', function (e) {
    if (!isOpen(activePopover) || e.touches.length !== 2 || !pinchStart) return;
    var dx = e.touches[0].clientX - e.touches[1].clientX;
    var dy = e.touches[0].clientY - e.touches[1].clientY;
    var scale = Math.min(3, Math.max(1, Math.sqrt(dx * dx + dy * dy) / pinchStart));
    var img = activePopover.querySelector('.lb-img');
    if (img) img.style.transform = 'scale(' + scale.toFixed(2) + ')';
  }, { passive: true });
  document.addEventListener('touchend', function (e) {
    if (!isOpen(activePopover)) return;
    if (e.touches.length === 0) {
      var img = activePopover.querySelector('.lb-img');
      if (img) img.style.transform = '';
      if (touchStart && activeBtns.length > 1) {
        var t = e.changedTouches[0];
        var dx = t.clientX - touchStart.x, dy = t.clientY - touchStart.y;
        if (Math.abs(dx) > 44 && Math.abs(dx) > Math.abs(dy) * 1.4) showAt(activeIdx + (dx < 0 ? 1 : -1));
      }
      touchStart = null; pinchStart = 0;
    }
  }, { passive: true });

  // 4. 每页条数切换：按当前页首条文章的位置定位目标页，避免切档后跳回第一页
  var sizeSel = document.getElementById('pg-size-select');
  if (sizeSel) sizeSel.addEventListener('change', function () {
    var next = parseInt(sizeSel.value, 10);
    var base = document.body.getAttribute('data-site-url') || '';
    var start = parseInt(document.body.getAttribute('data-start') || '0', 10);
    var page = next === 0 ? 1 : Math.floor(start / next) + 1;
    var href;
    if (next === 0) href = base + '/all/';
    else if (next === 20) href = page === 1 ? base + '/' : base + '/page/' + page + '/';
    else href = page === 1 ? base + '/per/' + next + '/' : base + '/per/' + next + '/' + page + '/';
    window.location.href = href;
  });

  // 5. 分享本文：优先 Web Share API，降级复制链接
  var shareBtn = document.getElementById('share-btn');
  if (shareBtn) shareBtn.addEventListener('click', function () {
    var url = location.href;
    if (navigator.share) {
      navigator.share({ title: document.title, url: url }).catch(function () {});
    } else if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(url).then(function () {
        shareBtn.textContent = '已复制链接';
        setTimeout(function () { shareBtn.textContent = '分享本文'; }, 1800);
      }).catch(function () {});
    }
  });

  // 6. 键盘导航：J/K 上下条，G 首页，H 归档
  var kbdIdx = -1;
  document.addEventListener('keydown', function (e) {
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    var tag = (document.activeElement && document.activeElement.tagName) || '';
    if (tag === 'INPUT' || tag === 'TEXTAREA' || isOpen(activePopover)) return;
    var key = e.key.toLowerCase();
    var base = document.body.getAttribute('data-site-url') || '';
    if (key === 'g') { window.location.href = base + '/'; return; }
    if (key === 'h') { window.location.href = base + '/archive/'; return; }
    if (key !== 'j' && key !== 'k') return;
    var rows = Array.prototype.slice.call(document.querySelectorAll('.item, .archive-row'));
    if (!rows.length) return;
    e.preventDefault();
    kbdIdx = Math.min(rows.length - 1, Math.max(0, kbdIdx + (key === 'j' ? 1 : -1)));
    rows.forEach(function (r, i) { r.classList.toggle('kbd-active', i === kbdIdx); });
    rows[kbdIdx].scrollIntoView({ behavior: 'smooth', block: 'center' });
  });

  // 7. PWA：注册 Service Worker，缓存已访问页与本地图片
  if ('serviceWorker' in navigator && location.protocol.indexOf('http') === 0) {
    navigator.serviceWorker.register('/sw.js').catch(function () {});
  }

  // 8. 返回来源列表位置：读取 ?from= 并同步返回链接与上下篇导航
  var from = new URLSearchParams(location.search).get('from') || '/';
    if (!/^\/(page\/\d+|per\/\d+(\/\d+)?|all|archive|topics|links)?\/?$/.test(from)) from = '/';
  var back = document.querySelector('.back-link');
  if (back) {
    back.setAttribute('href', (document.body.getAttribute('data-site-url') || '') + from);
    back.textContent = from === '/archive/' ? '← 返回归档'
      : (from === '/topics/' ? '← 返回话题'
      : (from === '/links/' ? '← 返回链接'
      : (from === '/' ? '← 返回首页' : '← 返回列表')));
  }
  document.querySelectorAll('.pager a').forEach(function (a) {
    a.setAttribute('href', a.getAttribute('href') + '?from=' + from);
  });

  // 9. 链接导航页：纯前端过滤域名 / URL / 来源标题
  var linkFilter = document.getElementById('link-filter');
  if (linkFilter) {
    var linkRows = Array.prototype.slice.call(document.querySelectorAll('.link-row'));
    var linkGroups = Array.prototype.slice.call(document.querySelectorAll('.link-group'));
    var linkMeta = document.getElementById('link-filter-meta');
    linkFilter.addEventListener('input', function () {
      var terms = linkFilter.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
      var shown = 0;
      linkRows.forEach(function (row) {
        var key = row.getAttribute('data-key') || '';
        var ok = terms.every(function (t) { return key.indexOf(t) !== -1; });
        row.hidden = !ok;
        if (ok) shown++;
      });
      linkGroups.forEach(function (g) {
        g.hidden = !g.querySelector('.link-row:not([hidden])');
      });
      if (linkMeta) linkMeta.textContent = terms.length ? '匹配 ' + shown + ' 条链接' : '';
    });
  }
})();
"""

# 静态资源内容版本号：内容变则缓存失效，内容不变则构建保持逐字节确定性
ASSET_VER = hashlib.sha256((STYLE + SEARCH_JS + UI_JS).encode("utf-8")).hexdigest()[:8]
# 生成器版本：代码升级后强制全量重建一次，避免 --check-only 误判为无变化
try:
    GENERATOR_VER = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:8]
except OSError:
    GENERATOR_VER = "unknown"


def render_page(
    title: str,
    description: str,
    body: str,
    site_url: str,
    channel: str,
    *,
    active: str = "home",
    og_image: str = "",
    search: bool = False,
    index_path: str = "search-index.json",
    hide_on_search: str = "",
    body_attrs: str = "",
    canonical_path: str = "/",
    stats: str = "",
    published: str = "",
    is_post: bool = False,
    last_updated: str = "",
    noindex: bool = False,
) -> str:
    """渲染完整 HTML 页面，含深色模式、OG/JSON-LD、PWA 与可选的纯前端搜索。"""
    esc = lambda s: html.escape(s, quote=True)
    desc = description or f"{title} · Telegram 频道静态镜像"
    page_url = site_url.rstrip("/") + canonical_path
    og = f'<meta property="og:image" content="{esc(og_image)}">\n' if og_image else ""
    tw = f'<meta name="twitter:image" content="{esc(og_image)}">\n' if og_image else ""
    article_meta = (
        f'<meta property="article:published_time" content="{esc(published)}">\n'
        f'<meta property="article:modified_time" content="{esc(published)}">\n'
        if is_post and published else ""
    )
    structured = [
        {"@context": "https://schema.org", "@type": "WebSite",
         "name": title if not is_post else f"{channel} · 静态镜像",
         "url": site_url + "/", "description": desc}
    ]
    if is_post:
        structured.append({
            "@context": "https://schema.org", "@type": "BlogPosting",
            "headline": title, "description": desc, "datePublished": published, "dateModified": published,
            "mainEntityOfPage": {"@type": "WebPage", "@id": page_url},
            "author": {"@type": "Organization", "name": channel},
            "publisher": {"@type": "Organization", "name": channel},
            "url": page_url,
            **({"image": og_image} if og_image else {}),
        })
    ld_json = json.dumps(structured if len(structured) > 1 else structured[0],
                         ensure_ascii=False).replace("</", "<\\/")
    updated_html = f'最近更新 {esc(last_updated)} · ' if last_updated else ""
    search_html = ""
    if search:
        search_html = (
            '<section class="search-panel"><div class="search-wrap">'
            '<span class="search-icon" aria-hidden="true">⌕</span>'
            '<input id="q" class="search-input" type="search" placeholder="搜索标题、正文或拼音，空格组合多词…" '
            'aria-label="搜索文章" autocomplete="off">'
            '<button id="search-clear" class="search-clear" type="button" aria-label="清空搜索" hidden>✕</button>'
            '<kbd class="search-kbd" aria-hidden="true">/</kbd>'
            '</div><div id="search-meta" class="search-meta" aria-live="polite"></div>'
            '<div id="search-hits" hidden></div></section>'
        )
    css_url = f'{site_url}/assets/site.css?v={ASSET_VER}'
    ui_url = f'{site_url}/assets/ui.js?v={ASSET_VER}'
    search_js_tag = (
        f'<script src="{site_url}/assets/search.js?v={ASSET_VER}" defer></script>'
        if search else ""
    )
    stats_html = f'<span class="site-stat">{esc(stats)}</span>' if stats else ""
    attrs = f' {body_attrs.strip()}' if body_attrs.strip() else ""
    nav_items = [
        ("home", "首页", f"{site_url}/"),
        ("archive", "全部归档", f"{site_url}/archive/"),
        ("topics", "话题", f"{site_url}/topics/"),
        ("links", "链接", f"{site_url}/links/"),
        ("rss", "RSS", f"{site_url}/rss.xml"),
        ("tg", "Telegram", f"https://t.me/{channel}"),
    ]
    nav_parts = []
    for key, label, url in nav_items:
        cls = ' class="active"' if key == active else ""
        cur = ' aria-current="page"' if key == active else ""
        ext = ' target="_blank" rel="noopener"' if key == "tg" else ""
        nav_parts.append(f'<a href="{esc(url)}"{cls}{cur}{ext}>{label}</a>')
    nav = "".join(nav_parts)
    return f"""<!DOCTYPE html>
<html lang="zh-cn">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="generator" content="tg-static-mirror-{GENERATOR_VER}">
<meta name="theme-color" content="#ffffff" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#000000" media="(prefers-color-scheme: dark)">
<title>{esc(title)}</title>
<meta name="description" content="{esc(desc)}">
<meta property="og:type" content="{'article' if is_post else 'website'}">
<meta property="og:site_name" content="{esc(channel)}">
<meta property="og:locale" content="zh_CN">
<meta property="og:title" content="{esc(title)}">
<meta property="og:description" content="{esc(desc)}">
<meta property="og:url" content="{esc(page_url)}">
{og}{article_meta}<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{esc(title)}">
<meta name="twitter:description" content="{esc(desc)}">
{tw}<link rel="canonical" href="{esc(page_url)}">
{'<meta name="robots" content="noindex,follow">' if noindex else ''}
<link rel="alternate" type="application/rss+xml" title="{esc(title)}" href="{esc(site_url)}/rss.xml">
<link rel="alternate" type="application/feed+json" title="{esc(channel)} JSON Feed" href="{esc(site_url)}/feed.json">
<link rel="manifest" href="{esc(site_url)}/manifest.webmanifest">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<link rel="apple-touch-icon" href="{esc(site_url)}/icon-192.png">
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><text y='26' font-size='26'>📡</text></svg>">
<script type="application/ld+json">{ld_json}</script>
<script>(function(){{try{{var t=localStorage.getItem('ixic-theme');if(t==='light'||t==='dark')document.documentElement.setAttribute('data-theme',t);}}catch(e){{}}}})();</script>
<link rel="stylesheet" href="{esc(css_url)}">
</head>
<body{attrs}>
<nav class="global-nav" aria-label="站点导航">
  <div class="global-nav-inner">
    <a href="{esc(site_url)}/" style="font-weight:600;color:var(--fg)">{esc(title)}</a>
    <div class="site-nav">{nav}</div>
  </div>
</nav>
<div id="wrapper">
<header class="page-head">
  <div class="brand-row">
    <h1><a href="{esc(site_url)}/">{esc(title)}</a></h1>
    <div class="header-actions">{stats_html}
      <div id="theme-seg" class="segmented" role="group" aria-label="外观">
        <button type="button" data-mode="auto" aria-pressed="true">自动</button>
        <button type="button" data-mode="light" aria-pressed="false">浅色</button>
        <button type="button" data-mode="dark" aria-pressed="false">深色</button>
      </div>
    </div>
  </div>
  {f'<p class="site-desc">{esc(description)}</p>' if description else ''}
</header>
{search_html}
<main>
{body}
</main>
<footer>
  <div class="footer-links">
    <a href="{esc(site_url)}/">首页</a>
    <a href="{esc(site_url)}/archive/">全部归档</a>
    <a href="{esc(site_url)}/topics/">话题导航</a>
    <a href="{esc(site_url)}/links/">链接导航</a>
    <a href="{esc(site_url)}/rss.xml">RSS</a>
    <a href="{esc(site_url)}/feed.json">JSON Feed</a>
    <a href="https://t.me/{esc(channel)}" target="_blank" rel="noopener">Telegram 原频道</a>
  </div>
  <div>{updated_html}Powered by tg-static-mirror · 静态镜像</div>
</footer>
</div>
<button id="to-top" class="to-top" type="button" aria-label="返回顶部">↑</button>
<script src="{esc(ui_url)}" defer></script>
{search_js_tag}
</body>
</html>
"""


def img_attrs(meta: dict, alt: str, loading: str) -> str:
    """响应式 <img>：srcset 优先 WebP、width/height 预留空间防 CLS。"""
    esc = lambda s: html.escape(s, quote=True)
    orig = meta.get("orig", "")
    w, h = int(meta.get("w", 0) or 0), int(meta.get("h", 0) or 0)
    dims = f' width="{w}" height="{h}"' if w > 0 and h > 0 else ""
    parts = []
    for key, width in (("w480", 480), ("w960", 960)):
        if meta.get(key):
            parts.append(f'{esc(meta[key])} {width}w')
    if orig.startswith("/media/") and w > 0:
        parts.append(f'{esc(orig)} {w}w')
    srcset = (f' srcset="{", ".join(parts)}" sizes="(max-width: 680px) 100vw, 680px"'
              if len(parts) >= 2 else "")
    return f'src="{esc(orig)}" alt="{esc(alt)}" {loading} decoding="async"{dims}{srcset}'


def render_photos(post: dict, priority: bool = False) -> str:
    """渲染图片：仅首屏第一张 eager + 高优先级，其余懒加载；灯箱大图按需加载，不在首屏拉全尺寸。"""
    esc = lambda s: html.escape(s, quote=True)
    if not post["photos"]:
        return ""
    metas = post.get("photo_meta") or [{"orig": u, "w": 0, "h": 0} for u in post["photos"]]
    popover_id = f"lb-{post['id']}"
    alt = esc(post_title(post))
    out = []
    for idx, meta in enumerate(metas):
        u = esc(meta.get("orig", ""))
        eager = priority and idx == 0
        loading = 'loading="eager" fetchpriority="high"' if eager else 'loading="lazy"'
        out.append(
            f'<button class="photo-btn" type="button" data-lb="{popover_id}" data-full="{u}" '
            f'popovertarget="{popover_id}" popovertargetaction="show" aria-label="点击查看大图">'
            f'<img {img_attrs(meta, post_title(post), loading)}></button>'
        )
    # 灯箱大图不写 src：避免 display:none 的 <img> 在首屏被浏览器预抓全尺寸原图
    out.append(
        f'<div id="{popover_id}" class="lightbox" popover>'
        f'<button class="lb-close" type="button" popovertarget="{popover_id}" '
        f'popovertargetaction="hide" aria-label="关闭">✕</button>'
        f'<button class="lb-nav lb-prev" type="button" aria-label="上一张">‹</button>'
        f'<img class="lb-img" alt="{alt}">'
        f'<button class="lb-nav lb-next" type="button" aria-label="下一张">›</button>'
        f'<span class="lb-count"></span></div>'
    )
    return "".join(out)


def render_post_content(post: dict, priority: bool = False) -> str:
    return post["content"] + render_photos(post, priority)


def article_href(post_id: str, site_url: str, from_path: str = "/") -> str:
    """文章页链接携带来源列表路径；白名单校验防开放重定向。"""
    safe = from_path if from_path and re.fullmatch(
        r"/(page/\d+|per/\d+(/\d+)?|all|archive|topics|links)?/?", from_path
    ) else "/"
    return f"{site_url}/posts/{post_id}.html?from={urllib.parse.quote(safe, safe='/')}"


def render_item(post: dict, site_url: str, from_path: str = "/", priority: bool = False) -> str:
    esc = lambda s: html.escape(s, quote=True)
    date_label, clock, full = format_post_time(post["datetime"])
    time_label = f'{date_label} <span class="t-clock">{clock}</span>' if clock else date_label
    return (
        f'<article class="item" id="post-{post["id"]}">'
        f'<div class="time-box"><time datetime="{html.escape(post["datetime"], quote=True)}" '
        f'title="{html.escape(full, quote=True)}">{time_label}</time></div>'
        f'<div class="text-box content">{render_post_content(post, priority)}'
        f'<div class="post-nav"><a class="id-chip" href="{esc(article_href(post["id"], site_url, from_path))}">#{post["id"]}</a>'
        f'<a href="{html.escape(post["url"], quote=True)}" target="_blank" rel="noopener">Telegram 原文 ↗</a>'
        f'</div></div></article>'
    )


def list_rel_path(page_no: int, size: int) -> str:
    """列表页相对 out_dir 的 HTML 路径；size=0 表示全部单页。"""
    if size == 0:
        return "all/index.html"
    if size == HOME_PAGE_SIZE:
        return "index.html" if page_no == 1 else f"page/{page_no}/index.html"
    return f"per/{size}/index.html" if page_no == 1 else f"per/{size}/{page_no}/index.html"


def page_url(page_no: int, site_url: str, size: int = HOME_PAGE_SIZE) -> str:
    """按每页条数生成绝对 URL；size=20 保留原 / 与 /page/<n>/ 链接。"""
    rel = list_rel_path(page_no, size)
    return f"{site_url}/" if rel == "index.html" else f"{site_url}/{rel[:-len('index.html')]}"


def render_pagination(
    page_no: int,
    total_pages: int,
    total_posts: int,
    site_url: str,
    size: int = HOME_PAGE_SIZE,
) -> str:
    """分页导航：每页条数选择器 + 上一页/页码/下一页 + 归档入口。"""
    esc = lambda s: html.escape(s, quote=True)
    options = "".join(
        f'<option value="{s}"{" selected" if s == size else ""}>'
        f'{"全部" if s == 0 else f"{s} 条/页"}</option>'
        for s in PAGE_SIZES
    )
    size_selector = (
        '<div class="pg-size-row"><label for="pg-size-select">每页显示</label>'
        f'<select id="pg-size-select" class="pg-size-select" aria-label="每页显示条数">'
        f'{options}</select></div>'
    )

    links = ""
    if total_pages > 1:
        prev_href = page_url(page_no - 1, site_url, size) if page_no > 1 else ""
        next_href = page_url(page_no + 1, site_url, size) if page_no < total_pages else ""
        prev_el = (f'<a class="pg-btn" href="{esc(prev_href)}">← 上一页</a>' if prev_href
                   else '<span class="pg-btn disabled">← 上一页</span>')
        next_el = (f'<a class="pg-btn" href="{esc(next_href)}">下一页 →</a>' if next_href
                   else '<span class="pg-btn disabled">下一页 →</span>')

        # 页码窗口：总页数不多时全列，否则显示首尾页与当前页附近
        if total_pages <= 9:
            nums = list(range(1, total_pages + 1))
        else:
            keep = {1, total_pages, page_no - 1, page_no, page_no + 1}
            nums = sorted(n for n in keep if 1 <= n <= total_pages)
        parts = []
        last = 0
        for n in nums:
            if last and n - last > 1:
                parts.append('<span class="pg-dots">…</span>')
            cls = ' class="pg-num cur"' if n == page_no else ' class="pg-num"'
            parts.append(f'<a{cls} href="{esc(page_url(n, site_url, size))}">{n}</a>')
            last = n
        links = f'<div class="pg-links">{prev_el}{"".join(parts)}{next_el}</div>'

    return (
        f'<nav class="page-bar" id="page-bar" aria-label="文章分页">'
        f'{size_selector}'
        f'<p class="pg-info">第 {page_no} / {total_pages} 页 · 共 {total_posts} 篇文章</p>'
        f'{links}'
        f'<a class="pg-archive" href="{esc(site_url)}/archive/">按月份浏览全部归档 →</a>'
        f'</nav>'
    )


def render_list_page(
    posts_page: list[dict],
    page_no: int,
    total_pages: int,
    total_posts: int,
    data: dict,
    site_url: str,
    og_image: str,
    size: int = HOME_PAGE_SIZE,
    start: int = 0,
    last_updated: str = "",
    noindex: bool = False,
) -> str:
    """渲染首页/分页页：正文列表 + 每页条数选择 + 分页导航 + 搜索。"""
    esc = lambda s: html.escape(s, quote=True)
    rel = list_rel_path(page_no, size)
    canonical_path = "/" + rel[:-len("index.html")]
    # 只有页面第一张出现的图片走 eager 高优先级，其余一律 lazy，避免首屏并发拉一堆图
    priority_idx = next((i for i, p in enumerate(posts_page) if p.get("photos")), -1)
    items = "\n".join(
        render_item(p, site_url, canonical_path, priority=(i == priority_idx))
        for i, p in enumerate(posts_page)
    )
    if size == 0:
        heading = f"全部 {total_posts} 篇文章"
    elif page_no == 1:
        heading = f"最新 {len(posts_page)} 条"
    else:
        heading = f"第 {page_no} 页 · 更早的文章"
    body = (
        f'<div id="main-list">\n<p class="list-heading">{heading}'
        f'<span class="count-chip">共 {total_posts} 篇</span></p>\n'
        f'{items}\n</div>\n'
        + render_pagination(page_no, total_pages, total_posts, site_url, size)
    )
    idx = "../" * rel.count("/") + "search-index.json"
    if size == HOME_PAGE_SIZE:
        title_suffix = "" if page_no == 1 else f" · 第 {page_no} 页"
    else:
        title_suffix = f" · {'全部文章' if size == 0 else f'每页 {size} 条'}"
        if total_pages > 1:
            title_suffix += f" · 第 {page_no} 页"
    body_attrs = (
        f'data-index="{idx}" data-hide-on-search="main-list,page-bar" '
        f'data-site-url="{esc(site_url)}" data-start="{start}" data-total="{total_posts}"'
    )
    return render_page(
        data["title"] + title_suffix,
        data["description"],
        body,
        site_url,
        data["channel"],
        active="home",
        og_image=og_image,
        search=True,
        index_path=idx,
        hide_on_search="main-list,page-bar",
        body_attrs=body_attrs,
        canonical_path=canonical_path,
        stats=f"{total_posts} 篇文章",
        last_updated=last_updated,
        noindex=noindex,
    )


def render_archive(data: dict, site_url: str) -> str:
    """按月份分组的全量归档页。"""
    esc = lambda s: html.escape(s, quote=True)
    groups: dict[str, list[dict]] = {}
    for p in data["posts"]:
        groups.setdefault(post_month(p["datetime"]), []).append(p)

    months = sorted(groups.keys(), reverse=True)
    month_nav = '<nav class="month-nav" aria-label="按月份跳转">' + "".join(
        f'<a href="#m-{esc(month)}">{esc(month)}</a>' for month in months
    ) + '</nav>'
    parts = [
        f'<p class="list-heading">共 {len(data["posts"])} 篇文章 · {len(months)} 个月份</p>',
        month_nav,
    ]
    for month in months:
        items = groups[month]
        parts.append(
            f'<details class="archive-month" id="m-{esc(month)}" open>'
            f'<summary><span class="month-name">{esc(month)}</span>'
            f'<span class="month-count">{len(items)} 篇</span></summary>'
        )
        for p in items:
            date_label, clock, _ = format_post_time(p["datetime"])
            # date_label 形如 "2026-08-19 周三"，只取 MM-DD，避免混入星期
            day = date_label[5:10] if len(date_label) >= 10 else date_label
            title = esc(post_title(p))
            parts.append(
                f'<div class="archive-row"><span class="day">{esc(day)} {esc(clock)}</span>'
                f'<a href="{esc(article_href(p["id"], site_url, "/archive/"))}">{title}</a>'
                f'<span class="anon">#{p["id"]}</span></div>'
            )
        parts.append("</details>")
    return '<div id="archive-list">\n' + "\n".join(parts) + "\n</div>"


# ---------- P2：话题导航 / 链接导航 / 相关文章 ----------

def anchor_slug(text: str) -> str:
    """锚点 ID：保留中文、字母、数字与连字符，结果确定性。"""
    s = re.sub(r"[^\w\u4e00-\u9fff-]+", "-", text.strip().casefold()).strip("-")
    return s[:48] or "x"


def unique_slugs(names: list[str]) -> list[str]:
    """为同名锚点追加序号，避免重复 id。"""
    used: set[str] = set()
    out = []
    for name in names:
        base = anchor_slug(name)
        slug, n = base, 2
        while slug in used:
            slug = f"{base}-{n}"
            n += 1
        used.add(slug)
        out.append(slug)
    return out


def extract_topics(posts: list[dict]) -> list[dict]:
    """提取 #话题：先剔除 URL 中的 # 片段，再按大小写无关归一，避免重复标签。"""
    groups: dict[str, list[dict]] = {}
    canon: dict[str, str] = {}
    for p in posts:
        clean = URL_RE.sub(" ", p.get("text", ""))
        seen: set[str] = set()
        for raw in TAG_RE.findall(clean):
            tag = raw.strip().rstrip(PUNCT_TAIL).strip("_")
            if not tag or tag.isdigit() or len(tag) > 24:
                continue
            key = tag.casefold()
            display = canon.setdefault(key, tag)
            if display in seen:
                continue
            seen.add(display)
            groups.setdefault(display, []).append(p)
    return sorted(
        ({"tag": tag, "posts": items} for tag, items in groups.items()),
        key=lambda x: (-len(x["posts"]), x["tag"].casefold()),
    )


def extract_links(posts: list[dict]) -> list[dict]:
    """提取正文外链并按域名分组，按 (域名, URL) 去重；剔除本站链接。"""
    groups: dict[str, dict] = {}
    seen: set[tuple[str, str]] = set()
    for p in posts:
        for raw in URL_RE.findall(p.get("text", "")):
            url = raw.rstrip(PUNCT_TAIL)
            if len(url) > 500:
                continue
            try:
                host = (urllib.parse.urlparse(url).hostname or "").lower()
            except ValueError:
                continue
            if not host or "." not in host or host in ("tg.ixic.eu.org", "www.tg.ixic.eu.org"):
                continue
            domain = host[4:] if host.startswith("www.") else host
            key = (domain, url)
            if key in seen:
                continue
            seen.add(key)
            groups.setdefault(domain, {"domain": domain, "links": []})["links"].append(
                {"url": url, "id": p["id"], "title": post_title(p)}
            )
    return sorted(groups.values(), key=lambda g: (-len(g["links"]), g["domain"]))


def render_topics(data: dict, site_url: str) -> str:
    """话题导航页：胶囊跳转 + 按话题折叠的关联文章列表。"""
    esc = lambda s: html.escape(s, quote=True)
    topics = extract_topics(data["posts"])
    slugs = unique_slugs([t["tag"] for t in topics])
    nav = '<nav class="month-nav" aria-label="按话题跳转">' + "".join(
        f'<a href="#t-{esc(s)}">#{esc(t["tag"])}<span class="nav-count">{len(t["posts"])}</span></a>'
        for t, s in zip(topics[:80], slugs[:80])
    ) + "</nav>"
    parts = [
        f'<p class="list-heading">共 {len(topics)} 个话题标签'
        f'<span class="count-chip">按出现次数排序 · 点击编号进入文章</span></p>',
        nav,
    ]
    for t, slug in zip(topics, slugs):
        rows = "".join(
            f'<div class="archive-row"><span class="day">{esc(format_post_time(p["datetime"])[0][5:10])}</span>'
            f'<a href="{esc(article_href(p["id"], site_url, "/topics/"))}">{esc(post_title(p))}</a>'
            f'<span class="anon">#{p["id"]}</span></div>'
            for p in t["posts"]
        )
        parts.append(
            f'<details class="archive-month" id="t-{esc(slug)}" open>'
            f'<summary><span class="month-name">#{esc(t["tag"])}</span>'
            f'<span class="month-count">{len(t["posts"])} 篇</span></summary>'
            f'{rows}</details>'
        )
    return '<div id="topics-list">\n' + "\n".join(parts) + "\n</div>"


def render_links(data: dict, site_url: str) -> str:
    """链接导航页：按域名聚合全部外链，支持纯前端过滤与来源回跳。"""
    esc = lambda s: html.escape(s, quote=True)
    groups = extract_links(data["posts"])
    total = sum(len(g["links"]) for g in groups)
    slugs = unique_slugs([g["domain"] for g in groups])
    nav = '<nav class="month-nav" aria-label="按域名跳转">' + "".join(
        f'<a href="#d-{esc(s)}">{esc(g["domain"])}<span class="nav-count">{len(g["links"])}</span></a>'
        for g, s in zip(groups[:80], slugs[:80])
    ) + "</nav>"
    parts = [
        f'<p class="list-heading">共 {len(groups)} 个域名 · {total} 条外链'
        f'<span class="count-chip">#编号可回到本站来源文章</span></p>',
        '<div class="link-filter-wrap">'
        '<input id="link-filter" class="search-input" type="search" '
        'placeholder="过滤域名、链接或来源标题…" aria-label="过滤链接" autocomplete="off">'
        '<p id="link-filter-meta" class="search-meta" aria-live="polite"></p></div>',
        nav,
    ]
    for g, slug in zip(groups, slugs):
        rows = []
        for l in g["links"]:
            label = l["url"] if len(l["url"]) <= 110 else l["url"][:107] + "…"
            key = (g["domain"] + " " + l["url"] + " " + l["title"]).casefold()
            rows.append(
                f'<div class="archive-row link-row" data-key="{esc(key)}">'
                f'<a class="link-url" href="{esc(l["url"])}" target="_blank" rel="noopener noreferrer">{esc(label)} ↗</a>'
                f'<a class="anon" href="{esc(article_href(l["id"], site_url, "/links/"))}" '
                f'title="{esc(l["title"])}">#{l["id"]}</a></div>'
            )
        parts.append(
            f'<details class="archive-month link-group" id="d-{esc(slug)}" open>'
            f'<summary><span class="month-name">{esc(g["domain"])}</span>'
            f'<span class="month-count">{len(g["links"])} 条</span></summary>'
            + "".join(rows) + "</details>"
        )
    return '<div id="links-list">\n' + "\n".join(parts) + "\n</div>"


_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]+|[a-z0-9_]+")


def _text_features(text: str) -> dict[str, float]:
    """中文 bigram + 英文词 + #标签 词袋，用于无依赖的相关度计算。"""
    feats: dict[str, float] = {}
    for seg in _TOKEN_RE.findall(text.casefold()):
        if "\u4e00" <= seg[0] <= "\u9fff":
            for i in range(len(seg) - 1):
                tok = seg[i:i + 2]
                feats[tok] = feats.get(tok, 0.0) + 1.0
            if len(seg) == 1:
                feats[seg] = feats.get(seg, 0.0) + 1.0
        elif len(seg) >= 2:
            feats[seg] = feats.get(seg, 0.0) + 1.0
    return feats


def _related_index(posts: list[dict]) -> tuple[list[dict[str, float]], list[list[str]], dict[str, float]]:
    """预计算全站 TF-IDF 向量与每篇话题集合，确定性排序。"""
    docs = []
    tags = []
    df: dict[str, int] = {}
    for p in posts:
        feats = _text_features(post_title(p) + " " + p.get("text", ""))
        docs.append(feats)
        clean = URL_RE.sub(" ", p.get("text", ""))
        tags.append(sorted({t.strip().rstrip(PUNCT_TAIL).casefold()
                            for t in TAG_RE.findall(clean) if t.strip().rstrip(PUNCT_TAIL)}))
        for tok in feats:
            df[tok] = df.get(tok, 0) + 1
    n = max(1, len(posts))
    idf = {tok: 1.0 + math.log((n + 1) / (cnt + 1)) for tok, cnt in df.items()}
    vecs = []
    for feats in docs:
        v = {tok: cnt * idf[tok] for tok, cnt in feats.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        vecs.append({tok: x / norm for tok, x in v.items()})
    return vecs, tags, idf


def render_related(post: dict, posts: list[dict], vecs: list[dict], tags: list[list[str]], idx: int, site_url: str) -> str:
    """文章页底部推荐 4 条相关文章：主题余弦相似度 + 共同话题 + 时间邻近度。"""
    if len(posts) < 2:
        return ""
    vec = vecs[idx]
    tag_set = set(tags[idx])
    try:
        ts = datetime.fromisoformat(post["datetime"].replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
    except (ValueError, AttributeError):
        ts = None
    scored = []
    for j, other in enumerate(posts):
        if j == idx:
            continue
        ov = vecs[j]
        cos = sum(v * ov.get(k, 0.0) for k, v in vec.items())
        shared = len(tag_set & set(tags[j]))
        proximity = 0.0
        if ts:
            try:
                ots = datetime.fromisoformat(other["datetime"].replace("Z", "+00:00"))
                if ots.tzinfo is None:
                    ots = ots.replace(tzinfo=timezone.utc)
                proximity = 0.12 * math.exp(-abs((ts - ots).days) / 45.0)
            except (ValueError, AttributeError):
                pass
        score = cos + 0.18 * min(3, shared) + proximity
        scored.append((score, int(other["id"]), j, other))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    picks = scored[:4]
    esc = lambda s: html.escape(s, quote=True)
    cards = []
    for _, _, _, p in picks:
        date_label, clock, _ = format_post_time(p["datetime"])
        day = date_label[5:10] if len(date_label) >= 10 else date_label
        excerpt = re.sub(r"<[^>]+>", "", post_title(p))
        if len(excerpt) > 76:
            excerpt = excerpt[:73] + "…"
        cards.append(
            f'<a class="related-card" href="{esc(site_url)}/posts/{p["id"]}.html">'
            f'<span class="related-meta">{esc(day)} {esc(clock)} · #{p["id"]}</span>'
            f'<span class="related-title">{esc(excerpt)}</span></a>'
        )
    return (
        '<section class="related" aria-label="相关文章">'
        '<h3 class="related-heading">相关文章</h3>'
        '<div class="related-grid">' + "".join(cards) + "</div></section>"
    )


def feed_content_html(post: dict, site_url: str) -> str:
    """RSS / JSON Feed 正文：追加本地化图片的绝对 URL，保证订阅器能显示图片。"""
    alt = html.escape(post_title(post), quote=True)
    photos = "".join(
        f'<img src="{html.escape(site_url + u if u.startswith("/") else u, quote=True)}" alt="{alt}">'
        for u in post["photos"]
    )
    return post["content"] + photos


def rfc822_date(dt: str) -> str:
    """RSS 2.0 规范要求 RFC 822 日期，而非 ISO 8601。"""
    if not dt:
        return email.utils.formatdate(usegmt=True)
    try:
        parsed = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return email.utils.format_datetime(parsed, usegmt=True)
    except ValueError:
        return email.utils.formatdate(usegmt=True)


def render_rss(data: dict, site_url: str) -> str:
    esc = lambda s: html.escape(s, quote=True)
    items = []
    for p in data["posts"]:
        pub = rfc822_date(p["datetime"])
        desc = feed_content_html(p, site_url).replace("]]>", "]]]]><![CDATA[>")
        article_url = f"{site_url}/posts/{p['id']}.html"
        items.append(
            "    <item>\n"
            f"      <title>{esc(post_title(p))}</title>\n"
            f"      <link>{esc(article_url)}</link>\n"
            f'      <guid isPermaLink="true">{esc(article_url)}</guid>\n'
            f"      <comments>{esc(p['url'])}</comments>\n"
            f"      <pubDate>{esc(pub)}</pubDate>\n"
            f"      <description><![CDATA[{desc}]]></description>\n"
            "    </item>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom"><channel>\n'
        f"  <title>{esc(data['title'])}</title>\n"
        f"  <description>{esc(data['description'] or data['title'])}</description>\n"
        f"  <link>{esc(site_url)}/</link>\n"
        f'  <atom:link href="{esc(site_url)}/rss.xml" rel="self" type="application/rss+xml"/>\n'
        "  <language>zh-cn</language>\n"
        + "\n".join(items)
        + "\n</channel></rss>\n"
    )


def render_feed_json(data: dict, site_url: str) -> str:
    items = [
        {
            "id": f"{site_url}/posts/{p['id']}.html",
            "url": f"{site_url}/posts/{p['id']}.html",
            "external_url": p["url"],
            "title": post_title(p),
            "content_html": feed_content_html(p, site_url),
            "date_published": p["datetime"],
        }
        for p in data["posts"]
    ]
    return json.dumps(
        {
            "version": "https://jsonfeed.org/version/1.1",
            "title": data["title"],
            "description": data["description"] or data["title"],
            "home_page_url": f"{site_url}/",
            "feed_url": f"{site_url}/feed.json",
            "items": items,
        },
        ensure_ascii=False,
        indent=2,
    )


def pinyin_text(text: str) -> str:
    """为搜索索引生成逐字/连续全拼与首字母，支持 pingguo、pg 等连续拼音检索。"""
    if lazy_pinyin is None or not PyStyle or not text:
        return ""
    clean = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", " ", text)
    chunks = [c for c in clean.split() if c]
    compact = "".join(chunks)
    variants = [
        " ".join(lazy_pinyin(clean, style=PyStyle.NORMAL)),
        " ".join(lazy_pinyin(clean, style=PyStyle.FIRST_LETTER)),
        " ".join("".join(lazy_pinyin(c, style=PyStyle.NORMAL)) for c in chunks),
        " ".join("".join(lazy_pinyin(c, style=PyStyle.FIRST_LETTER)) for c in chunks),
        "".join(lazy_pinyin(compact, style=PyStyle.NORMAL)),
        "".join(lazy_pinyin(compact, style=PyStyle.FIRST_LETTER)),
    ]
    return " ".join(v for v in dict.fromkeys(variants) if v).lower()


def render_sitemap(urls: list[str], updated: str) -> str:
    """生成 sitemap.xml，覆盖首页、全部分页、归档与文章页。"""
    esc = lambda s: html.escape(s, quote=True)
    lines = ['<?xml version="1.0" encoding="UTF-8"?>',
             '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for u in urls:
        lines.append(f"  <url><loc>{esc(u)}</loc><lastmod>{esc(updated)}</lastmod></url>")
    lines.append("</urlset>")
    return "\n".join(lines) + "\n"


SW_JS = r"""const CACHE = 'ixic-static-v5';
const PRECACHE = ['/', '/manifest.webmanifest', '/archive/', '/topics/', '/links/'];
const MAX_ENTRIES = 200;
// 限制缓存条目数，避免长期浏览撑爆浏览器 Storage
function trimCache(cache) {
  return cache.keys().then(function (keys) {
    if (keys.length <= MAX_ENTRIES) return;
    return Promise.all(keys.slice(0, keys.length - MAX_ENTRIES).map(function (k) {
      return cache.delete(k);
    }));
  });
}
self.addEventListener('install', function (e) {
  // 搜索索引按需加载，不进预缓存，首屏省约 300KB
  e.waitUntil(caches.open(CACHE).then(function (c) { return c.addAll(PRECACHE); })
    .then(function () { return self.skipWaiting(); }).catch(function () {}));
});
self.addEventListener('activate', function (e) {
  // 清理旧版本常规缓存与历史全量离线包（已移除离线保存功能）
  e.waitUntil(caches.keys().then(function (keys) {
    return Promise.all(keys.filter(function (k) { return k !== CACHE; })
      .map(function (k) { return caches.delete(k); }));
  }).then(function () { return self.clients.claim(); }));
});
self.addEventListener('fetch', function (e) {
  if (e.request.method !== 'GET') return;
  var url = new URL(e.request.url);
  if (url.origin !== self.location.origin) return;
  var isMedia = url.pathname.indexOf('/media/') === 0 || /\.(webp|png|jpe?g|gif)$/.test(url.pathname);
  // 带 ?v=内容哈希 的静态资源内容不可变，缓存优先，重复访问零网络等待
  var isAsset = url.pathname.indexOf('/assets/') === 0;
  var put = function (res) {
    if (res.ok) {
      var copy = res.clone();
      caches.open(CACHE).then(function (c) {
        return c.put(e.request, copy).then(function () { return trimCache(c); });
      }).catch(function () {});
    }
    return res;
  };
  if (isMedia || isAsset) {
    // 图片与版本化资源：缓存优先，本地化资源不变且省流量
    e.respondWith(caches.match(e.request).then(function (hit) {
      return hit || fetch(e.request).then(put);
    }));
  } else {
    // HTML/JSON：网络优先保证 15 分钟更新生效，离线回退常规缓存
    e.respondWith(fetch(e.request).then(put).catch(function () {
      var ignore = e.request.mode === 'navigate' ? { ignoreSearch: true } : {};
      return caches.match(e.request, ignore).then(function (hit) { return hit || caches.match('/index.html'); });
    }));
  }
});
"""


def build_pwa(tmp: Path, title: str, description: str, site_url: str) -> None:
    """生成 PWA manifest、Service Worker 与 Apple 风格几何图标。"""
    manifest = {
        "name": title,
        "short_name": title[:16],
        "description": description or title,
        "start_url": site_url + "/",
        "scope": site_url + "/",
        "display": "standalone",
        "background_color": "#1d1d1f",
        "theme_color": "#1d1d1f",
        "lang": "zh-CN",
        "icons": [
            {"src": site_url + "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": site_url + "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    }
    (tmp / "manifest.webmanifest").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (tmp / "sw.js").write_text(SW_JS, encoding="utf-8")
    if Image is None:
        return
    from PIL import ImageDraw
    for size in (192, 512):
        im = Image.new("RGB", (size, size), (0, 113, 227))
        draw = ImageDraw.Draw(im)
        cx, cy = size // 2, size // 2
        # 同心信号弧，不依赖中文字体，跨平台一致
        for factor, width in ((0.34, 0.075), (0.24, 0.065), (0.13, 0.055)):
            r = int(size * factor)
            lw = max(4, int(size * width))
            box = (cx - r, cy - r, cx + r, cy + r)
            draw.arc(box, start=210, end=330, fill=(255, 255, 255), width=lw)
        r = max(6, int(size * 0.045))
        draw.ellipse((cx - r, cy + int(size * 0.06) - r, cx + r, cy + int(size * 0.06) + r),
                     fill=(255, 255, 255))
        im.save(tmp / f"icon-{size}.png", format="PNG")


def build_site(
    data: dict,
    out_dir: Path,
    site_url: str,
    domain: str,
    local_media: bool = True,
) -> None:
    """原子构建：先写临时目录，成功后再整体替换 out_dir。"""
    esc = lambda s: html.escape(s, quote=True)
    posts = data["posts"]
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="tg-mirror-", dir=str(out_dir.parent)))
    try:
        (tmp / "posts").mkdir()
        (tmp / "archive").mkdir()
        (tmp / "topics").mkdir()
        (tmp / "links").mkdir()
        (tmp / "page").mkdir()
        assets = tmp / "assets"
        assets.mkdir()
        (assets / "site.css").write_text(STYLE, encoding="utf-8")
        (assets / "ui.js").write_text(UI_JS, encoding="utf-8")
        (assets / "search.js").write_text(SEARCH_JS, encoding="utf-8")
        (tmp / ".nojekyll").write_text("", encoding="utf-8")
        if domain:
            (tmp / "CNAME").write_text(domain + "\n", encoding="utf-8")

        # 图片本地化：按 (消息ID, 序号) 稳定命名，复用已有媒体，只下载真正新增的图片
        if local_media:
            old_media = out_dir / "media"
            if old_media.is_dir():
                shutil.copytree(old_media, tmp / "media", dirs_exist_ok=True)
            migrated = migrate_legacy_media(out_dir, tmp / "media", posts)
            if migrated:
                print(f"[info] 迁移旧版媒体到稳定文件名 {migrated} 个", flush=True)
            media_items = [
                (stable_media_key(p["id"], idx), u)
                for p in posts
                for idx, u in enumerate(p["photos"])
                if u.startswith(("http://", "https://"))
            ]
            media_map = download_media(media_items, tmp / "media", channel=data["channel"])
            if media_map:
                data = dict(data)
                fallback = {"orig": "", "w": 0, "h": 0, "w480": "", "w960": ""}
                data["posts"] = [
                    dict(
                        p,
                        photos=[media_map.get(stable_media_key(p["id"], i), {}).get("orig", u)
                                for i, u in enumerate(p["photos"])],
                        photo_meta=[media_map.get(stable_media_key(p["id"], i),
                                                  {**fallback, "orig": u})
                                    for i, u in enumerate(p["photos"])],
                    )
                    for p in posts
                ]
                posts = data["posts"]
            # 清理历史遗留的未引用媒体（旧版哈希命名、过期缩略图），避免孤儿文件撑大站点
            keep = set()
            for m in media_map.values():
                for k in ("orig", "w480", "w960"):
                    v = m.get(k, "")
                    if v.startswith("/media/"):
                        keep.add(v.rsplit("/", 1)[-1])
            for p in posts:
                for u in p["photos"]:
                    if u.startswith("/media/"):
                        keep.add(u.rsplit("/", 1)[-1])
            media_dir = tmp / "media"
            if media_dir.is_dir():
                removed = 0
                for f in media_dir.iterdir():
                    if f.is_file() and f.name not in keep:
                        try:
                            f.unlink()
                            removed += 1
                        except OSError:
                            pass
                if removed:
                    print(f"[info] 清理孤儿媒体 {removed} 个", flush=True)
        if not any("photo_meta" in p for p in posts):
            data = dict(data)
            data["posts"] = [
                dict(p, photo_meta=[{"orig": u, "w": 0, "h": 0, "w480": "", "w960": ""}
                                    for u in p["photos"]])
                for p in posts
            ]
            posts = data["posts"]
        og_image = next((p["photos"][0] for p in posts if p["photos"]), "")
        if og_image.startswith("/"):
            og_image = site_url + og_image
        last_updated = format_post_time(posts[0]["datetime"])[0] if posts else ""
        # 用最新文章时间作为全站稳定基准：无新消息时所有产物逐字节一致，避免空提交与 Pages 重复构建
        latest_iso = posts[0]["datetime"] if posts else ""
        latest_date = last_updated[:10]
        build_pwa(tmp, data["title"], data["description"], site_url)
        sitemap_urls: list[str] = []

        # 首页 + 全量分页：默认 20 条保持 / 与 /page/<n>/；另生成 50/100/200/全部 的静态分页
        for size in PAGE_SIZES:
            per = size if size > 0 else max(1, len(posts))
            total_pages = max(1, (len(posts) + per - 1) // per)
            for page_no in range(1, total_pages + 1):
                start = (page_no - 1) * per
                page_posts = posts[start:start + per]
                page_html = render_list_page(
                    page_posts, page_no, total_pages, len(posts), data, site_url, og_image,
                    size=size, start=start, last_updated=last_updated,
                    noindex=(size != HOME_PAGE_SIZE),
                )
                target = tmp / list_rel_path(page_no, size)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(page_html, encoding="utf-8")
                # 仅默认 20 条档位进 sitemap，避免 5 套重复分页稀释 SEO
                if size == HOME_PAGE_SIZE:
                    sitemap_urls.append(page_url(page_no, site_url, size))

        # 归档页：全量按月分组 + 搜索框
        (tmp / "archive" / "index.html").write_text(
            render_page(
                "全部归档 · " + data["title"], data["description"],
                render_archive(data, site_url), site_url, data["channel"],
                active="archive", og_image=og_image, search=True,
                index_path="../search-index.json", hide_on_search="archive-list",
                body_attrs='data-index="../search-index.json" data-hide-on-search="archive-list"',
                stats=f"{len(data['posts'])} 篇文章", last_updated=last_updated,
            ),
            encoding="utf-8",
        )
        sitemap_urls.append(f"{site_url}/archive/")

        # 话题导航与链接导航：从全量消息静态提取，纳入 sitemap 与 SW 预缓存
        (tmp / "topics" / "index.html").write_text(
            render_page(
                "话题导航 · " + data["title"], data["description"],
                render_topics(data, site_url), site_url, data["channel"],
                active="topics", og_image=og_image,
                stats=f"{len(extract_topics(posts))} 个话题", last_updated=last_updated,
            ),
            encoding="utf-8",
        )
        sitemap_urls.append(f"{site_url}/topics/")
        (tmp / "links" / "index.html").write_text(
            render_page(
                "链接导航 · " + data["title"], data["description"],
                render_links(data, site_url), site_url, data["channel"],
                active="links", og_image=og_image,
                stats=f"{sum(len(g['links']) for g in extract_links(posts))} 条外链",
                last_updated=last_updated,
            ),
            encoding="utf-8",
        )
        sitemap_urls.append(f"{site_url}/links/")

        # 搜索索引：纯前端即时搜索，含全拼与首字母
        search_items = [
            {
                "id": p["id"],
                "title": post_title(p),
                "text": p["text"],
                "pinyin": pinyin_text(post_title(p) + " " + p["text"]),
                "date": format_post_time(p["datetime"])[0],
                "href": f"{site_url}/posts/{p['id']}.html",
            }
            for p in posts
        ]
        (tmp / "search-index.json").write_text(
            json.dumps({"updated": latest_iso, "items": search_items},
                       ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        # 每篇文章独立页 + 上下篇导航 + 相关文章推荐
        rel_vecs, rel_tags, _ = _related_index(posts)
        for idx, p in enumerate(posts):
            newer = posts[idx - 1] if idx > 0 else None
            older = posts[idx + 1] if idx + 1 < len(posts) else None
            date_label, clock, full = format_post_time(p["datetime"])
            pager_parts = []
            if older:
                pager_parts.append(
                    f'<a class="prev" href="{site_url}/posts/{older["id"]}.html">'
                    f'<span>← 更早一条</span>{esc(post_title(older))}</a>'
                )
            if newer:
                pager_parts.append(
                    f'<a class="next" href="{site_url}/posts/{newer["id"]}.html">'
                    f'<span>更新一条 →</span>{esc(post_title(newer))}</a>'
                )
            pager = f'<nav class="pager">{"".join(pager_parts)}</nav>' if pager_parts else ""
            body = (
                f'<div class="post-header"><a class="back-link" href="{site_url}/">← 返回首页</a>'
                f'<h2>{esc(post_title(p))}</h2>'
                f'<div class="time"><time datetime="{esc(p["datetime"])}">{esc(full or date_label)}</time>'
                f' · #{p["id"]}</div></div>'
                f'<div class="text-box content">{render_post_content(p, priority=True)}</div>'
                f'<div class="post-nav"><a class="id-chip" href="{site_url}/posts/{p["id"]}.html">#{p["id"]}</a>'
                f'<a href="{html.escape(p["url"], quote=True)}" target="_blank" rel="noopener">Telegram 原文 ↗</a>'
                f'<button id="share-btn" class="share-btn" type="button" aria-label="分享这篇文章">分享本文</button>'
                f'</div>{pager}'
                + render_related(p, posts, rel_vecs, rel_tags, idx, site_url)
            )
            article_og = p["photos"][0] if p["photos"] else og_image
            if article_og.startswith("/"):
                article_og = site_url + article_og
            # 独立文章页用正文摘要做 description / og:description，分享与收录更精确
            post_desc = re.sub(r"\s+", " ", p.get("text", "")).strip()
            if len(post_desc) > 110:
                post_desc = post_desc[:108] + "…"
            (tmp / "posts" / f"{p['id']}.html").write_text(
                render_page(
                    f"{post_title(p)} | {data['title']}",
                    post_desc or data["description"],
                    body,
                    site_url,
                    data["channel"],
                    active="",
                    og_image=article_og,
                    body_attrs=f'data-site-url="{esc(site_url)}"',
                    canonical_path=f"/posts/{p['id']}.html",
                    published=p["datetime"],
                    is_post=True,
                    last_updated=last_updated,
                ),
                encoding="utf-8",
            )
            sitemap_urls.append(f"{site_url}/posts/{p['id']}.html")

        (tmp / "rss.xml").write_text(render_rss(data, site_url), encoding="utf-8")
        (tmp / "feed.json").write_text(render_feed_json(data, site_url), encoding="utf-8")
        (tmp / "sitemap.xml").write_text(
            render_sitemap(sitemap_urls, latest_date),
            encoding="utf-8",
        )
        (tmp / "robots.txt").write_text(
            f"User-agent: *\nAllow: /\nSitemap: {site_url}/sitemap.xml\n",
            encoding="utf-8",
        )
        # 自定义 404：带全站搜索与返回入口，GitHub Pages 自动识别根目录 404.html
        not_found_body = (
            '<div id="not-found-body" style="padding:48px 0 24px">'
            '<p class="list-heading">404 · 页面不存在</p>'
            '<p class="site-desc">这个地址没有内容，可能已变更。用上方搜索找找，或返回首页。</p>'
            f'<p style="margin-top:24px"><a href="{esc(site_url)}/">← 返回首页</a>'
            f' · <a href="{esc(site_url)}/archive/">按月份浏览归档</a></p>'
            '</div>'
        )
        (tmp / "404.html").write_text(
            render_page(
                "页面不存在 · " + data["title"], data["description"],
                not_found_body, site_url, data["channel"],
                active="", search=True, index_path="search-index.json",
                hide_on_search="not-found-body",
                body_attrs='data-index="search-index.json" data-hide-on-search="not-found-body"',
                canonical_path="/404.html", noindex=True, last_updated=last_updated,
            ),
            encoding="utf-8",
        )

        if out_dir.exists():
            backup = Path(tempfile.mkdtemp(prefix="tg-old-", dir=str(out_dir.parent)))
            shutil.rmtree(backup)
            out_dir.rename(backup)
            try:
                tmp.rename(out_dir)
            except Exception:
                backup.rename(out_dir)
                raise
            shutil.rmtree(backup, ignore_errors=True)
        else:
            tmp.rename(out_dir)
    finally:
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)


def post_fingerprint(post: dict) -> str:
    """正文指纹：覆盖时间、文本与图片数量；图片签名 URL 每次抓取会轮换，不能纳入指纹。"""
    payload = json.dumps(
        [post.get("datetime", ""), post.get("text", ""), post.get("content", ""),
         len(post.get("photos", []) or [])],
        ensure_ascii=False, sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _count_cdn_refs(out_dir: Path) -> int:
    """统计已构建 HTML 里残留的 Telegram CDN 图片引用数。

    正常构建后应为 0；大于 0 说明上次有图片本地化失败，需要重建重试，避免破图长期残留。
    """
    total = 0
    for f in out_dir.rglob("*.html"):
        try:
            data = f.read_bytes()
        except OSError:
            continue
        if b"telesco.pe" in data:
            total += data.count(b"telesco.pe")
    return total


def _merge_post(merged: dict, post: dict) -> None:
    """合并单条消息到快照：内容未变时保留旧记录。

    Telegram 每次抓取都会轮换图片签名 URL，若直接覆盖会让 posts.json 无故变化并产生空提交；
    内容（时间/文本/正文/图片数量）一致时沿用旧记录，缓存保持逐字节稳定。
    """
    old = merged.get(post["id"])
    if old is not None and post_fingerprint(old) == post_fingerprint(post):
        return
    merged[post["id"]] = post


def quick_check(
    channel: str,
    hosts: list[str],
    timeout: int,
    cache_dir: Path,
    out_dir: Path,
) -> bool:
    """只抓第一页并与 posts.json 比对，返回 True 表示需要完整重建。"""
    posts_cache = cache_dir / "posts.json"
    index_html = out_dir / "index.html"
    if not posts_cache.exists() or not index_html.exists():
        print("[check] cache or site missing, rebuild", flush=True)
        return True
    try:
        if f'content="tg-static-mirror-{GENERATOR_VER}"' not in index_html.read_text(encoding="utf-8"):
            print("[check] generator version changed, rebuild", flush=True)
            return True
    except OSError:
        return True
    try:
        cached = json.loads(posts_cache.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        print("[check] cache unreadable, rebuild", flush=True)
        return True
    if not cached.get("scan_complete") or not cached.get("posts"):
        print("[check] incomplete snapshot, rebuild", flush=True)
        return True
    try:
        first_html, _ = fetch_source(channel, hosts, timeout)
    except RuntimeError as exc:
        # 首页抓取失败（限流 / 网络抖动）不应让整个工作流失败，跳过本轮等下一个周期
        print(f"[check] 首页抓取失败，跳过本轮构建: {exc}", file=sys.stderr, flush=True)
        return False
    first = parse_channel(first_html, channel)
    if not first["posts"]:
        print("[check] empty first page, rebuild", flush=True)
        return True
    cached_map = {p["id"]: p for p in cached["posts"]}
    changed = any(
        p["id"] not in cached_map
        or post_fingerprint(p) != post_fingerprint(cached_map[p["id"]])
        for p in first["posts"]
    )
    title_changed = (first["title"] or channel) != (cached.get("title") or channel)
    desc_changed = (first["description"] or "") != (cached.get("description") or "")
    if changed or title_changed or desc_changed:
        print(f"[check] changes detected (posts={changed}, title={title_changed}, desc={desc_changed}), rebuild", flush=True)
        return True
    cdn_refs = _count_cdn_refs(out_dir)
    if cdn_refs:
        print(f"[check] built HTML still references external CDN x{cdn_refs}, rebuild to retry localization", flush=True)
        return True
    print(f"[check] no changes in latest {len(first['posts'])} posts, skip build", flush=True)
    return False


def collect_data(
    channel: str,
    hosts: list[str],
    timeout: int,
    max_pages: int,
    cache_dir: Path,
    local_pages: list[str],
) -> tuple[dict, str]:
    """抓第一页并按 before 翻抓全量历史；有缓存且无新消息时跳过翻抓。返回 (data, 首页原始HTML)。"""
    posts_cache = cache_dir / "posts.json"
    cached = {}
    if posts_cache.exists():
        try:
            cached = json.loads(posts_cache.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            cached = {}

    # 离线模式：按传入的本地页面顺序依次解析
    if local_pages:
        all_posts = {}
        title, description = channel, ""
        for page in local_pages:
            raw = Path(page).read_text(encoding="utf-8")
            parsed = parse_channel(raw, channel)
            title = parsed["title"] or title
            description = parsed["description"] or description
            for p in parsed["posts"]:
                all_posts[p["id"]] = p
        posts = sorted(all_posts.values(), key=lambda x: int(x["id"]), reverse=True)
        return (
            {"channel": channel, "title": title, "description": description, "posts": posts},
            Path(local_pages[0]).read_text(encoding="utf-8"),
        )

    first_html, _ = fetch_source(channel, hosts, timeout)
    first = parse_channel(first_html, channel)
    title = first["title"] or cached.get("title") or channel
    description = first["description"] or cached.get("description") or ""

    merged = {p["id"]: p for p in cached.get("posts", [])}
    first_ids = {p["id"] for p in first["posts"]}
    for p in first["posts"]:
        _merge_post(merged, p)

    cached_ids = {p["id"] for p in cached.get("posts", [])}
    has_new = bool(first_ids - cached_ids)
    # 上次未完整翻到尽头时，下个周期继续补抓，避免永久停在半途
    need_scan = (not cached.get("posts")) or (not cached.get("scan_complete")) or has_new
    complete = bool(cached.get("scan_complete"))

    if need_scan:
        before = first["next_before"]
        seen_before = set()
        pages = 1
        complete = not before
        while before and before not in seen_before and pages < max_pages:
            seen_before.add(before)
            try:
                raw, _ = fetch_source(channel, hosts, timeout, before=before)
            except RuntimeError as exc:
                print(f"[warn] 翻抓 before={before} 失败，保留已抓取内容: {exc}", file=sys.stderr)
                break
            parsed = parse_channel(raw, channel)
            for p in parsed["posts"]:
                _merge_post(merged, p)
            pages += 1
            before = parsed["next_before"]
            if not before:
                complete = True
                break
        print(f"[info] 翻抓完成，共请求 {pages} 页，累计 {len(merged)} 条，完整={complete}")

    posts = sorted(merged.values(), key=lambda x: int(x["id"]), reverse=True)
    return (
        {"channel": channel, "title": title, "description": description,
         "scan_complete": complete, "posts": posts},
        first_html,
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="Telegram 频道静态镜像生成器")
    ap.add_argument("--channel", default=os.environ.get("CHANNEL", "ixicxx"))
    ap.add_argument("--site-url", default=os.environ.get("SITE_URL", "https://tg.ixic.eu.org"))
    ap.add_argument("--domain", default=os.environ.get("DOMAIN", "tg.ixic.eu.org"),
                    help="写入 CNAME 的自定义域名，留空则不生成 CNAME")
    ap.add_argument("--out", default=os.environ.get("OUT_DIR", "docs"))
    ap.add_argument("--source", default="", help="本地 HTML 文件路径（离线自测用，第一页）")
    ap.add_argument("--pages", nargs="*", default=[], help="离线自测的后续分页 HTML 文件")
    ap.add_argument("--cache", default=os.environ.get("CACHE_DIR", "cache"),
                    help="缓存目录，保存 posts.json 全量快照与附件诊断")
    ap.add_argument("--timeout", type=int, default=20)
    ap.add_argument("--max-pages", type=int, default=25, help="全量翻抓最大页数（每页约 20 条）")
    ap.add_argument("--no-media", action="store_true", help="跳过图片本地化，保留 Telegram CDN 链接")
    ap.add_argument("--media", action="store_true", help="离线夹具模式也强制下载图片")
    ap.add_argument("--check-only", action="store_true",
                    help="仅在线抓取首页并与缓存比对，无变化则跳过全站构建")
    args = ap.parse_args()

    cache_dir = Path(args.cache)
    try:
        if args.check_only and not args.source:
            if not quick_check(args.channel, DEFAULT_HOSTS, args.timeout, cache_dir, Path(args.out)):
                return 0

        if args.source:
            data, first_html = collect_data(
                args.channel, DEFAULT_HOSTS, args.timeout, args.max_pages,
                cache_dir, [args.source] + args.pages,
            )
            source_label = "本地夹具 " + args.source
        else:
            try:
                data, first_html = collect_data(
                    args.channel, DEFAULT_HOSTS, args.timeout, args.max_pages,
                    cache_dir, [],
                )
                source_label = "在线抓取"
            except RuntimeError as exc:
                posts_cache = cache_dir / "posts.json"
                if posts_cache.exists():
                    cached = json.loads(posts_cache.read_text(encoding="utf-8"))
                    print(f"[warn] 在线抓取失败，使用全量快照重建: {exc}", file=sys.stderr)
                    data = {
                        "channel": args.channel,
                        "title": cached.get("title") or args.channel,
                        "description": cached.get("description") or "",
                        "posts": cached.get("posts", []),
                    }
                    first_html = ""
                    source_label = str(posts_cache)
                else:
                    raise

        if not data["posts"]:
            raise RuntimeError(f"解析到 0 条有效消息（来源 {source_label}），拒绝覆盖站点")

        # 诊断输出：统计首页附件类型，用于判断是否需要扩展视频/文档/语音解析
        if first_html:
            kinds = {k: first_html.count(k) for k in (
                "tgme_widget_message_photo_wrap", "tgme_widget_message_video",
                "tgme_widget_message_document", "tgme_widget_message_voice",
                "tgme_widget_message_sticker", "tgme_widget_message_roundvideo",
            )}
            print("[info] 首页附件类型统计:", kinds, flush=True)
            try:
                cache_dir.mkdir(parents=True, exist_ok=True)
                (cache_dir / "attachment_probe.json").write_text(
                    json.dumps(kinds, ensure_ascii=False, indent=2), encoding="utf-8"
                )
            except OSError:
                pass

        # 在线模式默认本地化图片；离线夹具默认跳过联网，除非显式 --media
        local_media = (not args.no_media) and (not args.source or args.media)
        build_site(
            data, Path(args.out), args.site_url.rstrip("/"), args.domain,
            local_media=local_media,
        )
        if not args.source and data["posts"]:
            cache_dir.mkdir(parents=True, exist_ok=True)
            (cache_dir / "posts.json").write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        print(f"OK: 来源 {source_label}，生成 {len(data['posts'])} 条消息 -> {args.out}")
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
