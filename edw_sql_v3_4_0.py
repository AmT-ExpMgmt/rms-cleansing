"""
edw_sql_v3_4_0.py - run a read-only SQL query on the EDW server and get the result as a CSV
=========================================================================================
The engine behind the "SQL extract" page of the RMS Cleansing Desk (app.py). No Streamlit in here, so it can be run and tested on its own:

    import edw_sql_v3_4_0 as sx
    s = sx.default_settings()                       # ANAPDLEDW, Analytics, Windows login
    for step in sx.diagnose(s): print(step)         # driver, name, port, login, permission - stops at the first failure and says what to ask for
    res = sx.run_query(s, "SELECT TOP (1000) * FROM Analytics.prp.vPropertyProfile")
    open("extract.csv", "wb").write(res["csv"])

What it does and does not do
  * Only SELECT (or WITH ... SELECT) is accepted, one statement, no INTO / EXEC / INSERT / UPDATE / DELETE / DROP ... That is a guard against mistakes, NOT security: the real protection is that your login can only read.
  * The query time limit is set on the CONNECTION before the cursor exists (pyodbc has no cursor.timeout) - a query that runs too long is stopped and says so.
  * The rows are streamed straight into the CSV in chunks, so a 140,000-row x 233-column read does not need a DataFrame in memory. A row cap stops a runaway query, and the result says if it was reached.
  * pyodbc and an ODBC driver are only needed when you connect; importing this module needs neither.

Two places, two connections (connection_string picks by driver)
  * On Windows: Microsoft's ODBC driver, and a Windows login is you.
  * On Posit Connect: Posit's own driver, called SQLServer (no space), with the connection text IT asks for. A Windows login is the service account IT has given this content through Kerberos,
    and the server needs its FULL name (with the domain): set EDW_SQL_SERVER in the Vars tab.
"""
from __future__ import annotations

import csv
import datetime as dt
import decimal
import gzip
import io
import json
import os
import platform
import re
import socket
import threading
import time
from pathlib import Path

SQL_VERSION = "1.2.1"
POSIT_DRIVER = "SQLServer"                         # Posit's professional driver on Posit Connect; Microsoft's are called "ODBC Driver 17 for SQL Server" and so on
SERVER_DEFAULT, DATABASE_DEFAULT, PORT_DEFAULT = "ANAPDLEDW", "Analytics", 1433
VIEW_DEFAULT = "prp.vPropertyProfile"
DATE_FORMATS = {"%Y-%m-%d": "yyyy-mm-dd", "%d/%m/%Y": "dd/mm/yyyy (UK)", "%m/%d/%Y": "mm/dd/yyyy (US)"}


class SqlError(Exception):
    """Something to tell the user, with what to do about it."""

    def __init__(self, message: str, hint: str = ""):
        super().__init__(message)
        self.hint = hint


# ----------------------------------------------------------------------------------------------------------------------
# example queries (built in; your own are saved next to the library)
# ----------------------------------------------------------------------------------------------------------------------
_COLS = ("ReportDate PolicyNumber ProductType PolicyEffDate PolicyExpDate AgtName InsuredName LocationNum BuildingNum RiskAddress RiskCity RiskCounty RiskState RiskZip "
         "OrdinanceOrLawTotalLimit BuildingReplacementCostOverLimit TIV TIVBand CoinsurancePercentage FacultativeReinsuranceFlag InforceFlag Deductible DeductibleBand "
         "PropertyClassCode PropertyClassCodeDescription ConstructionCode ConstructionDescription ConstructionGrouping YearBuilt NumberOfStories BuildingFootprint BuildingArea "
         "ITVAmountPerSqFt Sprinklered ProtectionClass PPCGrouping WindHailExcluded WindHailDeductibleAmount WindHailDeductiblePercent EarthquakeCoverage EQBuildingLimit EQContents "
         "EQBusinessIncome EQTotalLimit EQDeductibleAmount EQDeductiblePercent EQSprinklerLeakageTotalLimit FloodCoverage FloodLimit FloodDeductible Terrorism UwOfc UWOfcName LOB "
         "ContentsLimit BlanketContents BusinessIncomeExposure BlanketBusinessIncome ProgramName AUIProgramName PolicySource CompanyID CompanyName PropertyPremium CFStormDeductible "
         "Segment PropertySegmentGroup NewRenewFlag Latitude Longitude GeoCode RiskType RentalIndicator HailScore TornadoScore StraightLineScore BuildingCoverageFlag UWName "
         "FloodRiskScore FloodZone FloodScoreRating WildFireRiskLevel WildFireRiskScore WildFireRiskDescription WildFireDistanceToHighRisk MMI LatestTransCode "
         "ProfitCenterDistribution ProfitCenterGroup ProfitCenterName ProfitCenterCode ProfitCenterLevel1 GeoCodeSource YearRoofingUpdated").split()
