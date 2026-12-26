#!/usr/bin/env python3
"""Telegram 频道静态镜像生成器。

抓取 https://t.me/s/<CHANNEL>，生成静态 HTML / RSS / JSON Feed，
供 GitHub Pages 或任意静态托管使用，不依赖 Cloudflare Pages 或 SSR。

用法:
    python generate.py --channel ixicxx --out site --site-url https://tg.ixic.eu.org
    python generate.py --source fixtures/telegram.html --out site   # 离线自测
"""

import argparse
import html
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from bs4 import BeautifulSoup, NavigableString, Tag

DEFAULT_HOSTS = ["t.me", "telegram.dog", "telegram.me"]
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
ALLOWED_TAGS = {
    "a", "b", "strong", "i", "em", "u", "s", "br", "code", "pre",
    "blockquote", "ul", "ol", "li", "p", "span", "tg-spoiler",
}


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


def parse_channel(raw_html: str, channel: str) -> dict:
    """解析 t.me/s/<channel> 页面，返回频道信息与消息列表（最新在前）。"""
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
    }


def fetch_source(channel: str, hosts: list[str], timeout: int) -> tuple[str, str]:
    """轮换多个 Telegram 前端域名抓取，返回 (原始 HTML, 来源 URL)。"""
    errors = []
    for host in hosts:
        url = f"https://{host}/s/{channel}"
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
            if parse_channel(raw, channel)["posts"]:
                return raw, url
            errors.append(f"{host}: 页面无有效消息（可能限流）")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            errors.append(f"{host}: {exc}")
    raise RuntimeError("所有 Telegram 前端抓取失败 -> " + "; ".join(errors))


def format_post_time(dt: str) -> str:
    """把 ISO 时间转成中文展示时间（Asia/Shanghai）。"""
    if not dt:
        return ""
    try:
        parsed = datetime.fromisoformat(dt.replace("Z", "+00:00"))
        local = parsed.astimezone(timezone(offset=timedelta(hours=8)))
        weekday = "周" + "一二三四五六日"[local.weekday()]
        return f"{local:%H:%M} · {local.year}年{local.month}月{local.day}日 · {weekday}"
    except ValueError:
        return dt


STYLE = """
:root { --bg:#f4f1ec; --fg:#2b2825; --muted:#8a8177; --accent:#b5651d; --line:#e2dcd3; }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--fg);
  font-family:Georgia,"Songti SC","Noto Serif CJK SC",serif; line-height:1.75; }
#wrapper { max-width:760px; margin:0 auto; padding:48px 22px 80px; }
header { border-bottom:1px solid var(--line); padding-bottom:18px; margin-bottom:30px; }
h1 { font-size:1.9rem; margin:0 0 6px; letter-spacing:.02em; }
.site-desc { color:var(--muted); font-size:.92rem; margin:0; }
a { color:var(--accent); text-decoration:none; }
a:hover { text-decoration:underline; }
.item { display:grid; grid-template-columns:130px 1fr; gap:16px;
  padding:18px 0; border-bottom:1px solid var(--line); }
.time-box { position:relative; color:var(--muted); font-size:.78rem; padding-top:3px; }
.time-box::after { content:""; position:absolute; right:-8px; top:9px;
  width:6px; height:6px; border-radius:50%; background:var(--accent); }
.time a { color:var(--muted); }
.text-box { overflow-wrap:anywhere; }
.text-box p { margin:0 0 10px; }
.text-box img { max-width:100%; height:auto; border-radius:6px; display:block; margin:12px 0; }
.text-box blockquote { margin:10px 0; padding-left:12px; border-left:3px solid var(--line); color:var(--muted); }
.post-nav { margin-top:20px; font-size:.86rem; color:var(--muted); }
footer { margin-top:48px; color:var(--muted); font-size:.8rem; text-align:center; }
@media (max-width:600px) { .item { grid-template-columns:1fr; gap:4px; } .time-box::after { display:none; } }
"""


def render_page(title: str, description: str, body: str, site_url: str, channel: str) -> str:
    esc = lambda s: html.escape(s, quote=True)
    return f"""<!DOCTYPE html>
<html lang="zh-cn">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#f4f1ec">
<title>{esc(title)}</title>
<meta name="description" content="{esc(description)}">
<link rel="canonical" href="{esc(site_url)}/">
<link rel="alternate" type="application/rss+xml" title="{esc(title)}" href="{esc(site_url)}/rss.xml">
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><text y='26' font-size='26'>📡</text></svg>">
<style>{STYLE}</style>
</head>
<body>
<div id="wrapper">
<header>
  <h1><a href="{esc(site_url)}/" style="color:inherit">{esc(title)}</a></h1>
  <p class="site-desc">{esc(description)} · <a href="https://t.me/{esc(channel)}" target="_blank" rel="noopener">Telegram</a> · <a href="{esc(site_url)}/rss.xml">RSS</a></p>
</header>
<main>
{body}
</main>
<footer>Powered by tg-static-mirror · 生成时间 {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}</footer>
</div>
</body>
</html>
"""


def render_post_content(post: dict) -> str:
    photos = "".join(f'<img src="{html.escape(p, quote=True)}" alt="" loading="lazy">' for p in post["photos"])
    return post["content"] + photos


