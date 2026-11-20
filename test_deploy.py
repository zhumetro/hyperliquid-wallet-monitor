import gzip
import io
import json
import os
from pathlib import Path
import sqlite3
import tarfile
import tempfile
import unittest

from deploy.deploy_manager import DeployError, Manager, Paths, REQUIRED, SERVICES, unpack
from deploy import ssh_receiver
from unittest.mock import patch


SHA = "a" * 40


def archive(overrides=None, extra=None):
    files = {name: b"# test source\n" for name in REQUIRED}
    files["requirements.lock.txt"] = b"requests==2.34.2\n"
    files["config.json"] = b'{"database_path":"data/DO_NOT_USE.db"}'
    files.update(overrides or {})
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as tar:
        for name, content in files.items():
            item = tarfile.TarInfo(name)
            item.size = len(content)
            tar.addfile(item, io.BytesIO(content))
        for item, content in extra or []:
            tar.addfile(item, io.BytesIO(content) if content else None)
    return stream.getvalue()


class FakeSystem:
    def __init__(self):
        self.states = dict.fromkeys(SERVICES, True)
        self.fail_dashboard = False
        self.fail_collector = False
        self.fail_build = False
        self.builds = 0
        self.stops = 0
        self.migrations = 0

    def active(self, unit):
        return self.states.get(unit, False)

    def stop(self):
        self.stops += 1
        self.states = dict.fromkeys(SERVICES, False)

    def start(self, units):
        for unit in units:
            self.states[unit] = True

    def build(self, target, lock, cache):
        self.builds += 1
        if self.fail_build:
            raise DeployError("Build failed")
        (target / "bin").mkdir(parents=True)
        (target / "bin/python").write_text("test interpreter")
        (target / ".complete").write_text("ok")

    def own_database(self, descriptor):
        os.fchmod(descriptor, 0o600)

    def migrate(self, live, database):
        self.migrations += 1
        with sqlite3.connect(database) as db:
            db.execute("CREATE TABLE IF NOT EXISTS new_schema (value TEXT)")
            db.execute("INSERT INTO original VALUES ('new version change')")

    def dashboard_health(self):
        if self.fail_dashboard:
            self.fail_dashboard = False
            raise DeployError("Dashboard failed")

    def collector_health(self, database, since):
        if self.fail_collector:
            raise DeployError("Collector failed")


