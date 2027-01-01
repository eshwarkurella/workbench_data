"""Map the NHAI Datalake (DL) defect dump to the workbench parent / child defects, by vendor defect id.

Inputs (.env, local or s3://):
    DL_DUMP_PATH        the DL dump. A file, or a prefix / glob: the newest matching file is used,
                        e.g. s3://nhai-dhms-uat/data-lake-dump/Clean_RM_Dump/defect_details
    WORKBENCH_PATH      folder with public.workbench_defects and public.workbench_defect_children
                        (.parquet preferred, else .csv), i.e. the latest/<db>/ folder of export_to_s3.py
    ROW_FILTER          which DL rows to map: source (default) = every row of MATCH_SOURCES;
                        vendor_id = every row with a vendor id, whatever its source
    MATCH_SOURCES       DL sources to map with ROW_FILTER=source (default DASHCAM); blank = every source
    DEFECT_TYPE_MAP_PATH  the dashcam defect type map (Excel or CSV): raw name -> final defect type and asset;
                        default <S3_ROOT>/mappings/dashcam_defect_type_map.xlsx

First the defect type and asset are cleaned, before any join: defect_type_clean (the raw dashcam name) is looked up in
the defect type map and its final type and asset replace the input's (apply_type_map). Rows without a raw name, or with
one the map does not have, keep their own. The values as received stay in metadata / raw_payload.

Every row ROW_FILTER selects (any status) is mapped. The defect type decides line or point (is_line_type):
faded pavement marking, faded kerb painting, shoulder vegetation growth and cracking are line defects, all others
are points. The vendor id is compared after trimming, uppercasing and removing a trailing _<survey id>:
    line parent  a line type whose vendor id is a workbench PAR-… id, or the vendor_defect_id of a workbench child
                 (the DL carries one child's id), and that parent has children (one is enough). The DL row is the
                 parent; every workbench child of that parent goes to the child table, also those the DL lacks.
    point        every other type, with or without a vendor id; workbench data is added when the vendor id matches.
                 A line type without a vendor id is a line parent too, with workbench_parent_id empty and no children;
                 its key is the Datalake id (defect_code).
    unmatched    line types with a vendor id that cannot be linked to a workbench parent (not in the workbench, ...);
                 not pushed, the reason column says why.
    upc_not_in_master   points and line parents whose UPC is not in master_upc_project (dl_push.py skips them).

Output, under S3_ROOT (or --local folder), in <root>/dl_workbench_map/<env>/year=…/month=…/day=…/ and …/<env>/latest/
(<env>: the one set to true in .env - UAT / STAGING / DIC_STAGING / DIC_PROD - or --env)
(.parquet / .csv per EXPORT_FORMATS):
    master_point          master point table columns; DL row + workbench data in raw_payload (JSON)
    master_line_dl        master_line_dl columns + extra columns (DL and wb_* workbench values)
    child_line_dl  one row per workbench child; parent_id = workbench parent id (PAR-…), which is
                          workbench_parent_id in master_line_dl
    unmatched             line-type DL rows without a workbench parent (not pushed), with the reason
    summary.json

Usage:
    python dl_workbench_map.py                              # paths from .env, output to S3_ROOT
    python dl_workbench_map.py --local out                  # output to a local folder
    python dl_workbench_map.py --dl <file> --workbench <folder> --local out   # local inputs too
"""

import argparse
import fnmatch
import glob
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone

import pandas as pd
from dotenv import load_dotenv

from export_to_s3 import FORMATS, make_target, write_files

load_dotenv()

OUT_DIR = "dl_workbench_map"
TYPE_MAP_FILE = "mappings/dashcam_defect_type_map.xlsx"  # under S3_ROOT
ENVS = ["uat", "staging", "dic_staging", "dic_prod"]  # .env: UAT=true / STAGING=true / DIC_STAGING=true / DIC_PROD=true
# old single-template setting MASTER_PATH ({env}): folder name of each environment; S3 is case-sensitive
MASTER_DIRS = {"uat": "uat", "staging": "Staging", "dic_staging": "DIC_Staging", "dic_prod": "DIC_Prod"}


def masters_path(envname, cli=None):
    """Masters folder: --masters, else <ENV>_MASTER_PATH (e.g. DIC_PROD_MASTER_PATH), else MASTER_PATH with {env}."""
    if cli:
        return cli.strip()
    return (os.getenv(f"{envname.upper()}_MASTER_PATH", "").strip()
            or os.getenv("MASTER_PATH", "").strip().replace("{env}", MASTER_DIRS[envname]))


def in_folder(folder, name):
    sep = "/" if folder.startswith("s3://") else os.sep
    return folder.rstrip("/\\") + sep + name


def active_env(cli=None):
    """The DHMS environment to work on: --env, else the one set to true in .env (exactly one)."""
    if cli:
        if cli.lower() not in ENVS:
            sys.exit(f"--env must be one of {ENVS}")
        return cli.lower()
    on = [e for e in ENVS if os.getenv(e.upper(), "").strip().lower() in ("true", "1", "yes", "y")]
    if len(on) != 1:
        sys.exit(f"Set exactly one of {[e.upper() for e in ENVS]} to true in .env (or pass --env). Now true: {on}")
    return on[0]
