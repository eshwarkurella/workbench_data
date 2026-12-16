"""Compare today's DL dump with yesterday's (all sources): new, gone and changed defects -> Excel.

The two newest files under DL_DUMP_PATH (by S3 LastModified / file time) are today and yesterday, unless given.

    python dl_dump_diff.py                                   # newest vs second newest under DL_DUMP_PATH
    python dl_dump_diff.py --today <file> --yesterday <file> # two given files
    python dl_dump_diff.py --local out                       # write to ./out instead of S3_ROOT (to test)

CDC per defect (key: defect_code; the same comparison on defect_id is shown in the summary):
    INSERT     in today's dump, not yesterday's
    DELETE     in yesterday's dump, not today's
    UPDATE     in both, defect_status / atr_status / defect_closed_date changed
    UNCHANGED  in both, those three columns the same

Excel (<S3_ROOT>/dl_dump_diff/year=/month=/day=/ and dl_dump_diff/latest/):
    Summary    files, key check, CDC counts per key, per source, status changes, changed columns
    Changes    INSERT / UPDATE / DELETE rows only (with the previous status values)
    Snapshot   every defect of both days, CDC applied: today's record, or yesterday's for DELETE
               (split into Snapshot_2, ... above Excel's row limit)
Columns holding links (image / photo / url ...) are left out. A Parquet copy of the snapshot is written too.
"""

import argparse
import fnmatch
import glob
import io
import os
import re
import sys
from datetime import datetime, timezone

import pandas as pd
from dotenv import load_dotenv

load_dotenv()

import dl_workbench_map as m  # noqa: E402
from export_to_s3 import make_target  # noqa: E402

STATUS_COLS = ["defect_status", "atr_status", "defect_closed_date"]
KEYS = ["defect_code", "defect_id"]
OUT_DIR = "dl_dump_diff"
CDC_ORDER = ["INSERT", "UPDATE", "DELETE", "UNCHANGED"]
EXCEL_ROWS = 1_000_000  # per sheet (Excel's limit is 1,048,576)
URL_NAME = re.compile(r"image|photo|url|link|media", re.I)


# ── input ────────────────────────────────────────────────────────────────────────────────────────────────
def list_dumps(path):
    """Data files under a prefix / glob / folder, oldest -> newest: [(path, last modified)]."""
    if path.startswith("s3://"):
        bucket, key = m._split(path)
        prefix, pattern = key.split("*")[0], (key if "*" in key else None)
        objs = [o for p in m._s3().get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
                for o in p.get("Contents", [])
                if o["Key"].lower().endswith(m.DATA_EXT) and (pattern is None or fnmatch.fnmatch(o["Key"], pattern))]
        return [(f"s3://{bucket}/{o['Key']}", o["LastModified"]) for o in sorted(objs, key=lambda o: o["LastModified"])]
    pat = path if "*" in path else (os.path.join(path, "*") if os.path.isdir(path) else path + "*")
    files = sorted((f for f in glob.glob(pat) if f.lower().endswith(m.DATA_EXT)), key=os.path.getmtime)
    return [(f, datetime.fromtimestamp(os.path.getmtime(f), timezone.utc)) for f in files]


def modified(path):
    if path.startswith("s3://"):
        bucket, key = m._split(path)
        return m._s3().head_object(Bucket=bucket, Key=key)["LastModified"]
    return datetime.fromtimestamp(os.path.getmtime(path), timezone.utc)


def read_dump(path):
    """A dump as text columns (pyarrow strings: much less memory), names in snake_case, values trimmed."""
    print(f"  reading {path}")
    src = path
    if path.startswith("s3://"):  # streamed from S3: nothing is written to disk (the dumps are ~600 MB each)
        bucket, key = m._split(path)
        body = m._s3().get_object(Bucket=bucket, Key=key)["Body"]
        src = body if path.lower().endswith(".csv") else io.BytesIO(body.read())
    if path.lower().endswith(".csv"):
        df = pd.read_csv(src, dtype="string[pyarrow]", keep_default_na=False, na_values=[""])
    elif path.lower().endswith(".parquet"):
        df = pd.read_parquet(src).astype("string[pyarrow]")
    else:
        df = pd.read_excel(src, dtype=str).astype("string[pyarrow]")
    df.columns = [re.sub(r"[^0-9a-z]+", "_", str(c).strip().lower()).strip("_") for c in df.columns]
    for c in df.columns:
        df[c] = df[c].str.strip().replace("", pd.NA)
    return df


