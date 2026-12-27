from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from dataclasses import replace
from uuid import uuid4

import pytest
import yaml
from fastapi.testclient import TestClient

from api import create_app
from core.maintenance.jobs import read_jobs
from core.service.federation import initialize_store
from core.settings import AppConfig
from core.storage import connect_sources
from core.storage.portable.paths import resolve_store_paths
from compat import sqlite_snapshot

API = "/api/v1"


def setup_app(tmp_path, allowed=True, **overrides):
    settings = AppConfig(
        data_dir=str(tmp_path / "default"), external_dir=str(tmp_path / "external" / "markdown"),
        log_dir=str(tmp_path / "log"),
        portable_stores={"allowed_roots": [str(tmp_path / "registered")] if allowed else []},
    )
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(settings.model_dump(mode="json")), encoding="utf-8")
    return create_app(config_path=config, **overrides)


def register(tmp_path, *stores):
    (tmp_path / "web-stores.yaml").write_text(yaml.safe_dump({"stores": list(stores)}), encoding="utf-8")


def store(app, tmp_path, name):
    settings = app.state.kemo_context.settings
    root = tmp_path / "registered" / name
    manifest = initialize_store(root, scope="memory.user", settings=settings, display_name=name,
                                owner_id="private-owner")["manifest"]
    paths = resolve_store_paths(root, settings=settings)
    return {"store_id": manifest["store_id"], "store_root": str(root)}, paths


def seed(paths, name):
    folder = paths.external_dir / "_managed" / "notes"
    folder.mkdir(parents=True)
    (folder / "one.md").write_text(name, encoding="utf8")
    (paths.external_dir.parent / "originals" / "原件").mkdir()
    with closing(sqlite3.connect(paths.databases.sources_db)) as db, db:
        for sid, date, origin in [
            ("one", "2020-01-01T00:00:00Z", "2025-01-01T00:00:00Z"),
            ("two", None, "2026-12-01T08:00:00+08:00"),
            ("unknown", "invalid", None),
        ]:
            db.execute("""INSERT INTO sources
                (source_id, original_path, relative_path, path_hash, content_hash, source_updated_at,
                 origin_modified_at, source_metadata_json, rag_hash, rag_status)
                VALUES (?,?,?,?,?,?,?,'{"private":"secret"}','h','ready')""",
                       (sid, str(paths.store_root), f"_managed/notes/{sid}.md", sid, "h", date, origin))
        db.execute("""INSERT INTO maintenance_jobs(job_id,kind,status,detail,created_at,updated_at)
                   VALUES('same','ingest','completed',?,'2025','2025')""", (str(paths.store_root),))
    with closing(sqlite3.connect(paths.databases.graph_db)) as db, db:
        db.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES('n','SO101',?)", (name,))
        db.execute("INSERT INTO node_sources(node_id,source_id,content_hash) VALUES ('n','one','h')")
    with closing(sqlite3.connect(paths.databases.rag_db)) as db, db:
        for i, sid in enumerate(["one", "one", "two", "unknown", "deleted"]):
            db.execute("INSERT INTO chunks(chunk_id,source_id,content,chunk_index) VALUES(?,?,?,?)",
                       (str(i), sid, f"SO101 {name}", i))


def snapshot(root):
    state = {}
    sidecars = set()
    for path in sorted(root.rglob("*")):
        key = str(path.relative_to(root))
        if not path.is_file():
            state[key] = None
            continue
        if path in sidecars:
            continue
        data = path.read_bytes()
        state[key] = hashlib.sha256(data).hexdigest()
        if data.startswith(b"SQLite format 3\0"):
            sidecars.update(path.with_name(path.name + suffix) for suffix in ("-wal", "-shm"))
            # 主文件不含尚未 checkpoint 的提交，另核对 SQLite 读到的完整镜像。
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                state[key] = (state[key], hashlib.sha256(sqlite_snapshot(db)).hexdigest())
    return state


