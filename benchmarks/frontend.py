"""Frontend first-screen capture analyzer (network capture contract)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .metrics import summarize_latencies


FRONTEND_FORMAT = "kemo-bench-frontend-capture-v1"


def validate_capture(capture: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(capture, dict):
        raise ValueError("capture must be a JSON object")
    if capture.get("format_version") != FRONTEND_FORMAT:
        raise ValueError(
            f"unsupported capture format_version: {capture.get('format_version')!r}"
        )
    full = capture.get("full_graph")
    if not isinstance(full, dict) or "nodes" not in full or "edges" not in full:
        raise ValueError("capture requires full_graph.nodes and full_graph.edges")
    if int(full["nodes"]) < 0 or int(full["edges"]) < 0:
        raise ValueError("full_graph counts must be non-negative")
    requests = capture.get("requests")
    if not isinstance(requests, list):
        raise ValueError("capture requires requests list")
    for request in requests:
        if not isinstance(request, dict):
            raise ValueError("each request must be an object")
        if not request.get("url"):
            raise ValueError("request requires url")
    return capture


def analyze_first_screen(capture: dict[str, Any]) -> dict[str, Any]:
    validate_capture(capture)
    full_nodes = int(capture["full_graph"]["nodes"])
    full_edges = int(capture["full_graph"]["edges"])
    requests = capture["requests"]
    first_screen = [
        request for request in requests if request.get("phase", "first_screen") == "first_screen"
    ]
    if not first_screen:
        raise ValueError("capture has no first_screen requests")
    total_nodes = 0
    total_edges = 0
    total_bytes = 0
    total_decoded = 0
    latencies = []
    violations: list[dict[str, Any]] = []
    for request in first_screen:
        nodes = int(request.get("graph_nodes") or 0)
        edges = int(request.get("graph_edges") or 0)
        total_nodes += nodes
        total_edges += edges
        total_bytes += int(request.get("bytes") or 0)
        total_decoded += int(request.get("decoded_bytes") or 0)
        if request.get("duration_ms") is not None:
            latencies.append(float(request["duration_ms"]))
        if request.get("contains_full_graph"):
            violations.append(
                {"url": request["url"], "reason": "request explicitly marked contains_full_graph"}
            )
        if full_nodes > 0 and nodes >= full_nodes:
            violations.append(
                {"url": request["url"], "reason": "graph_nodes >= full_graph.nodes"}
            )
        if full_edges > 0 and edges >= full_edges:
            violations.append(
                {"url": request["url"], "reason": "graph_edges >= full_graph.edges"}
            )
    if full_nodes > 0 and total_nodes >= full_nodes:
        violations.append(
            {"url": "*", "reason": "first-screen total graph_nodes >= full_graph.nodes"}
        )
    if full_edges > 0 and total_edges >= full_edges:
        violations.append(
            {"url": "*", "reason": "first-screen total graph_edges >= full_graph.edges"}
        )
    status = "pass" if not violations else "fail"
    return {
        "format_version": "kemo-bench-frontend-analysis-v1",
        "capture_id": capture.get("capture_id"),
        "captured_at": capture.get("captured_at"),
        "status": status,
        "full_graph_downloaded": bool(violations),
        "full_graph": {"nodes": full_nodes, "edges": full_edges},
        "first_screen": {
            "request_count": len(first_screen),
            "total_graph_nodes": total_nodes,
            "total_graph_edges": total_edges,
            "total_bytes": total_bytes,
            "total_decoded_bytes": total_decoded,
            "latency": summarize_latencies(latencies),
        },
        "violations": violations,
        "note": (
            "Analyzer fixture validation only unless the capture came from a real "
            "browser/network recording of the Web entry; code presence is not evidence"
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Analyze frontend first-screen capture")
    parser.add_argument("--capture", required=True)
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args(argv)
    capture = json.loads(Path(args.capture).read_text(encoding="utf-8"))
    analysis = analyze_first_screen(capture)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "frontend_raw.json").write_text(
        json.dumps(capture, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (output_dir / "frontend_summary.json").write_text(
        json.dumps(analysis, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(analysis, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if analysis["status"] == "pass" else 4


if __name__ == "__main__":
    raise SystemExit(main())
