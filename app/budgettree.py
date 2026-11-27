"""Segment-tree budget packages for single-group incremental trials.

Why a segment tree
------------------
A published revision is split into :data:`G` groups (slots).  Every node of a
binary segment tree over those slots stores one *budget summary package*: the
per-subtree Pareto DP table that combines the hardware-entry / CPU-frame
trade-offs of every group underneath it.

Two structural properties give the read/write budgets required by the spec:

* Changing **one leaf** only invalidates the nodes on the root-to-leaf path,
  i.e. ``h + 1`` packages with ``h = ceil(log2(G))``.
* Every sub-tree except one leaf can be partitioned into at most ``h``
  disjoint segment-tree nodes (the "complement cover").  A trial therefore
  never has to scan the details of unchanged groups: it reads at most
  ``h`` summary packages, plus the version manifest and group detail, i.e.
  at most ``ceil(log2 G) + 2`` package reads.

A DP state is ``entries -> (cpu, rules)`` where ``rules`` is the full
hardware rule list that attains that entry count with the minimum CPU cost.
Rules are stored inside the packages so that reconstructing the final whole
table needs no additional group-detail reads.  Only Pareto-efficient states
are kept (an equal or smaller entry count with equal or smaller CPU frames
dominates).
"""
from __future__ import annotations

import ipaddress
import math
from dataclasses import dataclass, field

from .dataplane import audit_all_sources, simulate_replay
from .solver import GroupOption, _group_options


# --------------------------------------------------------------------- tree

def tree_height(group_count: int) -> int:
    """``h = ceil(log2(G))`` (``h = 0`` for a single group)."""
    if group_count <= 1:
        return 0
    return max(1, math.ceil(math.log2(group_count)))


def tree_nodes(group_count: int) -> list[tuple[int, int]]:
    """Return all inclusive index ranges ``(lo, hi)`` of tree nodes.

    The tree is built by recursively splitting at the midpoint.  Leaves are
    single indices; the first element is the root ``(0, G-1)``.
    """
    if group_count <= 0:
        return []
    nodes: list[tuple[int, int]] = []

    def build(lo: int, hi: int) -> None:
        nodes.append((lo, hi))
        if lo == hi:
            return
        mid = (lo + hi) // 2
        build(lo, mid)
        build(mid + 1, hi)

    build(0, group_count - 1)
    return nodes


def path_nodes(leaf: int, group_count: int) -> list[tuple[int, int]]:
    """Root-to-leaf node ranges, root first and leaf last.

    Mirrors the exact recursive midpoint split used by :func:`tree_nodes`,
    so every returned range is a real tree node (important for unbalanced
    trees where some leaves sit one level above ``ceil(log2 G)``).
    """
    path: list[tuple[int, int]] = []

    def walk(lo: int, hi: int) -> bool:
        path.append((lo, hi))
        if lo == hi:
            return lo == leaf
        mid = (lo + hi) // 2
        if leaf <= mid:
            if walk(lo, mid):
                return True
        else:
            if walk(mid + 1, hi):
                return True
        path.pop()
        return False

    walk(0, group_count - 1)
    return path


def complement_cover(leaf: int, group_count: int) -> list[tuple[int, int]]:
    """Disjoint tree nodes covering every slot except ``leaf``.

    These are precisely the sibling subtrees skipped along the recursive
    root-to-leaf path (see :func:`path_nodes`), so every returned range is a
    real tree node and there are at most ``ceil(log2 G)`` of them.
    """
    cover: list[tuple[int, int]] = []

    def walk(lo: int, hi: int) -> None:
        if lo == hi:
            return
        mid = (lo + hi) // 2
        if leaf <= mid:
            cover.append((mid + 1, hi))   # whole right sibling stays
            walk(lo, mid)
        else:
            cover.append((lo, mid))       # whole left sibling stays
            walk(mid + 1, hi)

    walk(0, group_count - 1)
    cover.sort(key=lambda r: r[0])
    return cover


# ------------------------------------------------------------- DP summaries

def _option_states(options: list[GroupOption]) -> dict[int, dict]:
    """Best (cpu, rules) per exact entry count among a group's options."""
    states: dict[int, dict] = {}
    for opt in options:
        cur = states.get(opt.entries)
        if cur is None or opt.cpu < cur["cpu"]:
            states[opt.entries] = {"cpu": opt.cpu, "rules": [dict(r) for r in opt.rules]}
    return states


def merge_states(left: dict[int, dict], right: dict[int, dict],
                 hw_limit: int, cpu_limit: int) -> dict[int, dict]:
    """Convolve two subtree DP tables and prune to the caps/Pareto frontier."""
    merged: dict[int, dict] = {}
    for e1, s1 in left.items():
        for e2, s2 in right.items():
            entries = e1 + e2
            cpu = s1["cpu"] + s2["cpu"]
            if entries > hw_limit or cpu > cpu_limit:
                continue
            rules = s1["rules"] + s2["rules"]
            cur = merged.get(entries)
            if cur is None or cpu < cur["cpu"]:
                merged[entries] = {"cpu": cpu, "rules": rules}
    return prune_states(merged)


def prune_states(states: dict[int, dict]) -> dict[int, dict]:
    """Drop dominated states: smaller entries with <= CPU wins."""
    kept: dict[int, dict] = {}
    for entries in sorted(states):
        state = states[entries]
        dominated = any(
            other_entries <= entries and other["cpu"] <= state["cpu"]
            and (other_entries < entries or other["cpu"] < state["cpu"])
            for other_entries, other in kept.items()
        )
        if not dominated:
            # This state may itself dominate everything kept so far with more
            # entries; remove those now-dominated rows.
            kept = {e: s for e, s in kept.items()
                    if not (entries <= e and state["cpu"] <= s["cpu"]
                            and (entries < e or state["cpu"] < s["cpu"]))}
            kept[entries] = state
    return kept


