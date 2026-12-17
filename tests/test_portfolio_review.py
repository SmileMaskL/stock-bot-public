import gzip
import json

from cryptography.fernet import Fernet, InvalidToken
import pytest

import portfolio_review as review

DAY = "2026-12-11"
SYM = "111111"


def row(i):
    return {"stck_cntg_hour":f"{9+i//60:02d}{i%60:02d}00","stck_bsop_date":"20261211",
            "stck_oprc":"10000","stck_hgpr":"10100","stck_lwpr":"9900","stck_prpr":"10000","cntg_vol":"32"}


def payload():
    return {"mode":"minute","schema":1,"environment":"virtual","exchange":"KRX","date":DAY,
            "universe":[SYM],"observations":[{"symbol":SYM,"reached_session_start":True,
                                                "rows":[row(i) for i in range(391)]}]}


def encode(key,data):
    return key.encrypt(gzip.compress(json.dumps(data).encode()))


def test_decode_archive_no_broker():
    key = Fernet(Fernet.generate_key())
    raw = encode(key,payload())
    assert len(review.decode(raw,key,DAY,[SYM])[SYM]) == 391
    with pytest.raises(InvalidToken):
        review.decode(raw,Fernet(Fernet.generate_key()),DAY,[SYM])


@pytest.mark.parametrize("case",["wrong_day","duplicate","wrong_code","another_venue","other_mode",
                                  "wrong_schema","missing","interrupted","negative","fraction","invalid_candle"])
def test_archive_rejects_bad_evidence(case):
    key = Fernet(Fernet.generate_key())
    obj = payload()
    obs = obj["observations"][0]
    if case=="wrong_day":obs["rows"][0]["stck_bsop_date"]="20261210"
    if case=="duplicate":obs["rows"][1]=row(0)
    if case=="wrong_code":obs["symbol"]="222222"
    if case=="another_venue":obj["exchange"]="NXT"
    if case=="other_mode":obj["environment"]="real"
    if case=="wrong_schema":obj["schema"]=True
    if case=="missing":obs["rows"].pop()
    if case=="interrupted":obs["interrupted"]=True
    if case=="negative":obs["rows"][10]["cntg_vol"]=-1
    if case=="fraction":obs["rows"][10]["cntg_vol"]=.1
    if case=="invalid_candle":obs["rows"][10]["stck_hgpr"]="99"
    with pytest.raises(ValueError):
        review.decode(encode(key,obj),key,DAY,[SYM])


def test_no_duplicate_json_fields():
    with pytest.raises(ValueError):
        review.load(b'{"v":1,"v":2}')


def test_no_research_in_live_package(tmp_path):
    from build_runtime_candidate import build
    files = build(tmp_path/"candidate.zip")["files"]
    assert "order_service.py" in files
    assert not {"backtest.py","portfolio_replay.py","portfolio_review.py","paper_validation.py"}.intersection(files)
