"""Sync the DL line parents, children and points (output of dl_workbench_map.py) into the DHMS Postgres tables.

UPSERT: each run compares today's output with the rows already in the database:
    new        (key not in the table)              -> inserted
    changed    (key in the table, status differs)  -> current_status, defect_status, atr_status, defect_closed_date
                                                      updated (+ updated_at); a row marked deleted that is
                                                      back is un-deleted
    missing    (in the table, not in today's file) -> left as it is (RMM stops sending a defect once it is
                                                      Closed and delivered; a missing row is not deleted)
Newer data wins: the source's last_update_date (RMM) is kept in metadata / raw_payload as source_last_update. A row
is updated only when the incoming date is newer than the stored one; a row without a stored date (e.g. loaded from
the DL dump) takes any change, and undated data (DL dump) never overwrites a row that has a date.
--delete-missing: the old full sync (missing rows marked is_deleted = true, deleted_at = now()); only for a file that
holds every defect.
Keys: master_line_dl.workbench_parent_id (defect_code when it is empty: defects without a vendor id), child_line_dl.child_id, master_point.defect_code (D/261206/0001).
Points: status, atr_status, defect_closed_date, atr_image are compared.

DRY RUN by default: everything runs inside one transaction, which is rolled back. --apply commits.

    python dl_push.py                    # dry run, input = <S3_ROOT>/dl_workbench_map/<env>/latest/
    python dl_push.py --env staging      # another environment for this run (default: the one true in .env)
    python dl_push.py --apply            # write
    python dl_push.py --from out/dl_workbench_map/latest   # input from a local folder

  * Inserted: master_line_dl rows whose UPC is in master_upc_project (metadata.upc_project_id), and their
    children. "Gone" is judged on the whole dump, so a row skipped only for its UPC is not marked deleted.
  * Only the columns the target table has (read from the database); id is left to the database; columns
    empty in every row are not sent and a NOT NULL column with a default gets the default when empty.
  * Child -> parent: a numeric / uuid child parent_id gets the parent's database id, a text one the
    workbench parent id (PAR-...).
  * Safety (--delete-missing only): when more than MAX_DELETE_SHARE (default 0.2) of the active rows would be
    marked deleted (e.g. a broken or partial dump), the run stops unless --allow-mass-delete.
  * An empty table in the output (e.g. an RMM batch with no line parents) is skipped.
  * master_point also holds other sources: only rows whose source_system is one of ours (the sources in
    today's output, e.g. DASHCAM) are compared, updated or marked deleted. Points need upc_id (UPC in the
    master) to be inserted. --no-points skips master_point.
  * Lines and children are written with is_breached = true (set by dl_workbench_map.py).

Settings (.env): the environment set to true (UAT / STAGING / DIC_STAGING / DIC_PROD) and its database
<ENV>_DB_HOST / _PORT / _NAME / _USER / _PASSWORD (e.g. UAT_DB_NAME), TARGET_DB_SCHEMA (public), TARGET_PARENT_TABLE (master_line_dl), TARGET_CHILD_TABLE (child_line_dl),
TARGET_POINT_TABLE (master_point), MAX_DELETE_SHARE (0.2). A report is written to reports/dl_push_<time>.json.
"""

import argparse
import json
import os
import sys
import traceback
from datetime import datetime, timezone

import pandas as pd
import psycopg2
from dotenv import load_dotenv
from psycopg2 import sql
from psycopg2.extras import execute_values

from dl_workbench_map import ENVS, OUT_DIR, active_env, read_workbench_table

load_dotenv()

NUMERIC = {"smallint", "integer", "bigint", "numeric", "uuid"}


def env(name, fallback=None, default=""):
    v = os.getenv(name, "").strip()
    return v or (os.getenv(fallback, "").strip() if fallback else "") or default


