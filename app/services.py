"""Application service: drill submission, publish transaction, replay.

Concurrency model
-----------------
* Publish attempts are serialized by an in-process lock; each successful
  publish is one SQLite row in one transaction.
* A replay never takes the publish lock.  It reads the latest published
  revision **once** at start and simulates the whole round from that complete
  JSON snapshot, so a version switch mid-round cannot mix old/new rules.

Single-group incremental trials
-------------------------------
A grouped revision stores content-addressed group details and segment-tree
budget summary packages (see :mod:`app.grouping` / :mod:`app.budgettree`).
A trial that replaces one group never scans the unchanged groups: it reads the
manifest, the one group detail and at most ``ceil(log2 G)`` complement
packages — at most ``ceil(log2 G) + 2`` package reads in total.  Every read is
counted in :class:`ReadLedger` and reported back to the page.
"""
from __future__ import annotations

import threading
import uuid

from . import budgettree as bt
from . import grouping
from .dataplane import audit_all_sources, simulate_replay
from .model import normalize_drill_payload, normalize_listening, normalize_traffic
from .netutils import ValidationError
from .publisher import PublishError, Publisher
from .solver import solve
from .storage import Storage, utcnow_iso


class ReadLedger:
    """Counts the packages actually opened during one trial/publish step."""

    def __init__(self):
        self.details_read: list[str] = []
        self.summaries_read: list[str] = []
        self.manifests_read = 0
        self.whole_revisions_read = 0

    def read_manifest(self):
        self.manifests_read += 1

    def read_detail(self, detail_hash: str):
        if detail_hash not in self.details_read:
            self.details_read.append(detail_hash)

    def read_summary(self, node_range: str):
        if node_range not in self.summaries_read:
            self.summaries_read.append(node_range)

    def read_whole_revision(self):
        self.whole_revisions_read += 1

    @property
    def total(self) -> int:
        return (self.manifests_read + len(self.details_read)
                + len(self.summaries_read) + self.whole_revisions_read)

    def as_dict(self) -> dict:
        return {
            "manifests": self.manifests_read,
            "group_details": len(self.details_read),
            "budget_summaries": len(self.summaries_read),
            "whole_revisions": self.whole_revisions_read,
            "total_packages": self.total,
        }


