import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import auth


class PasswordSecurityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.password = "test-only-password-20-characters"
        cls.cfg = auth.create_config(cls.password)

    def test_password_hash_and_wrong_password(self):
        self.assertTrue(auth.verify_password(self.password, self.cfg))
        self.assertFalse(auth.verify_password("incorrect", self.cfg))
        self.assertFalse(auth.verify_password("x" * 257, self.cfg))
        self.assertNotIn(self.password, json.dumps(self.cfg))
        self.assertNotEqual(auth.create_config(self.password)["hash"], self.cfg["hash"])

    def test_reject_short_password_and_invalid_configuration(self):
        with self.assertRaises(ValueError):
            auth.create_config("short")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "auth.json"
            path.write_text(json.dumps({**self.cfg, "iterations": 1}))
            with self.assertRaises(ValueError):
                auth.load_config(path)

    def test_ten_character_password_boundary(self):
        password = "A8k!p2X7q9"
        self.assertTrue(auth.verify_password(password, auth.create_config(password)))
        with self.assertRaises(ValueError):
            auth.create_config(password[:-1])

    def test_lock_survives_new_connection_and_expires(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "auth.db"
            for i in range(4):
                self.assertEqual(auth.authenticate("wrong", self.cfg, path, now=1000+i), (False, 0))
            self.assertEqual(auth.authenticate("wrong", self.cfg, path, now=1004), (False, 900))
            self.assertEqual(auth.authenticate(self.password, self.cfg, path, now=1005), (False, 899))
            self.assertEqual(auth.authenticate(self.password, self.cfg, path, now=1904), (True, 0))

    def test_success_resets_failure_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "auth.db"
            for i in range(4):
                auth.authenticate("wrong", self.cfg, path, now=1000+i)
            self.assertEqual(auth.authenticate(self.password, self.cfg, path, now=1004), (True, 0))
            self.assertEqual(auth.authenticate("wrong", self.cfg, path, now=1005), (False, 0))

    def test_expired_and_rotated_credentials_revoke_session(self):
        session = {auth.SESSION_KEY: {"version": auth.fingerprint(self.cfg), "created": 1000}}
        self.assertTrue(auth.session_valid(session, self.cfg, now=1001))
        self.assertFalse(auth.session_valid(session, self.cfg, now=999))
        self.assertFalse(auth.session_valid(session, self.cfg, now=1000+auth.SESSION_SECONDS))
        self.assertFalse(auth.session_valid(session, auth.create_config(self.password), now=1001))

    def test_setup_retries_invalid_length_and_mismatch_without_saving_plaintext(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "auth.json"
            answers = ["short", "short", self.password, "mismatch", self.password, self.password]
            with patch("sys.argv", ["auth.py", str(path)]), patch("auth.getpass.getpass", side_effect=answers), patch("builtins.print"):
                auth.main()
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(self.password, path.read_text())
            self.assertTrue(auth.verify_password(self.password, auth.load_config(path)))


if __name__ == "__main__":
    unittest.main()
