# Synthetic deterministic fixtures

The generator is implemented in `benchmarks/generator.py` so it can stream
large stages without materializing datasets on disk.  Every ID, text block and
Float32 vector is a pure function of `(seed, stage, kind, index)`.

- Default base seed: `20261225` (override with `--seed`).
- `smoke`: 24 docs / 120 chunks / 80 nodes / 320 edges / 120 vectors × 4096.
- `small`: 762 docs / 821 chunks / 1520 nodes / 1632 edges / 821 vectors × 4096
  (same order of magnitude as the reviewed real library).
- `medium`: 2000 docs / 10000 chunks / 10000 nodes / 10737 edges / 10000
  vectors × 4096.
- `large` (not run): 50000 docs / 500000 chunks / 200000 nodes / 1000000 edges
  / 500000 vectors × 4096.
- `full` (dry-run only): 200000 docs / 2000000 chunks / 1000000 nodes /
  10000000 edges / 3000000 vectors × 4096.

All text is synthetic ASCII placeholder content, never real user data.  No
paid model is called.  Random vectors are used only for deterministic
performance/exactness checks, never as retrieval-quality evidence.
