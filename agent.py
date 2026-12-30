#!/usr/bin/env python3
"""Daily AI news digest agent for a Telegram channel.

Reads recent news from RSS feeds, asks an LLM (OpenAI-compatible API) to write
a Persian digest, and posts it to a Telegram channel through a bot.

Uses only the Python standard library.
"""

import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

DEFAULT_FEEDS = [
    # Google News (English) about AI, last day
    "https://news.google.com/rss/search?q=artificial+intelligence+when:1d&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=OpenAI+OR+Anthropic+OR+Google+Gemini+OR+DeepSeek+when:1d&hl=en-US&gl=US&ceid=US:en",
    "https://techcrunch.com/category/artificial-intelligence/feed/",
    "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
]

USER_AGENT = "Mozilla/5.0 (compatible; AINewsAgent/1.0)"


def env(name, default=None, required=False):
    value = os.environ.get(name, "").strip()
    if not value:
        if required:
            sys.exit(f"Missing required environment variable: {name}")
        return default
    return value


def http_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def strip_html(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_date(value):
    if not value:
        return None
    value = value.strip()
    try:
        dt = parsedate_to_datetime(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        pass
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        return None


def source_name(url):
    m = re.match(r"https?://([^/]+)", url or "")
    host = m.group(1) if m else ""
    return host.replace("www.", "")


def parse_feed(raw):
    """Parse RSS 2.0 or Atom. Return list of dicts: title, link, summary, date."""
    root = ET.fromstring(raw)
    items = []

    def local(tag):
        return tag.rsplit("}", 1)[-1]

    # RSS: channel/item ; Atom: feed/entry
    for node in root.iter():
        if local(node.tag) not in ("item", "entry"):
            continue
        title, link, summary, date = "", "", "", None
        for child in node:
            name = local(child.tag)
            if name == "title":
                title = strip_html("".join(child.itertext()))
            elif name == "link":
                href = child.attrib.get("href")
                link = href or (child.text or "").strip()
            elif name in ("description", "summary", "content"):
                if not summary:
                    summary = strip_html("".join(child.itertext()))
            elif name in ("pubDate", "published", "updated", "date"):
                if date is None:
                    date = parse_date((child.text or "").strip())
        if title and link:
            items.append({"title": title, "link": link, "summary": summary, "date": date})
    return items


def collect_news(feeds, max_age_hours, per_feed=8, total_limit=40):
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=max_age_hours)
    seen_titles = set()
    news = []

    for feed_url in feeds:
        try:
            raw = http_get(feed_url)
            items = parse_feed(raw)
        except Exception as exc:
            print(f"[warn] feed failed: {feed_url}: {exc}", file=sys.stderr)
            continue

        kept = 0
        for item in items:
            if item["date"] and item["date"] < cutoff:
                continue
            key = re.sub(r"\W+", " ", item["title"].lower()).strip()[:70]
            if key in seen_titles:
                continue
            seen_titles.add(key)
            item["source"] = source_name(item["link"])
            item["summary"] = item["summary"][:300]
            news.append(item)
            kept += 1
            if kept >= per_feed:
                break

    # Newest first, then cap
    news.sort(key=lambda x: x["date"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return news[:total_limit]


def build_prompt(news, count, language, max_age_hours):
    lines = []
    for i, item in enumerate(news, 1):
        lines.append(
            f"{i}. Title: {item['title']}\n"
            f"   Source: {item['source']}\n"
            f"   URL: {item['link']}\n"
            f"   Summary: {item['summary']}\n"
        )
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return (
        f"You are the editor of a Telegram channel about artificial intelligence news.\n"
        f"Today (UTC): {today}. News below are from the last {max_age_hours} hours.\n\n"
        f"Write ONE Telegram post in {language} that reports the {count} most important AI news.\n\n"
        f"Rules:\n"
        f"- Pick the {count} most important items. Drop duplicates and minor items.\n"
        f"- Start with a short headline line with 1-2 emojis, then a blank line.\n"
        f"- For each item write:\n"
        f"  ▫️ <b>Short title in {language}</b>\n"
        f"  1-2 short sentences in {language}.\n"
        f'  <a href="URL">منبع</a>\n'
        f'- Use ONLY this HTML: <b>, <i>, <a href="...">. No markdown (** or # or []()).\n'
        f"- Use the exact URL given for each item. Do not invent URLs, facts or numbers.\n"
        f"- Keep the whole post under 3500 characters.\n"
        f"- End with 3-4 related hashtags.\n\n"
        f"News items:\n\n" + "\n".join(lines)
    )


FALLBACK_MODELS = ["gemini-3.6-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]


def call_llm(prompt):
    api_key = env("LLM_API_KEY", required=True)
    base_url = env("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai").rstrip("/")
    primary = env("LLM_MODEL", "gemini-3.6-flash")
    models = [primary] + [m for m in FALLBACK_MODELS if m != primary]
    url = base_url + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }

    last_error = None
    for model in models:
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": "You are a careful news editor. You only use facts from the given items."},
                {"role": "user", "content": prompt},
            ],
            "temperature": 0.4,
        }
        data = json.dumps(payload).encode("utf-8")
        for attempt in range(2):
            try:
                req = urllib.request.Request(url, data=data, headers=headers, method="POST")
                with urllib.request.urlopen(req, timeout=120) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                return body["choices"][0]["message"]["content"].strip()
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:500]
                last_error = f"{model}: HTTP {exc.code}: {detail}"
                if exc.code in (404, 429, 500, 502, 503, 504):
                    print(f"[warn] {last_error}", file=sys.stderr)
                    time.sleep(3)
                    continue
                sys.exit(f"LLM request failed: {last_error}")
            except Exception as exc:
                last_error = f"{model}: {exc}"
                print(f"[warn] {last_error}", file=sys.stderr)
                time.sleep(3)
        print(f"[warn] model {model} failed, trying next model", file=sys.stderr)
    sys.exit(f"LLM request failed: {last_error}")


