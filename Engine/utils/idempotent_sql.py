"""
Engine utilities for making SQL scripts idempotent (safe to run multiple times).
"""

import re


# نمط يطابق أوامر CREATE TABLE (مع أو بدون IF NOT EXISTS)
_CREATE_TABLE_PATTERN = re.compile(
    r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\"[^\"]+\"|`[^`]+`|[\w.]+)",
    re.IGNORECASE,
)


def make_create_table_if_not_exists(sql: str) -> str:
    """
    تعدل جميع أوامر CREATE TABLE في السكربت بحيث تصبح:
        CREATE TABLE ...   →   CREATE TABLE IF NOT EXISTS ...

    Args:
        sql: النص الكامل للسكربت SQL.

    Returns:
        النص المعدل (مع IF NOT EXISTS).
    """
    def _replace_match(match):
        original = match.group(0)
        # إذا كان الـ CREATE TABLE يحتوي على IF NOT EXISTS، نتركه كما هو
        if "IF NOT EXISTS" in original.upper():
            return original
        #否则 نضيف IF NOT EXISTS بعد CREATE TABLE
        return original.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1)

    return _CREATE_TABLE_PATTERN.sub(_replace_match, sql)


def normalize_sql_for_engine(sql: str) -> str:
    """
    تطبيع كامل لل SQL قبل تمريره للـ ECHO Engine.
    """
    sql = make_create_table_if_not_exists(sql)
    return sql
