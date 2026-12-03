"""Line parents matched from the DL: how many parents have how many children. Counts only."""
import glob, re
import pandas as pd
SUF = re.compile(r"_N/[0-9]{5}/[0-9]{5}/[A-Z]{2}_[0-9]{3}_[0-9]{6}$")
rd = lambda p: pd.read_csv(p, dtype=str, keep_default_na=False, na_values=[""])
dl = rd(sorted(glob.glob("data/defect_details_*.csv"))[-1])
wc = rd("data/public.workbench_defect_children.csv")
n = lambda s: s.astype("string").str.strip().str.replace(SUF, "", regex=True).str.upper()
ch = dict(zip(n(wc["vendor_defect_id"]), wc["parent_id"]))
kids = wc.groupby("parent_id").size()
v = dl[dl["vendor_defect_id"].notna()].copy()
v["parent"] = n(v["vendor_defect_id"]).map(ch)
v = v[v["parent"].notna()]
def table(df, title):
    k = kids.reindex(df["parent"]).value_counts().sort_index()
    t = pd.DataFrame({"parents": k, "children": k * k.index})
    t.index.name = "children per parent"
    t.loc["Total"] = t.sum()
    print(f"\n{title}\n{t.to_string()}")
table(v[v["source"].eq("DASHCAM")], "DASHCAM")
table(v, "All sources (vendor id not blank)")
