"""Small HTTP client for the isolated Qdrant 1.21.0 test service.

The client deliberately uses raw HTTP through ``httpx`` with
``trust_env=False`` so system proxies are bypassed and the benchmark has no
hidden dependency on a particular qdrant-client version.  It never exposes a
collection-delete operation and refuses any collection name without the
``kemo_bench_`` prefix.
"""

from __future__ import annotations

import re
import time
from typing import Any

import httpx

from . import BENCH_COLLECTION_PREFIX


_COLLECTION_RE = re.compile(r"^kemo_bench_[a-z0-9_]{1,50}$")


def validate_collection_name(name: str) -> str:
    if not _COLLECTION_RE.match(name):
        raise ValueError(
            f"unsafe Qdrant collection name {name!r}; expected {BENCH_COLLECTION_PREFIX}<stage>_<run>"
        )
    return name


class QdrantBenchClient:
    def __init__(self, base_url: str, collection: str, *, timeout: float = 120.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.collection = validate_collection_name(collection)
        self.timeout = float(timeout)
        self._client = httpx.Client(
            base_url=self.base_url,
            trust_env=False,
            timeout=self.timeout,
            headers={"Accept": "application/json"},
        )
        self.stats: dict[str, int] = {
            "collection_creates": 0,
            "collection_deletes": 0,
            "payload_index_requests": 0,
            "upsert_requests": 0,
            "points_upserted": 0,
            "delete_requests": 0,
            "points_deleted": 0,
            "search_requests": 0,
        }

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "QdrantBenchClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        response = self._client.request(method, path, **kwargs)
        return response

    def _json(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        response = self._request(method, path, **kwargs)
        if response.status_code >= 400:
            raise RuntimeError(
                f"Qdrant {method} {path} -> HTTP {response.status_code}: {response.text[:500]}"
            )
        payload = response.json()
        if isinstance(payload, dict) and payload.get("status") not in (None, "ok"):
            raise RuntimeError(f"Qdrant {method} {path} returned status={payload.get('status')}")
        return payload

    def health(self) -> dict[str, Any]:
        return self._json("GET", "/")

    def collection_info(self) -> dict[str, Any] | None:
        response = self._request("GET", f"/collections/{self.collection}")
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise RuntimeError(
                f"Qdrant collection info failed: HTTP {response.status_code}: {response.text[:500]}"
            )
        return response.json()["result"]

    def create_collection(
        self, dim: int, *, memory_mode: str = "cached"
    ) -> dict[str, Any]:
        existing = self.collection_info()
        if existing is not None:
            vectors = existing.get("config", {}).get("params", {}).get("vectors")
            if isinstance(vectors, dict) and "size" in vectors:
                if int(vectors["size"]) != int(dim):
                    raise RuntimeError(
                        f"existing collection {self.collection} has dim {vectors['size']} != {dim}"
                    )
                if vectors.get("distance") != "Dot":
                    raise RuntimeError(
                        f"existing collection {self.collection} distance {vectors.get('distance')} != Dot"
                    )
            return {"created": False, "info": existing}
        body: dict[str, Any] = {
            "vectors": {"size": int(dim), "distance": "Dot", "memory": memory_mode},
            "hnsw_config": {"m": 0, "payload_m": 0},
            # Keep segments in plain (full-scan) mode for exact inner-product
            # search.  Qdrant's indexing optimizer only builds HNSW once vector
            # data exceeds indexing_threshold (KB); a very high threshold keeps
            # the benchmark on the Flat exact baseline.
            "optimizers_config": {"indexing_threshold": 1_000_000_000},
            "on_disk_payload": True,
        }
        payload = self._json(
            "PUT", f"/collections/{self.collection}", json=body
        )
        self.stats["collection_creates"] += 1
        return {"created": True, "result": payload.get("result")}

    def create_payload_index(
        self, field_name: str, field_schema: str = "keyword"
    ) -> dict[str, Any]:
        self.stats["payload_index_requests"] += 1
        response = self._request(
            "PUT",
            f"/collections/{self.collection}/index",
            params={"wait": "true"},
            json={"field_name": field_name, "field_schema": field_schema},
        )
        if response.status_code == 409:
            return {"created": False, "status": "already_exists"}
        if response.status_code >= 400:
            raise RuntimeError(
                f"Qdrant create payload index failed: HTTP {response.status_code}: {response.text[:500]}"
            )
        return {"created": True, "result": response.json().get("result")}

    def upsert_points(self, points: list[dict[str, Any]]) -> dict[str, Any]:
        if not points:
            return {"upserted": 0}
        self.stats["upsert_requests"] += 1
        self.stats["points_upserted"] += len(points)
        payload = self._json(
            "PUT",
            f"/collections/{self.collection}/points",
            params={"wait": "true"},
            json={"points": points},
        )
        return payload.get("result", payload)

    def delete_points(self, ids: list[int]) -> dict[str, Any]:
        if not ids:
            return {"deleted": 0}
        self.stats["delete_requests"] += 1
        self.stats["points_deleted"] += len(ids)
        payload = self._json(
            "POST",
            f"/collections/{self.collection}/points/delete",
            params={"wait": "true"},
            json={"points": [int(value) for value in ids]},
        )
        return payload.get("result", payload)

    def get_point(self, point_id: int) -> dict[str, Any] | None:
        response = self._request(
            "GET", f"/collections/{self.collection}/points/{int(point_id)}"
        )
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            raise RuntimeError(
                f"Qdrant get point failed: HTTP {response.status_code}: {response.text[:500]}"
            )
        return response.json().get("result")

    def search(
        self,
        vector: list[float],
        *,
        limit: int = 10,
        query_filter: dict[str, Any] | None = None,
        with_payload: bool = True,
    ) -> list[dict[str, Any]]:
        self.stats["search_requests"] += 1
        body: dict[str, Any] = {
            "vector": vector,
            "limit": int(limit),
            "with_payload": with_payload,
            "with_vector": False,
        }
        if query_filter is not None:
            body["filter"] = query_filter
        response = self._request(
            "POST", f"/collections/{self.collection}/points/search", json=body
        )
        if response.status_code == 404:
            # Fallback for newer unified query API if search is unavailable.
            query_body: dict[str, Any] = {
                "query": vector,
                "limit": int(limit),
                "with_payload": with_payload,
                "with_vector": False,
            }
            if query_filter is not None:
                query_body["filter"] = query_filter
            response = self._request(
                "POST", f"/collections/{self.collection}/points/query", json=query_body
            )
            if response.status_code >= 400:
                raise RuntimeError(
                    f"Qdrant query failed: HTTP {response.status_code}: {response.text[:500]}"
                )
            result = response.json().get("result", {})
            return list(result.get("points", [])) if isinstance(result, dict) else list(result)
        if response.status_code >= 400:
            raise RuntimeError(
                f"Qdrant search failed: HTTP {response.status_code}: {response.text[:500]}"
            )
        payload = response.json()
        if payload.get("status") not in (None, "ok"):
            raise RuntimeError(f"Qdrant search returned status={payload.get('status')}")
        return list(payload.get("result", []))

    def count_points(self) -> int:
        payload = self._json(
            "POST",
            f"/collections/{self.collection}/points/count",
            json={"exact": True},
        )
        result = payload.get("result", {})
        return int(result.get("count", 0))

    def search_latency(
        self,
        vector: list[float],
        *,
        limit: int = 10,
        query_filter: dict[str, Any] | None = None,
    ) -> tuple[float, list[dict[str, Any]]]:
        start = time.perf_counter_ns()
        result = self.search(vector, limit=limit, query_filter=query_filter)
        elapsed_ms = (time.perf_counter_ns() - start) / 1_000_000.0
        return elapsed_ms, result

    def snapshot_stats(self) -> dict[str, int]:
        return dict(self.stats)
