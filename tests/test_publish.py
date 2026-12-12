import hashlib
import os
import subprocess
import urllib.error
from datetime import datetime, timezone
import sys
import tempfile
import unittest
from copy import deepcopy
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import publish


SHA = "1" * 40
RUN = {
    "path": publish.WORKFLOW, "workflow_id": 12345,
    "head_sha": SHA, "event": "push", "head_branch": "CI-test",
    "repository": {"full_name": publish.SOURCE},
    "head_repository": {"full_name": publish.SOURCE},
}


class PublisherTests(unittest.TestCase):
    @patch.object(publish, "workflow_id", return_value=12345)
    def test_trusted_push_and_manual_ancestor(self, _):
        publish.trusted_run(RUN, SHA)
        manual = dict(RUN, event="workflow_dispatch", head_branch="master", head_sha="2" * 40)
        with patch.object(publish, "source_api", return_value={"status": "ahead"}):
            publish.trusted_run(manual, SHA)
        with patch.object(publish, "source_api", return_value={"status": "diverged"}):
            with self.assertRaises(ValueError):
                publish.trusted_run(manual, SHA)

    @patch.object(publish, "workflow_id", return_value=12345)
    def test_rejects_pr_fork_wrong_sha_and_other_workflow(self, _):
        variants = [dict(RUN, event="pull_request"), dict(RUN, head_sha="3" * 40),
                    dict(RUN, head_repository={"full_name": "fork/repo"}), dict(RUN, workflow_id=1)]
        for run in variants:
            with self.subTest(run=run), self.assertRaises(ValueError):
                publish.trusted_run(run, SHA)

    def test_incomplete_or_modified_manifest(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive, manifest = [root / n for n in publish.pair_names(SHA)]
            with zipfile.ZipFile(archive, "w") as db:
                db.writestr("Standard/Database.xml", b"<Ui/>")
            valid = hashlib.sha256(b"<Ui/>").hexdigest()
            manifest.write_text(f"{valid}  Standard/Database.xml\n")
            publish.verify_pair(archive, manifest)
            for suffix in (".sha512", ".sha256.bak", ""):
                with self.subTest(suffix=suffix):
                    other = manifest.with_suffix(suffix)
                    other.write_bytes(manifest.read_bytes())
                    with self.assertRaises(ValueError):
                        publish.verify_pair(archive, other)
            for bad in ("", f"{valid}  ../other\n", f"{'0'*64}  Standard/Database.xml\n"):
                manifest.write_text(bad)
                with self.assertRaises(ValueError):
                    publish.verify_pair(archive, manifest)

    def test_file_hash_rotation_preserves_asset_digests_and_legacy_names(self):
        # Exercise an equal-width replacement and a longer digest without
        # enabling either algorithm on the live publisher.
        for name, factory in (("sha3-256", hashlib.sha3_256), ("sha384", hashlib.sha384)):
            with self.subTest(name=name), patch.dict(publish.FILE_HASHES, {name: factory}):
                self.check_rotation(name, factory)

    def check_rotation(self, algorithm, factory):
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(publish, "tracked_paths", return_value=["data.lua"]):
            root = Path(temp)
            (root / "db").mkdir()
            data = b"return 1\n"
            (root / "db/data.lua").write_bytes(data)
            archive, manifest = [root / n for n in publish.pair_names(SHA, algorithm)]
            publish.reproduce(SHA, root, archive, manifest)
            self.assertEqual(publish.verify_pair(archive, manifest),
                             {"data.lua": factory(data).hexdigest()})
            payload = "-".join(hashlib.sha256(f.read_bytes()).hexdigest() for f in (archive, manifest))
            receipt = publish.parse_receipt(SHA, f"{algorithm}-{payload}")
            self.assertEqual(receipt, {f.name: publish.file_digest(f) for f in (archive, manifest)})
            self.assertIn(f"db-sha1-{SHA}.sha256", publish.parse_receipt(SHA, payload))
            with patch.object(publish, "source_bundle", return_value=(RUN, {"digest": "test"}, receipt)), \
                 patch.object(publish, "download", return_value=False):
                publish.prepare(SHA, "123", root / "output", root)
            self.assertEqual((root / "output" / manifest.name).read_bytes(), manifest.read_bytes())
            manifest.write_text(f"{hashlib.sha256(data).hexdigest()}  data.lua\n")
            with self.assertRaises(ValueError):
                publish.verify_pair(archive, manifest)

    def test_digest_is_required_for_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            with patch.object(publish, "source_bundle", return_value=(RUN, {}, None)), \
                 patch.object(publish, "download", return_value=False), \
                 patch.object(publish, "reproduce") as reproduce, self.assertRaises(ValueError):
                publish.prepare(SHA, "123", directory, directory)
            reproduce.assert_not_called()

    def test_historical_artifact_must_match_the_git_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            (directory / "db").mkdir()
            (directory / "db" / "data.lua").write_bytes(b"tracked")
            with patch.object(publish, "source_bundle", return_value=(RUN, {}, None)), \
                 patch.object(publish, "download", return_value=True), \
                 patch.object(publish, "tracked_paths", return_value=["data.lua"]), \
                 patch.object(publish, "unpack_pair", return_value={"data.lua": "0" * 64}):
                with self.assertRaisesRegex(ValueError, "differs from its tracked Git snapshot"):
                    publish.prepare(SHA, "123", directory, directory)

    def test_source_workflow_identity_survives_repository_migration(self):
        publish.workflow_id.cache_clear()
        self.addCleanup(publish.workflow_id.cache_clear)
        with patch.object(publish, "source_api", return_value={"path": publish.WORKFLOW, "id": 777}) as api:
            publish.trusted_run(dict(RUN, workflow_id=777), SHA)
            with self.assertRaises(ValueError):
                publish.trusted_run(RUN, SHA)
            api.assert_called_once_with("actions/workflows/ParserDistribution.yml")

    def test_utc_committer_iso_week(self):
        def metadata(date):
            return {"sha": SHA, "author": {"date": "2000-01-01T00:00:00Z"}, "committer": {"date": date}}
        for timestamp, tag in [("2021-01-04T00:30:00+02:00", "db-2020-W53"),
                               ("2025-12-28T23:30:00-02:00", "db-2026-W01")]:
            with patch.object(publish, "source_api", return_value=metadata(timestamp)):
                self.assertEqual(publish.weekly_tag(SHA), tag)

    def test_sha256_git_checkout(self):
        with tempfile.TemporaryDirectory() as temp:
            repo = Path(temp)
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()
            git("init", "--quiet", "--object-format=sha256")
            (repo / "db").mkdir()
            (repo / "db/data.lua").write_bytes(b"return 1\n")
            git("add", "db")
            git("-c", "user.name=Test", "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false",
                "commit", "-qm", "Fixture")
            sha = git("rev-parse", "HEAD")
            self.assertEqual(publish.tracked_paths(sha, repo), ["data.lua"])
            with self.assertRaisesRegex(ValueError, "object format"):
                publish.tracked_paths(SHA, repo)
            names = publish.pair_names(sha)
            self.assertEqual(names[0], f"db-sha256-{sha}.zip")
            for bad in ("a" * 41, "a" * 63, "A" * 64, "x" * 40):
                with self.assertRaises(ValueError):
                    publish.pair_names(bad)

    def receipt_responses(self, sha, fields):
        key = publish.asset_key(sha)
        origin = {"id": 7, "head_sha": sha, "head_branch": "CI-test",
                  "repository_id": 1, "head_repository_id": 1}
        artifact = {"name": f"db-bundle-{key}", "workflow_run": origin, "expired": False,
                    "created_at": datetime.now(timezone.utc).isoformat(), "digest": "sha256:" + "e" * 64}
        proof = dict(artifact, name=f"db-proof-{key}-{fields}")
        jobs = [{"name": "build", "labels": ["windows-latest"], "conclusion": "success"}]
        return [dict(RUN, head_sha=sha), {"jobs": jobs}, {"total_count": 2, "artifacts": [artifact, proof]}]

    @patch.object(publish, "workflow_id", return_value=12345)
    def test_explicit_and_legacy_file_hashes_for_both_git_formats(self, _):
        archive, manifest = "a" * 64, "b" * 64
        for sha in (SHA, "2" * 64):
            expected = dict(zip(publish.pair_names(sha), ("sha256:" + archive, "sha256:" + manifest)))
            for prefix in ("sha256-", ""):
                with self.subTest(sha=sha, prefix=prefix):
                    replies = self.receipt_responses(sha, f"{prefix}{archive}-{manifest}")
                    with patch.object(publish, "source_api", side_effect=replies):
                        self.assertEqual(publish.source_bundle(sha, "7")[2], expected)
                    # Discover the same proof and audit it against the original run.
                    discovery = [replies[-1], *replies, {"status": "ahead"}]
                    with patch.object(publish, "source_api", side_effect=discovery), \
                         patch.object(publish, "weekly_tag", return_value="db-2026-W50"), \
                         patch.object(publish, "release_info", return_value=None):
                        self.assertEqual(list(publish.recent_receipts()), [(sha, "7")])

    @patch.object(publish, "workflow_id", return_value=12345)
    def test_invalid_receipts_are_rejected_and_never_scheduled(self, _):
        archive, manifest = "a" * 64, "b" * 64
        for fields in (f"sha3-256-{archive}-{manifest}", f"sha384-{archive}-{manifest}",
                       f"sha512-{archive}-{manifest}", f"sha256-{archive[:-1]}-{manifest}",
                       f"sha256-{archive}-{manifest}0", f"sha256-{archive}-{manifest.upper()}",
                       f"sha256-{archive}-{manifest}-extra", f"{archive}-{manifest[:-1]}"):
            with self.subTest(fields=fields):
                replies = self.receipt_responses(SHA, fields)
                with patch.object(publish, "source_api", side_effect=replies), self.assertRaises(ValueError):
                    publish.source_bundle(SHA, "7")
                with patch.object(publish, "source_api", return_value=replies[-1]), \
                     patch.object(publish, "weekly_tag", side_effect=AssertionError("Invalid proof reached lookup")):
                    self.assertEqual(list(publish.recent_receipts()), [])

    def test_discovery_reuses_week_and_skips_verified_pairs(self):
        shas = (SHA, "a" * 64)
        tag = "db-2026-W01"
        origin = "CI-test https://github.com/ATTWoWAddon/AllTheThings/actions/runs/7"
        inventory = {"tagName": tag, "name": tag, "isDraft": False, "isPrerelease": False, "assets": []}
        receipts = []
        for sha in shas:
            zip_hash, manifest_hash = "2" * 64, "3" * 64
            for name, digest in zip(publish.pair_names(sha), (zip_hash, manifest_hash)):
                inventory["assets"].append({"name": name, "digest": "sha256:" + digest,
                                            "state": "uploaded", "label": f"{name} | {origin}"})
            # Both name formats must advertise the exact pair for the fast path.
            prefix = "sha256-" if sha == SHA else ""
            receipts.append({"name": f"db-proof-{publish.asset_key(sha)}-{prefix}{zip_hash}-{manifest_hash}",
                             "created_at": datetime.now(timezone.utc).isoformat(), "expired":False,
                             "workflow_run":{"id":7, "head_branch":"CI-test", "repository_id":1,
                                             "head_repository_id":1}})
        # An invalid hash format/OID pairing never causes a lookup.
        receipts.append(dict(receipts[0], name=receipts[0]["name"].replace("sha1-", "sha256-")))
        with patch.object(publish, "source_api", return_value={"artifacts": receipts}), \
             patch.object(publish, "weekly_tag", return_value=tag) as weeks, \
             patch.object(publish, "release_info", return_value=inventory) as releases, \
             patch.object(publish, "source_bundle") as audit:
            self.assertEqual(list(publish.recent_receipts()), [])
            self.assertEqual(weeks.call_count, 2)
            releases.assert_called_once_with(tag)
            audit.assert_not_called()

    def test_schedule_checks_only_missing_pushes_against_their_original_branch(self):
        zip_hash, manifest_hash = "a" * 64, "b" * 64
        receipt = dict(zip(publish.pair_names(SHA), ("sha256:" + zip_hash, "sha256:" + manifest_hash)))
        proof = {"name": f"db-proof-{publish.asset_key(SHA)}-{zip_hash}-{manifest_hash}",
                 "created_at": datetime.now(timezone.utc).isoformat(), "expired": False,
                 "workflow_run": {"id": 7, "head_branch": "CI-test", "repository_id": 1,
                                  "head_repository_id": 1}}
        for status in ("identical", "ahead", "diverged", "behind"):
            with self.subTest(status=status), \
                 patch.object(publish, "source_api", side_effect=[{"artifacts": [proof]}, {"status": status}]) as api, \
                 patch.object(publish, "weekly_tag", return_value="db-2026-W50"), \
                 patch.object(publish, "release_info", return_value=None), \
                 patch.object(publish, "source_bundle", return_value=(RUN, {}, receipt)):
                expected = [(SHA, "7")] if status in ("identical", "ahead") else []
                self.assertEqual(list(publish.recent_receipts()), expected)
                api.assert_called_with(f"compare/{SHA}...CI-test?per_page=1")

    def test_schedule_preserves_manual_backfills_and_fails_closed_on_api_errors(self):
        manual = dict(RUN, event="workflow_dispatch", head_branch="master", head_sha="2" * 40)
        with patch.object(publish, "source_api") as api:
            self.assertTrue(publish.eligible_for_schedule(manual, SHA))
            api.assert_not_called()
        for error in (urllib.error.HTTPError("compare", 404, "Not Found", None, None),
                      RuntimeError("gh: Not Found (HTTP 404)")):
            with patch.object(publish, "source_api", side_effect=error):
                self.assertFalse(publish.eligible_for_schedule(RUN, SHA))
        with patch.object(publish, "source_api", side_effect=RuntimeError("HTTP 503")):
            with self.assertRaisesRegex(RuntimeError, "503"):
                publish.eligible_for_schedule(RUN, SHA)
        with patch.object(publish, "source_api", return_value={"status": "unknown"}):
            with self.assertRaisesRegex(RuntimeError, "Unexpected comparison status"):
                publish.eligible_for_schedule(RUN, SHA)

    def test_queued_schedule_rechecks_reachability_before_writing(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            for name in publish.pair_names(SHA):
                (output / name).write_bytes(b"test")
            expected = {name: publish.file_digest(output / name) for name in publish.pair_names(SHA)}
            record = {"commit": SHA, "run_id": "7", "artifact_digest": "bundle-hash", "assets": expected}
            (output / "verification.json").write_text(publish.json.dumps(record))
            with patch.object(publish, "source_bundle", return_value=(RUN, {"digest": "bundle-hash"}, expected)), \
                 patch.object(publish, "verify_pair"), patch.object(publish, "release_info", return_value=None), \
                 patch.object(publish, "weekly_tag", return_value="db-2026-W50"), \
                 patch.object(publish, "source_api", return_value={"status": "diverged"}) as api, \
                 patch.object(publish, "publish_week") as write:
                with patch.dict(os.environ, GITHUB_EVENT_NAME="schedule"):
                    publish.publish(SHA, "7", output)
                api.assert_called_once_with(f"compare/{SHA}...CI-test?per_page=1")
                write.assert_not_called()
                with patch.dict(os.environ, GITHUB_EVENT_NAME="workflow_dispatch"):
                    publish.publish(SHA, "7", output)
                write.assert_called_once()

    def test_release_inventory_reads_all_asset_pages(self):
        import json
        data = {"databaseId": 777, "name": "week"}
        pages = [[{"name": str(i)} for i in range(100)], [{"name": "target"}]]
        with patch.object(publish, "gh", side_effect=[json.dumps(data), json.dumps(pages)]) as query:
            found = publish.release_info("db-2026-W01")
            self.assertEqual(len(found["assets"]), 101)
            self.assertEqual(found["assets"][-1]["name"], "target")
            self.assertIn("--paginate", query.call_args.args)
            self.assertIn("--slurp", query.call_args.args)

    def test_verified_legacy_release_is_only_read(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            files = [output / n for n in publish.pair_names(SHA)]
            for f in files:
                f.write_bytes(b"original")
            expected = {f.name: publish.file_digest(f) for f in files}
            record = {"commit": SHA, "run_id": "7", "artifact_digest": "bundle-hash", "assets": expected}
            (output / "verification.json").write_text(publish.json.dumps(record))
            legacy = {"tagName": f"db-{SHA}", "name": SHA, "isDraft": False, "isPrerelease": True,
                      "url": "existing", "assets": [{"name": f.name, "digest": expected[f.name]} for f in files]}
            with patch.object(publish, "source_bundle", return_value=(RUN, {"digest":"bundle-hash"}, expected)), \
                 patch.object(publish, "verify_pair"), patch.object(publish, "verify_public_assets") as public, \
                 patch.object(publish, "release_info", return_value=legacy) as inventory, \
                 patch.object(publish, "gh") as gh:
                publish.publish(SHA, "7", output)
                inventory.assert_called_once_with(f"db-{SHA}")
                public.assert_called_once_with(f"db-{SHA}", expected)
                gh.assert_not_called()
            legacy["assets"][0]["digest"] = "changed"
            with self.assertRaisesRegex(ValueError, "differs"):
                publish.verify_legacy(legacy, SHA, expected)


class WeeklyUploadTests(unittest.TestCase):
    def setUp(self):
        self.tag = "db-2026-W01"
        self.state = None
        self.calls = []
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        for name, replacement in [("release_info", lambda tag: deepcopy(self.state)), ("gh", self.gh),
                                  ("verify_public_assets", lambda tag, expected: None)]:
            patcher = patch.object(publish, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def pair(self, sha):
        files = [Path(self.directory.name) / n for n in publish.pair_names(sha)]
        for p in files:
            p.write_text(p.name)
        return files, {p.name: publish.file_digest(p) for p in files}

    def gh(self, command, verb, tag, *args):
        self.calls.append((verb, args))
        if verb == "create":
            self.assertIsNone(self.state)
            self.assertIn("--draft", args)
            self.assertIn("--latest=false", args)
            self.assertNotIn("--prerelease", args)
            self.state = {"name":tag, "tagName":tag, "url":"weekly", "assets":[],
                          "isDraft":True, "isPrerelease":False}
        elif verb == "upload":
            file, label = args[0].split("#")
            path = Path(file)
            self.assertNotIn(path.name, {a["name"] for a in self.state["assets"]})
            self.state["assets"].append({"name":path.name, "digest":publish.file_digest(path),
                                         "state":"uploaded", "label":label})
        elif verb == "edit":
            self.state["isDraft"] = False
        else:
            self.fail(f"Unexpected operation {verb}")

    def test_two_commits_one_week_resume_and_preserve(self):
        a, ah = self.pair(SHA)
        b, bh = self.pair("b"*64)
        origin = "CI-test https://github.com/ATTWoWAddon/AllTheThings/actions/runs/23"
        master = "master https://github.com/ATTWoWAddon/AllTheThings/actions/runs/34"
        publish.publish_week(self.tag, a, ah, origin)
        first = deepcopy(self.state["assets"])
        # Earlier attempt published this ZIP but not its manifest.
        self.gh("release", "upload", self.tag, f"{b[0]}#{b[0].name} | {master}")
        self.calls.clear()
        publish.publish_week(self.tag, b, bh, "master https://github.com/ATTWoWAddon/AllTheThings/actions/runs/55")
        self.assertEqual([op for op, args in self.calls], ["upload"])
        self.assertEqual(self.state["assets"][:2], first)
        self.assertEqual(self.state["assets"][-1]["label"], f"{b[1].name} | {master}")
        for asset in self.state["assets"]:
            self.assertTrue(asset["label"].startswith(asset["name"] + " | "))
        self.assertEqual(len(self.state["assets"]), 4)
        self.calls.clear()
        publish.publish_week(self.tag, a, ah, origin)
        self.assertEqual(self.calls, [])

    def test_labels_must_identify_the_file_and_same_run(self):
        files, expected = self.pair(SHA)
        origin = "master https://github.com/ATTWoWAddon/AllTheThings/actions/runs/20"
        publish.publish_week(self.tag, files, expected, origin)
        manifest = self.state["assets"][1]
        manifest["label"] = f"{files[0].name} | {origin}"
        with self.assertRaisesRegex(ValueError, "filename"):
            publish.weekly_pair(self.state, self.tag, expected)
        manifest["label"] = f"{files[1].name} | {origin}2"
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            publish.weekly_pair(self.state, self.tag, expected)

    def test_partial_pair_conflict_and_capacity_are_non_destructive(self):
        a, ah = self.pair(SHA)
        origin = "CI-test https://github.com/ATTWoWAddon/AllTheThings/actions/runs/23"
        self.gh("release", "create", self.tag, "--draft", "--latest=false")
        self.gh("release", "upload", self.tag, f"{a[0]}#{a[0].name} | {origin}")
        self.calls.clear()
        with patch.object(publish, "ASSET_LIMIT", 1), self.assertRaisesRegex(ValueError,"asset limit"):
            publish.publish_week(self.tag, a, ah, origin)
        self.state["assets"][0]["digest"] = "mismatch"
        with self.assertRaisesRegex(ValueError, "differs"):
            publish.publish_week(self.tag, a, ah, origin)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
