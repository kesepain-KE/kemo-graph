"""Heavy UoW 离线契约；不启动 PostgreSQL。"""
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from core.storage.contracts import Revisions, StorageError
from core.storage.heavy_repository.common import batched, check_expected, remaining
from core.storage.heavy_repository.unit_of_work import HeavySourceSnapshot, HeavySourceWrite


def test_expected_revision_and_batches():
    rev = Revisions("s", 1, 2, 3, 4)
    check_expected(rev, rev)
    assert list(batched(range(3), 2)) == [(0, 1), (2,)]
    with pytest.raises(Exception):
        check_expected(Revisions("s", 0, 2, 3, 4), rev)


def test_write_publish_and_savepoint_marker():
    class S:
        def __init__(self): self.published = False; self.calls = []
        def check(self, write=False): self.calls.append(write)
        def savepoint(self):
            class C:
                def __enter__(self): return None
                def __exit__(self, *a): return False
            return C()
    s = S()
    tx = HeavySourceWrite.__new__(HeavySourceWrite)
    object.__setattr__(tx, "_session", s)
    tx.publish()
    assert s.published and s.calls == [True]


def test_snapshot_dto_is_explicit():
    assert tuple(HeavySourceSnapshot.__dataclass_fields__) == ("pin", "sources")
