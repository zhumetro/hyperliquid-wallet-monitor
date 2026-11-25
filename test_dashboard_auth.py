import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from streamlit.testing.v1 import AppTest

import auth


class DashboardAccessTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        source = Path(__file__).parent
        for name in ("app.py", "db.py", "auth.py", "config.json"):
            shutil.copy(source / name, self.root / name)
        self.password = "test-only-password-20-characters"
        self.credential = self.root / "auth.json"
        self.credential.write_text(json.dumps(auth.create_config(self.password)))
        self.env = patch.dict(os.environ, {
            "HL_AUTH_FILE": str(self.credential),
            "HL_AUTH_STATE": str(self.root / "auth-state.db"),
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def app(self):
        return AppTest.from_file(str(self.root / "app.py"), default_timeout=20).run()

    def test_missing_config_and_wrong_password_never_open_database(self):
        self.credential.unlink()
        page = self.app()
        self.assertEqual(len(page.exception), 0)
        self.assertIn("尚未配置", page.error[0].value)
        self.assertFalse((self.root / "data" / "monitor.db").exists())
        self.credential.write_text(json.dumps(auth.create_config(self.password)))
        page = self.app()
        page.text_input[0].set_value("incorrect")
        page.button[0].click().run()
        self.assertIn("不正确", page.error[0].value)
        self.assertFalse((self.root / "data" / "monitor.db").exists())
        self.assertEqual(len(page.sidebar.selectbox), 0)

    def test_login_all_pages_expiry_and_logout(self):
        page = self.app()
        page.text_input[0].set_value(self.password)
        page.button[0].click().run()
        self.assertEqual(len(page.exception), 0)
        self.assertTrue((self.root / "data" / "monitor.db").exists())
        self.assertEqual(page.sidebar.selectbox[0].value, "全局总览")
        for name in page.sidebar.selectbox[0].options:
            page.sidebar.selectbox[0].set_value(name).run()
            self.assertEqual(len(page.exception), 0, name)
        page.sidebar.button[0].click().run()
        self.assertEqual(len(page.sidebar.radio), 0)
        self.assertEqual(page.text_input[0].label, "访问密码")
        page.text_input[0].set_value(self.password)
        page.button[0].click().run()
        cfg = auth.load_config(self.credential)
        page.session_state[auth.SESSION_KEY] = {"version": auth.fingerprint(cfg), "created": time.time()-auth.SESSION_SECONDS-1}
        page.run()
        self.assertEqual(len(page.sidebar.radio), 0)
        self.assertEqual(page.text_input[0].label, "访问密码")


if __name__ == "__main__":
    unittest.main()
