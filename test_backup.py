from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest


class ConsistentBackupTests(unittest.TestCase):
    def test_backup_includes_live_wal_and_retains_seven_copies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "deploy").mkdir()
            directory = root / "data" / "backups"
            directory.mkdir(parents=True)
            shutil.copy(Path(__file__).parent / "deploy" / "backup.py", root / "deploy" / "backup.py")
            for i in range(8):
                (directory / f"monitor-1990010{i}T000000Z.db").write_bytes(b"old test-only backup")
            with sqlite3.connect(root / "data" / "monitor.db") as source:
                source.execute("PRAGMA journal_mode=WAL")
                source.execute("CREATE TABLE events (value TEXT)")
                source.execute("INSERT INTO events VALUES ('live WAL record')")
                source.commit()
                self.assertTrue((root / "data" / "monitor.db-wal").exists())
                subprocess.run([sys.executable, str(root / "deploy" / "backup.py")], check=True, capture_output=True)
                copies = sorted(directory.glob("monitor-*.db"))
                self.assertEqual(len(copies), 7)
                with sqlite3.connect(copies[-1]) as backup:
                    self.assertEqual(backup.execute("SELECT value FROM events").fetchall(), [("live WAL record",)])
                self.assertEqual(source.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)
                self.assertEqual(list(directory.glob("*.partial")), [])


if __name__ == "__main__":
    unittest.main()
