"""python -m Engine.analyzer.cli "SELECT id name FROM users" --schema schema.sql --dialect sqlite"""
import argparse
import json
import sys

from .analyzer import analyze
from .schema import Schema


def main(argv=None):
    ap = argparse.ArgumentParser(description="ECHO SQL analyzer (never executes the SQL)")
    ap.add_argument("sql", nargs="?", help="SQL text; omit to read stdin")
    ap.add_argument("--file", help="read the SQL from a file")
    ap.add_argument("--schema", help="file with CREATE TABLE statements")
    ap.add_argument("--dialect", default="sqlite", help="sqlite | mysql | postgres | mssql")
    ap.add_argument("--json", action="store_true", help="print the full JSON result")
    a = ap.parse_args(argv)
    sql = open(a.file, encoding="utf-8").read() if a.file else (a.sql if a.sql is not None else sys.stdin.read())
    schema = Schema.from_ddl(open(a.schema, encoding="utf-8").read()) if a.schema else None
    r = analyze(sql, schema, a.dialect)
    if a.json:
        print(json.dumps(r, indent=2, ensure_ascii=False))
    else:
        print(f"status: {r['status']}  validation: {r['validation']['status']}  confidence: {r['confidence']}")
        for e in r["errors"]:
            loc = f" (line {e['line']}, col {e['column']})" if e["line"] else ""
            print(f" - [{e['severity']}/{e['category']}{'' if e['confirmed'] else '/potential'}] {e['message']}{loc}")
        if r["fixed_query"] != r["original_query"]:
            print("\nFixed query:\n" + r["fixed_query"])
        for p in r["partial_fixes"]:
            print("\nPartial repair (still invalid: %s):\n%s" % (p["still_invalid"], p["partial_fix"]))
        for s in r["suggested_fixes"]:
            print(f"\nSuggestion ({s['code']}, confidence {s['confidence']}):\n{s['sql']}")
        for q in r["needs_input"]:
            print("? " + q)
    return 0 if r["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())