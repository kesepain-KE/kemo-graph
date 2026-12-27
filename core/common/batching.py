"""Small standard-library batching helpers shared by storage and ingest."""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from itertools import islice


def batched(values: Iterable, n: int) -> Iterator[tuple]:
    """Yield successive tuples of at most ``n`` items from ``values``.

    This is the Python 3.10-compatible equivalent of ``itertools.batched``:
    it accepts any iterable, leaves a final short batch intact, and rejects
    non-positive batch sizes.
    """
    if n < 1:
        raise ValueError("n must be at least one")

    def batches():
        iterator = iter(values)
        while batch := tuple(islice(iterator, n)):
            yield batch

    return batches()
