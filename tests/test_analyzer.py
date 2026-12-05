"""Self-contained tests for Engine.analyzer. Every test creates its own schema (and data when the
result matters), runs the analyzer, checks the detection + explanation + fix, and executes the
repaired query on a throw-away in-memory SQLite database."""
import os
import random
import re
import sqlite3
import string
import tempfile
import unittest

from Engine.analyzer import Schema, analyze, llm_review

USERS = """CREATE TABLE users(id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT, age INTEGER, boss_id INTEGER);"""
USERS_DATA = """INSERT INTO users VALUES (1,'Ali','a@x.com',30,NULL),(2,'Mona',NULL,25,1),(3,'Omar','o@x.com',41,1);"""
SHOP = """
CREATE TABLE customers(id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE orders(id INTEGER PRIMARY KEY, customer_id INTEGER REFERENCES customers(id), status TEXT, total INTEGER);
"""
SHOP_DATA = """INSERT INTO customers VALUES (1,'A'),(2,'B'),(3,'C');
INSERT INTO orders VALUES (10,1,'done',100),(11,1,'open',50),(12,2,'done',70);"""


def db(ddl, data=""):
    c = sqlite3.connect(":memory:")
    c.executescript(ddl + data)
    return c


def codes(r, key="errors"):
    return [e["code"] for e in r[key]]


class Base(unittest.TestCase):
    def run_fix(self, ddl, data, sql, code, expect_rows=None, dialect="sqlite"):
        """Detect `code`, check the fix validates, and (optionally) the repaired query returns expect_rows."""
        r = analyze(sql, Schema.from_ddl(ddl), dialect)
        self.assertIn(code, codes(r), r["errors"])
        self.assertNotEqual(r["fixed_query"], sql, "no repair was produced")
        self.assertEqual(r["validation"]["status"], "valid", r["validation"])
        self.assertTrue(r["explanation"])
        if expect_rows is not None:
            rows = db(ddl, data).execute(r["fixed_query"]).fetchall()
            self.assertEqual(sorted(rows, key=repr), sorted(expect_rows, key=repr))
        return r

    def run_flag(self, ddl, sql, code, dialect="sqlite", confirmed=None, fixed=False):
        r = analyze(sql, Schema.from_ddl(ddl), dialect)
        hits = [e for e in r["errors"] if e["code"] == code]
        self.assertTrue(hits, (code, r["errors"]))
        if confirmed is not None:
            self.assertEqual(hits[0]["confirmed"], confirmed)
        if not fixed:
            self.assertEqual(r["fixed_query"], sql, "query must not be auto-changed")
        return r


