import hashlib
import os
import sys
from datetime import datetime, timezone

from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter


def make_incompressible(length: int) -> str:
    chunks = []
    idx = 0
    while sum(len(c) for c in chunks) < length:
        chunks.append(hashlib.sha256(f"kor-probe-{idx}".encode()).hexdigest())
        idx += 1
    return "".join(chunks)[:length]


def run_pre_restart(db: firestore.Client) -> None:
    u1_convs = db.collection("users").document("u1").collection("conversations")
    u2_convs = db.collection("users").document("u2").collection("conversations")

    # 1. CRUD + list_documents + delete
    temp_ref = u1_convs.document("temp-crud")
    temp_ref.set({"title": "initial", "v3_pending": True})
    snap = temp_ref.get()
    assert snap.exists and snap.to_dict()["title"] == "initial", f"unexpected get: {snap.to_dict()}"
    temp_ref.update({"title": "updated"})
    assert temp_ref.get().to_dict()["title"] == "updated"

    # Parent-only missing document check via list_documents
    listed = {d.id for d in u1_convs.list_documents()}
    assert "temp-crud" in listed, f"list_documents missing temp-crud: {listed}"
    temp_ref.delete()
    assert not temp_ref.get().exists, "deleted document still exists"

    # 2. Seed two users to verify COLLECTION-scope parent isolation and composite-index cursor pagination
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for i, doc_id in enumerate(["c1", "c2", "c3"]):
        u1_convs.document(doc_id).set(
            {
                "v3_pending": False,
                "started_at": base.replace(minute=i + 1),
                "created_at": base.replace(minute=i + 1),
                "discarded": False,
                "status": "completed",
                "apps_results": ["summary-app"],
                "seq": i + 1,
            }
        )
    u2_convs.document("other-user-doc").set(
        {
            "v3_pending": False,
            "started_at": base.replace(minute=10),
            "created_at": base.replace(minute=10),
            "discarded": False,
            "status": "completed",
            "apps_results": ["summary-app"],
            "seq": 99,
        }
    )

    # Composite index 1: (v3_pending ASC, started_at ASC, __name__ ASC) with start_after cursor pagination
    page1 = list(
        u1_convs.where(filter=FieldFilter("v3_pending", "==", False))
        .order_by("started_at")
        .limit(2)
        .stream()
    )
    assert [d.id for d in page1] == ["c1", "c2"], f"unexpected page1: {[d.id for d in page1]}"

    page2 = list(
        u1_convs.where(filter=FieldFilter("v3_pending", "==", False))
        .order_by("started_at")
        .start_after(page1[-1])
        .limit(2)
        .stream()
    )
    assert [d.id for d in page2] == ["c3"], f"unexpected page2 (parent leak or cursor bug): {[d.id for d in page2]}"

    # Composite index 2: (apps_results CONTAINS, discarded ASC, status ASC, created_at DESC, __name__ DESC)
    app_hits = list(
        u1_convs.where(filter=FieldFilter("apps_results", "array_contains", "summary-app"))
        .where(filter=FieldFilter("discarded", "==", False))
        .where(filter=FieldFilter("status", "==", "completed"))
        .order_by("created_at", direction=firestore.Query.DESCENDING)
        .stream()
    )
    assert [d.id for d in app_hits] == ["c3", "c2", "c1"], f"unexpected app_hits: {[d.id for d in app_hits]}"

    # 3. Long (>2,704 B postgres btree row limit) incompressible string in indexed array_contains field
    long_payload = make_incompressible(3200)
    u1_convs.document("c-long").set(
        {
            "v3_pending": True,
            "started_at": base.replace(minute=20),
            "created_at": base.replace(minute=20),
            "discarded": False,
            "status": "completed",
            "apps_results": [long_payload],
            "seq": 4,
        }
    )
    assert u1_convs.document("c-long").get().to_dict()["apps_results"][0] == long_payload

    # 4. In-transaction query + sum() aggregation
    @firestore.transactional
    def txn_sum(transaction: firestore.Transaction) -> int:
        q = u1_convs.where(filter=FieldFilter("v3_pending", "==", False))
        docs = list(q.stream(transaction=transaction))
        assert len(docs) == 3, f"expected 3 docs in txn query, got {len(docs)}"
        agg = q.sum("seq").get(transaction=transaction)
        return int(agg[0][0].value)

    total = txn_sum(db.transaction())
    assert total == 6, f"expected txn sum == 6, got {total}"

    # 5. Marker document for restart persistence check
    db.collection("users").document("persist").collection("conversations").document("marker").set(
        {"v3_pending": False, "started_at": base, "note": "survives-restart"}
    )
    print("PRE_RESTART_PROBE_OK total_sum=6 page1=[c1,c2] page2=[c3] long_bytes=3200")


def run_post_restart(db: firestore.Client) -> None:
    marker = (
        db.collection("users")
        .document("persist")
        .collection("conversations")
        .document("marker")
        .get()
    )
    assert marker.exists and marker.to_dict()["note"] == "survives-restart", (
        f"missing marker after restart: {marker.to_dict() if marker.exists else None}"
    )

    u1_convs = db.collection("users").document("u1").collection("conversations")
    hits = list(
        u1_convs.where(filter=FieldFilter("v3_pending", "==", False))
        .order_by("started_at")
        .stream()
    )
    assert [d.id for d in hits] == ["c1", "c2", "c3"], f"post-restart query mismatch: {[d.id for d in hits]}"
    print("POST_RESTART_PROBE_OK marker=present indexed_docs=[c1,c2,c3]")


def main() -> int:
    phase = sys.argv[1] if len(sys.argv) > 1 else "pre"
    os.environ.setdefault("FIRESTORE_EMULATOR_HOST", "kor:6565")
    project = os.environ.get("GOOGLE_CLOUD_PROJECT", "omi-selfhost-test")
    db = firestore.Client(project=project)
    if phase == "pre":
        run_pre_restart(db)
    elif phase == "post":
        run_post_restart(db)
    else:
        raise ValueError(f"unknown phase: {phase}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
