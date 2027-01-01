# workbench_data

Small tools for the workbench Postgres databases.

- `table_counts.py`: every table with its row count.
- `export_to_s3.py`: every table exported to S3 as Parquet and CSV.
- `schema_dump.py`: the schema of each database written to `schema/<db>.md`.
- `defect_breakup.py`: workbench defects split into parent and child, with each vendor defect id, saved to S3.
- `dl_workbench_map.py`: the NHAI Datalake (DL) defect dump mapped to the workbench parent / child defects.
- `dl_push.py`: pushes the mapped line parents / children into the DHMS Postgres tables.
- `dl_analysis/`: the profiling scripts behind that mapping (counts only, no raw rows).

## Setup

```
pip install -r requirements.txt
cp .env.example .env   # then fill in the credentials and S3_ROOT
```

## Table counts

```
python table_counts.py              # databases listed in DB_NAMES
python table_counts.py db_a db_b    # or name them on the command line
```

## Schema

```
python schema_dump.py                       # databases in DB_NAMES -> schema/<db>.md
python schema_dump.py --samples 0           # without sample rows
python schema_dump.py --find vendor,parent  # other words to search for
```

Per table: row count, columns (type, nullable, default, comment), primary key, foreign keys both ways,
unique / check rules, the keys found inside JSON columns, and 3 sample rows. At the top: every column or
JSON key whose name contains vendor, parent, child, source, external, ref, original, link or master.
`schema/` is git-ignored: the sample rows hold real data, including names.

## Defect breakup (parent / child / vendor defect id)

```
python defect_breakup.py              # databases in DB_NAMES -> S3
python defect_breakup.py --local out  # to a local folder instead (to test)
```

Saved to S3 like the tables, as `defect_breakup.parquet` / `.csv`:

```
workbench/year=2026/month=11/day=26/<database>/defect_breakup.parquet   (+ .csv)
workbench/latest/<database>/defect_breakup.parquet                      (+ .csv)
```

`export_to_s3.py` writes the same file with every export, so running the export is enough.

One row per vendor defect. How the workbench stores defects:

- `workbench_defects` holds the parents; `workbench_defect_children.parent_id` points to them.
- **grouped** parent (`PAR-…`): made in the workbench from several vendor defects. Each child row has the
  vendor id (`vendor_defect_id`), its `position` and `is_middle`.
- **single** parent (`<vendor defect id>_<survey id>`): one vendor defect. The vendor id is the `defect_id`
  without the `_<survey id>` ending.
- vendor name: `workbench_runs.record -> meta -> vendor` (or `workbench_run_status.status -> vendor`),
  run id `<upc>__W<survey week>`.

Columns: parent_defect_id, parent_kind, child_count, child_position, child_is_middle, child_id,
vendor_defect_id, vendor_id_from, vendor, survey_id, upc, survey week/date, defect type, category, severity,
status, side, road part, lane, chainages, lat/lon, confidence, first detected date, the parent's type and
chainages, image url, reviewer, pushed at. A summary is printed on screen.

## Export to S3

```
python export_to_s3.py                       # databases in DB_NAMES, today's date (UTC)
python export_to_s3.py db_a                  # one database
python export_to_s3.py --date 2026-11-16     # write into another day's folder
python export_to_s3.py --local out           # write to ./out instead of S3 (to test)
```

Files, under `S3_ROOT`:

```
workbench/year=2026/month=11/day=26/<database>/<schema>.<table>.parquet   (+ .csv)
workbench/latest/<database>/<schema>.<table>.parquet                      (+ .csv)
```

The dated folder is written first. `latest/<database>/` is replaced by a copy of it only when every table
of that database exported fine, so `latest/` always holds one complete export. Running twice on the same day
overwrites that day's files.

Each table is read into memory in one go, so a very large table needs a machine with enough RAM.

## DL dump -> workbench parent / child (`dl_workbench_map.py`)

