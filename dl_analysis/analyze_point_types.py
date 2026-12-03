"""Defect types of the DASHCAM rows matched as point defects. Counts only."""
import glob, json, re
import pandas as pd
SUF = re.compile(r"_N/[0-9]{5}/[0-9]{5}/[A-Z]{2}_[0-9]{3}_[0-9]{6}$")
rd = lambda p: pd.read_csv(p, dtype=str, keep_default_na=False, na_values=[""])
dl = rd(sorted(glob.glob("data/defect_details_*.csv"))[-1])
wd = rd("data/public.workbench_defects.csv")
n = lambda s: s.astype("string").str.strip().str.replace(SUF, "", regex=True).str.upper()
single = set(n(wd.loc[~wd["defect_id"].str.startswith("PAR-"), "defect_id"]))
dc = dl[dl["source"].eq("DASHCAM") & dl["vendor_defect_id"].notna()]
p = dc[n(dc["vendor_defect_id"]).isin(single)].copy()
p["defect_type"] = p["defect_type"].str.strip()
g = p.groupby(["defect_type", "defect_type_clean", "asset_name"]).size().rename("rows").sort_values(ascending=False)
pd.set_option("display.width", 250); pd.set_option("display.max_colwidth", 60)
print(f"DASHCAM point rows: {len(p)}\n")
print(g.to_string()); print("Total", g.sum())
line_types = ["Pavement Marking_Faded/Non Visible", "Kerb_Faded Painting", "Shoulders_Vegetation Growth",
              "Pavement_Cracking", "Pavement_Alligator Cracking", "Pavement _Cracking"]
print("\npoint rows with a line-defect type:", p["defect_type_clean"].isin(line_types).sum())