DATA_EXT = (".csv", ".parquet", ".xlsx", ".xls")
SURVEY_ID = os.getenv("SURVEY_ID_REGEX") or r"N/[0-9]{5}/[0-9]{5}/[A-Z]{2}_[0-9]{3}_[0-9]{6}"
SUFFIX_RE = re.compile(rf"_{SURVEY_ID}$")
# real Datalake defect ids only (D/260909/0293); test rows like D/TEST/0001 are left out
DEFECT_CODE = os.getenv("DEFECT_CODE_REGEX") or r"D/[0-9]{6}/[0-9]{4,}"


def real_code(s):
    """True where the defect_code is a real Datalake defect id."""
    return s.fillna("").astype(str).str.strip().str.fullmatch(DEFECT_CODE)


def iso_utc(s):
    """last_update_date -> ISO text in UTC (None when empty / not a date), for comparing in dl_push.py."""
    t = pd.to_datetime(s, errors="coerce", utc=True)
    return t.map(lambda x: x.isoformat() if pd.notna(x) else None)

# ── target table columns (in table order) ────────────────────────────────────────────────────────────────
POINT_COLS = [
    "id", "source_system", "piu_id", "created_at", "updated_at", "defect_id", "defect_code",
    "ro", "piu", "state", "latitude", "longitude", "start_chainage", "end_chainage", "start_chainage_m",
    "end_chainage_m", "defect_raised_date", "defect_closed_date", "atr_status", "defect_image",
    "atr_image", "raw_payload", "state_id", "upc_id", "defect_type_id", "upc", "defect_status", "ro_id",
    "asset_type_id", "survey_vendor_id",
]
LINE_COLS = [
    "id", "defect_reference_id", "upc", "nh_number", "defect_type_id", "asset_type_id", "source_system",
    "contractor_id",
    "ae_ie_id", "nsv_zone_id", "region_id", "piu_id", "state_id", "assignment_error", "record_level", "current_status",
    "tat_seconds_total", "tat_started_at", "tat_paused_at", "tat_accumulated_paused_seconds",
    "tat_extension_seconds", "tat_due_at", "is_breached", "dedupe_close_validated", "last_reminder_at",
    "created_by", "updated_by", "created_at", "updated_at", "metadata", "dams_zone_id", "das_zone_id",
    "nsv_defect_id", "nsv_defect_base", "nsv_defect_level", "is_deleted", "deleted_at", "deleted_by",
    "penalty_breach_at",
]
# Defect type / asset name are not table columns (the tables hold defect_type_id / asset_type_id, filled later
# from the DB). The text values are kept for that lookup: in raw_payload (master_point) and metadata (line tables).
# extra DL columns kept on the parent (master_line_dl)
PARENT_DL_EXTRA = [
    "defect_id", "defect_code", "vendor_defect_id", "survey_id", "ro",
    "piu", "state", "latitude", "longitude", "start_chainage", "end_chainage", "start_chainage_m",
    "end_chainage_m", "defect_raised_date", "defect_closed_date", "atr_status", "defect_status",
]


# ── reading local or s3:// ───────────────────────────────────────────────────────────────────────────────
def _s3():
    import boto3
    return boto3.client("s3", region_name=os.getenv("AWS_REGION") or None)


def _split(uri):
    bucket, _, key = uri[len("s3://"):].partition("/")
    return bucket, key


def resolve_latest(path):
    """A file path stays as it is. A prefix / glob -> the newest data file it matches."""
    if path.startswith("s3://"):
        bucket, key = _split(path)
        s3 = _s3()
        if "*" not in key and not key.endswith("/"):
            try:
                s3.head_object(Bucket=bucket, Key=key)
                return path
            except Exception:
                pass
        prefix = key.split("*")[0]
        pattern = key if "*" in key else None
        objs = [o for p in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix)
                for o in p.get("Contents", [])
                if o["Key"].lower().endswith(DATA_EXT) and (pattern is None or fnmatch.fnmatch(o["Key"], pattern))]
        if not objs:
            sys.exit(f"No data file found under {path}")
        return f"s3://{bucket}/{max(objs, key=lambda o: o['LastModified'])['Key']}"
    if os.path.isfile(path):
        return path
    pat = path if "*" in path else (os.path.join(path, "*") if os.path.isdir(path) else path + "*")
    files = [f for f in glob.glob(pat) if f.lower().endswith(DATA_EXT)]
    if not files:
        sys.exit(f"No data file found for {path}")
    return max(files, key=os.path.getmtime)


def exists(path):
    if path.startswith("s3://"):
        bucket, key = _split(path)
        try:
            _s3().head_object(Bucket=bucket, Key=key)
            return True
        except Exception:
            return False
    return os.path.isfile(path)


def read_any(path, header=None):
    """CSV / Parquet / Excel, local or s3:// -> DataFrame of text (None for empty).
    header: of an Excel file, read the sheet that has this column (default: the first sheet)."""
    print(f"  reading {path}")
    if path.startswith("s3://"):
        bucket, key = _split(path)
        with tempfile.TemporaryDirectory() as tmp:
            local = os.path.join(tmp, os.path.basename(key))
            _s3().download_file(bucket, key, local)
            return read_any_local(local, header)
    return read_any_local(path, header)


def read_any_local(path, header=None):
    p = path.lower()
    if p.endswith(".csv"):
        df = pd.read_csv(path, dtype=str, keep_default_na=False, na_values=[""])
    elif p.endswith(".parquet"):
        df = pd.read_parquet(path)
    elif header:
        sheets = pd.read_excel(path, dtype=str, sheet_name=None)
        df = next((s for s in sheets.values() if key(header) in map(key, s.columns)), None)
        if df is None:
            sys.exit(f"No sheet with a column {header!r} in {path}. Sheets: {list(sheets)}")
    else:
        df = pd.read_excel(path, dtype=str)
    df = df.astype(object).where(df.notna(), None)
    return df.apply(lambda c: c.map(lambda v: None if v is None else str(v)))


