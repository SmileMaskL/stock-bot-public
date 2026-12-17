"""Synthetic data only. No account or broker access."""
import base64
from contextlib import closing
from datetime import date
import io
import json
import sqlite3
from types import SimpleNamespace
import zipfile

from cryptography.fernet import Fernet, InvalidToken
import pytest

from contest_isolation import cursor, encoded, prepare, sha, verify_stage
from logger import SCHEMA, TradeRecorder, AccountMismatchError
from paper_comparison import paper_state, compare_orders
from settlement_review import FIELDS, KOREAN, csv_statement

ACCOUNT, SOURCE, CONFIG, PERIOD = "a"*16, "b"*40, "c"*64, "d"*64
DAY, CODE = "2025-06-11", "111111"
OLD, NEW = Fernet.generate_key(), Fernet.generate_key()
KEY = Fernet(OLD)
REQUEST=dict(mode="virtual",scope=ACCOUNT,start="2025-06-16",end="2025-07-16",
             opening_equity_krw=1_000_000,orders_enabled=False,approval_id=None)


def statement(korean=False):
    rows=[",".join(KOREAN if korean else FIELDS)]
    for side,odno,amount,tax in (("BUY","0001",20000,0),("SELL","0002",20200,40)):
        rows.append(f"{ACCOUNT},20250611,{odno},{CODE},{side},2,{amount},5,{tax},KRW,true")
    csv="\n".join(rows)
    if korean:
        return csv.replace("BUY","매수").replace("SELL","매도").replace("true","확정").encode("cp949")
    return csv.encode()