def connect(envname):
    """The environment's database: <ENV>_DB_HOST / _PORT / _NAME / _USER / _PASSWORD, e.g. UAT_DB_NAME."""
    p = envname.upper() + "_DB_"
    missing = [p + k for k in ("HOST", "NAME", "USER") if not env(p + k)]
    if missing:
        sys.exit(f"Set {missing} in .env for the {envname} environment.")
    return psycopg2.connect(host=env(p + "HOST"), port=env(p + "PORT", default="5432"), user=env(p + "USER"),
                            password=env(p + "PASSWORD"), dbname=env(p + "NAME")), env(p + "NAME")


def table_columns(cur, schema, table):
    """{column: {type, not_null, default, required}}; required = NOT NULL without a default."""
    cur.execute("""SELECT column_name, data_type, is_nullable = 'NO', column_default, is_identity = 'YES'
                   FROM information_schema.columns WHERE table_schema = %s AND table_name = %s
                   ORDER BY ordinal_position""", (schema, table))
    cols = {r[0]: {"type": r[1], "not_null": r[2], "default": r[3], "required": r[2] and r[3] is None and not r[4]}
            for r in cur.fetchall()}
    if not cols:
        sys.exit(f"Table {schema}.{table} not found in the target database.")
    return cols


def clean(v):
    if v is None:
        return None
    s = str(v)
    return None if s.strip() == "" or s in ("nan", "NaN", "None", "<NA>") else s


def rows_for(df, cols):
    return [tuple(clean(v) for v in r) for r in df[cols].itertuples(index=False, name=None)]


def usable(df, table_cols):
    """Output columns the table has, minus id and minus columns empty in every row (the DB default applies)."""
    return [c for c in df.columns if c in table_cols and c != "id" and df[c].map(clean).notna().any()]


def template(cols, table_cols):
    """VALUES row template: a NOT NULL column with a default gets the default when our value is empty."""
    parts = []
    for c in cols:
        d = table_cols[c]
        parts.append(f"COALESCE(%s, {d['default'].replace('%', '%%')})" if d["not_null"] and d["default"] else "%s")
    return "(" + ", ".join(parts) + ")"


def required_problems(table, df, cols, table_cols, skip=()):
    """NOT NULL columns without a default that we leave empty (whole column or some rows)."""
    out = []
    for c, d in table_cols.items():
        if not d["required"] or c == "id" or c in skip:
            continue
        if c not in cols:
            out.append(f"{table}.{c} (no value)")
        else:
            n = int(df[c].map(clean).isna().sum())
            if n:
                out.append(f"{table}.{c} (empty in {n} rows)")
    return out


def tbl(schema, t):
    return sql.SQL("{}.{}").format(sql.Identifier(schema), sql.Identifier(t))


def bad_json(t, df, cols, tcols):
    """json / jsonb columns whose value Postgres would reject: [table.column: n rows, e.g. value]."""
    def ok(v):
        try:
            json.loads(v, parse_constant=lambda x: 1 / 0)
            return True
        except Exception:
            return False
    out = []
    for c in cols:
        if tcols[c]["type"] in ("json", "jsonb"):
            vals = [s for s in (clean(v) for v in df[c]) if s is not None and not ok(s)]  # NaN / empty skipped
            if vals:
                out.append(f"{t}.{c}: {len(vals):,} rows, e.g. {vals[0][:300]!r}")
    return out


def insert(cur, schema, t, df, cols, tcols, returning=False):
    if not len(df):
        return []
    df = json_images(df, cols, tcols)
    bad = bad_json(t, df, cols, tcols)
    if bad:
        raise RuntimeError(f"not valid JSON for a json column (rerun dl_workbench_map.py?): {bad}")
    stmt = sql.SQL("INSERT INTO {} ({}) VALUES %s" + (" RETURNING id" if returning else "")).format(
        tbl(schema, t), sql.SQL(", ").join(map(sql.Identifier, cols)))
    return execute_values(cur, stmt, rows_for(df, cols), template=template(cols, tcols),
                          page_size=max(len(df), 1) if returning else 1000, fetch=returning) or []


