# RMS Cleansing

One Streamlit app, deployed once on Posit Connect:

| Page | What it does |
|---|---|
| **1 Upload ... 4 Export** | Raw SOV -> column mapping -> cleansed, RMS-ready LOC and ACC files (rebuild of the Excel/VBA Cleansing Tool) |
| **AmTrust EDW** | The quarterly EDW rollup -> RMS LOC, ACC and summary files (.txt or .csv), with lookups, checks, reconciliation and the QA workbook |
| **Exposure** | The Property exposure dashboard: map (Uber H3), hazards, accumulation, data quality, UW actions, explore, and **Compare** two extracts month on month. Takes the full EDW extract or the condensed rollup. See [EDW_EXPOSURE.md](EDW_EXPOSURE.md) |
| **SQL extract** | A read-only query on the EDW server: download Excel or CSV, keep the result in the app (`STORE_DIR/sql_extracts`), or open it in Exposure or AmTrust EDW |
| Rules, Instructions, Library | Account rules, help, and the shared library |

## Run it

```
pip install -r requirements.txt
streamlit run app.py
```

## Deploy on Posit Connect

1. Commit the changes. After any change to the files listed in `make_manifest.py`, run `python make_manifest.py` and commit the new `manifest.json`.
2. Connect redeploys a Git-backed content item from `main` by itself, or you can use the content item's update option to deploy straight away.
3. Content Vars:
   - `STORE_DIR`: a folder that survives restarts. It holds the library, the EDW lookups and the Exposure page's saved extracts (the monthly history used by Compare).
   - `EDW_SQL_SERVER`: the database server's **full** name, with the domain (SQL extract page). Optional: `EDW_SQL_DATABASE`, `EDW_SQL_PORT`.
   - Optional: `LI_API_KEY`, `RMS_HOST`, `SSL_VERIFY=0` for the geocoder.

These files must sit next to `app.py`: `edw_transform_v3_1_0.py`, `edw_dashboard_v3_1_0.py`, `edw_exposure.py`, `edw_exposure_ui.py`, `edw_geo.npz` and `static/` (the dashboard fonts; `.streamlit/config.toml` turns on static serving).

### SQL extract on Posit Connect

It uses Posit's `SQLServer` driver and signs in with Windows (Kerberos) as a service account. IT has to do two things once, for this content:

1. configure the content for Kerberos so that it can connect to SQL (its name must be in small letters with hyphens only);
2. give the service account read access to the database.

Then press **Test the connection** on the page: it stops at the first step that fails and says what to ask for. Everyone who can open the app reads the database with that account.

## Tests

```
pytest -q tests/        # set EDW_SAMPLE / EDW_SYNTH / EDW_PRIOR / EDW_ROLLUP_PRIOR to your test files; tools/ builds synthetic ones
```
