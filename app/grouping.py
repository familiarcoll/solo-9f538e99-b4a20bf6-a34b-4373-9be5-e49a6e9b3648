"""Group materialisation: split a whole revision into group details and
content-addressed segment-tree budget packages.

A *grouped revision* adds, on top of the original whole JSON snapshot:

* ``group_details`` rows — one content-addressed package per group holding its
  listening rows, replay flows and aggregated weights;
* ``budget_packages`` rows — one summary package per segment-tree node;
* a ``revision_manifests`` row — the slot order, group count ``G`` and tree
  height ``h = ceil(log2 G)``.

Old-format revisions (created before this feature) carry none of these rows.
Their first trial triggers :func:`materialize_revision`, which reads the whole
snapshot exactly once ("首次准备可读整版") and back-fills every package without
touching the original revision row or its active status.
"""
from __future__ import annotations

import ipaddress

from . import budgettree as bt


def _group_sort_key(group: str) -> int:
    return int(ipaddress.IPv4Address(group))


def split_into_groups(listening: list[dict],
                      traffic: list[dict]) -> list[dict]:
    """Partition listening rows and flows into ordered group details.

    Group order is deterministic (group address numeric); slot index equals
    the position in this list and never changes for a revision.
    """
    groups = sorted(
        {e["group"] for e in listening} | {f["group"] for f in traffic},
        key=_group_sort_key)
    details: list[dict] = []
    for group in groups:
        rows = [dict(e) for e in listening if e["group"] == group]
        flows = [dict(f) for f in traffic if f["group"] == group]
        weights: dict[str, int] = {}
        for f in flows:
            weights[f["source"]] = weights.get(f["source"], 0) + int(f["frames"])
        details.append({
            "group": group,
            "listening": rows,
            "traffic": flows,
            "weights": weights,
        })
    return details


def build_manifest_and_packages(details: list[dict], hw_limit: int,
                                cpu_limit: int):
    """Return ``(slots, packages {(lo,hi): pkg}, root_range, height)``."""
    g_count = len(details)
    height = bt.tree_height(g_count)
    packages = bt.build_packages(details, hw_limit, cpu_limit)
    root_range = (0, g_count - 1) if g_count else None
    slots = [
        {"slot": i, "group": details[i]["group"]}
        for i in range(g_count)
    ]
    return slots, packages, root_range, height


def materialize_revision(storage, revision_id: int, snapshot: dict) -> dict:
    """Back-fill group details, budget packages and manifest for a revision.

    Reads the whole snapshot once.  Idempotent: an existing manifest is
    returned untouched.  Returns the manifest.
    """
    existing = storage.get_manifest(revision_id)
    if existing is not None:
        return existing

    limits = snapshot["limits"]
    hw_limit = int(limits["hw"])
    cpu_limit = int(limits["cpu"])
    details = split_into_groups(
        snapshot.get("listening", []), snapshot.get("traffic", []))
    slots, packages, root_range, height = build_manifest_and_packages(
        details, hw_limit, cpu_limit)

    slot_records: list[dict] = []
    with storage.transaction() as tx:
        for i, detail in enumerate(details):
            detail_hash = tx.put_group_detail(detail)
            slot_records.append({
                "slot": i, "group": detail["group"],
                "detail_hash": detail_hash})
        root_hash = None
        for (lo, hi), pkg in packages.items():
            kind = "leaf" if lo == hi else ("root" if (lo, hi) == root_range
                                            else "internal")
            h = tx.put_budget_package(revision_id, f"{lo}:{hi}", kind, pkg)
            if (lo, hi) == root_range:
                root_hash = h
        # Slots in the manifest carry their content hash for direct lookup.
        for rec, slot in zip(slot_records, slots):
            slot["detail_hash"] = rec["detail_hash"]
        tx.put_manifest(revision_id, len(details), height, slots, root_hash)

    return storage.get_manifest(revision_id)


def ensure_manifest(service, revision_id: int) -> dict:
    """Return a manifest, materialising a legacy revision on first use."""
    storage = service.storage
    manifest = storage.get_manifest(revision_id)
    if manifest is not None:
        return manifest
    rev = storage.get_revision(revision_id)
    if rev is None or rev["status"] != "published":
        raise KeyError(revision_id)
    return materialize_revision(storage, revision_id, rev["payload"])