def update_rows(cur, schema, t, key, cols, rows, tcols, scope=None, stamp=None):
    """rows [(key, value per col)] -> those columns set, un-deleted, updated_at = now().
    scope (column, values): only rows whose column is one of the values (e.g. our source_system).
    stamp: json column (metadata / raw_payload); each row then ends with its source_last_update, which is
    written into that column (the rest of the JSON is kept)."""
    if not rows:
        return 0
    stamp = stamp if stamp in tcols else None
    if not stamp and rows and len(rows[0]) > len(cols) + 1:
        rows = [r[:len(cols) + 1] for r in rows]
    sets = [sql.SQL("{} = v.{}" + ("" if tcols[c]["type"] in TEXT else "::" + tcols[c]["type"])).format(
        sql.Identifier(c), sql.Identifier(c)) for c in cols] + \
        [sql.SQL(x) for c, x in (("is_deleted", "is_deleted = false"), ("deleted_at", "deleted_at = NULL"),
                                 ("updated_at", "updated_at = now()")) if c in tcols]
    if stamp:
        sets.append(sql.SQL("{c} = CASE WHEN v._ts IS NULL THEN t.{c} ELSE (COALESCE(NULLIF(t.{c}::text, '')::jsonb, "
                            "'{{}}'::jsonb) || jsonb_build_object('source_last_update', v._ts))::" + tcols[stamp]["type"] +
                            " END").format(c=sql.Identifier(stamp)))
    where = sql.SQL("t.{} = v.k").format(sql.Identifier(key))
    if scope:
        where += sql.SQL(" AND (t.{c} = ANY({v}::text[]) OR t.{c} IS NULL)").format(
            c=sql.Identifier(scope[0]), v=sql.Literal(list(scope[1])))
    stmt = sql.SQL("UPDATE {} AS t SET {} FROM (VALUES %s) AS v({}) WHERE {}").format(
        tbl(schema, t), sql.SQL(", ").join(sets),
        sql.SQL(", ").join(map(sql.Identifier, ["k"] + cols + (["_ts"] if stamp else []))), where)
    execute_values(cur, stmt, rows, page_size=1000)
    return len(rows)


def mark_deleted(cur, schema, t, key, keys, tcols, scope=None):
    if not keys:
        return 0
    sets = ["is_deleted = true", "deleted_at = now()"] + (["updated_at = now()"] if "updated_at" in tcols else [])
    q = sql.SQL("UPDATE {} SET " + ", ".join(sets) + " WHERE {} = ANY(%s) AND is_deleted IS NOT TRUE").format(
        tbl(schema, t), sql.Identifier(key))
    args = [list(keys)]
    if scope:
        q += sql.SQL(" AND {} = ANY(%s)").format(sql.Identifier(scope[0]))
        args.append(list(scope[1]))
    cur.execute(q, args)
    return cur.rowcount


def as_json_list(v):
    """A plain URL (or comma-separated URLs) -> '["url", ...]', the app's format for json image columns.
    A value that is already JSON is kept."""
    v = clean(v)
    if v is None:
        return None
    try:
        json.loads(v, parse_constant=lambda x: 1 / 0)
        return v
    except Exception:
        return json.dumps([u.strip() for u in v.split(",") if u.strip()], ensure_ascii=False)


def json_images(df, cols, tcols):
    """Image columns that are json in the table get the JSON list format."""
    fix = [c for c in cols if "image" in c and tcols[c]["type"] in ("json", "jsonb")]
    return df.assign(**{c: df[c].map(as_json_list) for c in fix}) if fix and len(df) else df


def stamp_of(js):
    """source_last_update from our metadata / raw_payload JSON text (None when absent)."""
    try:
        return (json.loads(js) if isinstance(js, str) and js.strip() else {}).get("source_last_update")
    except ValueError:
        return None


