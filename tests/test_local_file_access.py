"""When serving, chat requests may only read local files inside the requesting user's allowed directories"""
import asyncio
import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import importlib

main = importlib.import_module("llms.main")
from llms.execution_context import chat_user_scope
from llms.main import process_chat


def file_chat(url):
    return {"model": "m", "messages": [{"role": "user", "content": [
        {"type": "file", "file": {"file_data": url, "filename": "f.txt"}}]}]}


class TestLocalFileAccess(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.home = os.path.join(self.temp_dir, ".llms")
        self.alice_dir = os.path.join(self.temp_dir, "alice")
        os.makedirs(self.alice_dir)
        self.alice_file = os.path.join(self.alice_dir, "notes.txt")
        with open(self.alice_file, "w") as f:
            f.write("alice-notes")
        self.victim_file = os.path.join(self.home, "user", "victim", "credentials", "secret.txt")
        os.makedirs(os.path.dirname(self.victim_file))
        with open(self.victim_file, "w") as f:
            f.write("victim-secret")
        cache_file = os.path.join(self.home, "cache", "ab", "own.txt")
        os.makedirs(os.path.dirname(cache_file))
        with open(cache_file, "w") as f:
            f.write("cached")

        self.app = MagicMock()
        self.app.is_auth_enabled.return_value = True
        self.app.resolve_allowed_directories.side_effect = lambda user=None: [self.alice_dir] if user == "alice" else []
        self.patches = [
            patch.dict(os.environ, {"LLMS_HOME": self.home}),
            patch.object(main, "g_app", self.app),
            patch.object(main, "g_restrict_local_files", True),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def run_chat(self, url, user):
        async def run():
            token = chat_user_scope.set({"user": user} if user is not None else None)
            try:
                return await process_chat(file_chat(url))
            finally:
                chat_user_scope.reset(token)
        return asyncio.run(run())

    def file_data(self, chat):
        return chat["messages"][0]["content"][0]["file"]["file_data"]

    def test_reads_files_in_the_users_allowed_dirs(self):
        self.assertTrue(self.file_data(self.run_chat(self.alice_file, "alice")).startswith("data:"))

    def test_rejects_local_files_outside_the_users_allowed_dirs(self):
        for path in [self.victim_file, "/etc/passwd", os.path.join(self.alice_dir, "..", ".llms", "user", "victim",
                                                                   "credentials", "secret.txt")]:
            with self.assertRaises(PermissionError, msg=path):
                self.run_chat(path, "alice")

    def test_rejects_local_files_without_a_signed_in_user(self):
        with self.assertRaises(PermissionError):
            self.run_chat(self.alice_file, None)

    def test_rejects_cache_traversal(self):
        with self.assertRaises(Exception):
            self.run_chat("/~cache/../user/victim/credentials/secret.txt", "alice")

    def test_reads_cache_entries(self):
        self.assertTrue(self.file_data(self.run_chat("/~cache/ab/own.txt", "alice")).startswith("data:"))

    def test_cli_can_read_any_local_file(self):
        with patch.object(main, "g_restrict_local_files", False):
            self.assertTrue(self.file_data(self.run_chat(self.victim_file, None)).startswith("data:"))


if __name__ == "__main__":
    unittest.main()
