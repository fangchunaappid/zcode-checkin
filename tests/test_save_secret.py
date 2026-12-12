# -*- coding: utf-8 -*-
import base64
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import nacl.public

import save_secret

PRIVATE_KEY = nacl.public.PrivateKey.generate()
PUBLIC_KEY = base64.b64encode(bytes(PRIVATE_KEY.public_key)).decode("ascii")


class MergeLinesTests(unittest.TestCase):
    def test_new_account_is_appended(self):
        merged, replaced = save_secret.merge_lines("a|tok-a", "b|tok-b")
        self.assertEqual((merged, replaced), ("a|tok-a\nb|tok-b", 0))

    def test_same_credential_replaces_the_old_line(self):
        merged, replaced = save_secret.merge_lines("a|tok-a\nb|tok-b", "b-new|tok-b")
        self.assertEqual((merged, replaced), ("a|tok-a\nb-new|tok-b", 1))

    def test_same_explicit_note_replaces_the_old_line(self):
        merged, replaced = save_secret.merge_lines("主号|tok-old", "主号|tok-new", "ZCode")
        self.assertEqual((merged, replaced), ("主号|tok-new", 1))

    def test_default_note_is_renamed_instead_of_replacing_another_account(self):
        merged, replaced = save_secret.merge_lines("ZCode|tok-a\nZCode-2|tok-b", "ZCode|tok-c", "ZCode")
        self.assertEqual((merged, replaced), ("ZCode|tok-a\nZCode-2|tok-b\nZCode-3|tok-c", 0))

    def test_relogin_with_default_note_replaces_only_the_same_account(self):
        merged, _replaced = save_secret.merge_lines("ZCode|tok-a\nZCode-2|tok-b", "ZCode|tok-b", "ZCode")
        self.assertEqual(merged, "ZCode|tok-a\nZCode-2|tok-b")


class FakeGitHub:
    """代替 GitHub API：记住写入的内容，返回仓库公钥。"""

    def __init__(self, existing=(), token="stored-token", fail_put=0):
        self.existing = list(existing)
        self.token = token
        self.fail_put = fail_put
        self.puts = {}

    def call(self, token, method, path, body=None):
        if path.endswith("/public-key"):
            return 200, {"key": PUBLIC_KEY, "key_id": "key-1"}
        if method == "GET":
            return 200, {"secrets": [{"name": name} for name in self.existing]}
        if self.fail_put:
            return self.fail_put, {"message": "nope"}
        self.puts[path.rsplit("/", 1)[-1]] = body
        self.existing.append(path.rsplit("/", 1)[-1])
        return 201, {}

    def plaintext(self, name):
        sealed = base64.b64decode(self.puts[name]["encrypted_value"])
        return nacl.public.SealedBox(PRIVATE_KEY).decrypt(sealed).decode("utf-8")


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)

        def copy_path(target, name):
            return os.path.join(self.folder.name, "%s__%s.bin" % (target, name))

        self.github = FakeGitHub()
        for item in (patch.object(save_secret, "_copy_path", copy_path),
                     patch.object(save_secret, "_token", lambda: self.github.token),
                     patch.object(save_secret, "_call", self.github.call)):
            item.start()
            self.addCleanup(item.stop)

    def test_first_login_creates_the_secret(self):
        self.assertEqual(save_secret.store("ZCODE_TOKENS", "ZCode|jwt-a", "me/repo"), ("saved", "me/repo"))
        self.assertEqual(self.github.plaintext("ZCODE_TOKENS"), "ZCode|jwt-a")

    def test_second_account_is_appended_and_both_are_kept(self):
        save_secret.store("ZCODE_TOKENS", "ZCode|jwt-a", "me/repo")
        outcome, _detail = save_secret.store("ZCODE_TOKENS", "ZCode|jwt-b", "me/repo", default_note="ZCode")
        self.assertEqual(outcome, "appended")
        self.assertEqual(self.github.plaintext("ZCODE_TOKENS"), "ZCode|jwt-a\nZCode-2|jwt-b")

    def test_existing_secret_without_a_local_copy_is_not_overwritten(self):
        self.github.existing = ["ZCODE_TOKENS"]
        outcome, _detail = save_secret.store("ZCODE_TOKENS", "ZCode|jwt-a", "me/repo")
        self.assertEqual(outcome, "unmerged")
        self.assertEqual(self.github.puts, {})

    def test_github_refusal_and_missing_login_are_reported(self):
        self.assertEqual(save_secret.store("ZCODE_TOKENS", "ZCode|jwt-a", "me/repo", append=False)[0], "saved")
        self.github.fail_put = 403
        self.assertEqual(save_secret.store("ZCODE_TOKENS", "ZCode|jwt-b", "me/repo", append=False)[0], "error")
        self.github.token = ""
        self.assertIn("没有 GitHub 登录", save_secret.store("ZCODE_TOKENS", "ZCode|jwt-b", "me/repo")[1])

    def test_device_style_value_is_overwritten_as_a_whole(self):
        save_secret.store("QODER_DEVICE", "id|host|a|b|c|1|2", "me/repo", append=False)
        save_secret.store("QODER_DEVICE", "id|host|d|e|f|3|4", "me/repo", append=False)
        self.assertEqual(self.github.plaintext("QODER_DEVICE"), "id|host|d|e|f|3|4")

    def test_local_copy_round_trip(self):
        path = os.path.join(self.folder.name, "copy.bin")
        with patch.object(save_secret, "_copy_path", lambda *_args: path):
            save_secret._remember("me/repo", "S", "x|y\nz|w")
            self.assertEqual(save_secret._previous("me/repo", "S"), "x|y\nz|w")
        with open(path, "rb") as handle:
            raw = handle.read()
        if sys.platform.startswith("win"):
            self.assertTrue(raw.startswith(b"dpapi:"))       # 本机副本已加密，明文不在文件里
            self.assertNotIn(b"z|w", raw)

    def test_target_falls_back_to_the_origin_remote(self):
        self.assertEqual(save_secret.resolve_target(" me/repo/ "), "me/repo")
        self.assertEqual(save_secret.resolve_target("https://github.com/me/repo.git"), "me/repo")
        origin = "https://github.com/someone/something.git"

        class Result:
            stdout = origin.encode("utf-8")

        with patch.object(save_secret.subprocess, "run", return_value=Result()):
            self.assertEqual(save_secret.resolve_target(""), "someone/something")


if __name__ == "__main__":
    unittest.main()
