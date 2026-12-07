from types import SimpleNamespace
import pytest
import us_auto


@pytest.mark.parametrize('funds,expected', [(0, 2), (2000, 0)])
def test_readiness_separates_connection_from_buying_power(monkeypatch, capsys, funds, expected):
    class API:
        def holdings(self, exchanges):
            return {}
        def history(self, start, end):
            return []
        def quote(self, symbol, exchange):
            return {'price': 100}
        def buying_power(self, symbol, exchange, price):
            return funds, int(funds / price)
    monkeypatch.setattr(us_auto, 'load_config', lambda _: SimpleNamespace(mode='virtual'))
    monkeypatch.setattr(us_auto, 'load_secrets', lambda _: None)
    monkeypatch.setattr(us_auto, 'build_client', lambda *_: None)
    monkeypatch.setattr(us_auto, 'USPaperAPI', lambda _: API())
    monkeypatch.setattr(us_auto, 'settings', lambda _: {'watchlist': [{'symbol':'AAPL','exchange':'NASD'}]})
    monkeypatch.setattr(us_auto, 'SessionCalendar', lambda _: SimpleNamespace(bounds=lambda _: None))
    assert us_auto.main(['--check']) == expected
    output = capsys.readouterr().out
    assert ('NOT READY:' in output) == (funds == 0)
