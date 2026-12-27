# Labeled quality fixture format

`quality_smoke.json` is a synthetic **metric-calculation fixture**, not a real
retrieval corpus and not evidence of semantic retrieval quality.

## Dataset JSON

```json
{
  "format_version": "kemo-bench-quality-v1",
  "dataset_id": "stable-id",
  "description": "optional",
  "k": 10,
  "gain": "exponential",
  "queries": [
    {
      "query_id": "q1",
      "query_text": "optional fixed query text",
      "judgments": [
        {"doc_id": "d1", "grade": 3},
        {"doc_id": "d2", "grade": 1}
      ]
    }
  ]
}
```

- `format_version` must be `kemo-bench-quality-v1`.
- `k` is the cutoff (default 10); `gain` is `exponential` (`2^grade - 1`) or
  `linear` (`grade`).
- `query_id` and `doc_id` must be unique within their scope; grades are
  non-negative integers and each query must have at least one `grade > 0`.
- Recall@10 uses binary relevance (`grade > 0`); NDCG@10 uses graded gains
  and `log2(rank + 1)` discount.

## Rankings JSON

```json
{
  "format_version": "kemo-bench-quality-v1",
  "system": "system-name",
  "rankings": [
    {"query_id": "q1", "results": ["d1", "d2", "d3"]}
  ]
}
```

Every dataset query must have exactly one ranking.  Statistical comparison
configuration (`fixtures/config/quality.example.json`) requires `alpha`,
`non_inferiority_margin` and `method`; null/missing values produce
`pending_confirmation` and no significance claim.
