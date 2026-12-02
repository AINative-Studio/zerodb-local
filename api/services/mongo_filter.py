"""
MongoDB-style filter, sort, projection and update evaluation for table rows.

Refs #180: ZeroDB Cloud's row endpoints (POST .../query, GET .../rows?filter=,
POST .../count, PUT/DELETE .../rows/bulk) accept MongoDB-style filters
($eq, $ne, $gt, $gte, $lt, $lte, $in, $nin, $contains, $icontains, $regex,
$ieq, $elemMatch, $exists, plus $and/$or/$nor) and update operators
($set, $inc, $push, $pull, $unset, $addToSet). ZeroDB Local's SQL layer only
has a flat-equality filter (lite.sql_compat.equality_filter_clause), and
translating the full operator set into both SQLite json_extract() and
Postgres jsonb SQL would mean two dialect-specific query builders.

Instead these helpers evaluate the filter in Python over a table's live rows.
That keeps one implementation for both lite and full mode, and is fast enough
for a local single-user database. Everything here is pure (no I/O) so it can
be unit tested directly.

Comparison semantics:
- A filter key is resolved against row_data, as a literal key first and then
  as a dotted path ("metadata.companyId"). A key that is not in row_data but
  names a row column (row_id, created_at, updated_at) matches that column.
- Equality is type-tolerant: booleans compare equal to "true"/"false" and
  numbers to their string form. Cloud clients routinely send booleans as
  strings (the OpenCap backend's _normalizeFilterForZeroDB does exactly this).
- Range operators compare numbers numerically (numeric strings are coerced
  when the other side is a number) and everything else as strings, which
  orders ISO-8601 timestamps correctly. A missing or incomparable value never
  matches a range operator.
"""
import json
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

_MISSING = object()

# Columns a filter/sort key may address when row_data has no such key.
_ROW_COLUMNS = ("row_id", "created_at", "updated_at", "table_id", "project_id")

SUPPORTED_FILTER_OPERATORS = {
    "$eq", "$ne", "$gt", "$gte", "$lt", "$lte", "$in", "$nin",
    "$contains", "$icontains", "$regex", "$options", "$ieq", "$elemMatch",
    "$exists", "$not", "$size",
}
SUPPORTED_UPDATE_OPERATORS = {"$set", "$inc", "$push", "$pull", "$unset", "$addToSet"}


class FilterError(ValueError):
    """Raised for a malformed filter or an unsupported operator."""


# ---------------------------------------------------------------------------
# Value resolution and comparison
# ---------------------------------------------------------------------------

def resolve_path(data: Any, key: str) -> Any:
    """Resolve `key` in `data`: literal key first, then a dotted path.
    Returns _MISSING when nothing resolves."""
    if not isinstance(data, dict):
        return _MISSING
    if key in data:
        return data[key]
    if "." not in key:
        return _MISSING
    current: Any = data
    for segment in key.split("."):
        if isinstance(current, dict) and segment in current:
            current = current[segment]
        elif isinstance(current, list) and segment.isdigit() and int(segment) < len(current):
            current = current[int(segment)]
        else:
            return _MISSING
    return current


def _row_value(row: Dict[str, Any], key: str) -> Any:
    """Value of `key` for a row dict shaped like a ZeroDBRowResponse."""
    value = resolve_path(row.get("row_data") or {}, key)
    if value is _MISSING and key in _ROW_COLUMNS:
        return row.get(key, _MISSING)
    if value is _MISSING and key == "id":
        return row.get("row_id", _MISSING)
    return value


