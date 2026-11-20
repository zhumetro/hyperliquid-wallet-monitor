"""SQLite online backup; keep seven complete daily copies on this server."""
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

root = Path(__file__).resolve().parent.parent
source = root / 'data' / 'monitor.db'
if not source.exists():
    raise SystemExit('Database does not exist; no backup created')
directory = root / 'data' / 'backups'
directory.mkdir(parents=True, exist_ok=True)
destination = directory / f"monitor-{datetime.now(timezone.utc):%Y%m%dT%H%M%S%fZ}.db"
partial = destination.with_suffix('.partial')
try:
    with sqlite3.connect(f'{source.as_uri()}?mode=ro', uri=True) as src, sqlite3.connect(partial) as dst:
        src.backup(dst, pages=256, sleep=0.1)
        if dst.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise RuntimeError('Backup integrity check failed')
    partial.replace(destination)
except BaseException:
    partial.unlink(missing_ok=True)
    raise
for old in sorted(directory.glob('monitor-*.db'), reverse=True)[7:]:
    old.unlink()
print(f'Backup created: {destination.name}')
