"""Modules that need others (#635): what must be installed with one, in which order, and who needs whom.

A need says only that both are there for the person. A module gets nothing of the one it needs: no call, no data, no
secret, no host. Klepa uses both and puts together what they return."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping

from .bundle import Bundle, meets, read_range
from .store import Installed

MAX_PLAN = 10


class NeedsRefused(ValueError):
    """Its text names the modules in the way, by their ids, and holds nothing else of theirs."""


def plan(first: Bundle, installed: Mapping[str, Installed], find: Callable[[str], Bundle | None]) -> list[Bundle]:
    """What must be installed for `first`: each after what it needs, `first` last. It only adds: what is installed and
    will do stays as it is, and what is installed and will not do is refused."""
    order: list[Bundle] = []
    known: dict[str, Bundle | Installed] = {first.id: first}
    asked: dict[str, list[tuple[str, str]]] = {first.id: []}  # module -> who asks for which versions of it

    def visit(one: Bundle | Installed, path: tuple[str, ...]) -> None:
        for need, wanted in one.needs.items():
            if need in path:
                raise NeedsRefused(f"they need each other: {' → '.join((*path[path.index(need) :], need))}")
            asked.setdefault(need, []).append((one.id, wanted))
            if need in known:
                continue
            found = installed.get(need) or find(need)
            if found is None:
                raise NeedsRefused(f"{one.id} needs {need} {wanted}, and there is no such module here")
            known[need] = found
            if len(known.keys() - (installed.keys() - {first.id})) > MAX_PLAN:
                raise NeedsRefused(f"this would install more than {MAX_PLAN} modules")
            visit(found, (*path, need))
        if isinstance(one, Bundle):
            order.append(one)

    visit(first, (first.id,))
    for other in installed.values():  # of an update: those that stay must still have what they need
        if other.id not in known and first.id in other.needs:
            asked[first.id].append((other.id, other.needs[first.id]))
    for need, askers in asked.items():
        _check(known[need], askers, stays=need in installed and need != first.id)
    return order


def _check(found: Bundle | Installed, askers: list[tuple[str, str]], *, stays: bool) -> None:
    lows, highs = zip(*(read_range(wanted) for _, wanted in askers), strict=True) if askers else ((), ())
    says = [f"{one} needs {found.id} {wanted}" for one, wanted in askers]
    if askers and max(lows) >= min(highs):
        low, high = says[lows.index(max(lows))], says[highs.index(min(highs))]
        raise NeedsRefused(f"{low}, and {high}: no version will do for both")
    for (_, wanted), said in zip(askers, says, strict=True):
        if not meets(found.version, wanted):
            if stays:
                raise NeedsRefused(f"{said}, and {found.version} is installed: update {found.id} first")
            raise NeedsRefused(f"{said}, and this one is {found.version}")


def needs_of(module_id: str, installed: Mapping[str, Installed]) -> list[str]:
    """What an installed module needs, directly or through others."""
    found: set[str] = set()
    new = {module_id}
    while new:
        needs = {need for one in new if one in installed for need in installed[one].needs}
        new = needs - found - {module_id}
        found |= new
    return sorted(found)


def needed_by(module_id: str, installed: Iterable[Installed]) -> list[str]:
    """The installed modules that need this one, directly or through others."""
    there = {module.id: module for module in installed}
    return sorted(one for one in there if one != module_id and module_id in needs_of(one, there))