def test_default_and_registration_boundaries(tmp_path):
    app = setup_app(tmp_path)
    with TestClient(app) as client:
        def listing():
            return client.get(API + "/stores").json()["data"]

        assert [s["store_id"] for s in listing()["stores"]] == ["default"]
        assert client.get(API + "/views/default/library").json()["data"]["result"]["tree"] == []
        assert not (tmp_path / "external" / "originals").exists()
        assert client.get(API + "/views/default/documents").json()["data"]["result"]["documents"] == []
        item, paths = store(app, tmp_path, "ok")
        wrong = dict(item, store_id=str(uuid4()))
        register(tmp_path, item, dict(wrong, store_root=str(tmp_path / "outside")),
                 dict(wrong, store_root="not-absolute"), dict(wrong, extra=True))
        result = listing()
        assert len(result["stores"]) == 2 and len(result["warnings"]) == 3
        assert "private-owner" not in str(result) and str(tmp_path) not in str(result)
        register(tmp_path, item, wrong)
        assert len(listing()["stores"]) == 1
        register(tmp_path, item)
        paths.manifest_path.write_text("{}", encoding="utf8")
        assert len(listing()["stores"]) == 1
        assert client.get(API + "/views/" + item["store_id"] + "/status").status_code == 404


def test_disabled_empty_allowlist_and_default_alias(tmp_path):
    app = setup_app(tmp_path)
    item, paths = store(app, tmp_path, "A")
    register(tmp_path, item)
    for options in ({"external_dir": paths.external_dir}, {"external_dir": paths.store_root}, {"allowed": False}):
        client = TestClient(setup_app(tmp_path, **options))
        data = client.get(API + "/stores").json()["data"]
        assert len(data["stores"]) == 1 and data["warnings"]
        assert client.get(API + f"/views/{item['store_id']}/status").status_code == 404


def test_same_ids_are_isolated_and_views_do_not_write(tmp_path, monkeypatch):
    app = setup_app(tmp_path)
    fixtures = [store(app, tmp_path, label) for label in ("A", "B")]
    register(tmp_path, *(entry for entry, _ in fixtures))
    for label, (_, paths) in zip("AB", fixtures):
        seed(paths, label)
    with TestClient(app) as client:
        before = snapshot(tmp_path / "registered")

        def forbidden(*args, **kwargs):
            pytest.fail("view attempted maintenance, FTS or model execution")

        monkeypatch.setattr("core.storage.fulltext.load_simple", forbidden)
        monkeypatch.setattr("core.maintenance.jobs.initialize_databases", forbidden)
        monkeypatch.setattr("provider.embedding.embed", forbidden)
        for label, (entry, paths) in zip("AB", fixtures):
            sid = entry["store_id"]
            url = API + "/views/" + sid

            def get(path):
                response = client.get(url + path)
                assert response.status_code == 200, response.text
                assert response.json()["data"]["store_id"] == sid
                assert str(tmp_path).replace("\\", "\\\\") not in response.text
                assert "secret" not in response.text
                return response.json()["data"]["result"]

            assert get("/library")["entries"][0]["name"] == "原件"
            assert get("/library?view=processed")["tree"][0]["name"] == "_managed"
            assert get("/library?view=processed&directory=_managed/notes&search=one")["entries"][0]["source_id"] == "one"
            assert get("/documents?search=notes/one")["pagination"]["total"] == 1
            assert get("/documents?directory=_managed/notes")["pagination"]["total"] == 3
            assert get("/documents?include_summary=true")["summary"]["total_active"] == 3
            assert get("/documents/one/processed")["content"] == label
            assert client.get(url + "/documents/two/processed").status_code == 404
            assert get("/status")["graph"]["total_nodes"] == 1
            meta = get("/graph/visualization/meta")
            assert get("/graph/visualization/nodes?expected_revision=" + meta["revision"])["nodes"][0]["summary"] == label
            assert get("/graph/visualization/edges")["edges"] == []
            assert get("/graph/neighborhood/n")["nodes"][0]["summary"] == label
            assert get("/nodes/n")["sources"][0]["source_id"] == "one"
            assert get("/graph/search?query=so101")["engine"] == "literal"
            assert get("/graph/search?query=%25")["total"] == 0
            hits = client.post(url + "/evidence", json={"query": "so101"}).json()["data"]
            assert hits["store_id"] == sid
            assert {h["text"] for h in hits["result"]["items"]} == {"SO101 " + label}
            assert get("/jobs/same")["status"] == "completed"
            assert get("/jobs")["jobs"][0]["job_id"] == "same"
            assert client.get(url + "/graph/visualization/nodes?expected_revision=" + "0"*64).status_code == 409
            for path in ("/library/original", "/library/preview", "/documents/one/original"):
                assert client.get(url + path).status_code == 404
            assert client.post(url + "/library/build").status_code == 404
            assert client.delete(url + "/nodes/n").status_code == 405
            assert client.get(url + "/library?directory=..").status_code == 422
            assert client.get(url + "/status?store_root=other").status_code == 422
            with closing(connect_sources(replace(paths.databases, read_only=True))) as db:
                with pytest.raises(sqlite3.OperationalError):
                    db.execute("UPDATE sources SET graph_status='ready'")
        assert snapshot(tmp_path / "registered") == before