class SyntaxTests(Base):
    def test_missing_commas(self):
        r = self.run_fix(USERS, USERS_DATA, "SELECT id name email\nFROM users;", "missing_comma",
                         [(1, "Ali", "a@x.com"), (2, "Mona", None), (3, "Omar", "o@x.com")])
        self.assertEqual(r["fixed_query"], "SELECT id, name, email\nFROM users;")
        self.assertEqual(r["errors"][0]["line"], 1)

    def test_missing_commas_with_as(self):
        self.run_fix(USERS, USERS_DATA, "SELECT id name AS n FROM users", "missing_comma")

    def test_two_names_are_ambiguous_without_schema_proof(self):
        r = analyze("SELECT price p FROM items")  # no schema: alias is legal
        self.assertNotIn("missing_comma", codes(r))

    def test_two_names_that_are_both_columns_stay_untouched_but_ask(self):
        # "SELECT id name" is VALID SQL (alias), so it must never be rewritten automatically
        r = analyze("SELECT id name FROM users", Schema.from_ddl(USERS))
        self.assertEqual(r["fixed_query"], "SELECT id name FROM users")
        self.assertEqual(r["validation"]["status"], "valid")
        self.assertTrue(r["needs_input"])
        self.assertTrue(any(", name" in x["sql"] for x in r["suggested_fixes"]))

    def test_valid_alias_equal_to_other_column_is_not_rewritten(self):
        r = analyze("SELECT name name FROM users", Schema.from_ddl(USERS))
        self.assertEqual(r["fixed_query"], "SELECT name name FROM users")

    def test_trailing_comma(self):
        self.run_fix(USERS, USERS_DATA, "SELECT id, name, FROM users", "trailing_comma")

    def test_missing_from_unique_table(self):
        r = self.run_fix(SHOP, SHOP_DATA, "SELECT status, total", "missing_from", [("done", 100), ("open", 50), ("done", 70)])
        self.assertIn("orders", r["fixed_query"])

    def test_missing_from_ambiguous_asks(self):
        r = analyze("SELECT id", Schema.from_ddl(SHOP))
        self.assertEqual(r["fixed_query"], "SELECT id")
        self.assertTrue(r["needs_input"])

    def test_invalid_operator(self):
        self.run_fix(USERS, USERS_DATA, "SELECT name FROM users WHERE age === 30", "invalid_operator", [("Ali",)])

    def test_unclosed_string(self):
        self.run_fix(USERS, USERS_DATA, "SELECT id FROM users WHERE name = 'Ali", "unclosed_string", [(1,)])

    def test_keyword_inside_string_is_ignored(self):
        r = analyze("SELECT id FROM users WHERE name = 'a, b === c WHERE'", Schema.from_ddl(USERS))
        self.assertEqual(r["status"], "ok", r["errors"])

    def test_missing_paren(self):
        self.run_fix(USERS, USERS_DATA, "SELECT COUNT(* FROM users", "missing_paren", [(3,)])

    def test_extra_paren(self):
        self.run_fix(USERS, USERS_DATA, "SELECT id FROM users WHERE age > 20)", "extra_paren")

    def test_clause_order(self):
        self.run_fix(USERS, USERS_DATA, "SELECT name FROM users ORDER BY name WHERE age > 26", "clause_order",
                     [("Ali",), ("Omar",)])

    def test_missing_by(self):
        self.run_fix(USERS, USERS_DATA, "SELECT age, COUNT(*) FROM users GROUP age", "missing_by")

    def test_keyword_typos(self):
        self.run_fix(USERS, USERS_DATA, "SELCT name FORM users", "keyword_typo", [("Ali",), ("Mona",), ("Omar",)])

    def test_missing_semicolon(self):
        self.run_fix(USERS, USERS_DATA, "SELECT 1 FROM users DELETE FROM users WHERE id = 99", "missing_semicolon")

    def test_invalid_alias_falls_back_to_engine_error(self):
        r = analyze("SELECT id AS FROM users", Schema.from_ddl(USERS))
        self.assertEqual(r["status"], "error")
        self.assertEqual(r["error_type"], "syntax")
        self.assertEqual(r["fixed_query"], "SELECT id AS FROM users")  # no invented repair
        self.assertTrue(r["errors"][0]["message"])

    def test_unclosed_string_swallowing_keywords_is_only_a_suggestion(self):
        sql = "SELECT id FROM users WHERE name = 'Ali ORDER BY id"
        r = analyze(sql, Schema.from_ddl(USERS))
        self.assertIn("unclosed_string", codes(r))
        self.assertEqual(r["fixed_query"], sql)
        self.assertTrue(r["suggested_fixes"] and r["needs_input"])

    def test_partial_repair_is_never_presented_as_the_fix(self):
        sql = "SELECT id name email FROM users WHERE age BETWEEN 1 === AND 9"
        r = analyze(sql, Schema.from_ddl(USERS))
        self.assertEqual(r["fixed_query"], sql)           # not claimed as corrected
        self.assertTrue(r["partial_fixes"])                # but the partial work is available
        self.assertEqual(r["validation"]["status"], "invalid")

    def test_invalid_insert_syntax_is_reported(self):
        r = analyze("INSERT users VALUES (1)", Schema.from_ddl(USERS))
        self.assertEqual(r["status"], "error")


