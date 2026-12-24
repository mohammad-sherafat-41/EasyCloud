import os
import subprocess
import tempfile
import unittest
from pathlib import Path


class PassiveGitSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        os.environ["SERVICE_MODULES_DB_PATH"] = str(Path(cls.tmp.name) / "services.sqlite3")
        os.environ["SERVICE_DATABASE_ROOT"] = str(Path(cls.tmp.name) / "data")
        from service_modules import store
        store.initialize()
        from service_modules import git_sources
        git_sources.initialize()
        cls.git_sources = git_sources

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.repo_tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.repo_tmp.name) / "work"
        self.bare = Path(self.repo_tmp.name) / "remote.git"
        subprocess.run(["git", "init", "-b", "main", str(self.work)], check=True,
                       stdout=subprocess.DEVNULL)
        subprocess.run(["git", "init", "--bare", str(self.bare)], check=True,
                       stdout=subprocess.DEVNULL)
        subprocess.run(["git", "-C", str(self.work), "config", "user.email", "test@example.invalid"], check=True)
        subprocess.run(["git", "-C", str(self.work), "config", "user.name", "Mini Cloud Test"], check=True)
        (self.work / "mobile").mkdir()
        (self.work / "mobile" / "README.md").write_text("first\n", encoding="utf-8")
        self._commit("initial")
        subprocess.run(["git", "-C", str(self.work), "remote", "add", "origin", str(self.bare)], check=True)
        subprocess.run(["git", "-C", str(self.work), "push", "-u", "origin", "main"], check=True,
                       stdout=subprocess.DEVNULL)
        self.source = self.git_sources.add_source(
            "test source", str(self.bare), "main", allow_local_urls=True
        )

    def tearDown(self):
        self.repo_tmp.cleanup()

    def _commit(self, message):
        subprocess.run(["git", "-C", str(self.work), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.work), "commit", "-m", message], check=True,
                       stdout=subprocess.DEVNULL)

    def test_initial_sync_and_folder_change_detection(self):
        first = self.git_sources.sync_source(self.source["id"])
        self.assertTrue(first["initial"])
        self.assertEqual(first["changed_paths"], [])
        (self.work / "mobile" / "Main.kt").write_text("class Main\n", encoding="utf-8")
        (self.work / "README.md").write_text("second\n", encoding="utf-8")
        self._commit("add mobile source")
        subprocess.run(["git", "-C", str(self.work), "push"], check=True,
                       stdout=subprocess.DEVNULL)
        second = self.git_sources.sync_source(self.source["id"])
        self.assertTrue(second["changed"])
        self.assertEqual(set(second["changed_paths"]), {"README.md", "mobile/Main.kt"})
        self.assertEqual(
            self.git_sources.matching_paths(second["changed_paths"], ["mobile/**"]),
            ["mobile/Main.kt"],
        )

    def test_duplicate_sync_is_idempotent(self):
        first = self.git_sources.sync_source(self.source["id"])
        second = self.git_sources.sync_source(self.source["id"])
        self.assertEqual(first["new_sha"], second["new_sha"])
        self.assertFalse(second["changed"])
        self.assertEqual(len(self.git_sources.list_events(self.source["id"])), 1)

    def test_disable_and_url_validation(self):
        self.assertTrue(self.git_sources.set_enabled(self.source["id"], False))
        with self.assertRaises(ValueError):
            self.git_sources.sync_source(self.source["id"])
        with self.assertRaises(ValueError):
            self.git_sources.add_source("bad", "https://user:password@example.com/repo.git")
        with self.assertRaises(ValueError):
            self.git_sources.add_source("bad", "-u", "main")

    def test_path_excludes(self):
        paths = ["mobile/app/Main.kt", "mobile/build/output.apk", "backend/app.py"]
        self.assertEqual(
            self.git_sources.matching_paths(paths, ["mobile/**"], ["**/build/**"]),
            ["mobile/app/Main.kt"],
        )


if __name__ == "__main__":
    unittest.main()
