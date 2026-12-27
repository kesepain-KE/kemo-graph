"""群摘要按整图规划、一次发布；模型不占用仓储连接。"""
from dataclasses import replace
from threading import Event

import pytest

from core.maintenance import heavy_groups as groups
from core.maintenance.control import Cancelled
from core.storage.contracts.repository import RevisionChanged, StorageError
from test_heavy_organize import Factory, REV, edge, node


def graph(pairs=("ab", "bc", "cd", "ef"), ids="abcdef", batch=2):
    edges = [edge(f"e{i:03}", a, b) for i, (a, b) in enumerate(pairs)]
    return Factory([node(i) for i in reversed(ids)], reversed(edges), batch=batch)


def run(f, refresh=None, cancel=None):
    if refresh is None:
        def refresh(*args):
            pytest.fail("不应补向量")
    return groups.summarize_groups(f, f.ctx, REV, f.budget, refresh_page=refresh, cancel=cancel)


def test_pages_components_prompt_and_commit(monkeypatch):
    f = graph()
    calls = []

    def chat(system, user, *, settings):
        assert not f.busy and not f.calls and settings is f.ctx.settings
        assert system == ("你是知识图谱群组总结助手。根据给出的节点摘要和关系，"
                          "用 2~3 句话总结该群组的核心主题和关键关系。"
                          "要求：简洁、专业，只输出一段中文总结，不要额外解释。")
        assert user == ("节点（4 个）：\n- a: 摘要a\n- b: 摘要b\n- c: 摘要c\n- d: 摘要d"
                        "\n\n关系（3 条）：\n- a -[相关]-> b\n- b -[相关]-> c\n- c -[相关]-> d"
                        "\n\n请为该群组生成一段总结。")
        return " 摘要 "

    def refresh(kind, ids, rev, budget):
        assert not f.busy and f.calls[-1] == "publish" and rev == f.rev != REV
        calls.append((kind, ids))
        return rev

    monkeypatch.setattr(groups.runtime, "chat", chat)
    result = run(f, refresh)
    assert result.ok and not result.warnings
    assert result.counts.values == dict(components=2, qualified=1, groups=1, llm_calls=1)
    assert f.pages == [("nodes", 0), ("nodes", 2), ("nodes", 4)] + [("edges", 0), ("edges", 2)] * 2
    assert f.calls == ["write", "invalidate", ("community_embeddings", ("old",)), "group", "publish"]
    (row, ids), = f.groups
    assert ids == tuple("abcd") and row.node_count == 4 and row.edge_count == 3
    assert row.summary == "摘要" and row.created_at == row.updated_at
    assert calls == [("community_embeddings", (row.group_id,))]


@pytest.mark.parametrize("pairs", [(), ("ab",), ("ab", "bc"), ("ab", "bc", "ca"),
                                    ("ab", "ac", "ad"), ("ab", "bc", "cd", "da")])
def test_unqualified_removes_old_groups_without_chat(pairs, monkeypatch):
    f = graph(pairs, "abcd", 1)
    monkeypatch.setattr(groups.runtime, "chat", lambda *a, **kw: pytest.fail("unexpected LLM"))
    result = run(f)
    assert result.ok and result.counts.values["groups"] == result.counts.values["llm_calls"] == 0
    assert f.calls == ["write", "invalidate", ("community_embeddings", ("old",)), "publish"]


def test_large_prompt_uses_totals_and_sorted_samples(monkeypatch):
    ids = "abcdefghijklmnopqrstuvwxyz0123456"
    f = graph(tuple(zip(ids, ids[1:])), ids)

    def chat(system, user, **kwargs):
        assert "节点（33 个）" in user and "关系（32 条）" in user
        assert user.count(": 摘要") == 20 and user.count("-[相关]->") == 30
        assert "- 0: 摘要0" in user and "- z: 摘要z" not in user
        assert "- 3 -[相关]-> 4" in user and "- 4 -[相关]-> 5" not in user
        return "大群"

    monkeypatch.setattr(groups.runtime, "chat", chat)
    result = run(f, lambda *a: f.rev)
    assert result.ok and not result.warnings and f.groups[0][0].edge_count == 32


def two_groups():
    return graph(("ab", "ef", "bc", "fg", "cd", "gh"), "abcdefgh", 1)


def test_refresh_chains_revisions(monkeypatch):
    f = two_groups()
    monkeypatch.setattr(groups.runtime, "chat", lambda *a, **kw: "群")
    calls = []

    def refresh(kind, ids, rev, budget):
        calls.append((ids, rev))
        return replace(rev, vector=rev.vector + 1)

    result = run(f, refresh)
    assert result.ok and not result.warnings and result.counts.values["groups"] == 2
    assert calls == [((f.groups[0][0].group_id,), f.rev),
                     ((f.groups[1][0].group_id,), replace(f.rev, vector=REV.vector + 1))]
    assert f.calls.count("publish") == 1


@pytest.mark.parametrize("error", [RuntimeError("上游"), RevisionChanged(REV, None), Cancelled()])
def test_post_commit_embedding_error(monkeypatch, error):
    f = graph()
    monkeypatch.setattr(groups.runtime, "chat", lambda *a, **kw: "群")

    def refresh(*args):
        raise error

    if type(error) is RuntimeError:
        result = run(f, refresh)
        assert result.ok and result.warnings == ("embedding_dirty",)
    else:
        with pytest.raises(type(error)):
            run(f, refresh)
    assert len(f.groups) == 1 and f.calls[-1] == "publish"


@pytest.mark.parametrize("failure,error", [("empty", StorageError), ("provider", ValueError),
                                            ("drift", RevisionChanged), ("cancel", Cancelled)])
def test_second_summary_failure_no_partial_write(monkeypatch, failure, error):
    f = two_groups()
    cancel = Event()
    calls = []

    def chat(system, user, **kwargs):
        assert not f.busy
        calls.append(user)
        if len(calls) == 2:
            if failure == "empty":
                return "  "
            if failure == "provider":
                raise ValueError("上游失败")
            if failure == "cancel":
                cancel.set()
            if failure == "drift":
                f.rev = replace(REV, graph=101)
        return "群"

    monkeypatch.setattr(groups.runtime, "chat", chat)
    with pytest.raises(error):
        run(f, cancel=cancel)
    assert len(calls) == 2 and not f.calls and not f.groups