def _canonical(value: Any) -> Any:
    """Canonical form for type-tolerant equality."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        return str(value)
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True)
    return str(value)


def values_equal(actual: Any, expected: Any) -> bool:
    if actual is _MISSING:
        return expected is None
    if actual == expected and type(actual) is type(expected):
        return True
    return _canonical(actual) == _canonical(expected)


def _to_number(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _compare(actual: Any, bound: Any) -> Optional[int]:
    """-1/0/1 comparison, or None when the pair is not comparable."""
    if actual is _MISSING or actual is None or bound is None:
        return None
    if isinstance(actual, (int, float)) and not isinstance(actual, bool) or \
            isinstance(bound, (int, float)) and not isinstance(bound, bool):
        a, b = _to_number(actual), _to_number(bound)
        if a is None or b is None:
            return None
        return (a > b) - (a < b)
    if isinstance(actual, (dict, list)) or isinstance(bound, (dict, list)):
        return None
    a, b = str(actual), str(bound)
    return (a > b) - (a < b)


def _contains(actual: Any, needle: Any, case_insensitive: bool = False) -> bool:
    if isinstance(actual, list):
        if case_insensitive:
            return any(
                isinstance(item, str) and isinstance(needle, str) and needle.lower() in item.lower()
                or values_equal(item, needle)
                for item in actual
            )
        return any(values_equal(item, needle) for item in actual)
    if isinstance(actual, str) and needle is not None:
        if case_insensitive:
            return str(needle).lower() in actual.lower()
        return str(needle) in actual
    return False


# ---------------------------------------------------------------------------
# Filter evaluation
# ---------------------------------------------------------------------------

def _match_operators(actual: Any, ops: Dict[str, Any]) -> bool:
    for op, operand in ops.items():
        if op not in SUPPORTED_FILTER_OPERATORS:
            raise FilterError(
                f"Unsupported filter operator '{op}'. Supported: "
                f"{', '.join(sorted(SUPPORTED_FILTER_OPERATORS))}"
            )
        if op == "$options":
            continue
        if op == "$eq":
            ok = _match_value(actual, operand)
        elif op == "$ne":
            ok = not _match_value(actual, operand)
        elif op in ("$gt", "$gte", "$lt", "$lte"):
            cmp = _compare(actual, operand)
            ok = cmp is not None and {
                "$gt": cmp > 0, "$gte": cmp >= 0, "$lt": cmp < 0, "$lte": cmp <= 0,
            }[op]
        elif op == "$in":
            if not isinstance(operand, list):
                raise FilterError("$in requires an array")
            ok = any(_match_value(actual, candidate) for candidate in operand)
        elif op == "$nin":
            if not isinstance(operand, list):
                raise FilterError("$nin requires an array")
            ok = not any(_match_value(actual, candidate) for candidate in operand)
        elif op == "$contains":
            ok = _contains(actual, operand)
        elif op == "$icontains":
            ok = _contains(actual, operand, case_insensitive=True)
        elif op == "$ieq":
            ok = isinstance(actual, str) and isinstance(operand, str) and actual.lower() == operand.lower()
        elif op == "$regex":
            flags = re.IGNORECASE if "i" in str(ops.get("$options", "")) else 0
            try:
                pattern = re.compile(str(operand), flags)
            except re.error as exc:
                raise FilterError(f"Invalid $regex: {exc}") from exc
            ok = isinstance(actual, str) and pattern.search(actual) is not None
        elif op == "$exists":
            ok = (actual is not _MISSING) == bool(operand)
        elif op == "$size":
            ok = isinstance(actual, list) and len(actual) == operand
        elif op == "$not":
            ok = not (_match_operators(actual, operand) if isinstance(operand, dict) else _match_value(actual, operand))
        elif op == "$elemMatch":
            if not isinstance(operand, dict):
                raise FilterError("$elemMatch requires an object")
            ok = isinstance(actual, list) and any(_element_matches(item, operand) for item in actual)
        else:  # pragma: no cover - guarded by SUPPORTED_FILTER_OPERATORS
            ok = False
        if not ok:
            return False
    return True


def _element_matches(element: Any, condition: Dict[str, Any]) -> bool:
    """$elemMatch: operators apply to the element itself; field keys to its fields."""
    if all(k.startswith("$") for k in condition):
        return _match_operators(element if element is not None else _MISSING, condition)
    if not isinstance(element, dict):
        return False
    return _match_document(lambda key: resolve_path(element, key), condition)


def _is_operator_dict(value: Any) -> bool:
    return isinstance(value, dict) and len(value) > 0 and all(k.startswith("$") for k in value)


def _match_value(actual: Any, expected: Any) -> bool:
    """Bare `field: value` semantics; an array field matches if any element does."""
    if _is_operator_dict(expected):
        return _match_operators(actual, expected)
    if values_equal(actual, expected):
        return True
    if isinstance(actual, list) and not isinstance(expected, list):
        return any(values_equal(item, expected) for item in actual)
    return False


def _match_document(getter, filter_doc: Dict[str, Any]) -> bool:
    for key, expected in filter_doc.items():
        if key == "$and":
            if not all(_match_document(getter, sub) for sub in _as_clause_list(key, expected)):
                return False
        elif key == "$or":
            if not any(_match_document(getter, sub) for sub in _as_clause_list(key, expected)):
                return False
        elif key == "$nor":
            if any(_match_document(getter, sub) for sub in _as_clause_list(key, expected)):
                return False
        elif key.startswith("$"):
            raise FilterError(f"Unsupported top-level filter operator '{key}'")
        else:
            if not _match_value(getter(key), expected):
                return False
    return True


def _as_clause_list(op: str, value: Any) -> List[Dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
        raise FilterError(f"{op} requires an array of filter objects")
    return value


def row_matches(row: Dict[str, Any], filter_doc: Optional[Dict[str, Any]]) -> bool:
    """True if a ZeroDBRowResponse-shaped row satisfies the Mongo-style filter."""
    if not filter_doc:
        return True
    if not isinstance(filter_doc, dict):
        raise FilterError("filter must be a JSON object")
    return _match_document(lambda key: _row_value(row, key), filter_doc)


def validate_filter(filter_doc: Optional[Dict[str, Any]]) -> None:
    """Raise FilterError for a malformed filter, independent of any row."""
    row_matches({"row_data": {}}, filter_doc)


# ---------------------------------------------------------------------------
# Sort and projection
# ---------------------------------------------------------------------------

def _sort_key(value: Any) -> Tuple[int, Any]:
    if value is _MISSING or value is None:
        return (0, 0)
    if isinstance(value, bool):
        return (1, int(value))
    if isinstance(value, (int, float)):
        return (1, float(value))
    if isinstance(value, str):
        return (2, value)
    return (3, json.dumps(value, sort_keys=True, default=str))


def sort_rows(rows: List[Dict[str, Any]], sort: Optional[Dict[str, int]]) -> List[Dict[str, Any]]:
    """Stable multi-key sort; applies the least significant key first."""
    if not sort:
        return rows
    out = list(rows)
    for key, direction in reversed(list(sort.items())):
        out.sort(key=lambda r: _sort_key(_row_value(r, key)), reverse=int(direction) < 0)
    return out


def apply_projection(row: Dict[str, Any], projection: Optional[Dict[str, int]]) -> Dict[str, Any]:
    """{"row_data": 0} drops row_data; {field: 1} keeps only those row_data
    fields; {field: 0} drops them."""
    if not projection:
        return row
    out = dict(row)
    if "row_data" in projection and not projection["row_data"]:
        out["row_data"] = {}
        return out
    fields = {k: v for k, v in projection.items() if k != "row_data"}
    if not fields:
        return out
    data = row.get("row_data") or {}
    includes = [k for k, v in fields.items() if v]
    if includes:
        out["row_data"] = {k: data[k] for k in includes if k in data}
    else:
        out["row_data"] = {k: v for k, v in data.items() if k not in fields}
    return out


# ---------------------------------------------------------------------------
# Update operators
# ---------------------------------------------------------------------------

def apply_update(current: Dict[str, Any], update: Dict[str, Any]) -> Dict[str, Any]:
    """Apply a Mongo-style update. Bare keys are treated like $set."""
    if not isinstance(update, dict) or not update:
        raise FilterError("update must be a non-empty JSON object")
    result = dict(current or {})
    for op in update:
        if op.startswith("$") and op not in SUPPORTED_UPDATE_OPERATORS:
            raise FilterError(
                f"Unsupported update operator '{op}'. Supported: "
                f"{', '.join(sorted(SUPPORTED_UPDATE_OPERATORS))}"
            )
    for key, value in update.items():
        if not key.startswith("$"):
            result[key] = value
    for key, value in (update.get("$set") or {}).items():
        result[key] = value
    for key in (update.get("$unset") or {}):
        result.pop(key, None)
    for key, delta in (update.get("$inc") or {}).items():
        base = result.get(key, 0)
        if base is None:
            base = 0
        if _to_number(base) is None or _to_number(delta) is None or isinstance(base, str):
            raise FilterError(f"$inc on non-numeric field '{key}'")
        result[key] = base + delta
    for op in ("$push", "$addToSet"):
        for key, value in (update.get(op) or {}).items():
            existing = result.get(key)
            if existing is None:
                existing = []
            if not isinstance(existing, list):
                raise FilterError(f"{op} on non-array field '{key}'")
            additions = value["$each"] if isinstance(value, dict) and isinstance(value.get("$each"), list) else [value]
            merged = list(existing)
            for item in additions:
                if op == "$addToSet" and any(values_equal(e, item) for e in merged):
                    continue
                merged.append(item)
            result[key] = merged
    for key, value in (update.get("$pull") or {}).items():
        existing = result.get(key)
        if isinstance(existing, list):
            result[key] = [item for item in existing if not _match_value(item, value)]
    return result


def parse_filter_param(raw: Optional[str]) -> Optional[Dict[str, Any]]:
    """Parse the GET .../rows?filter=<json> query parameter."""
    if raw is None or raw == "":
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise FilterError(f"filter must be a JSON object: {exc}") from exc
    if not isinstance(parsed, dict):
        raise FilterError("filter must be a JSON object")
    return parsed


def summarize_filter(filter_doc: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The `filter_summary` block Cloud returns alongside query results."""
    filter_doc = filter_doc or {}
    operators: set = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k.startswith("$"):
                    operators.add(k)
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(filter_doc)
    fields = [k for k in filter_doc if not k.startswith("$")]
    return {"fields": fields, "operators": sorted(operators), "filter_count": len(filter_doc)}


def iter_filtered(rows: Iterable[Dict[str, Any]], filter_doc: Optional[Dict[str, Any]]):
    for row in rows:
        if row_matches(row, filter_doc):
            yield row
