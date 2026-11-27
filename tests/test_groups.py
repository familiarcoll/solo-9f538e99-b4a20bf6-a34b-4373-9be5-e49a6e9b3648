import math
import os
import shutil
import tempfile
import unittest

from app import create_app
from app import budgettree as bt
from app import grouping
from app.examples import MIXED, SEED
from app.services import ReadLedger


class SegmentTreeMathTest(unittest.TestCase):
    def test_height_is_ceil_log2(self):
        self.assertEqual(bt.tree_height(1), 0)
        self.assertEqual(bt.tree_height(2), 1)
        self.assertEqual(bt.tree_height(3), 2)
        self.assertEqual(bt.tree_height(4), 2)
        self.assertEqual(bt.tree_height(5), 3)
        self.assertEqual(bt.tree_height(8), 3)
        for g in range(1, 33):
            self.assertEqual(
                bt.tree_height(g),
                0 if g == 1 else math.ceil(math.log2(g)))

    def test_complement_cover_partitions_all_other_slots(self):
        for g in range(1, 33):
            real_nodes = set(bt.tree_nodes(g))
            for leaf in range(g):
                cover = bt.complement_cover(leaf, g)
                # At most ceil(log2 G) nodes, and every one is a real node.
                self.assertLessEqual(len(cover), bt.tree_height(g))
                for node in cover:
                    self.assertIn(node, real_nodes)
                covered = []
                for lo, hi in cover:
                    self.assertFalse(lo <= leaf <= hi)
                    covered.extend(range(lo, hi + 1))
                self.assertEqual(covered,
                                 [i for i in range(g) if i != leaf])

    def test_path_nodes_are_real_tree_nodes(self):
        for g in range(1, 33):
            real_nodes = set(bt.tree_nodes(g))
            h = bt.tree_height(g)
            for leaf in range(g):
                path = bt.path_nodes(leaf, g)
                for node in path:
                    self.assertIn(node, real_nodes)
                self.assertEqual(path[0], (0, g - 1))
                self.assertEqual(path[-1], (leaf, leaf))
                # Depth is h or h-1 in an unbalanced tree; never exceeds h+1.
                self.assertLessEqual(len(path), h + 1)
                # Complement cover is exactly the off-path siblings.
                cover = bt.complement_cover(leaf, g)
                self.assertEqual(len(cover), len(path) - 1)

    def test_path_nodes_root_to_leaf(self):
        path = bt.path_nodes(2, 8)
        self.assertEqual(path[0], (0, 7))
        self.assertEqual(path[-1], (2, 2))
        self.assertEqual(len(path), bt.tree_height(8) + 1)


class GroupedTrialTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="drill-group-")
        self.app = create_app({
            "TESTING": True,
            "DB_PATH": os.path.join(self.tmp, "g.db"),
            "PUBLISH_DELAY": 0,
            "PUBLISH_FAIL_RATE": 0,
        })
        self.svc = self.app.extensions["drill_service"]
        self.storage = self.app.extensions["drill_storage"]
        self.client = self.app.test_client()

    def tearDown(self):
        self.storage.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _seed_groups(self):
        # Publish a richer multi-group revision (4 distinct groups).
        result = self.svc.submit_drill(dict(MIXED))
        self.assertTrue(result["ok"], result)
        rev_id = result["revision_id"]
        manifest = grouping.ensure_manifest(self.svc, rev_id)
        return rev_id, manifest

    def test_legacy_seed_materialized_on_first_trial(self):
        # The auto-seeded v1 is an old-format revision with no manifest.
        active = self.svc.active_revision()
        self.assertIsNone(self.storage.get_manifest(active["id"]))
        meta = self.svc.list_groups(active["id"])
        self.assertTrue(meta["ok"])
        # Seed has two groups: 239.10.1.1 and 239.10.2.2.
        self.assertEqual(meta["group_count"], 2)
        self.assertEqual(meta["tree_height"], 1)
        manifest = self.storage.get_manifest(active["id"])
        self.assertIsNotNone(manifest)
        # Whole tree packages were back-filled: 2 leaves + 1 root = 3.
        self.assertEqual(self.storage.count_budget_packages_for(active["id"]), 3)

    def test_trial_read_count_within_ceil_log_plus_two(self):
        rev_id, manifest = self._seed_groups()
        g = manifest["group_count"]
        h = manifest["tree_height"]
        # Change each slot once and assert the read cap.
        for slot in range(g):
            detail = self.svc.group_detail(rev_id, slot)["detail"]
            result = self.svc.trial_group(
                rev_id, slot, detail["listening"], detail["traffic"])
            self.assertTrue(result["ok"], result)
            self.assertLessEqual(result["read_actual"], h + 2)
            self.assertTrue(result["read_within_limit"])
            # Exactly one manifest + h complement summaries, no detail reads.
            self.assertEqual(result["read_breakdown"]["manifests"], 1)
            self.assertEqual(result["read_breakdown"]["budget_summaries"], h)
            self.assertEqual(result["read_breakdown"]["group_details"], 0)

    def test_trial_produces_full_table_matching_full_solve(self):
        rev_id, manifest = self._seed_groups()
        slot = 0
        detail = self.svc.group_detail(rev_id, slot)["detail"]
        result = self.svc.trial_group(
            rev_id, slot, detail["listening"], detail["traffic"])
        self.assertTrue(result["ok"], result)
        # Re-submitting identical group data must reproduce the same table as
        # the active whole revision (same optimisation target).
        active = self.svc.active_snapshot()
        key = lambda rules: sorted(
            (r["source"] or "", r["group"], r["action"], tuple(r["ports"]))
            for r in rules)
        self.assertEqual(key(result["rules"]), key(active["rules"]))
        self.assertEqual(result["entries"], len(active["rules"]))
        self.assertEqual(result["cpu_frames"], active["solver"]["cpu_frames"])

    def test_trial_change_one_group_and_confirm_publishes(self):
        rev_id, manifest = self._seed_groups()
        g = manifest["group_count"]
        h = manifest["tree_height"]
        target_group = manifest["slots"][0]["group"]

        new_listening = [
            {"source": None, "group": target_group, "ports": ["7", "8"]}]
        new_traffic = [
            {"source": "10.20.0.1", "group": target_group, "frames": 60}]
        trial = self.svc.trial_group(rev_id, 0, new_listening, new_traffic)
        self.assertTrue(trial["ok"], trial)
        self.assertIn("trial_token", trial)

        confirm = self.svc.confirm_group_publish(trial["trial_token"])
        self.assertTrue(confirm["ok"], confirm)
        # Only the root-to-leaf path is written per publish (depth + 1),
        # never more than h+1 and well inside the 3h+3 budget.
        expected = len(bt.path_nodes(0, g))
        self.assertEqual(confirm["summaries_written"], expected)
        self.assertLessEqual(confirm["summaries_written"], h + 1)
        self.assertLessEqual(confirm["summaries_written"], 3 * h + 3)
        self.assertTrue(confirm["write_within_limit"])

        new_rev = self.storage.get_revision(confirm["revision_id"])
        self.assertEqual(new_rev["status"], "published")
        # Group count and slot group addresses are preserved.
        new_manifest = self.storage.get_manifest(new_rev["id"])
        self.assertEqual(new_manifest["group_count"], g)
        self.assertEqual([s["group"] for s in new_manifest["slots"]],
                         [s["group"] for s in manifest["slots"]])

        # Only the changed slot points at a new detail; others share hashes.
        for old, new in zip(manifest["slots"], new_manifest["slots"]):
            if old["slot"] == 0:
                self.assertNotEqual(old["detail_hash"], new["detail_hash"])
            else:
                self.assertEqual(old["detail_hash"], new["detail_hash"])

        # The new revision carries a fully usable whole snapshot: replay works.
        replay = self.svc.run_replay(new_rev["id"])
        self.assertTrue(replay["ok"])
        self.assertTrue(replay["all_correct"])

    def test_first_trial_after_publish_also_respects_read_cap(self):
        rev_id, manifest = self._seed_groups()
        target_group = manifest["slots"][1]["group"]
        trial = self.svc.trial_group(
            rev_id, 1,
            [{"source": None, "group": target_group, "ports": ["1"]}],
            [{"source": "10.30.0.9", "group": target_group, "frames": 20}])
        self.assertTrue(trial["ok"], trial)
        new_rev_id = self.svc.confirm_group_publish(
            trial["trial_token"])["revision_id"]

        # Simulate a fresh process: a brand-new service over the same SQLite
        # volume must still honour the read bound on the new version.
        self.svc._trials.clear()
        second = self.svc.trial_group(
            new_rev_id, 0,
            [{"source": None,
              "group": manifest["slots"][0]["group"], "ports": ["2"]}],
            [])
        self.assertTrue(second["ok"], second)
        h = manifest["tree_height"]
        self.assertLessEqual(second["read_actual"], h + 2)

    def test_chain_of_single_group_publishes_keeps_inherited_summaries(self):
        # Changing every group one after another exercises ancestor-revision
        # inheritance of internal summary packages (regression: a pre-order
        # path rebuild once reused a stale on-path child package).
        from app.solver import solve as full_solve
        rev_id, manifest = self._seed_groups()
        g = manifest["group_count"]
        h = manifest["tree_height"]
        current = rev_id
        for slot in range(g):
            group = manifest["slots"][slot]["group"]
            listening = [{"source": None, "group": group,
                          "ports": [str(1 + (slot % 4)), str(2 + (slot % 3))]}]
            traffic = [{"source": f"10.99.{slot}.1", "group": group,
                        "frames": 10 + slot * 7}]
            trial = self.svc.trial_group(current, slot, listening, traffic)
            self.assertTrue(trial["ok"], (slot, trial))
            self.assertLessEqual(trial["read_actual"], h + 2)
            # The incremental table must equal a from-scratch full solve.
            cur_manifest = self.storage.get_manifest(current)
            full_listening = self.svc._assemble_listening(
                cur_manifest, slot, listening)
            full_traffic = self.svc._assemble_traffic(
                cur_manifest, slot, traffic)
            ref = full_solve(full_listening, full_traffic,
                             trial["limits"])
            key = lambda rs: sorted(
                (r["source"] or "", r["group"], r["action"],
                 tuple(r["ports"])) for r in rs)
            self.assertTrue(ref["feasible"])
            self.assertEqual(key(trial["rules"]), key(ref["rules"]))
            self.assertEqual(trial["cpu_frames"], ref["cpu_frames"])

            confirm = self.svc.confirm_group_publish(trial["trial_token"])
            self.assertTrue(confirm["ok"], confirm)
            self.assertLessEqual(confirm["summaries_written"], h + 1)
            current = confirm["revision_id"]

        # Final revision: resolving every leaf and replaying is fully correct.
        replay = self.svc.run_replay(current)
        self.assertTrue(replay["all_correct"])
        final_manifest = self.storage.get_manifest(current)
        self.assertEqual(final_manifest["group_count"], g)

    def test_stale_confirm_is_rejected_and_active_kept(self):
        rev_id, manifest = self._seed_groups()
        target_group = manifest["slots"][0]["group"]
        trial = self.svc.trial_group(
            rev_id, 0,
            [{"source": None, "group": target_group, "ports": ["9"]}],
            [])
        self.assertTrue(trial["ok"], trial)

        # Someone else publishes meanwhile -> active revision changes.
        other = self.svc.trial_group(
            rev_id, 1,
            [{"source": None, "group": manifest["slots"][1]["group"],
              "ports": ["1"]}],
            [])
        self.assertTrue(other["ok"], other)
        pushed = self.svc.confirm_group_publish(other["trial_token"])
        self.assertTrue(pushed["ok"])

        stale = self.svc.confirm_group_publish(trial["trial_token"])
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["code"], "active_version_changed")
        self.assertEqual(stale["active_revision_id"], pushed["revision_id"])
        # The stale token's table was never written.
        self.assertEqual(self.svc.active_revision()["id"],
                         pushed["revision_id"])

    def test_publish_failure_keeps_active_and_summaries(self):
        rev_id, manifest = self._seed_groups()
        target_group = manifest["slots"][0]["group"]
        trial = self.svc.trial_group(
            rev_id, 0,
            [{"source": None, "group": target_group, "ports": ["9"]}],
            [])
        self.assertTrue(trial["ok"], trial)
        before_packages = self.storage.count_budget_packages_for(rev_id)

        failed = self.svc.confirm_group_publish(
            trial["trial_token"], simulate_fail=True)
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["code"], "publish_failed")
        self.assertEqual(self.svc.active_revision()["id"], rev_id)
        # No new manifest/package rows for a failed push.
        self.assertEqual(
            self.storage.count_budget_packages_for(rev_id), before_packages)
        self.assertIsNone(self.storage.get_manifest(rev_id + 100))
        statuses = [r["status"] for r in self.storage.list_revisions()]
        self.assertIn("publish_failed", statuses)

    def test_no_solution_trial_reports_without_publish(self):
        rev_id, manifest = self._seed_groups()
        target_group = manifest["slots"][0]["group"]
        # Four required ports -> every frame must punt; inflate frames beyond
        # the inherited CPU cap.
        trial = self.svc.trial_group(
            rev_id, 0,
            [{"source": None, "group": target_group,
              "ports": ["1", "2", "3", "4"]}],
            [{"source": "10.40.0.1", "group": target_group, "frames": 10_000}])
        self.assertFalse(trial["ok"])
        self.assertEqual(trial["code"], "no_solution")
        self.assertIn("不存在同时满足两项上限", trial["message"])
        # Active version untouched.
        self.assertEqual(self.svc.active_revision()["id"], rev_id)
        self.assertNotIn("trial_token", trial)

    def test_foreign_group_rows_are_rejected(self):
        rev_id, manifest = self._seed_groups()
        other_group = manifest["slots"][1]["group"]
        trial = self.svc.trial_group(
            rev_id, 0,
            [{"source": None, "group": other_group, "ports": ["1"]}],
            [])
        self.assertFalse(trial["ok"])
        self.assertEqual(trial["code"], "invalid_input")

    def test_http_json_trial_and_confirm_flow(self):
        rev_id, manifest = self._seed_groups()
        target_group = manifest["slots"][0]["group"]
        r = self.client.post("/api/group-trial", json={
            "revision_id": rev_id, "slot": 0,
            "listening": [
                {"source": None, "group": target_group, "ports": ["5", "6"]}],
            "traffic": [
                {"source": "10.50.0.1", "group": target_group, "frames": 33}],
        })
        self.assertEqual(r.status_code, 200, r.data)
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertLessEqual(body["read_actual"], body["read_limit"])

        r2 = self.client.post("/api/group-confirm",
                              json={"trial_token": body["trial_token"]})
        self.assertEqual(r2.status_code, 201, r2.data)
        confirmed = r2.get_json()
        self.assertTrue(confirmed["ok"])
        self.assertTrue(confirmed["write_within_limit"])

        # Replay the new version over HTTP and verify correctness.
        r3 = self.client.post("/api/replay",
                              json={"revision_id": confirmed["revision_id"]})
        self.assertEqual(r3.status_code, 200)
        self.assertTrue(r3.get_json()["all_correct"])

    def test_group_drill_page_renders(self):
        r = self.client.get("/group-drill")
        self.assertEqual(r.status_code, 200)
        self.assertIn("单组试算".encode(), r.data)

    def test_seed_payload_still_replayable_after_materialization(self):
        active = self.svc.active_revision()
        grouping.ensure_manifest(self.svc, active["id"])
        replay = self.svc.run_replay(active["id"])
        self.assertTrue(replay["ok"])
        self.assertEqual(replay["cpu_frames"], SEED["limits"]["cpu"])


    def test_trial_served_while_single_group_publish_blocked(self):
        import threading
        import time
        rev_id, manifest = self._seed_groups()

        class Blocking:
            def __init__(self):
                self.entered = threading.Event()
                self.release = threading.Event()

            def push(self, snapshot, *, simulate_fail=False):
                self.entered.set()
                if not self.release.wait(5):
                    raise RuntimeError("timeout")
                return {"transaction": "blk",
                        "entry_count": len(snapshot["rules"])}

        blocker = Blocking()
        self.svc.publisher = blocker
        trial = self.svc.trial_group(
            rev_id, 0,
            [{"source": None, "group": manifest["slots"][0]["group"],
              "ports": ["1"]}], [])
        self.assertTrue(trial["ok"])
        box = {}
        th = threading.Thread(
            target=lambda: box.update(self.svc.confirm_group_publish(
                trial["trial_token"])))
        th.start()
        self.assertTrue(blocker.entered.wait(2))
        try:
            # A trial on another group is served without the publish lock.
            t0 = time.time()
            other = self.svc.trial_group(
                rev_id, 1,
                [{"source": None, "group": manifest["slots"][1]["group"],
                  "ports": ["2"]}], [])
            self.assertLess(time.time() - t0, 2.0)
            self.assertTrue(other["ok"])
        finally:
            blocker.release.set()
            th.join(3)
        self.assertTrue(box.get("ok"))


if __name__ == "__main__":
    unittest.main()