def read_workbench_table(folder, name):
    for ext in (".parquet", ".csv"):
        path = folder.rstrip("/\\") + ("/" if folder.startswith("s3://") else os.sep) + name + ext
        if exists(path):
            return read_any(path)
    sys.exit(f"{name}.parquet / .csv not found in {folder}")


# ── helpers ──────────────────────────────────────────────────────────────────────────────────────────────
def norm(s):
    s = s.astype("string").str.strip().str.replace(SUFFIX_RE, "", regex=True)
    return s.str.strip().str.upper()


def jdump(o):
    """json.dumps for the jsonb columns: NaN / inf (empty cells) become null; Postgres rejects a bare NaN."""
    def fix(x):
        if isinstance(x, float) and (x != x or x in (float("inf"), float("-inf"))):
            return None
        if isinstance(x, dict):
            return {k: fix(v) for k, v in x.items()}
        if isinstance(x, (list, tuple)):
            return [fix(v) for v in x]
        return x
    return json.dumps(fix(o), ensure_ascii=False, default=str, allow_nan=False)


def parse_json(s):
    try:
        return json.loads(s) if isinstance(s, str) and s.strip() else {}
    except ValueError:
        return {}


def snake(k):
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", k).lower()


# the important workbench `data` keys, written as wb_<snake_case> columns (the full data goes to metadata): a fixed list, so the output always matches the
# table schema (sql/dl_workbench_map_tables.sql). Keys not listed here stay out; missing keys are empty.
WB_KEYS = ["startChainage", "endChainage", "startLat", "startLon", "severity", "imageUrl"]
WB_COLS = [f"wb_{snake(k)}" for k in WB_KEYS] + ["wb_start_chainage_m", "wb_end_chainage_m"]


def wb_columns(data_series):
    """workbench `data` JSON -> the WB_COLS columns (nested objects kept as JSON text)."""
    recs = data_series.map(parse_json)
    df = pd.DataFrame(
        [{f"wb_{snake(k)}": (json.dumps(r[k], ensure_ascii=False) if isinstance(r.get(k), (dict, list)) else r.get(k))
          for k in WB_KEYS} for r in recs],
        index=data_series.index, columns=WB_COLS[:-2],
    )
    df["wb_start_chainage_m"] = chainage_m(df["wb_start_chainage"])
    df["wb_end_chainage_m"] = chainage_m(df["wb_end_chainage"])
    return df


def chainage_m(s):
    """'20 + 099' / '20+099' -> 20099 (metres). A plain number is km, or already metres when above 5000
    (no road is 5000 km long; the workbench sometimes writes 1381211 for 1381+211)."""
    t = s.astype(object).where(s.notna(), None).map(lambda x: None if x is None else str(x).replace(" ", ""))
    num = lambda x: pd.to_numeric(x, errors="coerce").astype("float64")
    m = t.str.extract(r"^(\d+(?:\.\d+)?)\+(\d+(?:\.\d+)?)$")
    v = num(m[0]) * 1000 + num(m[1])
    plain = num(t)
    v = v.fillna(plain.where(plain > 5000, plain * 1000)).round(3)
    return v.astype("Int64") if (v.dropna() % 1 == 0).all() else v



# ── master tables: defect type and UPC project ───────────────────────────────────────────────────────────
# ids filled from master_upc_project (matched on the UPC: upc, then alternate_upcs)
# (dashcam data: only the dashcam zone das_zone_id; nsv_zone_id and dams_zone_id stay empty)
UPC_ID_COLS = ["region_id", "piu_id", "state_id", "contractor_id", "ae_ie_id", "das_zone_id"]


def key(v):
    """Compare text ignoring case, spaces and separators: 'Pavement _Cracking' = 'pavement_cracking'."""
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    return re.sub(r"[^0-9a-z]", "", str(v).lower())


def _truthy(x):
    return str(x).strip().lower() in ("true", "t", "1", "yes", "y")


def fix_ucc(u):
    """UCC as the project master knows it: when the 11th character is 9 it becomes 0 (the rest is unchanged)."""
    if isinstance(u, str) and len(u) >= 11 and u[10] == "9":
        return u[:10] + "0" + u[11:]
    return u


def upc_table(mup):
    """{UPC key: master_upc_project row}: the upc column first, then alternate_upcs."""
    out = {}
    if mup is None:
        return out
    rows = mup.to_dict("records")
    for r in rows:
        out.setdefault(key(r.get("upc")), r)
    for r in rows:
        for x in re.split(r"[\n,;|]+", str(r.get("alternate_upcs") or "")):
            k = key(x)
            if k:
                out.setdefault(k, r)
    out.pop("", None)
    return out


def type_table(mdt):
    """master_defect_type rows by (defect name, asset) and by defect name alone (first row when a name repeats)."""
    out = {}
    if mdt is None:
        return out
    for r in mdt.to_dict("records"):
        name = key(r.get("defect_name"))
        if name:
            out.setdefault((name, key(r.get("asset_type"))), r)
            out.setdefault(name, r)
    return out


