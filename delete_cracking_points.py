"""Mark the cracking defects in master_point as deleted (is_deleted = true), for every source.

Cracking is a line type, so it does not belong in master_point. Soft delete only: the rows stay in the table.
Only the defect type named exactly "Cracking" (upper / lower case and outer spaces ignored): the name of its
defect_type_id in master_defect_type, or raw_payload.defect_type when the row has no defect_type_id. Other types, e.g.
"Crack on Rigid Pavement" or "Pavement Cracking", are not touched.

    python delete_cracking_points.py             # dry run: shows the counts, changes nothing
    python delete_cracking_points.py --apply     # commit
    python delete_cracking_points.py --env uat   # another environment

The defect codes are saved in reports/delete_cracking_points_<time>.json, to undo it if needed.
"""

import argparse
import json
import os
from collections import Counter
from datetime import datetime

from psycopg2 import sql

import dl_workbench_map as m
from dl_push import connect, env, table_columns, tbl

TYPE = "cracking"


def main():
    ap = argparse.ArgumentParser(description="Mark cracking defects in master_point as deleted")
    ap.add_argument("--apply", action="store_true", help="Commit (default: dry run, rolled back)")
    ap.add_argument("--env", help=f"One of {m.ENVS} (default: the one set to true in .env)")
    a = ap.parse_args()
    envname = m.active_env(a.env)
    schema, t = env("TARGET_DB_SCHEMA", default="public"), env("TARGET_POINT_TABLE", default="master_point")

    masters = m.masters_path(envname)
    if not masters:
        raise SystemExit(f"Set {envname.upper()}_MASTER_PATH in .env (master_defect_type.csv is needed).")
    mdt = m.read_any(m.in_folder(masters, "master_defect_type.csv"))
    ids = [str(i) for i, n in zip(mdt["id"], mdt["defect_name"]) if str(n).strip().lower() == TYPE]
    if not ids:
        raise SystemExit("No defect type named exactly 'Cracking' in master_defect_type.csv.")

    conn, db = connect(envname)
    try:
        cur = conn.cursor()
        cols = table_columns(cur, schema, t)
        raw = "raw_payload::jsonb ->> 'defect_type'" if cols.get("raw_payload", {}).get("type") in ("json", "jsonb") else "NULL"
        cur.execute(sql.SQL(
            "SELECT id::text, defect_code, source_system FROM {} WHERE is_deleted IS NOT TRUE AND "
            f"(defect_type_id::text = ANY(%s) OR (defect_type_id IS NULL AND lower(trim({raw})) = %s))"
        ).format(tbl(schema, t)), (ids, TYPE))
        hit = [(i, code, source or "<blank>") for i, code, source in cur.fetchall()]

        print(f"\n  environment {envname}, database {db}, table {schema}.{t}")
        print(f"  points of type 'Cracking' to mark deleted: {len(hit):,}")
        for s, n in Counter(h[2] for h in hit).most_common():
            print(f"    {s:<15} {n:>8,}")

        sets = "is_deleted = true, deleted_at = now()" + (", updated_at = now()" if "updated_at" in cols else "")
        cur.execute(sql.SQL("UPDATE {} SET " + sets + " WHERE id::text = ANY(%s) AND is_deleted IS NOT TRUE").format(
            tbl(schema, t)), ([h[0] for h in hit],))
        done = cur.rowcount
        if done != len(hit):
            raise RuntimeError(f"expected {len(hit):,} rows, the update changed {done:,}")
        if a.apply:
            os.makedirs("reports", exist_ok=True)
            path = os.path.join("reports", f"delete_cracking_points_{datetime.now():%Y%m%d_%H%M%S}.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"environment": envname, "database": db, "ids": [h[0] for h in hit],
                           "defect_codes": [h[1] for h in hit]}, f, indent=1)
            conn.commit()
            print(f"  DONE: {done:,} rows marked deleted. Ids saved in {path}")
        else:
            conn.rollback()
            print(f"  dry run OK: {done:,} rows would be marked deleted, nothing written (use --apply)")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
