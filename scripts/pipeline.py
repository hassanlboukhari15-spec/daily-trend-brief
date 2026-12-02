#!/usr/bin/env python3
"""Daily Trend Brief: fetch trends -> draft with Gemini -> quality gate -> build static site.

Stdlib only. Usage:
  python scripts/pipeline.py            # publish one article
  python scripts/pipeline.py --dry-run  # fetch + draft + gate, write nothing
Env: GEMINI_API_KEY (required), GEMINI_MODEL (default gemini-2.5-flash), SITE_URL (public base URL).
"""
from __future__ import annotations

import argparse
import datetime as dt
import difflib
import email.utils
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "data" / "posts.json"
DOCS = ROOT / "docs"
SITE_NAME = "Daily Trend Brief"
UA = "daily-trend-brief/1.0"
MAX_DRAFT_ATTEMPTS = 3
RSS_FEEDS = [
    "https://trends.google.com/trending/rss?geo=MA",
    "https://trends.google.com/trending/rss?geo=US",
]
HN_TOP = "https://hacker-news.firebaseio.com/v0/topstories.json"
HN_ITEM = "https://hacker-news.firebaseio.com/v0/item/{}.json"

PROMPT = """You are a careful news explainer writing for a general audience.
Topic: {topic}

Source articles (the ONLY facts you may use; cite them by URL):
{sources}

Write an original article of at least 600 words in English.
Rules:
- Use only facts present in the source articles. Do not invent statistics, quotes, dates or names.
- If the sources are thin, say so explicitly and explain what is still unknown.
- Structure: an intro paragraph, then 3-4 sections, each starting with a "## " heading. End with a "## What to watch next" section.
- Do not put any URL in the body. Sources are listed separately.
Return ONLY JSON with keys: "title" (string, 15-110 chars), "meta_description" (string, 50-160 chars),
"body_markdown" (string)."""


def log(msg: str) -> None:
    print(f"[{dt.datetime.now(dt.timezone.utc):%H:%M:%S}] {msg}", flush=True)


