import sqlite3
import pytest
from fill_alerts import pending_fills

def ledger(path):
    db=sqlite3.connect(path)
    db.executescript("CREATE TABLE meta(key TEXT,value TEXT); INSERT INTO meta VALUES('account','synthetic'); CREATE TABLE executions(id INTEGER,ts TEXT,trade_date TEXT,code TEXT,side TEXT,qty INTEGER,price REAL);")
    db.executemany('INSERT INTO executions VALUES(?,?,?,?,?,?,?)',[(1,'t','d','000001','BUY',2,100),(2,'t','d','000001','SELL',2,101)])
    db.commit();db.close()

def test_only_new_fills_and_no_db_changes(tmp_path):
    path=tmp_path/'db';ledger(path);before=path.read_bytes()
    rows,maximum=pending_fills(path,{'account':'synthetic','last_execution_id':1})
    assert maximum==2 and [r['side'] for r in rows]==['SELL']
    assert 'odno' not in rows[0]
    assert path.read_bytes()==before
    assert pending_fills(path,{'account':'synthetic','last_execution_id':2})[0]==[]

@pytest.mark.parametrize('cursor',[{'account':'different','last_execution_id':0},{'account':'synthetic','last_execution_id':3}])
def test_reset_or_new_account_requires_explicit_reseed(tmp_path,cursor):
    path=tmp_path/'db';ledger(path)
    with pytest.raises(RuntimeError):pending_fills(path,cursor)
