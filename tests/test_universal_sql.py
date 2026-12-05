"""The 15 required repair test cases from the master task.

Each case runs the full schema-aware analyze() pipeline and checks that the
expected corrected SQL is produced. We strip the leading CREATE TABLE / INSERT
setup and analyze ONLY the broken statement together with a Schema built from it,
so the repair runs with full context exactly as in the real UI.
"""
import pytest

from Engine.analyzer.analyzer import analyze
from Engine.analyzer.schema import Schema
from Engine.analyzer.lexer import split_statements


def _schema_and_query(full_sql):
    """Split a script into (schema_from_ddl_and_dml, target_query).

    The last statement is the one to repair; everything before it is setup
    (CREATE TABLE / INSERT) used to build the schema.
    """
    spans = split_statements(full_sql)
    assert spans, "no statements found"
    # Build schema DDL from all CREATE TABLE statements only.
    ddl_parts = []
    for a, b in spans[:-1]:
        stmt = full_sql[a:b].strip()
        if stmt.upper().startswith("CREATE TABLE"):
            ddl_parts.append(stmt + ";")
    schema = Schema.from_ddl("\n".join(ddl_parts)) if ddl_parts else None
    target = full_sql[spans[-1][0]:spans[-1][1]].strip()
    return schema, target


def _fixed_query(full_sql, requirement=None):
    schema, target = _schema_and_query(full_sql)
    result = analyze(target, schema=schema, dialect="sqlite", requirement=requirement)
    return result


def _norm(sql):
    """Normalise whitespace + trailing semicolons for comparison."""
    return " ".join((sql or "").strip().rstrip(";").split()).lower()