class SemanticTests(Base):
    def test_aggregate_in_where(self):
        r = self.run_fix(SHOP, SHOP_DATA,
                         "SELECT customer_id, COUNT(*) AS n FROM orders WHERE COUNT(*) > 1 GROUP BY customer_id",
                         "aggregate_in_where", [(1, 2)])
        self.assertIn("HAVING", r["fixed_query"])

    def test_aggregate_in_where_without_group_asks(self):
        r = analyze("SELECT * FROM orders WHERE COUNT(*) > 1", Schema.from_ddl(SHOP))
        self.assertEqual(r["fixed_query"], "SELECT * FROM orders WHERE COUNT(*) > 1")
        self.assertTrue(r["needs_input"])

    def test_non_grouped_column_postgres_confirmed(self):
        r = self.run_flag(SHOP, "SELECT status, COUNT(*) FROM orders", "non_grouped_column", "postgres", confirmed=True)
        self.assertTrue(any("GROUP BY status" in s["sql"] for s in r["suggested_fixes"]))

    def test_non_grouped_column_sqlite_is_only_potential(self):
        self.run_flag(SHOP, "SELECT status, COUNT(*) FROM orders", "non_grouped_column", "sqlite", confirmed=False)

    def test_ambiguous_column(self):
        r = analyze("SELECT id FROM customers c JOIN orders o ON c.id = o.customer_id", Schema.from_ddl(SHOP))
        self.assertIn("ambiguous_column", codes(r))
        self.assertEqual(r["fixed_query"], "SELECT id FROM customers c JOIN orders o ON c.id = o.customer_id")

    def test_missing_table_with_schema_is_confirmed(self):
        r = analyze("SELECT * FROM invoices", Schema.from_ddl(SHOP))
        self.assertEqual(r["errors"][0]["code"], "unknown_table")
        self.assertTrue(r["errors"][0]["confirmed"])

    def test_missing_table_without_schema_is_NOT_reported(self):
        r = analyze("SELECT * FROM invoices")
        self.assertEqual(r["status"], "ok", r["errors"])
        self.assertTrue(r["requires_schema"])
        self.assertEqual(r["validation"]["status"], "valid_syntax")

    def test_incomplete_schema_downgrades_missing_table(self):
        r = analyze("SELECT * FROM invoices", Schema.from_ddl(SHOP), schema_complete=False)
        self.assertFalse(r["errors"][0]["confirmed"])

    def test_missing_column(self):
        r = analyze("SELECT nickname FROM customers", Schema.from_ddl(SHOP))
        self.assertEqual(r["errors"][0]["code"], "unknown_column")

    def test_invalid_join_reference(self):
        r = analyze("SELECT * FROM customers c JOIN orders o ON c.id = o.nope", Schema.from_ddl(SHOP))
        self.assertEqual(r["errors"][0]["code"], "unknown_column")

    def test_insert_value_count(self):
        r = self.run_flag(USERS, "INSERT INTO users (id, name) VALUES (1)", "insert_value_count", confirmed=True)
        self.assertTrue(r["needs_input"])

    def test_insert_without_columns_uses_schema_width(self):
        self.run_flag(SHOP, "INSERT INTO customers VALUES (1, 'A', 'extra')", "insert_value_count")

    def test_insert_select_count(self):
        self.run_flag(SHOP, "INSERT INTO customers (id, name) SELECT id FROM orders", "insert_select_count")

    def test_insert_unknown_column(self):
        self.run_flag(SHOP, "INSERT INTO customers (id, nickname) VALUES (1, 'x')", "unknown_column")

    def test_update_set_with_and(self):
        self.run_flag(USERS, "UPDATE users SET name = 'x' AND age = 3 WHERE id = 1", "update_set_and", fixed=True)


