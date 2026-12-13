"""Linear-native adapter: epic = Linear Project, edges = native blocks relations.

Provider-derived statuses only — DONE/BLOCKED/IN_REVIEW/TODO/QUEUED —
mirroring the GitHub adapter's contract: READY is graph-derived by callers and
IN_PROGRESS/FAILED are kew-run-derived, never a provider fact. Canceled issues
map to BLOCKED (fails closed: a canceled dependency must never read as
satisfied).

All queries pass ``includeArchived: true`` — Linear auto-archives completed
issues, and an archived-but-completed dependency is satisfied, not dangling.

Relations are fetched in a separate aliased by-UUID batch, NOT nested under
the project query: the live API returns empty relations/inverseRelations from
the project-nested and identifier-shorthand projections even when the relation
exists — only ``issue(id: <UUID>)`` resolves them reliably.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from kew.graph.build import build_graph
from kew.graph.domain import Edge, Graph, Node, NodeStatus
from kew.graph.port import DependencySource
from kew.linear.client import LinearApiError, LinearClient

if TYPE_CHECKING:
    from kew.run_store import RunStore

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _utcnow() -> datetime:
    return datetime.now(UTC)


_PROJECTS_QUERY = """
query Projects($name: String!) {
  projects(filter: { name: { eq: $name } }, first: 5, includeArchived: true) {
    nodes { id name }
  }
}
"""

_ISSUES_QUERY = """
query ProjectIssues($projectId: String!, $after: String) {
  project(id: $projectId) {
    issues(first: 50, after: $after, includeArchived: true) {
      nodes {
        id
        identifier
        title
        url
        state { name type }
        labels(first: 50) { nodes { name } }
        children(first: 50, includeArchived: true) {
          nodes { identifier }
          pageInfo { hasNextPage endCursor }
        }
      }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

_RELATIONS_FRAGMENT = """{
  identifier
  relations(first: 15) { nodes { type relatedIssue { identifier } } }
  inverseRelations(first: 15) { nodes { type issue { identifier } } }
}"""

_RELATIONS_BATCH_SIZE = 20

_UUID_RE = re.compile(r"^[0-9a-fA-F][0-9a-fA-F-]{7,40}$")

_ISSUE_STATUS_QUERY = """
query IssueStatus($id: String!) {
  issue(id: $id) {
    identifier
    state { name type }
  }
}
"""

_MEMBER_QUERY = """
query Members($name: String!) {
  users(filter: { name: { eq: $name } }, first: 5) {
    nodes { id name }
  }
}
"""

_LABEL_QUERY = """
query IssueLabelByName($name: String!) {
  issueLabels(filter: { name: { eq: $name } }, first: 5) {
    nodes { id name }
  }
}
"""

_DELEGATED_QUERY = """
query Delegated($assigneeId: ID!, $label: String!, $after: String) {
  issues(
    filter: {
      or: [
        { assignee: { id: { eq: $assigneeId } } }
        { labels: { some: { name: { eq: $label } } } }
      ]
    }
    first: 50
    after: $after
    includeArchived: false
  ) {
    nodes { identifier }
    pageInfo { hasNextPage endCursor }
  }
}
"""

_LINEAR_EPIC_LABEL = "kew"
_LINEAR_READY_LABEL = "kew:ready"


def is_linear_epic_admitted(
    state: dict[str, Any],
    labels: set[str] | frozenset[str],
    *,
    project_id: str | None,
) -> bool:
    """Return whether a live Linear item belongs to the epic rail.

    Two explicit markers and an unstarted state are required before the item
    owns the epic rail.
    """
    return (
        bool(project_id)
        and str(state.get("type", "")) == "unstarted"
        and {_LINEAR_EPIC_LABEL, _LINEAR_READY_LABEL}.issubset(labels)
    )


@dataclass(frozen=True)
class LinearContainer:
    """Bounded diagnostic metadata for a non-dispatchable parent issue."""

    id: str
    title: str
    url: str | None
    child_ids: tuple[str, ...]
    children_truncated: bool


def linear_admission_status(
    state: dict[str, Any], labels: set[str] | frozenset[str]
) -> NodeStatus:
    """Return the provider-neutral admission fact for one Linear issue.

    Unknown or non-dispatchable workflow states fail closed
    to QUEUED; terminal states return TODO as an irrelevant sentinel because
    their ordinary terminal status takes precedence.
    """
    stype = str(state.get("type", ""))
    if stype in {"completed", "canceled"}:
        return NodeStatus.TODO
    if is_linear_epic_admitted(state, labels, project_id="project"):
        return NodeStatus.TODO
    return NodeStatus.QUEUED


class LinearSource:
    def __init__(
        self, client: LinearClient, in_review_state: str = "In Review"
    ) -> None:
        self._client = client
        self._in_review_state = in_review_state
        self._relations: dict[str, dict[str, Any]] = {}
        self.excluded_containers: dict[str, LinearContainer] = {}

    def list_epic_nodes(self, epic_ref: str) -> list[Node]:
        self.excluded_containers = {}
        projects = self._client.execute(_PROJECTS_QUERY, {"name": epic_ref})[
            "projects"
        ]["nodes"]
        if not projects:
            raise RuntimeError(f"No Linear project named {epic_ref!r}.")
        if len(projects) > 1:
            raise RuntimeError(
                f"Ambiguous epic ref {epic_ref!r}: "
                f"{len(projects)} Linear projects match."
            )
        project_id = projects[0]["id"]

        nodes: list[Node] = []
        uuids: dict[str, str] = {}
        after: str | None = None
        while True:
            page = self._client.execute(
                _ISSUES_QUERY, {"projectId": project_id, "after": after}
            )["project"]["issues"]
            for it in page["nodes"]:
                identifier = it["identifier"]
                container = self._container_from_issue(it)
                if container is not None:
                    self.excluded_containers[identifier] = container
                    continue
                uuids[identifier] = it["id"]
                labels = self._labels_of(it)
                nodes.append(
                    Node(
                        id=identifier,
                        title=it.get("title", ""),
                        status=self._status_from_state(
                            it.get("state") or {}, labels=labels
                        ),
                        epic_ref=epic_ref,
                        url=it.get("url"),
                    )
                )
            info = page["pageInfo"]
            if not info.get("hasNextPage"):
                break
            after = info.get("endCursor")

        self._relations = self._fetch_relations(uuids)
        return nodes

    def _fetch_relations(self, uuids: dict[str, str]) -> dict[str, dict[str, Any]]:
        """Batch-fetch relations via aliased issue(id: <UUID>) lookups."""
        out: dict[str, dict[str, Any]] = {}
        items = list(uuids.items())
        for start in range(0, len(items), _RELATIONS_BATCH_SIZE):
            chunk = items[start : start + _RELATIONS_BATCH_SIZE]
            parts = []
            for i, (_ident, uuid) in enumerate(chunk):
                if not _UUID_RE.fullmatch(uuid):
                    raise RuntimeError(f"Unexpected issue id from Linear: {uuid!r}")
                parts.append(f'i{i}: issue(id: "{uuid}") {_RELATIONS_FRAGMENT}')
            query = "query RelationsBatch {\n" + "\n".join(parts) + "\n}"
            data = self._client.execute(query)  # nosemgrep
            for i in range(len(chunk)):
                issue = data.get(f"i{i}")
                if issue is None:
                    continue
                out[issue["identifier"]] = {
                    "relations": issue.get("relations", {}).get("nodes", []),
                    "inverse": issue.get("inverseRelations", {}).get("nodes", []),
                }
        return out

    def list_edges(self, nodes: list[Node]) -> list[Edge]:
        edges: list[Edge] = []
        seen: set[tuple[str, str]] = set()
        excluded_ids = set(self.excluded_containers)

        def add(src: str, dst: str) -> None:
            if src in excluded_ids or dst in excluded_ids:
                return
            if (src, dst) not in seen:
                seen.add((src, dst))
                edges.append(Edge(src=src, dst=dst))

        for n in nodes:
            if n.id not in self._relations:
                raise RuntimeError(
                    f"list_edges: no cached relations for node {n.id!r}; call "
                    "list_epic_nodes for this epic before list_edges."
                )
            rel = self._relations[n.id]
            for r in rel["relations"]:
                if r.get("type") == "blocks" and r.get("relatedIssue"):
                    add(n.id, r["relatedIssue"]["identifier"])
            for r in rel["inverse"]:
                if r.get("type") == "blocks" and r.get("issue"):
                    add(r["issue"]["identifier"], n.id)
        return edges

    def status_of(self, node_id: str) -> NodeStatus | None:
        try:
            issue = self._client.execute(_ISSUE_STATUS_QUERY, {"id": node_id})["issue"]
        except LinearApiError as exc:
            if exc.not_found:
                return None
            raise
        if issue is None:
            return None
        return self._status_from_state(issue.get("state") or {}, admission=False)

    def resolve_member_id(self, name: str) -> str:
        """Resolve a Linear member name to its member id (KEW_MEMBER_ID).

        Raises on no match / ambiguous match so a misconfigured seat name fails
        loud rather than silently claiming nothing.
        """
        users = self._client.execute(_MEMBER_QUERY, {"name": name})["users"]["nodes"]
        if not users:
            raise RuntimeError(f"No Linear member named {name!r}.")
        if len(users) > 1:
            raise RuntimeError(
                f"Ambiguous member name {name!r}: {len(users)} Linear members match."
            )
        return str(users[0]["id"])

    def resolve_label_id(self, name: str) -> str | None:
        """Resolve the delegation trigger label name to its UUID, or None.

        Returns None on a missing or ambiguous name so the watcher falls back to
        the conservative assignee-only local filter rather than mis-deciding a
        real delegation.
        """
        nodes = self._client.execute(_LABEL_QUERY, {"name": name})["issueLabels"][
            "nodes"
        ]
        if len(nodes) != 1:
            return None
        return str(nodes[0]["id"])

    def list_delegated(self, assignee_id: str, label: str) -> list[str]:
        """Poll floor for the delegation watcher: issues currently
        delegated to kew (assignee id OR the configured label).

        Returns canonical Linear identifiers. Assignee/label filtering happens
        server-side; actionable-state filtering is recognition's job.
        """
        ids: list[str] = []
        after: str | None = None
        while True:
            page = self._client.execute(
                _DELEGATED_QUERY,
                {"assigneeId": assignee_id, "label": label, "after": after},
            )["issues"]
            for it in page["nodes"]:
                ids.append(it["identifier"])
            info = page["pageInfo"]
            if not info.get("hasNextPage"):
                break
            after = info.get("endCursor")
        return ids

    @staticmethod
    def _labels_of(issue: dict[str, Any]) -> frozenset[str]:
        nodes = (issue.get("labels") or {}).get("nodes") or []
        return frozenset(
            label.get("name", "")
            for label in nodes
            if isinstance(label, dict) and label.get("name")
        )

    @staticmethod
    def _container_from_issue(issue: dict[str, Any]) -> LinearContainer | None:
        """Return explicit bounded hierarchy metadata for a parent issue.

        A non-empty ``children`` connection is the provider fact that an issue
        is an organizer/container.
        """
        children = issue.get("children") or {}
        child_nodes = children.get("nodes") or []
        page_info = children.get("pageInfo") or {}
        if not child_nodes and not page_info.get("hasNextPage"):
            return None
        child_ids = tuple(
            str(child.get("identifier"))
            for child in child_nodes
            if isinstance(child, dict) and child.get("identifier")
        )
        return LinearContainer(
            id=str(issue["identifier"]),
            title=str(issue.get("title", "")),
            url=issue.get("url"),
            child_ids=child_ids,
            children_truncated=bool(page_info.get("hasNextPage")),
        )

    def _status_from_state(
        self,
        state: dict[str, Any],
        *,
        labels: set[str] | frozenset[str] = frozenset(),
        admission: bool = True,
    ) -> NodeStatus:
        stype = str(state.get("type", ""))
        if stype == "completed":
            return NodeStatus.DONE
        if stype == "canceled":
            return NodeStatus.BLOCKED
        if stype == "started" and state.get("name") == self._in_review_state:
            return NodeStatus.IN_REVIEW
        if not admission:
            return NodeStatus.TODO
        return linear_admission_status(state, labels)


def _graph_to_json(graph: Graph) -> str:
    """Serialize a provider Graph for the epic_graph_cache."""
    return json.dumps(
        {
            "nodes": [
                {
                    "id": n.id,
                    "title": n.title,
                    "status": n.status.value,
                    "epic_ref": n.epic_ref,
                    "url": n.url,
                    "external": n.external,
                }
                for n in graph.nodes.values()
            ],
            "edges": [[e.src, e.dst] for e in graph.edges],
        },
        sort_keys=True,
    )


def _graph_from_json(raw: str) -> Graph:
    data = json.loads(raw)
    nodes = [
        Node(
            id=n["id"],
            title=n["title"],
            status=NodeStatus(n["status"]),
            epic_ref=n["epic_ref"],
            url=n.get("url"),
            external=n.get("external", False),
        )
        for n in data["nodes"]
    ]
    edges = [Edge(src=src, dst=dst) for src, dst in data["edges"]]
    return Graph(nodes, edges)


class ReconcilingSource(DependencySource):
    """Wraps a DependencySource so the expensive provider fetch runs only when
    ``tracker_events`` show something changed or a reconcile window has elapsed.

    On a cache hit the whole cached graph — epic nodes, resolved external
    boundary nodes, and edges — is served from memory, so ``list_edges`` and
    ``status_of`` issue no further calls.
    """

    def __init__(
        self,
        inner: DependencySource,
        *,
        store: RunStore,
        reconcile_interval_seconds: int,
        source: str = "linear",
        clock: Callable[[], datetime] = _utcnow,
        webhook_liveness_seconds: int | None = None,
    ) -> None:
        self._inner = inner
        self._store = store
        self._reconcile_interval_seconds = reconcile_interval_seconds
        self._source = source
        self._clock = clock
        self._webhook_liveness_seconds = (
            max(reconcile_interval_seconds * 2, 3600)
            if webhook_liveness_seconds is None
            else webhook_liveness_seconds
        )
        self._graph: Graph | None = None

    def list_epic_nodes(self, epic_ref: str) -> list[Node]:
        self._graph = self._resolve_graph(epic_ref)
        return [n for n in self._graph.nodes.values() if not n.external]

    def list_edges(self, nodes: list[Node]) -> list[Edge]:
        if self._graph is None:
            raise RuntimeError(
                "list_edges: no resolved graph; call list_epic_nodes first."
            )
        return list(self._graph.edges)

    def status_of(self, node_id: str) -> NodeStatus | None:
        if self._graph is None:
            return self._inner.status_of(node_id)
        node = self._graph.nodes.get(node_id)
        return node.status if node is not None else None

    def _resolve_graph(self, epic_ref: str) -> Graph:
        cached = self._store.get_epic_graph_cache(epic_ref)
        if cached is not None and self._can_reuse(cached[0]):
            return _graph_from_json(cached[1])
        fetched_at = self._clock()
        graph = build_graph(self._inner, epic_ref)
        self._store.put_epic_graph_cache(
            epic_ref, self._source, fetched_at, _graph_to_json(graph)
        )
        return graph

    def _can_reuse(self, fetched_at: datetime) -> bool:
        if self._reconcile_interval_seconds <= 0:
            return False
        now = self._clock()
        liveness_cutoff = now - timedelta(seconds=self._webhook_liveness_seconds)
        if not self._store.has_tracker_events_since(
            liveness_cutoff, source=self._source
        ):
            return False
        if now - fetched_at >= timedelta(seconds=self._reconcile_interval_seconds):
            return False
        return not self._store.has_tracker_events_since(fetched_at, source=self._source)
