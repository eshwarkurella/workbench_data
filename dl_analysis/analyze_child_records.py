"""For the children of matched DASHCAM line parents: present in workbench, in DL, and field completeness. Counts only."""
import glob, json, re
import pandas as pd
SUF = re.compile(r"_N/[0-9]{5}/[0-9]{5}/[A-Z]{2}_[0-9]{3}_[0-9]{6}$")
rd = lambda p: pd.read_csv(p, dtype=str, keep_default_na=False, na_values=[""])
dl = rd(sorted(glob.glob("data/defect_details_*.csv"))[-1])
wc = rd("data/public.workbench_defect_children.csv")
n = lambda s: s.astype("string").str.strip().str.replace(SUF, "", regex=True).str.upper()
wc["v"] = n(wc["vendor_defect_id"])
ch = dict(zip(wc["v"], wc["parent_id"]))
dc = dl[dl["source"].eq("DASHCAM") & dl["vendor_defect_id"].notna()].copy()
dc["parent"] = n(dc["vendor_defect_id"]).map(ch)
parents = set(dc["parent"].dropna())
kids = wc[wc["parent_id"].isin(parents)].copy()
dl_v = set(n(dl["vendor_defect_id"].dropna()))
kids["in_dl"] = kids["v"].isin(dl_v)
print("children of matched DASHCAM line parents in workbench_defect_children:", len(kids))
print("  vendor id also in DL dump:", int(kids["in_dl"].sum()), "| only in workbench:", int((~kids["in_dl"]).sum()))
multi = kids.groupby("parent_id")["child_id"].transform("size") > 1
print("  on multi-child parents:", int(multi.sum()), "-> in DL:", int((multi & kids["in_dl"]).sum()),
      "| only in workbench:", int((multi & ~kids["in_dl"]).sum()))
d = kids["data"].map(lambda s: json.loads(s) if isinstance(s, str) else {})
print("  data JSON missing/empty:", int(d.map(len).eq(0).sum()))
for k in ["defectType", "startChainage", "endChainage", "startLat", "startLon", "severity", "imageUrl", "surveyDate"]:
    print(f"  {k:<14} blank: {int(d.map(lambda x: x.get(k) in (None, '')).sum())}")
