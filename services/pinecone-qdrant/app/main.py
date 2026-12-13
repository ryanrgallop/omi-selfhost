from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from .config import VectorConfig
from .errors import ApiError
from .filters import translate_filter, with_namespace
from .lsn import LsnClock
from .qdrant_client import QdrantStore, point_id

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("pinecone_qdrant")


def _record(point: dict[str, Any], *, include_values: bool = True, include_metadata: bool = True) -> dict[str, Any]:
    payload = point.get("payload") or {}
    out: dict[str, Any] = {"id": payload.get("_pid", str(point.get("id")))}
    vec = point.get("vector")
    out["values"] = vec if (include_values and isinstance(vec, list)) else []
    if include_metadata:
        out["metadata"] = payload.get("md") or {}
    return out


def _validate_vector_dim(values: Any, expected: int) -> list[float]:
    if not isinstance(values, list) or len(values) != expected:
        actual = len(values) if isinstance(values, list) else 0
        raise ApiError(400, f"Vector dimension {actual} does not match the dimension of the index {expected}")
    return values


async def _parse_json_object(request: Request) -> dict[str, Any]:
    raw = await request.body()
    if not raw:
        return {}
    try:
        parsed = await request.json()
    except ValueError as exc:
        raise ApiError(400, f"invalid JSON body: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ApiError(400, "request body must be a JSON object")
    return parsed


def create_app(config: VectorConfig | None = None) -> FastAPI:
    cfg = config or VectorConfig.from_env()
    lsn = LsnClock()
    store = QdrantStore(cfg)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        log.info(
            "pinecone-qdrant listening on %s:%d -> %s (index=%s, dim=%d)",
            cfg.host,
            cfg.port,
            cfg.qdrant_url,
            cfg.index_name,
            cfg.embed_dims,
        )
        try:
            yield
        finally:
            await store.aclose()

    app = FastAPI(title="pinecone-qdrant", version="0.1.0", lifespan=lifespan)

    @app.middleware("http")
    async def _log_requests(request: Request, call_next):
        start = time.monotonic()
        response = await call_next(request)
        elapsed_ms = (time.monotonic() - start) * 1000
        log.info("%s %s %d %.0fms", request.method, request.url.path, response.status_code, elapsed_ms)
        return response

    @app.exception_handler(ApiError)
    async def _api_error_handler(_request: Request, exc: ApiError) -> JSONResponse:
        code = 3 if exc.status == 400 else 5
        return JSONResponse(status_code=exc.status, content={"code": code, "message": exc.message})

    @app.exception_handler(Exception)
    async def _unhandled_error_handler(_request: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled error")
        return JSONResponse(status_code=500, content={"code": 13, "message": str(exc)})

    def _public_host(request: Request) -> str:
        if cfg.public_url:
            return cfg.public_url
        host_header = request.headers.get("host")
        if host_header:
            return f"{request.url.scheme}://{host_header}"
        return f"http://127.0.0.1:{cfg.port}"

    async def _index_model(name: str, request: Request) -> dict[str, Any]:
        await store.ensure_collection(name)
        return {
            "name": name,
            "metric": "cosine",
            "host": _public_host(request),
            "dimension": cfg.embed_dims,
            "vector_type": "dense",
            "deletion_protection": "disabled",
            "spec": {"serverless": {"cloud": "aws", "region": "local"}},
            "status": {"ready": True, "state": "Ready"},
            "tags": {},
        }

    @app.get("/health")
    async def health() -> JSONResponse:
        try:
            await store.request("GET", "/readyz")
        except ApiError as exc:
            return JSONResponse(status_code=503, content={"ok": False, "qdrant": cfg.qdrant_url, "error": exc.message})
        return JSONResponse(
            status_code=200,
            content={"ok": True, "qdrant": cfg.qdrant_url, "dimension": cfg.embed_dims, "index": cfg.index_name},
        )

    @app.get("/indexes")
    async def list_indexes(request: Request) -> dict[str, Any]:
        return {"indexes": [await _index_model(cfg.index_name, request)]}

    @app.get("/indexes/{index_name}")
    async def describe_index(index_name: str, request: Request) -> dict[str, Any]:
        return await _index_model(index_name, request)

    @app.post("/vectors/upsert")
    async def upsert_vectors(request: Request) -> JSONResponse:
        body = await _parse_json_object(request)
        ns = body.get("namespace") or ""
        vectors = body.get("vectors") or []
        points = []
        for item in vectors:
            if not isinstance(item, dict) or not item.get("id"):
                raise ApiError(400, "each vector requires an id")
            values = _validate_vector_dim(item.get("values") or [], cfg.embed_dims)
            points.append(
                {
                    "id": point_id(ns, item["id"]),
                    "vector": values,
                    "payload": {"_ns": ns, "_pid": item["id"], "md": item.get("metadata") or {}},
                }
            )
        c = await store.ensure_collection(cfg.index_name)
        if points:
            await store.request("PUT", f"/collections/{c}/points?wait=true", {"points": points})
        return JSONResponse(
            content={"upsertedCount": len(points)},
            headers={"x-pinecone-request-lsn": str(lsn.next())},
        )

    @app.post("/query")
    async def query_vectors(request: Request) -> JSONResponse:
        body = await _parse_json_object(request)
        ns = body.get("namespace") or ""
        top_k = int(body.get("topK") or 10)
        if top_k <= 0:
            raise ApiError(400, "topK must be positive")
        c = await store.ensure_collection(cfg.index_name)

        vector = body.get("vector")
        if not vector and body.get("id"):
            res = await store.request(
                "POST",
                f"/collections/{c}/points",
                {"ids": [point_id(ns, body["id"])], "with_vector": True},
            )
            pts = res.get("result") or []
            vector = pts[0].get("vector") if pts else None
            if vector is None:
                return JSONResponse(
                    content={"matches": [], "namespace": ns, "usage": {"readUnits": 1}},
                    headers={"x-pinecone-max-indexed-lsn": str(lsn.current())},
                )
        if not vector:
            raise ApiError(400, "query needs vector or id")
        vector = _validate_vector_dim(vector, cfg.embed_dims)

        include_values = bool(body.get("includeValues"))
        include_metadata = bool(body.get("includeMetadata"))
        res = await store.request(
            "POST",
            f"/collections/{c}/points/search",
            {
                "vector": vector,
                "limit": top_k,
                "filter": with_namespace(ns, body.get("filter")),
                "with_payload": True,
                "with_vector": include_values,
            },
        )
        matches = []
        for point in res.get("result") or []:
            match = _record(point, include_values=include_values, include_metadata=include_metadata)
            match["score"] = point.get("score", 0.0)
            matches.append(match)
        return JSONResponse(
            content={"matches": matches, "namespace": ns, "usage": {"readUnits": max(1, len(matches) // 10)}},
            headers={"x-pinecone-max-indexed-lsn": str(lsn.current())},
        )

    @app.get("/vectors/fetch")
    async def fetch_vectors(
        namespace: str = "",
        ids: list[str] = Query(default=[]),
    ) -> dict[str, Any]:
        c = await store.ensure_collection(cfg.index_name)
        vectors: dict[str, Any] = {}
        if ids:
            res = await store.request(
                "POST",
                f"/collections/{c}/points",
                {"ids": [point_id(namespace, i) for i in ids], "with_vector": True, "with_payload": True},
            )
            for point in res.get("result") or []:
                rec = _record(point)
                vectors[rec["id"]] = rec
        return {"vectors": vectors, "namespace": namespace, "usage": {"readUnits": 1}}

    @app.post("/vectors/update")
    async def update_vector(request: Request) -> JSONResponse:
        body = await _parse_json_object(request)
        ns = body.get("namespace") or ""
        vid = body.get("id")
        if not vid:
            raise ApiError(400, "update needs id")
        if body.get("values") is not None:
            _validate_vector_dim(body["values"], cfg.embed_dims)

        c = await store.ensure_collection(cfg.index_name)
        pid = point_id(ns, vid)
        exists = (await store.request("POST", f"/collections/{c}/points", {"ids": [pid]})).get("result")
        if exists:
            if body.get("values"):
                await store.request(
                    "PUT",
                    f"/collections/{c}/points/vectors?wait=true",
                    {"points": [{"id": pid, "vector": body["values"]}]},
                )
            if body.get("setMetadata"):
                await store.request(
                    "POST",
                    f"/collections/{c}/points/payload?wait=true",
                    {"payload": body["setMetadata"], "points": [pid], "key": "md"},
                )
        return JSONResponse(content={}, headers={"x-pinecone-request-lsn": str(lsn.next())})

    @app.post("/vectors/delete")
    async def delete_vectors(request: Request) -> JSONResponse:
        body = await _parse_json_object(request)
        ns = body.get("namespace") or ""
        c = await store.ensure_collection(cfg.index_name)
        if body.get("ids"):
            await store.request(
                "POST",
                f"/collections/{c}/points/delete?wait=true",
                {"points": [point_id(ns, i) for i in body["ids"]]},
            )
        elif body.get("deleteAll"):
            await store.request("POST", f"/collections/{c}/points/delete?wait=true", {"filter": with_namespace(ns)})
        elif body.get("filter"):
            await store.request(
                "POST",
                f"/collections/{c}/points/delete?wait=true",
                {"filter": with_namespace(ns, body["filter"])},
            )
        else:
            raise ApiError(400, "delete needs ids, deleteAll or filter")
        return JSONResponse(content={}, headers={"x-pinecone-request-lsn": str(lsn.next())})

    @app.get("/vectors/list")
    async def list_vectors(
        namespace: str = "",
        prefix: str = "",
        limit: int = Query(default=100, ge=1, le=10000),
        paginationToken: str = "",
    ) -> dict[str, Any]:
        c = await store.ensure_collection(cfg.index_name)
        all_ids = await store.scroll_ids(c, with_namespace(namespace))
        filtered = sorted(i for i in all_ids if i.startswith(prefix) and (not paginationToken or i > paginationToken))
        page = filtered[:limit]
        out: dict[str, Any] = {"vectors": [{"id": i} for i in page], "namespace": namespace, "usage": {"readUnits": 1}}
        if len(filtered) > limit:
            out["pagination"] = {"next": page[-1]}
        return out

    @app.api_route("/describe_index_stats", methods=["GET", "POST"])
    async def describe_index_stats(request: Request) -> dict[str, Any]:
        body = await _parse_json_object(request) if request.method == "POST" else {}
        c = await store.ensure_collection(cfg.index_name)
        facet = await store.request(
            "POST",
            f"/collections/{c}/facet",
            {"key": "_ns", "limit": 10000, "exact": True},
        )
        namespaces: dict[str, dict[str, int]] = {}
        total = 0
        for hit in (facet.get("result") or {}).get("hits") or []:
            count = hit.get("count") or 0
            if not count:
                continue
            namespaces[hit["value"]] = {"vectorCount": count}
            total += count
        if body.get("filter"):
            cnt = await store.request(
                "POST",
                f"/collections/{c}/points/count",
                {"filter": translate_filter(body["filter"]), "exact": True},
            )
            total = (cnt.get("result") or {}).get("count", 0)
        return {
            "namespaces": namespaces,
            "dimension": cfg.embed_dims,
            "indexFullness": 0.0,
            "totalVectorCount": total,
            "metric": "cosine",
            "vectorType": "dense",
        }

    return app


app = create_app()


def main() -> None:
    cfg = VectorConfig.from_env()
    uvicorn.run(
        "app.main:app",
        host=cfg.host,
        port=cfg.port,
        log_level="info",
    )


if __name__ == "__main__":
    main()
