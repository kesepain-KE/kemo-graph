from __future__ import annotations

from contextlib import closing

from core.documents.errors import DocumentContentConflictError, DocumentNotFoundError
from core.retrieval.cache.store import clear_search_cache_after_mutation
from core.service.context import ServiceContext
from core.storage import connect_graph, get_knowledge_base_lock, initialize_databases
from core.storage import facts


class FactService:
    def __init__(self, context: ServiceContext):
        self.context = context

    def _prepare(self):
        owner = self.context
        owner._require_available("graph")
        if not owner.paths.read_only:
            initialize_databases(owner.data_dir, owner.settings)

    def query(self, **filters) -> dict:
        self._prepare()
        with closing(connect_graph(self.context.paths)) as db:
            if not facts.has_facts(db):
                raise ValueError("只读库未提供时序事实")
            return facts.query_facts(db, **filters)

    def record(self, **fields) -> dict:
        return self._write(facts.record_fact, **fields)

    def change_status(self, fact_id: int, status: str) -> dict:
        return self._write(facts.change_status, fact_id=fact_id, status=status)

    def archive_expired(self) -> dict:
        return self._write(facts.archive_expired)

    def _write(self, operation, **fields) -> dict:
        owner = self.context
        if owner.paths.read_only:
            raise PermissionError("不可写入只读图谱")
        lock = get_knowledge_base_lock(owner.data_dir)
        if not lock.acquire(blocking=False):
            raise DocumentContentConflictError("图谱正在修改，请稍后重试")
        try:
            self._prepare()
            with closing(connect_graph(owner.paths)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    result = operation(db, **fields)
                except LookupError as exc:
                    raise DocumentNotFoundError(str(exc)) from exc
            return clear_search_cache_after_mutation(owner.documents, result)
        finally:
            lock.release()
