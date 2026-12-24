import hashlib
import os
import tempfile
import unittest
from pathlib import Path


class ArtifactStoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        os.environ["SERVICE_MODULES_DB_PATH"] = str(Path(cls.tmp.name) / "artifacts.sqlite3")
        os.environ["MINICLOUD_ARTIFACTS_ROOT"] = str(Path(cls.tmp.name) / "objects")
        from service_modules import store, artifacts
        store.initialize()
        artifacts.initialize()
        cls.artifacts = artifacts

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_put_read_and_checksum(self):
        item = self.artifacts.put_bytes(
            "../release.apk", b"APK-CONTENT", content_type="application/vnd.android.package-archive",
            metadata={"commit": "abc123"}, owner="tester",
        )
        self.assertEqual(item["filename"], "release.apk")
        self.assertEqual(item["sha256"], hashlib.sha256(b"APK-CONTENT").hexdigest())
        self.assertEqual(self.artifacts.read_bytes(item["id"], owner="tester"), b"APK-CONTENT")
        with self.assertRaises(PermissionError):
            self.artifacts.read_bytes(item["id"], owner="other")

    def test_stream_file_and_delete(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "output.aab"
            path.write_bytes(b"AAB")
            item = self.artifacts.put_file(path, owner="tester")
        self.assertEqual(self.artifacts.read_bytes(item["id"]), b"AAB")
        self.assertTrue(self.artifacts.delete_artifact(item["id"], owner="tester"))
        self.assertIsNone(self.artifacts.get_artifact(item["id"]))

    def test_size_and_metadata_limits(self):
        with self.assertRaises(ValueError):
            self.artifacts.put_bytes("big.bin", b"1234", max_bytes=3)
        with self.assertRaises(ValueError):
            self.artifacts.put_bytes("x.bin", b"x", metadata=["not", "an", "object"])


if __name__ == "__main__":
    unittest.main()