_SELECT = "SELECT {top}" + "\n       " + "\n     , ".join(f"[{c}]" for c in _COLS)
_FROM_WHERE = ("\nFROM   [Analytics].[prp].[vPropertyProfile]\n"
               "WHERE  InforceFlag = 'Y'\n"
               "  AND  LatestTransCode <> 'D'\n"
               "  AND  RiskState IS NOT NULL\n"
               "  AND  TIV <> 0\n"
               "  AND  PropertyPremium <> 0")
_GROUPS = ("Format([ReportDate], 'dd/MM/yyyy')", "RiskState", "ProfitCenterLevel1", "ProfitCenterDistribution", "ProfitCenterGroup", "ProfitCenterName", "PropertySegmentGroup", "ProductType")
_BY_STATE = ("SELECT " + "\n     , ".join((_GROUPS[0] + " AS ReportDate",) + _GROUPS[1:]) + "\n     , COUNT(DISTINCT [PolicyNumber]) AS PolicyCount"
             "\n     , COUNT(CASE WHEN BuildingNum <> 0 THEN [BuildingNum] END) AS BuildingCount\n     , SUM([TIV]) AS TIV\n     , SUM([PropertyPremium]) AS PropertyPremium"
             + _FROM_WHERE + "\nGROUP  BY " + "\n     , ".join(_GROUPS))
EXAMPLES = {
    "In-force property profile - first 1,000 rows (a test)": _SELECT.format(top="TOP (1000)\n       ") + _FROM_WHERE,
    "In-force property profile - every in-force location": _SELECT.format(top="") + _FROM_WHERE,
    "In-force totals by state, profit centre and product": _BY_STATE,
    "In-force locations - every column (for the Exposure page; the biggest and slowest)": "SELECT *" + _FROM_WHERE,
    "Report dates and row counts (can be slow - raise the time limit)": ("SELECT ReportDate, COUNT_BIG(*) AS Locations\nFROM   [Analytics].[prp].[vPropertyProfile]\n"
                                                                     "WHERE  InforceFlag = 'Y'\nGROUP  BY ReportDate\nORDER  BY ReportDate DESC"),
}


# ----------------------------------------------------------------------------------------------------------------------
# is it safe to send? (a guard against mistakes - the login's own permissions are the real protection)
# ----------------------------------------------------------------------------------------------------------------------
_FORBIDDEN = ("INSERT", "UPDATE", "DELETE", "MERGE", "DROP", "ALTER", "CREATE", "TRUNCATE", "EXEC", "EXECUTE", "GRANT", "REVOKE", "DENY", "BACKUP", "RESTORE", "SHUTDOWN", "KILL",
              "DBCC", "WAITFOR", "OPENROWSET", "OPENQUERY", "OPENDATASOURCE", "BULK", "INTO", "USE", "DECLARE", "SET", "RECONFIGURE", "COMMIT", "ROLLBACK", "BEGIN")
_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_SKIP = re.compile(r"--[^\n]*|/\*|'(?:[^']|'')*'|\[(?:[^\]]|\]\])*\]|\"(?:[^\"]|\"\")*\"")
_OPEN_CLOSE = re.compile(r"/\*|\*/")
_TOP = re.compile(r"\bTOP\s*\(?\s*(\d+)\s*\)?(\s+PERCENT)?", re.I)


