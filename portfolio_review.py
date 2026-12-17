"""Local, read-only portfolio study from the private archive. No broker or GitHub calls."""
import argparse
import csv
import gzip
import hashlib
import io
import json
from dataclasses import dataclass, replace
from datetime import date, time, timedelta
from pathlib import Path
import re

import exchange_calendars as xc
from cryptography.fernet import Fernet

import portfolio_replay as study
from config import load_domestic_runtime
from strategy import StrategyParams


@dataclass(frozen=True)
class Candle:
    t: time
    open: float
    high: float
    low: float
    close: float
    volume: float


def require(condition):
    if not condition:
        raise ValueError("incomplete or conflicting archive")


def unique(pairs):
    result = {}
    for key,value in pairs:
        require(key not in result)
        result[key] = value
    return result


def load(raw):
    return json.loads(raw,object_pairs_hook=unique)


def prices(obs, day):
    require(obs.get("reached_session_start") is True and obs.get("interrupted",False) is False)
    result = []
    for row in obs["rows"]:
        stamp = row["stck_cntg_hour"]
        require(re.fullmatch(r"[0-9]{4}00",stamp) and row["stck_bsop_date"] == day.replace("-",""))
        values = [float(str(row[k])) for k in ("stck_oprc","stck_hgpr","stck_lwpr","stck_prpr","cntg_vol")]
        require(all(v.is_integer() and v > 0 for v in values[:4]) and values[4].is_integer() and values[4] >= 0)
        o,h,l,c,_ = values
        require(l <= min(o,c) <= max(o,c) <= h)
        result.append(Candle(time(int(stamp[:2]),int(stamp[2:4])), *values))
    result.sort(key=lambda b:b.t)
    # Consume only through the forced exit. Retain and validate any later observations.
    # Never use this partial session as a daily OHLC source.
    last = StrategyParams().force_exit_time
    required = (last.hour-9)*60+last.minute+1
    require(required <= len(result) <= 391 and len({b.t for b in result}) == len(result))
    require(result[-1].t <= time(15,30)
            and all(b.t == time(9+i//60,i%60) for i,b in enumerate(result[:required])))
    return result


def decode(raw, key, day, symbols):
    require(len(raw) <= 1500000)
    with gzip.GzipFile(fileobj=io.BytesIO(key.decrypt(raw))) as zipped:
        payload = zipped.read(20_000_001)
    require(len(payload) <= 20_000_000)
    data = load(payload)
    require(data["mode"] == "minute" and type(data["schema"]) is int and data["schema"] == 1
            and data["environment"] == "virtual" and data["exchange"] == "KRX" and data["date"] == day
            and sorted(data["universe"]) == sorted(symbols))
    observations = {}
    for obs in data["observations"]:
        code = obs["symbol"]
        require(code in symbols and code not in observations)
        observations[code] = prices(obs,day)
    return observations


def past_bars(source, day, calendar, params):
    end = date.fromisoformat(day)
    start = end - timedelta(days=int(max(params.min_history,60)*1.6)+30)
    expected = [v.strftime("%Y%m%d") for v in calendar.sessions_in_range(start, end)]
    require(expected and expected[-1] == end.strftime("%Y%m%d"))
    with source.open(encoding="utf-8-sig",newline="") as handle:
        reader = csv.DictReader(handle)
        require(reader.fieldnames == ["date","open","high","low","close","volume"])
        history = [dict(date=row["date"],**{k:float(row[k]) for k in reader.fieldnames[1:]})
                   for row in reader if expected[0] <= row["date"] < expected[-1]]
    require([row["date"] for row in history] == expected[:-1])
    return history


def read_members(directory, days):
    """Optional offline constituent files. Integrity and chronology, never issuer authentication."""
    index = load((directory/"manifest.json").read_bytes())
    require(set(index) == set(days))
    members = {}
    for day in days:
        meta = index[day]
        require(date.fromisoformat(day).isoformat() == day and meta["index"] == "KOSPI200"
                and meta["effective"] == day and meta["source"] == "https://data.krx.co.kr/"
                and date.fromisoformat(meta["known_on"]) < date.fromisoformat(day))
        source = directory/(day+".csv")
        require(not source.is_symlink() and source.stat().st_size <= 2_000_000)
        raw = source.read_bytes()
        require(hashlib.sha256(raw).hexdigest() == meta["sha256"])
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp949")
        rows = csv.reader(io.StringIO(text),strict=True)
        header = next(rows)
        require(len(set(header)) == len(header) and "종목코드" in header)
        column = header.index("종목코드")
        codes = []
        for row in rows:
            require(len(row) == len(header) and re.fullmatch("[0-9]{6}",row[column]))
            codes.append(row[column])
        require(len(codes) == len(set(codes)) == 200)
        members[day] = study.MemberList(day,meta["known_on"],tuple(sorted(codes)),meta["sha256"])
    return members


def read_sessions(root, bundles, key, symbols, params, membership=None):
    """Never execute downloaded code. Bind local ciphertext to the archive's SHA-256 list."""
    archive = load((root/"archive.json").read_bytes())
    summary = load((root/"summary.json").read_bytes())
    calendar = xc.get_calendar("XKRX")
    symbols = sorted(symbols)
    require(symbols and len(set(symbols)) == len(symbols)
            and all(re.fullmatch(r"[0-9]{6}",s) for s in symbols))
    require(archive["end"] == summary["through"].replace("-",""))
    days = sorted(summary["days"])
    require(days and days[-1] == summary["through"])
    require(days == [v.strftime("%Y-%m-%d") for v in calendar.sessions_in_range(days[0],days[-1])])
    require(all(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}/minute-[0-9]+-[0-9]+\.json\.gz\.enc",n)
                and n[:10] in days for n in archive["bundles"]))
    inputs = {f.relative_to(bundles).as_posix() for f in bundles.glob("*/minute-*.json.gz.enc")
              if days[0] <= f.parent.name <= days[-1]}
    require(inputs == set(archive["bundles"]))
    sessions,excluded = {},[]
    for day in days:
        if membership is not None:
            symbols = list(membership[day].symbols)
        info = summary["days"][day]
        subset = {name:h for name,h in archive["bundles"].items() if name[:10] == day}
        for name,digest in subset.items():
            source = bundles/name
            require(not source.is_symlink() and source.stat().st_size <= 1500000
                    and hashlib.sha256(source.read_bytes()).hexdigest() == digest)
        if info["status"] != "완전" or info["complete"] != len(symbols) or info["missing_minutes"]:
            excluded.append(day)
            continue
        require(subset and archive["complete"][day] == {"inputs":subset,"result":info})
        combined = {}
        for name,digest in subset.items():
            raw = (bundles/name).read_bytes()
            require(hashlib.sha256(raw).hexdigest() == digest)
            for code,rows in decode(raw,key,day,symbols).items():
                require(code not in combined or combined[code] == rows)
                combined[code] = rows
        require(sorted(combined) == symbols)
        data = {s:(combined[s],past_bars(root/"daily"/(s+".csv"),day,calendar,params)) for s in symbols}
        study.validate(day,data,params,membership)
        sessions[day] = data
    require(sessions)
    return sessions,excluded


def run(root,bundles,key_file,members_dir=None,observations=None,*,paper=None,source=None,period=None,execution_study=False):
    from runtime_evidence import config_digest
    if paper is not None:
        require(source and period and observations is None)
    cfg = load_domestic_runtime()
    s = cfg.strategy
    require(cfg.mode == "virtual" and cfg.market["open_time"] == "09:00"
            and s["volume_time_adjust"] is True and s["max_entries_per_code_per_day"] == 1
            and s["bounded_entry_orders"] is True)
    p = StrategyParams.from_dict(s)
    membership = None
    if members_dir is not None:
        membership = read_members(members_dir, sorted(load((root/"summary.json").read_bytes())["days"]))
    sessions,excluded = read_sessions(root,bundles,Fernet(key_file.read_bytes().strip()),cfg.watchlist,p,membership)
    all_codes = sorted({code for data in sessions.values() for code in data})
    result = {"complete":len(sessions),"excluded":len(excluded),"live_approved":False,
              "scope":("technical_only_fixed_universe_assumed_costs" if membership is None
                       else "technical_only_dated_input_assumed_costs"),
              "post_exit_gaps":sum(len(bars)<391 for data in sessions.values() for bars,_ in data.values()),
              "constituent_sources":{d:m.source_sha256 for d,m in (membership or {}).items()},
              "matched_filter_history":False, "broker_costs_verified":False,
              "daily_input_digest":hashlib.sha256(b"".join(
                  hashlib.sha256((root/"daily"/(code+".csv")).read_bytes()).digest()
                  for code in all_codes)).hexdigest()}
    result["universe_review"] = dict(
        mode="fixed_watchlist" if membership is None else "dated_files",
        warning=("Fixed list may overstate results through survivorship bias. Historical constituents "
                 "and delisted securities are unverified." if membership is None else
                 "Input hashes do not prove historical publication or delisted coverage."),
        symbols_by_day={d:len(data) for d,data in sessions.items()},
        dated_files=len(membership or {}), complete_200_symbol_days=sum(
            len(data)==200 and membership is not None for data in sessions.values()),
        publication_verified=False, delisted_coverage_verified=False, representative=False)
    if execution_study:
        from execution_review import execution_review
        result["execution_study"] = execution_review(sessions,p,chase_pct=s["max_breakout_extension_pct"],
                                                     membership=membership,details=paper is not None)
    if paper is not None:
        result["order_costs"]=paper["costs"]
        same_config=[r for r in paper["observations"] if r["config"]==config_digest(cfg)]
        observations=[r for r in same_config if r.get("source")==source and
                      r.get("period")==period==paper["period"]]
        result["other_config_observations"]=len(paper["observations"])-len(same_config)
        result["unbound_observations"]=len(same_config)-len(observations)
    for label,limits in (("capped",study.Limits(max_positions=1,max_entries=1,entry_cap=50_000)),
                         ("profile",study.Limits()),
                         ("lower_risk",study.Limits(position_pct=study.stress_plan(p,study.Limits())["reduced_position_pct"]))):
        limits = replace(limits,chase_pct=s["max_breakout_extension_pct"])
        rows = study.compare(sessions,p,limits,membership)
        if observations is not None:
            comparison = study.match_filter_observations(rows["reference"]["proposals"],
                                                         observations,config_digest(cfg),details=paper is not None)
            rows["reference"]["filter_comparison"] = comparison
        if paper is not None:
            from paper_comparison import compare_orders
            rows["reference"]["paper_comparison"]=compare_orders(
                paper,rows["reference"],sessions,source=source,config_hash=config_digest(cfg),period=period)
        # Never bridge gaps or suppress a later uninterrupted evidence period.
        tail = {d:v for d,v in sessions.items() if not excluded or d > excluded[-1]}
        validation = study.walk_forward(tail,p,risk=limits,membership=membership)
        validation["continuous_sessions"] = len(tail)
        if excluded:
            validation["blockers"].append("archive_gap_before_validation_tail")
        result[label] = {"models":{k:{n:v for n,v in r.items() if n not in ("completed","daily","proposals","intents")}
                                   for k,r in rows.items()},"validation":validation}
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive",required=True,type=Path)
    parser.add_argument("--bundles",required=True,type=Path)
    parser.add_argument("--key-file",required=True,type=Path)
    parser.add_argument("--members-dir",type=Path)
    parser.add_argument("--observations",type=Path,help="Private local filter observations, JSON array")
    parser.add_argument("--paper-ledger",type=Path)
    parser.add_argument("--period",help="Expected contest identity digest")
    parser.add_argument("--source",help="Expected reference source commit")
    parser.add_argument("--settlement",type=Path)
    parser.add_argument("--settlement-sha256")
    parser.add_argument("--execution-study",action="store_true",help="Fixed offline execution scenarios")
    parser.add_argument("--encrypted-output",type=Path)
    args = parser.parse_args()
    try:
        observations = load(args.observations.read_bytes()) if args.observations else None
        require(observations is None or isinstance(observations,list))
        paper=None
        if args.paper_ledger:
            from paper_comparison import paper_state
            require(args.encrypted_output and args.period and args.source and not args.observations)
            require(not args.paper_ledger.is_symlink() and args.paper_ledger.stat().st_size<=96*1024**2)
            if args.settlement:
                require(not args.settlement.is_symlink() and args.settlement.stat().st_size<=8_000_000)
            key=Fernet(args.key_file.read_bytes().strip())
            paper=paper_state(args.paper_ledger.read_bytes(),key,
                              statement=args.settlement.read_bytes() if args.settlement else None,
                              digest=args.settlement_sha256)
        else:
            require(not any((args.source,args.period,args.settlement,args.settlement_sha256,args.encrypted_output)))
        report=run(args.archive,args.bundles,args.key_file,args.members_dir,observations,
                   paper=paper,source=args.source,period=args.period,execution_study=args.execution_study)
        encoded=json.dumps(report,allow_nan=False,indent=2)
        if paper is None:
            print(encoded)
        else:
            path=args.encrypted_output
            require(path.suffix==".enc" and not path.is_symlink() and
                    not any((d/".git").exists() for d in path.resolve().parents))
            data=key.encrypt(encoded.encode())
            require(key.decrypt(data)==encoded.encode())
            with path.open("xb") as handle:
                handle.write(data)
            print("Private comparison saved. No orders or account updates.")
    except Exception:
        parser.exit(2,"Portfolio study withheld. Check encrypted inputs, history and session coverage.\n")
