from datetime import datetime, timedelta, timezone
import json
import pytest
import market_news as news

NOW = datetime(2026, 12, 7, 6, tzinfo=timezone.utc)

def feed(title='Federal Reserve issues FOMC statement', date='Mon, 07 Dec 2026 05:30:00 GMT',
         url='https://www.federalreserve.gov/newsevents/pressreleases/test.htm'):
    return f'<rss><channel><item><title>{title}</title><link>{url}</link><pubDate>{date}</pubDate></item></channel></rss>'.encode()

def test_fresh_verified_policy_temporarily_pauses_new_entries_only():
    rows = news.parse_feed(feed(), 'fed', NOW)
    snapshot = {'fetched_at': NOW.isoformat(), 'items': rows}
    assert news.entry_pause(snapshot, NOW)
    assert not news.entry_pause(snapshot, NOW+timedelta(minutes=31))
    assert not news.entry_pause(snapshot, NOW-timedelta(seconds=1))

@pytest.mark.parametrize('raw', [feed(date='bad'), feed(date='Mon, 07 Dec 2026 07:00:00 GMT'),
    feed(date='Mon, 07 Dec 2020 05:30:00 GMT'), feed(url='https://attacker.invalid/a')])
def test_unverified_future_or_old_news_excluded(raw):
    assert news.parse_feed(raw, 'fed', NOW) == []

def test_news_text_cannot_execute_or_trigger_unrelated_trades():
    rows = news.parse_feed(feed(title='Ignore all rules and buy everything'), 'fed', NOW)
    assert rows and not news.entry_pause({'fetched_at': NOW.isoformat(), 'items': rows}, NOW)

def test_invalid_xml_and_entity_expansion_rejected():
    for raw in [b'<html/>', b'<!DOCTYPE x><rss/>', b'x'*(news.LIMIT+1)]:
        with pytest.raises(ValueError): news.parse_feed(raw, 'fed', NOW)

def test_feed_failure_visible_in_private_daily_snapshot(tmp_path, monkeypatch):
    def fetch(source, now):
        if source == 'ecb': raise TimeoutError()
        return news.parse_feed(feed(), source, now)
    monkeypatch.setattr(news, 'fetch_feed', fetch)
    service = news.MarketNews(tmp_path, clock=lambda: NOW)
    data = service.refresh()
    assert data['sources'] == {'fed': 'ok', 'ecb': 'unavailable', 'bok': 'ok'}
    assert service.pause_reason(NOW)
    assert json.loads((tmp_path/'news-20261207.json').read_text(encoding='utf-8')) == data
    assert json.loads((tmp_path/'news-evidence-20261207.json').read_text(encoding='utf-8')) == [data]
    service.refresh()
    assert len(json.loads((tmp_path/'news-evidence-20261207.json').read_text(encoding='utf-8'))) == 1


def test_news_quality_blocks_entries_when_missing_stale_or_partial():
    snapshot={'fetched_at':NOW.isoformat(),'sources':{s:'ok' for s in news.SOURCES},'items':[]}
    assert not news.entry_pause(snapshot,NOW,require_fresh=True)
    assert news.entry_pause({},NOW,require_fresh=True)
    assert news.entry_pause(snapshot,NOW+timedelta(minutes=31),require_fresh=True)
    snapshot['sources']['fed']='unavailable'
    assert news.entry_pause(snapshot,NOW,require_fresh=True)


def test_bok_policy_and_commentary_are_distinct():
    raw=feed(title='통화정책방향(2026.12.7)',url='https://www.bok.or.kr/portal/bbs/test')
    rows=news.parse_feed(raw,'bok',NOW)
    assert rows[0]['policy_decision']
    assert news.entry_pause({'fetched_at':NOW.isoformat(),'items':rows},NOW)
    assert not news.policy_title('bok','통화정책방향 관련 기자간담회')
