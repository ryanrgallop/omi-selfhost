from __future__ import annotations

import math
import os
import uuid

import httpx
import pytest
from pinecone import Pinecone

VECTOR_URL = os.environ["VECTOR_URL"].rstrip("/")
QDRANT_URL = os.environ["QDRANT_URL"].rstrip("/")
EMBED_DIMS = int(os.environ.get("EXPECTED_EMBED_DIMS", "8"))
INDEX_NAME = os.environ.get("EXPECTED_INDEX_NAME", "omi-test")


def _unit_vec(primary_idx: int, secondary_idx: int | None = None, secondary_weight: float = 0.25) -> list[float]:
    vec = [0.0] * EMBED_DIMS
    vec[primary_idx % EMBED_DIMS] = 1.0
    if secondary_idx is not None:
        vec[secondary_idx % EMBED_DIMS] += secondary_weight
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec]


def _ns(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


@pytest.fixture(scope="module")
def http() -> httpx.Client:
    with httpx.Client(base_url=VECTOR_URL, timeout=30.0) as client:
        yield client


def test_health_and_control_plane(http: httpx.Client) -> None:
    resp = http.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["qdrant"] == QDRANT_URL
    assert body["dimension"] == EMBED_DIMS
    assert body["index"] == INDEX_NAME

    desc = http.get(f"/indexes/{INDEX_NAME}")
    assert desc.status_code == 200
    model = desc.json()
    assert model["name"] == INDEX_NAME
    assert model["dimension"] == EMBED_DIMS
    assert model["metric"] == "cosine"
    assert model["status"]["ready"] is True
    assert model["host"] == VECTOR_URL

    listed = http.get("/indexes")
    assert listed.status_code == 200
    assert any(item["name"] == INDEX_NAME for item in listed.json()["indexes"])


def test_stats_on_empty_namespace_or_collection(http: httpx.Client) -> None:
    http.get(f"/indexes/{INDEX_NAME}").raise_for_status()
    stats = http.post("/describe_index_stats", json={})
    assert stats.status_code == 200
    data = stats.json()
    assert data["dimension"] == EMBED_DIMS
    assert data["metric"] == "cosine"
    assert isinstance(data["namespaces"], dict)


def test_upsert_query_and_namespace_isolation(http: httpx.Client) -> None:
    ns_a = _ns("ns-a")
    ns_b = _ns("ns-b")

    up_a = http.post(
        "/vectors/upsert",
        json={
            "namespace": ns_a,
            "vectors": [
                {
                    "id": "shared-id",
                    "values": _unit_vec(0),
                    "metadata": {"uid": "u1", "category": "work", "score": 3.0, "active": True},
                },
                {
                    "id": "vec-2",
                    "values": _unit_vec(1),
                    "metadata": {"uid": "u1", "category": "home", "score": 7, "active": False},
                },
            ],
        },
    )
    assert up_a.status_code == 200
    assert up_a.json()["upsertedCount"] == 2
    lsn_a = int(up_a.headers["x-pinecone-request-lsn"])

    up_b = http.post(
        "/vectors/upsert",
        json={
            "namespace": ns_b,
            "vectors": [
                {
                    "id": "shared-id",
                    "values": _unit_vec(2),
                    "metadata": {"uid": "u2", "category": "travel"},
                }
            ],
        },
    )
    assert up_b.status_code == 200
    lsn_b = int(up_b.headers["x-pinecone-request-lsn"])
    assert lsn_b > lsn_a

    # Query by vector in ns_a should return shared-id first with metadata, never ns_b's point.
    q = http.post(
        "/query",
        json={
            "namespace": ns_a,
            "vector": _unit_vec(0, 1, 0.1),
            "topK": 5,
            "includeMetadata": True,
            "includeValues": True,
        },
    )
    assert q.status_code == 200
    assert int(q.headers["x-pinecone-max-indexed-lsn"]) >= lsn_b
    matches = q.json()["matches"]
    assert [m["id"] for m in matches] == ["shared-id", "vec-2"]
    assert matches[0]["metadata"]["uid"] == "u1"
    assert len(matches[0]["values"]) == EMBED_DIMS
    assert matches[0]["score"] > matches[1]["score"]

    # Query by id in ns_a and missing id.
    q_by_id = http.post(
        "/query",
        json={"namespace": ns_a, "id": "shared-id", "topK": 2, "includeMetadata": True},
    )
    assert q_by_id.status_code == 200
    assert q_by_id.json()["matches"][0]["id"] == "shared-id"
    assert q_by_id.json()["matches"][0]["values"] == []

    q_missing = http.post("/query", json={"namespace": ns_a, "id": "does-not-exist", "topK": 2})
    assert q_missing.status_code == 200
    assert q_missing.json()["matches"] == []

    # Fetch confirms same id in ns_a and ns_b stay distinct.
    fetched_a = http.get("/vectors/fetch", params=[("namespace", ns_a), ("ids", "shared-id")])
    fetched_b = http.get("/vectors/fetch", params=[("namespace", ns_b), ("ids", "shared-id")])
    assert fetched_a.status_code == 200 and fetched_b.status_code == 200
    assert fetched_a.json()["vectors"]["shared-id"]["metadata"]["uid"] == "u1"
    assert fetched_b.json()["vectors"]["shared-id"]["metadata"]["uid"] == "u2"


def test_dimension_validation(http: httpx.Client) -> None:
    ns = _ns("dim")
    bad_up = http.post(
        "/vectors/upsert",
        json={"namespace": ns, "vectors": [{"id": "bad", "values": [1.0, 2.0]}]},
    )
    assert bad_up.status_code == 400
    assert bad_up.json()["code"] == 3

    bad_q = http.post("/query", json={"namespace": ns, "vector": [1.0, 2.0], "topK": 1})
    assert bad_q.status_code == 400
    assert bad_q.json()["code"] == 3


def test_filters_all_operators(http: httpx.Client) -> None:
    ns = _ns("flt")
    vectors = [
        {
            "id": "v1",
            "values": _unit_vec(0),
            "metadata": {"uid": "u1", "kind": "note", "rank": 3.0, "archived": False, "tag": "alpha"},
        },
        {
            "id": "v2",
            "values": _unit_vec(0, 1, 0.1),
            "metadata": {"uid": "u1", "kind": "task", "rank": 10, "archived": True, "tag": "beta"},
        },
        {
            "id": "v3",
            "values": _unit_vec(0, 2, 0.1),
            "metadata": {"uid": "u2", "kind": "note", "rank": 20, "archived": False},
        },
    ]
    http.post("/vectors/upsert", json={"namespace": ns, "vectors": vectors}).raise_for_status()

    def query_ids(flt: dict) -> set[str]:
        res = http.post(
            "/query",
            json={"namespace": ns, "vector": _unit_vec(0), "topK": 10, "filter": flt},
        )
        assert res.status_code == 200, res.text
        return {m["id"] for m in res.json()["matches"]}

    # Implicit $eq and numeric int/float $eq
    assert query_ids({"uid": "u1"}) == {"v1", "v2"}
    assert query_ids({"rank": {"$eq": 3}}) == {"v1"}
    assert query_ids({"archived": {"$eq": True}}) == {"v2"}

    # $ne
    assert query_ids({"uid": {"$ne": "u1"}}) == {"v3"}

    # Range operators
    assert query_ids({"rank": {"$gt": 3, "$lte": 10}}) == {"v2"}
    assert query_ids({"rank": {"$gte": 10, "$lt": 20}}) == {"v2"}

    # $in and $nin (including empty $in)
    assert query_ids({"kind": {"$in": ["task"]}}) == {"v2"}
    assert query_ids({"rank": {"$in": [3, 20]}}) == {"v1", "v3"}
    assert query_ids({"kind": {"$in": []}}) == set()
    assert query_ids({"kind": {"$nin": ["task"]}}) == {"v1", "v3"}

    # $exists
    assert query_ids({"tag": {"$exists": True}}) == {"v1", "v2"}
    assert query_ids({"tag": {"$exists": False}}) == {"v3"}

    # $and and $or
    assert query_ids({"$and": [{"uid": "u1"}, {"rank": {"$gte": 5}}]}) == {"v2"}
    assert query_ids({"$or": [{"rank": 3}, {"uid": "u2"}]}) == {"v1", "v3"}
    assert query_ids({"$or": []}) == set()


def test_update_list_pagination_stats_and_delete(http: httpx.Client) -> None:
    ns = _ns("ops")
    ns_keep = _ns("keep")

    http.post(
        "/vectors/upsert",
        json={
            "namespace": ns,
            "vectors": [
                {"id": "doc-01", "values": _unit_vec(0), "metadata": {"uid": "u1", "status": "draft"}},
                {"id": "doc-02", "values": _unit_vec(1), "metadata": {"uid": "u1", "status": "draft"}},
                {"id": "doc-03", "values": _unit_vec(2), "metadata": {"uid": "u1", "status": "published"}},
                {"id": "other-01", "values": _unit_vec(3), "metadata": {"uid": "u2", "status": "draft"}},
            ],
        },
    ).raise_for_status()
    http.post(
        "/vectors/upsert",
        json={"namespace": ns_keep, "vectors": [{"id": "keep-1", "values": _unit_vec(0), "metadata": {"uid": "u9"}}]},
    ).raise_for_status()

    # Update merges metadata and replaces vector.
    upd = http.post(
        "/vectors/update",
        json={"namespace": ns, "id": "doc-01", "values": _unit_vec(4), "setMetadata": {"status": "published", "v": 2}},
    )
    assert upd.status_code == 200
    assert "x-pinecone-request-lsn" in upd.headers

    fetched = http.get("/vectors/fetch", params=[("namespace", ns), ("ids", "doc-01")]).json()
    rec = fetched["vectors"]["doc-01"]
    assert rec["metadata"] == {"uid": "u1", "status": "published", "v": 2}
    assert pytest.approx(rec["values"][4 % EMBED_DIMS], abs=1e-4) == 1.0

    # List with prefix + pagination.
    page1 = http.get("/vectors/list", params={"namespace": ns, "prefix": "doc-", "limit": 2}).json()
    assert [v["id"] for v in page1["vectors"]] == ["doc-01", "doc-02"]
    token = page1["pagination"]["next"]

    page2 = http.get(
        "/vectors/list",
        params={"namespace": ns, "prefix": "doc-", "limit": 2, "paginationToken": token},
    ).json()
    assert [v["id"] for v in page2["vectors"]] == ["doc-03"]
    assert "pagination" not in page2

    # Describe index stats (overall and filtered).
    stats = http.post("/describe_index_stats", json={}).json()
    assert stats["namespaces"][ns]["vectorCount"] == 4
    assert stats["namespaces"][ns_keep]["vectorCount"] == 1

    filtered_stats = http.post("/describe_index_stats", json={"filter": {"uid": "u1"}}).json()
    assert filtered_stats["totalVectorCount"] >= 3

    # Delete by ids.
    d1 = http.post("/vectors/delete", json={"namespace": ns, "ids": ["doc-02"]})
    assert d1.status_code == 200
    assert "x-pinecone-request-lsn" in d1.headers
    remaining = [v["id"] for v in http.get("/vectors/list", params={"namespace": ns}).json()["vectors"]]
    assert remaining == ["doc-01", "doc-03", "other-01"]

    # Delete by filter.
    d2 = http.post("/vectors/delete", json={"namespace": ns, "filter": {"status": "published"}})
    assert d2.status_code == 200
    remaining = [v["id"] for v in http.get("/vectors/list", params={"namespace": ns}).json()["vectors"]]
    assert remaining == ["other-01"]

    # DeleteAll clears ns without affecting ns_keep.
    d3 = http.post("/vectors/delete", json={"namespace": ns, "deleteAll": True})
    assert d3.status_code == 200
    assert http.get("/vectors/list", params={"namespace": ns}).json()["vectors"] == []
    stats_after = http.post("/describe_index_stats", json={}).json()
    assert ns not in stats_after["namespaces"]
    assert stats_after["namespaces"][ns_keep]["vectorCount"] == 1


def test_pinecone_sdk_round_trip() -> None:
    ns = _ns("sdk")
    pc = Pinecone(api_key="local", host=VECTOR_URL)
    info = pc.describe_index(INDEX_NAME)
    assert info["dimension"] == EMBED_DIMS
    assert info["status"]["ready"] is True

    idx = pc.Index(INDEX_NAME)
    body, status, headers = idx.upsert(
        vectors=[
            {"id": "sdk-1", "values": _unit_vec(0), "metadata": {"uid": "sdk-user", "topic": "vectors"}},
            {"id": "sdk-2", "values": _unit_vec(1), "metadata": {"uid": "sdk-user", "topic": "audio"}},
        ],
        namespace=ns,
        _return_http_data_only=False,
    )
    assert 200 <= status < 300
    assert body["upserted_count"] == 2
    assert int({k.lower(): v for k, v in headers.items()}["x-pinecone-request-lsn"]) > 0

    qres = idx.query(
        namespace=ns,
        vector=_unit_vec(0),
        top_k=5,
        filter={"uid": "sdk-user", "topic": {"$in": ["vectors"]}},
        include_metadata=True,
    )
    assert len(qres["matches"]) == 1
    assert qres["matches"][0]["id"] == "sdk-1"

    fres = idx.fetch(ids=["sdk-1", "sdk-2"], namespace=ns)
    assert set(fres.vectors.keys()) == {"sdk-1", "sdk-2"}

    idx.update(id="sdk-1", set_metadata={"reviewed": True}, namespace=ns)
    fres2 = idx.fetch(ids=["sdk-1"], namespace=ns)
    assert fres2.vectors["sdk-1"].metadata["reviewed"] is True
    assert fres2.vectors["sdk-1"].metadata["topic"] == "vectors"

    listed_ids = list(idx.list(namespace=ns, prefix="sdk-"))
    assert listed_ids == [["sdk-1", "sdk-2"]]

    idx.delete(ids=["sdk-1"], namespace=ns)
    assert idx.describe_index_stats()["namespaces"][ns]["vector_count"] == 1

    idx.delete(delete_all=True, namespace=ns)
    assert ns not in idx.describe_index_stats()["namespaces"]