class LogicalTests(Base):
    def test_null_comparison(self):
        self.run_fix(USERS, USERS_DATA, "SELECT name FROM users WHERE email = NULL", "null_comparison", [("Mona",)])

    def test_not_equal_null(self):
        self.run_fix(USERS, USERS_DATA, "SELECT name FROM users WHERE email <> NULL", "null_comparison",
                     [("Ali",), ("Omar",)])

    def test_assignment_to_null_is_not_flagged(self):
        r = analyze("UPDATE users SET email = NULL WHERE id = 1", Schema.from_ddl(USERS))
        self.assertNotIn("null_comparison", codes(r))

    def test_insert_null_is_not_flagged(self):
        r = analyze("INSERT INTO customers VALUES (9, NULL)", Schema.from_ddl(SHOP))
        self.assertEqual(r["status"], "ok", r["errors"])

    def test_not_in_with_null_literal(self):
        self.run_flag(USERS, "SELECT * FROM users WHERE id NOT IN (1, NULL)", "not_in_null", confirmed=True)

    def test_not_in_subquery_demonstrably_loses_rows(self):
        r = self.run_flag(USERS, "SELECT name FROM users WHERE id NOT IN (SELECT boss_id FROM users)",
                          "not_in_subquery_null", confirmed=False)
        rows = db(USERS, USERS_DATA).execute("SELECT name FROM users WHERE id NOT IN (SELECT boss_id FROM users)").fetchall()
        self.assertEqual(rows, [])  # boss_id contains NULL -> nothing returned, exactly what we warned about

    def test_left_join_filter_in_where(self):
        r = self.run_flag(SHOP, "SELECT c.name, o.id FROM customers c LEFT JOIN orders o ON c.id = o.customer_id "
                                "WHERE o.status = 'done'", "left_join_filtered_by_where", confirmed=False)
        fixed = r["suggested_fixes"][0]["sql"]
        rows = db(SHOP, SHOP_DATA).execute(fixed).fetchall()
        self.assertEqual(sorted(rows, key=repr), sorted([("A", 10), ("B", 12), ("C", None)], key=repr))  # A keeps only its matching order; B, C survive

    def test_left_join_is_null_anti_join_is_clean(self):
        r = analyze("SELECT c.name FROM customers c LEFT JOIN orders o ON c.id = o.customer_id WHERE o.id IS NULL",
                    Schema.from_ddl(SHOP))
        self.assertEqual(r["status"], "ok", r["errors"])

    def test_missing_join_condition_uses_foreign_key(self):
        r = self.run_fix(SHOP, SHOP_DATA, "SELECT c.name, o.total FROM customers c JOIN orders o", "missing_join_condition",
                         [("A", 100), ("A", 50), ("B", 70)])
        self.assertIn("c.id = o.customer_id", r["fixed_query"])

    def test_missing_join_condition_unknown_relation_asks(self):
        ddl = "CREATE TABLE a(x INTEGER); CREATE TABLE b(y INTEGER);"
        r = analyze("SELECT * FROM a JOIN b", Schema.from_ddl(ddl))
        self.assertIn("missing_join_condition", codes(r))
        self.assertEqual(r["fixed_query"], "SELECT * FROM a JOIN b")
        self.assertTrue(r["needs_input"])

    def test_cartesian_comma_join(self):
        self.run_flag(SHOP, "SELECT * FROM customers, orders", "cartesian_product", confirmed=False)

    def test_between_reversed(self):
        self.run_fix(USERS, USERS_DATA, "SELECT name FROM users WHERE age BETWEEN 40 AND 20", "between_reversed",
                     [("Ali",), ("Mona",)])

    def test_between_valid_is_clean(self):
        r = analyze("SELECT name FROM users WHERE age BETWEEN 20 AND 40 AND id > 0", Schema.from_ddl(USERS))
        self.assertEqual(r["status"], "ok", r["errors"])

    def test_integer_division(self):
        r = self.run_flag(USERS, "SELECT 1/2 AS half FROM users", "integer_division", confirmed=False)
        self.assertEqual(db(USERS, USERS_DATA).execute(r["suggested_fixes"][0]["sql"]).fetchone(), (0.5,))

    def test_integer_division_schema_columns(self):
        self.run_flag(USERS, "SELECT age / id FROM users", "integer_division")

    def test_and_instead_of_or(self):
        r = self.run_flag(USERS, "SELECT name FROM users WHERE name = 'Ali' AND name = 'Omar'", "contradictory_and")
        rows = db(USERS, USERS_DATA).execute(r["suggested_fixes"][0]["sql"]).fetchall()
        self.assertEqual(sorted(rows), [("Ali",), ("Omar",)])

    def test_or_instead_of_and(self):
        self.run_flag(USERS, "SELECT name FROM users WHERE name <> 'Ali' OR name <> 'Omar'", "tautology_or")

    def test_limit_without_order(self):
        self.run_flag(USERS, "SELECT name FROM users LIMIT 1", "limit_without_order", confirmed=False)


