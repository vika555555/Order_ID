
import argparse
import csv
from contextlib import closing
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parent

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / "case.sqlite")
    args = parser.parse_args()
    if not args.db.is_file():
        parser.error(f"Database file not found: {args.db}")

    script = (ROOT / "verify.sql").read_text(encoding="utf-8-sig")
    writer = csv.writer(sys.stdout, delimiter=";", lineterminator="\n")
    pending = ""
    with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        for line in script.splitlines(keepends=True):
            if not line.strip() or line.lstrip().startswith("--"):
                continue
            pending += line
            if not sqlite3.complete_statement(pending):
                continue
            cursor = db.execute(pending)
            writer.writerow(column[0] for column in cursor.description)
            writer.writerows(cursor)
            print()
            pending = ""
        if pending.strip():
            parser.error("Incomplete SQL statement in verify.sql.")

if __name__ == "__main__":
    main()