Reads the newest DL dump (`DL_DUMP_PATH`, e.g. `s3://nhai-dhms-uat/data-lake-dump/Clean_RM_Dump/defect_details`)
and the workbench tables from the latest export (`WORKBENCH_PATH`, the `latest/<db>/` folder of `export_to_s3.py`).

```
python dl_workbench_map.py                 # inputs from .env, output to S3_ROOT
python dl_workbench_map.py --local out     # output to a local folder
python dl_workbench_map.py --dl data/defect_details_031226000_n.csv --workbench data --local out
```

Which rows are mapped (any status) is set in `.env`; the same setting is used for the DL dump, RMM and `check_mapping.py`:

| `ROW_FILTER` | rows |
|---|---|
| `source` (default) | every row of `MATCH_SOURCES` (default `DASHCAM`; blank = every source), with or without a vendor id |
| `vendor_id` | every row with a vendor id, whatever its source (`MATCH_SOURCES` is ignored); rows without one are left out |

Do not combine a changed `ROW_FILTER` with `dl_push.py --delete-missing`: rows the new filter leaves out count as missing.

**Defect type map (DL dump and RMM), applied before any join.** The raw dashcam name in `defect_type_clean` (e.g.
`Kerb_Faded Painting`) is looked up in the defect type map and its final defect type and asset (`Painting Issue Kerb`,
`Road Furniture`) replace the input's; case / spaces / separators are ignored. File: `DEFECT_TYPE_MAP_PATH`, default
`<S3_ROOT>/mappings/dashcam_defect_type_map.xlsx` (Excel or CSV; the sheet with a `Final Defect Type` column is read). It is
read on every run, so a new version only has to be uploaded. Rows without a raw name, or with one the map does not have,
keep their own type and asset. `summary.json` and the log show `defect_type_changed_by_map`, `defect_type_changes` and
`raw_names_not_in_defect_type_map` (names to add). The mapper stops when the file is missing or gives one name two results.
The values as received stay in `raw_payload.dl` (points) and `metadata.dl_defect_type` / `dl_asset_name` (parents).
`dl_push.py` does not change the defect type of rows already in the database.

The final defect type decides
line or point (`LINE_TYPES` in `dl_workbench_map.py`; each name counts in either column). Line types:

| line type | DL `defect_type` | or DL `defect_type_clean` |
|---|---|---|
| faded pavement marking | Pavement Marking Visibility | Pavement Marking_Faded/Non Visible |
| faded kerb painting | Painting Issue Kerb | Kerb_Faded Painting |
| shoulder vegetation growth | Shoulders Vegetation Growth (older dumps: Other) | Shoulders_Vegetation Growth |
| cracking | Cracking | Pavement_Cracking, Pavement_Alligator Cracking |

Vendor ids are compared after trimming, uppercasing and removing a trailing `_<survey id>`.

- **line parent**: a line type whose vendor id is a workbench child's `vendor_defect_id` (the DL carries one child's id,
  not the `PAR-…` id) or a `PAR-…` id, and that parent has children (one is enough). The DL row is the parent; all
  children of that parent go to the child table, also those the DL does not have.
- **line parent without a vendor id**: a line type without a vendor id is a line parent with `workbench_parent_id` empty,
  `child_count` 0, no children and `matched_via` = `no vendor id`. Its key is the Datalake id (`defect_code`). When it gets a
  vendor id later, `dl_push.py` links the same row to the workbench parent (`parents_linked_to_workbench`) and adds the children.
- **point**: every other type, with or without a vendor id. Workbench data is added when the vendor id matches
  (`raw_payload.workbench.matched_via` says how, or `no vendor id` / `vendor id not in workbench`).
- **unmatched**: line types with a vendor id but no workbench parent; not pushed for now. `reason`: `vendor id not in
  workbench`, `workbench defect has no children`, `second DL row for an already matched parent`.
