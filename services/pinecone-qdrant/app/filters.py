from __future__ import annotations

from typing import Any

from .errors import ApiError

_NEVER_SENTINEL = "\x00__never__"


def _scalar_match(key: str, value: Any) -> dict[str, Any]:
    if isinstance(value, (bool, str)):
        return {"key": key, "match": {"value": value}}
    if isinstance(value, (int, float)):
        # Pinecone treats numbers uniformly; range matches both stored int and float payloads.
        return {"key": key, "range": {"gte": value, "lte": value}}
    raise ApiError(400, f"unsupported $eq value for {key}: {value!r}")


def _field_conditions(field: str, spec: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    key = f"md.{field}"
    if not isinstance(spec, dict):
        spec = {"$eq": spec}
    if not spec:
        raise ApiError(400, f"empty filter operator object for {field}")

    must: list[dict[str, Any]] = []
    must_not: list[dict[str, Any]] = []

    for op, value in spec.items():
        if op == "$eq":
            must.append(_scalar_match(key, value))
        elif op == "$ne":
            must_not.append(_scalar_match(key, value))
        elif op in ("$gt", "$gte", "$lt", "$lte"):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ApiError(400, f"{op} needs a number for {field}")
            must.append({"key": key, "range": {op[1:]: value}})
        elif op in ("$in", "$nin"):
            if not isinstance(value, list):
                raise ApiError(400, f"{op} needs a list for {field}")
            strs = [v for v in value if isinstance(v, str)]
            others = [v for v in value if not isinstance(v, str)]
            alts: list[dict[str, Any]] = []
            if strs:
                alts.append({"key": key, "match": {"any": strs}})
            alts.extend(_scalar_match(key, v) for v in others)
            if op == "$in":
                if not alts:
                    must.append({"key": key, "match": {"any": [_NEVER_SENTINEL]}})
                elif len(alts) == 1:
                    must.append(alts[0])
                else:
                    must.append({"should": alts})
            else:
                must_not.extend(alts)
        elif op == "$exists":
            if not isinstance(value, bool):
                raise ApiError(400, f"$exists needs a boolean for {field}")
            cond = {"is_empty": {"key": key}}
            (must_not if value else must).append(cond)
        else:
            raise ApiError(400, f"unsupported filter operator {op}")

    return must, must_not


def translate_filter(flt: Any) -> dict[str, Any]:
    """Translate a Pinecone metadata filter dict into a Qdrant filter (without namespace)."""
    if not flt:
        return {}
    if not isinstance(flt, dict):
        raise ApiError(400, "filter must be an object")

    must: list[dict[str, Any]] = []
    must_not: list[dict[str, Any]] = []

    for key, value in flt.items():
        if key in ("$and", "$or"):
            if not isinstance(value, list):
                raise ApiError(400, f"{key} must be a list")
            if key == "$and":
                must.extend({"must": [], **translate_filter(part)} for part in value)
            elif not value:
                must.append({"key": "_ns", "match": {"any": [_NEVER_SENTINEL]}})
            else:
                must.append({"should": [{"must": [], **translate_filter(part)} for part in value]})
        elif key.startswith("$"):
            raise ApiError(400, f"unsupported top-level operator {key}")
        else:
            m, mn = _field_conditions(key, value)
            must.extend(m)
            must_not.extend(mn)

    out: dict[str, Any] = {}
    if must:
        out["must"] = must
    if must_not:
        out["must_not"] = must_not
    return out


def with_namespace(namespace: str, flt: Any = None) -> dict[str, Any]:
    """Attach the mandatory namespace constraint to a translated Qdrant filter."""
    q = translate_filter(flt)
    q.setdefault("must", []).insert(0, {"key": "_ns", "match": {"value": namespace}})
    return q
