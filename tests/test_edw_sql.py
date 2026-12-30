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


def test_windows(monkeypatch):
    db = fake(monkeypatch, ["SQL Server", "ODBC Driver 17 for SQL Server"], system="Windows")
    sx.run_query(settings("SHORT"), "SELECT 1 AS a")
    assert db.seen[0] == "DRIVER={ODBC Driver 17 for SQL Server};SERVER=SHORT,1433;DATABASE=Analytics;LoginTimeout=60;Trusted_Connection=yes;Encrypt=yes;TrustServerCertificate=yes;APP=RMS-Cleansing-Desk"


def test_windows_with_only_driver_13(monkeypatch):
    db = fake(monkeypatch, ["SQL Server", "ODBC Driver 13 for SQL Server"], system="Windows")
    sx.run_query(settings("SHORT"), "SELECT 1 AS a")
    assert db.seen[0].startswith("DRIVER={ODBC Driver 13 for SQL Server};SERVER=SHORT,1433") and "Encrypt=yes;TrustServerCertificate=yes" in db.seen[0]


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


@pytest.mark.parametrize("sql,word", [("SELECT '--' DELETE FROM t", "DELETE"), ("SELECT 'a' /* ' */ UPDATE t SET a=1 --'", "UPDATE"), ("SELECT 1; SELECT 2", "semicolon"), ("DROP TABLE t", "SELECT"),
                                      ("SELECT [a]]] TRUNCATE TABLE t", "TRUNCATE"), ("SELECT * INTO x FROM t", "INTO")])
def test_what_changes_data_is_refused(sql, word):
    ok, msg = sx.check_sql(sql)
    assert not ok and word in msg


def test_pasted_text_is_cleaned_and_read():
    q = sx.tidy("SELECT\u00a0\u2018drop; it\u2019 AS a -- update\r\n\u00a0\r\nFROM\u200b t /* a /* set */ b */;")
    assert q == "SELECT 'drop; it' AS a -- update\n \nFROM t /* a /* set */ b */;" and sx.check_sql(q)[0]


def test_stopping_cancels_on_the_server(monkeypatch):
    import threading
    db, gate, seen = fake(monkeypatch, ["SQLServer"]), threading.Event(), []
    real = db.connect

    def connect(cs, **k):
        cn = real(cs)
        cur = cn.cursor()
        cur.execute = lambda *a: (seen.append("run"), gate.wait(5))
        cur.cancel = lambda: (seen.append("cancel"), gate.set())
        cn.cursor = lambda: cur
        return cn
    db.connect = connect
    job = sx.Job(settings(), "SELECT 1 AS a")
    job.start()
    while "run" not in seen:
        job.join(0.01)
    job.stop()
    job.join(5)
    assert seen == ["run", "cancel"] and str(job.error) == "Stopped." and job.result is None


def test_saved_extracts(monkeypatch, tmp_path):
    fake(monkeypatch, ["SQLServer"])
    res = sx.run_query(settings(), "SELECT RiskState, TIV FROM t")
    a, b = sx.save_extract(tmp_path, "My / data", res), sx.save_extract(tmp_path, "My / data", res)
    assert a != b and [m["id"] for m in sx.list_extracts(tmp_path)] == [b, a] and res["numeric"] == [1]
    assert sx.read_extract(tmp_path, a)["csv"] == res["csv"] and sx.read_extract(tmp_path, a)["name"] == "My / data"
    sx.delete_extract(tmp_path, a)
    assert [m["id"] for m in sx.list_extracts(tmp_path)] == [b]
    for bad in ("../library", "", a):
        with pytest.raises(sx.SqlError):
            sx.read_extract(tmp_path, bad)


@pytest.fixture
def page(monkeypatch, tmp_path):
    from streamlit.testing.v1 import AppTest
    monkeypatch.setenv("STORE_DIR", str(tmp_path))
    monkeypatch.setenv("EDW_SQL_SERVER", FULL)
    db = fake(monkeypatch, ["SQLServer"])
    import streamlit as st
    st.cache_resource.clear()
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=60).run()
    yield db, fine(at.button(key="nav_SQL").click().run())
    st.cache_resource.clear()


def fine(at):
    assert not at.exception, at.exception[0].value
    return at


