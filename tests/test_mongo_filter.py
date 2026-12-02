"""
Unit tests for api/services/mongo_filter.py (Refs #180).

The Cloud-compatible row routes evaluate MongoDB-style filters, sorts,
projections and update operators in Python. These tests pin the semantics
Cloud clients rely on, including the type-tolerant equality the OpenCap
backend depends on (it sends booleans as "true"/"false").
"""
import os
import sys

import pytest

_API_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "api"))
if _API_DIR not in sys.path:
    sys.path.insert(0, _API_DIR)

from services import mongo_filter  # noqa: E402
from services.mongo_filter import FilterError, apply_update, row_matches, sort_rows  # noqa: E402


def row(data, row_id="11111111-1111-1111-1111-111111111111", created_at="2026-01-01T00:00:00Z"):
    return {"row_id": row_id, "row_data": data, "created_at": created_at, "updated_at": created_at}


class TestEquality:
    def test_bare_equality(self):
        assert row_matches(row({"status": "active"}), {"status": "active"})
        assert not row_matches(row({"status": "active"}), {"status": "pending"})

    def test_boolean_matches_its_string_form(self):
        assert row_matches(row({"isActive": True}), {"isActive": "true"})
        assert row_matches(row({"isActive": False}), {"isActive": "false"})
        assert not row_matches(row({"isActive": False}), {"isActive": "true"})

    def test_number_matches_its_string_form(self):
        assert row_matches(row({"n": 5}), {"n": "5"})
        assert row_matches(row({"n": 5.0}), {"n": 5})

    def test_equality_is_exact_not_substring(self):
        assert not row_matches(row({"companyId": "COMP-12"}), {"companyId": "COMP-1"})

    def test_dotted_path_and_literal_dotted_key(self):
        assert row_matches(row({"metadata": {"companyId": "c1"}}), {"metadata.companyId": "c1"})
        assert row_matches(row({"deliveryStats.sent": 3}), {"deliveryStats.sent": 3})

    def test_row_id_matches_row_column(self):
        r = row({"name": "a"})
        assert row_matches(r, {"row_id": r["row_id"]})
        assert not row_matches(r, {"row_id": "22222222-2222-2222-2222-222222222222"})

    def test_null_matches_missing_field(self):
        assert row_matches(row({}), {"deletedAt": None})

    def test_array_field_matches_element(self):
        assert row_matches(row({"tags": ["a", "b"]}), {"tags": "b"})


class TestOperators:
    @pytest.mark.parametrize("flt,expected", [
        ({"n": {"$gt": 4}}, True),
        ({"n": {"$gte": 5}}, True),
        ({"n": {"$lt": 5}}, False),
        ({"n": {"$lte": 5}}, True),
        ({"n": {"$ne": 5}}, False),
        ({"n": {"$eq": 5}}, True),
        ({"n": {"$in": [1, 5]}}, True),
        ({"n": {"$nin": [1, 5]}}, False),
        ({"n": {"$gte": 1, "$lt": 10}}, True),
    ])
    def test_comparison_operators(self, flt, expected):
        assert row_matches(row({"n": 5}), flt) is expected

    def test_iso_timestamp_range(self):
        r = row({"createdAt": "2026-03-01T10:00:00.000Z"})
        assert row_matches(r, {"createdAt": {"$gte": "2026-01-01T00:00:00.000Z"}})
        assert not row_matches(r, {"createdAt": {"$lt": "2026-01-01T00:00:00.000Z"}})

    def test_range_never_matches_missing_value(self):
        assert not row_matches(row({}), {"createdAt": {"$lt": "2030-01-01"}})

    def test_string_operators(self):
        r = row({"email": "Ada@Example.com", "tags": ["premium"]})
        assert row_matches(r, {"email": {"$regex": "@example\\.com$", "$options": "i"}})
        assert row_matches(r, {"email": {"$icontains": "example"}})
        assert row_matches(r, {"email": {"$ieq": "ada@example.com"}})
        assert row_matches(r, {"tags": {"$contains": "premium"}})
        assert row_matches(r, {"email": {"$exists": True}, "phone": {"$exists": False}})

    def test_logical_operators(self):
        r = row({"status": "active", "n": 1})
        assert row_matches(r, {"$or": [{"status": "x"}, {"n": 1}]})
        assert not row_matches(r, {"$and": [{"status": "active"}, {"n": 2}]})
        assert row_matches(r, {"$nor": [{"status": "deleted"}]})

    def test_elem_match(self):
        r = row({"arts": [{"art": "Judo", "rank": 2}, {"art": "BJJ", "rank": 1}]})
        assert row_matches(r, {"arts": {"$elemMatch": {"art": {"$icontains": "judo"}, "rank": {"$gte": 2}}}})
        assert not row_matches(r, {"arts": {"$elemMatch": {"art": "BJJ", "rank": 2}}})

    def test_unknown_operator_is_rejected(self):
        with pytest.raises(FilterError):
            row_matches(row({"n": 1}), {"n": {"$near": 1}})
        with pytest.raises(FilterError):
            row_matches(row({"n": 1}), {"$where": "1"})


class TestSortAndProjection:
    def test_sort_multi_key(self):
        rows = [row({"a": 1, "b": 2}, "r1"), row({"a": 1, "b": 1}, "r2"), row({"a": 0, "b": 9}, "r3")]
        assert [r["row_id"] for r in sort_rows(rows, {"a": 1, "b": -1})] == ["r3", "r1", "r2"]

    def test_projection(self):
        r = row({"a": 1, "b": 2})
        assert mongo_filter.apply_projection(r, {"row_data": 0})["row_data"] == {}
        assert mongo_filter.apply_projection(r, {"a": 1})["row_data"] == {"a": 1}
        assert mongo_filter.apply_projection(r, {"a": 0})["row_data"] == {"b": 2}


class TestUpdate:
    def test_operators(self):
        out = apply_update(
            {"n": 1, "tags": ["a"], "gone": True},
            {"$set": {"s": "x"}, "$inc": {"n": 2}, "$push": {"tags": "b"},
             "$unset": {"gone": ""}, "plain": 7},
        )
        assert out == {"n": 3, "tags": ["a", "b"], "s": "x", "plain": 7}

    def test_add_to_set_and_pull(self):
        out = apply_update({"t": ["a", "b"]}, {"$addToSet": {"t": {"$each": ["b", "c"]}}})
        assert out["t"] == ["a", "b", "c"]
        assert apply_update(out, {"$pull": {"t": "b"}})["t"] == ["a", "c"]

    def test_rejects_unknown_operator_and_bad_inc(self):
        with pytest.raises(FilterError):
            apply_update({}, {"$rename": {"a": "b"}})
        with pytest.raises(FilterError):
            apply_update({"n": "x"}, {"$inc": {"n": 1}})
