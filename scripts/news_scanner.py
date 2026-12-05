#!/usr/bin/env python3
"""Poll configured official RSS feeds and submit new items to the FISHA Worker.

This scanner never publishes to the public channel. It only creates a pending
review item; the owner must approve it in Telegram.
"""
from __future__ import annotations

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
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Iterable
from urllib.parse import urlparse


USER_AGENT = "FISHA-News-Monitor/1.0 (+https://github.com/ubajdullaevdovudbek-sketch/fisha-tiktok-bot)"
MAX_FEED_BYTES = 3_000_000
MAX_ITEMS_PER_FEED = 3
MAX_TEXT = 3500

# These are direct feeds hosted by the named official institution.
# A feed is considered official only when both its feed host and article host
# are in this explicit allowlist. Third-party aggregators are intentionally absent.
SOURCES = [
    {
        "name": "UzA — Национальное информационное агентство Узбекистана",
        "feed_url": "https://uza.uz/ru/rss",
        "language": "ru",
        "category": "uzbekistan",
        "is_official": True,
        "hosts": ["uza.uz", "www.uza.uz"],
    },
    {
        "name": "Kun.uz — русская лента",
        "feed_url": "https://kun.uz/ru/rss",
        "language": "ru",
        "category": "uzbekistan",
        "is_official": False,
        "hosts": ["kun.uz", "www.kun.uz"],
    },
    {
        "name": "UzNews — новости Узбекистана на русском",
        "feed_url": "https://uznews.uz/rss",
        "language": "ru",
        "category": "uzbekistan",
        "is_official": False,
        "hosts": ["uznews.uz", "www.uznews.uz"],
    },
    {
        "name": "Podrobno.uz — новости Узбекистана",
        "feed_url": "https://podrobno.uz/rss/",
        "language": "ru",
        "category": "uzbekistan",
        "is_official": False,
        "hosts": ["podrobno.uz", "www.podrobno.uz"],
    },
    {
        "name": "BBC News Русская служба",
        "feed_url": "https://feeds.bbci.co.uk/russian/rss.xml",
        "language": "ru",
        "category": "world",
        "is_official": False,
        "hosts": ["bbci.co.uk", "bbc.com", "www.bbc.com"],
    },
    {
        "name": "Deutsche Welle — новости на русском",
        "feed_url": "https://rss.dw.com/xml/rss-ru-all",
        "language": "ru",
        "category": "world",
        "is_official": False,
        "hosts": ["dw.com", "www.dw.com", "rss.dw.com"],
    },
    {
        "name": "Новости ООН — официальный аудиодайджест",
        "feed_url": "https://news.un.org/feed/subscribe/ru/audio-product/all/audio-rss.xml",
        "language": "ru",
        "category": "world",
        "is_official": True,
        "hosts": ["news.un.org"],
    },
    {
        "name": "КГ-Портал — новости аниме и манги",
        "feed_url": "https://kg-portal.ru/rss/news_anime.rss",
        "language": "ru",
        "category": "anime",
        "is_official": False,
        "hosts": ["kg-portal.ru", "www.kg-portal.ru"],
    },
]


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        value = data.strip()
        if value:
            self.parts.append(value)