def url_columns(df):
    """Columns named like images / links, or whose values are mostly links."""
    out = []
    for c in df.columns:
        sample = df[c].dropna().head(5000)
        if URL_NAME.search(c) or (len(sample) and sample.str.contains(r"https?://", regex=True).mean() > 0.2):
            out.append(c)
    return out


# ── compare ──────────────────────────────────────────────────────────────────────────────────────────────
def norm(s):
    return s.fillna("").str.lower()


def key_check(name, df):
    rows = []
    for k in KEYS:
        if k in df:
            v = df[k]
            rows.append({"file": name, "key": k, "rows": len(df), "blank": int(v.isna().sum()),
                         "distinct": int(v.nunique()), "rows_with_duplicate_key": int(v.duplicated(keep=False).sum())})
    return rows


def diff(y, t, key):
    """One row per key of both days: key, cdc, changed_columns, source, prev / new status values."""
    cols = [key, "source"] + [c for c in STATUS_COLS if c in y and c in t]
    a = y.loc[y[key].notna(), cols].drop_duplicates(key, keep="last")
    b = t.loc[t[key].notna(), cols].drop_duplicates(key, keep="last")
    j = a.merge(b, on=key, how="outer", suffixes=("_y", "_t"), indicator=True)
    st = [c for c in STATUS_COLS if c in y and c in t]
    changed = pd.DataFrame({c: (norm(j[f"{c}_y"]) != norm(j[f"{c}_t"])).to_numpy(dtype=bool) for c in st}, index=j.index)
    both = j["_merge"].eq("both")
    j["cdc"] = "UNCHANGED"
    j.loc[j["_merge"].eq("right_only"), "cdc"] = "INSERT"
    j.loc[j["_merge"].eq("left_only"), "cdc"] = "DELETE"
    j.loc[both & changed.any(axis=1), "cdc"] = "UPDATE"
    j["changed_columns"] = changed.apply(lambda r: ", ".join(c for c in st if r[c]), axis=1).where(j["cdc"].eq("UPDATE"), "")
    j["source"] = j["source_t"].fillna(j["source_y"])
    return j.drop(columns=["_merge"]), changed & both.to_numpy()[:, None]


def cdc_counts(j):
    return j["cdc"].value_counts().reindex(CDC_ORDER, fill_value=0)


def by_source(j):
    g = pd.crosstab(j["source"].fillna("<blank>"), j["cdc"]).reindex(columns=CDC_ORDER, fill_value=0)
    g.insert(0, "yesterday", g["UPDATE"] + g["DELETE"] + g["UNCHANGED"])
    g.insert(1, "today", g["INSERT"] + g["UPDATE"] + g["UNCHANGED"])
    g["net_change"] = g["today"] - g["yesterday"]
    g = g.rename(columns={"INSERT": "new", "DELETE": "gone", "UPDATE": "updated", "UNCHANGED": "unchanged"})
    g = g.sort_values("today", ascending=False)
    g.loc["TOTAL"] = g.sum()
    return g.reset_index().rename(columns={"index": "source", "source": "source"})


def transitions(j, col, top=40):
    u = j[j["cdc"].eq("UPDATE") & (norm(j[f"{col}_y"]) != norm(j[f"{col}_t"]))]
    if not len(u):
        return pd.DataFrame(columns=["source", f"{col} yesterday", f"{col} today", "defects"])
    g = (u.assign(a=u[f"{col}_y"].fillna("<blank>"), b=u[f"{col}_t"].fillna("<blank>"))
         .groupby(["source", "a", "b"]).size().sort_values(ascending=False).head(top).reset_index())
    return g.rename(columns={"a": f"{col} yesterday", "b": f"{col} today", 0: "defects"})


