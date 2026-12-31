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
    - 在线抓取全失败时用 cache/posts.json 或 cache/last_good.html 兜底；解析到 0 条时拒绝覆盖站点
"""

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bs4 import BeautifulSoup

DEFAULT_HOSTS = ["t.me", "telegram.dog", "telegram.me"]
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ALLOWED_TAGS = {
    "a", "b", "strong", "i", "em", "u", "s", "br", "code", "pre",
    "blockquote", "ul", "ol", "li", "p", "span", "tg-spoiler",
}
HOME_PAGE_SIZE = 20  # 每页展示条数：首页 + /page/2/、/page/3/ ... 全量分页


def sanitize_html(fragment: str) -> str:
    """清理 Telegram 消息 HTML，只保留安全标签与 http(s) 链接。"""
    soup = BeautifulSoup(fragment, "html.parser")
    for node in list(soup.find_all(True)):
        if node.name not in ALLOWED_TAGS:
            node.decompose()
            continue
        for attr in list(node.attrs):
            if attr.startswith("on") or attr not in {"href", "title", "class"}:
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


def _fetch_one_media(url: str, media_dir: Path, timeout: int) -> tuple[str, str]:
    """下载单张 Telegram CDN 图片；已缓存则直接复用，失败返回空字符串。"""
    key = media_key(url)
    for existing in media_dir.glob(key + ".*"):
        if existing.stat().st_size > 0:
            return url, f"/media/{existing.name}"
    last_err = "未知错误"
    for candidate in _media_candidates(url):
        try:
            req = urllib.request.Request(
                candidate,
                headers={
                    "User-Agent": USER_AGENT,
                    "Referer": "https://t.me/",
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                ctype = resp.headers.get("Content-Type", "").split(";")[0].strip().lower()
                ext = MEDIA_EXT.get(ctype)
                if not ext:
                    raise RuntimeError(f"非图片响应 Content-Type={ctype or '空'}")
                data = resp.read(MAX_MEDIA_BYTES + 1)
            if not data or len(data) > MAX_MEDIA_BYTES:
                raise RuntimeError(f"图片大小异常: {len(data)} bytes")
            target = media_dir / (key + ext)
            tmp = target.with_suffix(target.suffix + ".part")
            tmp.write_bytes(data)
            tmp.replace(target)
            return url, f"/media/{target.name}"
        except Exception as exc:
            last_err = f"{candidate.split('/')[2]}: {exc}"
    print(f"[warn] 图片本地化失败，保留原始链接 {url[:80]}...: {last_err}", file=sys.stderr)
    return url, ""


def download_media(urls: list[str], media_dir: Path, timeout: int = 25) -> dict[str, str]:
    """并发下载图片到 media_dir，返回 {原始URL: 本地路径}；失败的 URL 不进映射。"""
    unique = sorted(set(u for u in urls if u.startswith(("http://", "https://"))))
    if not unique:
        return {}
    media_dir.mkdir(parents=True, exist_ok=True)
    mapping: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(_fetch_one_media, u, media_dir, timeout) for u in unique]
        for future in as_completed(futures):
            url, local = future.result()
            if local:
                mapping[url] = local
    print(f"[info] 图片本地化: {len(mapping)}/{len(unique)} 成功 -> {media_dir}")
    return mapping


def format_post_time(dt: str) -> tuple[str, str, str]:
    """把 ISO 时间转成 (日期标签, 时刻, 完整标题)，时区 Asia/Shanghai。"""
    if not dt:
        return "", "", ""
    try:
        parsed = datetime.fromisoformat(dt.replace("Z", "+00:00"))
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

/* 灯箱：全屏深色磨砂 + 44px 控制按钮（HIG 最小点击目标） */
.lightbox { position:fixed; inset:0; padding:0; border:0; background:transparent;
  width:100vw; height:100vh; max-width:100vw; max-height:100vh; margin:0; overflow:hidden;
  display:flex; align-items:center; justify-content:center; }
.lightbox[popover] { display:none; }
.lightbox[popover]:popover-open { display:flex; }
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
.archive-month h2 { font-size:24px; font-weight:600; letter-spacing:-.018em;
  margin:0 0 8px; padding-bottom:10px; border-bottom:1px solid var(--line-soft); color:var(--fg); }
.archive-row { display:flex; gap:16px; align-items:baseline; padding:10px 8px;
  border-bottom:1px solid var(--line-soft); font-size:15px; }
.archive-row:hover { background:var(--bg-subtle); }
.archive-row .day { color:var(--fg-tertiary); font-size:13px; min-width:82px; font-variant-numeric:tabular-nums; }
.archive-row .anon { margin-left:auto; color:var(--fg-tertiary); font-size:13px; }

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
  .global-nav-inner { padding:0 18px; gap:12px; }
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
}
@media (prefers-reduced-motion: reduce) {
  html { scroll-behavior:auto; }
  *, *::before, *::after { transition-duration:.01ms !important; animation-duration:.01ms !important; }
}
"""


