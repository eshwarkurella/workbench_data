"""Profile the DL defect dump against the workbench parent/child tables.

Prints only compact summaries (counts, value shapes, top values), never raw rows.

    python analyze.py [--dump data/defect_details_*.csv] [--defects ...] [--children ...]
"""
import argparse
import glob
import json
import re
import sys
import time

import pandas as pd

SURVEY_ID = r"N/[0-9]{5}/[0-9]{5}/[A-Z]{2}_[0-9]{3}_[0-9]{6}"
SUFFIX_RE = re.compile(rf"_{SURVEY_ID}$")


def shape(v):
    """Value shape: digits -> 9, letters -> A, runs collapsed (e.g. PAR-9-A)."""
    if pd.isna(v):
        return "<null>"
    s = re.sub(r"[0-9]+", "9", str(v))
    s = re.sub(r"[A-Za-z]+", "A", s)
    return s[:60]


def shapes(series, n=10):
    vc = series.map(shape).value_counts()
    return vc.head(n)


def norm(s):
    s = s.astype("string").str.strip()
    s = s.str.replace(SUFFIX_RE, "", regex=True)
    return s.str.strip().str.upper()


def h(title):
    print(f"\n=== {title}")


def show(vc, n=25, width=50):
    for k, v in vc.head(n).items():
        print(f"  {str(k)[:width]:<{width}} {v:>10,}")
    if len(vc) > n:
        print(f"  ... {len(vc) - n:,} more values")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dump", default=None)
    ap.add_argument("--defects", default="data/public.workbench_defects.csv")
    ap.add_argument("--children", default="data/public.workbench_defect_children.csv")
    ap.add_argument("--dashcam", default="DASHCAM")
    a = ap.parse_args()
    dump_path = a.dump or sorted(glob.glob("data/defect_details_*.csv"))[-1]
    t0 = time.time()

    dl = pd.read_csv(dump_path, dtype=str, keep_default_na=False, na_values=[""])
    wd = pd.read_csv(a.defects, dtype=str, keep_default_na=False, na_values=[""])
    wc = pd.read_csv(a.children, dtype=str, keep_default_na=False, na_values=[""])
    print(f"read in {time.time() - t0:.0f}s: {dump_path}")

    # ---------------- DL dump ----------------
    h(f"DL dump: {len(dl):,} rows, {dl.shape[1]} columns; nulls per column")
    nulls = dl.isna().sum()
    for c in dl.columns:
        print(f"  {c:<22} nulls {nulls[c]:>10,}   distinct {dl[c].nunique():>10,}")

    h("DL source")
    show(dl["source"].fillna("<null>").value_counts())

    is_dc = dl["source"].fillna("").str.strip().str.upper() == a.dashcam.upper()
    dc = dl[is_dc]
    h(f"DASHCAM rows: {len(dc):,}")
    print(f"  defect_id duplicated (all rows):      {dl['defect_id'].duplicated().sum():,}")
    print(f"  vendor_defect_id null (DASHCAM):      {dc['vendor_defect_id'].isna().sum():,}")
    vdup = dc["vendor_defect_id"].dropna().duplicated(keep=False)
    print(f"  vendor_defect_id rows sharing an id:  {vdup.sum():,} "
          f"({dc['vendor_defect_id'].dropna()[vdup].nunique():,} ids)")
    print(f"  vendor_defect_id ending _<survey id>: "
          f"{dc['vendor_defect_id'].dropna().str.contains(SUFFIX_RE).sum():,}")

    h("DASHCAM vendor_defect_id shapes")
    show(shapes(dc["vendor_defect_id"].drop_duplicates(), 15), width=60)
    h("non-DASHCAM vendor_defect_id shapes")
    show(shapes(dl.loc[~is_dc, "vendor_defect_id"].drop_duplicates(), 10), width=60)
    h("DL survey_id shapes (DASHCAM)")
    show(shapes(dc["survey_id"].drop_duplicates(), 5), width=60)

    for col in ["defect_type", "defect_type_clean", "asset_name"]:
        h(f"DASHCAM {col}")
        show(dc[col].fillna("<null>").value_counts(), 30)
    others = dc["defect_type"].fillna("").str.strip().str.lower() == "others"
    h(f"DASHCAM defect_type = Others: {others.sum():,}; their defect_type_clean / asset_name")
    show(dc.loc[others, ["defect_type_clean", "asset_name"]].fillna("<null>")
         .value_counts(), 20, width=60)

    # ---------------- workbench ----------------
    h(f"workbench_defects: {len(wd):,} rows; defect_id duplicated {wd['defect_id'].duplicated().sum():,}")
    print(f"  PAR-…:                {wd['defect_id'].str.startswith('PAR-').sum():,}")
    print(f"  ends _<survey id>:    {wd['defect_id'].str.contains(SUFFIX_RE).sum():,}")
    show(shapes(wd["defect_id"].drop_duplicates(), 8), width=60)

    wdj = wd["data"].map(lambda s: json.loads(s) if isinstance(s, str) else {})
    keys = pd.Series([k for d in wdj.head(2000) for k in d]).value_counts()
    h(f"workbench_defects.data keys (first 2000 rows): {', '.join(keys.index[:40])}")
    wd["defectType"] = wdj.map(lambda d: d.get("defectType"))
    h("workbench defectType")
    show(wd["defectType"].fillna("<null>").value_counts(), 30)

    h(f"workbench_defect_children: {len(wc):,} rows")
    kids = wc.groupby("parent_id").size()
    print(f"  parents with children:              {len(kids):,}")
    print(f"  children whose parent is missing:   {(~wc['parent_id'].isin(wd['defect_id'])).sum():,}")
    print(f"  vendor_defect_id null:              {wc['vendor_defect_id'].isna().sum():,}")
    print(f"  children per parent: min {kids.min()}, median {kids.median():.0f}, max {kids.max()}")
    show(shapes(wc["vendor_defect_id"].drop_duplicates(), 5), width=60)
    print("  parents with children by defect_id shape:")
    show(shapes(pd.Series(kids.index), 5), width=60)

    # ---------------- matching (DASHCAM) ----------------
    h("DASHCAM match against workbench")
    has_kids = set(kids.index)
    wd_ids = set(wd["defect_id"].dropna())
    wd_norm = dict(zip(norm(wd["defect_id"]), wd["defect_id"]))
    vid = dc["vendor_defect_id"]

    exact = vid.isin(wd_ids)
    nv = norm(vid)
    via_norm = ~exact & vid.notna() & nv.isin(wd_norm.keys())
    wb_id = vid.where(exact, nv.map(wd_norm).where(via_norm))
    with_survey = (vid.fillna("") + "_" + dc["survey_id"].fillna(""))
    via_survey = wb_id.isna() & with_survey.isin(wd_ids)
    wb_id = wb_id.where(wb_id.notna(), with_survey.where(via_survey))
    line = wb_id.isin(has_kids)
    point = wb_id.notna() & ~line
    child_hit = wb_id.isna() & vid.isin(set(wc["vendor_defect_id"].dropna()))
    none = wb_id.isna()

    print(f"  matched exact:                     {exact.sum():,}")
    print(f"  matched after normalise:           {via_norm.sum():,}")
    print(f"  matched as vendor_id_<survey_id>:  {via_survey.sum():,}")
    print(f"    -> line (has children):          {line.sum():,}")
    print(f"    -> point (no children):          {point.sum():,}")
    print(f"  not matched:                       {none.sum():,}")
    print(f"    of which id is a CHILD vendor id {child_hit.sum():,}")
    print(f"    of which vendor id is null       {(none & vid.isna()).sum():,}")
    print(f"  children that would be added:      {kids.reindex(wb_id[line]).sum():,.0f}")
    print(f"  workbench parents never matched:   {len(wd_ids - set(wb_id.dropna())):,} of {len(wd_ids):,}")

    h("unmatched DASHCAM vendor_defect_id shapes")
    show(shapes(vid[none].drop_duplicates(), 10), width=60)

    h("non-DASHCAM rows whose vendor id is in the workbench (should be ~0)")
    print(f"  {dl.loc[~is_dc, 'vendor_defect_id'].isin(wd_ids).sum():,}")

    h("DASHCAM defect_type of matched line parents vs workbench defectType")
    wtype = dict(zip(wd["defect_id"], wd["defectType"]))
    ct = pd.DataFrame({"dl": dc["defect_type"][line], "wb": wb_id[line].map(wtype)}).fillna("<null>")
    show(ct.value_counts(), 20, width=70)
    h("DASHCAM defect_type of matched points vs workbench defectType")
    ct = pd.DataFrame({"dl": dc["defect_type"][point], "wb": wb_id[point].map(wtype)}).fillna("<null>")
    show(ct.value_counts(), 20, width=70)

    print(f"\ndone in {time.time() - t0:.0f}s")


if __name__ == "__main__":
    sys.exit(main())
