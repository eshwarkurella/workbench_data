# workbench_data

Small tools for the workbench Postgres databases.

- `table_counts.py`: every table with its row count.
- `export_to_s3.py`: every table exported to S3 as Parquet and CSV.
- `schema_dump.py`: the schema of each database written to `schema/<db>.md`.
- `defect_breakup.py`: workbench defects split into parent and child, with each vendor defect id, saved to S3.
- `dl_workbench_map.py`: the NHAI Datalake (DL) defect dump mapped to the workbench parent / child defects.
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

Mapped: DL rows of `MATCH_SOURCES` (default `DASHCAM`; blank = every source) with a non-blank
`vendor_defect_id`. Ids are compared after trimming, uppercasing and removing a trailing `_<survey id>`.

- **line parent**: the vendor id is a workbench child's `vendor_defect_id` (the DL carries one child's id, not the
  `PAR-…` id) or a `PAR-…` id, and that parent has children. The DL row is the parent; all children of that parent
  go to the child table, also those the DL does not have.
- **point**: the vendor id is a workbench defect without children (`<vendor id>_<survey id>`).
- **unmatched**: the vendor id is not in the workbench.

Output under `<S3_ROOT>/dl_workbench_map/year=…/month=…/day=…/` and `…/dl_workbench_map/latest/`
(Parquet and CSV, per `EXPORT_FORMATS`). Columns with no source yet are left empty. DL text values are trimmed
(leading / trailing spaces). `defect_type` = DL `defect_type_clean` when present, else DL `defect_type`; on a child,
its own workbench `defectType` (else the parent's). The DL `defect_type` stays in `raw_payload` (points) and
`dl_defect_type` (parents).

| file | one row per | filled |
|---|---|---|
| `master_point` | point | master point columns only. `defect_type`, `source_system`, `defect_id`, `defect_code`, `ro`, `piu`, `state`, lat/long, chainages (+ `_m`), dates, `atr_status`, `asset_name`, `defect_status` from the DL as is; `upc` = DL `ucc`; `defect_image` = workbench `imageUrl`; `raw_payload` = JSON `{"dl": <DL row>, "workbench": <defect id, matched_via, workbench data>}` |
| `master_line_dl` | line parent | `upc` (DL `ucc`), `defect_type`, `source_system`, `record_level` = PARENT, `current_status` (DL `defect_status`); then extra columns: `workbench_parent_id`, `matched_via`, `child_count`, `children_in_dl`, `children_from_workbench_only`, DL values (`dl_defect_id`, `defect_code`, `vendor_defect_id`, chainages as in the DL, dates, …) and `wb_*` workbench parent values (`wb_start_chainage`, `wb_end_chainage`, `wb_*_chainage_m`, severity, side, …) |
| `master_line_dl_child` | workbench child | `parent_id` = workbench parent id (= `workbench_parent_id` in `master_line_dl`), `child_id`, `upc` / `defect_type` / `source_system` of the parent, `record_level` = CHILD, `current_status` = workbench child status; extra: `parent_dl_defect_id`, `position`, `is_middle`, `child_vendor_defect_id`, `child_in_dl`, `is_dl_parent_row`, `survey_id`, `wb_*` child values |
| `unmatched` | DL row not found | DL columns, `reason` |
| `summary.json` | | counts |

On the 03-12-2026 dump (DASHCAM): 4,816 rows with a vendor id -> 1,736 line parents with 1,910 children (174 from
the workbench only), 2,197 points, 883 unmatched. With `MATCH_SOURCES=` blank: 5,574 rows -> 2,039 / 2,291 / 2,650 / 885.

Still to do: final child table schema; rows without a vendor id (pass-through); the "Other" -> clean
(defect type, asset name) map.

The `dl_analysis/` scripts read local files from `data/` (git-ignored): run them from a folder holding
`data/defect_details_*.csv` and `data/public.workbench_defects.csv` / `public.workbench_defect_children.csv`.
