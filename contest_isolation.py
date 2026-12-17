"""Offline post-contest staging. No network, trading, token generation or state activation."""
import argparse
import base64
from contextlib import closing as close_db
from datetime import date,datetime,time
import hashlib
import io
import json
from pathlib import Path
import re
import sqlite3
import zipfile
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet
import exchange_calendars as xc
from logger import SCHEMA
from paper_comparison import check,decode,paper_state


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encoded(value):
    return json.dumps(value,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode()


def cursor(db,scope):
    h=hashlib.sha256(encoded(["paper-fill-prefix-v1",scope])+b"\n")
    maximum=0
    for row in db.execute("SELECT id,ts,trade_date,code,side,qty,price FROM executions ORDER BY id"):
        maximum=row[0]
        h.update(encoded(list(row))+b"\n")
    return dict(account=scope,last_execution_id=maximum,
                ledger_integrity=dict(version=1,through_execution_id=maximum,sha256=h.hexdigest()))


def checked_archive(raw,key):
    check(0 < len(raw) <= 192*1024**2)
    doc=decode(key.decrypt(raw))
    check(type(doc["schema"]) is int and doc["schema"]==1 and
          set(doc["files"])=={"ledger.enc","control.json","cursor.json"})
    end=date.fromisoformat(doc["contest_end"])
    parts={k:base64.b64decode(v,validate=True) for k,v in doc["files"].items()}
    check(doc["sha256"]=={k:sha(v) for k,v in parts.items()})
    control=decode(parts["control.json"])
    check(type(control["schema"]) is int and control["schema"]==1
          and control["owner"]=="github" and control["enabled_until"]==end.isoformat())
    ledger=parts["ledger.enc"]
    state=paper_state(ledger,key)
    last=xc.get_calendar("XKRX").date_to_session(end,direction="previous").date()
    with zipfile.ZipFile(io.BytesIO(key.decrypt(ledger))) as z:
        src=z.read("trades.db")
        audit="reports/readiness-"+last.strftime("%Y%m%d")+".json"
        report=decode(z.read(audit)) if audit in z.namelist() and z.getinfo(audit).file_size<4_000_000 else {}
    with close_db(sqlite3.connect(":memory:")) as db:
        db.deserialize(src[:18]+b"\1\1"+src[20:])
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        def meta(name):
            return db.execute("SELECT value FROM meta WHERE key=?",(name,)).fetchone()[0]
        scope=meta("account")
        runtime=decode(meta("runtime_features_v1"))
        check(runtime["paper_validation_live_authorized"] is False)
        check(json.dumps(decode(parts["cursor.json"]),sort_keys=True)==json.dumps(cursor(db,scope),sort_keys=True))
        history=[sha(encoded(list(row))) for row in db.execute("SELECT * FROM executions ORDER BY id")]
        orders=[sha(encoded(list(row))) for row in db.execute("SELECT * FROM orders ORDER BY id")]
        check(history and not db.execute("SELECT 1 FROM positions LIMIT 1").fetchone()
              and not db.execute("SELECT 1 FROM orders WHERE status IS NULL OR status NOT IN "
                                 "('FILLED','CANCELLED','CANCELED','REJECTED') LIMIT 1").fetchone())
        day,stamp,held=db.execute("SELECT trade_date,ts,holdings_json FROM balances ORDER BY id DESC LIMIT 1").fetchone()
        check(decode(held)==[])
    return dict(scope=scope,history=history,orders=orders,control=control,runtime=runtime,report=report,
                day=day,stamp=stamp,last=last,end=end,days=state["days"])


def verify_close(baseline,closing,key):
    check(sha(baseline)!=sha(closing))
    prior=checked_archive(baseline,key)
    final=checked_archive(closing,key)
    check(prior["scope"]==final["scope"] and prior["end"]==final["end"]
          and prior["day"]<final["last"].strftime("%Y%m%d")
          and prior["runtime"]["source_commit"]==final["runtime"]["source_commit"])
    for k in ("history","orders"):
        check(final[k][:len(prior[k])]==prior[k])
    c,r=final["control"],final["runtime"]
    last=c["last_completed_session"]
    day=final["last"].isoformat()
    def after(iso):
        stamp=datetime.fromisoformat(iso)
        check(stamp.tzinfo is not None)
        t=stamp.astimezone(ZoneInfo("Asia/Seoul"))
        return t.date().isoformat()==day and t.time()>=time(15,30)
    check(c["active_run"] is None and c["active_segment"] is None and c["dirty"] is False
          and c["last_audit_date"]==day and c["last_audit_ok"] is True
          and c["fill_alert_queue_ok"] is True and c["retention_ok"] is True
          and all(c["completed"].count(day+":"+part)==1 for part in ("am","pm"))
          and last["trade_date"]==day and last["segment"]==r["active_segment"]=="pm"
          and last["run_id"]==f"{r['github_run_id']}:{r['github_run_attempt']}"
          and re.fullmatch("[a-f0-9]{40}",r["source_commit"])
          and r["source_commit"]==last["source_commit"]==c["session_source_commit"]==final["report"]["source_commit"]
          and final["day"]==day.replace("-","") and final["days"][final["day"]]["report_done"]==1
          and after(last["finished_at"]) and after(final["stamp"])
          and datetime.fromisoformat(final["stamp"])<=datetime.fromisoformat(last["finished_at"]))
    return final["scope"],final["end"]


def prepare(baseline,closing,old_key,new_key,request,today):
    """Produce only an encrypted, inert research package in a new period namespace."""
    check(old_key.strip()!=new_key.strip() and base64.urlsafe_b64decode(old_key)!=base64.urlsafe_b64decode(new_key))
    prior,end=verify_close(baseline,closing,Fernet(old_key))
    check(set(request)=={"mode","scope","start","end","opening_equity_krw","orders_enabled","approval_id"})
    start,until=date.fromisoformat(request["start"]),date.fromisoformat(request["end"])
    scope=request["scope"]
    check(request["mode"]=="virtual" and re.fullmatch("[0-9a-f]{16}",scope)
          and type(request["opening_equity_krw"]) is int and request["opening_equity_krw"]>0
          and request["orders_enabled"] is False and request["approval_id"] is None
          and end<today and end<start<=until and today<=until
          and start.isoformat()==request["start"] and until.isoformat()==request["end"])
    period=sha(encoded(["contest-v1",scope,start.isoformat(),until.isoformat(),sha(closing)]))
    with close_db(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA)
        db.executemany("INSERT INTO meta(key,value) VALUES(?,?)",
                       [("account",scope),("contest_period_v1",period),("contest_stage_v1","blocked")])
        db.commit()
        manifest=dict(schema=1,period=period,previous_archive_sha256=sha(closing),request=request,
                      cursor=cursor(db,scope),database=base64.b64encode(db.serialize()).decode(),
                      trading_authorized=False,broker_verified=False,opening_return=None)
    key=Fernet(new_key)
    sealed=key.encrypt(encoded(manifest))
    verify_stage(sealed,key,period)
    return sealed,dict(same_account=prior==scope,empty_stage_verified=True,
                       prior_returns_included=False,trading_authorized=False,broker_verified=False)


def verify_stage(sealed,key,period):
    doc=decode(key.decrypt(sealed))
    check(doc["period"]==period and doc["trading_authorized"] is False and doc["broker_verified"] is False
          and doc["opening_return"] is None and doc["request"]["orders_enabled"] is False
          and doc["request"]["approval_id"] is None and doc["request"]["mode"]=="virtual")
    scope=doc["request"]["scope"]
    check(period==sha(encoded(["contest-v1",scope,doc["request"]["start"],doc["request"]["end"],
                                doc["previous_archive_sha256"]])))
    with close_db(sqlite3.connect(":memory:")) as db:
        db.deserialize(base64.b64decode(doc["database"],validate=True))
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        check(db.execute("PRAGMA integrity_check").fetchall()==[("ok",)])
        check(dict(db.execute("SELECT key,value FROM meta"))==
              {"account":scope,"contest_period_v1":period,"contest_stage_v1":"blocked"})
        check(doc["cursor"]==cursor(db,scope) and doc["cursor"]["last_execution_id"]==0)
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        check(tables-{"sqlite_sequence"}==set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)",SCHEMA)))
        for table in tables-{"meta"}:
            check(not db.execute("SELECT 1 FROM "+table+" LIMIT 1").fetchone())


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("baseline","closing","old-key","new-key","request","output"):
        p.add_argument("--"+name,required=True,type=Path)
    a=p.parse_args()
    try:
        path=a.output
        check(path.suffix==".enc" and not path.is_symlink()
              and not any((d/".git").exists() for d in path.resolve().parents))
        data,result=prepare(a.baseline.read_bytes(),a.closing.read_bytes(),a.old_key.read_bytes().strip(),
                            a.new_key.read_bytes().strip(),decode(a.request.read_bytes()),
                            datetime.now(ZoneInfo("Asia/Seoul")).date())
        with path.open("xb") as out:
            out.write(data)
        check(path.read_bytes()==data)
        print(json.dumps(result))
    except Exception:
        p.exit(2,"Staging withheld. No account activation. Check isolated inputs.")


if __name__=="__main__":
    main()
