"""
Cloud-compatible Tables Router

Refs #180: ZeroDB Cloud's table/row API, served by ZeroDB Local so a client
written against Cloud (e.g. by setting ZERODB_BASE_URL to a local server) keeps
working. Request and response shapes follow Cloud's published OpenAPI spec
(https://api.ainative.studio/openapi.json):

    POST   /tables                              create table   -> ZeroDBTableResponse
    GET    /tables                              list tables    -> PaginatedTablesResponse
    GET    /tables/{table_id}                   get table      -> ZeroDBTableResponse
    DELETE /tables/{table_name}                 delete table   -> {message}
    POST   /tables/{t}/rows                     insert row     -> ZeroDBRowResponse
    GET    /tables/{t}/rows                     list rows      -> PaginatedRowsResponse
    POST   /tables/{t}/rows/batch               insert rows    -> BulkRowCreateResponse
    PUT    /tables/{t}/rows/bulk                bulk update    -> BulkUpdateResponse
    DELETE /tables/{t}/rows/bulk                bulk delete    -> BulkDeleteResponse
    GET    /tables/{t}/rows/{row_id}            get row        -> ZeroDBRowResponse
    PUT    /tables/{t}/rows/{row_id}            replace row    -> ZeroDBRowResponse
    DELETE /tables/{t}/rows/{row_id}            soft delete    -> {message}
    POST   /tables/{t}/rows/{row_id}/restore    restore row    -> ZeroDBRowResponse
    POST   /tables/{t}/query                    Mongo query    -> MongoQueryResponse
    GET    /tables/{t}/count                    count rows     -> {count, table}
    POST   /tables/{t}/count                    count matching -> {count, table, filter_summary}

How it is mounted (api/main.py): under /api/v1 this router is registered
BEFORE the original tables router, so where the two define the same path and
method (create/list/get/delete table, query) the Cloud shape wins. Under /v1
it is registered AFTER, so the dashboard and other existing /v1 clients keep
the original local shapes, and only gain the routes that did not exist there.

Errors use Cloud's envelope: {"detail", "error_code", "next_action"}.
"""
import time
from typing import Any, Dict, List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from auth import get_current_user_flexible
from services import mongo_filter
from services.database_service import database_service
from services.table_rows_service import (
    TableNotFound,
    elapsed_ms,
    table_rows_service,
)
from services.tables_service import tables_service

router = APIRouter()

LARGE_OPERATION_THRESHOLD = 100


class CloudAPIError(Exception):
    """An error rendered in Cloud's APIErrorResponse envelope."""

    def __init__(self, status_code: int, detail: str, error_code: str, next_action: str = ""):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.error_code = error_code
        self.next_action = next_action


async def cloud_api_error_handler(request, exc: CloudAPIError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail, "error_code": exc.error_code, "next_action": exc.next_action},
    )


def _not_found(exc: LookupError) -> CloudAPIError:
    code = "TABLE_NOT_FOUND" if isinstance(exc, TableNotFound) else "ROW_NOT_FOUND"
    return CloudAPIError(404, f"Not found: {exc}", code, "Check the table name and row_id.")


def _bad_filter(exc: Exception) -> CloudAPIError:
    return CloudAPIError(400, str(exc), "INVALID_FILTER", "Fix the filter or update document.")


# ---------------------------------------------------------------------------
# Schemas (field names follow Cloud's OpenAPI components)
# ---------------------------------------------------------------------------

class ZeroDBTableCreate(BaseModel):
    table_name: str
    schema_definition: Optional[Dict[str, Any]] = Field(
        default=None,
        validation_alias=AliasChoices("schema_definition", "schema"),
        description="Table schema definition (accepts `schema` or `schema_definition`)",
    )
    description: Optional[str] = None
    project_id: Optional[UUID] = None


class ZeroDBTableResponse(BaseModel):
    table_name: str
    schema_definition: Optional[Dict[str, Any]] = None
    table_id: str
    project_id: str
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class PaginatedTablesResponse(BaseModel):
    total: int
    skip: int
    limit: int
    has_more: bool
    data: List[ZeroDBTableResponse]


class DeleteResponse(BaseModel):
    message: str


class ZeroDBRowCreate(BaseModel):
    row_data: Dict[str, Any]


class ZeroDBRowUpdate(BaseModel):
    row_data: Dict[str, Any]


class ZeroDBRowResponse(BaseModel):
    row_data: Dict[str, Any]
    row_id: str
    project_id: str
    table_id: str
    table_name: str
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


class PaginatedRowsResponse(BaseModel):
    total: int
    skip: int
    limit: int
    has_more: bool
    data: List[ZeroDBRowResponse]


class BulkRowCreateRequest(BaseModel):
    rows: List[ZeroDBRowCreate] = Field(..., min_length=1, max_length=1000)