def http_get(url: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ---------- 1. Fetch trend candidates ----------
def fetch_candidates() -> list[dict]:
    """Return [{topic, sources: [{title, url}]}]. A failing source is skipped, never fatal."""
    items: list[dict] = []
    for feed in RSS_FEEDS:
        try:
            root = ET.fromstring(http_get(feed))
        except Exception as exc:  # noqa: BLE001 - one bad source must not stop the run
            log(f"warn: {feed}: {exc}")
            continue
        for item in root.iter("item"):
            topic = (item.findtext("title") or "").strip()
            sources = []
            for ni in item.iter():
                if ni.tag.rsplit("}", 1)[-1] != "news_item":
                    continue
                title, url = ni.findtext("{*}news_item_title"), ni.findtext("{*}news_item_url")
                if title and url and url.startswith("https://"):
                    sources.append({"title": title.strip(), "url": url.strip()})
            if topic:
                items.append({"topic": topic, "sources": sources[:5]})
    try:
        for story_id in json.loads(http_get(HN_TOP))[:12]:
            story = json.loads(http_get(HN_ITEM.format(story_id)))
            if story.get("title") and str(story.get("url", "")).startswith("https://"):
                items.append({"topic": story["title"], "sources": [{"title": story["title"], "url": story["url"]}]})
    except Exception as exc:  # noqa: BLE001
        log(f"warn: hacker news: {exc}")
    return items


def normalize(text: str) -> str:
    return re.sub(r"[^\w ]+", "", text.lower()).strip()


def pick_topic(candidates: list[dict], history: list[dict]) -> dict | None:
    """Highest-sourced candidate that is not a near-duplicate of a recent post."""
    seen = [normalize(p["topic"]) for p in history[-200:]]
    for cand in sorted(candidates, key=lambda c: -len(c["sources"])):
        norm = normalize(cand["topic"])
        if not cand["sources"] or not norm:
            continue
        if any(difflib.SequenceMatcher(None, norm, s).ratio() > 0.8 for s in seen):
            continue
        return cand
    return None


# ---------- 2. Draft with Gemini ----------
def call_gemini(prompt: str, api_key: str, model: str) -> dict:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.4, "maxOutputTokens": 4096},
    }).encode("utf-8")
    for attempt in range(1, 5):
        req = urllib.request.Request(url, data=body, headers={
            "Content-Type": "application/json", "x-goog-api-key": api_key, "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                data = json.loads(resp.read())
            return json.loads(data["candidates"][0]["content"]["parts"][0]["text"], strict=False)
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504) and attempt < 4:
                wait = 2 ** attempt * 5  # exponential backoff: 10s, 20s, 40s
                log(f"gemini HTTP {exc.code}, retry in {wait}s")
                time.sleep(wait)
                continue
            raise RuntimeError(f"Gemini HTTP {exc.code}") from exc
        except (KeyError, IndexError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Gemini bad response: {exc}") from exc
    raise RuntimeError("Gemini: retries exhausted")


# ---------- 3. Quality gate ----------
BANNED = ("[insert", "lorem ipsum", "as an ai", "i cannot", "todo:")
URL_RE = re.compile(r"https?://\S+")
LINK_RE = re.compile(r"\[([^\]]+)\]\(https?://[^)]*\)")


def strip_links(body: str) -> str:
    """Sources are listed separately, so inline links are removed deterministically."""
    body = LINK_RE.sub(r"\1", body)
    return URL_RE.sub("", body).replace("()", "")


def check_draft(draft: dict) -> list[str]:
    problems: list[str] = []
    title = str(draft.get("title", "")).strip()
    meta = str(draft.get("meta_description", "")).strip()
    body = str(draft.get("body_markdown", "")).strip()
    if not 15 <= len(title) <= 110:
        problems.append("title length")
    if not 50 <= len(meta) <= 160:
        problems.append("meta description length")
    words = len(body.split())
    if not 300 <= words <= 1200:
        problems.append(f"word count {words}")
    if len(re.findall(r"^## .+", body, re.M)) < 3:
        problems.append("fewer than 3 section headings")
    if URL_RE.search(body):
        problems.append("URL inside body")
    if any(b in body.lower() for b in BANNED):
        problems.append("placeholder or refusal text")
    return problems


# ---------- 4. Render ----------
def inline(text: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", html.escape(text))


def render_md(md: str) -> str:
    out: list[str] = []
    in_list = False
    for raw in md.splitlines():
        line = raw.strip()
        if line.startswith(("- ", "* ")):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{inline(line[2:])}</li>")
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        if not line:
            continue
        m = re.match(r"^(#{2,3}) (.*)", line)
        if m:
            out.append(f"<h{len(m.group(1))}>{inline(m.group(2))}</h{len(m.group(1))}>")
        else:
            out.append(f"<p>{inline(line)}</p>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


def page(title: str, desc: str, body: str, base: str, root: str, canonical: str = "") -> str:
    canon = f'<link rel="canonical" href="{html.escape(canonical)}">' if canonical else ""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><meta name="description" content="{html.escape(desc)}">{canon}
<link rel="stylesheet" href="{root}style.css"></head>
<body><header><a href="{root}index.html">{SITE_NAME}</a></header><main>{body}</main>
<footer>Auto-generated from public trend data. Sources are linked on every article.</footer></body></html>"""


def render_post(p: dict, base: str) -> str:
    sources = "".join(
        f'<li><a href="{html.escape(s["url"])}" rel="nofollow noopener" target="_blank">{html.escape(s["title"])}</a></li>'
        for s in p["sources"])
    body = (f'<article><h1>{html.escape(p["title"])}</h1><p class="meta">{p["date"]}</p>'
            f'{render_md(p["body_markdown"])}<h3>Sources</h3><ul class="sources">{sources}</ul></article>')
    return page(p["title"], p["meta"], body, base, "../", f"{base}/posts/{p['slug']}.html")


def render_index(posts: list[dict], base: str) -> str:
    items = "".join(
        f'<li><span class="meta">{p["date"]}</span> <a href="posts/{p["slug"]}.html">{html.escape(p["title"])}</a>'
        f'<p>{html.escape(p["meta"])}</p></li>' for p in reversed(posts))
    body = f"<h1>{SITE_NAME}</h1><p>One sourced explainer a day on what is trending.</p><ul class=\"list\">{items}</ul>"
    return page(SITE_NAME, "Daily sourced explainers on trending topics.", body, base, "", f"{base}/")


def render_feed(posts: list[dict], base: str) -> str:
    entries = "".join(
        f"<item><title>{html.escape(p['title'])}</title><link>{base}/posts/{p['slug']}.html</link>"
        f"<guid>{base}/posts/{p['slug']}.html</guid><description>{html.escape(p['meta'])}</description>"
        f"<pubDate>{email.utils.format_datetime(dt.datetime.fromisoformat(p['date']).replace(tzinfo=dt.timezone.utc))}</pubDate></item>"
        for p in reversed(posts[-50:]))
    return (f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
            f"<title>{SITE_NAME}</title><link>{base}/</link><description>Daily sourced explainers</description>"
            f"{entries}</channel></rss>")


def render_sitemap(posts: list[dict], base: str) -> str:
    urls = [f"{base}/"] + [f"{base}/posts/{p['slug']}.html" for p in posts]
    return ('<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemap.org/schemas/sitemap/0.9">'
            + "".join(f"<url><loc>{html.escape(u)}</loc></url>" for u in urls) + "</urlset>")


CSS = """body{font:17px/1.6 system-ui,sans-serif;max-width:720px;margin:0 auto;padding:0 16px;color:#1a1a1a}
header{padding:20px 0;border-bottom:1px solid #ddd}header a{font-weight:700;color:#1a1a1a;text-decoration:none}
h1{line-height:1.25}.meta{color:#666;font-size:14px}.list{list-style:none;padding:0}.list li{margin:22px 0}
.list p{margin:4px 0;color:#444}footer{margin:40px 0;color:#888;font-size:13px;border-top:1px solid #ddd;padding-top:12px}"""


def write_site(posts: list[dict], base: str, out: Path) -> None:
    write_text(out / "style.css", CSS)
    write_text(out / ".nojekyll", "")
    for p in posts:
        write_text(out / "posts" / f"{p['slug']}.html", render_post(p, base))
    write_text(out / "index.html", render_index(posts, base))
    write_text(out / "feed.xml", render_feed(posts, base))
    write_text(out / "sitemap.xml", render_sitemap(posts, base))
    write_text(out / "robots.txt", f"User-agent: *\nAllow: /\nSitemap: {base}/sitemap.xml\n")


# ---------- Orchestration ----------
def load_posts() -> list[dict]:
    return json.loads(DATA_FILE.read_text(encoding="utf-8")) if DATA_FILE.exists() else []


def make_slug(title: str, date: str, existing: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:60] or "post"
    slug, n = f"{date}-{base}", 2
    while slug in existing:
        slug, n = f"{date}-{base}-{n}", n + 1
    return slug


def run(dry_run: bool, base: str) -> int:
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        log("GEMINI_API_KEY is not set")
        return 1
    model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
    posts = load_posts()

    candidates = fetch_candidates()
    log(f"candidates: {len(candidates)}")
    topic = pick_topic(candidates, posts)
    if topic is None:
        log("no new topic with sources; nothing to publish")
        return 0
    log(f"topic: {topic['topic']} ({len(topic['sources'])} sources)")

    sources_txt = "\n".join(f"- {s['title']} | {s['url']}" for s in topic["sources"]) or "(none)"
    prompt = PROMPT.format(topic=topic["topic"], sources=sources_txt)
    draft, problems = None, []
    for attempt in range(1, MAX_DRAFT_ATTEMPTS + 1):
        try:
            candidate = call_gemini(prompt, api_key, model)
        except RuntimeError as exc:
            problems = [str(exc)]
            log(f"attempt {attempt} failed: {exc}")
            continue
        candidate["body_markdown"] = strip_links(str(candidate.get("body_markdown", "")))
        problems = check_draft(candidate)
        if not problems:
            draft = candidate
            break
        log(f"attempt {attempt} rejected: {', '.join(problems)}")
    if draft is None:
        log(f"FAILED quality gate after {MAX_DRAFT_ATTEMPTS} attempts: {problems}")
        return 1

    date = dt.datetime.now(dt.timezone.utc).date().isoformat()
    post = {
        "slug": make_slug(draft["title"], date, {p["slug"] for p in posts}),
        "title": draft["title"].strip(),
        "meta": draft["meta_description"].strip(),
        "date": date,
        "topic": topic["topic"],
        "body_markdown": draft["body_markdown"].strip(),
        "sources": topic["sources"],  # fetched links only; the model never supplies URLs
    }
    if dry_run:
        log(f"DRY RUN ok: '{post['title']}' ({len(post['body_markdown'].split())} words) - nothing written")
        return 0
    posts.append(post)
    write_text(DATA_FILE, json.dumps(posts, indent=2, ensure_ascii=False))
    write_site(posts, base, DOCS)
    log(f"published: {post['slug']} -> {base or '(set SITE_URL)'}/posts/{post['slug']}.html")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="draft and gate without writing anything")
    args = parser.parse_args()
    sys.exit(run(args.dry_run, os.environ.get("SITE_URL", "").rstrip("/")))
