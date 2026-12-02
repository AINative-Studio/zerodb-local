"""
ZeroDB Cloud API parity for the table/row routes (Refs #180).

Starts a real lite-mode server in a subprocess (same pattern and reasons as
tests/test_lite_mode_crud.py) and drives the Cloud-shaped routes under
/api/v1 over HTTP, the way a Cloud client pointed at ZeroDB Local would.

Also checks the served OpenAPI document against
tests/fixtures/cloud_openapi_table_paths.json (extracted from Cloud's
published spec), so a table route Cloud adds later shows up here as a
failing test instead of as a 404 in somebody's app.
"""
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import pytest

PORT = 18748  # distinct from the other lite-server fixtures (18742-18747)
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "cloud_openapi_table_paths.json"


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    data_dir = tmp_path_factory.mktemp("zerodb_cloud_compat")
    api_dir = os.path.join(os.path.dirname(__file__), "..", "api")
    env = dict(os.environ)
    env["ZERODB_BACKEND"] = "lite"
    env["TESTING"] = "true"
    env["ZERODB_DATA_DIR"] = str(data_dir)
    env.pop("DATABASE_URL", None)
    env.pop("ZERODB_LOCAL_API_KEY", None)

    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1",
         "--port", str(PORT), "--log-level", "error"],
        cwd=os.path.abspath(api_dir), env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{PORT}"
    try:
        for _ in range(100):
            if proc.poll() is not None:
                pytest.fail(f"Lite server exited early with code {proc.returncode}")
            try:
                if httpx.get(f"{base}/health", timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            time.sleep(0.2)
        else:
            pytest.fail("Lite server did not start in time")
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


@pytest.fixture()
def project(server):
    resp = httpx.post(f"{server}/api/v1/projects", json={"name": f"parity-{time.time_ns()}"}, timeout=10)
    assert resp.status_code in (200, 201), resp.text
    return resp.json()["id"]


@pytest.fixture()
def tables(server, project):
    """Base URL for the Cloud-shaped table routes, with one table `people`."""
    base = f"{server}/api/v1/projects/{project}/database/tables"
    resp = httpx.post(base, json={"table_name": "people", "schema": {"fields": {"name": "text"}}}, timeout=10)
    assert resp.status_code == 200, resp.text
    return base


ROW_FIELDS = {"row_id", "row_data", "project_id", "table_id", "table_name", "created_at", "updated_at"}


def insert(tables, data):
    resp = httpx.post(f"{tables}/people/rows", json={"row_data": data}, timeout=10)
    assert resp.status_code == 200, resp.text
    return resp.json()


class TestOpenAPIParity:
    def test_every_cloud_table_route_is_served(self, server):
        """GIVEN Cloud's table/row/usage routes WHEN Local's OpenAPI is read
        THEN every Cloud path+method exists under /api/v1."""
        cloud = json.loads(FIXTURE.read_text())["paths"]
        local = httpx.get(f"{server}/openapi.json", timeout=10).json()["paths"]

        def norm(path):
            return re.sub(r"\{[^}]+\}", "{}", path)

        served = {}
        for path, ops in local.items():
            served.setdefault(norm(path), set()).update(m.upper() for m in ops)

        missing = [
            f"{method} {path}"
            for path, methods in cloud.items()
            for method in methods
            if method not in served.get(norm(path), set())
        ]
        assert not missing, "Cloud routes ZeroDB Local does not serve:\n" + "\n".join(missing)


class TestRows:
    def test_insert_get_put_delete_restore(self, tables):
        row = insert(tables, {"name": "Ada", "active": True})
        assert ROW_FIELDS <= set(row)
        assert row["row_data"] == {"name": "Ada", "active": True}
        assert row["table_name"] == "people"
        row_url = f"{tables}/people/rows/{row['row_id']}"

        got = httpx.get(row_url, timeout=10)
        assert got.status_code == 200 and got.json()["row_data"]["name"] == "Ada"

        # PUT replaces row_data wholesale (Cloud's ZeroDBRowUpdate)
        put = httpx.put(row_url, json={"row_data": {"name": "Ada L."}}, timeout=10)
        assert put.status_code == 200
        assert put.json()["row_data"] == {"name": "Ada L."}
        assert httpx.get(row_url, timeout=10).json()["row_data"] == {"name": "Ada L."}

        deleted = httpx.delete(row_url, timeout=10)
        assert deleted.status_code == 200 and "message" in deleted.json()
        gone = httpx.get(row_url, timeout=10)
        assert gone.status_code == 404
        assert gone.json()["error_code"] == "ROW_NOT_FOUND"

        restored = httpx.post(f"{row_url}/restore", timeout=10)
        assert restored.status_code == 200
        assert httpx.get(row_url, timeout=10).status_code == 200

    def test_missing_rows_and_tables_answer_404(self, tables):
        for row_id in (str(uuid.uuid4()), "not-a-uuid"):
            assert httpx.get(f"{tables}/people/rows/{row_id}", timeout=10).status_code == 404
            assert httpx.put(f"{tables}/people/rows/{row_id}", json={"row_data": {}}, timeout=10).status_code == 404
            assert httpx.delete(f"{tables}/people/rows/{row_id}", timeout=10).status_code == 404
        resp = httpx.post(f"{tables}/nope/rows", json={"row_data": {"a": 1}}, timeout=10)
        assert resp.status_code == 404
        assert resp.json()["error_code"] == "TABLE_NOT_FOUND"
        assert "not found" in resp.json()["detail"].lower()

    def test_batch_insert(self, tables):
        resp = httpx.post(f"{tables}/people/rows/batch",
                          json={"rows": [{"row_data": {"name": "a"}}, {"row_data": {"name": "b"}}]}, timeout=10)
        assert resp.status_code == 200
        body = resp.json()
        assert body["success_count"] == 2 and body["error_count"] == 0
        assert [r["row_data"]["name"] for r in body["created"]] == ["a", "b"]

    def test_list_rows_with_filter_and_pagination(self, tables):
        for i in range(5):
            insert(tables, {"name": f"p{i}", "n": i})
        resp = httpx.get(f"{tables}/people/rows", params={"limit": 2, "filter": json.dumps({"n": {"$gte": 1}})},
                         timeout=10)
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 4 and body["limit"] == 2 and body["has_more"] is True
        assert len(body["data"]) == 2

        meta = httpx.get(f"{tables}/people/rows", params={"exclude_data": "true"}, timeout=10).json()
        assert all(r["row_data"] == {} for r in meta["data"])

        bad = httpx.get(f"{tables}/people/rows", params={"filter": "{not json"}, timeout=10)
        assert bad.status_code == 400


class TestQueryAndCount:
    def test_query_response_shape_and_operators(self, tables):
        insert(tables, {"name": "a", "status": "active", "isAdmin": True, "n": 1})
        insert(tables, {"name": "b", "status": "pending", "isAdmin": False, "n": 2})
        insert(tables, {"name": "c", "status": "active", "isAdmin": False, "n": 3})

        resp = httpx.post(f"{tables}/people/query", json={
            "filter": {"status": {"$in": ["active", "pending"]}, "n": {"$gte": 2}},
            "sort": {"n": -1}, "limit": 2000,
        }, timeout=10)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert {"total", "skip", "limit", "has_more", "filter_summary", "execution_time_ms", "data"} <= set(body)
        assert [r["row_data"]["name"] for r in body["data"]] == ["c", "b"]
        assert ROW_FIELDS <= set(body["data"][0])

        # Booleans sent as strings still match (Cloud clients do this)
        as_string = httpx.post(f"{tables}/people/query", json={"filter": {"isAdmin": "true"}}, timeout=10).json()
        assert [r["row_data"]["name"] for r in as_string["data"]] == ["a"]

        # `offset` is accepted as an alias of `skip`
        paged = httpx.post(f"{tables}/people/query", json={"sort": {"n": 1}, "offset": 1, "limit": 1}, timeout=10)
        assert [r["row_data"]["name"] for r in paged.json()["data"]] == ["b"]

        bad = httpx.post(f"{tables}/people/query", json={"filter": {"n": {"$near": 1}}}, timeout=10)
        assert bad.status_code == 400

    def test_query_missing_table_is_404(self, tables):
        resp = httpx.post(f"{tables}/nope/query", json={"filter": {}}, timeout=10)
        assert resp.status_code == 404

    def test_count(self, tables):
        insert(tables, {"n": 1})
        insert(tables, {"n": 5})
        assert httpx.get(f"{tables}/people/count", timeout=10).json() == {"count": 2, "table": "people"}
        body = httpx.post(f"{tables}/people/count", json={"filter": {"n": {"$gt": 2}}}, timeout=10).json()
        assert body["count"] == 1 and body["table"] == "people" and "filter_summary" in body


class TestBulk:
    def test_bulk_update_and_delete(self, tables):
        insert(tables, {"name": "a", "status": "pending", "logins": 1})
        insert(tables, {"name": "b", "status": "pending", "logins": 4})
        insert(tables, {"name": "c", "status": "active", "logins": 0})

        upd = httpx.put(f"{tables}/people/rows/bulk", json={
            "filter": {"status": "pending"},
            "update": {"$set": {"status": "active"}, "$inc": {"logins": 1}, "$push": {"log": "activated"}},
        }, timeout=10)
        assert upd.status_code == 200, upd.text
        assert upd.json()["matched_count"] == 2 and upd.json()["modified_count"] == 2

        rows = httpx.post(f"{tables}/people/query", json={"sort": {"name": 1}}, timeout=10).json()["data"]
        assert [(r["row_data"]["status"], r["row_data"]["logins"]) for r in rows] == [
            ("active", 2), ("active", 5), ("active", 0)]
        assert rows[0]["row_data"]["log"] == ["activated"]

        dele = httpx.request("DELETE", f"{tables}/people/rows/bulk",
                             json={"filter": {"logins": {"$gte": 2}}}, timeout=10)
        assert dele.status_code == 200 and dele.json()["deleted_count"] == 2
        assert httpx.get(f"{tables}/people/count", timeout=10).json()["count"] == 1

    def test_bulk_requires_filter(self, tables):
        resp = httpx.put(f"{tables}/people/rows/bulk", json={"filter": {}, "update": {"$set": {"a": 1}}}, timeout=10)
        assert resp.status_code == 400


class TestTablesAndUsage:
    def test_table_routes_use_cloud_shapes_under_api_v1(self, server, project, tables):
        dup = httpx.post(tables, json={"table_name": "people"}, timeout=10)
        assert dup.status_code == 409 and "already exists" in dup.json()["detail"]

        listing = httpx.get(tables, timeout=10).json()
        assert {"total", "skip", "limit", "has_more", "data"} <= set(listing)
        table = listing["data"][0]
        assert table["table_name"] == "people" and "table_id" in table

        by_id = httpx.get(f"{tables}/{table['table_id']}", timeout=10)
        assert by_id.status_code == 200 and by_id.json()["table_name"] == "people"

        deleted = httpx.delete(f"{tables}/people", timeout=10)
        assert deleted.status_code == 200 and "message" in deleted.json()

    def test_v1_keeps_original_local_shapes(self, server, project, tables):
        """The dashboard uses /v1; its shapes must not change."""
        v1 = f"{server}/v1/projects/{project}/database/tables"
        listing = httpx.get(v1, timeout=10)
        assert isinstance(listing.json(), list) and listing.json()[0]["name"] == "people"
        ins = httpx.post(f"{v1}/people/insert", json={"rows": [{"name": "z"}]}, timeout=10)
        assert ins.status_code == 200 and ins.json()["inserted_count"] == 1
        query = httpx.post(f"{v1}/people/query", json={"filter": {"name": "z"}}, timeout=10).json()
        assert isinstance(query, list) and query[0]["data"] == {"name": "z"}
        # ...and gains the single-row routes it lacked
        got = httpx.get(f"{v1}/people/rows/{query[0]['id']}", timeout=10)
        assert got.status_code == 200 and got.json()["row_data"] == {"name": "z"}

    def test_usage(self, server, project, tables):
        insert(tables, {"a": 1})
        resp = httpx.get(f"{server}/api/v1/projects/{project}/usage", timeout=10)
        assert resp.status_code == 200
        body = resp.json()
        assert body["tables"] == 1
        assert {"vectors", "tables", "events", "memory", "storage", "tier_limits"} <= set(body)
        missing = httpx.get(f"{server}/api/v1/projects/{uuid.uuid4()}/usage", timeout=10)
        assert missing.status_code == 404