class BulkRowCreateError(BaseModel):
    index: int
    error: str


class BulkRowCreateResponse(BaseModel):
    created: List[ZeroDBRowResponse] = []
    errors: List[BulkRowCreateError] = []
    success_count: int
    error_count: int
    total_time_ms: float


class MongoQueryRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    filter: Optional[Dict[str, Any]] = None
    sort: Optional[Dict[str, int]] = None
    limit: int = Field(default=50, ge=1, le=10000)
    skip: int = Field(default=0, ge=0, validation_alias=AliasChoices("skip", "offset"))
    projection: Optional[Dict[str, int]] = None


class MongoQueryResponse(BaseModel):
    total: int
    skip: int
    limit: int
    has_more: bool
    filter_summary: Dict[str, Any]
    execution_time_ms: float
    data: List[ZeroDBRowResponse]


class CountRowsResponse(BaseModel):
    count: int
    table: str


class CountRowsFilteredResponse(BaseModel):
    count: int
    table: str
    filter_summary: Dict[str, Any]


class BulkUpdateRequest(BaseModel):
    filter: Dict[str, Any]
    update: Dict[str, Any]
    confirm_large_operation: bool = False


class BulkUpdateResponse(BaseModel):
    matched_count: int
    modified_count: int
    filter_used: Dict[str, Any]
    update_operators: Dict[str, Any]
    execution_time_ms: float
    warnings: List[str] = []


class BulkDeleteRequest(BaseModel):
    filter: Dict[str, Any]
    confirm_large_operation: bool = False


class BulkDeleteResponse(BaseModel):
    deleted_count: int
    filter_used: Dict[str, Any]
    execution_time_ms: float
    warnings: List[str] = []


class ProjectUsage(BaseModel):
    vectors: int = 0
    tables: int = 0
    events: int = 0
    memory: int = 0
    storage: int = 0
    objectStorage: Optional[float] = None
    tier_limits: Dict[str, int] = {}


def _table_response(table: Dict[str, Any], project_id: UUID) -> ZeroDBTableResponse:
    return ZeroDBTableResponse(
        table_name=table["name"],
        schema_definition=table.get("schema"),
        table_id=str(table["id"]),
        project_id=str(project_id),
        created_at=table.get("created_at"),
        updated_at=table.get("updated_at"),
    )


def _page(rows: List[Dict[str, Any]], skip: int, limit: int,
          projection: Optional[Dict[str, int]] = None) -> List[Dict[str, Any]]:
    return [mongo_filter.apply_projection(r, projection) for r in rows[skip:skip + limit]]


async def _find(db, project_id, table_name, filter_doc, sort=None):
    try:
        return await table_rows_service.find(db, project_id, table_name, filter_doc, sort)
    except LookupError as exc:
        raise _not_found(exc)
    except mongo_filter.FilterError as exc:
        raise _bad_filter(exc)


_auth = [Depends(get_current_user_flexible)]


# ---------------------------------------------------------------------------
# Tables
# ---------------------------------------------------------------------------

@router.post("", response_model=ZeroDBTableResponse, dependencies=_auth)
async def create_table(project_id: UUID, body: ZeroDBTableCreate,
                       db: Session = Depends(database_service.get_db)):
    """Create a table (Cloud shape). A duplicate name answers 409."""
    if await tables_service.get_table(db, project_id, body.table_name):
        raise CloudAPIError(409, f"Table '{body.table_name}' already exists",
                            "TABLE_ALREADY_EXISTS", "Use the existing table or pick another name.")
    try:
        table = await tables_service.create_table(
            db=db, project_id=project_id, table_name=body.table_name,
            schema=body.schema_definition or {}, description=body.description,
        )
    except ValueError as exc:
        raise CloudAPIError(409, str(exc), "TABLE_ALREADY_EXISTS",
                            "Use the existing table or pick another name.")
    return _table_response(table, project_id)


@router.get("", response_model=PaginatedTablesResponse, dependencies=_auth)
async def list_tables(project_id: UUID, skip: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=1000),
                      db: Session = Depends(database_service.get_db)):
    total = db.execute(
        text("SELECT COUNT(*) FROM tables WHERE project_id = :pid AND deleted_at IS NULL"),
        {"pid": str(project_id)},
    ).scalar() or 0
    tables = await tables_service.list_tables(db=db, project_id=project_id, skip=skip, limit=limit)
    return PaginatedTablesResponse(
        total=total, skip=skip, limit=limit, has_more=skip + len(tables) < total,
        data=[_table_response(t, project_id) for t in tables],
    )