def test_evidence_filters_before_limit_and_never_calls_search(tmp_path):
    app = setup_app(tmp_path)
    item, paths = store(app, tmp_path, "A")
    register(tmp_path, item)
    seed(paths, "A")
    excluded = {
        "pending": ("pending", "h", "h"),
        "processing": ("processing", "h", "h"),
        "failed": ("failed", "h", "h"),
        "missing-hash": ("ready", None, "h"),
        "empty-hash": ("ready", "", ""),
        "stale-hash": ("ready", "old", "h"),
    }
    with closing(sqlite3.connect(paths.databases.sources_db)) as db, db:
        db.executemany("""INSERT INTO sources
            (source_id, original_path, relative_path, path_hash, rag_status, rag_hash, content_hash)
            VALUES (?,?,?,?,?,?,?)""",
            [(sid, sid, f"{sid}.md", sid, *values) for sid, values in excluded.items()])
    with closing(sqlite3.connect(paths.databases.rag_db)) as db, db:
        db.executemany("INSERT INTO chunks(chunk_id,source_id,content,chunk_index) VALUES(?,?,'SO101 A',0)",
                       [(f"chunk-{sid}", sid) for sid in excluded])
    url = API + f"/views/{item['store_id']}/evidence"
    with TestClient(app) as client:
        before = snapshot(paths.storage_root)

        def query(**options):
            return client.post(url, json={"query": "so101", **options}).json()["data"]["result"]

        result = query(limit=50)
        assert [i["source_id"] for i in result["items"]] == ["one", "two", "unknown"]
        assert not result["has_more"]
        result = query(limit=2)
        assert result["has_more"] and [i["source_id"] for i in result["items"]] == ["one", "two"]
        assert [i["time_basis"] for i in result["items"]] == ["source_updated_at", "origin_modified_at"]
        start = "2026-12-01T00:00:00Z"
        result = query(since=start, include_unknown=False, limit=1)
        assert result["items"][0]["source_id"] == "two" and not result["has_more"]
        assert query(until=start)["items"][-1]["time_basis"] == "unknown"
        assert query(until=start)["items"][-1]["source_time"] is None
        assert query(query="%")["items"] == []
        for fields in ({"since": "2020-01-01T00:00:00"}, {"until": 123}, {"until": start, "since": start},
                       {"mode": "vector"}, {"include_unknown": 1}, {"extra": True}, {"limit": 51},
                       {"query": " "}, {"query": "x"*129}):
            assert client.post(url, json={"query": "x", **fields}).status_code == 422
        assert snapshot(paths.storage_root) == before


