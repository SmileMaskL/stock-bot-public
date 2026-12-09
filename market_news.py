"""Free official RSS context. News is data, never executable trading code.

Only a dated Fed/ECB policy decision can pause NEW entries for 60 minutes.
Existing exits and order reconciliation never depend on this service.
"""
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import hashlib
import re
from pathlib import Path
import threading
from urllib.parse import urlparse
import xml.etree.ElementTree as ET
import requests

SOURCES = {
    'fed': ('https://www.federalreserve.gov/feeds/press_all.xml', 'www.federalreserve.gov'),
    'ecb': ('https://www.ecb.europa.eu/rss/press.html', 'www.ecb.europa.eu'),
    'bok': ('https://www.bok.or.kr/portal/bbs/P0000559/news.rss?menuNo=200690', 'www.bok.or.kr'),
}
POLICY_TITLES = {
    'fed': {'federal reserve issues fomc statement'},
    'ecb': {'monetary policy decisions'},
}
LIMIT = 2_000_000


def policy_title(source, title):
    if source == 'bok':
        return re.fullmatch(r'통화정책방향\(\d{4}\.\d{1,2}\.\d{1,2}\)', title) is not None
    return title.casefold() in POLICY_TITLES.get(source, set())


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
                       'policy_decision': policy_title(source, title)})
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


def entry_pause(snapshot, now, *, require_fresh=False):
    """Missing/stale sources are UNKNOWN, not positive news or a sell signal."""
    fetched = snapshot.get('fetched_at')
    if not fetched:
        return '뉴스 자료 미확인 → 신규 매수 보류' if require_fresh else ''
    try:
        age = now - datetime.fromisoformat(fetched)
    except (ValueError, TypeError):
        return '뉴스 수집 시각 미확인 → 신규 매수 보류' if require_fresh else ''
    if not timedelta(0) <= age <= timedelta(minutes=30):
        return '뉴스 자료 지연 → 신규 매수 보류' if require_fresh else ''
    if require_fresh and any(snapshot.get('sources', {}).get(s) != 'ok' for s in SOURCES):
        return '공식 뉴스 수집 일부 미확인 → 신규 매수 보류'
    for row in snapshot.get('items', []):
        if row.get('source') not in SOURCES or not row.get('policy_decision'):
            continue
        if not policy_title(row['source'], row['title']):
            continue
        age = now - datetime.fromisoformat(row['published_at'])
        if timedelta(0) <= age < timedelta(minutes=60):
            return '공식 통화정책 발표 후 60분 신규 진입 대기'
    return ''


class MarketNews:
    def __init__(self, report_dir, clock=None, *, require_fresh=False):
        self.folder = Path(report_dir)
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.snapshot = {}
        self.require_fresh = require_fresh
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
        snapshot = {'schema': 1, 'policy_version': 'official-news-quality-v2',
                    'fetched_at': now.isoformat(), 'sources': status,
                    'items': items, 'scope': 'Fed/ECB/BOK official releases; domestic DART handled separately'}
        snapshot['snapshot_id'] = hashlib.sha256(json.dumps(snapshot,sort_keys=True).encode()).hexdigest()[:16]
        self.folder.mkdir(parents=True, exist_ok=True)
        # Keep the observations referenced by order reasons, not only the latest
        # overwritten feed. Bounded per day and subject to dated-news retention.
        history_path = self.folder / ('news-evidence-' + now.strftime('%Y%m%d') + '.json')
        history = json.loads(history_path.read_text(encoding='utf-8')) if history_path.exists() else []
        history = [row for row in history if row.get('snapshot_id') != snapshot['snapshot_id']]
        history.append(snapshot)
        history_tmp = history_path.with_suffix('.tmp')
        history_tmp.write_text(json.dumps(history[-128:], ensure_ascii=False), encoding='utf-8')
        history_tmp.replace(history_path)
        # Archive evidence before updating the latest report. The trading
        # thread must not use a candidate whose evidence could not be saved.
        target = self.folder / ('news-' + now.strftime('%Y%m%d') + '.json')
        temp = target.with_suffix('.tmp')
        temp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding='utf-8')
        temp.replace(target)
        self.snapshot = snapshot
        return snapshot

    def pause_reason(self, now):
        return entry_pause(self.snapshot, now, require_fresh=self.require_fresh)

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
