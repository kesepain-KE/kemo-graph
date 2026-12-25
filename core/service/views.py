"""Read projections for the web store view; never run ingestion or model queries."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from pathlib import PurePosixPath

from core.documents.errors import DocumentNotFoundError
from core.storage import DatabasePaths, connect_rag, connect_sources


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


def _source_time(row):
    for field in ("source_updated_at", "origin_modified_at"):
        value = row[field]
        if not isinstance(value, str):
            continue
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                return field, parsed.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            continue
    return "unknown", None


def evidence(paths: DatabasePaths, *, query: str, since: datetime | None,
             until: datetime | None, include_unknown: bool, limit: int) -> dict:
    items = []
    if not paths.sources_db.is_file():
        return {"items": [], "has_more": False}
    with closing(connect_sources(paths)) as sources, closing(connect_rag(paths)) as rag:
        sources.execute("BEGIN")
        records = sources.execute(
            "SELECT source_id, relative_path, source_updated_at, origin_modified_at "
            "FROM sources WHERE exists_status='active' AND rag_status='ready' "
            "AND rag_hash IS NOT NULL AND rag_hash<>'' AND rag_hash=content_hash"
        )
        eligible = {}
        for row in records:
            basis, timestamp = _source_time(row)
            if timestamp is None:
                if not include_unknown:
                    continue
            elif (since and timestamp < since) or (until and timestamp >= until):
                continue
            eligible[row["source_id"]] = (row["relative_path"], basis, timestamp)
        if not eligible:
            return {"items": [], "has_more": False}
        hits = rag.execute(
            "SELECT source_id, chunk_id, content FROM chunks WHERE instr(lower(content),lower(?))>0 "
            "ORDER BY source_id, chunk_index, chunk_id", (query,),
        )
        for hit in hits:
            source = eligible.pop(hit["source_id"], None)
            if source is None:
                continue
            if len(items) == limit:
                return {"items": items, "has_more": True}
            path, basis, timestamp = source
            items.append(dict(source_id=hit["source_id"], relative_path=relative_name(path),
                              chunk_id=hit["chunk_id"], text=hit["content"], time_basis=basis,
                              source_time=timestamp.isoformat() if timestamp else None))
    return {"items": items, "has_more": False}
