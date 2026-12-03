"""Map the NHAI Datalake (DL) defect dump to the workbench parent / child defects, by vendor defect id.

Inputs (.env, local or s3://):
    DL_DUMP_PATH        the DL dump. A file, or a prefix / glob: the newest matching file is used,
                        e.g. s3://nhai-dhms-uat/data-lake-dump/Clean_RM_Dump/defect_details
    WORKBENCH_PATH      folder with public.workbench_defects and public.workbench_defect_children
                        (.parquet preferred, else .csv), i.e. the latest/<db>/ folder of export_to_s3.py

Only DL rows with a non-blank vendor_defect_id are mapped (any source). The vendor id is compared after
trimming, uppercasing and removing a trailing _<survey id>:
    line parent  the vendor id is a workbench PAR-… id, or the vendor_defect_id of a workbench child
                 (the DL carries the first child's id), and that parent has children. The DL row is the
                 parent and keeps its DL defect_id; every workbench child of that parent is written to
                 line_children, also the children the DL does not have.
    point        the vendor id is a workbench defect without children.
    unmatched    the vendor id is not in the workbench.

Output, under S3_ROOT (or --local folder):
    <root>/dl_workbench_map/year=…/month=…/day=…/   and   <root>/dl_workbench_map/latest/
        line_parents, line_children, points, unmatched (.parquet / .csv, EXPORT_FORMATS), summary.json

Usage:
    python dl_workbench_map.py                              # paths from .env, output to S3_ROOT
    python dl_workbench_map.py --local out                  # output to a local folder
    python dl_workbench_map.py --dl <file> --workbench <folder> --local out   # local inputs too
"""

import argparse
import fnmatch
import glob
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone

import pandas as pd
from dotenv import load_dotenv

from export_to_s3 import FORMATS, make_target, write_files

load_dotenv()

OUT_DIR = "dl_workbench_map"
DATA_EXT = (".csv", ".parquet", ".xlsx", ".xls")
SURVEY_ID = os.getenv("SURVEY_ID_REGEX") or r"N/[0-9]{5}/[0-9]{5}/[A-Z]{2}_[0-9]{3}_[0-9]{6}"
SUFFIX_RE = re.compile(rf"_{SURVEY_ID}$")


# ── reading local or s3:// ───────────────────────────────────────────────────────────────────────────────
def _s3():
    import boto3
    return boto3.client("s3", region_name=os.getenv("AWS_REGION") or None)


def _split(uri):
    bucket, _, key = uri[len("s3://"):].partition("/")
    return bucket, key


def resolve_latest(path):
    """A file path stays as it is. A prefix / glob -> the newest data file it matches."""
    if path.startswith("s3://"):
        bucket, key = _split(path)
        s3 = _s3()
        if "*" not in key and not key.endswith("/"):
            try:
                s3.head_object(Bucket=bucket, Key=key)
                return path
            except Exception:
                pass
        prefix = key.split("*")[0]
        pattern = key if "*" in key else None
        objs = [o for p in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
                for o in p.get("Contents", [])
                if o["Key"].lower().endswith(DATA_EXT) and (pattern is None or fnmatch.fnmatch(o["Key"], pattern))]
        if not objs:
            sys.exit(f"No data file found under {path}")
        return f"s3://{bucket}/{max(objs, key=lambda o: o['LastModified'])['Key']}"
    if os.path.isfile(path):
        return path
    pat = path if "*" in path else (os.path.join(path, "*") if os.path.isdir(path) else path + "*")
    files = [f for f in glob.glob(pat) if f.lower().endswith(DATA_EXT)]
    if not files:
        sys.exit(f"No data file found for {path}")
    return max(files, key=os.path.getmtime)


def exists(path):
    if path.startswith("s3://"):
        bucket, key = _split(path)
        try:
            _s3().head_object(Bucket=bucket, Key=key)
            return True
        except Exception:
            return False
    return os.path.isfile(path)