class SafetyTests(Base):
    def test_update_without_where(self):
        r = self.run_flag(USERS, "UPDATE users SET age = 0", "dml_without_where")
        self.assertEqual(r["errors"][0]["severity"], "Critical")

    def test_delete_without_where(self):
        self.run_flag(USERS, "DELETE FROM users", "dml_without_where")

    def test_where_one_equals_one_is_not_a_filter(self):
        self.run_flag(USERS, "DELETE FROM users WHERE 1 = 1", "dml_without_where")

    def test_delete_with_where_is_fine(self):
        self.assertEqual(analyze("DELETE FROM users WHERE id = 3", Schema.from_ddl(USERS))["status"], "ok")

    def test_drop_is_flagged(self):
        self.run_flag(USERS, "DROP TABLE users", "destructive_statement")

    def test_analysis_never_modifies_a_database(self):
        path = os.path.join(tempfile.mkdtemp(), "prod.db")
        conn = sqlite3.connect(path)
        conn.executescript(USERS + USERS_DATA)
        conn.commit()
        schema = Schema.from_sqlite_connection(conn)  # structure only
        for sql in ("DELETE FROM users", "DROP TABLE users", "UPDATE users SET age = 0", "TRUNCATE users",
                    "ATTACH DATABASE 'x.db' AS x"):
            analyze(sql, schema)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0], 3)
        self.assertEqual(conn.execute("SELECT age FROM users WHERE id=1").fetchone()[0], 30)
        self.assertFalse(os.path.exists("x.db"))
        self.assertEqual(schema.table("users").col_names(), ["id", "name", "email", "age", "boss_id"])


class DialectTests(Base):
    def test_limit_to_top_for_mssql(self):
        r = analyze("SELECT name FROM users ORDER BY name LIMIT 5", dialect="mssql")
        self.assertIn("dialect_limit", codes(r))
        self.assertEqual(r["fixed_query"], "SELECT TOP 5 name FROM users ORDER BY name")

    def test_top_to_limit_for_postgres(self):
        r = analyze("SELECT TOP 5 name FROM users ORDER BY name", dialect="postgres")
        self.assertEqual(r["fixed_query"], "SELECT name FROM users ORDER BY name LIMIT 5")

    def test_top_to_limit_sqlite_runs(self):
        self.run_fix(USERS, USERS_DATA, "SELECT TOP 2 name FROM users ORDER BY name", "dialect_top", [("Ali",), ("Mona",)])

    def test_isnull_to_coalesce_in_sqlite(self):
        self.run_fix(USERS, USERS_DATA, "SELECT ISNULL(email, 'none') FROM users", "dialect_function")

    def test_isnull_is_fine_in_mssql(self):
        self.assertNotIn("dialect_function", codes(analyze("SELECT ISNULL(email, 'none') FROM users", dialect="mssql")))

    def test_getdate_for_postgres(self):
        r = analyze("SELECT GETDATE()", dialect="postgres")
        self.assertEqual(r["fixed_query"], "SELECT CURRENT_TIMESTAMP")

    def test_backticks_for_postgres(self):
        r = analyze("SELECT `name` FROM users", dialect="postgres")
        self.assertEqual(r["fixed_query"], 'SELECT "name" FROM users')

    def test_auto_increment_for_sqlite_is_suggestion(self):
        r = analyze("CREATE TABLE t (id INTEGER PRIMARY KEY AUTO_INCREMENT)", dialect="sqlite")
        self.assertIn("dialect_auto_increment", codes(r))

    def test_mysql_pipe_concat_warning(self):
        self.assertIn("dialect_concat", codes(analyze("SELECT a || b FROM t", dialect="mysql")))

    def test_unsupported_dialect_message(self):
        r = analyze("SELECT 1", dialect="oracle")
        self.assertEqual(r["status"], "error")
        self.assertIn("Unsupported dialect", r["errors"][0]["message"])

    def test_non_sqlite_validation_is_honest_without_sqlglot(self):
        r = analyze("SELECT 1", dialect="postgres")
        self.assertIn(r["validation"]["status"], ("valid", "unavailable"))


