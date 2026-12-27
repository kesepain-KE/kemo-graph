"""Qdrant 是 PostgreSQL 的可重放投影，不是提交协调器。"""
from dataclasses import asdict

from qdrant_client import models as m

from core.storage.contracts import Space, StorageError


class QdrantIndex:
    def __init__(self, client):
        self.client = client

    def ensure(self, space: Space, *, create=False, collection=None):
        name = space.collection if collection is None else collection
        metadata = {**asdict(space), "collection": name}
        if create and not self.client.collection_exists(name):
            self.client.create_collection(
                name, vectors_config=m.VectorParams(size=space.dimensions, distance=m.Distance.DOT),
                metadata=metadata, hnsw_config=m.HnswConfigDiff(m=0),
            )
        config = self.client.get_collection(name).config
        params = config.params.vectors
        if (config.metadata != metadata or not isinstance(params, m.VectorParams)
                or params.size != space.dimensions or params.distance != m.Distance.DOT
                or params.datatype not in (None, m.Datatype.FLOAT32)
                or params.multivector_config or params.quantization_config or config.quantization_config):
            raise StorageError("Qdrant collection 与登记空间不一致")

    @staticmethod
    def _confirm(result):
        if result.status != m.UpdateStatus.COMPLETED:
            raise StorageError("Qdrant 写入未确认")

    def upsert(self, space, point_id, vector, payload, *, collection=None):
        space.validate(vector)
        self.ensure(space, create=collection is None, collection=collection)
        name = space.collection if collection is None else collection
        point = m.PointStruct(id=point_id, vector=vector, payload=payload)
        self._confirm(self.client.upsert(name, [point], wait=True, ordering=m.WriteOrdering.STRONG))

    def delete(self, space, point_id, *, collection=None):
        self.ensure(space, create=collection is None, collection=collection)
        name = space.collection if collection is None else collection
        self._confirm(self.client.delete(name, [point_id], wait=True, ordering=m.WriteOrdering.STRONG))

    def get(self, space, point_id, *, collection=None):
        self.ensure(space, collection=collection)
        name = space.collection if collection is None else collection
        rows = self.client.retrieve(name, [point_id], with_payload=True, with_vectors=False)
        return rows[0].payload if rows else None

    def search(self, space, vector, limit, filters, *, collection=None):
        space.validate(vector)
        if type(limit) is not int or limit <= 0:
            raise ValueError("limit 必须是正整数")
        conditions = []
        for key, value in filters.items():
            if not isinstance(key, str) or not key or type(value) not in (str, int, bool):
                raise ValueError("仅支持标量相等过滤")
            conditions.append(m.FieldCondition(key=key, match=m.MatchValue(value=value)))
        self.ensure(space, collection=collection)
        name = space.collection if collection is None else collection
        hits = self.client.query_points(
            name, query=vector, limit=limit, with_payload=True,
            query_filter=m.Filter(must=conditions) if conditions else None,
            search_params=m.SearchParams(exact=True),
        ).points
        return [dict(id=hit.id, score=hit.score, payload=hit.payload) for hit in hits]