def read_any(path):
    """CSV / Parquet / Excel, local or s3:// -> DataFrame of text (None for empty)."""
    print(f"  reading {path}")
    if path.startswith("s3://"):
        bucket, key = _split(path)
        with tempfile.TemporaryDirectory() as tmp:
            local = os.path.join(tmp, os.path.basename(key))
            _s3().download_file(bucket, key, local)
            return read_any_local(local)
    return read_any_local(path)


def read_any_local(path):
    p = path.lower()
    if p.endswith(".csv"):
        return pd.read_csv(path, dtype=str, keep_default_na=False, na_values=[""])
    df = pd.read_parquet(path) if p.endswith(".parquet") else pd.read_excel(path, dtype=str)
    df = df.astype(object).where(df.notna(), None)
    return df.apply(lambda c: c.map(lambda v: None if v is None else str(v)))


def read_workbench_table(folder, name):
    for ext in (".parquet", ".csv"):
        path = folder.rstrip("/\\") + ("/" if folder.startswith("s3://") else os.sep) + name + ext
        if exists(path):
            return read_any(path)
    sys.exit(f"{name}.parquet / .csv not found in {folder}")


# ── helpers ──────────────────────────────────────────────────────────────────────────────────────────────
def norm(s):
    s = s.astype("string").str.strip().str.replace(SUFFIX_RE, "", regex=True)
    return s.str.strip().str.upper()


def flatten_data(series, prefix):
    """workbench `data` JSON -> one column per top-level key (nested objects kept as JSON text)."""
    recs = series.map(lambda s: json.loads(s) if isinstance(s, str) and s.strip() else {})
    df = pd.DataFrame(
        [{k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v) for k, v in r.items()}
         for r in recs],
        index=series.index,
    )
    return df.add_prefix(prefix)


def chainage_km(s):
    """'20 + 099' -> 20.099; plain numbers are kept."""
    t = s.astype("string").str.replace(" ", "", regex=False)
    m = t.str.extract(r"^(\d+)\+(\d+(?:\.\d+)?)$")
    plus = pd.to_numeric(m[0], errors="coerce") + pd.to_numeric(m[1], errors="coerce") / 1000
    return plus.fillna(pd.to_numeric(t, errors="coerce")).round(3)