def newer(incoming, stored):
    """May data dated `incoming` overwrite a row dated `stored`? Undated data never overwrites dated data."""
    if not stored:
        return True
    if not incoming:
        return False
    try:
        return pd.Timestamp(incoming) > pd.Timestamp(stored)
    except (ValueError, TypeError):
        return True


def same(a, b):
    if isinstance(b, (list, dict)):  # json column read back from the DB
        try:
            return json.loads(clean(a) or "null") == b
        except ValueError:
            return False
    if isinstance(b, datetime) and clean(a):
        try:
            return pd.Timestamp(a).tz_localize(None) == pd.Timestamp(b).tz_localize(None)
        except (ValueError, TypeError):
            return False
    return (clean(a) or "").strip().lower() == (clean(b) or "").strip().lower()


def too_many(t, gone, active, max_share):
    return [f"{t}: {gone:,} of {active:,} active"] if active and gone > max(50, max_share * active) else []


TEXT = {"text", "character varying", "character"}
POINT_UPDATE = ["defect_status", "atr_status", "defect_closed_date", "atr_image"]
LINE_UPDATE = ["current_status", "defect_status", "atr_status", "defect_closed_date"]


def sync_points(cur, schema, t, M_all, max_share, delete_missing=False):
    """master_point holds other sources too: only rows whose source_system is one of ours (the sources in today's
    output, e.g. DASHCAM) are compared, updated or marked deleted. Key: defect_code (D/261206/0001: DL defect_code = RMM datalake_defect_id).
    Returns (mass-delete problems, apply()) so the safety check runs before anything is written."""
    cols = table_columns(cur, schema, t)
    need = [f"{t}.{c}" for c in ("defect_code", "source_system", "is_deleted", "deleted_at") if c not in cols]
    if need:
        raise RuntimeError(f"the point sync needs these columns: {need}")
    sources = sorted(set(M_all["source_system"].dropna()))
    M = M_all[M_all["upc_id"].map(clean).notna() & M_all["defect_code"].map(clean).notna()].drop_duplicates("defect_code")
    use = usable(M, cols)
    M = json_images(M, use, cols)
    problems = required_problems(t, M, use, cols) if len(M) else []
    if problems:
        raise RuntimeError(f"NOT NULL columns (no default) we have no value for: {problems}")
    upd = [c for c in POINT_UPDATE if c in use]
    stored = (sql.SQL("NULLIF(raw_payload::text, '')::jsonb ->> 'source_last_update'") if "raw_payload" in cols
              else sql.SQL("NULL"))
    cur.execute(sql.SQL("SELECT defect_code, is_deleted, {}{} FROM {} WHERE defect_code IS NOT NULL AND (source_system = ANY(%s::text[]) "
                        "OR (source_system IS NULL AND defect_code = ANY(%s)))"  # DL rows can have a blank source
                        ).format(stored, sql.SQL("").join(sql.SQL(", {}").format(sql.Identifier(c)) for c in upd),
                                 tbl(schema, t)), (sources, M["defect_code"].tolist()))
    db = {r[0]: {"deleted": bool(r[1]), "ts": r[2], "vals": r[3:]} for r in cur.fetchall()}
    today = set(M_all["defect_code"].dropna())
    gone = [k for k, v in db.items() if not v["deleted"] and k not in today] if delete_missing else []
    new = M[~M["defect_code"].isin(db.keys())]
    ts = M["raw_payload"].map(stamp_of) if "raw_payload" in M else pd.Series(None, index=M.index)
    chg, older = [], 0
    for (k, *vals), s in zip(M[["defect_code"] + upd].itertuples(index=False, name=None), ts):
        if k not in db or not (db[k]["deleted"] or not all(same(x, y) for x, y in zip(vals, db[k]["vals"]))):
            continue
        if newer(s, db[k]["ts"]):
            chg.append(tuple([k] + [clean(x) for x in vals] + [s]))
        else:
            older += 1
    mass = too_many(t, len(gone), sum(not v["deleted"] for v in db.values()), max_share)

    def apply():
        insert(cur, schema, t, new, use, cols)
        scope = ("source_system", sources)
        return {"points_in_file": len(M_all), "points_skipped_upc_not_in_master": len(M_all) - len(M),
                "point_sources": sources, "points_in_table_before": len(db), "points_inserted": len(new),
                "points_updated": update_rows(cur, schema, t, "defect_code", upd, chg, cols, scope, stamp="raw_payload"),
                "points_updated_columns": upd,
                "points_not_updated_db_newer": older,
                "points_marked_deleted": mark_deleted(cur, schema, t, "defect_code", gone, cols, scope),
                t: {"columns_written": use, "output_columns_not_in_table": [c for c in M.columns if c not in cols],
                    "table_columns_left_empty": [c for c in cols if c not in use and c != "id"]}}
    return mass, apply