def find_type(types, defect_type, asset):
    """The master row of this type and asset ("Other" and "Pothole" exist under two assets), else of the type alone."""
    return types.get((key(defect_type), key(asset))) or types.get(key(defect_type))


# ── defect type map: raw dashcam name -> final defect type and asset ─────────────────────────────────────────
def type_map_path(cli=None):
    """--type-map, else DEFECT_TYPE_MAP_PATH, else <S3_ROOT>/mappings/dashcam_defect_type_map.xlsx."""
    root = os.getenv("S3_ROOT", "").strip().rstrip("/")
    return (cli or os.getenv("DEFECT_TYPE_MAP_PATH", "")).strip() or (f"{root}/{TYPE_MAP_FILE}" if root else "")


def read_type_map(path):
    """{key(raw name): (final defect type, final asset)}. Stops when the file is missing or contradicts itself, so
    defects are never pushed with uncleaned types."""
    if not path or not exists(path):
        sys.exit(f"Defect type map not found: {path or '(no path)'}. Upload it there, or set DEFECT_TYPE_MAP_PATH in .env.")
    df = read_any(path, header="Final Defect Type")
    cols = {key(c): c for c in df.columns}
    raw = next((c for k, c in cols.items() if k.startswith("exceltypeofdefect")), df.columns[0])
    if "finalassetname" not in cols:
        sys.exit(f"Column 'Final Asset Name' not in the defect type map. Columns: {list(df.columns)}")
    out, clash = {}, []
    for r, t, a in zip(df[raw], df[cols["finaldefecttype"]], df[cols["finalassetname"]]):
        r, t, a = (str(x).strip() if x is not None else "" for x in (r, t, a))
        if not key(r) or not t:
            continue
        if out.setdefault(key(r), (t, a)) != (t, a):
            clash.append(r)
    if clash:
        sys.exit(f"The defect type map gives two different results for: {clash}")
    if not out:
        sys.exit(f"The defect type map has no rows: {path}")
    return out


def apply_type_map(df, tmap):
    """The rows with defect_type / asset_name replaced by the map's, looked up by defect_type_clean."""
    hit = df["defect_type_clean"].map(lambda x: tmap.get(key(x)))
    found = hit.notna()
    df = df.copy()
    df.loc[found, "defect_type"] = hit[found].map(lambda x: x[0])
    df.loc[found, "asset_name"] = hit[found].map(lambda x: x[1] or None)
    return df, found


def field(rows, col):
    """Series of master rows (dict / None) -> that column."""
    return rows.map(lambda r: (r or {}).get(col))


# ── line or point ────────────────────────────────────────────────────────────────────────────────────────
# line defects, compared with key() (case / spaces / separators ignored); every other type is a point.
# Every name is looked for in defect_type and in defect_type_clean: older dumps send e.g. vegetation as "Other" with
# the name in defect_type_clean, newer ones have "Shoulders Vegetation Growth" in defect_type itself
LINE_TYPES = {"pavementmarkingvisibility", "pavementmarkingfadednonvisible",  # faded pavement marking
              "paintingissuekerb", "kerbfadedpainting",                       # faded kerb painting
              "shouldersvegetationgrowth",                                    # shoulder vegetation growth
              "cracking", "pavementcracking", "pavementalligatorcracking"}    # cracking


def is_line_type(df):
    return df["defect_type"].map(key).isin(LINE_TYPES) | df["defect_type_clean"].map(key).isin(LINE_TYPES)


# ── which rows to map ─────────────────────────────────────────────────────────────────────────────────────
def row_filter():
    """(ROW_FILTER, sources) from .env: ('source', MATCH_SOURCES) or ('vendor_id', ())."""
    mode = os.getenv("ROW_FILTER", "").strip().lower() or "source"
    if mode not in ("source", "vendor_id"):
        sys.exit(f"ROW_FILTER must be source or vendor_id (got {mode!r})")
    if mode == "vendor_id":
        return mode, ()
    src = os.getenv("MATCH_SOURCES")
    return mode, tuple(s.strip() for s in (src if src is not None else "DASHCAM").split(",") if s.strip())


def selected(dl, vid_col, mode, sources):
    """True for the rows to map."""
    if mode == "vendor_id":
        return dl[vid_col].notna() & dl[vid_col].astype(str).str.strip().ne("")
    if not sources:
        return pd.Series(True, index=dl.index)
    return dl["source"].fillna("").str.strip().str.upper().isin({s.upper() for s in sources})


