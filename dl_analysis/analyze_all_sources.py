"""Match every DL row with a non-blank vendor_defect_id (any source) to the workbench. Counts only."""
import glob, re
import pandas as pd
SUF = re.compile(r"_N/[0-9]{5}/[0-9]{5}/[A-Z]{2}_[0-9]{3}_[0-9]{6}$")
rd = lambda p: pd.read_csv(p, dtype=str, keep_default_na=False, na_values=[""])
dl = rd(sorted(glob.glob("data/defect_details_*.csv"))[-1])
wd = rd("data/public.workbench_defects.csv"); wc = rd("data/public.workbench_defect_children.csv")
n = lambda s: s.astype("string").str.strip().str.replace(SUF, "", regex=True).str.upper()
v = dl[dl["vendor_defect_id"].notna()].copy()
v["src"] = v["source"].fillna("<null>"); v["v"] = n(v["vendor_defect_id"])
pt = set(n(wd.loc[~wd.defect_id.str.startswith("PAR-"), "defect_id"]))
par = set(n(wd.loc[wd.defect_id.str.startswith("PAR-"), "defect_id"]))
ch = dict(zip(n(wc["vendor_defect_id"]), wc["parent_id"]))
v["kind"] = "unmatched"
v.loc[v.v.isin(par), "kind"] = "par_id"
v.loc[v.v.isin(ch.keys()), "kind"] = "line (via child)"
v.loc[v.v.isin(pt), "kind"] = "point"
print("rows with vendor id by source:"); print(v["src"].value_counts().to_string())
print("\nmatch by source:"); t = pd.crosstab(v["src"], v["kind"], margins=True); print(t.to_string())
v["parent"] = v["v"].map(ch)
l = v[v.kind == "line (via child)"]
print("\nline: DL rows", len(l), "| distinct parents", l["parent"].nunique(),
      "| parents hit by >1 DL row", (l.groupby("parent").size() > 1).sum())
print("parents hit from >1 source:", (l.groupby("parent")["src"].nunique() > 1).sum())
p = v[v.kind == "point"]
print("point: workbench ids hit by >1 DL row:", p["v"].duplicated(keep=False).sum(),
      "| from >1 source:", (p.groupby("v")["src"].nunique() > 1).sum())
print("vendor ids shared across sources (all rows):", (v.groupby("v")["src"].nunique() > 1).sum())
print("\ndefect_type_clean null by source:"); print(v.groupby("src")["defect_type_clean"].apply(lambda s: s.isna().sum()).to_string())
print("\nnon-DASHCAM survey_id null:", v.loc[v.src != "DASHCAM", "survey_id"].isna().sum())
used = set(v.loc[v.kind == "point", "v"]) | set(l["parent"])
print("\nworkbench parents covered by any source:", len(used), "of", len(wd))
