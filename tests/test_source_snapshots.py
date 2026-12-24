import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path


class SourceSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        os.environ.pop("MINICLOUD_OBJECT_STORE_BUCKET", None)
        root = Path(self.temp.name)
        os.environ["SERVICE_MODULES_DB_PATH"] = str(root / "services.sqlite3")
        os.environ["MINICLOUD_ARTIFACTS_ROOT"] = str(root / "artifacts")
        from service_modules import store, artifacts, git_sources, source_snapshots
        store.initialize()
        artifacts.initialize()
        git_sources.initialize()
        self.git_sources = git_sources
        self.snapshots = source_snapshots
        self.work = root / "work"
        self.remote = root / "remote.git"
        subprocess.run(["git", "init", "-b", "main", str(self.work)], check=True,
                       stdout=subprocess.DEVNULL)
        subprocess.run(["git", "init", "--bare", str(self.remote)], check=True,
                       stdout=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(self.work), "config", "user.email",
                        "test@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(self.work), "config", "user.name",
                        "Snapshot Test"], check=True)
        (self.work / "app").mkdir()
        (self.work / "app" / "README.md").write_text("pinned source\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.work), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.work), "commit", "-m", "snapshot"],
                       check=True, stdout=subprocess.DEVNULL)
        self.sha = subprocess.check_output(
            ["git", "-C", str(self.work), "rev-parse", "HEAD"], text=True
        ).strip()
        subprocess.run(["git", "-C", str(self.work), "remote", "add",
                        "origin", str(self.remote)], check=True)
        subprocess.run(["git", "-C", str(self.work), "push", "-u", "origin", "main"],
                       check=True, stdout=subprocess.DEVNULL)
        self.source = git_sources.add_source(
            "snapshot-test", str(self.remote), "main", allow_local_urls=True
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_exports_exact_commit_to_artifact(self):
        result = self.snapshots.create_snapshot(self.source["id"], self.sha)
        self.assertEqual(result["commit_sha"], self.sha)
        self.assertTrue(result["immutable"])
        from service_modules import artifacts
        raw = artifacts.read_bytes(result["artifact_id"])
        archive_path = Path(self.temp.name) / "snapshot.tar"
        archive_path.write_bytes(raw)
        with tarfile.open(archive_path) as archive:
            self.assertIn("app/README.md", archive.getnames())
            self.assertEqual(archive.extractfile("app/README.md").read(), b"pinned source\n")

    def test_requires_full_sha(self):
        with self.assertRaises(ValueError):
            self.snapshots.create_snapshot(self.source["id"], "main")


if __name__ == "__main__":
    unittest.main()
