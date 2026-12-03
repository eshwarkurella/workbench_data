"""Second pass: DL DASHCAM vendor ids that hit workbench CHILD vendor ids. Summary counts only."""
import glob, json, re
import pandas as pd
SUF = re.compile(r"_N/[0-9]{5}/[0-9]{5}/[A-Z]{2}_[0-9]{3}_[0-9]{6}$")
rd = lambda p: pd.read_csv(p, dtype=str, keep_default_na=False, na_values=[""])
dl = rd(sorted(glob.glob("data/defect_details_*.csv"))[-1])
wd = rd("data/public.workbench_defects.csv"); wc = rd("data/public.workbench_defect_children.csv")
dc = dl[dl["source"].fillna("").str.upper().eq("DASHCAM") & dl["vendor_defect_id"].notna()].copy()
n = lambda s: s.astype("string").str.strip().str.replace(SUF, "", regex=True).str.upper()
dc["v"] = n(dc["vendor_defect_id"]); wc["v"] = n(wc["vendor_defect_id"]); wd["v"] = n(wd["defect_id"])
print("DASHCAM rows with vendor id:", len(dc))
print("child vendor ids duplicated in workbench:", wc["v"].duplicated().sum())
print("child vendor id also a single-defect id:", wc["v"].isin(set(wd.loc[~wd.defect_id.str.startswith("PAR-"), "v"])).sum())
kids = wc.groupby("parent_id").size()
hit = dc.merge(wc[["v", "parent_id", "child_id", "position"]], on="v", how="inner")
print("DL rows hitting a child:", hit["v"].nunique(), "| distinct parents:", hit["parent_id"].nunique())
per = hit.groupby("parent_id").size()
cov = (per / kids.reindex(per.index)).round(2)
print("DL rows per hit parent:", per.value_counts().sort_index().to_dict())
print("children per hit parent:", kids.reindex(per.index).value_counts().sort_index().to_dict())
print("share of a parent's children present in DL:", cov.value_counts().sort_index().to_dict())
print("hit parents with >1 child:", (kids.reindex(per.index) > 1).sum())
print("DL rows on a 1-child parent:", hit["parent_id"].map(kids).eq(1).sum())
print("position of hit children:", hit["position"].value_counts().head(5).to_dict())
pt = dc["v"].isin(set(wd["v"])); ch = dc["v"].isin(set(wc["v"]))
print("point only:", (pt & ~ch).sum(), "| child only:", (ch & ~pt).sum(), "| both:", (pt & ch).sum(), "| neither:", (~pt & ~ch).sum())
un = dc[~pt & ~ch]
wb_surveys = set(wd.defect_id.str.extract(r"_(N/[0-9]{5}/[0-9]{5}/[A-Z]{2}_[0-9]{3}_[0-9]{6})$")[0].dropna()) | \
             set(wc.child_id.str.extract(r"_(N/[0-9]{5}/[0-9]{5}/[A-Z]{2}_[0-9]{3}_[0-9]{6})$")[0].dropna())
print("unmatched: survey_id in workbench:", un["survey_id"].isin(wb_surveys).sum(), "of", len(un))
print("DL survey_ids (DASHCAM w/ vendor id):", dc["survey_id"].nunique(), "| workbench survey ids:", len(wb_surveys),
      "| overlap:", len(set(dc["survey_id"]) & wb_surveys))
print("DL defect_type 'Other':", (dc["defect_type"] == "Other").sum(), "| defect_type_clean null:", dc["defect_type_clean"].isna().sum())
wtype = dict(zip(wd["v"], wd["data"].map(lambda s: json.loads(s).get("defectType"))))
m = dc[pt]
print("points: DL defect_type_clean == workbench defectType:", (m["defect_type_clean"] == m["v"].map(wtype)).sum(), "of", len(m))