@router.get("/{table_id}", response_model=ZeroDBTableResponse, dependencies=_auth)
async def get_table(project_id: UUID, table_id: str, db: Session = Depends(database_service.get_db)):
    """Get a table by its table_id (Cloud) or by name (Local convenience)."""
    table = await tables_service.get_table(db, project_id, table_id)
    if not table:
        row = db.execute(
            text("SELECT name FROM tables WHERE project_id = :pid AND id = :id AND deleted_at IS NULL"),
            {"pid": str(project_id), "id": table_id},
        ).first()
        if row:
            table = await tables_service.get_table(db, project_id, row.name)
    if not table:
        raise _not_found(TableNotFound(f"Table '{table_id}' not found"))
    return _table_response(table, project_id)


@router.delete("/{table_name}", response_model=DeleteResponse, dependencies=_auth)
async def delete_table(project_id: UUID, table_name: str, db: Session = Depends(database_service.get_db)):
    if not await tables_service.delete_table(db=db, project_id=project_id, table_name=table_name):
        raise _not_found(TableNotFound(f"Table '{table_name}' not found"))
    return DeleteResponse(message=f"Table '{table_name}' deleted successfully")


# ---------------------------------------------------------------------------
# Query and count
# ---------------------------------------------------------------------------

@router.post("/{table_name}/query", response_model=MongoQueryResponse, dependencies=_auth)
async def query_rows(project_id: UUID, table_name: str, body: MongoQueryRequest,
                     db: Session = Depends(database_service.get_db)):
    start = time.perf_counter()
    rows = await _find(db, project_id, table_name, body.filter, body.sort)
    page = _page(rows, body.skip, body.limit, body.projection)
    return MongoQueryResponse(
        total=len(rows), skip=body.skip, limit=body.limit,
        has_more=body.skip + len(page) < len(rows),
        filter_summary=mongo_filter.summarize_filter(body.filter),
        execution_time_ms=elapsed_ms(start), data=page,
    )


@router.get("/{table_name}/count", response_model=CountRowsResponse, dependencies=_auth)
async def count_rows(project_id: UUID, table_name: str, db: Session = Depends(database_service.get_db)):
    rows = await _find(db, project_id, table_name, None)
    return CountRowsResponse(count=len(rows), table=table_name)


@router.post("/{table_name}/count", response_model=CountRowsFilteredResponse, dependencies=_auth)
async def count_rows_filtered(project_id: UUID, table_name: str, body: MongoQueryRequest,
                              db: Session = Depends(database_service.get_db)):
    rows = await _find(db, project_id, table_name, body.filter)
    return CountRowsFilteredResponse(
        count=len(rows), table=table_name, filter_summary=mongo_filter.summarize_filter(body.filter),
    )


# ---------------------------------------------------------------------------
# Rows: collection-level routes (registered before /rows/{row_id})
# ---------------------------------------------------------------------------

@router.post("/{table_name}/rows/batch", response_model=BulkRowCreateResponse, dependencies=_auth)
async def create_rows_batch(project_id: UUID, table_name: str, body: BulkRowCreateRequest,
                            db: Session = Depends(database_service.get_db)):
    start = time.perf_counter()
    try:
        await table_rows_service.require_table(db, project_id, table_name)
    except LookupError as exc:
        raise _not_found(exc)
    created, errors = [], []
    for index, row in enumerate(body.rows):
        try:
            created.append(await table_rows_service.insert_row(db, project_id, table_name, row.row_data))
        except Exception as exc:  # per-row failure must not fail the batch
            db.rollback()
            errors.append(BulkRowCreateError(index=index, error=str(exc)))
    return BulkRowCreateResponse(
        created=created, errors=errors, success_count=len(created),
        error_count=len(errors), total_time_ms=elapsed_ms(start),
    )


def _require_confirmation(matched: int, confirmed: bool) -> None:
    if matched > LARGE_OPERATION_THRESHOLD and not confirmed:
        raise CloudAPIError(
            400,
            f"This operation affects {matched} rows (more than {LARGE_OPERATION_THRESHOLD}). "
            "Set confirm_large_operation=true to proceed.",
            "CONFIRMATION_REQUIRED", "Resend with confirm_large_operation=true.",
        )


def _require_filter(filter_doc: Dict[str, Any]) -> None:
    if not filter_doc:
        raise CloudAPIError(400, "A non-empty filter is required for bulk operations.",
                            "EMPTY_FILTER", "Provide a filter that selects the rows to change.")


@router.put("/{table_name}/rows/bulk", response_model=BulkUpdateResponse, dependencies=_auth)
async def bulk_update_rows(project_id: UUID, table_name: str, body: BulkUpdateRequest,
                           db: Session = Depends(database_service.get_db)):
    start = time.perf_counter()
    _require_filter(body.filter)
    matched = await _find(db, project_id, table_name, body.filter)
    _require_confirmation(len(matched), body.confirm_large_operation)
    try:
        result = await table_rows_service.bulk_update(db, project_id, table_name, body.filter, body.update)
    except mongo_filter.FilterError as exc:
        raise _bad_filter(exc)
    return BulkUpdateResponse(
        matched_count=result["matched_count"], modified_count=result["modified_count"],
        filter_used=body.filter,
        update_operators={k: v for k, v in body.update.items() if k.startswith("$")} or {"$set": body.update},
        execution_time_ms=elapsed_ms(start),
    )