def snapshot(*,last="2025-06-13",alter="",amount=50,scope=ACCOUNT):
    runtime=dict(mode="virtual",source_commit=SOURCE,paper_validation_live_authorized=False,
                 active_segment="pm",github_run_id=12,github_run_attempt=1)
    day=last.replace("-","")
    meta={"account":scope,"contest_period_v1":PERIOD,"runtime_features_v1":json.dumps(runtime),
          "broker_costs:20250611":json.dumps(dict(trade_date="20250611",
          reported_daily_buy_amount_krw="20000",reported_daily_sell_amount_krw="20200",
          reported_daily_total_cost_krw=str(amount)))}
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA)
        for i,side,p,q,stamp,reason in ((1,"BUY",10000,[1,1],"09:06:05","ENTRY"),
                                        (2,"SELL",10100,[2],"15:15:01","EOD_CLOSE")):
            ts=DAY+"T"+stamp+"+09:00"
            no=f"{i:04}"
            db.execute("INSERT INTO orders(ts,trade_date,code,side,qty,price,order_type,reason,odno,"
                       "status,filled_qty,avg_fill_price) VALUES(?,'20250611',?,?,2,?,?,?,?,'FILLED',2,?)",
                       (ts,CODE,side,p,"LIMIT" if i==1 else "MARKET",reason,no,p))
            for n in q:
                db.execute("INSERT INTO executions(ts,trade_date,order_id,odno,code,side,qty,price)"
                           " VALUES(?,'20250611',?,?,?,?,?,?)",(ts,i,no,CODE,side,n,p))
            meta["order_context:v1:"+str(i)]=json.dumps(dict(schema=1,day="20250611",mode="virtual",
                scope=scope,config=CONFIG,period=PERIOD,source=SOURCE))
        db.executemany("INSERT INTO meta(key,value) VALUES(?,?)",meta.items())
        db.executemany("INSERT INTO daily_state(trade_date,report_done) VALUES(?,1)",[("20250611",),(day,)])
        db.execute("INSERT INTO balances(ts,trade_date,cash,total_equity,holdings_json)"
                   " VALUES(?,?,1000000,1000000,'[]')",(last+"T15:40:00+09:00",day))
        if alter:
            db.execute(alter)
        db.commit()
        ident=cursor(db,scope)
        stream=io.BytesIO()
        with zipfile.ZipFile(stream,"w",compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr("trades.db",db.serialize())
            z.writestr("reports/readiness-"+day+".json",encoded({"source_commit":SOURCE}))
    return KEY.encrypt(stream.getvalue()),ident


def report(*,raw=None,**options):
    return paper_state(snapshot(**options)[0],KEY,statement=raw,digest=sha(raw) if raw else None)


def model():
    return dict(intents=[
        dict(day=DAY,code=CODE,side="BUY",at="09:06:00",qty=2,filled=2,limit=10000,price=10000,reason="ENTRY"),
        dict(day=DAY,code=CODE,side="SELL",at="15:15:00",qty=2,filled=2,limit=None,price=10100,reason="EOD_CLOSE")],
        completed=[SimpleNamespace(day=DAY,code=CODE,net=140)])


def compare(state,m=None,**options):
    return compare_orders(state,m or model(),[DAY],**dict(
        dict(source=SOURCE,config_hash=CONFIG,period=PERIOD),**options))


@pytest.mark.parametrize("korean",[True,False])
def test_costs_once_per_order_even_with_split_fills(korean):
    data=report(raw=statement(korean))
    c=data["costs"]
    assert c["matched"]==c["daily_cross_checked"]==2
    assert not c["broker_rates_verified"] and not c["final_settlement_verified"]
    result=compare(data)
    assert result["counts"]=={"same_minute":2}
    trade=result["closed_comparisons"][0]
    assert trade["aligned"] and trade["verified_return_change_pp"] is None
    assert trade["imported"]["imported_net_krw"]==150
    assert trade["diagnostic_net_difference_krw"]==-10
    assert result["settled_pf"] is None
    assert trade["imported"]["double_commission_net_krw"]==140
    assert trade["imported"]["imported_return_pct"]==pytest.approx(15000/20005)
    assert not result["operational_equivalence"] and not result["live_approved"]


@pytest.mark.parametrize("case",["none","partial","mismatch","no_observation"])
def test_partial_or_inconsistent_costs_are_not_summed(case):
    raw=statement()
    if case=="none": raw=None
    if case=="partial": raw=raw.rsplit(b"\n",1)[0]
    data=report(raw=raw,amount=0 if case=="mismatch" else 50,
                alter="DELETE FROM meta WHERE key LIKE 'broker_costs:%'" if case=="no_observation" else "")
    assert not data["usable"] and not data["costs"]["daily_cross_checked"]
    assert compare(data)["closed_comparisons"][0]["imported"] is None


@pytest.mark.parametrize("old,new",[(b"0002",b"1"),(b"0002",b"0001"),(b"0002",b"0"),
    (b"0002",b"=1"),(b"true",b"false"),(b"KRW",b"USD"),(b",5,",b",-1,"),(b",5,",b",5.1,"),
    (b",0,KRW",b",1,KRW"),(b"BUY",b"sell"),(b"commission",b""),(ACCOUNT.encode(),b"b"*16)])
def test_bad_cost_file(old,new):
    raw=statement().replace(old,new)
    with pytest.raises(ValueError):
        csv_statement(raw,sha(raw),ACCOUNT)


def test_mismatched_amount_and_unpinned_statement():
    with pytest.raises(ValueError):
        report(raw=statement().replace(b"20200",b"20100"))
    with pytest.raises(ValueError):
        csv_statement(statement(),"f"*64,ACCOUNT)


@pytest.mark.parametrize("sql",["UPDATE executions SET price=9999 WHERE id=1",
    "UPDATE orders SET filled_qty=1 WHERE id=1","UPDATE executions SET order_id=5 WHERE id=1",
    "UPDATE executions SET side='SELL' WHERE id=1","UPDATE executions SET qty=-1 WHERE id=1",
    "UPDATE meta SET value='{}' WHERE key='order_context:v1:1'"])
def test_divergent_journal_blocked(sql):
    with pytest.raises((ValueError,KeyError)):
        report(alter=sql)


@pytest.mark.parametrize("change",[{"source":"0"*40},{"period":"0"*64},{"config_hash":"0"*64}])
def test_old_paper_orders_never_credited_to_new_candidate(change):
    r=compare(report(raw=statement()),**change)
    assert r["counts"]=={"unbound_or_other_version":2}
    assert not r["closed_comparisons"][0]["aligned"]
    assert r["closed_comparisons"][0]["imported"] is None


@pytest.mark.parametrize("change",["price","qty","filled","reason","limit","at","duplicate","missing","unresolved"])
def test_diff_coverage(change):
    data=report()
    m=model()
    if change=="duplicate": m["intents"].append(m["intents"][0])
    elif change=="missing": m["intents"].pop(0)
    elif change=="unresolved": data["orders"][0]["status"]="UNCERTAIN"
    elif change=="at": m["intents"][0]["at"]="09:07:00"
    else: m["intents"][0][change]=123
    r=compare(data,m)
    assert not r["closed_comparisons"][0]["aligned"]
    if change=="at":
        assert r["counts"]["model_only"]==r["counts"]["paper_only"]==1
    elif change=="duplicate": assert r["counts"]["ambiguous"]==1
    elif change=="unresolved": assert r["counts"]["unresolved"]==r["unresolved_orders"]==1
    elif change!="missing": assert r["orders"][0]["differences"]==[change]


def archive(last="2025-06-13",*,control=None,bad_cursor=False,**options):
    payload,ident=snapshot(last=last,**options)
    if bad_cursor: ident["last_execution_id"]+=1
    c=dict(schema=1,owner="github",enabled_until="2025-06-15",dirty=False,
        active_run=None,active_segment=None,last_audit_date=last,last_audit_ok=True,
        fill_alert_queue_ok=True,retention_ok=True,completed=[last+":am",last+":pm"],
        last_completed_session=dict(trade_date=last,segment="pm",run_id="12:1",source_commit=SOURCE,
                                    finished_at=last+"T15:50:00+09:00"), session_source_commit=SOURCE)
    c.update(control or {})
    parts={"ledger.enc":payload,"control.json":encoded(c),"cursor.json":encoded(ident)}
    return KEY.encrypt(encoded(dict(schema=1,contest_end="2025-06-15",
        files={k:base64.b64encode(v).decode() for k,v in parts.items()},
        sha256={k:sha(v) for k,v in parts.items()})))


@pytest.fixture(scope="module")
def prior():
    return archive("2025-06-12")


@pytest.mark.parametrize("scope",[ACCOUNT,"9"*16])
def test_isolated_contest_never_active_even_if_same_account(prior,scope,tmp_path):
    final=archive()
    sealed,res=prepare(prior,final,OLD,NEW,dict(REQUEST,scope=scope),date(2025,6,16))
    assert res["same_account"]==(scope==ACCOUNT) and not res["trading_authorized"]
    with pytest.raises(InvalidToken):
        KEY.decrypt(sealed)
    doc=json.loads(Fernet(NEW).decrypt(sealed))
    assert doc["cursor"]["last_execution_id"]==0 and doc["opening_return"] is None
    assert doc["previous_archive_sha256"]==sha(final)
    f=tmp_path/"empty.db"
    f.write_bytes(base64.b64decode(doc["database"]))
    recorder=TradeRecorder(f)
    try:
        with pytest.raises(AccountMismatchError):
            recorder.bind_account(scope)
    finally:
        recorder.close()
    doc["trading_authorized"]=True
    with pytest.raises(ValueError):
        verify_stage(Fernet(NEW).encrypt(encoded(doc)),Fernet(NEW),doc["period"])


@pytest.mark.parametrize("changes",[{"orders_enabled":True},{"mode":"real"},{"approval_id":"x"},
    {"start":"2025-06-15"},{"end":"2025-06-12"},{"opening_equity_krw":True},
    {"opening_equity_krw":0},{"scope":"raw"},{"account_number":"not-permitted"}])
def test_unsafe_new_period_rejected(prior,changes):
    with pytest.raises(ValueError):
        prepare(prior,archive(),OLD,NEW,dict(REQUEST,**changes),date(2025,6,16))


@pytest.mark.parametrize("control",[{"active_run":13},{"dirty":True},{"retention_ok":False},
    {"last_audit_ok":False},{"completed":["2025-06-13:pm"]},{"fill_alert_queue_ok":False},
    {"session_source_commit":"e"*40},{"active_segment":"pm"}])
def test_no_staging_from_unclean_close(prior,control):
    with pytest.raises(ValueError):
        prepare(prior,archive(control=control),OLD,NEW,REQUEST,date(2025,6,16))


@pytest.mark.parametrize("options",[{"bad_cursor":True},{"scope":"e"*16},{"last":"2025-06-12"},
    {"alter":"UPDATE executions SET reason='changed' WHERE id=1"},
    {"alter":"UPDATE orders SET reason='changed' WHERE id=1"},
    {"alter":"UPDATE balances SET holdings_json='[{}]'"},
    {"alter":"UPDATE orders SET status='UNCERTAIN' WHERE id=2"},
    {"alter":"UPDATE daily_state SET report_done=0"}])
def test_archive_drift_and_unsettled_records_block(prior,options):
    with pytest.raises(ValueError):
        prepare(prior,archive(**options),OLD,NEW,REQUEST,date(2025,6,16))


def test_existing_key_or_ongoing_contest_never_eligible(prior):
    with pytest.raises(ValueError):
        prepare(prior,archive(),OLD,OLD,REQUEST,date(2025,6,16))
    with pytest.raises(ValueError):
        prepare(prior,archive(),OLD,NEW,REQUEST,date(2025,6,15))


def test_no_future_execution_or_duplicate_candidate_credit():
    with pytest.raises(ValueError):
        report(alter="UPDATE executions SET ts='2025-06-11T08:00:00+09:00'")
    m=model()
    m["completed"]*=2
    with pytest.raises(ValueError):
        compare(report(),m)


def test_halted_day_is_visible_and_differs_from_missing_data():
    data=report()
    data["orders"]=[]
    data["days"]["20250611"]["kill_switch"]=1
    assert compare(data)["counts"]=={"model_only_halt_recorded":2}
    data["days"].clear()
    assert compare(data)["counts"]=={"paper_day_unconfirmed":2}


def test_baseline_cannot_be_second_copy_of_final():
    with pytest.raises(ValueError):
        prepare(archive(),archive(),OLD,NEW,REQUEST,date(2025,6,16))