# ── mapping ──────────────────────────────────────────────────────────────────────────────────────────────
def build(dl, wd, wc, vid_col="vendor_defect_id"):
    """Returns (line_parents, line_children, points, unmatched, summary)."""
    v = dl[dl[vid_col].notna() & dl[vid_col].astype(str).str.strip().ne("")].copy()
    v["_key"] = norm(v[vid_col])
    wc = wc.copy()
    wd = wd.copy()
    wc["_key"] = norm(wc["vendor_defect_id"])
    wd["_key"] = norm(wd["defect_id"])
    wd_i = wd.set_index("defect_id")

    kids_n = wc.groupby("parent_id").size()
    has_kids = wd[wd["defect_id"].isin(kids_n.index)]
    direct = v["_key"].map(dict(zip(has_kids["_key"], has_kids["defect_id"])))
    via_child = v["_key"].map(dict(zip(wc["_key"], wc["parent_id"])))
    v["workbench_parent_id"] = direct.fillna(via_child)
    v["matched_via"] = None
    v.loc[direct.notna(), "matched_via"] = "parent id"
    v.loc[direct.isna() & via_child.notna(), "matched_via"] = "child vendor_defect_id"

    # ---- line parents (one DL row per workbench parent) ----
    parents = v[v["workbench_parent_id"].notna()].copy()
    dup = parents["workbench_parent_id"].duplicated(keep="first")
    parents = parents[~dup]

    # ---- line children: every workbench child of those parents ----
    dl_by_key = dict(zip(v["_key"], v["defect_id"]))
    ch = wc[wc["parent_id"].isin(parents["workbench_parent_id"])].copy()
    pmap = parents.set_index("workbench_parent_id")
    ch.insert(0, "parent_dl_defect_id", ch["parent_id"].map(pmap["defect_id"]))
    ch.insert(1, "parent_dl_vendor_defect_id", ch["parent_id"].map(pmap[vid_col]))
    ch = ch.rename(columns={"parent_id": "workbench_parent_id", "vendor_defect_id": "child_vendor_defect_id",
                            "created_by": "wb_created_by", "created_at": "wb_created_at"})
    ch["child_in_dl"] = ch["_key"].isin(dl_by_key.keys())
    ch["child_dl_defect_id"] = ch["_key"].map(dl_by_key)
    ch["is_dl_parent_row"] = (ch["child_dl_defect_id"] == ch["parent_dl_defect_id"]).fillna(False)
    ch["survey_id"] = ch["child_id"].str.extract(rf"_({SURVEY_ID})$")[0]
    ch["_pos"] = pd.to_numeric(ch["position"], errors="coerce")
    ch = pd.concat([ch.drop(columns=["data", "_key"]), flatten_data(ch["data"], "wb_")], axis=1)
    ch = ch.sort_values(["parent_dl_defect_id", "_pos", "child_id"]).drop(columns="_pos")

    in_dl = ch.groupby("workbench_parent_id")["child_in_dl"].sum()
    parents["child_count"] = parents["workbench_parent_id"].map(kids_n).astype(int)
    parents["children_in_dl"] = parents["workbench_parent_id"].map(in_dl).fillna(0).astype(int)
    parents["children_from_workbench_only"] = parents["child_count"] - parents["children_in_dl"]
    parents["start_chainage_km"] = chainage_km(parents["start_chainage"])
    parents["end_chainage_km"] = chainage_km(parents["end_chainage"])
    parents = pd.concat([parents.drop(columns="_key"),
                         flatten_data(parents["workbench_parent_id"].map(wd_i["data"]), "wb_parent_")], axis=1)

    # ---- points: workbench defect without children ----
    rest = v[v["workbench_parent_id"].isna()].copy()
    no_kids = wd[~wd["defect_id"].isin(kids_n.index)]
    rest["workbench_defect_id"] = rest["_key"].map(dict(zip(no_kids["_key"], no_kids["defect_id"])))
    points = rest[rest["workbench_defect_id"].notna()].copy()
    exact = points[vid_col].str.strip().str.upper() == points["workbench_defect_id"].str.upper()
    points["matched_via"] = exact.map({True: "exact", False: "without _<survey id>"})
    points["start_chainage_km"] = chainage_km(points["start_chainage"])
    points["end_chainage_km"] = chainage_km(points["end_chainage"])
    points = pd.concat([points.drop(columns=["_key", "workbench_parent_id"]),
                        flatten_data(points["workbench_defect_id"].map(wd_i["data"]), "wb_")], axis=1)

    # ---- unmatched ----
    unmatched = v[~v.index.isin(parents.index) & ~v.index.isin(points.index)].copy()
    unmatched["reason"] = "vendor id not in workbench"
    unmatched.loc[unmatched["workbench_parent_id"].notna(), "reason"] = "second DL row for an already matched parent"
    unmatched = unmatched.drop(columns=["_key", "workbench_parent_id", "matched_via"])

    by_src = lambda df: df["source"].fillna("<blank>").value_counts().to_dict()
    summary = {
        "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "dl_rows": int(len(dl)),
        "dl_rows_with_vendor_id": int(len(v)),
        "line_parents": int(len(parents)),
        "line_parents_by_source": by_src(parents),
        "line_parents_matched_via": parents["matched_via"].value_counts().to_dict(),
        "line_children": int(len(ch)),
        "line_children_in_dl": int(ch["child_in_dl"].sum()),
        "line_children_from_workbench_only": int((~ch["child_in_dl"]).sum()),
        "parents_by_child_count": {str(k): int(n) for k, n in parents["child_count"].value_counts().sort_index().items()},
        "points": int(len(points)),
        "points_by_source": by_src(points),
        "points_matched_via": points["matched_via"].value_counts().to_dict(),
        "unmatched": int(len(unmatched)),
        "unmatched_by_source": by_src(unmatched),
        "unmatched_by_reason": unmatched["reason"].value_counts().to_dict(),
        "check_parents_points_unmatched": int(len(parents) + len(points) + len(unmatched)),
        "parents_by_defect_type_clean": parents["defect_type_clean"].fillna("<blank>").value_counts().to_dict(),
        "points_by_defect_type_clean": points["defect_type_clean"].fillna("<blank>").value_counts().to_dict(),
    }
    return parents, ch, points, unmatched, summary


