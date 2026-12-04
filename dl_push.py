"""Sync the DL line parents and children (output of dl_workbench_map.py) into the DHMS Postgres tables.

Each run compares today's output with the rows already in the database (no need for yesterday's file):
    new        (key not in the table)              -> inserted
    changed    (key in the table, status differs)  -> current_status updated (+ updated_at); a row marked
                                                      deleted that is back in the dump is un-deleted
    gone       (in the table, not in today's dump) -> marked deleted: is_deleted = true, deleted_at = now()
Keys: master_line_dl.workbench_parent_id, child_line_dl.child_id. A gone parent's children are marked too.

DRY RUN by default: everything runs inside one transaction, which is rolled back. --apply commits.

    python dl_push.py                    # dry run, input = <S3_ROOT>/dl_workbench_map/latest/
    python dl_push.py --apply            # write
    python dl_push.py --from out/dl_workbench_map/latest   # input from a local folder

  * Inserted: master_line_dl rows whose UPC is in master_upc_project (metadata.upc_project_id), and their
    children. "Gone" is judged on the whole dump, so a row skipped only for its UPC is not marked deleted.
  * Only the columns the target table has (read from the database); id is left to the database; columns
    empty in every row are not sent and a NOT NULL column with a default gets the default when empty.
  * Child -> parent: a numeric / uuid child parent_id gets the parent's database id, a text one the
    workbench parent id (PAR-...).
  * Safety: when more than MAX_DELETE_SHARE (default 0.2) of the active rows would be marked deleted
    (e.g. a broken or partial dump), the run stops unless --allow-mass-delete.
  * master_point is not pushed yet.

Settings (.env): TARGET_DB_NAME (required), TARGET_DB_HOST / _PORT / _USER / _PASSWORD (default: DB_*),
TARGET_DB_SCHEMA (public), TARGET_PARENT_TABLE (master_line_dl), TARGET_CHILD_TABLE (child_line_dl),
MAX_DELETE_SHARE (0.2). A report is written to reports/dl_push_<time>.json.
"""

import argparse
import json
import os
import sys
from datetime import datetime, timezone

import psycopg2
from dotenv import load_dotenv
from psycopg2 import sql
from psycopg2.extras import execute_values

from dl_workbench_map import OUT_DIR, read_workbench_table

load_dotenv()

NUMERIC = {"smallint", "integer", "bigint", "numeric", "uuid"}


def env(name, fallback=None, default=""):
    v = os.getenv(name, "").strip()
    return v or (os.getenv(fallback, "").strip() if fallback else "") or default


def connect():
    db = env("TARGET_DB_NAME")
    if not db:
        sys.exit("Set TARGET_DB_NAME in .env (the DHMS database to push into).")
    return psycopg2.connect(host=env("TARGET_DB_HOST", "DB_HOST"), port=env("TARGET_DB_PORT", "DB_PORT", "5432"),
                            user=env("TARGET_DB_USER", "DB_USER"), password=env("TARGET_DB_PASSWORD", "DB_PASSWORD"),
                            dbname=db), db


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


def insert(cur, schema, t, df, cols, tcols, returning=False):
    if not len(df):
        return []
    stmt = sql.SQL("INSERT INTO {} ({}) VALUES %s" + (" RETURNING id" if returning else "")).format(
        tbl(schema, t), sql.SQL(", ").join(map(sql.Identifier, cols)))
    return execute_values(cur, stmt, rows_for(df, cols), template=template(cols, tcols),
                          page_size=max(len(df), 1) if returning else 1000, fetch=returning) or []


def set_status(cur, schema, t, key, pairs, tcols):
    """pairs [(key, status)] -> current_status = status, un-deleted, updated_at = now()."""
    if not pairs:
        return 0
    sets = ["current_status = v.status"] + [s for c, s in (("is_deleted", "is_deleted = false"),
                                                           ("deleted_at", "deleted_at = NULL"),
                                                           ("updated_at", "updated_at = now()")) if c in tcols]
    stmt = sql.SQL("UPDATE {} AS t SET " + ", ".join(sets) + " FROM (VALUES %s) AS v(k, status) WHERE t.{} = v.k"
                   ).format(tbl(schema, t), sql.Identifier(key))
    execute_values(cur, stmt, pairs, page_size=1000)
    return len(pairs)


def mark_deleted(cur, schema, t, key, keys, tcols):
    if not keys:
        return 0
    sets = ["is_deleted = true", "deleted_at = now()"] + (["updated_at = now()"] if "updated_at" in tcols else [])
    cur.execute(sql.SQL("UPDATE {} SET " + ", ".join(sets) + " WHERE {} = ANY(%s) AND is_deleted IS NOT TRUE").format(
        tbl(schema, t), sql.Identifier(key)), (list(keys),))
    return cur.rowcount


def same(a, b):
    return (clean(a) or "").strip().lower() == (clean(b) or "").strip().lower()