def link_parents(cur, schema, t, P, cols):
    """A defect that was pushed without a vendor id (workbench_parent_id empty) and now has one: its row gets the
    workbench parent id and data, so it is not inserted a second time. Status follows the normal update after this."""
    cur.execute(sql.SQL("SELECT defect_code FROM {} WHERE workbench_parent_id IS NULL AND defect_code = ANY(%s)").format(
        tbl(schema, t)), (P["defect_code"].dropna().tolist(),))
    codes = {r[0] for r in cur.fetchall()}
    if not codes:
        return 0
    cur.execute(sql.SQL("SELECT workbench_parent_id FROM {} WHERE workbench_parent_id = ANY(%s)").format(
        tbl(schema, t)), (P["workbench_parent_id"].tolist(),))
    taken = {r[0] for r in cur.fetchall()}
    L = P[P["defect_code"].isin(codes) & ~P["workbench_parent_id"].isin(taken)].drop_duplicates("defect_code")
    if not len(L):
        return 0
    use = [c for c in L.columns if c in cols and
           (c in ("workbench_parent_id", "matched_via", "child_count", "vendor_defect_id", "survey_id") or c.startswith("wb_"))]
    L = json_images(L, use, cols)
    wb = L["metadata"].map(lambda s: json.dumps((json.loads(s) if s else {}).get("workbench") or {}))
    rows = [tuple([k] + [clean(x) for x in vals] + [w])
            for (k, *vals), w in zip(L[["defect_code"] + use].itertuples(index=False, name=None), wb)]
    sets = [sql.SQL("{c} = v.{c}::" + cols[c]["type"]).format(c=sql.Identifier(c)) for c in use]
    if "metadata" in cols:
        sets.append(sql.SQL("metadata = (COALESCE(NULLIF(t.metadata::text, '')::jsonb, '{{}}'::jsonb) || "
                            "jsonb_build_object('workbench', v._wb::jsonb))::" + cols["metadata"]["type"]).format())
    execute_values(cur, sql.SQL("UPDATE {} AS t SET {} FROM (VALUES %s) AS v({}) "
                                "WHERE t.defect_code = v.k AND t.workbench_parent_id IS NULL").format(
        tbl(schema, t), sql.SQL(", ").join(sets), sql.SQL(", ").join(map(sql.Identifier, ["k"] + use + ["_wb"]))),
        rows, page_size=1000)
    return len(rows)