- An `Other` row without `defect_type_clean` (every row without a vendor id) cannot be recognised as vegetation: point.
- Only real Datalake defect ids (`defect_code` like `D/260909/0293`, `DEFECT_CODE_REGEX`) are mapped; test rows such
  as `D/TEST/0001` are left out (`skipped_defect_code_not_real` in the summary).
- **upc_not_in_master**: points and line parents whose UPC is not in `master_upc_project` (kind, upc, defect_code,
  defect_id, vendor_defect_id, source, defect_type, defect_status, workbench_id, children). They are also in
  master_point / master_line_dl with an empty UPC id; `dl_push.py` skips them until the UPC is added to the master.

Output under `<S3_ROOT>/dl_workbench_map/<env>/year=…/month=…/day=…/` and `…/dl_workbench_map/<env>/latest/`
(Parquet and CSV, per `EXPORT_FORMATS`). Columns with no source yet are left empty. DL text values are trimmed
(leading / trailing spaces). `defect_type` = the final type of the defect type map, else the DL's;
a child takes its parent's.

Table schema: `sql/dl_workbench_map_tables.sql` (columns in the same order as the output files). Defect type and
asset name are not columns. Ids come from the environment's masters folder (`<ENV>_MASTER_PATH`): `master_defect_type` (final defect type and asset
(case / spaces / separators ignored), matched on `defect_name` and `asset_type`, else on `defect_name` alone -> `defect_type_id` = `asset_type_id` = `id`, asset name =
`asset_type`; children take the parent's) and `master_upc_project` (DL `ucc`
matched on `upc`, then `alternate_upcs` -> `nh_number`, `region_id`, `piu_id`, `state_id`, `contractor_id`, `ae_ie_id`,
`das_zone_id` only (dashcam; `nsv_zone_id` / `dams_zone_id` stay empty); `upc_id` = `id` on points). Children take the parent's UPC ids. Text values stay in `raw_payload` /
`metadata`; misses are listed in `summary.json`.

`survey_date` (parents, children, points) = the DL `defect_raised_date` (RMM `submitted_date`); a child takes its parent's.
`dl_push.py` writes it on new rows when the table has a `survey_date` column; rows already in the table are not filled.

UCC rule (DL dump and RMM): when the 11th character of the UCC is `9` it becomes `0`, the rest unchanged. The converted
value is matched with `master_upc_project` (no fallback to the original) and pushed as `upc`; the UCC as received is kept
as `ucc` in `metadata` / `raw_payload`. `summary.json` counts the rows as `ucc_9_to_0_rows`.

| file | one row per | filled |
|---|---|---|
| `master_point` | point | DL values as is (`upc` = DL `ucc`, chainages + `_m`), `defect_image` = workbench `imageUrl`; `raw_payload` = `{"defect_type", "asset_name", "dl": {DL row}, "workbench": {…}}` |
| `master_line_dl` | line parent | `upc`, `source_system`, `record_level` = PARENT, `current_status`; `workbench_parent_id`, `matched_via`, `child_count`, DL values (`dl_defect_id`, chainages, dates, …), `wb_` chainages / lat-lon / severity / image; `metadata` = `{"defect_type", "dl_defect_type", "defect_type_clean", "asset_name", "workbench": {…}}` |
| `child_line_dl` | workbench child | `parent_id` = `master_line_dl.workbench_parent_id`, `child_id`, `record_level` = CHILD, `current_status` = workbench status; `parent_dl_defect_id`, `position`, `is_middle`, `is_dl_parent_row`, `wb_` chainages / lat-lon / severity / image; `metadata` = `{"defect_type", "wb_defect_type", "asset_name", "workbench": {…}}` |
| `unmatched` | line-type DL row with a vendor id but no workbench parent | DL columns, `reason` |
| `summary.json` | | counts |

On the 03-12-2026 dump (DASHCAM): 117,511 rows -> 1,736 line parents with 1,910 children (174 from the workbench only),
40,591 line parents without a vendor id, 74,870 points, 314 unmatched line-type rows.