# ── mapping ──────────────────────────────────────────────────────────────────────────────────────────────
def build(dl, wd, wc, vid_col="vendor_defect_id", sources=("DASHCAM",), mdt=None, mup=None, mode="source", tmap=None):
    """Returns ({output name: DataFrame}, summary)."""
    dl_cols = list(dl.columns)
    has_vid = dl[vid_col].notna() & dl[vid_col].astype(str).str.strip().ne("")
    in_src = selected(dl, vid_col, mode, sources)
    ok_code = real_code(dl["defect_code"]) if "defect_code" in dl else pd.Series(True, index=dl.index)
    bad_code = dl[in_src & ~ok_code]
    v = dl[in_src & ok_code].copy()
    v["_vid"] = has_vid[v.index]
    # source's last update (RMM last_update_date; the DL dump has none): stored in metadata / raw_payload as
    # source_last_update, so dl_push.py only overwrites a row with newer data
    v["_src_ts"] = iso_utc(v["last_update_date"]) if "last_update_date" in v else None
    # trim leading / trailing spaces in every DL text value (e.g. "Other      " -> "Other"); blank -> None
    for c in dl_cols:
        v[c] = v[c].map(lambda x: (x.strip() or None) if isinstance(x, str) else x)
    # defect type and asset: cleaned with the defect type map before anything is matched
    for c in ("defect_type_clean", "asset_name"):
        if c not in v:
            v[c] = None
    v["_type_in"], v["_asset_in"] = v["defect_type"], v["asset_name"]
    v, mapped = apply_type_map(v, tmap or {})
    no_map = v.loc[v["defect_type_clean"].notna() & ~mapped, "defect_type_clean"]
    retyped = v["_type_in"].map(key) != v["defect_type"].map(key)
    v["_line"] = is_line_type(v)
    v["_key"] = norm(v[vid_col]).where(v["_vid"], None)
    # UCC: 11th character 9 -> 0; the converted value is matched with the master and pushed as upc,
    # the UCC as received is kept in metadata / raw_payload as "ucc"
    v["_ucc_in"] = v["ucc"]
    v["ucc"] = v["ucc"].map(fix_ucc)
    wc = wc.copy()
    wd = wd.copy()
    wc["_key"] = norm(wc["vendor_defect_id"])
    wd["_key"] = norm(wd["defect_id"])
    wd_data = dict(zip(wd["defect_id"], wd["data"]))

    kids_n = wc.groupby("parent_id").size()
    has_kids = wd[wd["defect_id"].isin(kids_n.index)]
    direct = v["_key"].map(dict(zip(has_kids["_key"], has_kids["defect_id"])))
    via_child = v["_key"].map(dict(zip(wc["_key"], wc["parent_id"])))
    direct, via_child = direct.where(v["_vid"], None), via_child.where(v["_vid"], None)  # no vendor id: no match
    v["workbench_parent_id"] = direct.fillna(via_child)
    v["matched_via"] = None
    v.loc[direct.notna(), "matched_via"] = "parent id"
    v.loc[direct.isna() & via_child.notna(), "matched_via"] = "child vendor_defect_id"
    v["start_chainage_m"] = chainage_m(v["start_chainage"])
    v["end_chainage_m"] = chainage_m(v["end_chainage"])
    # defect type and asset (after the defect type map; case / spaces / separators ignored), matched to
    # master_defect_type.defect_name and asset_type -> defect_type_id = asset_type_id = id, asset name = asset_type
    types, upcs = type_table(mdt), upc_table(mup)
    v["_type"] = v["defect_type"]
    v["_t"] = [find_type(types, t, a) for t, a in zip(v["_type"], v["asset_name"])]
    v["_u"] = v["ucc"].map(lambda u: upcs.get(key(u)))

    # ---- line parents: one DL row per workbench parent ----
    par = v[v["_line"] & v["workbench_parent_id"].notna()]
    par = par[~par["workbench_parent_id"].duplicated(keep="first")].copy()
    pinfo = par.set_index("workbench_parent_id")
    # line types without a vendor id: parents without a workbench parent id and without children
    lone = v[v["_line"] & ~v["_vid"]].copy()
    lone["matched_via"] = "no vendor id"
    par = pd.concat([par, lone])

    # ---- children: every workbench child of those parents ----
    dl_by_key = dict(zip(v["_key"], v["defect_id"]))
    ch = wc[wc["parent_id"].isin(par["workbench_parent_id"])].copy()
    ch["child_in_dl"] = ch["_key"].isin(dl_by_key.keys())
    ch["child_dl_defect_id"] = ch["_key"].map(dl_by_key)
    in_dl = ch.groupby("parent_id")["child_in_dl"].sum()

    # master_line_dl
    P = pd.DataFrame(None, index=par.index, columns=LINE_COLS, dtype=object)
    P["upc"] = par["ucc"]
    P["nh_number"] = field(par["_u"], "nh_number")
    P["defect_type_id"] = field(par["_t"], "id")
    P["asset_type_id"] = field(par["_t"], "id")
    for c in UPC_ID_COLS:
        P[c] = field(par["_u"], c)
    P["source_system"] = par["source"]
    P["record_level"] = "PARENT"
    P["current_status"] = par["defect_status"]
    P["is_breached"] = "true"  # DL defects are pushed as breached
    P["workbench_parent_id"] = par["workbench_parent_id"]
    P["matched_via"] = par["matched_via"]
    P["child_count"] = par["workbench_parent_id"].map(kids_n).fillna(0).astype(int)
    # upc_project_id: master_upc_project id of the UPC (empty = UPC not in the master; dl_push.py skips those)
    P["metadata"] = [jdump({"defect_type": t, "defect_type_clean": c, "asset_name": a, "dl_asset_name": da, "dl_defect_type": dt,
                                 "upc_project_id": u, "ucc": ui, "source_last_update": ts,
                                 "workbench": parse_json(wd_data.get(w))})
                     for t, c, a, da, dt, u, ui, w, ts in zip(par["defect_type"], par["defect_type_clean"],
                                                          field(par["_t"], "asset_type"), par["_asset_in"], par["_type_in"],
                                                          field(par["_u"], "id"), par["_ucc_in"],
                                                          par["workbench_parent_id"], par["_src_ts"])]
    for c in PARENT_DL_EXTRA:
        P[c] = par[c] if c in par else None
    P = P.rename(columns={"defect_id": "dl_defect_id"})
    P["survey_date"] = par["defect_raised_date"]  # survey date = the DL's defect raised date (all three tables)
    P = pd.concat([P, wb_columns(par["workbench_parent_id"].map(wd_data))], axis=1)

    # child_line_dl
    C = pd.DataFrame(None, index=ch.index, columns=["id", "parent_id", "child_id"] + LINE_COLS[1:], dtype=object)
    C["parent_id"] = ch["parent_id"]
    C["child_id"] = ch["child_id"]
    C["upc"] = ch["parent_id"].map(pinfo["ucc"])
    pu = ch["parent_id"].map(pinfo["_u"])
    C["nh_number"] = field(pu, "nh_number")
    for c in UPC_ID_COLS:
        C[c] = field(pu, c)
    C["source_system"] = ch["parent_id"].map(pinfo["source"])
    C["record_level"] = "CHILD"
    wbc = wb_columns(ch["data"])
    # defect type: the parent's (the DL has no row for most children)
    own = ch["data"].map(lambda s: parse_json(s).get("defectType"))
    ctype = ch["parent_id"].map(pinfo["_type"])
    ct = ch["parent_id"].map(pinfo["_t"])
    C["defect_type_id"] = field(ct, "id")
    C["asset_type_id"] = field(ct, "id")
    C["metadata"] = [jdump({"defect_type": t, "wb_defect_type": w, "asset_name": a, "upc_project_id": u,
                                 "ucc": ui,
                                 "workbench": {"created_by": cb, "created_at": ca, **parse_json(d)}})
                     for t, w, a, u, ui, cb, ca, d in zip(ctype, own, field(ct, "asset_type"), field(pu, "id"),
                                                          ch["parent_id"].map(pinfo["_ucc_in"]),
                                                          ch.get("created_by"), ch.get("created_at"), ch["data"])]
    C["current_status"] = wbc.get("wb_status")
    C["is_breached"] = "true"
    C["parent_dl_defect_id"] = ch["parent_id"].map(pinfo["defect_id"])
    C["position"] = ch["position"]
    C["is_middle"] = ch["is_middle"]
    C["child_vendor_defect_id"] = ch["vendor_defect_id"]
    C["is_dl_parent_row"] = (ch["child_dl_defect_id"] == C["parent_dl_defect_id"]).fillna(False)
    C["survey_id"] = ch["child_id"].str.extract(rf"_({SURVEY_ID})$")[0]
    C["survey_date"] = ch["parent_id"].map(pinfo["defect_raised_date"])  # the parent's
    C = pd.concat([C, wbc], axis=1)
    C["_pos"] = pd.to_numeric(C["position"], errors="coerce")
    C = C.sort_values(["parent_id", "_pos", "child_id"]).drop(columns="_pos")

    # ---- points: every type that is not a line type ----
    pts = v[~v["_line"]].copy()
    no_kids = wd[~wd["defect_id"].isin(kids_n.index)]
    single = pts["_key"].map(dict(zip(no_kids["_key"], no_kids["defect_id"]))).where(pts["_vid"], None)
    pts["workbench_defect_id"] = single.fillna(pts["workbench_parent_id"])
    up = lambda c: pts[c].map(lambda x: x.strip().upper() if isinstance(x, str) else None)  # .str fails on an all-empty column
    exact = up(vid_col) == up("workbench_defect_id")
    pts["matched_via"] = exact.map({True: "exact", False: "without _<survey id>"})
    pts.loc[single.isna() & pts["workbench_defect_id"].notna(), "matched_via"] = "workbench parent"
    pts.loc[pts["workbench_defect_id"].isna(), "matched_via"] = "vendor id not in workbench"
    pts.loc[~pts["_vid"], "matched_via"] = "no vendor id"
    pdata = pts["workbench_defect_id"].map(wd_data).map(parse_json)

    M = pd.DataFrame(None, index=pts.index, columns=POINT_COLS, dtype=object)
    for c in ["defect_id", "defect_code", "ro", "piu", "state", "latitude", "longitude", "start_chainage",
              "end_chainage", "start_chainage_m", "end_chainage_m", "defect_raised_date", "defect_closed_date",
              "atr_status", "defect_status"]:
        M[c] = pts[c]
    M["survey_date"] = pts["defect_raised_date"]
    M["source_system"] = pts["source"]
    M["upc"] = pts["ucc"]
    M["upc_id"] = field(pts["_u"], "id")
    M["piu_id"] = field(pts["_u"], "piu_id")
    M["state_id"] = field(pts["_u"], "state_id")
    M["defect_type_id"] = field(pts["_t"], "id")
    M["asset_type_id"] = field(pts["_t"], "id")
    # images: the DL's own when the dump has them, else the workbench image
    dl_img = pts["defect_image"] if "defect_image" in pts else pd.Series(None, index=pts.index)
    M["defect_image"] = dl_img.where(dl_img.notna(), pdata.map(lambda d: d.get("imageUrl")))
    if "atr_image" in pts:
        M["atr_image"] = pts["atr_image"]
    as_in = {"ucc": "_ucc_in", "defect_type": "_type_in", "asset_name": "_asset_in"}  # "dl": the values as received
    M["raw_payload"] = [
        jdump({"defect_type": r["_type"], "asset_name": (r["_t"] or {}).get("asset_type"),
                    "ucc": r["_ucc_in"], "source_last_update": r["_src_ts"],
                    "dl": {c: r[as_in.get(c, c)] for c in dl_cols},
                    "workbench": {"defect_id": r["workbench_defect_id"], "matched_via": r["matched_via"], **d}})
        for (_, r), d in zip(pts.iterrows(), pdata)
    ]

    # ---- unmatched: line types we cannot link to a workbench parent ----
    um = v[~v.index.isin(par.index) & ~v.index.isin(pts.index)].copy()
    um["reason"] = "vendor id not in workbench"
    um.loc[um["_key"].isin(no_kids["_key"].dropna()), "reason"] = "workbench defect has no children"
    um.loc[um["workbench_parent_id"].notna(), "reason"] = "second DL row for an already matched parent"
    U = um[dl_cols + ["reason"]]

    by_src = lambda s: s.fillna("<blank>").value_counts().to_dict()
    summary = {
        "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "row_filter": mode,
        "match_sources": list(sources) if sources else "all",
        "dl_rows_mapped_by_source": by_src(v["source"]),
        "dl_rows": int(len(dl)),
        "dl_rows_with_vendor_id": int(has_vid.sum()),
        "dl_rows_with_vendor_id_other_sources_skipped": int((has_vid & ~in_src).sum()),
        "dl_rows_mapped": int(len(v)),
        "line_type_rows": int(v["_line"].sum()),
        "point_type_rows": int((~v["_line"]).sum()),
        "defect_type_map_rows_matched": int(mapped.sum()),
        "defect_type_changed_by_map": int(retyped.sum()),
        "defect_type_changes": {f"{a} -> {b}": int(n) for (a, b), n in
                                v[retyped].groupby(["_type_in", "defect_type"], dropna=False).size()
                                .sort_values(ascending=False).head(10).items()},
        "raw_names_not_in_defect_type_map": by_src(no_map),
        "line_types": by_src(v.loc[v["_line"], "defect_type"]),
        "point_types": by_src(v.loc[~v["_line"], "defect_type"]),
        "master_line_dl": int(len(P)),
        "master_line_dl_without_vendor_id": int(len(lone)),
        "master_line_dl_by_source": by_src(P["source_system"]),
        "child_line_dl": int(len(C)),
        "children_in_dl": int(ch["child_in_dl"].sum()),
        "children_from_workbench_only": int((~ch["child_in_dl"]).sum()),
        "parents_by_child_count": {str(k): int(n) for k, n in P["child_count"].value_counts().sort_index().items()},
        "master_point": int(len(M)),
        "master_point_by_source": by_src(M["source_system"]),
        "master_point_without_vendor_id": int((~pts["_vid"]).sum()),
        "master_point_by_match": by_src(pts["matched_via"]),
        "skipped_defect_code_not_real": int(len(bad_code)),
        "skipped_defect_code_examples": bad_code["defect_code"].dropna().astype(str).head(5).tolist()
        if "defect_code" in bad_code else [],
        "unmatched": int(len(U)),
        "unmatched_by_reason": U["reason"].value_counts().to_dict(),
        "check_parents_points_unmatched": int(len(P) + len(M) + len(U)),
        "parents_by_defect_type_clean": par["defect_type_clean"].fillna("<blank>").value_counts().to_dict(),
        "masters_loaded": {"master_defect_type": mdt is not None, "master_upc_project": mup is not None},
        "defect_type_not_in_master": {
            "points": pts.loc[pts["_t"].isna(), "_type"].fillna("<blank>").value_counts().to_dict(),
            "parents": par.loc[par["_t"].isna(), "_type"].fillna("<blank>").value_counts().to_dict(),
            "children": ctype[ct.isna()].fillna("<blank>").value_counts().to_dict(),
        },
        "upc_not_in_master": pd.concat([pts.loc[pts["_u"].isna(), "ucc"], par.loc[par["_u"].isna(), "ucc"]])
                             .fillna("<blank>").value_counts().to_dict(),
    }
    # rows dl_push.py skips because the UPC is not in master_upc_project (they are still in master_point /
    # master_line_dl with an empty UPC id); one file to hand to the app team
    def no_upc(df, kind, wb_col):
        x = df[df["_u"].isna()]
        get = lambda c: x[c] if c in x else pd.Series(None, index=x.index, dtype=object)
        return pd.DataFrame({"kind": kind, "upc": get("ucc"), "defect_code": get("defect_code"),
                             "defect_id": get("defect_id"), "vendor_defect_id": get("vendor_defect_id"),
                             "source": get("source"), "defect_type": get("_type") if "_type" in x else get("defect_type"),
                             "defect_status": get("defect_status"), "workbench_id": get(wb_col)})
    NU = pd.concat([no_upc(pts, "point", "workbench_defect_id"), no_upc(par, "line parent", "workbench_parent_id")])
    NU["children"] = NU["workbench_id"].map(kids_n).where(NU["kind"] == "line parent")
    summary["upc_not_in_master_rows"] = int(len(NU))
    summary["ucc_9_to_0_rows"] = int((v["ucc"] != v["_ucc_in"]).fillna(False).sum())
    out = {"master_point": M, "master_line_dl": P, "child_line_dl": C, "unmatched": U, "upc_not_in_master": NU}
    return {k: df.reset_index(drop=True) for k, df in out.items()}, summary


