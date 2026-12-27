"""显式图维护共用的短快照、取消检查与群失效。"""
from __future__ import annotations

from dataclasses import dataclass
from threading import Event

from core.maintenance.control import Cancelled, Control
from core.storage.contracts.repository import Window


@dataclass(frozen=True)
class GraphBudget:
    control: Control
    cancel: Event | None

    @property
    def deadline(self):
        return self.control.deadline

    def check(self):
        self.control.check()
        if self.cancel is not None and self.cancel.is_set():
            raise Cancelled("维护已取消")


def raw_rows(factory, rev, budget, limit, *, edges=False):
    after = None
    while True:
        budget.check()
        # Heavy 图仓储的单页上限是 100，不是 maintenance.batch_documents 的上限。
        window = Window(limit=min(limit, 100), after=after)
        with factory.snapshot(expected=rev, deadline=budget.deadline) as read:
            page = (read.graph.page_edges(window, "raw") if edges
                    else read.graph.page_nodes(window, "id", "raw"))
        budget.check()
        yield from page.items
        if not page.more:
            return
        after = page.after


def invalidate_groups(tx):
    deleted = tx.graph.invalidate_groups()
    if deleted.groups:
        tx.rag.remove_owners("community_embeddings", deleted.groups)
