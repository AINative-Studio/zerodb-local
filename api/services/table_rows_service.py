"""
Table Rows Service (ZeroDB Cloud-compatible row API)

Refs #180: single-row and Mongo-style bulk operations backing the
Cloud-shaped routes in api/routers/tables_cloud.py. Rows are returned in
Cloud's ZeroDBRowResponse shape:

    {row_id, row_data, project_id, table_id, table_name, created_at, updated_at}

Filtering, sorting and update operators are evaluated in Python by
services.mongo_filter (see its docstring for why), over the table's live rows
read with plain SQL that works in both lite (SQLite) and full (Postgres) mode.
Writes go through the same table_rows columns tables_service uses, and log
change_log rows in lite mode exactly as tables_service does (Refs #63).
"""
import json
import time
from typing import Any, Dict, List, Optional
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session

from lite.config import is_lite_mode
from lite.sql_compat import (
    jsonb_cast_sql,
    log_cdc_change,
    now_iso,
    now_sql,
    parse_json_column,
    to_isoformat,
)
from services import mongo_filter
from services.tables_service import tables_service


class TableNotFound(LookupError):
    pass


class RowNotFound(LookupError):
    pass


def _valid_uuid(value: str) -> bool:
    try:
        UUID(str(value))
        return True
    except (ValueError, TypeError, AttributeError):
        return False


