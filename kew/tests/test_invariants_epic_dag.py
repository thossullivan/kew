"""Zero-mock Layer 2 Hypothesis invariants for Epic DAG validation and topology."""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from kew.graph.domain import Edge, Graph, Node, NodeStatus
from kew.graph.validate import validate


def _dag_strategy() -> st.SearchStrategy[tuple[list[Node], list[Edge]]]:
    """Generate random acyclic graphs where edges only point from lower to higher id."""

    @st.composite
    def _build(draw: st.DrawFn) -> tuple[list[Node], list[Edge]]:
        n = draw(st.integers(min_value=1, max_value=14))
        ids = [f"N{i:02d}" for i in range(n)]
        statuses = list(NodeStatus)
        nodes = [
            Node(
                id=nid,
                title=f"Node {nid}",
                status=draw(st.sampled_from(statuses)),
                epic_ref="epic:test",
            )
            for nid in ids
        ]
        pairs = [(ids[i], ids[j]) for i in range(n) for j in range(i + 1, n)]
        chosen = draw(
            st.lists(
                st.sampled_from(pairs) if pairs else st.nothing(),
                max_size=min(len(pairs), 25),
            )
        )
        edges = [Edge(src=u, dst=v) for u, v in chosen]
        return nodes, edges

    return _build()


@settings(max_examples=100, deadline=None)
@given(data=_dag_strategy())
def test_acyclic_graph_validates_with_strict_topological_levels(
    data: tuple[list[Node], list[Edge]],
) -> None:
    """Every valid DAG has ok=True, partitions all nodes, and orders every edge."""
    nodes, edges = data
    graph = Graph(nodes, edges)
    report = validate(graph)

    assert report.ok is True
    assert report.cycles == []
    assert report.self_edges == []
    assert report.dangling == []

    level_of = {nid: idx for idx, level in enumerate(report.levels) for nid in level}
    assert set(level_of.keys()) == set(graph.nodes.keys())
    for edge in graph.edges:
        assert level_of[edge.src] < level_of[edge.dst]


@settings(max_examples=80, deadline=None)
@given(
    n=st.integers(min_value=2, max_value=10),
    cycle_len=st.integers(min_value=2, max_value=10),
)
def test_any_directed_cycle_is_rejected_loudly(n: int, cycle_len: int) -> None:
    """Adding a directed cycle of length >= 2 always fails validation with ok=False."""
    k = min(n, cycle_len)
    ids = [f"N{i:02d}" for i in range(n)]
    nodes = [
        Node(id=nid, title=nid, status=NodeStatus.TODO, epic_ref="epic:cyc")
        for nid in ids
    ]
    cycle_edges = [Edge(src=ids[i], dst=ids[(i + 1) % k]) for i in range(k)]
    graph = Graph(nodes, cycle_edges)
    report = validate(graph)

    assert report.ok is False
    assert len(report.cycles) >= 1
    assert report.levels == []


@settings(max_examples=60, deadline=None)
@given(
    n=st.integers(min_value=1, max_value=10),
    self_idx=st.integers(min_value=0, max_value=9),
)
def test_self_edge_is_recorded_and_rejected(n: int, self_idx: int) -> None:
    """A self-dependency is stripped from edges, recorded in self_edges, and fails."""
    ids = [f"N{i:02d}" for i in range(n)]
    target = ids[self_idx % n]
    nodes = [
        Node(id=nid, title=nid, status=NodeStatus.TODO, epic_ref="epic:self")
        for nid in ids
    ]
    graph = Graph(nodes, [Edge(src=target, dst=target)])
    report = validate(graph)

    assert target in graph.self_edges
    assert report.ok is False
    assert target in report.self_edges


@settings(max_examples=80, deadline=None)
@given(data=_dag_strategy())
def test_transitive_dependents_matches_edge_reachability(
    data: tuple[list[Node], list[Edge]],
) -> None:
    """Every edge target is in its source's transitive dependents, and no self-loops."""
    nodes, edges = data
    graph = Graph(nodes, edges)
    for edge in graph.edges:
        deps = graph.transitive_dependents(edge.src)
        assert edge.dst in deps
        assert edge.src not in deps
    assert set(graph.roots()).issubset(graph.nodes)
    assert set(graph.leaves()).issubset(graph.nodes)