CLEAN = [
    "SELECT id, name FROM users WHERE age > 20 ORDER BY name LIMIT 5",
    "SELECT u.name, COUNT(*) AS n FROM users u JOIN users b ON u.boss_id = b.id GROUP BY u.name HAVING COUNT(*) >= 1",
    "WITH adults AS (SELECT id, name FROM users WHERE age >= 18) SELECT name FROM adults",
    "SELECT name, ROW_NUMBER() OVER (PARTITION BY age ORDER BY name) AS rn FROM users",
    "SELECT name, SUM(age) OVER (ORDER BY id) AS running FROM users",
    "SELECT name FROM users WHERE id IN (SELECT boss_id FROM users WHERE boss_id IS NOT NULL)",
    "SELECT CASE WHEN age > 30 THEN 'old' ELSE 'young' END AS bucket, COUNT(*) FROM users GROUP BY 1",
    "SELECT name FROM users WHERE email IS NULL",
    "SELECT name FROM users WHERE email IS NOT NULL AND age BETWEEN 10 AND 90",
    "SELECT age, COUNT(*) AS n FROM users GROUP BY age ORDER BY n DESC",
    "SELECT name FROM users WHERE EXISTS (SELECT 1 FROM users b WHERE b.boss_id = users.id)",
    "SELECT name AS n, age a FROM users",
    "SELECT 1.0 * age / id FROM users",
    "SELECT 1; SELECT 2",
    "INSERT INTO users (id, name) VALUES (9, 'Z'), (10, 'Y')",
    "UPDATE users SET email = NULL, age = age + 1 WHERE id = 2",
    "SELECT DISTINCT name FROM users -- trailing comment with WHERE = NULL",
    "SELECT name FROM users /* DELETE FROM users */",
    "SELECT name FROM users WHERE name = 'it''s'",
]


class FalsePositiveTests(unittest.TestCase):
    def test_clean_queries_stay_quiet(self):
        schema = Schema.from_ddl(USERS)
        for sql in CLEAN:
            r = analyze(sql, schema)
            real = [e for e in r["errors"] if e["severity"] in ("Critical", "High", "Medium")]
            self.assertEqual(real, [], f"false positive on: {sql}")
            self.assertEqual(r["fixed_query"], sql, f"clean query was rewritten: {sql}")