class ArchiveTests(unittest.TestCase):
    def extract(self, raw):
        with tempfile.TemporaryDirectory() as tmp:
            return unpack(raw, Path(tmp))

    def test_preserves_server_configuration(self):
        self.assertNotIn("config.json", self.extract(archive()))

    def test_rejects_traversal_and_absolute_paths(self):
        for name in ["../escape.py", "/tmp/escape.py", "a/../../escape", "a\\escape"]:
            with self.subTest(name=name), self.assertRaises(DeployError):
                self.extract(archive({name: b"bad"}))

    def test_rejects_persistent_and_credential_files(self):
        for name in ["data/db", "logs/log", ".venv/bin/python", "auth.json", "wallets.csv", ".streamlit/secrets.toml", ".deployment.json"]:
            with self.subTest(name=name), self.assertRaises(DeployError):
                self.extract(archive({name: b"bad"}))

    def test_rejects_symlinks_hardlinks_and_duplicates(self):
        for kind in [tarfile.SYMTYPE, tarfile.LNKTYPE]:
            item = tarfile.TarInfo("link")
            item.type, item.linkname = kind, "/etc/passwd"
            with self.subTest(kind=kind), self.assertRaises(DeployError):
                self.extract(archive(extra=[(item, None)]))
        duplicate = tarfile.TarInfo("app.py")
        with self.assertRaises(DeployError):
            self.extract(archive(extra=[(duplicate, None)]))

    def test_rejects_unpinned_dependencies_and_invalid_python(self):
        for content in [b"requests>=2\n", b"-r /etc/passwd\n", b"https://example.com/package.whl\n"]:
            with self.subTest(content=content), self.assertRaises(DeployError):
                self.extract(archive({"requirements.lock.txt": content}))
        with self.assertRaises(SyntaxError):
            self.extract(archive({"app.py": b"invalid python !!!"}))

    def test_rejects_oversized_members_before_reading_them(self):
        item = tarfile.TarInfo("huge.bin")
        item.size = 11 * 1024 * 1024
        raw = gzip.compress(item.tobuf() + b"\0" * 1024)
        with self.assertRaisesRegex(DeployError, "10 MiB"):
            self.extract(raw)

    def test_bounds_decompression_size(self):
        with patch("deploy.deploy_manager.MAX_TAR", 64), self.assertRaises(DeployError):
            self.extract(gzip.compress(b"\0" * 10000))


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.paths = Paths(root / "live", root / "backups", root / "envs", root / "cache", root / "maintenance", root / "deploy.lock")
        live = self.paths.live
        (live / "data").mkdir(parents=True)
        (live / "logs").mkdir()
        (live / ".venv/bin").mkdir(parents=True)
        (live / ".venv/bin/python").write_text("old interpreter")
        (live / "requirements.lock.txt").write_bytes(b"requests==2.34.2\n")
        (live / "config.json").write_text('{"database_path":"data/monitor.db","custom_setting":42}')
        (live / "app.py").write_text("# old app\n")
        self.config = (live / "config.json").read_bytes()
        self.database = live / "data/monitor.db"
        with sqlite3.connect(self.database) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE original (value TEXT)")
            db.execute("INSERT INTO original VALUES ('original wallet data')")
        self.system = FakeSystem()
        self.manager = Manager(self.paths, self.system)

    def assert_database_original(self):
        with sqlite3.connect(self.database) as db:
            self.assertEqual(db.execute("SELECT value FROM original").fetchall(), [("original wallet data",)])
            self.assertIsNone(db.execute("SELECT name FROM sqlite_master WHERE name='new_schema'").fetchone())

    def test_success_updates_code_preserves_configuration_and_skips_dependency_reinstall(self):
        self.manager.deploy(SHA, archive())
        self.assertEqual((self.paths.live / "config.json").read_bytes(), self.config)
        self.assertEqual(json.loads((self.paths.live / ".deployment.json").read_text())["commit"], SHA)
        self.assertFalse(self.paths.maintenance.exists())
        self.assertEqual(self.system.builds, 0)
        self.assertTrue(all(self.system.states.values()))
        self.assertEqual((self.paths.live / "deploy").stat().st_mode & 0o777, 0o755)

    def test_dashboard_failure_restores_code_database_and_states(self):
        self.system.fail_dashboard = True
        with self.assertRaisesRegex(DeployError, "previous version restored"):
            self.manager.deploy(SHA, archive({"new_module.py": b"# new\n"}))
        self.assertEqual((self.paths.live / "app.py").read_text(), "# old app\n")
        self.assertFalse((self.paths.live / "new_module.py").exists())
        self.assertFalse((self.paths.live / ".deployment.json").exists())
        self.assertFalse(self.paths.maintenance.exists())
        self.assert_database_original()
        self.assertTrue(all(self.system.states.values()))

    def test_collector_failure_also_restores_database(self):
        self.system.fail_collector = True
        with self.assertRaisesRegex(DeployError, "previous version restored"):
            self.manager.deploy(SHA, archive())
        self.assert_database_original()

    def test_invalid_release_never_stops_services(self):
        with self.assertRaises(DeployError):
            self.manager.deploy(SHA, archive({"data/attack": b"bad"}))
        self.assertEqual(self.system.stops, 0)
        self.assertFalse(self.paths.maintenance.exists())

    def test_dependency_build_failure_does_not_touch_running_version(self):
        self.system.fail_build = True
        with self.assertRaisesRegex(DeployError, "Build failed"):
            self.manager.deploy(SHA, archive({"requirements.lock.txt": b"requests==2.34.1\n"}))
        self.assertEqual(self.system.stops, 0)
        self.assert_database_original()

    def test_dependency_switch_and_rollback_preserve_original_environment(self):
        self.system.fail_dashboard = True
        with self.assertRaises(DeployError):
            self.manager.deploy(SHA, archive({"requirements.lock.txt": b"requests==2.34.1\n"}))
        self.assertFalse((self.paths.live / ".venv").is_symlink())
        self.assertEqual((self.paths.live / ".venv/bin/python").read_text(), "old interpreter")
        self.assert_database_original()

    def test_unexpected_installed_symlink_is_rejected(self):
        (self.paths.live / "app.py").unlink()
        (self.paths.live / "app.py").symlink_to(self.paths.live / "config.json")
        with self.assertRaisesRegex(DeployError, "symlink"):
            self.manager.deploy(SHA, archive())
        self.assertEqual(self.system.stops, 0)

    def test_rollback_failure_keeps_maintenance_enabled(self):
        with patch.object(self.system, "dashboard_health", side_effect=DeployError("Unhealthy")):
            with self.assertRaisesRegex(DeployError, "maintenance stays enabled"):
                self.manager.deploy(SHA, archive())
        self.assertTrue(self.paths.maintenance.exists())
        self.assert_database_original()

    def test_updates_under_private_umask_and_removes_obsolete_managed_code(self):
        previous = os.umask(0o077)
        try:
            self.manager.deploy(SHA, archive({"obsolete.py": b"# old module\n"}))
            Manager(self.paths, self.system).deploy("b" * 40, archive({"module/new.py": b"# new module\n"}))
        finally:
            os.umask(previous)
        self.assertFalse((self.paths.live / "obsolete.py").exists())
        self.assertEqual((self.paths.live / "module").stat().st_mode & 0o777, 0o755)
        self.assertEqual((self.paths.live / "config.json").read_bytes(), self.config)


class ForcedCommandTests(unittest.TestCase):
    def test_rejects_shells_and_argument_injection(self):
        for command in ["", "bash", "deploy main", "deploy " + SHA + "; id", "deploy " + SHA + " extra"]:
            with self.subTest(command=command), patch.dict("os.environ", {"SSH_ORIGINAL_COMMAND": command}), self.assertRaises(SystemExit):
                ssh_receiver.main()

    def test_forwards_only_the_validated_commit(self):
        with patch.dict("os.environ", {"SSH_ORIGINAL_COMMAND": "deploy " + SHA}), patch("os.execv") as execute:
            ssh_receiver.main()
        execute.assert_called_once_with("/usr/bin/sudo", ["sudo", "-n", "/usr/local/sbin/hyperliquid-deploy", SHA])


if __name__ == "__main__":
    unittest.main()
