"""通过真实 Web 入口验证内容协商、视图和文件响应。"""

import gzip

import pytest
import yaml
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.testclient import TestClient

import api
from core.service.federation import initialize_store
from core.storage.portable.paths import resolve_store_paths


@pytest.fixture
def web(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({
        "data_dir": str(tmp_path / "data"),
        "external_dir": str(tmp_path / "external" / "markdown"),
        "log_dir": str(tmp_path / "log"),
        "portable_stores": {"enabled": True, "allowed_roots": [str(tmp_path / "stores")]},
    }), encoding="utf-8")
    # start_web 在首次导入时也会构造默认应用。
    monkeypatch.setenv("KEMO_GRAPH_CONFIG", str(config))
    monkeypatch.delenv("KEMO_GRAPH_DATA_DIR", raising=False)
    monkeypatch.delenv("KEMO_GRAPH_EXTERNAL_DIR", raising=False)
    import start_web

    monkeypatch.setattr(start_web, "FRONTEND_DIST", tmp_path / "dist")
    return start_web


def test_web_json_negotiation_and_cors(web):
    app = web.create_app()
    payload = {"payload": "x" * 8192}

    @app.get("/probe")
    def probe():
        return JSONResponse(payload)

    client = TestClient(app)
    client.headers.pop("accept-encoding", None)  # HTTPX 默认会主动请求 gzip。
    origin = "http://localhost:5173"
    expected = JSONResponse(payload).body
    for encoding in ("gzip", "br, GZip;q=0.5", "br, gzip;q=0", "identity", None):
        headers = {"Origin": origin}
        if encoding:
            headers["Accept-Encoding"] = encoding
        with client.stream("GET", "/probe", headers=headers) as response:
            assert response.status_code == 200
            raw = b"".join(response.iter_raw())
            assert int(response.headers["content-length"]) == len(raw)
            if encoding in ("gzip", "br, GZip;q=0.5"):
                assert response.headers["content-encoding"] == "gzip"
                assert len(raw) < len(expected)
                assert gzip.decompress(raw) == expected
            else:
                assert "content-encoding" not in response.headers
                assert raw == expected
            assert response.headers["access-control-allow-origin"] == origin
            vary = {field.strip().lower() for field in response.headers["vary"].split(",")}
            assert vary == {"origin", "accept-encoding"}


@pytest.mark.parametrize("standalone", [False, True], ids=["web", "api"])
def test_threshold_and_preencoded_body(web, standalone):
    app = (api if standalone else web).create_app()
    encoded = gzip.compress(b"x" * 2048, compresslevel=0)

    @app.get("/size/{size}")
    def sized(size: int):
        return Response(b"x" * size)

    @app.get("/encoded")
    def preencoded():
        return Response(encoded, headers={"Content-Encoding": "gzip"})

    client = TestClient(app, headers={"Accept-Encoding": "gzip"})
    for size in (1023, 1024):
        response = client.get(f"/size/{size}")
        assert response.content == b"x" * size
        assert response.headers.get("content-encoding") == ("gzip" if size == 1024 else None)
    with client.stream("GET", "/encoded") as response:
        assert response.headers["content-encoding"] == "gzip"
        assert b"".join(response.iter_raw()) == encoded


def test_web_library_and_registered_portable_view(web, tmp_path):
    app = web.create_app()
    context = app.state.kemo_context
    root = tmp_path / "stores" / "sample"
    manifest = initialize_store(root, scope="memory.user", settings=context.settings)["manifest"]
    store_id = manifest["store_id"]
    (tmp_path / "web-stores.yaml").write_text(yaml.safe_dump({
        "stores": [{"store_id": store_id, "store_root": str(root)}],
    }), encoding="utf-8")
    portable = resolve_store_paths(root, settings=context.settings)
    client = TestClient(app)
    for prefix, external in [
        ("/api/v1", context.external_dir),
        (f"/api/v1/views/{store_id}", portable.external_dir),
    ]:
        originals = external.parent / "originals"
        originals.mkdir(parents=True, exist_ok=True)
        for i in range(8):
            (originals / f"sample-{i}.txt").touch()
        url = prefix + "/library"
        plain = client.get(url, headers={"Accept-Encoding": "identity"})
        compressed = client.get(url, headers={"Accept-Encoding": "gzip"})
        assert plain.status_code == compressed.status_code == 200
        assert "content-encoding" not in plain.headers
        assert compressed.headers["content-encoding"] == "gzip"
        assert compressed.content == plain.content
        if prefix != "/api/v1":
            assert compressed.json()["data"]["store_id"] == store_id
            assert compressed.headers["cache-control"] == "no-store"


def test_web_static_and_spa_fallback(web):
    dist = web.FRONTEND_DIST
    (dist / "assets").mkdir(parents=True)
    script = b"let value = 1;" + b" " * 4096
    (dist / "assets" / "app.js").write_bytes(script)
    (dist / "index.html").write_bytes(b"<title>SPA</title>")
    client = TestClient(web.create_app(), headers={"Accept-Encoding": "gzip"})
    asset = client.get("/assets/app.js")
    assert asset.status_code == 200 and asset.content == script
    assert asset.headers["content-encoding"] == "gzip"
    assert asset.headers["content-type"].startswith("application/javascript")
    spa = client.get("/settings/deep-link")
    assert spa.status_code == 200 and spa.content == b"<title>SPA</title>"
    assert "content-encoding" not in spa.headers
    assert spa.headers["cache-control"] == "no-cache"
    assert client.get("/api/v1/missing").status_code == 404


def test_web_file_chunks_and_range(web):
    app = web.create_app()
    originals = app.state.kemo_context.external_dir.parent / "originals"
    originals.mkdir(parents=True)
    body = b"a" * FileResponse.chunk_size + b"b" * 2048
    (originals / "sample.txt").write_bytes(body)
    url = "/api/v1/library/original?path=sample.txt&download=true"
    chunks = []

    async def observe(scope, receive, send):
        # TestClient 会合并响应体，在 ASGI send 边界检查真实分块。
        async def capture(message):
            if message["type"] == "http.response.body":
                chunks.append(message.get("more_body", False))
            await send(message)

        await app(scope, receive, capture)

    client = TestClient(observe, headers={"Accept-Encoding": "gzip"})
    response = client.get(url)
    assert response.status_code == 200 and response.content == body
    assert chunks == [True, False]
    assert response.headers["content-encoding"] == "gzip"
    assert "content-length" not in response.headers
    assert response.headers["content-disposition"].startswith("attachment")
    assert response.headers["cache-control"] == "no-store"
    partial = client.get(url, headers={"Range": "bytes=0-2047"})
    assert partial.status_code == 206 and partial.content == body[:2048]
    assert partial.headers["content-range"] == f"bytes 0-2047/{len(body)}"
    assert partial.headers["content-length"] == "2048"
    assert "content-encoding" not in partial.headers