def strip_sql(sql: str) -> str:
    """The SQL with comments, 'text', [names] and "names" blanked out - so keywords are only looked for in real code."""
    sql, out, at = sql or "", [], 0
    while True:                                              # in the order they are written: '--' inside a text is not a comment, and a quote inside a comment starts no text
        m = _SKIP.search(sql, at)
        if not m:
            return "".join(out) + sql[at:]
        out.append(sql[at:m.start()] + " ")
        at, depth = m.end(), int(m.group() == "/*")
        while depth:                                         # SQL Server's comments nest
            n = _OPEN_CLOSE.search(sql, at)
            if not n:
                return "".join(out)
            depth, at = depth + (1 if n.group() == "/*" else -1), n.end()


def tidy(sql: str) -> str:
    """Text pasted from Word, Outlook or Teams brings spaces SQL Server does not know, and curly quotes."""
    out = re.sub("[\u00a0\u2000-\u200a\u202f\u3000]", " ", str(sql or ""))
    out = re.sub("[\u200b-\u200d\u2060\ufeff]", "", out).replace("\r\n", "\n").replace("\r", "\n")
    return out.translate({0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"'}).strip()


def check_sql(sql: str):
    """-> (ok, message). ok means: one statement, starting with SELECT or WITH, with nothing that writes or runs a procedure."""
    code = strip_sql(sql).strip()
    if not code:
        return False, "Type or paste a SELECT query."
    body = code.rstrip(";").strip()
    if ";" in body:
        return False, "Only one statement can be run at a time - remove the semicolon in the middle."
    first = re.match(r"[A-Za-z]+", body)
    if not first or first.group(0).upper() not in ("SELECT", "WITH"):
        return False, "Only a SELECT query (or WITH ... SELECT) can be run here."
    words = set(re.findall(r"[A-Za-z_]+", body.upper()))
    hit = [w for w in _FORBIDDEN if w in words]
    if hit:
        return False, f"This query contains {', '.join(hit)}, which is not allowed - only reading is possible here (SELECT ... INTO, EXEC, INSERT, UPDATE, DELETE, DROP and the like are blocked)."
    if re.search(r"\b(xp|sp)_\w+", body, re.I):
        return False, "System procedures (xp_ / sp_) cannot be called from here."
    return True, ""


def top_in(sql: str):
    """The row limit written in the query itself (TOP (1000)), or None."""
    m = _TOP.search(strip_sql(sql))
    return (int(m.group(1)), bool(m.group(2))) if m else None


# ----------------------------------------------------------------------------------------------------------------------
# connection
# ----------------------------------------------------------------------------------------------------------------------
def default_settings() -> dict:
    return {"server": os.environ.get("EDW_SQL_SERVER", SERVER_DEFAULT), "port": int(os.environ.get("EDW_SQL_PORT", PORT_DEFAULT)), "database": os.environ.get("EDW_SQL_DATABASE", DATABASE_DEFAULT),
            "auth": "sql" if os.environ.get("EDW_SQL_USER") else "windows", "user": os.environ.get("EDW_SQL_USER", ""), "password": os.environ.get("EDW_SQL_PASSWORD", ""),
            "driver": "", "encrypt": True, "trust_cert": platform.system() == "Windows",     # company servers mostly have certificates a PC does not know
             "readonly_intent": False, "multisubnet": False, "login_timeout": 60, "query_timeout": 300}


def odbc_status():
    """-> (ok, message, [SQL Server ODBC drivers]). Never raises: a missing pyodbc or driver is reported, not thrown."""
    try:
        import pyodbc
    except ImportError as e:
        return False, (f"pyodbc could not be loaded ({e}). Add 'pyodbc' to requirements.txt. On Linux, 'libodbc.so.2 not found' means the unixODBC system package (unixodbc) is missing - "
                       "an administrator installs it together with the Microsoft ODBC driver (msodbcsql18)."), []
    pyodbc.pooling = False                                       # each connection signs in afresh, so none outlives its Kerberos ticket
    drivers = [d for d in pyodbc.drivers() if "sqlserver" in d.replace(" ", "").lower()]
    if not drivers:
        return False, ("pyodbc is installed but no SQL Server ODBC driver is. Install 'Microsoft ODBC Driver 18 for SQL Server' (or 17). On Windows it is an MSI from Microsoft; "
                       "on Posit Connect the driver is part of the execution environment (image): in the content's Settings > Runtime choose the one with 'krb' and 'pro' in its name."), []
    return True, f"pyodbc {pyodbc.version}; drivers: {', '.join(drivers)}", drivers


def pick_driver(drivers: list, wanted: str = "") -> str:
    if wanted and wanted in drivers:
        return wanted
    if platform.system() != "Windows" and POSIT_DRIVER in drivers:
        return POSIT_DRIVER
    numbered = sorted((int(m.group(1)), d) for d in drivers if (m := re.match(r"ODBC Driver (\d+) for SQL Server$", d)))
    return numbered[-1][1] if numbered else (drivers or [""])[0]            # the newest of Microsoft's, whichever is installed (13 and 11 too)


def _odbc_value(v: str) -> str:
    """A value that holds ; { } = or leading / trailing spaces must be wrapped in braces (and } doubled), or the driver cuts it at the first ;"""
    v = "" if v is None else str(v)
    return "{" + v.replace("}", "}}") + "}" if re.search(r"[;{}=]|^\s|\s$", v) else v


def connection_string(s: dict, driver: str, password: str | None = None) -> str:
    if driver == POSIT_DRIVER:                                   # exactly what IT's guide gives; the Microsoft options (Encrypt, TrustServerCertificate ...) are not for this driver
        parts = [f"Driver={{{driver}}}", f"Server={s['server']}" + ("" if int(s["port"]) == PORT_DEFAULT else f",{int(s['port'])}"), f"Database={s['database']}"]
        return ";".join(parts + (["Trusted_Connection=true", "Integrated_Security=true"] if s["auth"] == "windows"
                                 else [f"UID={_odbc_value(s['user'])}", f"PWD={_odbc_value(s['password'] if password is None else password)}"]))
    parts = [f"DRIVER={{{driver}}}", f"SERVER={s['server']},{int(s['port'])}", f"DATABASE={s['database']}", f"LoginTimeout={int(s['login_timeout'])}"]
    if s["auth"] == "windows":
        parts.append("Trusted_Connection=yes")
    else:
        parts += [f"UID={_odbc_value(s['user'])}", f"PWD={_odbc_value(s['password'] if password is None else password)}"]
    parts.append("Encrypt=yes" if s.get("encrypt", True) else "Encrypt=no")
    if s.get("trust_cert"):
        parts.append("TrustServerCertificate=yes")
    if s.get("readonly_intent"):
        parts.append("ApplicationIntent=ReadOnly")
    if s.get("multisubnet"):
        parts.append("MultiSubnetFailover=Yes")
    parts.append("APP=RMS-Cleansing-Desk")
    return ";".join(parts)


def name_problem(s: dict, driver: str):
    """-> (what, what to do) when the server or database cannot be right, else None."""
    if not re.fullmatch(r"[\w.\-]+(\\[\w$\-]+)?", s["server"] or "") or not re.fullmatch(r"[\w .$\-]+", s["database"] or ""):
        return "Check the server and the database: they can only hold letters, numbers, dots, hyphens and underscores.", ""
    if driver == POSIT_DRIVER and "." not in s["server"]:
        return (f"'{s['server']}' is a short name. On Posit Connect the server needs its full name, with the domain.",
                f"Type it as {s['server']}.<your company's domain>, or set EDW_SQL_SERVER to it in the content's Vars tab so nobody has to.")
    return None


def hide_password(cs: str) -> str:
    return re.sub(r"(?i)\bPWD=(\{(?:[^}]|\}\})*\}|[^;]*)", "PWD=***", cs)


def explain(err, s: dict | None = None):
    """pyodbc error -> (what happened, what to do). The patterns are the ones met on ANAPDLEDW."""
    msg = str(err)
    low = msg.lower()
    s = s or {}
    if re.search(r"kerberos|gssapi|sspi|krb5|credentials? cache", low):
        return ("The app could not sign in: it has no Windows (Kerberos) identity.",
                "On Posit Connect, ask the K8s Team to configure THIS content for Kerberos so that it can connect to SQL. It is done for each content separately, so another app working does not cover this one. "
                "The content's name must be in small letters with hyphens only. Driver said: " + msg[:300])
    if "8120" in msg or "8118" in msg:
        return ("A column in SELECT is neither added up nor in GROUP BY.", "Finish the query with GROUP BY and list every column that is not inside SUM, COUNT and so on.")
    if "hyt00" in low and "login" not in low:
        return (f"The query ran longer than the {int(s.get('query_timeout', 0)) or 'set'} second limit and was stopped.",
                "Add a filter (for example AND ReportDate = '2026-12-14'), select fewer columns, or raise the time limit. A heavy read on the primary server is better agreed with the DBAs.")
    if "login timeout" in low or "08001" in low or "(258)" in msg:
        return ("The server did not finish the login in time.", "Leave 'Read-only routing' off (it timed out from this PC), raise the login time limit, or try MultiSubnetFailover under Advanced.")
    if "certificate" in low or "ssl provider" in low:
        return ("The server's TLS certificate is not trusted by this machine.", "Tick 'Trust the server certificate' under Advanced (fine for a test; for production ask for the CA to be installed).")
    if "18456" in msg or "login failed" in low:
        return ("The server was reached but refused the login.",
                "Windows login: your AD account has no login on this server - ask the DBA to add you (or your AD group) with CONNECT and SELECT on the view. "
                "On Posit Connect it is the service account that needs this, not you: IT's Database Permissions Request form.")
    if "4060" in msg or "cannot open database" in low:
        return ("The login works but cannot open that database.", "Ask the DBA for access to the database (Analytics), or check the name.")
    if "229" in msg or "permission was denied" in low or "(262)" in msg:
        return ("You are connected, but you do not have permission to read that object.", "Ask the DBA for:  GRANT SELECT ON prp.vPropertyProfile TO <your login or AD group>;")
    if "207" in msg or "invalid column name" in low:
        return ("A column name in the query does not exist.", "Check the spelling against the view's columns (the connection test saves them if you ask for the column list).")
    if "208" in msg or "invalid object name" in low:
        return ("The table or view in the query does not exist, or you cannot see it.", "Check the name: [Analytics].[prp].[vPropertyProfile].")
    if "102" in msg or "incorrect syntax" in low:
        return ("The SQL has a syntax error.", msg.split("]")[-1].strip(" )'(") or "Check the query.")
    if "983" in msg or "availability" in low:
        return ("The database is in an availability group and the copy reached is not readable.", "Turn 'Read-only routing' off, or ask the DBA which listener to use for reading.")
    if "10054" in msg or "forcibly closed" in low or "08s01" in low:
        return ("The connection was cut by the server or the network part-way.", "Try again with fewer columns / rows, tick 'Trust the server certificate', and tell the DBA the time it happened.")
    if "im002" in low or "can't open lib" in low or "data source name not found" in low:
        return ("The ODBC driver name is not installed on this machine.", "Pick another driver under Advanced, or install the Microsoft ODBC Driver 17 / 18 for SQL Server.")
    return (msg[:400], "")


def connect(s: dict):
    """Open a connection (read-only intent only if asked). Raises SqlError with a hint. Windows login = the account this program runs as."""
    ok, msg, drivers = odbc_status()
    if not ok:
        raise SqlError(msg)
    import pyodbc
    driver = pick_driver(drivers, s.get("driver", ""))
    bad = name_problem(s, driver)
    if bad:
        raise SqlError(*bad)
    if s["auth"] == "sql" and not (s.get("user") and s.get("password")):
        raise SqlError("A SQL login needs a user name and a password.")
    try:
        cn = pyodbc.connect(connection_string(s, driver), timeout=int(s["login_timeout"]))
    except pyodbc.Error as e:
        raise SqlError(*explain(e, s))
    try:
        cn.timeout = int(s["query_timeout"])
    except pyodbc.Error:                      # a driver without a time limit can still run the query
        pass
    # the query time limit lives on the connection and is read when a cursor is created: set it BEFORE cursor() is called
    return cn


def diagnose(s: dict, view: str = VIEW_DEFAULT):
    """Run the checks in order, stopping at the first that fails. -> list of {step, ok, detail, hint}."""
    out = []

    def add(step, ok, detail, hint=""):
        out.append({"step": step, "ok": bool(ok), "detail": detail, "hint": hint})
        return ok

    ok, msg, drivers = odbc_status()
    if not add("ODBC driver", ok, f"{msg}" if ok else msg, "" if ok else "Without a driver nothing else can be tested."):
        return out
    driver = pick_driver(drivers, s.get("driver", ""))
    add("Driver chosen", True, driver)
    bad = name_problem(s, driver)
    if bad:
        add("Server name", False, *bad)
        return out
    try:
        ips = sorted({i[4][0] for i in socket.getaddrinfo(s["server"], int(s["port"]), proto=socket.IPPROTO_TCP)})
        add("Server name", True, f"{s['server']} resolves to {', '.join(ips)}")
    except OSError as e:
        add("Server name", False, f"{s['server']} does not resolve ({e}).", "Try the fully qualified name, and check you are on the corporate network or the VPN.")
        return out
    t = time.time()
    try:
        with socket.create_connection((ips[0], int(s["port"])), timeout=min(int(s["login_timeout"]), 20)):
            add("Port", True, f"{ips[0]}:{s['port']} is open ({(time.time() - t) * 1000:.0f} ms)")
    except OSError as e:
        add("Port", False, f"Cannot reach {ips[0]}:{s['port']} ({e}).",
            "A firewall or the network, not your login. From Posit Connect the rule needed is from the CONNECT SERVER to this database server - ask the network / DBA team to open TCP 1433.")
        return out
    t = time.time()
    try:
        cn = connect(s)
    except SqlError as e:
        add("Login", False, str(e), e.hint)
        return out
    add("Login", True, f"logged in ({(time.time() - t) * 1000:.0f} ms)")
    try:
        cur = cn.cursor()
        cur.execute("SELECT @@SERVERNAME, SUSER_SNAME(), DB_NAME(), CAST(SERVERPROPERTY('ProductVersion') AS varchar(40)), CAST(DATABASEPROPERTYEX(DB_NAME(),'Updateability') AS varchar(20)), "
                    "CAST(DATABASEPROPERTYEX(DB_NAME(),'Status') AS varchar(20))")
        srv, who, db, ver, upd, status = cur.fetchone()
        add("Server and login", True, f"{srv} as {who}; database {db} is {status}, {upd}; SQL Server {ver}")
        if view:
            cur.execute("SELECT HAS_PERMS_BY_NAME('{}', 'OBJECT', 'SELECT')".format(f"{s['database']}.{view}".replace("'", "''")))
            r = cur.fetchone()[0]
            if r is None:
                add("Permission", False, f"{view} was not found, or you cannot see it.", "Check the view name, or ask the DBA for access.")
            elif int(r) != 1:
                add("Permission", False, f"You do not have SELECT on {view}.", f"Ask the DBA for:  GRANT SELECT ON {view} TO <your login or AD group>;")
            else:
                add("Permission", True, f"You have SELECT on {view}")
    except Exception as e:  # pragma: no cover  (pyodbc.Error subclasses)
        add("Checks", False, *explain(e, s))
    finally:
        try:
            cn.close()
        except Exception:
            pass
    return out


# ----------------------------------------------------------------------------------------------------------------------
# running a query -> CSV
# ----------------------------------------------------------------------------------------------------------------------
def _converters(description, date_format: str):
    """[(column index, function)] for the columns whose Python type needs writing in a particular way (dates, decimals, bytes ...). The rest go to the csv writer as they are."""
    out = []
    for i, d in enumerate(description):
        kind = d[1]
        if kind is dt.datetime:
            out.append((i, lambda v, f=date_format: "" if v is None else (v.strftime(f) if (v.hour, v.minute, v.second, v.microsecond) == (0, 0, 0, 0) else v.strftime(f + " %H:%M:%S"))))
        elif kind is dt.date:
            out.append((i, lambda v, f=date_format: "" if v is None else v.strftime(f)))
        elif kind is dt.time:
            out.append((i, lambda v: "" if v is None else v.strftime("%H:%M:%S")))
        elif kind is decimal.Decimal:
            out.append((i, lambda v: "" if v is None else format(v, "f")))
        elif kind is bool:
            out.append((i, lambda v: "" if v is None else int(v)))
        elif kind in (bytes, bytearray):
            out.append((i, lambda v: "" if v is None else bytes(v).hex()))
        elif kind is float:
            out.append((i, lambda v: "" if (v is None or v != v) else repr(v)))
    return out


def run_query(s: dict, sql: str, max_rows: int = 250_000, date_format: str = "%Y-%m-%d", bom: bool = False, chunk: int = 10_000, preview_rows: int = 200,
              progress=None, preview_only: int = 0, job=None) -> dict:
    """Run one SELECT and stream it into a CSV.  preview_only=N reads just the first N rows (no file is kept; the rest of the result is not fetched).
    -> {csv, rows, columns, names, seconds, truncated, preview (list of rows as written), size, started}"""
    ok, msg = check_sql(sql)
    if not ok:
        raise SqlError(msg)
    t0 = time.time()
    cn = connect(s)
    import pyodbc
    cap = int(preview_only) if preview_only else int(max_rows)
    try:
        cur = cn.cursor()                                        # after cn.timeout was set in connect()
        if job is not None:
            job.cursor, job.stage = cur, "Waiting for SQL Server"
            job.check()
        try:
            cur.execute(sql)
        except pyodbc.Error as e:
            raise SqlError(*explain(e, s))
        if cur.description is None:
            raise SqlError("That statement returned no rows - only a SELECT can be run here.")
        names = [d[0] for d in cur.description]
        conv = _converters(cur.description, date_format)
        buf = io.BytesIO()
        if bom and not preview_only:
            buf.write(b"\xef\xbb\xbf")
        sio = io.StringIO()
        w = csv.writer(sio, lineterminator="\r\n")
        w.writerow(names)
        n, preview, truncated = 0, [], False
        while n < cap:
            if job is not None:
                job.check()
            try:
                rows = cur.fetchmany(min(int(chunk), cap - n))
            except pyodbc.Error as e:
                what, hint = explain(e, s)
                raise SqlError(f"{what} (after {n:,} rows)", hint)
            if not rows:
                break
            for r in rows:
                row = list(r)
                for i, f in conv:
                    row[i] = f(row[i])
                w.writerow(row)
                if len(preview) < preview_rows:
                    preview.append(["" if v is None else v for v in row])
            n += len(rows)
            if not preview_only:
                buf.write(sio.getvalue().encode("utf-8"))
                sio.seek(0)
                sio.truncate(0)
            if progress:
                progress(n, time.time() - t0)
        if n >= cap:                                             # hit the cap: is there more?
            try:
                truncated = bool(cur.fetchmany(1))
            except pyodbc.Error:
                truncated = False
        if preview_only:
            buf.write(sio.getvalue().encode("utf-8"))
        return {"csv": b"" if preview_only else buf.getvalue(), "rows": n, "columns": len(names), "names": names, "seconds": round(time.time() - t0, 1), "truncated": truncated,
                "preview": preview, "size": len(buf.getvalue()) if not preview_only else 0, "started": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "preview_only": bool(preview_only),
                "numeric": [i for i, d in enumerate(cur.description) if d[1] in (int, float, decimal.Decimal)]}
    finally:
        try:
            cn.close()
        except Exception:
            pass


class Job(threading.Thread):
    """run_query on a thread of its own, so the page can show how far it is and stop it. Afterwards either .result or .error is set."""

    def __init__(self, *args, **kw):
        super().__init__(daemon=True)
        self.args, self.kw, self.cursor, self.stopped, self.stage, self.rows, self.result, self.error, self.t0 = args, kw, None, False, "Signing in", 0, None, None, time.time()

    def check(self):
        if self.stopped:
            raise SqlError("Stopped.")

    def _progress(self, n, _t):
        self.rows, self.stage = n, "Reading rows"

    def run(self):
        try:
            self.result = run_query(*self.args, **self.kw, progress=self._progress, job=self)
        except Exception as e:  # noqa: BLE001
            self.error = SqlError("Stopped.") if self.stopped else e if isinstance(e, SqlError) else SqlError(*explain(e, self.args[0]))
        finally:
            self.cursor = None

    def stop(self):
        self.stopped = True
        try:
            if self.cursor is not None:
                self.cursor.cancel()
        except Exception:  # noqa: BLE001
            pass


# ----------------------------------------------------------------------------------------------------------------------
# saved extracts (compressed CSV + a small JSON about it, next to the library)
# ----------------------------------------------------------------------------------------------------------------------
def _xdir(folder) -> Path:
    return Path(folder) / "sql_extracts"


def _xfile(folder, xid: str, ext: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_\-]+", xid or ""):
        raise SqlError("That is not a saved extract.")
    return _xdir(folder) / f"{xid}.{ext}"


def save_extract(folder, name: str, res: dict) -> str:
    """Keep a result. The file is written first and the description last, so a half-written one is never listed. -> its id"""
    name = (name or "").strip()[:80] or "SQL extract"
    base = f"{dt.datetime.now():%Y%m%d_%H%M%S}_{re.sub(r'[^A-Za-z0-9]+', '_', name).strip('_')[:50] or 'extract'}"
    try:
        _xdir(folder).mkdir(parents=True, exist_ok=True)
        xid, k = base, 2
        while _xfile(folder, xid, "json").exists():
            xid, k = f"{base}_{k}", k + 1
        meta = {**{k: v for k, v in res.items() if k != "csv"}, "id": xid, "name": name}
        for ext, data in (("csv.gz", gzip.compress(res["csv"], 4)), ("json", json.dumps(meta, default=str).encode("utf-8"))):
            tmp = _xfile(folder, xid, ext + ".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, _xfile(folder, xid, ext))
        return xid
    except OSError as e:
        raise SqlError(f"Could not save it: {e.strerror or e}.", "The app's folder may be full or read-only. Download the file instead.")


def list_extracts(folder) -> list:
    """What is kept, newest first."""
    out = []
    for f in sorted(_xdir(folder).glob("*.json"), reverse=True) if _xdir(folder).exists() else []:
        try:
            m = json.loads(f.read_text(encoding="utf-8"))
            gz = _xfile(folder, f.stem, "csv.gz")
            if gz.exists() and isinstance(m, dict):
                out.append({**m, "id": f.stem, "disk": gz.stat().st_size})
        except (OSError, ValueError, SqlError):
            pass
    return out


def read_extract(folder, xid: str) -> dict:
    try:
        return {**json.loads(_xfile(folder, xid, "json").read_text(encoding="utf-8")), "csv": gzip.decompress(_xfile(folder, xid, "csv.gz").read_bytes())}
    except (OSError, ValueError, EOFError) as e:
        raise SqlError("That saved extract cannot be opened any more.", str(e))


def delete_extract(folder, xid: str) -> None:
    for ext in ("json", "csv.gz"):
        _xfile(folder, xid, ext).unlink(missing_ok=True)


def default_file_name(sql: str, rows: int = 0) -> str:
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M")
    m = re.search(r"\bFROM\s+(?:\[?\w+\]?\.)*\[?(\w+)\]?", _COMMENT.sub(" ", sql or ""), re.I)       # comments out, but [names] kept: the view's name is what we want
    base = re.sub(r"[^A-Za-z0-9]+", "_", m.group(1)).strip("_") if m else "extract"
    return f"{base}_{stamp}.csv"


# ----------------------------------------------------------------------------------------------------------------------
# saved queries (JSON next to the library; never holds a password)
# ----------------------------------------------------------------------------------------------------------------------
def _qfile(folder) -> Path:
    return Path(folder) / "sql_queries.json"


def load_saved(folder) -> dict:
    try:
        f = _qfile(folder)
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    except Exception:
        return {}


def save_query(folder, name: str, sql: str) -> None:
    name = (name or "").strip()
    if not name:
        raise SqlError("Give the query a name.")
    ok, msg = check_sql(sql)
    if not ok:
        raise SqlError(msg)
    d = load_saved(folder)
    d[name] = {"sql": sql, "saved": dt.datetime.now().strftime("%Y-%m-%d %H:%M")}
    tmp = _qfile(folder).with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, _qfile(folder))


def delete_query(folder, name: str) -> None:
    d = load_saved(folder)
    if name in d:
        d.pop(name)
        tmp = _qfile(folder).with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, _qfile(folder))
