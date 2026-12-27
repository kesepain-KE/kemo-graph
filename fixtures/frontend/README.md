# Frontend first-screen capture format

`benchmarks.frontend` analyzes a network capture JSON with
`format_version: kemo-bench-frontend-capture-v1`.

Required fields:

- `full_graph.nodes` and `full_graph.edges`: totals of the complete graph.
- `requests[]`: at least one request with `phase: "first_screen"` (default if
  omitted). Each request may carry `graph_nodes`, `graph_edges`, `bytes`,
  `decoded_bytes`, `duration_ms`, and `contains_full_graph`.

The gate fails if any first-screen request contains the full graph, has
`graph_nodes >= full_graph.nodes` / `graph_edges >= full_graph.edges`, or the
first-screen totals reach the full graph counts. The included captures are
synthetic analyzer fixtures, **not** real browser recordings; a real gate
requires a browser network capture of the Web entry (including response
headers/compression) and remains `not_run` until then.