# ── main ─────────────────────────────────────────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(description="Map the DL defect dump to workbench parent / child defects")
    ap.add_argument("--dl", help="DL dump file / prefix / glob (default: DL_DUMP_PATH in .env)")
    ap.add_argument("--workbench", help="Folder with the workbench tables (default: WORKBENCH_PATH in .env)")
    ap.add_argument("--date", help="Output folder date YYYY-MM-DD (default: today, UTC)")
    ap.add_argument("--local", help="Write into this local folder instead of S3_ROOT (for testing)")
    a = ap.parse_args()

    dl_path = a.dl or os.getenv("DL_DUMP_PATH", "").strip()
    wb_path = a.workbench or os.getenv("WORKBENCH_PATH", "").strip()
    if not dl_path or not wb_path:
        sys.exit("Set DL_DUMP_PATH and WORKBENCH_PATH in .env (or pass --dl / --workbench).")
    vid_col = os.getenv("DL_VENDOR_ID_COLUMN", "").strip() or "vendor_defect_id"

    target = make_target(a.local)
    d = datetime.fromisoformat(a.date).date() if a.date else datetime.now(timezone.utc).date()
    day_parts = (OUT_DIR, f"year={d.year}", f"month={d.month:02d}", f"day={d.day:02d}")
    latest = (OUT_DIR, "latest")

    dl_file = resolve_latest(dl_path)
    dl = read_any(dl_file)
    wd = read_workbench_table(wb_path, "public.workbench_defects")
    wc = read_workbench_table(wb_path, "public.workbench_defect_children")
    if vid_col not in dl.columns:
        sys.exit(f"Column {vid_col!r} not in the DL dump (set DL_VENDOR_ID_COLUMN). Columns: {list(dl.columns)}")

    parents, ch, points, unmatched, summary = build(dl, wd, wc, vid_col)
    summary = {"dl_file": dl_file, "workbench_path": wb_path, **summary}

    with tempfile.TemporaryDirectory() as tmp:
        for name, df in [("line_parents", parents), ("line_children", ch), ("points", points),
                         ("unmatched", unmatched)]:
            for f in write_files(df, tmp, name):
                target.upload(os.path.join(tmp, f), *day_parts, f)
                os.remove(os.path.join(tmp, f))
        sp = os.path.join(tmp, "summary.json")
        with open(sp, "w", encoding="utf-8") as fh:
            json.dump(summary, fh, indent=2)
        target.upload(sp, *day_parts, "summary.json")
    target.replace_folder(day_parts, latest)

    show = ["dl_file", "dl_rows", "dl_rows_with_vendor_id", "line_parents", "line_parents_by_source",
            "line_children", "line_children_from_workbench_only", "points", "points_by_source", "unmatched",
            "unmatched_by_source", "check_parents_points_unmatched"]
    print(json.dumps({k: summary[k] for k in show}, indent=2))
    print(f"Formats {', '.join(FORMATS)}\n  written to {target.show(*day_parts)}\n  latest     {target.show(*latest)}")


if __name__ == "__main__":
    main()