# ── excel ────────────────────────────────────────────────────────────────────────────────────────────────
def write_excel(path, blocks, changes, snapshot):
    """Write the workbook to path (a file or a BytesIO). xlsxwriter keeps its work files in memory, not in /tmp."""
    try:
        import xlsxwriter  # noqa: F401
        engine = "xlsxwriter"
    except ImportError:
        engine = "openpyxl"
    print(f"  writing Excel ({engine}): changes {len(changes):,} rows, snapshot {len(snapshot):,} rows")
    kw = {"engine_kwargs": {"options": {"in_memory": True}}} if engine == "xlsxwriter" else {}
    with pd.ExcelWriter(path, engine=engine, **kw) as xw:
        row = 0
        for title, df in blocks:
            df.to_excel(xw, sheet_name="Summary", startrow=row + 1, index=False)
            ws = xw.sheets["Summary"]
            if engine == "xlsxwriter":
                ws.write(row, 0, title, xw.book.add_format({"bold": True, "font_size": 12, "font_color": "#1F4E79"}))
            else:
                ws.cell(row=row + 1, column=1, value=title)
            row += len(df) + 4
        changes.to_excel(xw, sheet_name="Changes", index=False)
        for i in range(0, max(len(snapshot), 1), EXCEL_ROWS):
            snapshot.iloc[i:i + EXCEL_ROWS].to_excel(xw, sheet_name="Snapshot" if i == 0 else f"Snapshot_{i // EXCEL_ROWS + 1}",
                                                     index=False)
        if engine == "xlsxwriter":
            for name, ws in xw.sheets.items():
                ws.set_column(0, 30, 18)
                if name != "Summary":
                    ws.freeze_panes(1, 0)


def put_bytes(target, data, *parts):
    """Upload bytes to the S3 target (or write them under the --local folder)."""
    print(f"  uploading {parts[-1]} ({len(data) / 1e6:,.0f} MB)")
    if hasattr(target, "s3"):
        target.s3.put_object(Bucket=target.bucket, Key=target.key(*parts), Body=data)
    else:
        dst = target.path(*parts)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as f:
            f.write(data)