@router.delete("/{table_name}/rows/bulk", response_model=BulkDeleteResponse, dependencies=_auth)
async def bulk_delete_rows(project_id: UUID, table_name: str, body: BulkDeleteRequest,
                           db: Session = Depends(database_service.get_db)):
    start = time.perf_counter()
    _require_filter(body.filter)
    matched = await _find(db, project_id, table_name, body.filter)
    _require_confirmation(len(matched), body.confirm_large_operation)
    deleted = await table_rows_service.bulk_delete(db, project_id, table_name, body.filter)
    return BulkDeleteResponse(deleted_count=deleted, filter_used=body.filter,
                              execution_time_ms=elapsed_ms(start))


@router.post("/{table_name}/rows", response_model=ZeroDBRowResponse, dependencies=_auth)
async def create_row(project_id: UUID, table_name: str, body: ZeroDBRowCreate,
                     db: Session = Depends(database_service.get_db)):
    try:
        return await table_rows_service.insert_row(db, project_id, table_name, body.row_data)
    except LookupError as exc:
        raise _not_found(exc)


@router.get("/{table_name}/rows", response_model=PaginatedRowsResponse, dependencies=_auth)
async def list_rows(project_id: UUID, table_name: str,
                    skip: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=1000),
                    exclude_data: bool = False, filter: Optional[str] = None,
                    db: Session = Depends(database_service.get_db)):
    try:
        filter_doc = mongo_filter.parse_filter_param(filter)
    except mongo_filter.FilterError as exc:
        raise _bad_filter(exc)
    rows = await _find(db, project_id, table_name, filter_doc)
    page = _page(rows, skip, limit, {"row_data": 0} if exclude_data else None)
    return PaginatedRowsResponse(total=len(rows), skip=skip, limit=limit,
                                 has_more=skip + len(page) < len(rows), data=page)


# ---------------------------------------------------------------------------
# Rows: single-row routes
# ---------------------------------------------------------------------------

@router.get("/{table_name}/rows/{row_id}", response_model=ZeroDBRowResponse, dependencies=_auth)
async def get_row(project_id: UUID, table_name: str, row_id: str,
                  db: Session = Depends(database_service.get_db)):
    try:
        return await table_rows_service.get_row(db, project_id, table_name, row_id)
    except LookupError as exc:
        raise _not_found(exc)


@router.put("/{table_name}/rows/{row_id}", response_model=ZeroDBRowResponse, dependencies=_auth)
async def update_row(project_id: UUID, table_name: str, row_id: str, body: ZeroDBRowUpdate,
                     db: Session = Depends(database_service.get_db)):
    """Replace a row's row_data (the body's row_data is stored as given)."""
    try:
        return await table_rows_service.replace_row(db, project_id, table_name, row_id, body.row_data)
    except LookupError as exc:
        raise _not_found(exc)


@router.delete("/{table_name}/rows/{row_id}", response_model=DeleteResponse, dependencies=_auth)
async def delete_row(project_id: UUID, table_name: str, row_id: str,
                     db: Session = Depends(database_service.get_db)):
    try:
        await table_rows_service.delete_row(db, project_id, table_name, row_id)
    except LookupError as exc:
        raise _not_found(exc)
    return DeleteResponse(message=f"Row '{row_id}' deleted successfully")


@router.post("/{table_name}/rows/{row_id}/restore", response_model=ZeroDBRowResponse, dependencies=_auth)
async def restore_row(project_id: UUID, table_name: str, row_id: str,
                      db: Session = Depends(database_service.get_db)):
    try:
        return await table_rows_service.restore_row(db, project_id, table_name, row_id)
    except LookupError as exc:
        raise _not_found(exc)


# ---------------------------------------------------------------------------
# Project usage (mounted at /projects/{project_id}, see api/main.py)
# ---------------------------------------------------------------------------

usage_router = APIRouter()


@usage_router.get("/{project_id}/usage", response_model=ProjectUsage, dependencies=_auth)
async def get_project_usage(project_id: UUID, db: Session = Depends(database_service.get_db)):
    """Usage counts in Cloud's ProjectUsage shape. Local has no tier limits."""
    exists = db.execute(
        text("SELECT id FROM projects WHERE id = :pid AND deleted_at IS NULL"), {"pid": str(project_id)}
    ).first()
    if not exists:
        raise CloudAPIError(404, "Not found: project", "PROJECT_NOT_FOUND", "Check the project id.")
    return ProjectUsage(**await table_rows_service.usage(db, project_id))
