"""Push the DL line parents and children (output of dl_workbench_map.py) into the DHMS Postgres tables.

DRY RUN by default: every row is inserted inside one transaction, which is then rolled back, so the run
proves the insert works without changing anything. --apply commits.

    python dl_push.py                    # dry run, input = <S3_ROOT>/dl_workbench_map/latest/
    python dl_push.py --apply            # write
    python dl_push.py --apply --replace  # parents already in the table (and their children) replaced
    python dl_push.py --from out/dl_workbench_map/latest   # input from a local folder

What is pushed
  * master_line_dl rows whose UPC is in master_upc_project (metadata.upc_project_id set), and their
    child_line_dl rows. master_point is not pushed yet.
  * Only the columns the target table has (read from the database); id is left to the database.
    Output columns the table lacks and table columns left empty are listed in the report.
  * Child -> parent: when the child table's parent_id is a number / uuid it gets the parent's database id;
    when it is text it gets the workbench parent id (PAR-...).
  * Re-runs: a parent already in the table (same value in the parent key column, workbench_parent_id or
    dl_defect_id) is skipped with its children; --replace deletes and re-inserts it.

Settings (.env): TARGET_DB_NAME (required), TARGET_DB_HOST / _PORT / _USER / _PASSWORD (default: DB_*),
TARGET_DB_SCHEMA (public), TARGET_PARENT_TABLE (master_line_dl), TARGET_CHILD_TABLE (child_line_dl).
A report is written to reports/dl_push_<time>.json.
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

PARENT_KEYS = ["workbench_parent_id", "dl_defect_id"]   # first one the parent table has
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


def required_problems(table, df, cols, table_cols):
    """NOT NULL columns without a default that we leave empty (whole column or some rows)."""
    out = []
    for c, d in table_cols.items():
        if not d["required"] or c == "id":
            continue
        if c not in cols:
            out.append(f"{table}.{c} (no value)")
        else:
            n = int(df[c].map(clean).isna().sum())
            if n:
                out.append(f"{table}.{c} (empty in {n} rows)")
    return out


def main():
    ap = argparse.ArgumentParser(description="Push DL line parents / children into DHMS Postgres")
    ap.add_argument("--from", dest="src", help="Folder with master_line_dl / child_line_dl "
                                                "(default: <S3_ROOT>/dl_workbench_map/latest)")
    ap.add_argument("--apply", action="store_true", help="Commit (default: dry run, rolled back)")
    ap.add_argument("--replace", action="store_true", help="Delete and re-insert parents already in the table")
    a = ap.parse_args()

    src = a.src or (env("S3_ROOT").rstrip("/") + f"/{OUT_DIR}/latest" if env("S3_ROOT") else "")
    if not src:
        sys.exit("Set S3_ROOT in .env or pass --from <folder>.")
    schema = env("TARGET_DB_SCHEMA", default="public")
    pt, ct = env("TARGET_PARENT_TABLE", default="master_line_dl"), env("TARGET_CHILD_TABLE", default="child_line_dl")

    P = read_workbench_table(src, "master_line_dl")
    C = read_workbench_table(src, "child_line_dl")

    # only parents whose UPC is in master_upc_project, and their children
    upc_id = P["metadata"].map(lambda s: (json.loads(s) if s else {}).get("upc_project_id"))
    P_skip_upc = int(upc_id.isna().sum())
    P = P[upc_id.notna()].copy()
    C_skip_upc = int((~C["parent_id"].isin(P["workbench_parent_id"])).sum())
    C = C[C["parent_id"].isin(P["workbench_parent_id"])].copy()

    conn, db = connect()
    cur = conn.cursor()
    report = {"run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "mode": "apply" if a.apply else "dry run",
              "input": src, "database": db, "schema": schema, "replace": a.replace,
              "parents_skipped_upc_not_in_master": P_skip_upc, "children_skipped_upc_not_in_master": C_skip_upc}
    try:
        pcols, ccols = table_columns(cur, schema, pt), table_columns(cur, schema, ct)
        p_use, c_use = usable(P, pcols), usable(C, ccols)
        report[pt] = {"columns_written": p_use, "output_columns_not_in_table": [c for c in P.columns if c not in pcols],
                      "table_columns_left_empty": [c for c in pcols if c not in p_use and c != "id"]}
        report[ct] = {"columns_written": c_use, "output_columns_not_in_table": [c for c in C.columns if c not in ccols],
                      "table_columns_left_empty": [c for c in ccols if c not in c_use and c != "id"]}
        child_link_numeric = ccols.get("parent_id", {"type": "text"})["type"] in NUMERIC
        problems = required_problems(pt, P, p_use, pcols) + \
            [x for x in required_problems(ct, C, c_use, ccols) if not (child_link_numeric and ".parent_id " in x)]
        if problems:
            raise RuntimeError(f"NOT NULL columns (no default) we have no value for: {problems}")

        key = next((k for k in PARENT_KEYS if k in pcols), None)
        report["parent_key_column"] = key
        report["child_parent_id"] = "parent database id" if child_link_numeric else "workbench parent id"
        if key is None and a.apply:
            raise RuntimeError(f"{pt} has none of {PARENT_KEYS}: a re-run could not find rows already pushed. "
                               "Add workbench_parent_id to the table first.")

        # parents already in the table
        src_key = "workbench_parent_id" if key == "workbench_parent_id" else "dl_defect_id"
        existing = {}
        if key:
            cur.execute(sql.SQL("SELECT {k}, id FROM {s}.{t} WHERE {k} = ANY(%s)").format(
                k=sql.Identifier(key), s=sql.Identifier(schema), t=sql.Identifier(pt)), (list(P[src_key].dropna()),))
            existing = {str(k): i for k, i in cur.fetchall()}
        if existing and a.replace:
            link = list(existing.values()) if child_link_numeric else \
                list(P.loc[P[src_key].isin(existing.keys()), "workbench_parent_id"])
            cur.execute(sql.SQL("DELETE FROM {s}.{t} WHERE parent_id = ANY(%s)").format(
                s=sql.Identifier(schema), t=sql.Identifier(ct)), (link,))
            report["children_deleted"] = cur.rowcount
            cur.execute(sql.SQL("DELETE FROM {s}.{t} WHERE id = ANY(%s)").format(
                s=sql.Identifier(schema), t=sql.Identifier(pt)), (list(existing.values()),))
            report["parents_deleted"] = cur.rowcount
        elif existing:
            P = P[~P[src_key].isin(existing.keys())]
            C = C[C["parent_id"].isin(P["workbench_parent_id"])]
        report["parents_already_in_table"] = len(existing)

        # parents (RETURNING id, in insert order)
        ins = sql.SQL("INSERT INTO {s}.{t} ({c}) VALUES %s RETURNING id").format(
            s=sql.Identifier(schema), t=sql.Identifier(pt), c=sql.SQL(", ").join(map(sql.Identifier, p_use)))
        ids = execute_values(cur, ins, rows_for(P, p_use), template=template(p_use, pcols),
                             page_size=max(len(P), 1), fetch=True) if len(P) else []
        report["parents_inserted"] = len(ids)
        db_id = dict(zip(P["workbench_parent_id"], (r[0] for r in ids)))

        # children
        if child_link_numeric:
            C = C.assign(parent_id=C["parent_id"].map(db_id))
        ins = sql.SQL("INSERT INTO {s}.{t} ({c}) VALUES %s").format(
            s=sql.Identifier(schema), t=sql.Identifier(ct), c=sql.SQL(", ").join(map(sql.Identifier, c_use)))
        if len(C):
            execute_values(cur, ins, rows_for(C, c_use), template=template(c_use, ccols), page_size=1000)
        report["children_inserted"] = int(len(C))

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
            "parent_key_column", "child_parent_id", "parents_already_in_table", "parents_deleted",
            "children_deleted", "parents_inserted", "children_inserted", "result"]
    print(json.dumps({k: report[k] for k in show if k in report}, indent=2, default=str))
    for t in (pt, ct):
        if t in report and report[t]["output_columns_not_in_table"]:
            print(f"  {t}: output columns not in the table (not written): {report[t]['output_columns_not_in_table']}")
    print(f"  report: {path}")
    if report["result"].startswith("FAILED"):
        sys.exit(1)


if __name__ == "__main__":
    main()