def leaf_package(group: str, listening: list[dict],
                 weights: dict[str, int], hw_limit: int,
                 cpu_limit: int) -> dict:
    """Build the budget package for one group slot."""
    options = _group_options(group, listening, weights)
    states = prune_states(_option_states(options))
    kinds = {o.kind for o in options}
    return {
        "kind": "leaf",
        "group": group,
        "hw_limit": hw_limit,
        "cpu_limit": cpu_limit,
        "states": [
            {"entries": e, "cpu": states[e]["cpu"], "rules": states[e]["rules"]}
            for e in sorted(states)
        ],
        "option_kinds": sorted(kinds),
    }


def states_from_package(package: dict) -> dict[int, dict]:
    return {int(s["entries"]): {"cpu": int(s["cpu"]),
                                "rules": [dict(r) for r in s["rules"]]}
            for s in package["states"]}


def internal_package(lo: int, hi: int, left: dict, right: dict,
                     hw_limit: int, cpu_limit: int) -> dict:
    states = merge_states(states_from_package(left),
                          states_from_package(right),
                          hw_limit, cpu_limit)
    return {
        "kind": "internal",
        "lo": lo,
        "hi": hi,
        "hw_limit": hw_limit,
        "cpu_limit": cpu_limit,
        "states": [
            {"entries": e, "cpu": states[e]["cpu"], "rules": states[e]["rules"]}
            for e in sorted(states)
        ],
    }


def build_packages(details: list[dict], hw_limit: int,
                   cpu_limit: int) -> dict[tuple[int, int], dict]:
    """Build every tree package for a full ordered list of group details.

    Each detail is ``{"group", "listening", "traffic", "weights"}``.
    Returns a mapping ``(lo, hi) -> package`` including all leaves and the
    root; leaf range is ``(i, i)``.
    """
    packages: dict[tuple[int, int], dict] = {}

    def build(lo: int, hi: int) -> dict:
        if lo == hi:
            detail = details[lo]
            pkg = leaf_package(detail["group"], detail["listening"],
                               detail.get("weights", {}),
                               hw_limit, cpu_limit)
            packages[(lo, hi)] = pkg
            return pkg
        mid = (lo + hi) // 2
        left = build(lo, mid)
        right = build(mid + 1, hi)
        pkg = internal_package(lo, hi, left, right, hw_limit, cpu_limit)
        packages[(lo, hi)] = pkg
        return pkg

    if details:
        build(0, len(details) - 1)
    return packages


# ------------------------------------------------------------- combination

@dataclass
class TrialResult:
    feasible: bool
    rules: list[dict] = field(default_factory=list)
    entries: int = 0
    cpu_frames: int = 0
    reason: str = ""
    states: dict = field(default_factory=dict)


def combine_packages(packages_in_order: list[dict], hw_limit: int,
                     cpu_limit: int) -> dict[int, dict]:
    """Merge several disjoint subtree packages (slot order) into one table."""
    combined: dict[int, dict] = {0: {"cpu": 0, "rules": []}}
    for pkg in packages_in_order:
        combined = merge_states(combined, states_from_package(pkg),
                                hw_limit, cpu_limit)
    return prune_states(combined)


def choose_best(states: dict[int, dict], cpu_limit: int) -> tuple[int, dict] | None:
    """Fewest entries first, then fewest CPU frames (the spec's ordering)."""
    feasible = [(e, s) for e, s in states.items() if s["cpu"] <= cpu_limit]
    if not feasible:
        return None
    entries, state = min(feasible, key=lambda item: (item[0], item[1]["cpu"]))
    return entries, state


def solve_with_packages(packages_in_order: list[dict], hw_limit: int,
                        cpu_limit: int, listening: list[dict],
                        traffic: list[dict]) -> TrialResult:
    """Full trial solve from disjoint subtree packages, with verification.

    The merged table already honours both caps; replay and the all-source
    audit are run on the assembled whole table as an executable cross-check.
    """
    states = combine_packages(packages_in_order, hw_limit, cpu_limit)
    best = choose_best(states, cpu_limit)
    if best is None:
        return TrialResult(feasible=False, states=states,
                           reason=_infeasible(states, hw_limit, cpu_limit))
    entries, state = best
    rules = sorted(state["rules"], key=lambda r: (
        int(ipaddress.IPv4Address(r["group"])),
        r["source"] is not None, r["source"] or ""))

    replay = simulate_replay(listening, rules, traffic)
    audit = audit_all_sources(
        listening, rules, extra_sources=[f["source"] for f in traffic])
    assert replay["cpu_frames"] == state["cpu"], (
        replay["cpu_frames"], state["cpu"])
    assert replay["all_correct"] and audit["all_correct"]
    assert len(rules) == entries and entries <= hw_limit
    return TrialResult(
        feasible=True, rules=rules, entries=entries,
        cpu_frames=replay["cpu_frames"], states=states)


def _infeasible(states: dict[int, dict], hw_limit: int, cpu_limit: int) -> str:
    if not states:
        return (f"不存在同时满足两项上限的配置：在硬件表项上限 {hw_limit} 条内，"
                f"没有任何组合能把回放 CPU 帧压到 {cpu_limit} 以内。")
    min_cpu = min(s["cpu"] for s in states.values())
    return (
        "不存在同时满足两项上限的配置："
        f"在硬件表项上限 {hw_limit} 条以内，最少仍有 {min_cpu} 帧必须由 CPU 转发"
        "（接收端口超过 2 个的组无法编码进单条硬件表项），"
        f"高于 CPU 上限 {cpu_limit}。")