SEARCH_JS = """
(function () {
  var input = document.getElementById('q');
  var box = document.getElementById('search-hits');
  var meta = document.getElementById('search-meta');
  var clearBtn = document.getElementById('search-clear');
  var hideIds = (document.body.getAttribute('data-hide-on-search') || '').split(',').filter(Boolean);
  var indexUrl = document.body.getAttribute('data-index') || 'search-index.json';
  var data = null, timer = null, loading = false, pendingQ = '';
  // 安全高亮：用 DOM 文本节点 + <mark> 构造，避免 innerHTML 注入
  function appendHighlight(parent, text, q) {
    var lower = text.toLocaleLowerCase();
    var pos = 0, idx;
    while ((idx = lower.indexOf(q, pos)) !== -1) {
      if (idx > pos) parent.appendChild(document.createTextNode(text.slice(pos, idx)));
      var mark = document.createElement('mark');
      mark.textContent = text.slice(idx, idx + q.length);
      parent.appendChild(mark);
      pos = idx + q.length;
    }
    if (pos < text.length) parent.appendChild(document.createTextNode(text.slice(pos)));
  }
  function snippet(text, q) {
    var lower = text.toLocaleLowerCase();
    var idx = lower.indexOf(q);
    if (idx < 0) return text.slice(0, 120);
    var start = Math.max(0, idx - 40);
    var end = Math.min(text.length, idx + q.length + 80);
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
    if (loading) { pendingQ = q; return; }
    loading = true;
    if (meta) meta.textContent = '正在加载搜索索引…';
    fetch(indexUrl).then(function (r) {
      if (!r.ok) throw new Error('bad status');
      return r.json();
    }).then(function (j) {
      data = j.items || []; loading = false;
      render(pendingQ || q); pendingQ = '';
    }).catch(function () {
      loading = false;
      if (meta) meta.textContent = '搜索索引加载失败，请刷新重试';
    });
  }
  function render(q) {
    var hits = data.filter(function (p) {
      return (p.id + ' ' + p.title + ' ' + p.text).toLocaleLowerCase().indexOf(q) !== -1;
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
      a.className = 'hit'; a.href = p.href;
      var t = document.createElement('span'); t.className = 'hit-title';
      appendHighlight(t, p.title || ('#' + p.id), q);
      var m = document.createElement('span'); m.className = 'hit-meta';
      m.textContent = (p.date || '') + ' · #' + p.id;
      var s = document.createElement('span'); s.className = 'hit-snippet';
      appendHighlight(s, snippet(p.text || '', q), q);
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

UI_JS = """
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

  // 3. 多图灯箱：按 post 分组，支持左右切换 / 键盘 / 点击背景关闭
  var activePopover = null, activeBtns = [], activeIdx = 0;
  function showAt(idx) {
    if (!activePopover || !activeBtns.length) return;
    activeIdx = (idx + activeBtns.length) % activeBtns.length;
    var img = activePopover.querySelector('.lb-img');
    var src = activeBtns[activeIdx].querySelector('img').getAttribute('src');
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
    if (trigger && activePopover !== document.getElementById(trigger.getAttribute('data-lb'))) {
      var id = trigger.getAttribute('data-lb');
      activePopover = document.getElementById(id);
      activeBtns = Array.prototype.slice.call(document.querySelectorAll('.photo-btn[data-lb="' + id + '"]'));
      showAt(activeBtns.indexOf(trigger));
      return;
    }
    var nav = e.target.closest('.lb-nav');
    if (nav && activePopover) {
      e.preventDefault();
      showAt(activeIdx + (nav.classList.contains('lb-next') ? 1 : -1));
      return;
    }
    // 点击图片外的空白区域关闭灯箱
    if (e.target.classList && e.target.classList.contains('lightbox') && activePopover) {
      activePopover.hidePopover();
    }
  });
  document.addEventListener('keydown', function (e) {
    if (!activePopover || !activePopover.matches(':popover-open')) return;
    if (e.key === 'ArrowLeft') { e.preventDefault(); showAt(activeIdx - 1); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); showAt(activeIdx + 1); }
  });
})();
"""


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
) -> str:
    """渲染完整 HTML 页面，含深色模式、OG 卡片与可选的纯前端搜索。"""
    esc = lambda s: html.escape(s, quote=True)
    desc = description or f"{title} · Telegram 频道静态镜像"
    page_url = site_url.rstrip("/") + canonical_path
    og = f'<meta property="og:image" content="{esc(og_image)}">\n' if og_image else ""
    tw = f'<meta name="twitter:image" content="{esc(og_image)}">\n' if og_image else ""
    search_html = ""
    if search:
        search_html = (
            '<section class="search-panel"><div class="search-wrap">'
            '<span class="search-icon" aria-hidden="true">⌕</span>'
            '<input id="q" class="search-input" type="search" placeholder="搜索文章标题或正文…" '
            'aria-label="搜索文章" autocomplete="off">'
            '<button id="search-clear" class="search-clear" type="button" aria-label="清空搜索" hidden>✕</button>'
            '<kbd class="search-kbd" aria-hidden="true">/</kbd>'
            '</div><div id="search-meta" class="search-meta" aria-live="polite"></div>'
            '<div id="search-hits" hidden></div></section>'
        )
    js = f'<script>{SEARCH_JS}</script>' if search else ""
    stats_html = f'<span class="site-stat">{esc(stats)}</span>' if stats else ""
    attrs = f' {body_attrs.strip()}' if body_attrs.strip() else ""
    nav_items = [
        ("home", "首页", f"{site_url}/"),
        ("archive", "全部归档", f"{site_url}/archive/"),
        ("rss", "RSS", f"{site_url}/rss.xml"),
        ("tg", "Telegram", f"https://t.me/{channel}"),
    ]
    nav_parts = []
    for key, label, url in nav_items:
        cls = ' class="active"' if key == active else ""
        ext = ' target="_blank" rel="noopener"' if key == "tg" else ""
        nav_parts.append(f'<a href="{esc(url)}"{cls}{ext}>{label}</a>')
    nav = "".join(nav_parts)
    return f"""<!DOCTYPE html>
