"""Check the mapping output against its input: is every row mapped, and is the information correct?

Reads the output of rmm_workbench_map.py / dl_workbench_map.py (<S3_ROOT>/dl_workbench_map/<env>/latest/), the
input file it used (summary.json), the workbench tables and the masters, and checks row by row:

  coverage    every input row of our source is in exactly one place: parent, point or unmatched
  type        parents and unmatched are line types only, points are never a line type
  match       parent: the input vendor id IS one of the workbench parent's children (or the parent id);
              without a vendor id: no workbench parent id and 0 children
              point:  the workbench defect, when there is one, IS the input vendor id's; without one, the vendor id
              is empty or really not in the workbench
              unmatched: the reason is true (not in the workbench / no children there)
  children    child_line_dl has every workbench child of every parent, no others, parent_id right
  values      status, UPC, dates, chainages, lat / long, source = the input row's values
  masters     defect_type_id / upc_id / piu_id / state_id = the master row of the input's defect type and asset
              (after the defect type map) / UPC

Prints a pass / fail count per check with up to 3 failing examples, then 3 sample rows input vs output.
Exit code 1 when a check fails. Reads only; writes nothing.

    python check_mapping.py --input rmm                    # active environment from .env
    python check_mapping.py --input rmm --env dic_staging
    python check_mapping.py --input dl --out out/dl_workbench_map/uat/latest --file my.csv --masters m/   # local
"""

import argparse
import json
import os
import re
import sys
import tempfile

import pandas as pd
from dotenv import load_dotenv

import dl_workbench_map as m

load_dotenv()

VALUE_COLS = {  # output column -> input (DL) column
    "master_point": {"defect_status": "defect_status", "upc": "ucc", "latitude": "latitude",
                     "longitude": "longitude", "start_chainage": "start_chainage", "end_chainage": "end_chainage",
                     "defect_raised_date": "defect_raised_date", "survey_date": "defect_raised_date",
                     "defect_closed_date": "defect_closed_date",
                     "atr_status": "atr_status", "source_system": "source"},
    "master_line_dl": {"current_status": "defect_status", "survey_date": "defect_raised_date", "upc": "ucc", "source_system": "source",
                       "start_chainage": "start_chainage",
                       "end_chainage": "end_chainage", "latitude": "latitude", "longitude": "longitude"},
}


def txt(x):
    if x is None or (isinstance(x, float) and pd.isna(x)) or x is pd.NA:
        return ""
    s = str(x).strip()
    try:  # 30.2367245700 == 30.23672457, 18.0 == 18
        return repr(float(s)) if re.fullmatch(r"-?\d+(\.\d+)?", s) else s
    except ValueError:
        return s


class Checks:
    def __init__(self):
        self.res = {}

    def add(self, name, ok_mask, examples):
        ok = int(ok_mask.sum())
        bad = examples[~ok_mask.values] if len(examples) else examples
        self.res[name] = (ok, int(len(ok_mask) - ok), bad.head(3).to_dict("records") if len(bad) else [])

    def report(self):
        failed = False
        for name, (ok, bad, ex) in self.res.items():
            print(f"  {'PASS' if bad == 0 else 'FAIL'}  {name:<55} ok {ok:>7,}   wrong {bad:>6,}")
            for e in ex:
                print(f"          e.g. {json.dumps(e, default=str, ensure_ascii=False)[:300]}")
            failed |= bad > 0
        return failed


def read_json(path):
    if path.startswith("s3://"):
        b, k = m._split(path)
        with tempfile.TemporaryDirectory() as tmp:
            local = os.path.join(tmp, "s.json")
            m._s3().download_file(b, k, local)
            return json.load(open(local, encoding="utf-8"))
    return json.load(open(path, encoding="utf-8"))