def render_item(post: dict, site_url: str) -> str:
    t = format_post_time(post["datetime"])
    return (
        f'<article class="item" id="post-{post["id"]}">'
        f'<div class="time-box"><div class="time">'
        f'<a href="{site_url}/posts/{post["id"]}.html" title="{html.escape(post["datetime"], quote=True)}">{html.escape(t)}</a>'
        f'</div></div>'
        f'<div class="text-box content">{render_post_content(post)}'
        f'<div class="post-nav"><a href="{site_url}/posts/{post["id"]}.html">#{post["id"]}</a> · '
        f'<a href="{html.escape(post["url"], quote=True)}" target="_blank" rel="noopener">Telegram 原文</a></div>'
        f'</div></article>'
    )


def render_rss(data: dict, site_url: str) -> str:
    esc = lambda s: html.escape(s, quote=True)
    items = []
    for p in data["posts"]:
        pub = p["datetime"] or datetime.now(timezone.utc).isoformat()
        items.append(
            "    <item>\n"
            f"      <title>{esc(p['text'].splitlines()[0][:120] if p['text'] else '#' + p['id'])}</title>\n"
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
        f"  <description>{esc(data['description'])}</description>\n"
        f"  <link>{esc(site_url)}/</link>\n"
        f"  <language>zh-cn</language>\n"
        + "\n".join(items)
        + "\n</channel></rss>\n"
    )


def render_feed_json(data: dict, site_url: str) -> str:
    items = [
        {
            "id": f"{site_url}/posts/{p['id']}.html",
            "url": p["url"],
            "title": p["text"].splitlines()[0][:120] if p["text"] else f"#{p['id']}",
            "content_html": p["content"],
            "date_published": p["datetime"],
        }
        for p in data["posts"]
    ]
    return json.dumps(
        {
            "version": "https://jsonfeed.org/version/1.1",
            "title": data["title"],
            "description": data["description"],
            "home_page_url": f"{site_url}/",
            "feed_url": f"{site_url}/feed.json",
            "items": items,
        },
        ensure_ascii=False,
        indent=2,
    )


def build_site(data: dict, out_dir: Path, site_url: str, domain: str) -> None:
    """原子构建：先写临时目录，成功后再整体替换 out_dir。"""
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="tg-mirror-", dir=str(out_dir.parent)))
    try:
        (tmp / "posts").mkdir()
        (tmp / ".nojekyll").write_text("", encoding="utf-8")
        if domain:
            (tmp / "CNAME").write_text(domain + "\n", encoding="utf-8")

        items = "\n".join(render_item(p, site_url) for p in data["posts"])
        (tmp / "index.html").write_text(
            render_page(data["title"], data["description"], items, site_url, data["channel"]),
            encoding="utf-8",
        )
        for p in data["posts"]:
            body = (
                f'<div class="text-box content">{render_post_content(p)}</div>'
                f'<div class="post-nav"><a href="{site_url}/">← 返回首页</a> · '
                f'<a href="{html.escape(p["url"], quote=True)}" target="_blank" rel="noopener">Telegram 原文</a></div>'
            )
            (tmp / "posts" / f"{p['id']}.html").write_text(
                render_page(
                    f"{p['text'].splitlines()[0][:80] if p['text'] else '#' + p['id']} | {data['title']}",
                    data["description"],
                    body,
                    site_url,
                    data["channel"],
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


def main() -> int:
    ap = argparse.ArgumentParser(description="Telegram 频道静态镜像生成器")
    ap.add_argument("--channel", default=os.environ.get("CHANNEL", "ixicxx"))
    ap.add_argument("--site-url", default=os.environ.get("SITE_URL", "https://tg.ixic.eu.org"))
    ap.add_argument("--domain", default=os.environ.get("DOMAIN", "tg.ixic.eu.org"),
                    help="写入 site/CNAME 的自定义域名，留空则不生成 CNAME")
    ap.add_argument("--out", default=os.environ.get("OUT_DIR", "site"))
    ap.add_argument("--source", default="", help="本地 HTML 文件路径（离线自测用）")
    ap.add_argument("--cache", default=os.environ.get("CACHE_FILE", "cache/last_good.html"))
    ap.add_argument("--timeout", type=int, default=20)
    args = ap.parse_args()

    try:
        if args.source:
            raw = Path(args.source).read_text(encoding="utf-8")
            source_label = args.source
        else:
            try:
                raw, source_label = fetch_source(args.channel, DEFAULT_HOSTS, args.timeout)
            except RuntimeError as exc:
                cache_file = Path(args.cache)
                if cache_file.exists():
                    print(f"[warn] 在线抓取失败，使用上次成功快照重建: {exc}", file=sys.stderr)
                    raw = cache_file.read_text(encoding="utf-8")
                    source_label = str(cache_file)
                else:
                    raise

        data = parse_channel(raw, args.channel)
        if not data["posts"]:
            raise RuntimeError(f"解析到 0 条有效消息（来源 {source_label}），拒绝覆盖站点")

        build_site(data, Path(args.out), args.site_url.rstrip("/"), args.domain)
        if not args.source:
            cache_file = Path(args.cache)
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(raw, encoding="utf-8")
        print(f"OK: 来源 {source_label}，生成 {len(data['posts'])} 条消息 -> {args.out}")
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
