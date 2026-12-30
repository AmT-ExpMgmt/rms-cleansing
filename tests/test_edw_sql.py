"""The SQL extract page's engine against a made-up driver, the page itself, and that everything it needs is deployed."""
import hashlib
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import edw_sql_v3_4_0 as sx  # noqa: E402

FULL = "srv.example.com"


def fake(monkeypatch, drivers, error=None, system="Linux"):
    db = types.ModuleType("pyodbc")
    db.version, db.Error, db.seen, db.drivers = "5.2", type("Error", (Exception,), {}), [], lambda: drivers

    class Cursor:
        description = None

        def execute(self, sql, *a):
            db.seen.append(sql)
            self.description = [("RiskState", str), ("TIV", float)]
            self.rows = [("CA", 1.5), ("NY", None)]

        def fetchone(self):
            return (1,) if "HAS_PERMS" in db.seen[-1] else ("SRV", "DOM\\svc", "Analytics", "15", "READ_ONLY", "ONLINE")

        def fetchmany(self, n):
            out, self.rows = self.rows[:n], self.rows[n:]
            return out

    def connect(cs, **k):
        db.seen.append(cs)
        if error:
            raise db.Error(*error)
        return types.SimpleNamespace(cursor=Cursor, close=lambda: None, timeout=0)
    db.connect = connect
    monkeypatch.setitem(sys.modules, "pyodbc", db)
    monkeypatch.setattr(sx.platform, "system", lambda: system)
    return db


def settings(server=FULL, **k):
    return {**sx.default_settings(), "server": server, "auth": "windows", **k}


def test_posit_connect_uses_its_own_driver_and_text(monkeypatch):
    db = fake(monkeypatch, ["ODBC Driver 18 for SQL Server", "SQLServer", "PostgreSQL"])
    r = sx.run_query(settings(), "SELECT RiskState, TIV FROM t")
    assert db.seen[0] == "Driver={SQLServer};Server=srv.example.com;Database=Analytics;Trusted_Connection=true;Integrated_Security=true"
    assert r["csv"] == b"RiskState,TIV\r\nCA,1.5\r\nNY,\r\n" and db.pooling is False


def test_windows_is_as_before(monkeypatch):
    db = fake(monkeypatch, ["SQL Server", "ODBC Driver 17 for SQL Server"], system="Windows")
    sx.run_query(settings("SHORT"), "SELECT 1 AS a")
    assert db.seen[0] == "DRIVER={ODBC Driver 17 for SQL Server};SERVER=SHORT,1433;DATABASE=Analytics;LoginTimeout=60;Trusted_Connection=yes;Encrypt=yes;APP=RMS-Cleansing-Desk"


def test_short_or_odd_names_are_refused_before_connecting(monkeypatch):
    db = fake(monkeypatch, ["SQLServer"])
    steps = sx.diagnose(settings("SHORT"))
    assert not steps[-1]["ok"] and "full name" in steps[-1]["detail"] and "EDW_SQL_SERVER" in steps[-1]["hint"]
    for bad in ({"server": "a.b;UID=x"}, {"database": "d;PWD=1"}, {"server": ""}):
        with pytest.raises(sx.SqlError):
            sx.connect(settings(**bad))
    assert not db.seen


def test_the_whole_check(monkeypatch):
    fake(monkeypatch, ["SQLServer"])
    monkeypatch.setattr(sx.socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("10.0.0.1", 1433))])
    monkeypatch.setattr(sx.socket, "create_connection", lambda *a, **k: open("/dev/null"))
    steps = sx.diagnose(settings())
    assert all(s["ok"] for s in steps) and [s["step"] for s in steps][-1] == "Permission"


@pytest.mark.parametrize("args,word", [(("HY000", "GSSAPI Error: No Kerberos credentials available"), "K8s Team"), (("28000", "Login failed for user 'x'. (18456)"), "Database Permissions Request"),
                                       (("42000", "not contained in either an aggregate function or the GROUP BY clause. (8120)"), "GROUP BY"), (("IM002", "Data source name not found"), "driver")])
def test_errors_say_what_to_ask_for(monkeypatch, args, word):
    fake(monkeypatch, ["SQLServer"], error=args)
    with pytest.raises(sx.SqlError) as e:
        sx.connect(settings())
    assert word in str(e.value) + e.value.hint


def test_built_in_queries():
    assert all(sx.check_sql(q)[0] for q in sx.EXAMPLES.values())
    q = sx.EXAMPLES["In-force totals by state, profit centre and product"]
    assert q.count("ProfitCenterGroup") == 2 and "GROUP  BY Format([ReportDate]" in q


def test_everything_the_app_imports_is_deployed():
    files = json.loads((ROOT / "manifest.json").read_text())["files"]
    assert "edw_sql_v3_4_0.py" in files
    assert not [f for f, v in files.items() if hashlib.md5((ROOT / f).read_bytes()).hexdigest() != v["checksum"]], "run make_manifest.py"


def test_the_page(monkeypatch, tmp_path):
    from streamlit.testing.v1 import AppTest
    monkeypatch.setenv("STORE_DIR", str(tmp_path))
    monkeypatch.setenv("EDW_SQL_SERVER", FULL)
    fake(monkeypatch, ["SQLServer"])
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=60)
    at.run()
    button = next(b for b in at.button if "SQL" in b.label)
    button.click().run()
    assert not at.exception and at.text_input(key="sql_server").value == FULL
    at.button(key="sql_run").click().run()
    assert not at.exception and at.session_state["sql_result"]["rows"] == 2