def sync_lone_parents(cur, schema, t, L, use, cols, upd, stored):
    """Line parents without a vendor id (workbench_parent_id empty): inserted / updated by defect_code, the Datalake id."""
    L = L[L["defect_code"].map(clean).notna()].drop_duplicates("defect_code")
    cur.execute(sql.SQL("SELECT defect_code, is_deleted, {}, {} FROM {} WHERE defect_code = ANY(%s)").format(
        stored, sql.SQL(", ").join(map(sql.Identifier, upd)), tbl(schema, t)), (L["defect_code"].tolist(),))
    db = {r[0]: {"deleted": bool(r[1]), "ts": r[2], "vals": r[3:]} for r in cur.fetchall()}
    chg, older = [], 0
    for (k, *vals), s in zip(L[["defect_code"] + upd].itertuples(index=False, name=None), L["metadata"].map(stamp_of)):
        if k not in db or not (db[k]["deleted"] or not all(same(x, y) for x, y in zip(vals, db[k]["vals"]))):
            continue
        if newer(s, db[k]["ts"]):
            chg.append(tuple([k] + [clean(x) for x in vals] + [s]))
        else:
            older += 1
    new = L[~L["defect_code"].isin(db.keys())]
    insert(cur, schema, t, new, use, cols)
    return {"parents_without_vendor_id_in_file": len(L), "parents_without_vendor_id_inserted": len(new),
            "parents_without_vendor_id_updated": update_rows(cur, schema, t, "defect_code", upd, chg, cols, stamp="metadata"),
            "parents_without_vendor_id_not_updated_db_newer": older}


