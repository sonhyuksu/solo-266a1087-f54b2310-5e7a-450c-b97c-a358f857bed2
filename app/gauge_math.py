"""Difference-constraint arithmetic for gauge comparisons.

Each re-measurement ticket states that the second gauge's reading minus the
first gauge's reading lies in ``[reading_diff - tolerance, reading_diff +
tolerance]``.  Writing ``d[g]`` for gauge ``g``'s (fixed) deviation, a ticket
from ``A`` to ``B`` contributes two difference constraints::

    d[B] - d[A] <= reading_diff + tolerance
    d[A] - d[B] <= tolerance - reading_diff

The constraint graph has one directed edge per constraint.  The tightest
implied upper bound on ``d[B] - d[A]`` is the shortest path distance from ``A``
to ``B``; the tightest lower bound is minus the shortest path distance from
``B`` to ``A``.  A negative cycle means the constraints are infeasible, and the
cycle is exactly a set of tickets whose measurements contradict one another.

All arithmetic is integer micrometres.  The module is pure: it neither reads
nor writes storage.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass


@dataclass(frozen=True)
class Ticket:
    """One usable re-measurement ticket, in the units of the constraint graph."""

    ticket_no: str
    serial_number: str
    measured_on: str
    first_gauge: str
    second_gauge: str
    reading_diff: int
    tolerance: int


@dataclass(frozen=True)
class Edge:
    """A directed constraint ``d[to] - d[from] <= weight`` backed by a ticket."""

    source: str
    target: str
    weight: int
    ticket_no: str


@dataclass(frozen=True)
class Conflict:
    """A concrete negative cycle: gauges in order and the tickets along it."""

    gauges: tuple[str, ...]
    tickets: tuple[str, ...]
    edges: tuple[Edge, ...]
    total_weight: int


@dataclass(frozen=True)
class PairEvaluation:
    """Outcome of comparing two gauges over a set of usable tickets."""

    connected: bool
    feasible: bool
    gauges: tuple[str, ...]
    tickets: tuple[str, ...]
    conflict: Conflict | None
    lower_bound: int | None
    upper_bound: int | None
    mergeable: bool | None


def _constraint_edges(tickets: tuple[Ticket, ...]) -> list[Edge]:
    """Build one edge per constraint, keeping the tightest parallel edge.

    For a fixed ordered pair of gauges only the smallest weight can ever matter
    for shortest paths or negative cycles.  Ties are broken by ticket number so
    that the reported conflict cycle is deterministic.
    """

    best: dict[tuple[str, str], Edge] = {}
    for ticket in tickets:
        first = ticket.first_gauge
        second = ticket.second_gauge
        for edge in (
            # d[second] - d[first] <= reading_diff + tolerance
            Edge(first, second, ticket.reading_diff + ticket.tolerance, ticket.ticket_no),
            # d[first] - d[second] <= tolerance - reading_diff
            Edge(second, first, ticket.tolerance - ticket.reading_diff, ticket.ticket_no),
        ):
            key = (edge.source, edge.target)
            previous = best.get(key)
            if previous is None or (edge.weight, edge.ticket_no) < (
                previous.weight,
                previous.ticket_no,
            ):
                best[key] = edge
    return [best[key] for key in sorted(best)]


def _component(tickets: tuple[Ticket, ...], start: str) -> set[str]:
    """Undirected gauges reachable from ``start`` through any usable ticket."""

    neighbours: dict[str, set[str]] = defaultdict(set)
    for ticket in tickets:
        neighbours[ticket.first_gauge].add(ticket.second_gauge)
        neighbours[ticket.second_gauge].add(ticket.first_gauge)

    if start not in neighbours:
        return {start}
    seen = {start}
    stack = [start]
    while stack:
        gauge = stack.pop()
        for neighbour in neighbours[gauge]:
            if neighbour not in seen:
                seen.add(neighbour)
                stack.append(neighbour)
    return seen


def _shortest_path(
    nodes: tuple[str, ...],
    edges: list[Edge],
    source: str,
    target: str,
) -> int | None:
    """Bellman-Ford shortest path; ``None`` when the target is unreachable."""

    infinity = None
    distance: dict[str, int | None] = {node: infinity for node in nodes}
    distance[source] = 0
    for _ in range(max(len(nodes) - 1, 0)):
        changed = False
        for edge in edges:
            base = distance[edge.source]
            if base is None:
                continue
            candidate = base + edge.weight
            current = distance[edge.target]
            if current is None or candidate < current:
                distance[edge.target] = candidate
                changed = True
        if not changed:
            break
    return distance[target]


def _find_negative_cycle(nodes: tuple[str, ...], edges: list[Edge]) -> Conflict | None:
    """Return one simple negative cycle, or ``None`` if the component is feasible.

    Bellman-Ford with every distance starting at zero (a zero-weight
    super-source) finds a negative cycle anywhere in the component.  If the
    final relaxation pass still improves an edge, walking predecessors from the
    improved node first steps back far enough to land inside a cycle, then
    extracts the simple cycle.  This avoids the unreliable next-hop
    reconstruction of Floyd-Warshall in the presence of negative cycles.
    """

    if not edges:
        return None

    distance: dict[str, int] = {node: 0 for node in nodes}
    predecessor: dict[str, Edge | None] = {node: None for node in nodes}
    affected: str | None = None

    for _ in range(len(nodes)):
        affected = None
        for edge in edges:
            candidate = distance[edge.source] + edge.weight
            if candidate < distance[edge.target]:
                distance[edge.target] = candidate
                predecessor[edge.target] = edge
                affected = edge.target
        if affected is None:
            return None

    if affected is None:  # pragma: no cover - defensive
        return None

    # Step back inside the cycle: a predecessor walk of length |nodes| cannot
    # still be on a tail that feeds into it.
    cursor = affected
    for _ in range(len(nodes)):
        edge = predecessor[cursor]
        if edge is None:  # pragma: no cover - defensive
            return None
        cursor = edge.source

    # Collect predecessor edges until a vertex repeats; the edges recorded from
    # that vertex's first sighting form a simple cycle.
    walked: list[Edge] = []
    first_seen: dict[str, int] = {}
    while cursor not in first_seen:
        first_seen[cursor] = len(walked)
        edge = predecessor[cursor]
        if edge is None:  # pragma: no cover - defensive
            return None
        walked.append(edge)
        cursor = edge.source

    cycle = list(reversed(walked[first_seen[cursor] :]))
    total = sum(edge.weight for edge in cycle)
    if total >= 0:  # pragma: no cover - defensive; BF asserted a negative cycle
        return None

    gauges = [cycle[0].source]
    for edge in cycle:
        gauges.append(edge.target)
    tickets: list[str] = []
    for edge in cycle:
        if edge.ticket_no not in tickets:
            tickets.append(edge.ticket_no)
    return Conflict(
        gauges=tuple(gauges),
        tickets=tuple(tickets),
        edges=tuple(cycle),
        total_weight=total,
    )


def evaluate_pair(
    tickets: tuple[Ticket, ...],
    first_gauge: str,
    second_gauge: str,
    max_abs_deviation: int,
) -> PairEvaluation:
    """Compare two gauges using every usable ticket in their connected group."""

    nodes = _component(tickets, first_gauge)
    connected = second_gauge in nodes

    all_gauges = tuple(sorted(nodes))
    if not connected:
        # No chain of usable tickets links the two gauges: nothing can be
        # inferred about their relative deviation, and no ticket is "used".
        return PairEvaluation(
            connected=False,
            feasible=False,
            gauges=(),
            tickets=(),
            conflict=None,
            lower_bound=None,
            upper_bound=None,
            mergeable=None,
        )

    component_tickets = tuple(
        ticket
        for ticket in tickets
        if ticket.first_gauge in nodes and ticket.second_gauge in nodes
    )
    edges = _constraint_edges(component_tickets)
    ordered_nodes = tuple(sorted(nodes))
    conflict = _find_negative_cycle(ordered_nodes, edges)
    ticket_numbers = tuple(ticket.ticket_no for ticket in component_tickets)

    if conflict is not None:
        return PairEvaluation(
            connected=True,
            feasible=False,
            gauges=all_gauges,
            tickets=ticket_numbers,
            conflict=conflict,
            lower_bound=None,
            upper_bound=None,
            mergeable=None,
        )

    upper = _shortest_path(ordered_nodes, edges, first_gauge, second_gauge)
    reverse = _shortest_path(ordered_nodes, edges, second_gauge, first_gauge)
    if upper is None or reverse is None:  # pragma: no cover - connected implies reachable
        return PairEvaluation(
            connected=False,
            feasible=False,
            gauges=all_gauges,
            tickets=ticket_numbers,
            conflict=None,
            lower_bound=None,
            upper_bound=None,
            mergeable=None,
        )

    lower = -reverse
    mergeable = lower >= -max_abs_deviation and upper <= max_abs_deviation
    return PairEvaluation(
        connected=True,
        feasible=True,
        gauges=all_gauges,
        tickets=ticket_numbers,
        conflict=None,
        lower_bound=lower,
        upper_bound=upper,
        mergeable=mergeable,
    )