def plain_text(value: str) -> str:
    parser = TextExtractor()
    try:
        parser.feed(value or "")
        text = " ".join(parser.parts)
    except Exception:
        text = re.sub(r"<[^>]+>", " ", value or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def child_text(node: ET.Element, names: set[str]) -> str:
    for child in list(node):
        if local_name(child.tag) in names and child.text:
            return child.text.strip()
    return ""


def entry_link(node: ET.Element) -> str:
    for child in list(node):
        if local_name(child.tag) == "link":
            href = child.attrib.get("href")
            if href:
                return href.strip()
            if child.text:
                return child.text.strip()
    return ""


def parse_date(value: str) -> str | None:
    if not value:
        return None
    try:
        return parsedate_to_datetime(value).isoformat()
    except Exception:
        try:
            return value[:64]
        except Exception:
            return None


def is_recent(value: str, max_age: timedelta = timedelta(days=2)) -> bool:
    if not value:
        return True
    try:
        parsed = parsedate_to_datetime(value)
    except Exception:
        try:
            parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except Exception:
            return True
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    age = datetime.now(timezone.utc) - parsed.astimezone(timezone.utc)
    return timedelta(minutes=-15) <= age <= max_age

def host_allowed(url: str, hosts: Iterable[str]) -> bool:
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        return parsed.scheme == "https" and any(
            host == allowed or host.endswith("." + allowed)
            for allowed in hosts
        )
    except Exception:
        return False


def fetch_bytes(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml"})
    with urllib.request.urlopen(request, timeout=20) as response:
        data = response.read(MAX_FEED_BYTES + 1)
    if len(data) > MAX_FEED_BYTES:
        raise ValueError("feed exceeds size limit")
    return data


def media_from_entry(node: ET.Element) -> tuple[str, str]:
    image_url = ''
    video_url = ''
    for child in node.iter():
        tag = local_name(child.tag)
        candidate = child.attrib.get('url') or child.attrib.get('href') or ''
        mime = (child.attrib.get('type') or '').lower()
        medium = (child.attrib.get('medium') or '').lower()
        if not candidate or urlparse(candidate).scheme != 'https':
            continue
        if mime.startswith('video/') or medium == 'video':
            video_url = video_url or candidate
        elif mime.startswith('image/') or medium == 'image' or tag == 'thumbnail':
            image_url = image_url or candidate
    if not image_url:
        description = child_text(node, {'description', 'summary', 'encoded', 'content'})
        match = re.search(r"<img\b[^>]*?src=['\"](https://[^'\"]+)['\"]", description, re.IGNORECASE)
        if match:
            image_url = html.unescape(match.group(1))
    return image_url[:2000], video_url[:2000]

def parse_feed(source: dict) -> list[dict]:
    if not host_allowed(source["feed_url"], source["hosts"]):
        raise ValueError("feed URL is outside its official host allowlist")
    root = ET.fromstring(fetch_bytes(source["feed_url"]))
    entries = [node for node in root.iter() if local_name(node.tag) in {"item", "entry"}]
    result = []
    for node in entries[:MAX_ITEMS_PER_FEED]:
        title = child_text(node, {"title"})
        link = entry_link(node)
        description = child_text(node, {"description", "summary", "encoded", "content"})
        published = child_text(node, {"pubdate", "published", "updated", "date"})
        category = child_text(node, {"category"}).strip().lower()
        if category in {"объявления", "эълонлар", "announcements"}:
            continue
        if not is_recent(published):
            continue
        if not title or not link or not host_allowed(link, source["hosts"]):
            continue
        image_url, video_url = media_from_entry(node)
        result.append({
            "source_name": source["name"],
            "source_url": link,
            "canonical_url": link,
            "source_language": source["language"],
            "category": source.get("category", "world"),
            "title": plain_text(title)[:400],
            "summary": plain_text(description)[:MAX_TEXT],
            "published_at": parse_date(published),
            "is_official": bool(source.get("is_official", False)),
            "media_url": video_url or image_url,
            "media_type": "video" if video_url else ("photo" if image_url else ""),
        })
    return result


def legal_screen(title: str, summary: str) -> tuple[str, list[str]]:
    """Conservative keyword warning only; not a legal determination."""
    text = (title + " " + summary).lower()
    reasons: list[str] = []
    patterns = [
        (r"\b(обвиняется|виновен|преступник|террорист|мошенник|коррупционер|ayblanmoqda|jinoyatchi|firibgar|korrupsioner|charged|convicted|criminal|terrorist|fraudster|corruption)\b", "Возможное обвинение конкретного лица: проверьте судебный/официальный статус и формулировку."),
        (r"\b(адрес проживания|номер паспорта|паспортные данные|личный номер|телефонный номер|pasport ma'lumotlari|shaxsiy ma'lumotlar|yashash manzili|home address|passport number|personal data)\b", "Возможные персональные данные: проверьте законность публикации и необходимость скрытия."),
        (r"\b(убить|убийство|взорвать|взрывное устройство|призываем к насилию|призыв к насилию|zo'ravonlikka chaqiriq|zo'ravonlikka undash|kill|murder|bomb|call for violence)\b", "Упоминание насилия или опасных действий: проверьте контекст, цитирование и правила Telegram."),
        (r"\b(экстремист|террористическ|запрещенн\w+ организац|ekstremizm|terrorizm|extremist|terrorism|banned organization)\b", "Чувствительная тема: проверьте точность, контекст и применимые ограничения законодательства."),
    ]
    for pattern, reason in patterns:
        if re.search(pattern, text, re.IGNORECASE):
            reasons.append(reason)
    if len(reasons) >= 2:
        return "critical", reasons
    if reasons:
        return "high", reasons
    if re.search(r"\b(политик|религи|военн|конфликт|санкци|суд|протест|siyosiy|diniy|harbiy|mojaro|namoyish)\w*\b", text):
        return "medium", ["Чувствительная общественная тема: проверьте формулировки и контекст перед публикацией."]
    return "low", []


def submit_item(worker_url: str, secret: str, item: dict) -> dict:
    title = item["title"]
    summary = item["summary"]
    language = item["source_language"]
    risk, reasons = legal_screen(title, summary)
    payload = {
        **item,
        "title_original": title,
        "body_original": summary,
        "title_ru": title if language == "ru" else "",
        "body_ru": summary if language == "ru" else "",
        "title_uz": "",
        "body_uz": "",
        "legal_risk": risk,
        "legal_reasons": reasons,
    }
    url = worker_url.rstrip("/") + "/api/news/submit"
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + secret,
            "User-Agent": USER_AGENT,
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=25) as response:
        return json.loads(response.read().decode("utf-8"))


def main() -> int:
    worker_url = os.environ.get("WORKER_API_URL", "").strip()
    secret = os.environ.get("WORKER_API_SECRET", "").strip()
    if not worker_url or not secret:
        print("WORKER_API_URL and WORKER_API_SECRET are required", file=sys.stderr)
        return 2

    submitted = 0
    failures = 0
    for source in SOURCES:
        try:
            items = parse_feed(source)
            print(f"{source['name']}: fetched {len(items)} items")
            for item in items:
                try:
                    result = submit_item(worker_url, secret, item)
                    if result.get("created"):
                        submitted += 1
                except urllib.error.HTTPError as exc:
                    failures += 1
                    print(f"submit failed ({exc.code}): {exc.read(500).decode('utf-8', 'replace')}", file=sys.stderr)
                except Exception as exc:
                    failures += 1
                    print(f"submit failed: {exc}", file=sys.stderr)
                time.sleep(0.15)
        except Exception as exc:
            failures += 1
            print(f"feed failed {source['feed_url']}: {exc}", file=sys.stderr)

    print(json.dumps({"submitted": submitted, "failures": failures}))
    return 1 if failures and not submitted else 0


if __name__ == "__main__":
    raise SystemExit(main())