class RobustnessTests(unittest.TestCase):
    def test_empty_and_garbage_do_not_crash(self):
        for sql in ("", "   ", ";;;", "$$$ ### ???", "SELECT", "(((((", ")))))", "'", "/*", "\x00\x01"):
            r = analyze(sql)
            self.assertIn(r["status"], ("ok", "error", "warning"), sql)
            self.assertNotIn("Traceback", str(r))

    def test_huge_input_rejected_politely(self):
        r = analyze("SELECT 1 " * 50000)
        self.assertEqual(r["status"], "error")

    def test_large_valid_query_is_fast(self):
        cols = ", ".join(f"age + {i} AS c{i}" for i in range(2000))
        r = analyze(f"SELECT {cols} FROM users", Schema.from_ddl(USERS))
        self.assertEqual(r["status"], "ok", r["errors"][:1])

    def test_multiple_statements_each_fixed(self):
        r = analyze("SELECT id name email FROM users;\nSELECT name FROM users WHERE email = NULL;", Schema.from_ddl(USERS))
        self.assertEqual(r["fixed_query"], "SELECT id, name, email FROM users;\nSELECT name FROM users WHERE email IS NULL;")
        self.assertEqual(r["statements"], 2)

    def test_nested_subquery_and_cte_are_analysed(self):
        sql = "WITH t AS (SELECT id name email FROM users) SELECT * FROM t"
        r = analyze(sql, Schema.from_ddl(USERS))
        self.assertEqual(r["fixed_query"], "WITH t AS (SELECT id, name, email FROM users) SELECT * FROM t")

    def test_repeated_calls_are_stable(self):
        schema = Schema.from_ddl(USERS)
        a = analyze("SELECT id name FROM users", schema)
        b = analyze("SELECT id name FROM users", schema)
        self.assertEqual(a["fixed_query"], b["fixed_query"])

    def test_schema_from_other_dialect_ddl(self):
        s = Schema.from_ddl("CREATE TABLE `t` (id INT AUTO_INCREMENT PRIMARY KEY, n VARCHAR(5) NOT NULL DEFAULT 'x') ENGINE=InnoDB;")
        self.assertEqual(s.table("t").col_names(), ["id", "n"])
        self.assertTrue(s.table("t").column("n").notnull)

    def test_schema_constraints_and_fks(self):
        s = Schema.from_ddl(SHOP)
        self.assertEqual(s.table("orders").fks, [("customer_id", "customers", "id")])
        self.assertTrue(s.table("customers").column("id").pk)

    def test_schema_from_information_schema_rows(self):
        s = Schema.from_columns([("t", "a", "INTEGER"), ("t", "b", "TEXT")])
        self.assertEqual(s.table("t").col_names(), ["a", "b"])


class PropertyFuzzTests(unittest.TestCase):
    """Random corruption of valid queries: never crash, never rewrite what the engine accepts (except
    logical rules), and never present a still-unparsable query as the corrected one."""
    BASE = ["SELECT id, name, email FROM users WHERE age > 20 ORDER BY name",
            "SELECT u.name, SUM(o.total) AS t FROM customers u JOIN orders o ON u.id = o.customer_id GROUP BY u.name HAVING SUM(o.total) > 10",
            "SELECT status, COUNT(*) FROM orders WHERE total BETWEEN 1 AND 99 GROUP BY status ORDER BY 2 DESC LIMIT 5",
            "WITH t AS (SELECT id, age FROM users) SELECT id FROM t WHERE age IS NOT NULL",
            "SELECT name FROM users WHERE id IN (SELECT customer_id FROM orders WHERE status = 'done')",
            "UPDATE users SET email = 'x' WHERE id = 1", "DELETE FROM orders WHERE total < 0",
            "INSERT INTO users (id, name) VALUES (1, 'a')"]
    LOGICAL_OK = {"between_reversed", "null_comparison", "left_join_filtered_by_where", "aggregate_in_where",
                  "dialect_function", "dialect_limit", "dialect_top", "missing_join_condition", "dml_without_where"}

    def test_fuzz(self):
        from Engine.analyzer import oracle
        from Engine.analyzer.lexer import tokenize
        import logging
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        schema = Schema.from_ddl(USERS + SHOP)
        rng = random.Random(12345)
        for _ in range(1500):
            q = rng.choice(self.BASE)
            toks = [t.text for t in tokenize(q)]
            i = rng.randrange(len(toks))
            op = rng.choice(["del", "dup", "swap", "ins"])
            if op == "del" and len(toks) > 2: toks.pop(i)
            elif op == "dup": toks.insert(i, toks[i])
            elif op == "swap" and len(toks) > 2:
                j = rng.randrange(len(toks)); toks[i], toks[j] = toks[j], toks[i]
            else: toks.insert(i, rng.choice([",", "(", ")", "'", "=", "NULL", "WHERE", "AND", "===", "FROM"]))
            m = " ".join(toks)
            r = analyze(m, schema)
            self.assertNotEqual(r["errors"][:1] and r["errors"][0]["code"], "analysis_failed", m)
            valid_before = oracle.check_sqlite(m, schema).ok is True
            if r["fixed_query"] != m:
                if valid_before:
                    self.assertTrue({a["code"] for a in r["applied_fixes"]} <= self.LOGICAL_OK, (m, r["applied_fixes"]))
                self.assertNotEqual(r["validation"].get("category"), "syntax", (m, r["fixed_query"]))


