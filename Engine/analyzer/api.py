"""FastAPI router: POST /analyze  (plugs into ECHO's main.py without touching existing endpoints)."""
from typing import Any, Dict, Optional

from fastapi import APIRouter
from pydantic import BaseModel, Field

from .analyzer import analyze
from .schema import Schema

router = APIRouter()


class AnalyzeRequest(BaseModel):
    sql: str = Field(..., max_length=100_000)
    dialect: str = "sqlite"
    schema_ddl: Optional[str] = Field(None, max_length=500_000, description="CREATE TABLE statements")
    schema_complete: bool = True
    requirement: Optional[str] = Field(None, max_length=2_000)


@router.post("/analyze", response_model=Dict[str, Any])
def analyze_sql(req: AnalyzeRequest):
    schema = Schema.from_ddl(req.schema_ddl) if req.schema_ddl else None
    result = analyze(req.sql, schema, req.dialect, req.schema_complete, req.requirement)
    if schema is not None and schema.warnings:
        result["schema_warnings"] = schema.warnings
    return result