def main():
    ap = argparse.ArgumentParser(description="Check the mapping output against its input")
    ap.add_argument("--input", choices=["rmm", "dl"], required=True, help="Which mapper made the output")
    ap.add_argument("--env", help=f"One of {m.ENVS} (default: the one set to true in .env)")
    ap.add_argument("--out", help="Output folder (default: <S3_ROOT>/dl_workbench_map/<env>/latest)")
    ap.add_argument("--file", help="Input file (default: the one in the output's summary.json)")
    ap.add_argument("--workbench", help="Workbench folder (default: WORKBENCH_PATH)")
    ap.add_argument("--masters", help="Masters folder (default: <ENV>_MASTER_PATH)")
    ap.add_argument("--type-map", help="Defect type map (default: the one in the output's summary.json)")
    a = ap.parse_args()
    envname = m.active_env(a.env)
    out = a.out or os.getenv("S3_ROOT", "").rstrip("/") + f"/{m.OUT_DIR}/{envname}/latest"
    sep = "/" if out.startswith("s3://") else os.sep
    summary = read_json(out.rstrip("/\\") + sep + "summary.json")
    src_file = a.file or summary["dl_file"]
    wb = a.workbench or os.getenv("WORKBENCH_PATH", "").strip()
    masters = m.masters_path(envname, a.masters)
    print(f"  environment {envname}, output {out}\n  input {src_file}")

    # input, as the mapper sees it
    dl = m.read_any(src_file)
    dl.columns = [re.sub(r"[^0-9a-z]+", "_", str(c).strip().lower()).strip("_") for c in dl.columns]
    if a.input == "rmm":
        from rmm_workbench_map import rmm_to_dl
        dl = rmm_to_dl(dl)
    vid = os.getenv("DL_VENDOR_ID_COLUMN", "").strip() or "vendor_defect_id"
    dl = dl.apply(lambda c: c.map(lambda x: (x.strip() or None) if isinstance(x, str) else x))
    mode, sources = m.row_filter()
    if summary.get("row_filter", mode) != mode:
        sys.exit(f"The output was made with ROW_FILTER={summary['row_filter']}, .env now says {mode}: rerun the mapper.")
    dl = dl[m.selected(dl, vid, mode, sources)]
    dl = dl[m.real_code(dl["defect_code"])]  # the mapper leaves out test ids (D/TEST/...)
    dl["ucc"] = dl["ucc"].map(m.fix_ucc)  # the mapper matches and pushes the UCC with its 11th character 9 -> 0
    tmap_path = a.type_map or summary.get("defect_type_map")
    if not tmap_path:
        sys.exit("The output was made without the defect type map: rerun the mapper.")
    dl, _ = m.apply_type_map(dl, m.read_type_map(tmap_path))  # as the mapper: final type and asset before any match
    has_vid = dl[vid].notna()
    dl = dl.assign(_vid=has_vid, _line=m.is_line_type(dl), _key=m.norm(dl[vid]).where(has_vid, None))
    code_rows = dl.groupby("defect_code").size()

    wd = m.read_workbench_table(wb, "public.workbench_defects")
    wc = m.read_workbench_table(wb, "public.workbench_defect_children")
    P = m.read_workbench_table(out, "master_line_dl")
    C = m.read_workbench_table(out, "child_line_dl")
    M = m.read_workbench_table(out, "master_point")
    U = m.read_workbench_table(out, "unmatched")
    mdt = m.read_any(masters.rstrip("/\\") + sep + "master_defect_type.csv") if masters else None
    mup = m.read_any(masters.rstrip("/\\") + sep + "master_upc_project.csv") if masters else None

    ck = Checks()
    kids = wc.groupby("parent_id")["child_id"].apply(set)
    child_keys = wc.assign(_k=m.norm(wc["vendor_defect_id"])).groupby("parent_id")["_k"].apply(set)
    wd_key = dict(zip(wd["defect_id"], m.norm(wd["defect_id"])))
    by_code = dl.drop_duplicates("defect_code").set_index("defect_code")

    # ── coverage ──
    placed = pd.concat([P["defect_code"], M["defect_code"], U["defect_code"]])
    n = placed.value_counts()
    cov = pd.Series(dl["defect_code"].unique())
    ck.add("coverage: every input defect is in the output", cov.isin(n.index), pd.DataFrame({"defect_code": cov}))
    ck.add("coverage: no output row without an input row", pd.Series(n.index.isin(code_rows.index)),
           pd.DataFrame({"defect_code": n.index}))
    rows_placed = n.reindex(code_rows.index).fillna(0)
    ck.add("coverage: rows out = rows in, per defect_code", rows_placed == code_rows,
           pd.DataFrame({"defect_code": code_rows.index, "in": code_rows.values, "out": rows_placed.values}))

    # ── line or point by defect type ──
    for t, df, line in (("parent", P, True), ("unmatched", U, True), ("point", M, False)):
        ck.add(f"type: every {t} is a {'line' if line else 'point'} type", df["defect_code"].map(by_code["_line"]) == line,
               df[["defect_code"]].assign(defect_type=df["defect_code"].map(by_code["defect_type"])))

    # ── match: parents ──
    pv = P["defect_code"].map(by_code["_vid"])
    lone = P["workbench_parent_id"].map(txt).isin(["", "nan"])
    ck.add("parent: no workbench parent id only for rows without a vendor id", lone == ~pv.astype(bool),
           P[["defect_code", "workbench_parent_id"]])
    ck.add("parent: without a vendor id = 0 children", ~lone | (pd.to_numeric(P["child_count"]) == 0),
           P[["defect_code", "child_count"]])
    P_all, P = P, P[~lone].reset_index(drop=True)  # the workbench checks: parents with a workbench parent id
    pk = P["defect_code"].map(by_code["_key"])
    ok = [k in child_keys.get(p, set()) or k == wd_key.get(p) for k, p in zip(pk, P["workbench_parent_id"])]
    ck.add("parent: input vendor id is a child (or the parent) in the workbench", pd.Series(ok),
           pd.DataFrame({"defect_code": P["defect_code"], "vendor_id": pk, "workbench_parent_id": P["workbench_parent_id"]}))
    ck.add("parent: workbench parent has children", P["workbench_parent_id"].isin(kids.index),
           P[["defect_code", "workbench_parent_id"]])

    # ── match: points ──
    raw = M["raw_payload"].map(m.parse_json)
    wid = raw.map(lambda r: (r.get("workbench") or {}).get("defect_id"))
    via = raw.map(lambda r: (r.get("workbench") or {}).get("matched_via"))
    mk = M["defect_code"].map(by_code["_key"])
    mv = M["defect_code"].map(by_code["_vid"])
    all_keys = set(m.norm(wc["vendor_defect_id"]).dropna()) | set(wd_key.values())

    def point_ok(w, k, v, via_):
        none = txt(w) in ("", "nan")  # an empty workbench id can come back as None or NaN
        if via_ == "no vendor id":
            return none and not v
        if via_ == "vendor id not in workbench":
            return none and bool(v) and k not in all_keys
        if via_ == "workbench parent":
            return k in child_keys.get(w, set()) or k == wd_key.get(w)
        return bool(v) and k == wd_key.get(w) and w not in kids.index

    ck.add("point: workbench defect = the vendor id's (or none)", pd.Series([point_ok(*x) for x in zip(wid, mk, mv, via)]),
           pd.DataFrame({"defect_code": M["defect_code"], "vendor_id": mk, "workbench_defect_id": wid, "via": via}))
    ck.add("point: 'no vendor id' only for rows without one", pd.Series([(x == "no vendor id") == (not v)
                                                                        for x, v in zip(via, mv)]),
           pd.DataFrame({"defect_code": M["defect_code"], "via": via}))

    # ── match: unmatched really not in the workbench ──
    uk = U["defect_code"].map(by_code["_key"])
    uv = U["defect_code"].map(by_code["_vid"])
    first = U["reason"] == "vendor id not in workbench"
    no_kid_keys = {k for i, k in wd_key.items() if i not in kids.index}
    truth = {"vendor id not in workbench": lambda k, v: bool(v) and k not in all_keys,
             "workbench defect has no children": lambda k, v: k in no_kid_keys,
             "second DL row for an already matched parent": lambda k, v: k in all_keys}
    ck.add("unmatched: the reason is true", pd.Series([truth[r](k, v) for r, k, v in zip(U["reason"], uk, uv)]),
           pd.DataFrame({"defect_code": U["defect_code"], "vendor_id": uk, "reason": U["reason"]}))

    # ── children ──
    got = C.groupby("parent_id")["child_id"].apply(set)
    want = kids.reindex(P["workbench_parent_id"])
    ok = [got.get(p, set()) == (w if isinstance(w, set) else set()) for p, w in zip(P["workbench_parent_id"], want)]
    ck.add("children: exactly the workbench children of each parent", pd.Series(ok),
           pd.DataFrame({"workbench_parent_id": P["workbench_parent_id"],
                         "out": [len(got.get(p, ())) for p in P["workbench_parent_id"]],
                         "workbench": [len(w) if isinstance(w, set) else 0 for w in want]}))
    pid = dict(zip(wc["child_id"], wc["parent_id"]))
    ck.add("children: parent_id = the child's workbench parent", C["child_id"].map(pid) == C["parent_id"],
           C[["child_id", "parent_id"]])

    psd = dict(zip(P["workbench_parent_id"], P["survey_date"]))
    ck.add("children: survey_date = the parent's", pd.Series([txt(x) == txt(psd.get(p)) for x, p in zip(C["survey_date"], C["parent_id"])]),
           C[["child_id", "parent_id", "survey_date"]])

    P = P_all
    # ── values ──
    for t, df in (("master_point", M), ("master_line_dl", P)):
        for oc, ic in VALUE_COLS[t].items():
            if oc not in df.columns:
                continue
            inp = df["defect_code"].map(by_code[ic]) if ic in by_code.columns else pd.Series(None, index=df.index)
            ok = pd.Series([txt(x) == txt(y) for x, y in zip(df[oc], inp)])
            ck.add(f"value {t}.{oc} = input {ic}", ok,
                   pd.DataFrame({"defect_code": df["defect_code"], "output": df[oc], "input": inp}))

    # ── masters ──
    if mdt is not None and mup is not None:
        types, upcs = m.type_table(mdt), m.upc_table(mup)
        for t, df in (("master_point", M), ("master_line_dl", P)):
            ty = df["defect_code"].map(pd.Series([(m.find_type(types, t_, a_) or {}).get("id") for t_, a_ in
                                                  zip(by_code["defect_type"], by_code["asset_name"])], index=by_code.index))
            ck.add(f"master {t}.defect_type_id", pd.Series([txt(x) == txt(y) for x, y in zip(df["defect_type_id"], ty)]),
                   pd.DataFrame({"defect_code": df["defect_code"], "output": df["defect_type_id"], "master": ty}))
            u = df["defect_code"].map(by_code["ucc"]).map(lambda x: upcs.get(m.key(x)) or {})
            for oc, mc in (("upc_id", "id"), ("piu_id", "piu_id"), ("state_id", "state_id")):
                if oc in df.columns:
                    want = u.map(lambda r: r.get(mc))
                    ck.add(f"master {t}.{oc}", pd.Series([txt(x) == txt(y) for x, y in zip(df[oc], want)]),
                           pd.DataFrame({"defect_code": df["defect_code"], "output": df[oc], "master": want}))

    print(f"\n  input defects {dl['defect_code'].nunique():,} (without vendor id {int((~dl['_vid']).sum()):,})  ->  "
          f"parents {len(P):,}, children {len(C):,}, points {len(M):,}, unmatched {len(U):,}\n")
    failed = ck.report()

    # ── where are the unmatched vendor ids? (information, not a check) ──
    ids = U.loc[first.values, "defect_code"].map(by_code[vid]).dropna().unique()
    if len(ids):
        texts = {f"{t}.{c}": "\n".join(df[c].dropna().astype(str)).lower()
                 for t, df in (("workbench_defects", wd), ("workbench_defect_children", wc)) for c in df.columns}
        found, nowhere = {}, []
        for i in ids:
            core = (m.norm(pd.Series([i])).iloc[0] or "").lower()
            hits = [k for k, t in texts.items() if str(i).strip().lower() in t or (len(core) >= 6 and core in t)]
            for h in hits:
                found[h] = found.get(h, 0) + 1
            if not hits:
                nowhere.append(i)
        print(f"\n  unmatched vendor ids ({len(ids)}) searched as text in every workbench column:")
        for k, n in sorted(found.items(), key=lambda x: -x[1]):
            print(f"    found in {k:<45} {n:>5}")
        print(f"    found nowhere in the workbench                    {len(nowhere):>5}")
        print(f"    e.g. unmatched vendor ids: {list(ids[:3])}")
        print(f"    e.g. workbench child vendor ids: {list(wc['vendor_defect_id'].dropna().head(2))}, "
              f"workbench defect ids: {list(wd['defect_id'].dropna().head(2))}")

    print("\n  samples (input -> output)")
    for t, df in (("master_line_dl", P), ("master_point", M)):
        for _, r in df.head(3 if t == "master_point" else 2).iterrows():
            i = by_code.loc[r["defect_code"]]
            print(f"  {t}: {r['defect_code']}  vendor {i[vid]} -> "
                  f"{r.get('workbench_parent_id') or (m.parse_json(r.get('raw_payload')).get('workbench') or {}).get('defect_id')}"
                  f" | status {i['defect_status']} -> {r.get('current_status') or r.get('defect_status')}"
                  f" | type {i['defect_type']} -> id {r['defect_type_id']} | upc {i['ucc']} -> piu_id {r.get('piu_id')}")
    print("\n  RESULT:", "FAILED" if failed else "all checks passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