<html lang="zh-cn">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#ffffff" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#000000" media="(prefers-color-scheme: dark)">
<title>{esc(title)}</title>
<meta name="description" content="{esc(desc)}">
<meta property="og:type" content="website">
<meta property="og:title" content="{esc(title)}">
<meta property="og:description" content="{esc(desc)}">
<meta property="og:url" content="{esc(page_url)}">
{og}<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{esc(title)}">
<meta name="twitter:description" content="{esc(desc)}">
{tw}<link rel="canonical" href="{esc(page_url)}">
<link rel="alternate" type="application/rss+xml" title="{esc(title)}" href="{esc(site_url)}/rss.xml">
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><text y='26' font-size='26'>📡</text></svg>">
<script>(function(){{try{{var t=localStorage.getItem('ixic-theme');if(t==='light'||t==='dark')document.documentElement.setAttribute('data-theme',t);}}catch(e){{}}}})();</script>
<style>{STYLE}</style>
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
    <a href="{esc(site_url)}/rss.xml">RSS</a>
    <a href="{esc(site_url)}/feed.json">JSON Feed</a>
    <a href="https://t.me/{esc(channel)}" target="_blank" rel="noopener">Telegram 原频道</a>
  </div>
  <div>Powered by tg-static-mirror · 生成时间 {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}</div>
