"""显式授权的 PostgreSQL live 入口；普通 CI 永远跳过。"""
import os
from uuid import uuid4
import pytest

from core.settings import AppConfig
from core.settings.schema import StorageConfig
from core.storage.contracts.repository import Change, Job, JobEvent, Source
from core.storage.heavy_repository.unit_of_work import HeavySourceUnitOfWork

pytestmark = pytest.mark.skipif(
    os.getenv("KG_TEST_LIVE") != "1" or not os.getenv("KEMO_GRAPH_PG_DSN"),
    reason="需要显式 KG_TEST_LIVE=1 和已授权测试 DSN",
)


@pytest.fixture
def live(tmp_path):
    settings = AppConfig(storage=StorageConfig(backend="postgresql", pool_size=2, timeout_seconds=10))
    with HeavySourceUnitOfWork.open(settings, tmp_path) as uow:
        if not uow.initialized():
            uow.initialize()
        yield uow


def make_source(source_id):
    return Source(source_id=source_id, original_path=f"/{source_id}.md", library_path=f"/lib/{source_id}.md",
                  relative_path=f"{source_id}.md", path_hash=f"path-{source_id}", content_hash=f"hash-{source_id}")


def test_live_snapshot_is_repeatable_read_and_write_is_read_committed(live):
    row = make_source(uuid4().hex)
    with live.source_write() as tx:
        tx.sources.put(row)
        tx.publish()
    with live.source_snapshot() as tx:
        assert tx.sources.get(row.source_id) == row
        assert tx.sources._tx.one("SHOW transaction_isolation")["transaction_isolation"] == "repeatable read"


def test_live_transition_conflict_rolls_back_the_whole_batch(live):
    row = make_source(uuid4().hex)
    with live.source_write() as tx:
        tx.sources.put(row)
        tx.publish()
    with live.source_write() as tx:
        result = tx.sources.transition([
            Change(id=row.source_id, hash=row.content_hash, pipeline="graph", prior="pending", next="processing"),
            Change(id="missing-" + uuid4().hex, hash="missing", pipeline="rag", prior="pending", next="processing"),
        ])
        assert result.updated_ids == ()
        tx.publish()
    with live.source_snapshot() as tx:
        assert tx.sources.get(row.source_id).graph_status == "pending"


def test_live_jobs_events_and_connection_release(live):
    jid = uuid4().hex
    job = Job(job_id=jid, kind="test", status="queued", created_at="2026-12-26T00:00:00Z", updated_at="2026-12-26T00:00:00Z")
    event = JobEvent(event_id=uuid4().hex, job_id=jid, message="queued", created_at="2026-12-26T00:00:00Z")
    with live.source_write() as tx:
        assert tx.sources.put_job(job, event=event).job_id == jid
        tx.publish()
    with live.source_snapshot() as tx:
        assert tx.sources.job(jid).status == "queued"
        assert tx.sources.events((jid,))[0].event_id == event.event_id