class TableRowsService:

    async def require_table(self, db: Session, project_id: UUID, table_name: str) -> Dict[str, Any]:
        table = await tables_service.get_table(db, project_id, table_name)
        if not table:
            raise TableNotFound(f"Table '{table_name}' not found")
        return table

    @staticmethod
    def _to_response(row, table: Dict[str, Any], project_id: UUID) -> Dict[str, Any]:
        data = parse_json_column(row.data)
        return {
            "row_id": str(row.id),
            "row_data": data if isinstance(data, dict) else {},
            "project_id": str(project_id),
            "table_id": str(table["id"]),
            "table_name": table["name"],
            "created_at": to_isoformat(row.created_at),
            "updated_at": to_isoformat(row.updated_at),
        }

    async def all_rows(self, db: Session, project_id: UUID, table: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Every live row of a table, newest first (matches tables_service.query_rows)."""
        results = db.execute(
            text("""
                SELECT id, data, created_at, updated_at
                FROM table_rows
                WHERE table_id = :table_id
                AND project_id = :project_id
                AND deleted_at IS NULL
                ORDER BY created_at DESC, id
            """),
            {"table_id": table["id"], "project_id": str(project_id)},
        ).fetchall()
        return [self._to_response(r, table, project_id) for r in results]

    async def find(
        self,
        db: Session,
        project_id: UUID,
        table_name: str,
        filter_doc: Optional[Dict[str, Any]] = None,
        sort: Optional[Dict[str, int]] = None,
    ) -> List[Dict[str, Any]]:
        mongo_filter.validate_filter(filter_doc)
        table = await self.require_table(db, project_id, table_name)
        rows = await self.all_rows(db, project_id, table)
        matched = list(mongo_filter.iter_filtered(rows, filter_doc))
        return mongo_filter.sort_rows(matched, sort)

    async def _fetch_row(self, db: Session, project_id: UUID, table: Dict[str, Any], row_id: str,
                         deleted: bool = False):
        if not _valid_uuid(row_id):
            return None
        state = "IS NOT NULL" if deleted else "IS NULL"
        return db.execute(
            text(f"""
                SELECT id, data, created_at, updated_at
                FROM table_rows
                WHERE id = :id
                AND table_id = :table_id
                AND project_id = :project_id
                AND deleted_at {state}
            """),
            {"id": str(row_id), "table_id": table["id"], "project_id": str(project_id)},
        ).first()

    async def get_row(self, db: Session, project_id: UUID, table_name: str, row_id: str) -> Dict[str, Any]:
        table = await self.require_table(db, project_id, table_name)
        row = await self._fetch_row(db, project_id, table, row_id)
        if not row:
            raise RowNotFound(f"Row '{row_id}' not found in table '{table_name}'")
        return self._to_response(row, table, project_id)

    async def insert_row(self, db: Session, project_id: UUID, table_name: str,
                         row_data: Dict[str, Any]) -> Dict[str, Any]:
        await self.require_table(db, project_id, table_name)
        result = await tables_service.insert_rows(db, project_id, table_name, [row_data])
        return await self.get_row(db, project_id, table_name, result["inserted_ids"][0])

    async def replace_row(self, db: Session, project_id: UUID, table_name: str, row_id: str,
                          row_data: Dict[str, Any]) -> Dict[str, Any]:
        """PUT semantics: row_data replaces the stored row_data wholesale."""
        table = await self.require_table(db, project_id, table_name)
        if not await self._fetch_row(db, project_id, table, row_id):
            raise RowNotFound(f"Row '{row_id}' not found in table '{table_name}'")
        self._write_data(db, project_id, row_id, row_data)
        db.commit()
        return await self.get_row(db, project_id, table_name, row_id)

    def _write_data(self, db: Session, project_id: UUID, row_id: str, row_data: Dict[str, Any]) -> None:
        lite = is_lite_mode()
        params = {"id": str(row_id), "data": json.dumps(row_data)}
        if lite:
            params["now"] = now_iso()
        db.execute(
            text(f"""
                UPDATE table_rows
                SET data = {jsonb_cast_sql(':data', lite)}, updated_at = {now_sql(lite)}
                WHERE id = :id
            """),
            params,
        )
        if lite:
            log_cdc_change(db, project_id, "table_row", row_id, "UPDATE", row_data)

    def _set_deleted(self, db: Session, project_id: UUID, row_id: str, row_data: Any,
                     deleted: bool) -> None:
        lite = is_lite_mode()
        params: Dict[str, Any] = {"id": str(row_id)}
        if deleted:
            value = now_sql(lite)
            if lite:
                params["now"] = now_iso()
        else:
            value = "NULL"
        db.execute(text(f"UPDATE table_rows SET deleted_at = {value} WHERE id = :id"), params)
        if lite:
            # Soft delete/restore is an UPDATE in both modes; full mode's
            # trigger logs it as 'UPDATE', so lite mode does the same.
            log_cdc_change(db, project_id, "table_row", row_id, "UPDATE", parse_json_column(row_data))

    async def delete_row(self, db: Session, project_id: UUID, table_name: str, row_id: str) -> None:
        table = await self.require_table(db, project_id, table_name)
        row = await self._fetch_row(db, project_id, table, row_id)
        if not row:
            raise RowNotFound(f"Row '{row_id}' not found in table '{table_name}'")
        self._set_deleted(db, project_id, row_id, row.data, deleted=True)
        db.commit()

    async def restore_row(self, db: Session, project_id: UUID, table_name: str, row_id: str) -> Dict[str, Any]:
        table = await self.require_table(db, project_id, table_name)
        row = await self._fetch_row(db, project_id, table, row_id, deleted=True)
        if not row:
            raise RowNotFound(f"No soft-deleted row '{row_id}' in table '{table_name}'")
        self._set_deleted(db, project_id, row_id, row.data, deleted=False)
        db.commit()
        return await self.get_row(db, project_id, table_name, row_id)

    async def bulk_update(self, db: Session, project_id: UUID, table_name: str,
                          filter_doc: Dict[str, Any], update: Dict[str, Any]) -> Dict[str, int]:
        rows = await self.find(db, project_id, table_name, filter_doc)
        modified = 0
        # Compute every new row first so a bad operator leaves nothing half-written.
        planned = []
        for row in rows:
            new_data = mongo_filter.apply_update(row["row_data"], update)
            if new_data != row["row_data"]:
                planned.append((row["row_id"], new_data))
        for row_id, new_data in planned:
            self._write_data(db, project_id, row_id, new_data)
            modified += 1
        db.commit()
        return {"matched_count": len(rows), "modified_count": modified}

    async def bulk_delete(self, db: Session, project_id: UUID, table_name: str,
                          filter_doc: Dict[str, Any]) -> int:
        rows = await self.find(db, project_id, table_name, filter_doc)
        for row in rows:
            self._set_deleted(db, project_id, row["row_id"], row["row_data"], deleted=True)
        db.commit()
        return len(rows)

    async def usage(self, db: Session, project_id: UUID) -> Dict[str, Any]:
        stats = db.execute(
            text("""
                SELECT
                    (SELECT COUNT(*) FROM vectors WHERE project_id = :pid) AS vectors,
                    (SELECT COUNT(*) FROM memory WHERE project_id = :pid) AS memory,
                    (SELECT COUNT(*) FROM tables WHERE project_id = :pid AND deleted_at IS NULL) AS tables,
                    (SELECT COUNT(*) FROM events WHERE project_id = :pid) AS events,
                    (SELECT COALESCE(SUM(file_size), 0) FROM files
                        WHERE project_id = :pid AND deleted_at IS NULL) AS storage
            """),
            {"pid": str(project_id)},
        ).first()
        return {
            "vectors": int(stats.vectors or 0),
            "tables": int(stats.tables or 0),
            "events": int(stats.events or 0),
            "memory": int(stats.memory or 0),
            "storage": int(stats.storage or 0),
            "objectStorage": float(stats.storage or 0),
            # Local has no tier limits; report none rather than invent numbers.
            "tier_limits": {},
        }


def elapsed_ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 3)


table_rows_service = TableRowsService()
