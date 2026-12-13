# pinecone-qdrant

FastAPI REST adapter serving Pinecone's control-plane and data-plane API (`2025-04`) backed by Qdrant.

## Endpoints

- `GET /health` — verifies Qdrant `/readyz` and reports configured `QDRANT_URL`, `EMBED_DIMS`, and `PINECONE_INDEX_NAME`.
- `GET /indexes`, `GET /indexes/{index_name}` — Pinecone control-plane index metadata (`describe_index`), lazily creating the Qdrant collection and payload indexes (`_ns`, `_pid`, `md.uid`).
- `POST /vectors/upsert` — upserts dense vectors + metadata scoped by `namespace`, returning `x-pinecone-request-lsn`.
- `POST /query` — cosine similarity search by `vector` or `id` with Pinecone metadata filters (`$eq`, `$ne`, `$gt`, `$gte`, `$lt`, `$lte`, `$in`, `$nin`, `$exists`, `$and`, `$or`), returning `x-pinecone-max-indexed-lsn`.
- `GET /vectors/fetch` — fetches vectors and metadata by `ids` within `namespace`.
- `POST /vectors/update` — updates `values` and/or merges `setMetadata` for a point, returning `x-pinecone-request-lsn`.
- `POST /vectors/delete` — deletes points by `ids`, `filter`, or `deleteAll` within `namespace`, returning `x-pinecone-request-lsn`.
- `GET /vectors/list` — cursor-paginated ID listing with optional `prefix` filter.
- `GET /describe_index_stats`, `POST /describe_index_stats` — per-namespace vector counts and optional filtered count.

## Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `PINECONE_HOST` | `0.0.0.0` | Bind address |
| `PINECONE_PORT` | `8090` | Listen port (`OMI_VECTOR_PORT` fallback) |
| `QDRANT_URL` | `http://qdrant:6333` | Upstream Qdrant HTTP base URL |
| `EMBED_DIMS` | `768` | Vector dimension (`OMI_VECTOR_DIMENSION` fallback) |
| `PINECONE_INDEX_NAME` | `omi-local` | Qdrant collection / index name (`OMI_VECTOR_INDEX` fallback) |
| `PINECONE_PUBLIC_URL` | `""` | Explicit data-plane URL returned by `/indexes` (defaults to request `Host`) |
| `QDRANT_TIMEOUT_SECONDS` | `60` | Upstream Qdrant HTTP timeout in seconds |
| `QDRANT_SCROLL_PAGE` | `1000` | Scroll page size for `/vectors/list` |

## Verification

```bash
COMPOSE_PROJECT_NAME=omi-ci-oss-4 bash services/pinecone-qdrant/tests/run.sh
```