# ── main ─────────────────────────────────────────────────────────────────────────────────────────────────
def main(name="DL", path_setting="DL_DUMP_PATH", to_dl=None, in_masters=None):
    """name / path_setting / to_dl: rmm_workbench_map.py reuses this with its own input, turned into DL columns.
    in_masters: the input's file name in the environment's masters folder (RMM: datalake_rmm_defect.csv); then the
    input is --input, else <ENV>_<path_setting>, else that file in the masters folder (not the global setting)."""
    ap = argparse.ArgumentParser(description=f"Map the {name} defects to workbench parent / child defects")
    ap.add_argument("--dl", "--input", dest="dl",
                    help=f"{name} file / prefix / glob (default: {path_setting} in .env)")
    ap.add_argument("--workbench", help="Folder with the workbench tables (default: WORKBENCH_PATH in .env)")
    ap.add_argument("--masters", help="Folder with master_defect_type.csv / master_upc_project.csv "
                                      "(default: <ENV>_MASTER_PATH in .env)")
    ap.add_argument("--type-map", help="Defect type map, Excel or CSV (default: DEFECT_TYPE_MAP_PATH in .env)")
    ap.add_argument("--date", help="Output folder date YYYY-MM-DD (default: today, UTC)")
    ap.add_argument("--local", help="Write into this local folder instead of S3_ROOT (for testing)")
    ap.add_argument("--env", help=f"One of {ENVS} (default: the one set to true in .env)")
    a = ap.parse_args()
    envname = active_env(a.env)
    print(f"  environment: {envname}")

    masters = masters_path(envname, a.masters)
    env_setting = f"{envname.upper()}_{path_setting}"
    if in_masters:
        dl_path = a.dl or os.getenv(env_setting, "").strip() or (in_folder(masters, in_masters) if masters else "")
        need = f"{envname.upper()}_MASTER_PATH (or {env_setting})"
    else:
        dl_path = a.dl or os.getenv(env_setting, "").strip() or os.getenv(path_setting, "").strip()
        need = path_setting
    wb_path = a.workbench or os.getenv("WORKBENCH_PATH", "").strip()
    if not dl_path or not wb_path:
        sys.exit(f"Set {need} and WORKBENCH_PATH in .env (or pass --input / --workbench).")
    vid_col = os.getenv("DL_VENDOR_ID_COLUMN", "").strip() or "vendor_defect_id"
    mode, sources = row_filter()

    tmap_path = type_map_path(a.type_map)
    tmap = read_type_map(tmap_path)

    target = make_target(a.local)
    d = datetime.fromisoformat(a.date).date() if a.date else datetime.now(timezone.utc).date()
    day_parts = (OUT_DIR, envname, f"year={d.year}", f"month={d.month:02d}", f"day={d.day:02d}")
    latest = (OUT_DIR, envname, "latest")

    dl_file = resolve_latest(dl_path)
    dl = read_any(dl_file)
    # header spelling differs between dumps ('Vendor Defect Id' vs 'vendor_defect_id'): use snake_case
    dl.columns = [re.sub(r"[^0-9a-z]+", "_", str(c).strip().lower()).strip("_") for c in dl.columns]
    if to_dl:
        dl = to_dl(dl)
    wd = read_workbench_table(wb_path, "public.workbench_defects")
    wc = read_workbench_table(wb_path, "public.workbench_defect_children")
    if vid_col not in dl.columns:
        sys.exit(f"Column {vid_col!r} not in the DL dump (set DL_VENDOR_ID_COLUMN). Columns: {list(dl.columns)}")

    mdt = mup = None
    if masters:
        mdt = read_any(in_folder(masters, "master_defect_type.csv"))
        mup = read_any(in_folder(masters, "master_upc_project.csv"))
    else:
        print(f"  {envname.upper()}_MASTER_PATH not set: defect type and UPC ids left empty")

    outputs, summary = build(dl, wd, wc, vid_col, sources, mdt, mup, mode, tmap)
    summary = {"input": name, "environment": envname, "dl_file": dl_file, "workbench_path": wb_path, "master_path": masters,
               "defect_type_map": tmap_path,
               **summary}

    with tempfile.TemporaryDirectory() as tmp:
        for name, df in outputs.items():
            for f in write_files(df, tmp, name):
                target.upload(os.path.join(tmp, f), *day_parts, f)
                os.remove(os.path.join(tmp, f))
        sp = os.path.join(tmp, "summary.json")
        with open(sp, "w", encoding="utf-8") as fh:
            json.dump(summary, fh, indent=2)
        target.upload(sp, *day_parts, "summary.json")
    target.replace_folder(day_parts, latest)

    show = ["input", "environment", "dl_file", "row_filter", "match_sources", "dl_rows_mapped_by_source", "dl_rows_with_vendor_id", "dl_rows_with_vendor_id_other_sources_skipped",
            "dl_rows_mapped", "defect_type_map", "defect_type_map_rows_matched", "defect_type_changed_by_map", "defect_type_changes",
            "raw_names_not_in_defect_type_map", "line_type_rows", "point_type_rows", "line_types", "point_types", "master_line_dl", "master_line_dl_without_vendor_id", "child_line_dl", "children_from_workbench_only",
            "master_point", "master_point_by_match", "skipped_defect_code_not_real", "unmatched", "unmatched_by_reason",
            "check_parents_points_unmatched", "defect_type_not_in_master",
            "ucc_9_to_0_rows", "upc_not_in_master_rows", "upc_not_in_master"]
    print(json.dumps({k: summary[k] for k in show}, indent=2))
    print(f"Formats {', '.join(FORMATS)}\n  written to {target.show(*day_parts)}\n  latest     {target.show(*latest)}")


if __name__ == "__main__":
    main()