Still to do: final child table schema; the "Other" -> clean
(defect type, asset name) map.

The `dl_analysis/` scripts read local files from `data/` (git-ignored): run them from a folder holding
`data/defect_details_*.csv` and `data/public.workbench_defects.csv` / `public.workbench_defect_children.csv`.

## RMM input (`rmm_workbench_map.py`) - replaces the DL dump

The client's DL dump is being replaced by the RMM defects pulled from the API (`datalake_rmm_defect.csv` in the
environment's masters folder `<ENV>_MASTER_PATH`; `<ENV>_RMM_DUMP_PATH` reads it from elsewhere). `rmm_workbench_map.py` turns the RMM rows into the DL dump's columns and runs the same
mapping, writing to the same `<S3_ROOT>/dl_workbench_map/<env>/` folder, so `dl_push.py` is unchanged. Run it instead
of `dl_workbench_map.py` (not both: the last run wins `latest`).

```
python rmm_workbench_map.py                    # active environment from .env
python rmm_workbench_map.py --env dic_staging
```

- `datalake_defect_id` (D/261206/0001) = the DL dump's `defect_code`; `payload.vendorDefectID` = `vendor_defect_id`.
- One row per `datalake_defect_id` (latest `last_update_date`). `source` upper-cased (Dashcam = DASHCAM).
- Line or point by defect type, as for the DL dump. Rows without a vendor id (`payload.vendorDefectID` empty): line types are
  line parents without children, other types to `master_point` (`raw_payload.workbench.matched_via` = `no vendor id`).
- Points are synced on `defect_code`, lines on `workbench_parent_id`, children on `child_id`: the same in both inputs,
  so switching from the DL dump to RMM updates the rows already pushed instead of inserting them again.

## Check the mapping (`check_mapping.py`)

Reads the mapping output, the input file it used (from `summary.json`), the workbench and the masters, and checks row by
row: every input defect is in exactly one place (parent / point / unmatched); a parent's vendor id really is one of its
workbench children; parents are line types only and points never are; a point's workbench defect really is its vendor
id's; the reason of every unmatched row is true; each parent has exactly its workbench children; status / UPC / dates / chainages / lat-long / source equal
the input; defect type / UPC / PIU / state ids equal the masters. Prints PASS / FAIL per check with examples and a few
sample rows; exit code 1 on a failure. Reads only.

```
python rmm_workbench_map.py && python check_mapping.py --input rmm     # map, then check
python check_mapping.py --input dl --env dic_staging
```

## DL dump: today vs yesterday (`dl_dump_diff.py`)

Compares the two newest DL dumps under `DL_DUMP_PATH` (by S3 LastModified), all sources, and writes an Excel to
`<S3_ROOT>/dl_dump_diff/year=…/month=…/day=…/dl_dump_diff_<today>_vs_<yesterday>.xlsx` (+ `dl_dump_diff/latest/`).

```
python dl_dump_diff.py                                    # newest vs second newest
python dl_dump_diff.py --today <file> --yesterday <file>  # two given files
python dl_dump_diff.py --local out                        # to a local folder (test)
```

