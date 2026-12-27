"""Run from repository root: python -B tests/bench/bench_lite_vectors.py 5000"""

from collections import Counter
from contextlib import closing, ExitStack
import json
import os
from pathlib import Path
import platform
import sqlite3
import sys
import tempfile
import threading
import time
import tracemalloc
from unittest.mock import patch

import faiss
import numpy as np
import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from core.ingest import Ingestor
from core.rag import flat_delta, index
from core.rag.flat_file import FlatFile, digest
from core.settings import AppConfig
from core.storage import connect_rag, initialize_databases
from provider.embedding import EmbeddingResult


def measure(root, n, dim=4096):
    seed = 20261225
    rng = np.random.default_rng(seed)
    settings = AppConfig(
        log_dir=str(root / "logs"),
        models={"embedding_dimensions": dim},
        vector_search={"flat_batch_size": 256},
    )
    paths = initialize_databases(root / "data", settings)
    external = root / "markdown"
    external.mkdir()
    document = external / "one.md"
    document.write_text("before", encoding="utf-8")
    ingestor = Ingestor(
        paths.data_dir,
        external,
        settings=settings,
        embedder=lambda texts: EmbeddingResult(
            rng.standard_normal((len(texts), dim), dtype=np.float32).tolist(), "bench"
        ),
    )
    assert ingestor.ingest(mode="rag")["rag_updated"] == 1
    engine = ingestor._get_rag_engine()
    with closing(connect_rag(paths)) as db, db:
        for i in range(1, n):
            db.execute(
                "INSERT INTO chunks(chunk_id,source_id,content) VALUES(?,?,'other')",
                (str(i), str(i)),
            )
            db.execute(
                """INSERT INTO embeddings(chunk_id,source_id,vector_blob,
                        dimensions,model_name,vector_space_id) VALUES(?,?,?,?,?,'bench')""",
                (
                    str(i),
                    str(i),
                    rng.standard_normal(dim, dtype=np.float32).tobytes(),
                    dim,
                    settings.models.embedding,
                ),
            )
    assert engine.rebuild_index() == n

    def stamp():
        return digest(paths.faiss_index), paths.faiss_index.stat().st_mtime_ns

    before = stamp()
    document.write_text("after", encoding="utf-8")
    ops = Counter()
    original_write = flat_delta.write

    def write(path, meta, changes, *, reset):
        rows = list(changes)
        ops["reset"] += int(reset)
        ops["delta_writes"] += 1
        ops["touched_ids"] += len(rows)
        return original_write(path, meta, rows, reset=reset)

    process = psutil.Process()
    done = threading.Event()
    samples = []

    def sample():
        while not done.wait(0.001):
            samples.append(process.memory_info().rss)

    with ExitStack() as stack:
        stack.enter_context(patch.object(flat_delta, "write", write))
        mocks = {
            name: stack.enter_context(patch.object(obj, name, wraps=getattr(obj, name)))
            for obj, name in (
                (faiss, "clone_index"),
                (faiss, "write_index"),
                (faiss, "read_index"),
                (index, "digest"),
                (FlatFile, "blocks"),
            )
        }
        thread = threading.Thread(target=sample)
        thread.start()
        tracemalloc.start()
        start_rss = process.memory_info().rss
        start = time.perf_counter()
        try:
            result = ingestor.ingest(mode="rag")
        finally:
            elapsed = time.perf_counter() - start
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            done.set()
            thread.join()
        assert result["rag_updated"] == 1, result
        ops.update({name: mock.call_count for name, mock in mocks.items()})
    after = stamp()
    assert before == after
    with flat_delta.reader(engine.index.delta_path) as db:
        delta = list(db.execute("SELECT id,length(code) FROM delta ORDER BY id"))
    assert delta == [(1, None), (n + 1, dim * 4)]
    assert ops == Counter(touched_ids=2, delta_writes=1)
    print(
        json.dumps(
            dict(
                rows=n,
                dimensions=dim,
                seed=seed,
                seconds=elapsed,
                operations=ops,
                rss_before=start_rss,
                rss_peak_sampled=max([start_rss, *samples]),
                rss_samples=len(samples),
                python_peak=peak,
                delta=delta,
                before=before,
                after=after,
                main_bytes=paths.faiss_index.stat().st_size,
                python=sys.version,
                sqlite=sqlite3.sqlite_version,
                numpy=np.__version__,
                faiss=faiss.__version__,
                omp=os.environ.get("OMP_NUM_THREADS"),
                platform=platform.platform(),
                cpu=platform.processor(),
            )
        )
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as name:
        measure(Path(name), int(sys.argv[1]))