def test_pull_save_and_open_again(page):
    db, at = page
    assert at.text_input(key="sql_server").value == FULL
    fine(at.selectbox(key="sql_pick").set_value("In-force totals by state, profit centre and product").run())
    assert "GROUP  BY" in at.text_area(key="sql_text").value
    fine(at.button(key="sql_run").click().run())
    res = at.session_state["sql_result"]
    assert res["rows"] == 2 and res["name"].startswith("In-force totals") and at.button(key="sql_to_x").disabled and at.button(key="sql_to_e").disabled
    fine(at.button(key="sql_keep").click().run())
    asked = len(db.seen)
    fine(at.button(key="nav_Library").click().run())
    fine(at.button(key="nav_SQL").click().run())
    assert "GROUP  BY" in at.text_area(key="sql_text").value                        # still there after another page
    at.session_state["sql_result"] = None
    fine(at.run())
    xid = sx.list_extracts(at.session_state["lib"].dir)[0]["id"]
    fine(at.button(key=f"sql_o_{xid}").click().run())
    assert at.session_state["sql_result"]["rows"] == 2 and len(db.seen) == asked     # SQL Server was not asked again
    fine(at.button(key=f"sql_d_{xid}").click().run())
    assert not sx.list_extracts(at.session_state["lib"].dir)


def test_my_own_query_is_saved_and_errors_show(page):
    db, at = page
    at.text_area(key="sql_text").set_value("SELECT RiskState\u00a0FROM t").run()
    at.text_input(key="sql_savename").set_value("Mine").run()
    fine(at.button(key="sql_savebtn").click().run())
    fine(at.selectbox(key="sql_pick").set_value("Mine  (saved)").run())
    assert at.text_area(key="sql_text").value == "SELECT RiskState FROM t" and at.text_input(key="sql_savename").value == "Mine"
    fine(at.button(key="sql_delbtn").click().run())
    at.text_area(key="sql_text").set_value("DROP TABLE t").run()
    assert at.button(key="sql_run").disabled


def location_rows(n=60):
    import edw_exposure as ex
    import edw_transform_v3_1_0 as edw
    cols = list(dict.fromkeys(ex.USED_COLUMNS + edw.REQUIRED_EDW_COLUMNS))
    known = {"RiskState": "CA", "RiskZip": "00501", "RiskCity": "Los Angeles", "RiskCounty": "Los Angeles", "Latitude": 34.05, "Longitude": -118.24, "TIV": 1e6, "BuildingLimit": 8e5, "BuildingAndIBLimit": 8e5,
             "ReportDate": "2026-12-14", "PolicyEffDate": "2026-01-01", "PolicyExpDate": "2027-01-01", "YearBuilt": 1990, "PropertyPremium": 1000.0, "LocationNum": 1, "ProductType": "CPP"}
    return cols, [tuple(f"WPP{i:07d}00" if c == "PolicyNumber" else i % 3 + 1 if c == "BuildingNum" else known.get(c) for c in cols) for i in range(n)]


@pytest.mark.parametrize("where", ["EDW", "Exposure"])
def test_locations_go_straight_to_the_other_pages(page, where):
    import io

    import openpyxl
    db, at = page
    cols, rows = location_rows()
    real = db.connect

    def connect(cs, **k):
        cn, cur = real(cs), real(cs).cursor()
        left = list(rows)

        def execute(*a):
            cur.description = [(c, float if c == "TIV" else str) for c in cols]

        def fetchmany(n):
            out, left[:] = left[:n], left[n:]
            return out
        cur.execute, cur.fetchmany, cn.cursor = execute, fetchmany, lambda: cur
        return cn
    db.connect = connect
    fine(at.button(key="sql_run").click().run())
    wb = openpyxl.load_workbook(io.BytesIO(at.session_state["sql_xlsx"]))
    first = dict(zip([c.value for c in wb["Data"][1]], [c.value for c in wb["Data"][2]]))
    assert first["RiskZip"] == "00501" and first["TIV"] == 1000000 and wb.sheetnames == ["Data", "About"]
    fine(at.button(key="sql_to_e" if where == "EDW" else "sql_to_x").click().run())
    assert at.session_state["page"] == where
    if where == "EDW":
        assert len(at.session_state["edw_raw"]) == 60 and not at.session_state["edw_missing"]
    else:
        assert at.session_state["sig"]