</footer>
</div>
<button id="to-top" class="to-top" type="button" aria-label="返回顶部">↑</button>
{js}<script>{UI_JS}</script>
</body>
</html>
"""


def render_photos(post: dict) -> str:
    """渲染图片：首图 eager + 高优先级；同一条消息共用一个 popover 灯箱，支持左右切换。"""
    esc = lambda s: html.escape(s, quote=True)
    if not post["photos"]:
        return ""
    popover_id = f"lb-{post['id']}"
    alt = esc(post_title(post))
    out = []
    for idx, url in enumerate(post["photos"]):
        u = esc(url)
        loading = 'loading="eager" fetchpriority="high"' if idx == 0 else 'loading="lazy"'
        out.append(
            f'<button class="photo-btn" type="button" data-lb="{popover_id}" '
            f'popovertarget="{popover_id}" popovertargetaction="show" aria-label="点击查看大图">'
            f'<img src="{u}" alt="{alt}" {loading}></button>'
        )
    out.append(
        f'<div id="{popover_id}" class="lightbox" popover>'
        f'<button class="lb-close" type="button" popovertarget="{popover_id}" '
        f'popovertargetaction="hide" aria-label="关闭">✕</button>'
        f'<button class="lb-nav lb-prev" type="button" aria-label="上一张">‹</button>'
        f'<img class="lb-img" src="{esc(post["photos"][0])}" alt="{alt}">'
        f'<button class="lb-nav lb-next" type="button" aria-label="下一张">›</button>'
        f'<span class="lb-count"></span></div>'
    )
    return "".join(out)


def render_post_content(post: dict) -> str:
    return post["content"] + render_photos(post)


def render_item(post: dict, site_url: str) -> str:
    date_label, clock, full = format_post_time(post["datetime"])
    time_label = f'{date_label} <span class="t-clock">{clock}</span>' if clock else date_label
    return (
        f'<article class="item" id="post-{post["id"]}">'
        f'<div class="time-box"><time datetime="{html.escape(post["datetime"], quote=True)}" '
        f'title="{html.escape(full, quote=True)}">{time_label}</time></div>'
        f'<div class="text-box content">{render_post_content(post)}'
        f'<div class="post-nav"><a class="id-chip" href="{site_url}/posts/{post["id"]}.html">#{post["id"]}</a>'
        f'<a href="{html.escape(post["url"], quote=True)}" target="_blank" rel="noopener">Telegram 原文 ↗</a>'
        f'</div></div></article>'
    )


def page_url(page_no: int, site_url: str) -> str:
    """第 1 页为站点根，其余为 /page/<n>/。"""
    return f"{site_url}/" if page_no == 1 else f"{site_url}/page/{page_no}/"


def render_pagination(page_no: int, total_pages: int, total_posts: int, site_url: str) -> str:
    """生成分页导航条：上一页 / 页码 / 下一页 + 归档入口。"""
    if total_pages <= 1:
        return ""
    esc = lambda s: html.escape(s, quote=True)
    prev_href = page_url(page_no - 1, site_url) if page_no > 1 else ""
    next_href = page_url(page_no + 1, site_url) if page_no < total_pages else ""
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
        parts.append(f'<a{cls} href="{esc(page_url(n, site_url))}">{n}</a>')
        last = n

    return (
        f'<nav class="page-bar" id="page-bar" aria-label="文章分页">'
        f'<p class="pg-info">第 {page_no} / {total_pages} 页 · 共 {total_posts} 篇文章</p>'
        f'<div class="pg-links">{prev_el}{"".join(parts)}{next_el}</div>'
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
) -> str:
    """渲染首页/分页页：正文列表 + 分页导航 + 搜索。"""
    items = "\n".join(render_item(p, site_url) for p in posts_page)
    heading = f"最新 {len(posts_page)} 条" if page_no == 1 else f"第 {page_no} 页 · 更早的文章"
    body = (
        f'<div id="main-list">\n<p class="list-heading">{heading}'
        f'<span class="count-chip">共 {total_posts} 篇</span></p>\n'
        f'{items}\n</div>\n'
        + render_pagination(page_no, total_pages, total_posts, site_url)
    )
    canonical_path = "/" if page_no == 1 else f"/page/{page_no}/"
    title_suffix = "" if page_no == 1 else f" · 第 {page_no} 页"
    return render_page(
        data["title"] + title_suffix,
        data["description"],
        body,
        site_url,
        data["channel"],
        active="home",
        og_image=og_image,
        search=True,
        index_path="search-index.json" if page_no == 1 else "../../search-index.json",
        hide_on_search="main-list,page-bar",
        body_attrs='data-index="{idx}" data-hide-on-search="main-list,page-bar"'.format(
            idx="search-index.json" if page_no == 1 else "../../search-index.json"
        ),
        canonical_path=canonical_path,
        stats=f"{total_posts} 篇文章",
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
        parts.append(f'<section class="archive-month" id="m-{esc(month)}"><h2>{esc(month)}</h2>')
        for p in groups[month]:
            date_label, clock, _ = format_post_time(p["datetime"])
            day = date_label[-5:] if len(date_label) >= 5 else date_label
            title = esc(post_title(p))
            parts.append(
                f'<div class="archive-row"><span class="day">{esc(day)} {esc(clock)}</span>'
                f'<a href="{site_url}/posts/{p["id"]}.html">{title}</a>'
                f'<span class="anon">#{p["id"]}</span></div>'
            )
        parts.append("</section>")
    return '<div id="archive-list">\n' + "\n".join(parts) + "\n</div>"


def render_rss(data: dict, site_url: str) -> str:
    esc = lambda s: html.escape(s, quote=True)
    items = []
    for p in data["posts"]:
        pub = p["datetime"] or datetime.now(timezone.utc).isoformat()
        items.append(
            "    <item>\n"
            f"      <title>{esc(post_title(p))}</title>\n"
            f"      <link>{esc(p['url'])}</link>\n"
            f"      <guid>{esc(site_url)}/posts/{p['id']}.html</guid>\n"
            f"      <pubDate>{esc(pub)}</pubDate>\n"
            f"      <description><![CDATA[{p['content'].replace(']]>', ']]]]><![CDATA[>')}]]></description>\n"
            "    </item>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0"><channel>\n'
        f"  <title>{esc(data['title'])}</title>\n"
        f"  <description>{esc(data['description'] or data['title'])}</description>\n"
        f"  <link>{esc(site_url)}/</link>\n"
        "  <language>zh-cn</language>\n"
        + "\n".join(items)
        + "\n</channel></rss>\n"
    )


def render_feed_json(data: dict, site_url: str) -> str:
    items = [
        {
            "id": f"{site_url}/posts/{p['id']}.html",
            "url": p["url"],
            "title": post_title(p),
            "content_html": p["content"],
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
        (tmp / "page").mkdir()
        (tmp / ".nojekyll").write_text("", encoding="utf-8")
        if domain:
            (tmp / "CNAME").write_text(domain + "\n", encoding="utf-8")

        # 图片本地化：复用上次构建的 media，只下载新增图片；解决移动端访问 Telegram CDN 被阻断
        if local_media:
            old_media = out_dir / "media"
            if old_media.is_dir():
                shutil.copytree(old_media, tmp / "media", dirs_exist_ok=True)
            all_urls = [u for p in posts for u in p["photos"]]
            media_map = download_media(all_urls, tmp / "media")
            if media_map:
                data = dict(data)
                data["posts"] = [
                    dict(p, photos=[media_map.get(u, u) for u in p["photos"]])
                    for p in posts
                ]
                posts = data["posts"]
        og_image = next((p["photos"][0] for p in posts if p["photos"]), "")
        if og_image.startswith("/"):
            og_image = site_url + og_image

        # 首页 + 全量分页：每页 HOME_PAGE_SIZE 条，URL 为 / 与 /page/<n>/
        total_pages = max(1, (len(posts) + HOME_PAGE_SIZE - 1) // HOME_PAGE_SIZE)
        for page_no in range(1, total_pages + 1):
            start = (page_no - 1) * HOME_PAGE_SIZE
            page_posts = posts[start:start + HOME_PAGE_SIZE]
            page_html = render_list_page(
                page_posts, page_no, total_pages, len(posts), data, site_url, og_image
            )
            target = tmp / "index.html" if page_no == 1 else tmp / "page" / str(page_no) / "index.html"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(page_html, encoding="utf-8")

        # 归档页：全量按月分组 + 搜索框
        (tmp / "archive" / "index.html").write_text(
            render_page(
                "全部归档 · " + data["title"], data["description"],
                render_archive(data, site_url), site_url, data["channel"],
                active="archive", og_image=og_image, search=True,
                index_path="../search-index.json", hide_on_search="archive-list",
                body_attrs='data-index="../search-index.json" data-hide-on-search="archive-list"',
                stats=f"{len(data['posts'])} 篇文章",
            ),
            encoding="utf-8",
        )

        # 搜索索引：纯前端即时搜索
        search_items = [
            {
                "id": p["id"],
                "title": post_title(p),
                "text": p["text"],
                "date": format_post_time(p["datetime"])[0],
                "href": f"{site_url}/posts/{p['id']}.html",
            }
            for p in posts
        ]
        (tmp / "search-index.json").write_text(
            json.dumps({"updated": datetime.now(timezone.utc).isoformat(), "items": search_items},
                       ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        # 每篇文章独立页 + 上下篇导航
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
                f'<div class="text-box content">{render_post_content(p)}</div>'
                f'<div class="post-nav"><a class="id-chip" href="{site_url}/posts/{p["id"]}.html">#{p["id"]}</a>'
                f'<a href="{html.escape(p["url"], quote=True)}" target="_blank" rel="noopener">Telegram 原文 ↗</a>'
                f'</div>{pager}'
            )
            (tmp / "posts" / f"{p['id']}.html").write_text(
                render_page(
                    f"{post_title(p)} | {data['title']}",
                    data["description"],
                    body,
                    site_url,
                    data["channel"],
                    active="",
                    og_image=p["photos"][0] if p["photos"] else og_image,
                ),
                encoding="utf-8",
            )

        (tmp / "rss.xml").write_text(render_rss(data, site_url), encoding="utf-8")
        (tmp / "feed.json").write_text(render_feed_json(data, site_url), encoding="utf-8")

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
        merged[p["id"]] = p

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
                merged[p["id"]] = p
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
                    help="缓存目录，保存 posts.json 与 last_good.html")
    ap.add_argument("--timeout", type=int, default=20)
    ap.add_argument("--max-pages", type=int, default=25, help="全量翻抓最大页数（每页约 20 条）")
    ap.add_argument("--no-media", action="store_true", help="跳过图片本地化，保留 Telegram CDN 链接")
    ap.add_argument("--media", action="store_true", help="离线夹具模式也强制下载图片")
    args = ap.parse_args()

    cache_dir = Path(args.cache)
    try:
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
                html_cache = cache_dir / "last_good.html"
                if posts_cache.exists():
                    cached = json.loads(posts_cache.read_text(encoding="utf-8"))
                    print(f"[warn] 在线抓取失败，使用全量快照重建: {exc}", file=sys.stderr)
                    data = {
                        "channel": args.channel,
                        "title": cached.get("title") or args.channel,
                        "description": cached.get("description") or "",
                        "posts": cached.get("posts", []),
                    }
                    first_html = html_cache.read_text(encoding="utf-8") if html_cache.exists() else ""
                    source_label = str(posts_cache)
                elif html_cache.exists():
                    print(f"[warn] 在线抓取失败，使用上次成功快照重建: {exc}", file=sys.stderr)
                    first_html = html_cache.read_text(encoding="utf-8")
                    data = parse_channel(first_html, args.channel)
                    source_label = str(html_cache)
                else:
                    raise

        if not data["posts"]:
            raise RuntimeError(f"解析到 0 条有效消息（来源 {source_label}），拒绝覆盖站点")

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
            if first_html:
                (cache_dir / "last_good.html").write_text(first_html, encoding="utf-8")
        print(f"OK: 来源 {source_label}，生成 {len(data['posts'])} 条消息 -> {args.out}")
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
