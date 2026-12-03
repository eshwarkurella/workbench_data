"""Defect types of the DASHCAM line parents that have more than one child. Counts only."""
import glob, json, re
import pandas as pd
SUF = re.compile(r"_N/[0-9]{5}/[0-9]{5}/[A-Z]{2}_[0-9]{3}_[0-9]{6}$")
rd = lambda p: pd.read_csv(p, dtype=str, keep_default_na=False, na_values=[""])
dl = rd(sorted(glob.glob("data/defect_details_*.csv"))[-1])
wd = rd("data/public.workbench_defects.csv"); wc = rd("data/public.workbench_defect_children.csv")
n = lambda s: s.astype("string").str.strip().str.replace(SUF, "", regex=True).str.upper()
wc["v"] = n(wc["vendor_defect_id"])
kids = wc.groupby("parent_id").size()
dc = dl[dl["source"].eq("DASHCAM") & dl["vendor_defect_id"].notna()].copy()
dc["v"] = n(dc["vendor_defect_id"])
m = dc.merge(wc[["v", "parent_id"]], on="v")
m["n_children"] = m["parent_id"].map(kids)
m["wb_type"] = m["parent_id"].map(dict(zip(wd["defect_id"], wd["data"].map(lambda s: json.loads(s).get("defectType")))))
multi = m[m["n_children"] > 1]
def t(df, cols, title):
    g = df.groupby(cols).agg(parents=("parent_id", "size"), children=("n_children", "sum")).sort_values("parents", ascending=False)
    g.loc[("Total",) * len(cols) if len(cols) > 1 else "Total", :] = g.sum()
    print(f"\n{title}\n{g.astype(int).to_string()}")
t(multi, ["defect_type", "defect_type_clean"], "Multi-child parents: DL defect_type / defect_type_clean")
print("\nDL defect_type_clean == workbench parent defectType:", (multi["defect_type_clean"] == multi["wb_type"]).sum(), "of", len(multi))
t(m[m["n_children"] == 1], ["defect_type_clean"], "For comparison, single-child parents: defect_type_clean")
