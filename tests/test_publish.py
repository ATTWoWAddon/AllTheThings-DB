import hashlib
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import publish


SHA = "1" * 40
RUN = {
    "path": publish.WORKFLOW, "workflow_id": publish.WORKFLOW_ID,
    "head_sha": SHA, "event": "push", "head_branch": "CI-test",
    "repository": {"full_name": publish.SOURCE},
    "head_repository": {"full_name": publish.SOURCE},
}


class PublisherTests(unittest.TestCase):
    def test_trusted_push_and_manual_ancestor(self):
        publish.trusted_run(RUN, SHA)
        manual = dict(RUN, event="workflow_dispatch", head_branch="master", head_sha="2" * 40)
        with patch.object(publish, "source_api", return_value={"status": "ahead"}):
            publish.trusted_run(manual, SHA)
        with patch.object(publish, "source_api", return_value={"status": "diverged"}):
            with self.assertRaises(ValueError):
                publish.trusted_run(manual, SHA)

    def test_rejects_pr_fork_wrong_sha_and_other_workflow(self):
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
            for bad in ("", f"{valid}  ../other\n", f"{'0'*64}  Standard/Database.xml\n"):
                manifest.write_text(bad)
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

    def test_partial_draft_and_conflicting_existing_asset(self):
        names = publish.pair_names(SHA)
        expected = {name: "sha256:" + "2" * 64 for name in names}
        release = {"tagName": f"db-{SHA}", "name": SHA, "assets": [{"name": names[0], "digest": expected[names[0]]}]}
        self.assertEqual(publish.verify_release(release, SHA, expected, partial=True), {names[0]})
        with self.assertRaises(ValueError):
            publish.verify_release(release, SHA, expected)
        release["assets"][0]["digest"] = "sha256:" + "3" * 64
        with self.assertRaises(ValueError):
            publish.verify_release(release, SHA, expected, partial=True)


if __name__ == "__main__":
    unittest.main()
