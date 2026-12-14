"""Find groups of waiting recipes with no outstanding external providers."""

from collections.abc import Iterator


def finish_order(edges: dict[str, set[str]]) -> list[str]:
    """Iterative depth-first traversal also handles chains beyond Python's recursion limit."""
    seen: set[str] = set()
    finished = []
    for start in edges:
        if start in seen:
            continue
        seen.add(start)
        stack: list[tuple[str, Iterator[str]]] = [(start, iter(edges[start]))]
        while stack:
            node, children = stack[-1]
            child = next(children, None)
            if child is None:
                stack.pop()
                finished.append(node)
            elif child not in seen:
                seen.add(child)
                stack.append((child, iter(edges[child])))
    return finished


def ready_components(edges: dict[str, set[str]]) -> list[str]:
    """Kosaraju's algorithm on consumer -> provider edges, keeping sink components."""
    reverse: dict[str, set[str]] = {name: set() for name in edges}
    for consumer, providers in edges.items():
        for provider in providers:
            reverse[provider].add(consumer)

    assigned: set[str] = set()
    ready: list[str] = []
    for start in reversed(finish_order(edges)):
        if start in assigned:
            continue
        component = {start}
        stack = [start]
        while stack:
            for name in reverse[stack.pop()]:
                if name not in assigned and name not in component:
                    component.add(name)
                    stack.append(name)
        assigned.update(component)
        # A cycle can run together once every dependency outside it is available.
        if all(edges[name] <= component for name in component):
            ready.extend(component)
    return sorted(ready)
