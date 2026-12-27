"""Read projections for the web store view; never run ingestion or model queries."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
from pathlib import PurePosixPath

from core.documents.errors import DocumentNotFoundError
from core.storage import DatabasePaths, connect_sources
from core.storage.chunk_search import EvidenceFilter, open_chunk_search


def relative_name(value: str) -> str:
    path = PurePosixPath(value)
    if (not value or path.is_absolute() or ":" in value or "\\" in value
            or ".." in path.parts or path.as_posix() != value or not path.parts):
        raise ValueError("无效的库内路径")
    return value


def processed_tree(paths: DatabasePaths, directory: str, search: str) -> dict:
    tree = []
    children = {"": tree}
    matches = []
    term = search.strip().casefold()
    if paths.sources_db.is_file():
        with closing(connect_sources(paths)) as db:
            rows = db.execute(
                "SELECT source_id, relative_path FROM sources "
                "WHERE exists_status='active' ORDER BY relative_path, source_id"
            )
            for row in rows:
                parts = relative_name(row["relative_path"]).split("/")
                parent = ""
                for index, name in enumerate(parts):
                    path = f"{parent}/{name}" if parent else name
                    folder = index < len(parts) - 1
                    if path not in children:
                        item = dict(name=name, path=path, kind="directory" if folder else "file",
                                    size=None, modified_at=None, supported=not folder,
                                    source_id=None if folder else row["source_id"])
                        if folder:
                            item["children"] = children[path] = []
                        children[parent].append(item)
                        if term and term in path.casefold():
                            matches.append(item)
                    parent = path
    if directory not in children:
        raise DocumentNotFoundError("处理稿目录不存在")
    for entries in children.values():
        entries.sort(key=lambda entry: (entry["kind"] != "directory", entry["name"].casefold()))
    return dict(root="", directory=directory, tree=tree, entries=matches if term else children[directory])


def evidence(paths: DatabasePaths, *, query: str, since: datetime | None,
             until: datetime | None, include_unknown: bool, limit: int) -> dict:
    if not query.strip() or not paths.sources_db.is_file() or not paths.rag_db.is_file():
        return {"items": [], "has_more": False}
    filters = EvidenceFilter(since, until, include_unknown)
    with open_chunk_search(paths, evidence=filters) as search:
        hits = search.search(query, limit=limit + 1)
    items = [
        dict(source_id=hit.source_id, relative_path=relative_name(hit.relative_path),
             chunk_id=hit.chunk_id, text=hit.content, time_basis=hit.time_basis,
             source_time=hit.source_time.isoformat() if hit.source_time else None)
        for hit in hits[:limit]
    ]
    return {"items": items, "has_more": len(hits) > limit}