def clean_post(text):
    # Remove common markdown wrappers a model may add by mistake
    text = re.sub(r"```[a-zA-Z]*\n?", "", text).replace("```", "")
    if text.startswith("**") or text.startswith("# "):
        text = re.sub(r"^\s*#+\s*", "", text)
    return text.strip()


def split_message(text, limit=4000):
    """Split long text at paragraph boundaries, then line boundaries."""
    if len(text) <= limit:
        return [text]
    parts = []
    current = ""
    for para in text.split("\n\n"):
        block = para if not current else "\n\n" + para
        if len(current) + len(block) <= limit:
            current += block
            continue
        if current:
            parts.append(current)
            current = ""
        if len(para) <= limit:
            current = para
        else:
            for line in para.split("\n"):
                piece = line if not current else "\n" + line
                if len(current) + len(piece) <= limit:
                    current += piece
                else:
                    if current:
                        parts.append(current)
                    while len(line) > limit:
                        parts.append(line[:limit])
                        line = line[limit:]
                    current = line
    if current:
        parts.append(current)
    return parts


def send_telegram(text, parse_mode="HTML"):
    token = env("TELEGRAM_BOT_TOKEN", required=True)
    channel = env("TELEGRAM_CHANNEL_ID", required=True)
    api_base = env("TELEGRAM_API_BASE", "https://api.telegram.org").rstrip("/")
    url = f"{api_base}/bot{token}/sendMessage"
    payload = {
        "chat_id": channel,
        "text": text,
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            if not body.get("ok"):
                raise RuntimeError(f"Telegram error: {body}")
            return body
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        # Retry as plain text if the model produced broken HTML
        if exc.code == 400 and parse_mode == "HTML" and "can't parse entities" in detail:
            print("[warn] HTML parse failed, resending as plain text", file=sys.stderr)
            return send_telegram(text, parse_mode=None)
        raise RuntimeError(f"Telegram HTTP {exc.code}: {detail}")


def main():
    dry_run = env("DRY_RUN", "0") in ("1", "true", "yes")
    max_age_hours = int(env("MAX_AGE_HOURS", "26"))
    count = int(env("POST_COUNT", "5"))
    language = env("POST_LANGUAGE", "Persian (فارسی)")
    feeds_env = env("NEWS_FEEDS")
    feeds = [f.strip() for f in feeds_env.split(",") if f.strip()] if feeds_env else DEFAULT_FEEDS

    print(f"Fetching {len(feeds)} feeds...")
    news = collect_news(feeds, max_age_hours)
    print(f"Found {len(news)} recent items.")
    if len(news) < 3:
        sys.exit("Not enough recent news items to build a digest.")

    prompt = build_prompt(news, count, language, max_age_hours)

    if dry_run and not env("LLM_API_KEY"):
        print("\n--- DRY RUN: no LLM_API_KEY, printing prompt only ---\n")
        print(prompt)
        return

    post = clean_post(call_llm(prompt))
    print("\n--- Generated post ---\n")
    print(post)

    if dry_run:
        print("\n--- DRY RUN: not sending to Telegram ---")
        return

    for part in split_message(post):
        send_telegram(part)
        time.sleep(1)
    print("Posted to Telegram.")


if __name__ == "__main__":
    main()