def test_only_service_restart_projects_interrupted(tmp_path):
    app = setup_app(tmp_path)
    paths = app.state.kemo_job_manager.paths

    def insert(statuses):
        with closing(connect_sources(paths)) as db, db:
            db.executemany("""INSERT INTO maintenance_jobs(job_id, kind, status, created_at, updated_at)
                            VALUES(?, 'ingest', ?, '2026', '2026')""", statuses)

    insert([("lost", "running")])
    with TestClient(app) as client:
        insert([(status, status) for status in ("queued", "running", "completed", "failed")])
        jobs = client.get(API + "/views/default/jobs").json()["data"]["result"]["jobs"]
        assert {j["status"] for j in jobs} == {"queued", "running", "completed", "failed", "interrupted"}
        assert client.get(API + "/views/default/jobs/lost").json()["data"]["result"]["status"] == "interrupted"
        old = client.get(API + "/jobs/lost").json()["data"]
        assert old["status"] == "failed" and old["result"] is None
        assert len(client.get(API + "/jobs?status=failed").json()["data"]["jobs"]) == 2


def test_portable_job_filters_and_legacy_contract(tmp_path):
    app = setup_app(tmp_path)
    item, paths = store(app, tmp_path, "archive")
    register(tmp_path, item)
    with closing(connect_sources(paths.databases)) as db, db:
        db.executemany(
            """INSERT INTO maintenance_jobs(job_id, kind, status, result_json, created_at, updated_at)
               VALUES(?, 'ingest', ?, ?, ?, '2026')""",
            [
                ("lost", "failed", '{"termination": "interrupted"}', "2024"),
                ("failure", "failed", None, "2025"),
                ("broken", "failed", "not-json", "2026"),
                ("finished", "completed", '{"termination":"interrupted"}', "2027"),
            ],
        )
    with pytest.raises(ValueError):
        read_jobs(paths.databases, 10, "interrupted")
    assert len(read_jobs(paths.databases, 10, "failed")) == 3
    readonly = replace(paths.databases, read_only=True)
    assert [job["job_id"] for job in read_jobs(readonly, 1, "interrupted")] == ["lost"]
    with TestClient(app) as client:
        url = API + f"/views/{item['store_id']}/jobs"
        jobs = client.get(url + "?status=interrupted&limit=1").json()["data"]["result"]["jobs"]
        assert [(job["job_id"], job["status"]) for job in jobs] == [("lost", "interrupted")]
        assert client.get(url + "/lost").json()["data"]["result"]["status"] == "interrupted"
        failed = client.get(url + "?status=failed").json()["data"]["result"]["jobs"]
        assert {job["job_id"] for job in failed} == {"failure", "broken"}
        assert client.get(url + "?status=unknown").status_code == 422
        assert client.get(API + "/jobs?status=interrupted").status_code == 422

        payload = {"store_root": item["store_root"]}
        old_list = client.post(API + "/stores/jobs/list", json=payload).json()["data"]["result"]["jobs"]
        old_get = client.post(API + "/stores/jobs/get", json={**payload, "job_id": "lost"})
        for record in (next(job for job in old_list if job["job_id"] == "lost"), old_get.json()["data"]["result"]):
            assert record["status"] == "failed" and record["result"] is None


def test_registration_revoked_missing_originals_and_safe_errors(tmp_path):
    app = setup_app(tmp_path)
    item, paths = store(app, tmp_path, "archive")
    register(tmp_path, item)
    url = API + "/views/" + item["store_id"]
    remote = TestClient(app, client=("192.0.2.4", 1234))
    assert remote.get(API + "/stores").status_code == 403
    assert remote.get(url + "/documents").status_code == 403
    with TestClient(app) as client:
        originals = paths.external_dir.parent / "originals"
        originals.rename(originals.with_name("absent"))
        before = snapshot(paths.storage_root)
        assert client.get(url + "/library").json()["data"]["result"]["entries"] == []
        assert snapshot(paths.storage_root) == before
        error = client.get(url + "/library", params={"directory": str(tmp_path)})
        assert error.status_code == 422 and str(tmp_path) not in str(error.json())
        register(tmp_path, dict(item, store_id=str(uuid4())))
        assert client.get(url + "/status").status_code == 404
        register(tmp_path, item)
        config = tmp_path / "config.yaml"
        config.write_text("portable_stores:\n  enabled: false\n  allowed_roots: []\n", encoding="utf8")
        assert client.get(url + "/status").status_code == 404
        config.write_text(" ", encoding="utf8")
        assert client.get(url + "/jobs").status_code == 404
        assert config.read_text(encoding="utf8") == " "