Per defect (`defect_code`; the same comparison on `defect_id` is in the summary to cross-check): **INSERT** (only
today), **DELETE** (only yesterday), **UPDATE** (`defect_status` / `atr_status` / `defect_closed_date` changed),
**UNCHANGED**. Sheets: **Summary** (files, CDC counts per key, per source, status changes, key check), **Changes**
(INSERT / UPDATE / DELETE rows with the previous status values), **Snapshot** (every defect of both days with the CDC
applied: today's record, or yesterday's for DELETE; split over more sheets above Excel's row limit). Link columns
(image / photo / url …) are left out. The snapshot is also written as Parquet. Needs `xlsxwriter` (requirements.txt).

## Environments (uat / staging / dic_staging / dic_prod)

Set exactly one of `UAT` / `STAGING` / `DIC_STAGING` / `DIC_PROD` to `true` in `.env` (or pass `--env staging` for one
run). It picks the masters folder (`<ENV>_MASTER_PATH`, see below), the output folder `<S3_ROOT>/dl_workbench_map/<env>/` and, for
`dl_push.py`, the database `<ENV>_DB_HOST / _PORT / _NAME / _USER / _PASSWORD`. Each environment's masters have their own
ids, so map and push with the same environment.

| Environment | `<ENV>_MASTER_PATH` (masters and, for RMM, `datalake_rmm_defect.csv`) |
|---|---|
| uat | `s3://dhms-new-stgae/NSV/DHMS/uat/Latest/` |
| staging | `s3://dhms-new-stgae/NSV/DHMS/Staging/Latest/` |
| dic_staging | `s3://dhms-new-stgae/NSV/DHMS/DIC_Staging/Latest/` |
| dic_prod | `s3://dhms-new-stgae/DHMS/DIC/PROD/Latest/` |

An old `.env` with only `MASTER_PATH=…/{env}/Latest/` still works for an environment without its own setting.

## Push to DHMS Postgres (`dl_push.py`) - daily upsert

Syncs `master_line_dl`, `child_line_dl` and `master_point` from `<S3_ROOT>/dl_workbench_map/<env>/latest/` (or `--from <folder>`) into
the active environment's database (`<ENV>_DB_*` in `.env`), comparing with the rows already in the database.

```
python dl_push.py                    # dry run: everything inside a transaction, then rolled back
python dl_push.py --apply            # write
python dl_push.py --apply --no-points  # lines and children only
python dl_push.py --apply --delete-missing  # old full sync: rows missing from the file are marked deleted
```

- Keys: `master_line_dl.workbench_parent_id`, `child_line_dl.child_id`, `master_point.defect_code` (D/261206/0001).
- `master_point` also holds other sources: only rows whose `source_system` is one of ours (the sources in today's
  output, e.g. DASHCAM) are compared, updated or marked deleted. For points `defect_status`, `atr_status`,
  `defect_closed_date` and `atr_image` are compared and updated.
- Lines and children are inserted with `is_breached = true`.
- New (not in the table) -> inserted. Only parents whose UPC is in `master_upc_project`, and their children.
- In the table, status changed (`current_status`, `defect_status`, `atr_status`, `defect_closed_date`) -> updated
  (`updated_at = now()`). A row marked deleted that is back is un-deleted.
- **Newer data wins**: the source's `last_update_date` (RMM) is kept as `source_last_update` in `metadata` (lines) /
  `raw_payload` (points). A row is updated only when the incoming date is newer than the stored one
  (`*_not_updated_db_newer` counts the others). A row without a stored date (loaded from the DL dump) takes any change;
  undated data (DL dump) never overwrites a row that has a date.
- In the table, not in today's file -> **left as it is** (upsert only). RMM stops sending a defect once it is Closed and
  delivered, so a missing row does not mean deleted. A row skipped for its UPC is inserted on a later run, once the
  UPC is in `master_upc_project`.
- `--delete-missing` (only for a file that holds every defect): missing rows -> `is_deleted = true`,
  `deleted_at = now()`; a gone parent's children too. Safety: if more than `MAX_DELETE_SHARE` (default 0.2) of the
  active rows would be marked deleted, the run stops unless `--allow-mass-delete`.
- An empty table in the output (e.g. an RMM batch without line parents) is skipped.
- Only the columns the target table has (read from the database); `id` is left to the database. Columns empty in
  every row are not sent (DB default applies); a NOT NULL column without a value or default stops the run.
- Child -> parent: a numeric / uuid `child_line_dl.parent_id` gets the parent's database `id`; a text one gets the
  workbench parent id.
- Report: `reports/dl_push_<time>.json`.