def main():
    ap = argparse.ArgumentParser(description="Sync DL line parents / children into DHMS Postgres")
    ap.add_argument("--from", dest="src", help="Folder with master_line_dl / child_line_dl "
                                                "(default: <S3_ROOT>/dl_workbench_map/latest)")
    ap.add_argument("--apply", action="store_true", help="Commit (default: dry run, rolled back)")
    ap.add_argument("--env", help=f"One of {ENVS} (default: the one set to true in .env)")
    ap.add_argument("--no-points", action="store_true", help="Skip master_point")
    ap.add_argument("--delete-missing", action="store_true",
                    help="Full sync: mark rows missing from today's file deleted (default: upsert only, no deletes)")
    ap.add_argument("--allow-mass-delete", action="store_true",
                    help="Mark rows deleted even when more than MAX_DELETE_SHARE of the active rows would go")
    a = ap.parse_args()

    envname = active_env(a.env)
    src = a.src or (env("S3_ROOT").rstrip("/") + f"/{OUT_DIR}/{envname}/latest" if env("S3_ROOT") else "")
    if not src:
        sys.exit("Set S3_ROOT in .env or pass --from <folder>.")
    schema = env("TARGET_DB_SCHEMA", default="public")
    pt, ct = env("TARGET_PARENT_TABLE", default="master_line_dl"), env("TARGET_CHILD_TABLE", default="child_line_dl")
    mt = env("TARGET_POINT_TABLE", default="master_point")
    max_share = float(env("MAX_DELETE_SHARE", default="0.2"))

    P_all = read_workbench_table(src, "master_line_dl")
    C_all = read_workbench_table(src, "child_line_dl")
    today_p, today_c = set(P_all["workbench_parent_id"].dropna()), set(C_all["child_id"].dropna())

    # inserted / updated: only parents whose UPC is in master_upc_project, and their children
    upc_id = P_all["metadata"].map(lambda s: (json.loads(s) if s else {}).get("upc_project_id"))
    P = P_all[upc_id.notna()].copy()
    C = C_all[C_all["parent_id"].isin(P["workbench_parent_id"])].copy()

    conn, db = connect(envname)
    cur = conn.cursor()
    report = {"run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "mode": "apply" if a.apply else "dry run",
              "deletes": "missing rows marked deleted" if a.delete_missing else "off (upsert only)",
              "environment": envname,
              "input": src, "database": db, "schema": schema,
              "parents_in_file": len(P_all), "parents_skipped_upc_not_in_master": int(upc_id.isna().sum()),
              "children_in_file": len(C_all), "children_skipped_upc_not_in_master": len(C_all) - len(C)}
    try:
        pcols, ccols = table_columns(cur, schema, pt), table_columns(cur, schema, ct)
        need = [f"{pt}.{c}" for c in ("workbench_parent_id", "current_status", "is_deleted", "deleted_at") if c not in pcols] + \
               [f"{ct}.{c}" for c in ("child_id", "parent_id", "current_status", "is_deleted", "deleted_at") if c not in ccols]
        if need:
            raise RuntimeError(f"the sync needs these columns in the tables: {need}")
        p_use, c_use = usable(P, pcols), usable(C, ccols)
        link_numeric = ccols["parent_id"]["type"] in NUMERIC
        report["child_parent_id"] = "parent database id" if link_numeric else "workbench parent id"
        for t, df, use, cols in ((pt, P, p_use, pcols), (ct, C, c_use, ccols)):
            report[t] = {"columns_written": use, "output_columns_not_in_table": [c for c in df.columns if c not in cols],
                         "table_columns_left_empty": [c for c in cols if c not in use and c != "id"]}
        problems = (required_problems(pt, P, p_use, pcols) if len(P) else []) + \
            (required_problems(ct, C, c_use, ccols, skip=("parent_id",) if link_numeric else ()) if len(C) else [])
        if problems:
            raise RuntimeError(f"NOT NULL columns (no default) we have no value for: {problems}")

        # ── parents (the ones without a workbench parent id are synced on their Datalake id) ──
        has_id = P["workbench_parent_id"].map(clean).notna()
        lone, P = P[~has_id], P[has_id].copy()
        linked = link_parents(cur, schema, pt, P, pcols) if len(P) else 0
        p_upd = [c for c in LINE_UPDATE if c in pcols and (c == "current_status" or c in P.columns)]
        stored = (sql.SQL("NULLIF(metadata::text, '')::jsonb ->> 'source_last_update'") if "metadata" in pcols
                  else sql.SQL("NULL"))
        cur.execute(sql.SQL("SELECT workbench_parent_id, id, is_deleted, {}, {} FROM {} "
                            "WHERE workbench_parent_id IS NOT NULL").format(
            stored, sql.SQL(", ").join(map(sql.Identifier, p_upd)), tbl(schema, pt)))
        db_p = {r[0]: {"id": r[1], "deleted": bool(r[2]), "ts": r[3], "vals": r[4:]} for r in cur.fetchall()}
        active = sum(not v["deleted"] for v in db_p.values())
        gone_p = [k for k, v in db_p.items() if not v["deleted"] and k not in today_p] if a.delete_missing else []
        new_p = P[~P["workbench_parent_id"].isin(db_p.keys())]
        p_ts = P["metadata"].map(stamp_of) if "metadata" in P else pd.Series(None, index=P.index)
        chg_p, p_older = [], 0
        for (k, *vals), s in zip(P[["workbench_parent_id"] + p_upd].itertuples(index=False, name=None), p_ts):
            if k not in db_p or not (db_p[k]["deleted"] or not all(same(x, y) for x, y in zip(vals, db_p[k]["vals"]))):
                continue
            if newer(s, db_p[k]["ts"]):
                chg_p.append(tuple([k] + [clean(x) for x in vals] + [s]))
            else:
                p_older += 1

        lone_report = sync_lone_parents(cur, schema, pt, lone, p_use, pcols, p_upd, stored) if len(lone) else {}

        # ── children (of every parent of ours in the table, plus the new ones) ──
        ids = insert(cur, schema, pt, new_p, p_use, pcols, returning=True)
        db_id = {k: v["id"] for k, v in db_p.items()}
        db_id.update(zip(new_p["workbench_parent_id"], (r[0] for r in ids)))
        links = list(db_id.values()) if link_numeric else list(db_id.keys())
        cur.execute(sql.SQL("SELECT child_id, current_status, is_deleted FROM {} WHERE parent_id = ANY(%s)").format(
            tbl(schema, ct)), (links,))
        db_c = {r[0]: {"status": r[1], "deleted": bool(r[2])} for r in cur.fetchall()}
        c_active = sum(not v["deleted"] for v in db_c.values())
        gone_c = [k for k, v in db_c.items() if not v["deleted"] and k not in today_c] if a.delete_missing else []
        if link_numeric:
            C = C.assign(parent_id=C["parent_id"].map(db_id))
        new_c = C[~C["child_id"].isin(db_c.keys())]
        chg_c = [(k, s) for k, s in zip(C["child_id"], C["current_status"])
                 if k in db_c and (db_c[k]["deleted"] or not same(s, db_c[k]["status"]))]

        # ── points (master_point also holds other sources: only our source_system rows are touched) ──
        mass, point_apply = [], None
        if not a.no_points:
            mass, point_apply = sync_points(cur, schema, mt, read_workbench_table(src, "master_point"), max_share,
                                            a.delete_missing)

        # safety: a broken / partial dump must not mark half the table deleted
        mass = too_many(pt, len(gone_p), active, max_share) + too_many(ct, len(gone_c), c_active, max_share) + mass
        if mass and not a.allow_mass_delete:
            raise RuntimeError(f"would mark more than {max_share:.0%} deleted ({'; '.join(mass)}). "
                               "Check the dump; rerun with --allow-mass-delete if it is right.")

        insert(cur, schema, ct, new_c, c_use, ccols)
        report.update({
            "parents_in_table_before": len(db_p), "parents_inserted": len(new_p),
            "parents_status_updated": update_rows(cur, schema, pt, "workbench_parent_id", p_upd, chg_p, pcols,
                                                  stamp="metadata"),
            "parents_updated_columns": p_upd,
            "parents_linked_to_workbench": linked, **lone_report,
            "parents_not_updated_db_newer": p_older,
            "parents_marked_deleted": mark_deleted(cur, schema, pt, "workbench_parent_id", gone_p, pcols),
            "children_in_table_before": len(db_c), "children_inserted": len(new_c),
            "children_status_updated": update_rows(cur, schema, ct, "child_id", ["current_status"], chg_c, ccols),
            "children_marked_deleted": mark_deleted(cur, schema, ct, "child_id", gone_c, ccols),
        })
        if point_apply:
            report.update(point_apply())

        if a.apply:
            conn.commit()
            report["result"] = "committed"
        else:
            conn.rollback()
            report["result"] = "dry run OK - rolled back, nothing written (use --apply)"
    except Exception as e:
        conn.rollback()
        report["result"] = f"FAILED, rolled back: {type(e).__name__}: {str(e).strip().splitlines()[0]}"
        report["traceback"] = traceback.format_exc()
        print(report["traceback"], file=sys.stderr)
    finally:
        conn.close()

    os.makedirs("reports", exist_ok=True)
    path = os.path.join("reports", f"dl_push_{datetime.now():%Y%m%d_%H%M%S}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, default=str)
    show = ["mode", "deletes", "environment", "database", "parents_skipped_upc_not_in_master", "children_skipped_upc_not_in_master",
            "child_parent_id", "parents_in_table_before", "parents_inserted", "parents_status_updated",
            "parents_not_updated_db_newer", "parents_marked_deleted", "parents_linked_to_workbench",
            "parents_without_vendor_id_in_file", "parents_without_vendor_id_inserted", "parents_without_vendor_id_updated",
            "parents_without_vendor_id_not_updated_db_newer", "children_in_table_before", "children_inserted", "children_status_updated",
            "children_marked_deleted", "points_skipped_upc_not_in_master", "point_sources", "points_in_table_before",
            "points_inserted", "points_updated", "points_not_updated_db_newer", "points_marked_deleted", "result"]
    print(json.dumps({k: report[k] for k in show if k in report}, indent=2, default=str))
    for t in (pt, ct, mt):
        if t in report and report[t]["output_columns_not_in_table"]:
            print(f"  {t}: output columns not in the table (not written): {report[t]['output_columns_not_in_table']}")
    print(f"  report: {path}")
    if report["result"].startswith("FAILED"):
        sys.exit(1)


if __name__ == "__main__":
    main()