class NameInvarianceTests(unittest.TestCase):
    """Detection must depend on structure, not on table or column names."""
    def test_renamed_schema_gives_same_findings(self):
        rng = random.Random(7)
        names = lambda: "x" + "".join(rng.choices(string.ascii_lowercase, k=6))
        t1, t2, c1, c2, c3 = (names() for _ in range(5))
        ddl = f"CREATE TABLE {t1}({c1} INTEGER PRIMARY KEY, {c2} TEXT, {c3} INTEGER);"
        for sql, code in ((f"SELECT {c1} {c2} {c3} FROM {t1}", "missing_comma"),
                          (f"SELECT {c2} FROM {t1} WHERE {c3} = NULL", "null_comparison"),
                          (f"SELECT {c2} FROM {t1} ORDER BY {c2} WHERE {c3} > 1", "clause_order")):
            r = analyze(sql, Schema.from_ddl(ddl))
            self.assertIn(code, codes(r))
            self.assertEqual(r["validation"]["status"], "valid", r)


class LLMTests(unittest.TestCase):
    schema = Schema.from_ddl(SHOP)
    sql = "SELECT * FROM orders"

    def test_invalid_json_is_ignored(self):
        self.assertEqual(llm_review(self.sql, self.schema, None, lambda p: "not json"), [])

    def test_timeout_is_ignored(self):
        def boom(p): raise TimeoutError()
        self.assertEqual(llm_review(self.sql, self.schema, None, boom), [])

    def test_hallucinated_table_fix_is_rejected(self):
        resp = '{"issues":[{"message":"use payments","kind":"logical","fixed_query":"SELECT * FROM payments","confidence":0.9}]}'
        out = llm_review(self.sql, self.schema, None, lambda p: resp)
        self.assertEqual(len(out), 1)
        self.assertIsNone(out[0]["suggestion"])
        self.assertFalse(out[0]["issue"]["confirmed"])

    def test_valid_fix_becomes_a_low_trust_suggestion(self):
        resp = '```json\n{"issues":[{"message":"only done","kind":"logical","fixed_query":"SELECT * FROM orders WHERE status = \'done\'","confidence":0.95}]}\n```'
        out = llm_review(self.sql, self.schema, "only completed orders", lambda p: resp)
        self.assertIsNotNone(out[0]["suggestion"])
        self.assertLessEqual(out[0]["suggestion"]["confidence"], 0.7)

    def test_analyze_merges_llm_without_changing_fixed_query(self):
        resp = '{"issues":[{"message":"m","kind":"logical","fixed_query":null,"confidence":0.4}]}'
        r = analyze(self.sql, self.schema, llm=lambda p: resp)
        self.assertEqual(r["fixed_query"], self.sql)
        self.assertTrue(any(i["source"] == "llm" for i in r["remaining_issues"]))


if __name__ == "__main__":
    unittest.main()
