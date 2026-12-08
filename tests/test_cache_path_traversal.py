"""GHSA-m228-3j37-cgf5: user supplied /~cache/{tail} refs must not escape ~/.llms/cache"""
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from llms.main import AppExtensions, get_cache_path, get_cache_url_file, get_cache_url_path


class TestCachePathTraversal(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.home = os.path.join(self.temp_dir, ".llms")
        self.env = patch.dict(os.environ, {"LLMS_HOME": self.home})
        self.env.start()
        self.cache_dir = os.path.join(self.home, "cache")

    def tearDown(self):
        self.env.stop()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_resolves_cache_entries(self):
        for tail in ["ab/ab12cd.png", "aa/document.md",
                     "ff/ff58a8c9562ca677fd126f5216d827e61167dbd44dc2dcdee10bc2bcc7285fb5.txt"]:
            self.assertEqual(get_cache_url_path(tail), os.path.join(self.cache_dir, *tail.split("/")), tail)

    def test_rejects_traversal_and_non_cache_entries(self):
        for tail in [
            "../user/victim/credentials/openai_subscription.json",
            "..%2fuser%2fvictim%2fprefs.json",
            "ab/../../user/victim/prefs.json",
            "ab/../../../.llms-backup/x.txt",
            "ab\\..\\..\\user\\victim\\prefs.json",
            "pdf/victim/main.typ",
            "ab/.info.json",
            "ab/..",
            "/etc/passwd",
            "ab/sub/file.png",
            "",
            None,
        ]:
            self.assertIsNone(get_cache_url_path(tail), tail)

    def test_chat_cache_refs_reject_traversal(self):
        with self.assertRaises(Exception):
            get_cache_url_file("/~cache/../user/victim/credentials/openai_subscription.json")
        self.assertEqual(get_cache_url_file("/~cache/ab/x.png"), os.path.join(self.cache_dir, "ab", "x.png"))

    def test_get_cache_path_is_contained_to_cache_dir(self):
        with self.assertRaises(PermissionError):
            get_cache_path("../user/victim/prefs.json")
        with self.assertRaises(PermissionError):
            get_cache_path("../cache-other/x")
        self.assertEqual(get_cache_path(), self.cache_dir)
        # internal callers can still use other cache dirs, e.g. the pdf mirror
        self.assertEqual(get_cache_path(os.path.join("pdf", "alice")), os.path.join(self.cache_dir, "pdf", "alice"))

    def test_get_user_path_rejects_names_that_are_not_a_single_segment(self):
        for user in ["..", ".", "../user/victim", "a/b", "a\\b", "/etc"]:
            with self.assertRaises(PermissionError, msg=user):
                AppExtensions.get_user_path(None, user)

    def test_get_user_path_resolves_valid_names(self):
        self.assertEqual(AppExtensions.get_user_path(None, "alice@example.org"),
                         os.path.join(self.home, "user", "alice@example.org"))
        self.assertEqual(AppExtensions.get_user_path(None, None), os.path.join(self.home, "user", "default"))


if __name__ == "__main__":
    unittest.main()