def main():
    ap = argparse.ArgumentParser(description="Sync DL line parents / children into DHMS Postgres")
    ap.add_argument("--from", dest="src", help="Folder with master_line_dl / child_line_dl "
                                                "(default: <S3_ROOT>/dl_workbench_map/latest)")
    ap.add_argument("--apply", action="store_true", help="Commit (default: dry run, rolled back)")
    ap.add_argument("--allow-mass-delete", action="store_true",
                    help="Mark rows deleted even when more than MAX_DELETE_SHARE of the active rows would go")
    a = ap.parse_args()

    src = a.src or (env("S3_ROOT").rstrip("/") + f"/{OUT_DIR}/latest" if env("S3_ROOT") else "")
    if not src:
        sys.exit("Set S3_ROOT in .env or pass --from <folder>.")
    schema = env("TARGET_DB_SCHEMA", default="public")
    pt, ct = env("TARGET_PARENT_TABLE", default="master_line_dl"), env("TARGET_CHILD_TABLE", default="child_line_dl")
    max_share = float(env("MAX_DELETE_SHARE", default="0.2"))

    P_all = read_workbench_table(src, "master_line_dl")
    C_all = read_workbench_table(src, "child_line_dl")
    today_p, today_c = set(P_all["workbench_parent_id"].dropna()), set(C_all["child_id"].dropna())

    # inserted / updated: only parents whose UPC is in master_upc_project, and their children
    upc_id = P_all["metadata"].map(lambda s: (json.loads(s) if s else {}).get("upc_project_id"))
    P = P_all[upc_id.notna()].copy()
    C = C_all[C_all["parent_id"].isin(P["workbench_parent_id"])].copy()

    conn, db = connect()
    cur = conn.cursor()
    report = {"run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "mode": "apply" if a.apply else "dry run",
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
        problems = required_problems(pt, P, p_use, pcols) + \
            required_problems(ct, C, c_use, ccols, skip=("parent_id",) if link_numeric else ())
        if problems:
            raise RuntimeError(f"NOT NULL columns (no default) we have no value for: {problems}")

        # ── parents ──
        cur.execute(sql.SQL("SELECT workbench_parent_id, id, current_status, is_deleted FROM {} "
                            "WHERE workbench_parent_id IS NOT NULL").format(tbl(schema, pt)))
        db_p = {r[0]: {"id": r[1], "status": r[2], "deleted": bool(r[3])} for r in cur.fetchall()}
        active = sum(not v["deleted"] for v in db_p.values())
        gone_p = [k for k, v in db_p.items() if not v["deleted"] and k not in today_p]
        new_p = P[~P["workbench_parent_id"].isin(db_p.keys())]
        chg_p = [(k, s) for k, s in zip(P["workbench_parent_id"], P["current_status"])
                 if k in db_p and (db_p[k]["deleted"] or not same(s, db_p[k]["status"]))]

        # ── children (of every parent of ours in the table, plus the new ones) ──
        ids = insert(cur, schema, pt, new_p, p_use, pcols, returning=True)
        db_id = {k: v["id"] for k, v in db_p.items()}
        db_id.update(zip(new_p["workbench_parent_id"], (r[0] for r in ids)))
        links = list(db_id.values()) if link_numeric else list(db_id.keys())
        cur.execute(sql.SQL("SELECT child_id, current_status, is_deleted FROM {} WHERE parent_id = ANY(%s)").format(
            tbl(schema, ct)), (links,))
        db_c = {r[0]: {"status": r[1], "deleted": bool(r[2])} for r in cur.fetchall()}
        c_active = sum(not v["deleted"] for v in db_c.values())
        gone_c = [k for k, v in db_c.items() if not v["deleted"] and k not in today_c]
        if link_numeric:
            C = C.assign(parent_id=C["parent_id"].map(db_id))
        new_c = C[~C["child_id"].isin(db_c.keys())]
        chg_c = [(k, s) for k, s in zip(C["child_id"], C["current_status"])
                 if k in db_c and (db_c[k]["deleted"] or not same(s, db_c[k]["status"]))]

        # safety: a broken / partial dump must not mark half the table deleted
        too_many = [f"{t}: {g:,} of {n:,} active" for t, g, n in ((pt, len(gone_p), active), (ct, len(gone_c), c_active))
                    if n and g > max(50, max_share * n)]
        if too_many and not a.allow_mass_delete:
            raise RuntimeError(f"would mark more than {max_share:.0%} deleted ({'; '.join(too_many)}). "
                               "Check the dump; rerun with --allow-mass-delete if it is right.")

        insert(cur, schema, ct, new_c, c_use, ccols)
        report.update({
            "parents_in_table_before": len(db_p), "parents_inserted": len(new_p),
            "parents_status_updated": set_status(cur, schema, pt, "workbench_parent_id", chg_p, pcols),
            "parents_marked_deleted": mark_deleted(cur, schema, pt, "workbench_parent_id", gone_p, pcols),
            "children_in_table_before": len(db_c), "children_inserted": len(new_c),
            "children_status_updated": set_status(cur, schema, ct, "child_id", chg_c, ccols),
            "children_marked_deleted": mark_deleted(cur, schema, ct, "child_id", gone_c, ccols),
        })

        if a.apply:
            conn.commit()
            report["result"] = "committed"
        else:
            conn.rollback()
            report["result"] = "dry run OK - rolled back, nothing written (use --apply)"
    except Exception as e:
        conn.rollback()
        report["result"] = f"FAILED, rolled back: {type(e).__name__}: {str(e).strip().splitlines()[0]}"
    finally:
        conn.close()

    os.makedirs("reports", exist_ok=True)
    path = os.path.join("reports", f"dl_push_{datetime.now():%Y%m%d_%H%M%S}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, default=str)
    show = ["mode", "database", "parents_skipped_upc_not_in_master", "children_skipped_upc_not_in_master",
            "child_parent_id", "parents_in_table_before", "parents_inserted", "parents_status_updated",
            "parents_marked_deleted", "children_in_table_before", "children_inserted", "children_status_updated",
            "children_marked_deleted", "result"]
    print(json.dumps({k: report[k] for k in show if k in report}, indent=2, default=str))
    for t in (pt, ct):
        if t in report and report[t]["output_columns_not_in_table"]:
            print(f"  {t}: output columns not in the table (not written): {report[t]['output_columns_not_in_table']}")
    print(f"  report: {path}")
    if report["result"].startswith("FAILED"):
        sys.exit(1)


if __name__ == "__main__":
    main()