# ── main ─────────────────────────────────────────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(description="Compare today's DL dump with yesterday's (all sources) -> Excel")
    ap.add_argument("--dl", help="DL dump prefix / folder / glob (default: DL_DUMP_PATH in .env)")
    ap.add_argument("--today", help="Today's file (default: newest under --dl)")
    ap.add_argument("--yesterday", help="Yesterday's file (default: the one before today's)")
    ap.add_argument("--local", help="Write into this local folder instead of S3_ROOT (for testing)")
    a = ap.parse_args()

    if a.today and a.yesterday:
        t_file, y_file = a.today, a.yesterday
        t_mod, y_mod = modified(t_file), modified(y_file)
    else:
        path = a.dl or os.getenv("DL_DUMP_PATH", "").strip()
        if not path:
            sys.exit("Set DL_DUMP_PATH in .env (or pass --dl, or --today and --yesterday).")
        files = list_dumps(path)
        if a.today:
            files = [f for f in files if f[0] != a.today and f[1] <= modified(a.today)] + [(a.today, modified(a.today))]
        if len(files) < 2:
            sys.exit(f"Need two dumps under {path}; found {len(files)}.")
        (y_file, y_mod), (t_file, t_mod) = files[-2], files[-1]
    print(f"  yesterday: {y_file} ({y_mod:%Y-%m-%d %H:%M} UTC)\n  today:     {t_file} ({t_mod:%Y-%m-%d %H:%M} UTC)")

    y, t = read_dump(y_file), read_dump(t_file)
    for c in t.columns.difference(y.columns):
        y[c] = pd.NA
    for c in y.columns.difference(t.columns):
        t[c] = pd.NA
    drop = sorted(set(url_columns(y)) | set(url_columns(t)))
    y, t = y.drop(columns=drop), t.drop(columns=drop)
    if "source" not in t:
        y["source"] = t["source"] = pd.NA

    results = {k: diff(y, t, k) for k in KEYS if k in t}
    if "defect_code" not in results:
        sys.exit(f"defect_code not in the dumps. Columns: {list(t.columns)}")
    j, changed = results["defect_code"]

    # key consistency: the same defect_code with another defect_id on the two days (and the other way round)
    consistency = []
    if "defect_id" in t:
        for k, other in (("defect_code", "defect_id"), ("defect_id", "defect_code")):
            a_ = y.loc[y[k].notna(), [k, other]].drop_duplicates(k, keep="last")
            b_ = t.loc[t[k].notna(), [k, other]].drop_duplicates(k, keep="last")
            x = a_.merge(b_, on=k, suffixes=("_y", "_t"))
            consistency.append({"key": k, "in_both_days": len(x),
                                f"other_key_differs": int((x[f"{other}_y"].fillna("") != x[f"{other}_t"].fillna("")).sum())})

    # snapshot: today's record (INSERT / UPDATE / UNCHANGED) or yesterday's (DELETE), CDC applied
    tk = t[t["defect_code"].notna()].drop_duplicates("defect_code", keep="last")
    yk = y[y["defect_code"].notna()].drop_duplicates("defect_code", keep="last")
    gone = yk[yk["defect_code"].isin(j.loc[j["cdc"].eq("DELETE"), "defect_code"])]
    prev = j[["defect_code", "cdc", "changed_columns"] + [f"{c}_y" for c in STATUS_COLS if f"{c}_y" in j]] \
        .rename(columns={f"{c}_y": f"prev_{c}" for c in STATUS_COLS})
    snap = pd.concat([tk, gone], ignore_index=True).merge(prev, on="defect_code", how="left")
    front = ["cdc", "changed_columns"] + [f"prev_{c}" for c in STATUS_COLS if f"prev_{c}" in snap]
    snap = snap[front + [c for c in snap.columns if c not in front]]
    snap.loc[~snap["cdc"].eq("UPDATE"), [c for c in front if c.startswith("prev_")]] = pd.NA
    snap["_o"] = snap["cdc"].map({c: i for i, c in enumerate(CDC_ORDER)})
    snap = snap.sort_values(["_o", "source", "defect_code"]).drop(columns="_o").reset_index(drop=True)
    changes = snap[~snap["cdc"].eq("UNCHANGED")]

    # summary blocks
    files = pd.DataFrame([
        {"day": "yesterday", "file": y_file, "last_modified_utc": f"{y_mod:%Y-%m-%d %H:%M}", "rows": len(y)},
        {"day": "today", "file": t_file, "last_modified_utc": f"{t_mod:%Y-%m-%d %H:%M}", "rows": len(t)},
    ])
    cdc = pd.DataFrame({f"by {k}": cdc_counts(r[0]) for k, r in results.items()})
    cdc.loc["yesterday (defects)"] = cdc.loc[["UPDATE", "DELETE", "UNCHANGED"]].sum()
    cdc.loc["today (defects)"] = cdc.loc[["INSERT", "UPDATE", "UNCHANGED"]].sum()
    cdc = cdc.reset_index().rename(columns={"index": "cdc"})
    col_changes = pd.DataFrame({"column": changed.columns, "defects_changed": changed.sum().to_numpy()})
    blocks = [
        ("Files compared", files),
        ("CDC per defect (defect_code is used for the sheets; defect_id shown to cross-check)", cdc),
        ("Per source (by defect_code): yesterday, today, new (INSERT), gone (DELETE), updated, unchanged", by_source(j)),
        ("Status columns that changed (UPDATE)", col_changes),
        ("defect_status changes (yesterday -> today), top 40", transitions(j, "defect_status")),
        ("atr_status changes (yesterday -> today), top 40", transitions(j, "atr_status")),
        ("Key check (rows, blank, distinct, rows sharing a key; duplicates: the last row is used)",
         pd.DataFrame(key_check("yesterday", y) + key_check("today", t))),
    ]
    if consistency:
        blocks.append(("Key consistency: defects in both days whose other key changed", pd.DataFrame(consistency)))
    if drop:
        blocks.append(("Columns left out (links)", pd.DataFrame({"column": drop})))

    # write
    target = make_target(a.local)
    today = datetime.now(timezone.utc).date()
    day_parts = (OUT_DIR, f"year={today.year}", f"month={today.month:02d}", f"day={today.day:02d}")
    name = f"dl_dump_diff_{t_mod:%Y%m%d}_vs_{y_mod:%Y%m%d}"
    # built in memory and sent straight to S3 (nothing is written to the EC2 disk)
    xlsx = io.BytesIO()
    write_excel(xlsx, blocks, changes, snap)
    put_bytes(target, xlsx.getvalue(), *day_parts, name + ".xlsx")
    del xlsx
    pq = io.BytesIO()
    snap.to_parquet(pq, index=False)
    put_bytes(target, pq.getvalue(), *day_parts, name + "_snapshot.parquet")
    del pq
    target.replace_folder(day_parts, (OUT_DIR, "latest"))

    c = cdc.set_index("cdc")["by defect_code"]
    print(f"\n  yesterday {int(c['yesterday (defects)']):,} defects, today {int(c['today (defects)']):,}")
    print(f"  new {int(c['INSERT']):,} | gone {int(c['DELETE']):,} | updated {int(c['UPDATE']):,} | "
          f"unchanged {int(c['UNCHANGED']):,}")
    print(by_source(j).to_string(index=False))
    print(f"\n  written to {target.show(*day_parts, name + '.xlsx')}\n  latest     {target.show(OUT_DIR, 'latest')}")


if __name__ == "__main__":
    main()
