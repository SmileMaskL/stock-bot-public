"""Free official RSS context. News is data, never executable trading code.

Only a dated Fed/ECB policy decision can pause NEW entries for 60 minutes.
Existing exits and order reconciliation never depend on this service.
"""
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
import threading
from urllib.parse import urlparse
import xml.etree.ElementTree as ET
import requests

SOURCES = {
    'fed': ('https://www.federalreserve.gov/feeds/press_all.xml', 'www.federalreserve.gov'),
    'ecb': ('https://www.ecb.europa.eu/rss/press.html', 'www.ecb.europa.eu'),
}
POLICY_TITLES = {
    'fed': {'federal reserve issues fomc statement'},
    'ecb': {'monetary policy decisions'},
}
LIMIT = 2_000_000


def parse_feed(raw, source, now):
    if len(raw) > LIMIT or b'<!DOCTYPE' in raw.upper() or b'<!ENTITY' in raw.upper():
        raise ValueError('Invalid feed structure')
    root = ET.fromstring(raw)
    if root.tag != 'rss' or root.find('channel') is None:
        raise ValueError('Expected RSS feed')
    result, seen = [], set()
    for item in root.findall('./channel/item')[:200]:
        title = ' '.join((item.findtext('title') or '').split())[:400]
        link = (item.findtext('link') or '').strip()
        parsed = urlparse(link)
        if not title or parsed.scheme != 'https' or parsed.hostname != SOURCES[source][1]:
            continue
        try:
            published = parsedate_to_datetime(item.findtext('pubDate') or '')
            if published.tzinfo is None:
                continue
            published = published.astimezone(timezone.utc)
        except (ValueError, TypeError, OverflowError):
            continue
        if not now-timedelta(days=7) <= published <= now or link in seen:
            continue
        seen.add(link)
        result.append({'source': source, 'title': title, 'url': link,
                       'published_at': published.isoformat(),
                       'policy_decision': title.casefold() in POLICY_TITLES[source]})
    return result


def fetch_feed(source, now):
    with requests.get(SOURCES[source][0], timeout=(4, 8), stream=True,
                      allow_redirects=False, headers={'User-Agent': 'PersonalPaperResearch/1.0'}) as r:
        r.raise_for_status()
        if r.status_code != 200:
            raise ValueError('Unexpected feed response')
        chunks, size = [], 0
        for chunk in r.iter_content(16384):
            size += len(chunk)
            if size > LIMIT:
                raise ValueError('Oversized feed')
            chunks.append(chunk)
    return parse_feed(b''.join(chunks), source, now)


def entry_pause(snapshot, now):
    """Missing/stale sources are UNKNOWN, not positive news or a sell signal."""
    fetched = snapshot.get('fetched_at')
    if not fetched:
        return ''
    age = now - datetime.fromisoformat(fetched)
    if not timedelta(0) <= age <= timedelta(minutes=30):
        return ''
    for row in snapshot.get('items', []):
        if row.get('source') not in SOURCES or not row.get('policy_decision'):
            continue
        if row['title'].casefold() not in POLICY_TITLES[row['source']]:
            continue
        age = now - datetime.fromisoformat(row['published_at'])
        if timedelta(0) <= age < timedelta(minutes=60):
            return '공식 통화정책 발표 후 60분 신규 진입 대기'
    return ''


class MarketNews:
    def __init__(self, report_dir, clock=None):
        self.folder = Path(report_dir)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.snapshot = {}
        self._stop = threading.Event()
        self._thread = None

    def refresh(self):
        now = self.clock()
        items, status = [], {}
        for source in SOURCES:
            try:
                items.extend(fetch_feed(source, now))
                status[source] = 'ok'
            except Exception:
                status[source] = 'unavailable'
        snapshot = {'schema': 1, 'policy_version': 'official-decision-cooldown-v1',
                    'fetched_at': now.isoformat(), 'sources': status,
                    'items': items, 'scope': 'Fed/ECB official releases; domestic DART handled separately'}
        self.snapshot = snapshot
        self.folder.mkdir(parents=True, exist_ok=True)
        target = self.folder / ('news-' + now.strftime('%Y%m%d') + '.json')
        temp = target.with_suffix('.tmp')
        temp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding='utf-8')
        temp.replace(target)
        return snapshot

    def pause_reason(self, now):
        return entry_pause(self.snapshot, now)

    def _run(self):
        while not self._stop.is_set():
            try:
                self.refresh()
            except Exception:
                self.snapshot = {}  # no stale policy decision after a failed refresh
            self._stop.wait(900)

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True, name='official-news')
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1)
