"""For DL rows that hit a child of a multi-child parent: does the DL row look like the parent or the child? Counts only."""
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
m = dc.merge(wc[["v", "parent_id", "data"]].rename(columns={"data": "cdata"}), on="v")
m = m[m["parent_id"].map(kids) > 1]
pdata = dict(zip(wd["defect_id"], wd["data"]))
num = lambda x: pd.to_numeric(x, errors="coerce")
j = lambda s, k: s.map(lambda t: json.loads(t).get(k) if isinstance(t, str) else None)
m["p_s"] = num(j(m["parent_id"].map(pdata), "startChainage")); m["p_e"] = num(j(m["parent_id"].map(pdata), "endChainage"))
m["c_s"] = num(j(m["cdata"], "startChainage")); m["c_e"] = num(j(m["cdata"], "endChainage"))
m["d_s"] = num(m["start_chainage"]); m["d_e"] = num(m["end_chainage"])
print("DL rows on multi-child parents:", len(m))
print("sample scale (median) DL start / parent start / child start:", m["d_s"].median(), m["p_s"].median(), m["c_s"].median())
for scale in (1, 1000, 0.001):
    ds, de = m["d_s"] * scale, m["d_e"] * scale
    tol = 0.0015 * max(1, m["p_s"].median() / 1000) if scale else 0
    eq = lambda a, b: (a - b).abs() <= (b.abs() * 1e-4 + 1e-3)
    ps, pe = eq(ds, m["p_s"]), eq(de, m["p_e"]); cs, ce = eq(ds, m["c_s"]), eq(de, m["c_e"])
    print(f"scale x{scale}: start=parent {ps.sum()}, end=parent {pe.sum()}, both=parent {(ps&pe).sum()} | "
          f"start=child {cs.sum()}, end=child {ce.sum()}, both=child {(cs&ce).sum()} | "
          f"parent span differs from child span {((m['p_e']-m['p_s'])-(m['c_e']-m['c_s'])).abs().gt(1e-3).sum()}")
span = lambda a, b: (b - a).abs()
print("median span  DL:", span(m.d_s, m.d_e).median(), " parent:", span(m.p_s, m.p_e).median(), " child:", span(m.c_s, m.c_e).median())

def sh(x):
    if x is None or (isinstance(x, float) and pd.isna(x)): return "<null>"
    return re.sub(r"[A-Za-z]+", "A", re.sub(r"[0-9]+", "9", str(x)))
print("\nDL start_chainage shapes:", m["start_chainage"].map(sh).value_counts().head(5).to_dict())
print("DL end_chainage shapes:", m["end_chainage"].map(sh).value_counts().head(5).to_dict())
print("parent endChainage null:", m["p_e"].isna().sum(), "| child endChainage null:", m["c_e"].isna().sum())
lat = lambda s: num(j(s, "startLat")); lon = lambda s: num(j(s, "startLon"))
pl, pn = lat(m["parent_id"].map(pdata)), lon(m["parent_id"].map(pdata))
cl, cn = lat(m["cdata"]), lon(m["cdata"])
dla, dlo = num(m["latitude"]), num(m["longitude"])
close = lambda a, b, c, d: ((a - c).abs() < 1e-5) & ((b - d).abs() < 1e-5)
print("DL lat/lon = parent startLat/Lon:", close(dla, dlo, pl, pn).sum(), "| = child:", close(dla, dlo, cl, cn).sum(),
      "| parent latlon = child latlon:", close(pl, pn, cl, cn).sum(), "of", len(m))