# --------------------------------------------------------------------------- #
# The 15 required cases
# --------------------------------------------------------------------------- #
CASES = {
    "test1_missing_commas": (
        """CREATE TABLE users (id INTEGER PRIMARY KEY, name VARCHAR(100), email VARCHAR(255));
           INSERT INTO users VALUES (1,'Ahmed','ahmed@gmail.com'),(2,'Mohamed','mohamed@gmail.com');
           SELECT id name email FROM users;""",
        "SELECT id, name, email FROM users",
    ),
    "test2_missing_from": (
        """CREATE TABLE employees (id INTEGER PRIMARY KEY, name VARCHAR(100), salary DECIMAL(10,2));
           INSERT INTO employees VALUES (1,'Ahmed',5000),(2,'Ali',7000);
           SELECT id, name, salary employees WHERE salary > 4000;""",
        "SELECT id, name, salary FROM employees WHERE salary > 4000",
    ),
    "test3_invalid_operator": (
        """CREATE TABLE products (id INTEGER PRIMARY KEY, product_name VARCHAR(100), price DECIMAL(10,2));
           INSERT INTO products VALUES (1, 'Laptop', 15000), (2, 'Mouse', 500);
           SELECT * FROM products WHERE price === 15000;""",
        "SELECT * FROM products WHERE price = 15000",
    ),
    "test4_unclosed_string": (
        """CREATE TABLE customers (id INTEGER PRIMARY KEY, name VARCHAR(100), city VARCHAR(100));
           INSERT INTO customers VALUES (1, 'Ahmed', 'Cairo'), (2, 'Ali', 'Alexandria');
           SELECT * FROM customers WHERE city = 'Cairo;""",
        "SELECT * FROM customers WHERE city = 'Cairo'",
    ),
    "test5_missing_paren": (
        """CREATE TABLE employees (id INTEGER PRIMARY KEY, name VARCHAR(100), salary INTEGER, department_id INTEGER);
           INSERT INTO employees VALUES (1, 'Ahmed', 6000, 1), (2, 'Ali', 3000, 2);
           SELECT * FROM employees WHERE (salary > 5000 AND department_id = 1;""",
        "SELECT * FROM employees WHERE (salary > 5000 AND department_id = 1)",
    ),
    "test6_clause_order": (
        """CREATE TABLE products (id INTEGER PRIMARY KEY, name VARCHAR(100), price INTEGER);
           INSERT INTO products VALUES (1, 'Laptop', 15000), (2, 'Mouse', 500);
           SELECT * FROM products ORDER BY price WHERE price > 1000;""",
        "SELECT * FROM products WHERE price > 1000 ORDER BY price",
    ),
    "test7_and_instead_of_or": (
        """CREATE TABLE employees (id INTEGER PRIMARY KEY, name VARCHAR(100), department VARCHAR(50));
           INSERT INTO employees VALUES (1, 'Ahmed', 'IT'), (2, 'Ali', 'HR'), (3, 'Omar', 'Finance');
           SELECT * FROM employees WHERE department = 'IT' AND department = 'HR';""",
        "SELECT * FROM employees WHERE department = 'IT' OR department = 'HR'",
    ),
    "test8_null_comparison": (
        """CREATE TABLE users (id INTEGER PRIMARY KEY, name VARCHAR(100), email VARCHAR(255));
           INSERT INTO users VALUES (1, 'Ahmed', NULL), (2, 'Ali', 'ali@gmail.com'), (3, 'Omar', NULL);
           SELECT * FROM users WHERE email = NULL;""",
        "SELECT * FROM users WHERE email IS NULL",
    ),
    "test9_agg_in_where": (
        """CREATE TABLE employees (id INTEGER PRIMARY KEY, name VARCHAR(100), department_id INTEGER);
           INSERT INTO employees VALUES (1, 'Ahmed', 1), (2, 'Ali', 1), (3, 'Omar', 1), (4, 'Youssef', 2);
           SELECT department_id, COUNT(*) FROM employees WHERE COUNT(*) > 2 GROUP BY department_id;""",
        "SELECT department_id, COUNT(*) FROM employees GROUP BY department_id HAVING COUNT(*) > 2",
    ),
    "test10_incorrect_group_by": (
        """CREATE TABLE employees (id INTEGER PRIMARY KEY, name VARCHAR(100), department_id INTEGER, salary INTEGER);
           INSERT INTO employees VALUES (1, 'Ahmed', 1, 5000), (2, 'Ali', 1, 6000), (3, 'Omar', 2, 7000);
           SELECT department_id, name, AVG(salary) FROM employees GROUP BY department_id;""",
        "SELECT department_id, AVG(salary) FROM employees GROUP BY department_id",
    ),
    "test11_duplicate_counting": (
        """CREATE TABLE customers (id INTEGER PRIMARY KEY, name VARCHAR(100));
           CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER, total_amount DECIMAL(10,2));
           INSERT INTO customers VALUES (1, 'Ahmed'), (2, 'Ali'), (3, 'Omar');
           INSERT INTO orders VALUES (1, 1, 500), (2, 1, 700), (3, 2, 300);
           SELECT COUNT(*) FROM customers c JOIN orders o ON c.id = o.customer_id;""",
        "SELECT COUNT(DISTINCT c.id) FROM customers c JOIN orders o ON c.id = o.customer_id",
    ),
    "test12_left_join_filter": (
        """CREATE TABLE customers (id INTEGER PRIMARY KEY, name VARCHAR(100));
           CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER, status VARCHAR(50));
           INSERT INTO customers VALUES (1, 'Ahmed'), (2, 'Ali'), (3, 'Omar');
           INSERT INTO orders VALUES (1, 1, 'completed'), (2, 2, 'cancelled');
           SELECT c.id, c.name, o.id FROM customers c LEFT JOIN orders o ON c.id = o.customer_id WHERE o.status = 'completed';""",
        "SELECT c.id, c.name, o.id FROM customers c LEFT JOIN orders o ON c.id = o.customer_id AND o.status = 'completed'",
    ),
    "test13_not_in_with_null": (
        """CREATE TABLE customers (id INTEGER PRIMARY KEY, name VARCHAR(100));
           CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER);
           INSERT INTO customers VALUES (1, 'Ahmed'), (2, 'Ali'), (3, 'Omar');
           INSERT INTO orders VALUES (1, 1), (2, NULL);
           SELECT * FROM customers WHERE id NOT IN (SELECT customer_id FROM orders);""",
        "SELECT * FROM customers c WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.id)",
    ),
    "test14_date_filtering": (
        """CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_name VARCHAR(100), order_date TEXT, total_amount DECIMAL(10,2));
           INSERT INTO orders VALUES (1, 'Ahmed', '2026-01-01 09:30:00', 500), (2, 'Ali', '2026-01-01 15:45:00', 700), (3, 'Omar', '2026-01-02 10:00:00', 300);
           SELECT * FROM orders WHERE order_date = '2026-01-01';""",
        "SELECT * FROM orders WHERE order_date >= '2026-01-01 00:00:00' AND order_date < '2026-01-02 00:00:00'",
    ),
    "test15_update_without_where": (
        """CREATE TABLE employees (id INTEGER PRIMARY KEY, name VARCHAR(100), department VARCHAR(50), salary DECIMAL(10,2));
           INSERT INTO employees VALUES (1, 'Ahmed', 'IT', 5000), (2, 'Ali', 'HR', 4000), (3, 'Omar', 'IT', 6000);
           UPDATE employees SET salary = salary * 1.10;""",
        "UPDATE employees SET salary = salary * 1.10 WHERE department = 'IT'",
    ),
}


@pytest.mark.parametrize("case_id, data", CASES.items())
def test_repair_cases(case_id, data):
    full_sql, expected_sql = data
    requirement = "Find employees from IT or HR departments." if case_id == "test7_and_instead_of_or" else None

    result = _fixed_query(full_sql, requirement=requirement)

    assert _norm(result["fixed_query"]) == _norm(expected_sql), f"Failed {case_id}"


def test_select_without_schema_is_accepted():
    query = "SELECT id, name FROM users WHERE id > 10;"
    result = analyze(query)

    assert result["status"] != "error"
    assert any("Tip:" in hint for hint in result.get("hints", []))
