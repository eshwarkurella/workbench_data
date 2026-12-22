"""Fill the empty survey_date values in master_line_dl, child_line_dl and master_point, for every source.

survey_date = the row's defect_raised_date; a child takes its parent's. dl_push.py only writes it on new rows, so this
fills the rows that were already there (or that another job loads). Only empty values are filled; safe to rerun.

    python fill_survey_date.py             # dry run: shows the counts, changes nothing
    python fill_survey_date.py --apply     # commit
    python fill_survey_date.py --env uat   # another environment

If a table has no survey_date column, the script names it and nothing is committed.
"""

import argparse

from psycopg2 import sql

import dl_workbench_map as m
from dl_push import NUMERIC, connect, env, table_columns, tbl


def main():
    ap = argparse.ArgumentParser(description="Fill empty survey_date values from defect_raised_date")
    ap.add_argument("--apply", action="store_true", help="Commit (default: dry run, rolled back)")
    ap.add_argument("--env", help=f"One of {m.ENVS} (default: the one set to true in .env)")
    a = ap.parse_args()
    envname = m.active_env(a.env)
    schema = env("TARGET_DB_SCHEMA", default="public")
    parent = env("TARGET_PARENT_TABLE", default="master_line_dl")
    child = env("TARGET_CHILD_TABLE", default="child_line_dl")
    point = env("TARGET_POINT_TABLE", default="master_point")

    conn, db = connect(envname)
    try:
        cur = conn.cursor()
        cols = {t: table_columns(cur, schema, t) for t in (parent, child, point)}
        print(f"\n  environment {envname}, database {db}")
        for t in (parent, point):
            if "defect_raised_date" not in cols[t]:
                raise SystemExit(f"{t} has no defect_raised_date column to fill survey_date from.")
        missing = [t for t in cols if "survey_date" not in cols[t]]

        for t in (parent, child, point):  # parents first: the children copy from them
            if t in missing:
                continue
            to = cols[t]["survey_date"]["type"]
            if t == child:
                q = ("UPDATE {t} c SET survey_date = NULLIF(p.survey_date::text, '')::" + to + " FROM {p} p WHERE "
                     "c.parent_id = p." + ("id" if cols[child]["parent_id"]["type"] in NUMERIC else "workbench_parent_id") + " AND NULLIF(c.survey_date::text, '') IS NULL "
                     "AND NULLIF(p.survey_date::text, '') IS NOT NULL")
                if parent in missing:
                    continue
            else:
                q = ("UPDATE {t} SET survey_date = NULLIF(trim(defect_raised_date::text), '')::" + to + " WHERE "
                     "NULLIF(survey_date::text, '') IS NULL AND NULLIF(trim(defect_raised_date::text), '') IS NOT NULL")
            cur.execute(sql.SQL(q).format(t=tbl(schema, t), p=tbl(schema, parent)))
            filled = cur.rowcount
            cur.execute(sql.SQL("SELECT count(*), count(NULLIF(survey_date::text, '')) FROM {}").format(tbl(schema, t)))
            total, have = cur.fetchone()
            print(f"  {t:<16} {total:>9,} rows | filled now {filled:>9,} | still empty {total - have:>7,}")

        if missing:
            conn.rollback()
            print(f"\n  no survey_date column in: {', '.join(missing)}. Nothing was written.")
        elif a.apply:
            conn.commit()
            print("  DONE: committed")
        else:
            conn.rollback()
            print("  dry run OK: nothing written (use --apply)")
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