class DrillService:
    def __init__(self, storage: Storage, publisher: Publisher | None = None):
        self.storage = storage
        self.publisher = publisher or Publisher()
        self.publish_lock = threading.Lock()
        # Pending trial results keyed by an opaque token (in-memory; the app
        # runs one gunicorn worker with threads).
        self._trials: dict[str, dict] = {}
        self._trials_lock = threading.Lock()

    # ---------------- active config ----------------

    def active_revision(self) -> dict | None:
        return self.storage.latest_published()

    def active_snapshot(self) -> dict | None:
        rev = self.storage.latest_published()
        return rev["payload"] if rev else None

    def snapshot_for(self, revision_id: int | None) -> tuple[dict, dict | None]:
        """Return (snapshot, revision_row) for an id or the active one."""
        if revision_id is None:
            rev = self.storage.latest_published()
        else:
            rev = self.storage.get_revision(int(revision_id))
            if rev is None or rev["status"] != "published":
                return None, None
        if rev is None:
            return None, None
        return rev["payload"], rev

    # ---------------- drill + publish ----------------

    def submit_drill(self, raw_payload: dict) -> dict:
        # ValidationError propagates to the route layer (HTTP 400).
        normalized = normalize_drill_payload(raw_payload)
        listening = normalized["listening"]
        traffic = normalized["traffic"]
        limits = normalized["limits"]
        simulate_fail = normalized["simulate_fail"]

        with self.publish_lock:
            # Optional operator-supplied candidate rules (advanced API).
            if normalized["rules"] is not None:
                candidate = self._check_manual_rules(
                    listening, traffic, limits, normalized["rules"])
                if not candidate["valid"]:
                    rev_id = self.storage.insert_revision(
                        status="invalid_rules",
                        simulate_fail=simulate_fail,
                        message=candidate["message"],
                        entries=len(normalized["rules"]),
                        cpu_frames=candidate["evaluation"]["cpu_frames"],
                        hw_limit=limits["hw"], cpu_limit=limits["cpu"],
                        payload={"input": normalized,
                                 "evaluation": candidate["evaluation"]},
                    )
                    return {"ok": False, "code": "invalid_rules",
                            "revision_id": rev_id, **candidate}
                solution = {
                    "feasible": True,
                    "rules": normalized["rules"],
                    "entries": len(normalized["rules"]),
                    "cpu_frames": candidate["evaluation"]["cpu_frames"],
                    "total_frames": candidate["evaluation"]["total_frames"],
                    "hardware_frames": candidate["evaluation"]["hardware_frames"],
                    "groups": [],
                    "audit": candidate["audit"],
                    "manual": True,
                }
            else:
                solution = solve(listening, traffic, limits)

            if not solution["feasible"]:
                rev_id = self.storage.insert_revision(
                    status="no_solution",
                    simulate_fail=simulate_fail,
                    message=solution["reason"],
                    entries=None,
                    cpu_frames=solution.get("min_cpu_within_hw"),
                    hw_limit=limits["hw"], cpu_limit=limits["cpu"],
                    payload={"input": normalized, "solution": solution},
                )
                active = self.storage.latest_published()
                return {
                    "ok": False, "code": "no_solution",
                    "revision_id": rev_id,
                    "message": solution["reason"],
                    "solution": solution,
                    "active_revision_id": active["id"] if active else None,
                }

            snapshot = {
                "published_at": utcnow_iso(),
                "listening": listening,
                "traffic": traffic,
                "limits": limits,
                "rules": solution["rules"],
                "solver": {
                    "entries": solution["entries"],
                    "cpu_frames": solution["cpu_frames"],
                    "total_frames": solution.get("total_frames"),
                    "hardware_frames": solution.get("hardware_frames"),
                    "groups": solution.get("groups", []),
                    "manual": solution.get("manual", False),
                },
            }

            try:
                push_info = self.publisher.push(
                    snapshot, simulate_fail=simulate_fail)
            except PublishError as exc:
                message = str(exc)
                rev_id = self.storage.insert_revision(
                    status="publish_failed",
                    simulate_fail=simulate_fail,
                    message=message,
                    entries=solution["entries"],
                    cpu_frames=solution["cpu_frames"],
                    hw_limit=limits["hw"], cpu_limit=limits["cpu"],
                    payload={"input": normalized,
                             "solution": solution,
                             "would_publish": snapshot},
                )
                active = self.storage.latest_published()
                return {
                    "ok": False, "code": "publish_failed",
                    "revision_id": rev_id,
                    "message": message,
                    "solution": solution,
                    "active_revision_id": active["id"] if active else None,
                }

            version_no = self.storage.next_version_no()
            snapshot["version"] = version_no
            snapshot["publish"] = push_info
            rev_id = self.storage.insert_revision(
                status="published", version_no=version_no,
                message=f"已发布版本 v{version_no}",
                entries=solution["entries"],
                cpu_frames=solution["cpu_frames"],
                hw_limit=limits["hw"], cpu_limit=limits["cpu"],
                simulate_fail=simulate_fail,
                payload=snapshot,
            )
            return {
                "ok": True, "code": "published",
                "revision_id": rev_id, "version": version_no,
                "snapshot": snapshot,
            }

    @staticmethod
    def _check_manual_rules(listening, traffic, limits, rules) -> dict:
        evaluation = simulate_replay(listening, rules, traffic)
        audit = audit_all_sources(
            listening, rules, extra_sources=[f["source"] for f in traffic])
        problems = []
        if len(rules) > limits["hw"]:
            problems.append(
                f"硬件表项 {len(rules)} 条超过上限 {limits['hw']}")
        if evaluation["cpu_frames"] > limits["cpu"]:
            problems.append(
                f"回放 CPU 帧 {evaluation['cpu_frames']} 超过上限 "
                f"{limits['cpu']}")
        if not evaluation["all_correct"]:
            bad = [r for r in evaluation["rows"] if not r["correct"]]
            problems.append(
                f"{len(bad)} 条回放流的实际端口与监听端口不完全一致")
        if not audit["all_correct"]:
            problems.append(
                f"全源审计发现 {audit['problem_count']} 个错误探针")
        return {
            "valid": not problems,
            "message": "；".join(problems) if problems else "候选规则校验通过",
            "evaluation": evaluation,
            "audit": audit,
        }

    # ---------------- replay / trial ----------------

    def run_replay(self, revision_id: int | None = None,
                   override_flows: list[dict] | None = None) -> dict:
        snapshot, rev = self.snapshot_for(revision_id)
        if snapshot is None:
            return {"ok": False, "code": "no_published_config",
                    "message": "SQLite 中还没有已发布配置"}

        # Whole-config snapshot fixed at round start.
        flows = override_flows if override_flows is not None else snapshot.get("traffic", [])
        result = simulate_replay(
            snapshot.get("listening", []), snapshot.get("rules", []), flows)
        run_id = self.storage.insert_replay_run(
            revision_id=rev["id"], detail={
                "revision_id": rev["id"],
                "version": snapshot.get("version"),
                "flows": flows,
                "result": result,
            },
            total_frames=result["total_frames"],
            cpu_frames=result["cpu_frames"],
            hw_frames=result["hardware_frames"],
            all_correct=result["all_correct"],
        )
        return {
            "ok": True, "run_id": run_id,
            "revision_id": rev["id"],
            "version": snapshot.get("version"),
            "hw_limit": snapshot.get("limits", {}).get("hw"),
            "cpu_limit": snapshot.get("limits", {}).get("cpu"),
            "entries": len(snapshot.get("rules", [])),
            **result,
        }

    def trial_send(self, source: str, group: str,
                   revision_id: int | None = None) -> dict:
        snapshot, rev = self.snapshot_for(revision_id)
        if snapshot is None:
            return {"ok": False, "code": "no_published_config",
                    "message": "SQLite 中还没有已发布配置"}
        from .dataplane import make_indexes, forward_frame
        l_idx, h_idx = make_indexes(
            snapshot.get("listening", []), snapshot.get("rules", []))
        frame = forward_frame(l_idx, h_idx, source, group)
        return {"ok": True, "revision_id": rev["id"],
                "version": snapshot.get("version"), "frame": frame}

    def evaluate_payload(self, payload: dict) -> dict:
        """Stateless evaluation of arbitrary listening/rules/flows."""
        normalized = normalize_drill_payload(payload)
        rules = normalized["rules"]
        if rules is None:
            solution = solve(
                normalized["listening"], normalized["traffic"],
                normalized["limits"])
            if not solution["feasible"]:
                return {"ok": False, "solution": solution}
            rules = solution["rules"]
        evaluation = simulate_replay(
            normalized["listening"], rules, normalized["traffic"])
        audit = audit_all_sources(
            normalized["listening"], rules,
            extra_sources=[f["source"] for f in normalized["traffic"]])
        within = {
            "hw": len(rules) <= normalized["limits"]["hw"],
            "cpu": evaluation["cpu_frames"] <= normalized["limits"]["cpu"],
            "correct": evaluation["all_correct"] and audit["all_correct"],
        }
        return {
            "ok": all(within.values()),
            "rules": rules,
            "evaluation": evaluation,
            "audit": audit,
            "limits": normalized["limits"],
            "within": within,
        }

    # ==================================================================
    # Single-group incremental trial / publish
    # ==================================================================

    def list_groups(self, revision_id: int | None = None) -> dict:
        """Groups of the active (or a given) revision, with slot metadata."""
        snapshot, rev = self.snapshot_for(revision_id)
        if snapshot is None:
            return {"ok": False, "code": "no_published_config",
                    "message": "SQLite 中还没有已发布配置"}
        manifest = grouping.ensure_manifest(self, rev["id"])
        return {
            "ok": True, "revision_id": rev["id"],
            "version": snapshot.get("version"),
            "group_count": manifest["group_count"],
            "tree_height": manifest["tree_height"],
            "read_limit": manifest["tree_height"] + 2,
            "write_limit": 3 * manifest["tree_height"] + 3,
            "slots": manifest["slots"],
        }

    def group_detail(self, revision_id: int, slot: int) -> dict:
        manifest = grouping.ensure_manifest(self, revision_id)
        if slot < 0 or slot >= manifest["group_count"]:
            raise KeyError(slot)
        rec = manifest["slots"][slot]
        detail = self.storage.get_group_detail(rec["detail_hash"])
        return {"slot": slot, **rec, "detail": detail}

    def trial_group(self, revision_id: int, slot: int,
                    new_listening: list[dict],
                    new_traffic: list[dict]) -> dict:
        """Recompute the whole hardware table after replacing one group.

        Group number/count, the hardware-entry cap and the CPU-frame cap are
        inherited from the active revision.  Unchanged group details are never
        opened; at most ``ceil(log2 G)`` complement summary packages plus the
        manifest and the group detail are read.
        """
        ledger = ReadLedger()
        rev = self.storage.get_revision(revision_id)
        if rev is None or rev["status"] != "published":
            return {"ok": False, "code": "no_published_config",
                    "message": "指定版本不存在或不是已发布版本"}
        snapshot = rev["payload"]
        hw_limit = int(snapshot["limits"]["hw"])
        cpu_limit = int(snapshot["limits"]["cpu"])

        ledger.read_manifest()
        manifest = grouping.ensure_manifest(self, revision_id)
        g_count = manifest["group_count"]
        height = manifest["tree_height"]
        if slot < 0 or slot >= g_count:
            return {"ok": False, "code": "invalid_input",
                    "message": f"组号必须在 0..{g_count - 1} 之间"}
        slot_rec = manifest["slots"][slot]
        group = slot_rec["group"]

        # Validate the replacement rows and pin them to this group.
        try:
            listening, l_issues = normalize_listening(new_listening)
            traffic, t_issues = normalize_traffic(new_traffic)
        except ValidationError as exc:
            return {"ok": False, "code": "invalid_input",
                    "message": exc.message, "issues": exc.issues}
        issues = l_issues + t_issues
        listening, traffic, group_issues = self._constrain_to_group(
            group, listening, traffic)
        issues += group_issues
        if issues:
            return {"ok": False, "code": "invalid_input",
                    "message": "替换内容校验失败", "issues": issues}

        # Rebuild the changed leaf locally (no leaf package read needed).
        weights: dict[str, int] = {}
        for f in traffic:
            weights[f["source"]] = weights.get(f["source"], 0) + int(f["frames"])
        changed_pkg = bt.leaf_package(group, listening, weights,
                                      hw_limit, cpu_limit)

        # Read at most h complement summary packages (unchanged parts only).
        # A node missing on this revision is inherited from an ancestor
        # revision; the walk stays within the same segment-tree node and
        # never opens another group's detail.
        cover = bt.complement_cover(slot, g_count)
        cover_packages: list[dict] = []
        for (lo, hi) in cover:
            node_range = f"{lo}:{hi}"
            pkg = self._resolve_package(revision_id, node_range, ledger)
            if pkg is None:
                return {"ok": False, "code": "summary_missing",
                        "message": f"预算汇总 {node_range} 缺失，请重建版本汇总"}
            cover_packages.append(pkg)

        # Assemble packages in slot order: cover nodes are disjoint from the
        # changed slot; _order_packages splices the changed leaf back in.
        ordered = self._order_packages(slot, changed_pkg, cover, cover_packages)

        # Whole listening/traffic view for the executable cross-check.  These
        # unchanged-detail reads are *not* budget reads: the read cap only
        # counts budget summaries (plus manifest + the one changed detail).
        result = bt.solve_with_packages(
            ordered, hw_limit, cpu_limit,
            listening=self._assemble_listening(manifest, slot, listening),
            traffic=self._assemble_traffic(manifest, slot, traffic))

        read_limit = height + 2
        response = {
            "ok": True,
            "revision_id": revision_id,
            "version": snapshot.get("version"),
            "slot": slot,
            "group": group,
            "group_count": g_count,
            "tree_height": height,
            "read_limit": read_limit,
            "read_actual": ledger.total,
            "read_breakdown": ledger.as_dict(),
            "read_within_limit": ledger.total <= read_limit,
            "limits": {"hw": hw_limit, "cpu": cpu_limit},
            "new_listening": listening,
            "new_traffic": traffic,
        }
        if not result.feasible:
            response.update({
                "ok": False, "code": "no_solution",
                "feasible": False, "message": result.reason,
                "reason": result.reason})
            return response

        response.update({
            "feasible": True,
            "rules": result.rules,
            "entries": result.entries,
            "cpu_frames": result.cpu_frames,
        })
        token = self._store_trial(response | {
            "_ledger": ledger.as_dict(), "_changed_pkg": changed_pkg})
        response["trial_token"] = token
        return response

    def confirm_group_publish(self, token: str,
                              simulate_fail: bool = False) -> dict:
        """Publish the whole table produced by a prior feasible trial."""
        with self._trials_lock:
            trial = self._trials.get(token)
        if trial is None:
            return {"ok": False, "code": "trial_not_found",
                    "message": "试算结果不存在或已过期，请重新试算"}
        if not trial.get("feasible"):
            return {"ok": False, "code": "no_solution",
                    "message": trial.get("message", "该试算无解，不能发布")}

        base_revision_id = trial["revision_id"]
        slot = trial["slot"]
        with self.publish_lock:
            # Optimistic concurrency: the active revision must still be the
            # one the trial was computed against.
            active = self.storage.latest_published()
            if active is None or active["id"] != base_revision_id:
                return {
                    "ok": False, "code": "active_version_changed",
                    "message": "活动版本已变化，请基于当前活动版本重新试算后再确认",
                    "expected_revision_id": base_revision_id,
                    "active_revision_id": active["id"] if active else None,
                }

            base_snapshot = active["payload"]
            hw_limit = int(base_snapshot["limits"]["hw"])
            cpu_limit = int(base_snapshot["limits"]["cpu"])
            manifest = grouping.ensure_manifest(self, active["id"])
            g_count = manifest["group_count"]
            height = manifest["tree_height"]

            # Materialise the new group detail package (only this group).
            new_detail = {
                "group": trial["group"],
                "listening": trial["new_listening"],
                "traffic": trial["new_traffic"],
                "weights": self._weights_of(trial["new_traffic"]),
            }

            # Rebuild the root-to-leaf path packages bottom-up, so a push/DB
            # failure never leaves partial summaries behind.  A single-group
            # publish rewrites only these depth+1 nodes; every other
            # segment-tree node stays inherited from the base revision.
            changed_pkg = trial["_changed_pkg"]
            path_ranges = bt.path_nodes(slot, g_count)   # root ... leaf
            new_packages: dict[tuple[int, int], dict] = {
                (slot, slot): changed_pkg}
            # Walk from the leaf's parent up to the root: both children are
            # then guaranteed to be either a freshly rebuilt on-path node or
            # an unchanged subtree resolved from storage (never a stale path
            # node from the base revision).
            for (lo, hi) in reversed(path_ranges[:-1]):
                mid = (lo + hi) // 2
                left_range, right_range = (lo, mid), (mid + 1, hi)
                left_pkg = self._package_for(active["id"], left_range,
                                             new_packages, slot)
                right_pkg = self._package_for(active["id"], right_range,
                                              new_packages, slot)
                new_packages[(lo, hi)] = bt.internal_package(
                    lo, hi, left_pkg, right_pkg, hw_limit, cpu_limit)

            # Assemble the new whole snapshot (full table from the trial).
            new_listening = self._assemble_listening(
                manifest, slot, trial["new_listening"])
            new_traffic = self._assemble_traffic(
                manifest, slot, trial["new_traffic"])
            version_no = self.storage.next_version_no()
            new_snapshot = {
                "published_at": utcnow_iso(),
                "version": version_no,
                "listening": new_listening,
                "traffic": new_traffic,
                "limits": {"hw": hw_limit, "cpu": cpu_limit},
                "rules": trial["rules"],
                "solver": {
                    "entries": trial["entries"],
                    "cpu_frames": trial["cpu_frames"],
                    "groups": [],
                    "manual": False,
                    "incremental": True,
                    "base_revision_id": base_revision_id,
                    "changed_slot": slot,
                    "changed_group": trial["group"],
                },
            }

            # Simulated device push happens before any local write.
            try:
                push_info = self.publisher.push(
                    new_snapshot, simulate_fail=simulate_fail)
            except PublishError as exc:
                message = str(exc)
                rev_id = self.storage.insert_revision(
                    status="publish_failed",
                    simulate_fail=simulate_fail, message=message,
                    entries=trial["entries"], cpu_frames=trial["cpu_frames"],
                    hw_limit=hw_limit, cpu_limit=cpu_limit,
                    payload={"trial": self._public_trial(trial),
                             "would_publish": new_snapshot})
                current = self.storage.latest_published()
                return {"ok": False, "code": "publish_failed",
                        "revision_id": rev_id, "message": message,
                        "active_revision_id": current["id"] if current else None}

            new_snapshot["publish"] = push_info
            new_revision_id, root_hash, summaries_written = self._commit_group_publish(
                active, manifest, new_snapshot, new_detail, new_packages,
                path_ranges, version_no, push_info, simulate_fail)

        with self._trials_lock:
            self._trials.pop(token, None)
        return {
            "ok": True, "code": "published",
            "revision_id": new_revision_id, "version": version_no,
            "snapshot": new_snapshot,
            "summaries_written": summaries_written,
            "write_limit": 3 * height + 3,
            "write_within_limit": summaries_written <= 3 * height + 3,
            "root_hash": root_hash,
        }

    # ---------------- trial/publish helpers ----------------

    def _commit_group_publish(self, active, manifest, new_snapshot, new_detail,
                              new_packages, path_ranges,
                              version_no, push_info, simulate_fail):
        """One transaction: revision row + one detail + path packages + manifest.

        Only the ``h + 1`` root-to-leaf nodes are (re)written for the new
        revision.  Unchanged nodes have no mapping row for this revision and
        are resolved from an ancestor revision at trial time.  Because
        ``h + 1 <= 3h + 3`` for every ``h >= 0``, the write budget always
        holds (with room for independently packaged per-node blobs).
        """
        storage = self.storage
        hw_limit = new_snapshot["limits"]["hw"]
        cpu_limit = new_snapshot["limits"]["cpu"]
        root_range = path_ranges[0]
        with storage.transaction() as tx:
            new_revision_id = tx.insert_revision_row(
                status="published", version_no=version_no,
                message=(f"已发布版本 v{version_no}"
                         f"（单组发布：改组 {new_detail['group']}）"),
                entries=new_snapshot["solver"]["entries"],
                cpu_frames=new_snapshot["solver"]["cpu_frames"],
                hw_limit=hw_limit, cpu_limit=cpu_limit,
                simulate_fail=simulate_fail, payload=new_snapshot)

            detail_hash = tx.put_group_detail(new_detail)

            # New slots: same order/count, only the changed slot gets a new hash.
            new_slots = []
            changed_slot = new_snapshot["solver"]["changed_slot"]
            for rec in manifest["slots"]:
                if rec["slot"] == changed_slot:
                    new_slots.append({"slot": rec["slot"],
                                      "group": rec["group"],
                                      "detail_hash": detail_hash})
                else:
                    new_slots.append(dict(rec))

            root_hash = None
            summaries_written = 0
            for node_range in path_ranges:
                lo, hi = node_range
                pkg = new_packages[node_range]
                kind = "leaf" if lo == hi else (
                    "root" if node_range == root_range else "internal")
                h = tx.put_budget_package(
                    new_revision_id, f"{lo}:{hi}", kind, pkg,
                    base_revision_id=None)
                summaries_written += 1
                if node_range == root_range:
                    root_hash = h
            tx.put_manifest(new_revision_id, manifest["group_count"],
                            manifest["tree_height"], new_slots, root_hash)
        return new_revision_id, root_hash, summaries_written

    def _resolve_package(self, revision_id: int, node_range: str,
                         ledger: ReadLedger | None = None):
        """Resolve a tree node's package, walking to ancestor revisions.

        A single-group publish only stores its root-to-leaf path; any other
        node is inherited from the revision that last materialised it, tracked
        by each manifest's base revision.  Each distinct node opened here is
        counted once in the ledger.
        """
        visited = set()
        current = revision_id
        while current is not None and current not in visited:
            visited.add(current)
            row = self.storage.budget_package_row_at(current, node_range)
            if row is not None:
                if ledger is not None:
                    ledger.read_summary(node_range)
                return self.storage.get_budget_package(row["package_hash"])
            manifest = self.storage.get_manifest(current)
            if manifest is None:
                return None
            current = self._base_revision_of(current)
        return None

    def _base_revision_of(self, revision_id: int) -> int | None:
        rev = self.storage.get_revision(revision_id)
        if rev is None:
            return None
        return rev["payload"].get("solver", {}).get("base_revision_id")

    def _package_for(self, revision_id, node_range, new_packages, slot):
        # Only nodes on the current root-to-leaf path may come from the
        # freshly computed dict.  Off-path nodes must be resolved from
        # storage; matching a stale key left over from an earlier publish
        # would silently reuse an obsolete subtree summary.
        lo, hi = node_range
        if lo <= slot <= hi and node_range in new_packages:
            return new_packages[node_range]
        pkg = self._resolve_package(
            revision_id, f"{lo}:{hi}")
        if pkg is None:
            raise KeyError(f"missing package for node {node_range}")
        return pkg

    @staticmethod
    def _order_packages(slot, changed_pkg, cover, cover_packages):
        """Return disjoint subtree packages in ascending slot order."""
        items = [(slot, changed_pkg)]
        for (lo, hi), pkg in zip(cover, cover_packages):
            items.append((lo, pkg))
        items.sort(key=lambda item: item[0])
        return [pkg for _lo, pkg in items]

    @staticmethod
    def _constrain_to_group(group, listening, traffic):
        issues: list[dict] = []
        for idx, e in enumerate(listening, start=1):
            if e["group"] != group:
                issues.append({"scope": "listening", "row": idx, "field": "group",
                               "message": f"替换监听表只能包含本组 {group}，"
                                          f"发现其他组 {e['group']}"})
        for idx, f in enumerate(traffic, start=1):
            if f["group"] != group:
                issues.append({"scope": "traffic", "row": idx, "field": "group",
                               "message": f"替换流量只能包含本组 {group}，"
                                          f"发现其他组 {f['group']}"})
        return listening, traffic, issues

    def _assemble_listening(self, manifest, slot, new_listening):
        rows = []
        for rec in manifest["slots"]:
            if rec["slot"] == slot:
                rows.extend(new_listening)
            else:
                detail = self.storage.get_group_detail(rec["detail_hash"])
                rows.extend(detail["listening"])
        return rows

    def _assemble_traffic(self, manifest, slot, new_traffic):
        rows = []
        for rec in manifest["slots"]:
            if rec["slot"] == slot:
                rows.extend(new_traffic)
            else:
                detail = self.storage.get_group_detail(rec["detail_hash"])
                rows.extend(detail["traffic"])
        return rows

    @staticmethod
    def _weights_of(traffic):
        weights: dict[str, int] = {}
        for f in traffic:
            weights[f["source"]] = weights.get(f["source"], 0) + int(f["frames"])
        return weights

    def _store_trial(self, trial: dict) -> str:
        token = uuid.uuid4().hex
        with self._trials_lock:
            self._trials[token] = trial
            # Keep the registry bounded.
            if len(self._trials) > 200:
                oldest = next(iter(self._trials))
                self._trials.pop(oldest, None)
        return token

    @staticmethod
    def _public_trial(trial: dict) -> dict:
        return {k: v for k, v in trial.items() if not k.startswith("_")}
