"""Map the RMM defects pulled from the API (datalake_rmm_defect.csv) to workbench parent / child defects.

This replaces the DL dump the client used to upload: the RMM rows are turned into the DL dump's columns and
then go through exactly the same mapping as dl_workbench_map.py (vendor defect id -> workbench parent / child /
point, masters, outputs). The output goes to the same folder, <S3_ROOT>/dl_workbench_map/<env>/, so dl_push.py
pushes it unchanged. Run this OR dl_workbench_map.py for an environment, not both (the last run wins `latest`).

    python rmm_workbench_map.py                       # input: <ENV>_MASTER_PATH/datalake_rmm_defect.csv (.env)
    python rmm_workbench_map.py --env dic_staging     # another environment for this run
    python rmm_workbench_map.py --dl path/to/datalake_rmm_defect.csv --local out   # local test

RMM -> DL columns
    datalake_defect_id            -> defect_id and defect_code (D/261206/0001; the DL dump's defect_code)
    payload.vendorDefectID        -> vendor_defect_id (matched to the workbench)
    payload.surveyID              -> survey_id
    payload.defectType_Clean      -> defect_type_clean
    upc -> ucc, asset_type -> asset_name, source -> source (upper case: Dashcam = DASHCAM)
    rmm_status -> defect_status, rmm_stage -> atr_status
    submitted_date -> defect_raised_date, closure_date -> defect_closed_date
    defect_type, ro, piu, latitude, longitude, start_chainage, end_chainage -> same names
    defect_photos (first link) -> defect_image, atr_details (first link) -> atr_image
    other RMM columns (id, defect_case_id, due_date, lane, side, ...) are kept with the row (points: raw_payload)
When a datalake_defect_id appears more than once, the row with the latest last_update_date is used.
Line or point is decided by the defect type, as in dl_workbench_map.py. Rows without a vendor id
(payload.vendorDefectID empty): line types are line parents without children, other types to master_point as they are
(raw_payload.workbench.matched_via = 'no vendor id').
"""

import ast
import json
import re

import pandas as pd

import dl_workbench_map

RENAME = {
    "upc": "ucc", "asset_type": "asset_name", "rmm_status": "defect_status", "rmm_stage": "atr_status",
    "submitted_date": "defect_raised_date", "closure_date": "defect_closed_date",
}
FROM_PAYLOAD = {"vendorDefectID": "vendor_defect_id", "surveyID": "survey_id", "defectType_Clean": "defect_type_clean"}
DL_COLUMNS = ["defect_id", "defect_code", "vendor_defect_id", "survey_id", "defect_type_clean", "ro", "piu", "state",
              "ucc", "latitude", "longitude", "start_chainage", "end_chainage", "defect_raised_date",
              "defect_closed_date", "defect_status", "atr_status", "defect_type", "source", "asset_name"]


def parse(s):
    """payload / defect_photos / atr_details: JSON or a Python dict / list as text ({'a': None})."""
    if s is None or (isinstance(s, float) and pd.isna(s)) or str(s).strip() == "":
        return {}
    for f in (json.loads, ast.literal_eval):
        try:
            return f(str(s))
        except (ValueError, SyntaxError):
            pass
    return {}


def first_link(s):
    m = re.search(r"https?://[^\s'\",\]}]+", str(s or ""))
    return m.group(0) if m else None


def rmm_to_dl(r):
    r = r.copy()
    r.columns = [re.sub(r"[^0-9a-z]+", "_", str(c).strip().lower()).strip("_") for c in r.columns]
    if "datalake_defect_id" not in r.columns:
        raise SystemExit(f"datalake_defect_id not in the RMM file. Columns: {list(r.columns)}")
    # one row per defect: the latest update
    if "last_update_date" in r.columns:
        r = r.assign(_t=pd.to_datetime(r["last_update_date"], errors="coerce", utc=True)) \
             .sort_values("_t", na_position="first").drop(columns="_t")
    r = r.drop_duplicates("datalake_defect_id", keep="last")

    pl = r["payload"].map(parse) if "payload" in r.columns else pd.Series([{}] * len(r), index=r.index)
    out = r.rename(columns=RENAME)
    out["defect_id"] = r["datalake_defect_id"]
    out["defect_code"] = r["datalake_defect_id"]
    for k, c in FROM_PAYLOAD.items():
        out[c] = pl.map(lambda d: (d or {}).get(k) if isinstance(d, dict) else None)
    out["source"] = out["source"].map(lambda s: s.strip().upper() if isinstance(s, str) else s)
    out["defect_image"] = r["defect_photos"].map(first_link) if "defect_photos" in r.columns else None
    out["atr_image"] = r["atr_details"].map(first_link) if "atr_details" in r.columns else None
    for c in DL_COLUMNS:
        if c not in out.columns:
            out[c] = None
    # values as text (None when empty), like the DL dump
    out = out.astype(object).where(out.notna(), None)
    out = out.apply(lambda col: col.map(lambda x: x if x is None or isinstance(x, str) else str(x)))
    extra = [c for c in out.columns if c not in DL_COLUMNS and c not in ("datalake_defect_id", "payload")]
    print(f"  RMM rows: {len(r):,} (one per datalake_defect_id), with a vendor id: "
          f"{out['vendor_defect_id'].notna().sum():,}")
    return out[DL_COLUMNS + extra].reset_index(drop=True)


if __name__ == "__main__":
    dl_workbench_map.main(name="RMM", path_setting="RMM_DUMP_PATH", to_dl=rmm_to_dl,
                          in_masters="datalake_rmm_defect.csv")
