#!/usr/bin/python3 -I
"""Root-owned receiver. Only application code runs as hl-monitor, never as root."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import uuid
import zlib

MAX_ARCHIVE = 20 * 1024 * 1024
MAX_TAR = 80 * 1024 * 1024
MAX_FILE = 10 * 1024 * 1024
RESERVED = {"data", "logs", ".venv", ".git", ".ssh", "auth.json", "wallets.csv", ".deployment.json"}
REQUIRED = {"app.py", "auth.py", "collector.py", "db.py", "requirements.lock.txt", "deploy/backup.py"}
SERVICES = ["hyperliquid-collector.service", "hyperliquid-dashboard.service", "hyperliquid-backup.timer"]
PIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*==[0-9][A-Za-z0-9_.+!-]*")


class DeployError(RuntimeError):
    pass


@dataclass
class Paths:
    live: Path = Path("/opt/hyperliquid-monitor")
    backups: Path = Path("/var/backups/hyperliquid-monitor/deployments")
    envs: Path = Path("/opt/hyperliquid-monitor-envs")
    cache: Path = Path("/var/cache/hyperliquid-build")
    maintenance: Path = Path("/run/hyperliquid-monitor-maintenance")
    lock: Path = Path("/run/lock/hyperliquid-deploy.lock")


def relative_name(name: str) -> str:
    parts = name.rstrip("/").split("/")
    if not name or name.startswith("/") or "\\" in name or any(p in ("", ".", "..") for p in parts):
        raise DeployError("Unsafe archive path")
    return str(PurePosixPath(*parts))


def unpack(raw: bytes, destination: Path) -> list[str]:
    if len(raw) > MAX_ARCHIVE:
        raise DeployError("Release exceeds 20 MiB")
    decoder = zlib.decompressobj(31)
    data = decoder.decompress(raw, MAX_TAR + 1)
    if len(data) > MAX_TAR or not decoder.eof or decoder.unused_data:
        raise DeployError("Invalid or oversized gzip archive")
    files, seen = {}, set()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
        for member in archive:
            name = relative_name(member.name)
            if name in seen or len(seen) >= 2048:
                raise DeployError("Duplicate path or too many archive members")
            seen.add(name)
            if not (member.isfile() or member.isdir()):
                raise DeployError("Links and special files are not allowed")
            if name.split("/")[0] in RESERVED or name == ".streamlit/secrets.toml":
                raise DeployError("Release contains persistent or credential files")
            if member.size > MAX_FILE:
                raise DeployError("Release member exceeds 10 MiB")
            if name == "config.json" or member.isdir():
                continue
            handle = archive.extractfile(member)
            assert handle is not None
            files[name] = (handle.read(), 0o755 if member.mode & 0o111 else 0o644)
    if not REQUIRED.issubset(files):
        raise DeployError("Required application files are missing")
    lock = files["requirements.lock.txt"][0].decode("utf-8")
    requirements = [line.strip() for line in lock.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if not requirements or not all(PIN.fullmatch(line) for line in requirements):
        raise DeployError("requirements.lock.txt must contain exact package pins only")
    for name, (content, mode) in files.items():
        if name.endswith(".py"):
            compile(content, name, "exec", dont_inherit=True)
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as output:
            output.write(content)
        target.chmod(mode)
    return sorted(files)


class System:
    def run(self, command, *, cwd=None, user=None, env=None, timeout=120, umask=0o077):
        if user:
            clean = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONNOUSERSITE": "1", **(env or {})}
            command = ["runuser", "-u", user, "--", "env", "-i", *[f"{k}={v}" for k, v in clean.items()], *map(str, command)]
        try:
            return subprocess.run(command, cwd=cwd, text=True, capture_output=True, check=True, timeout=timeout, umask=umask).stdout
        except subprocess.CalledProcessError as error:
            raise DeployError((error.stdout + error.stderr)[-4000:]) from error

    def active(self, unit):
        return subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0

    def stop(self):
        self.run(["systemctl", "stop", *SERVICES, "hyperliquid-backup.service"])

    def start(self, units):
        if units:
            self.run(["systemctl", "start", *units])

    def build(self, target, lock, cache):
        owner = pwd.getpwnam("hl-build")
        target.mkdir(mode=0o755)
        os.chown(target, owner.pw_uid, owner.pw_gid)
        cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chown(cache, owner.pw_uid, owner.pw_gid)
        requirement_file = target.parent / f".requirements-{uuid.uuid4().hex}.txt"
        requirement_file.write_bytes(lock.read_bytes())
        requirement_file.chmod(0o644)
        try:
            self.run(["/usr/bin/python3", "-m", "venv", str(target)], user="hl-build", umask=0o022)
            self.run([str(target / "bin/python"), "-m", "pip", "install", "--only-binary=:all:", "--disable-pip-version-check", "-r", str(requirement_file)],
                     user="hl-build", env={"PIP_CACHE_DIR": str(cache)}, timeout=900, umask=0o022)
        finally:
            requirement_file.unlink(missing_ok=True)
        for root, dirs, files in os.walk(target, followlinks=False):
            for path in [Path(root), *[Path(root) / n for n in dirs + files]]:
                os.chown(path, 0, 0, follow_symlinks=False)
        target.chmod(0o755)
        (target / ".complete").write_text("ok\n")

    def own_database(self, descriptor):
        owner = pwd.getpwnam("hl-monitor")
        os.fchown(descriptor, owner.pw_uid, owner.pw_gid)
        os.fchmod(descriptor, 0o600)

    def migrate(self, live, database):
        self.run([str(live / ".venv/bin/python"), "-c",
                  "from auth import load_config; load_config(); from db import init_db; import sys; init_db(sys.argv[1])", str(database)],
                 cwd=live, user="hl-monitor", env={"HL_AUTH_FILE": "/etc/hyperliquid-monitor/auth.json"})

    def dashboard_health(self):
        for _ in range(45):
            try:
                with urllib.request.urlopen("http://127.0.0.1:8501/_stcore/health", timeout=2) as response:
                    if response.status == 200 and response.read().strip() == b"ok" and self.active(SERVICES[1]):
                        return
            except OSError:
                pass
            time.sleep(1)
        raise DeployError("Dashboard health check failed")

    def collector_health(self, database, since):
        for _ in range(90):
            if not self.active(SERVICES[0]):
                raise DeployError("Collector is not running")
            with sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True, timeout=5) as db:
                row = db.execute("SELECT value FROM app_status WHERE key='last_success_utc'").fetchone()
            if row and datetime.fromisoformat(row[0]).timestamp() >= since:
                return
            time.sleep(1)
        raise DeployError("Collector did not complete a successful collection cycle")


class Manager:
    def __init__(self, paths=None, system=None):
        self.paths = paths or Paths()
        self.system = system or System()
        self.snapshot = None
        self.old_states = {}
        self.old_env = None
        self.moved_env = False

    def managed(self):
        live = self.paths.live
        marker = live / ".deployment.json"
        if marker.exists():
            result = json.loads(marker.read_text())["files"]
        else:
            result = [p.relative_to(live).as_posix() for p in live.rglob("*")
                      if p.is_file() and not p.is_symlink() and not any(x in {"__pycache__", ".venv", "data", "logs"} for x in p.relative_to(live).parts)]
        result = [relative_name(n) for n in result if n != "config.json"]
        if any(n.split("/")[0] in RESERVED for n in result):
            raise DeployError("Invalid installed deployment manifest")
        return sorted(result)

    def database(self):
        cfg = json.loads((self.paths.live / "config.json").read_text())
        db = (self.paths.live / cfg.get("database_path", "data/monitor.db")).resolve()
        if not db.is_relative_to((self.paths.live / "data").resolve()):
            raise DeployError("Database must remain inside the existing data directory")
        return db

    def environment(self, stage):
        new_lock = (stage / "requirements.lock.txt").read_bytes()
        live = self.paths.live
        if (live / "requirements.lock.txt").read_bytes() == new_lock and (live / ".venv/bin/python").exists():
            return None
        digest = hashlib.sha256(new_lock).hexdigest()
        self.paths.envs.mkdir(parents=True, exist_ok=True)
        self.paths.envs.chmod(0o755)
        target = self.paths.envs / digest
        if target.exists():
            if not (target / ".complete").is_file():
                raise DeployError("Incomplete cached Python environment")
            return target
        building = self.paths.envs / f".building-{uuid.uuid4().hex}"
        try:
            self.system.build(building, stage / "requirements.lock.txt", self.paths.cache)
            building.rename(target)
        finally:
            if building.exists():
                shutil.rmtree(building)
        return target

    def backup(self, files, database, sha):
        live = self.paths.live
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        self.snapshot = self.paths.backups / f"{stamp}-{sha[:12]}"
        self.snapshot.mkdir(parents=True, mode=0o700)
        old = self.managed()
        touched = sorted(set(old) | set(files) | {".deployment.json"})
        existing = []
        for name in touched:
            path = live / name
            if path.is_file():
                target = self.snapshot / "code" / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
                existing.append(name)
        databases = []
        for number, dbpath in enumerate(dict.fromkeys([database, live / "data/auth-state.db"])):
            if dbpath.is_symlink() or not dbpath.resolve().is_relative_to((live / "data").resolve()):
                raise DeployError("Database paths must not escape the data directory")
            exists = dbpath.exists()
            databases.append({"path": str(dbpath), "exists": exists, "backup": f"database-{number}.db"})
            if exists:
                target = self.snapshot / f"database-{number}.db"
                with sqlite3.connect(f"{dbpath.as_uri()}?mode=ro", uri=True) as source, sqlite3.connect(target) as output:
                    source.backup(output)
                    if output.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise DeployError("Database backup verification failed")
        self.rollback_info = {"old": old, "touched": touched, "existing": existing, "databases": databases}
        (self.snapshot / "rollback.json").write_text(json.dumps(self.rollback_info))

    def point_env(self, target):
        link = self.paths.live / ".venv"
        temporary = self.paths.live / f".venv-link-{uuid.uuid4().hex}"
        temporary.symlink_to(target)
        temporary.replace(link)

    def apply(self, stage, files, environment):
        live = self.paths.live
        for name in self.rollback_info["old"]:
            if name not in files:
                (live / name).unlink(missing_ok=True)
        for name in files:
            source, target = stage / name, live / name
            self.code_parent(target.parent)
            temporary = target.with_name(f".deploy-{uuid.uuid4().hex}")
            shutil.copy2(source, temporary)
            temporary.replace(target)
        if environment:
            link = live / ".venv"
            if link.is_symlink():
                self.old_env = link.resolve()
            else:
                self.old_env = self.paths.envs / f"initial-{uuid.uuid4().hex}"
                link.rename(self.old_env)
                self.moved_env = True
            self.point_env(environment)

    def code_parent(self, parent):
        missing = []
        while parent != self.paths.live and not parent.exists():
            missing.append(parent)
            parent = parent.parent
        for path in reversed(missing):
            path.mkdir(mode=0o755)
            path.chmod(0o755)

    def restore(self):
        live = self.paths.live
        self.system.stop()
        info = self.rollback_info
        for name in info["touched"]:
            target = live / name
            if name in info["existing"]:
                self.code_parent(target.parent)
                shutil.copy2(self.snapshot / "code" / name, target)
            else:
                target.unlink(missing_ok=True)
        if self.old_env:
            if self.moved_env:
                (live / ".venv").unlink(missing_ok=True)
                self.old_env.rename(live / ".venv")
            else:
                self.point_env(self.old_env)
        for item in info["databases"]:
            target = Path(item["path"])
            for suffix in ("-wal", "-shm"):
                Path(str(target) + suffix).unlink(missing_ok=True)
            if item["exists"]:
                temporary = target.with_name(f".restore-{uuid.uuid4().hex}")
                with (self.snapshot / item["backup"]).open("rb") as source, temporary.open("xb") as output:
                    shutil.copyfileobj(source, output)
                    self.system.own_database(output.fileno())
                temporary.replace(target)
            else:
                target.unlink(missing_ok=True)
        self.system.start([u for u in SERVICES if self.old_states.get(u)])
        if self.old_states.get(SERVICES[1]):
            self.system.dashboard_health()

    def deploy(self, sha, raw):
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise DeployError("A full lowercase Git commit SHA is required")
        live = self.paths.live
        if not live.is_dir() or not (live / "data").is_dir():
            raise DeployError("Existing installation was not found")
        if self.paths.maintenance.exists():
            raise DeployError("An earlier deployment needs attention; maintenance is already enabled")
        database = self.database()
        budget = max(512 * 1024 * 1024, sum(p.stat().st_size for p in [database, Path(str(database) + "-wal"), live / "data/auth-state.db"] if p.exists()) * 2)
        if shutil.disk_usage(live).free < budget:
            raise DeployError("Not enough free space for a safe backup")
        with tempfile.TemporaryDirectory(prefix=".hyperliquid-release-", dir=live.parent) as tmp:
            stage = Path(tmp)
            files = unpack(raw, stage)
            for name in sorted(set(files) | set(self.managed())):
                target = live / name
                if any(p.is_symlink() for p in [target, *list(target.parents)[:len(PurePosixPath(name).parts)-1]]):
                    raise DeployError("Installed code contains an unexpected symlink")
                if target.exists() and not target.is_file():
                    raise DeployError("Changing a directory into a file needs manual migration")
            environment = self.environment(stage)
            if shutil.disk_usage(live).free < budget:
                raise DeployError("Not enough free space after preparing dependencies; running services were not stopped")
            self.old_states = {u: self.system.active(u) for u in SERVICES}
            self.paths.maintenance.write_text("Updating\n")
            backup_ready = False
            try:
                self.system.stop()
                self.backup(files, database, sha)
                backup_ready = True
                self.apply(stage, files, environment)
                self.system.migrate(live, database)
                self.system.start([SERVICES[1]])
                self.system.dashboard_health()
                since = time.time()
                self.system.start([SERVICES[0]])
                self.system.collector_health(database, since)
                self.system.start([SERVICES[2]])
                (live / ".deployment.json").write_text(json.dumps({"commit": sha, "files": files, "deployed_at": datetime.now(timezone.utc).isoformat()}))
            except BaseException as error:
                try:
                    if backup_ready:
                        self.restore()
                    else:
                        self.system.start([u for u in SERVICES if self.old_states.get(u)])
                    self.paths.maintenance.unlink(missing_ok=True)
                except BaseException as rollback_error:
                    raise DeployError(f"Rollback needs attention; maintenance stays enabled. Backup: {self.snapshot}; {rollback_error}") from error
                raise DeployError(f"Update failed; previous version restored. Backup: {self.snapshot}; {error}") from error
            self.paths.maintenance.unlink(missing_ok=True)
            print(f"DEPLOY_OK commit={sha} backup={self.snapshot}", flush=True)


def main():
    if os.geteuid() != 0 or len(sys.argv) != 2 or not re.fullmatch(r"[0-9a-f]{40}", sys.argv[1]):
        raise SystemExit("Usage: hyperliquid-deploy FULL_COMMIT_SHA < release.tar.gz (root only)")
    paths = Paths()
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    def interrupted(signum, frame):
        raise DeployError("Deployment interrupted")
    signal.signal(signal.SIGTERM, interrupted)
    os.umask(0o077)
    paths.lock.parent.mkdir(parents=True, exist_ok=True)
    with paths.lock.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Another deployment is running")
        raw = sys.stdin.buffer.read(MAX_ARCHIVE + 1)
        try:
            Manager(paths).deploy(sys.argv[1], raw)
        except Exception as error:
            raise SystemExit(str(error))


if __name__ == "__main__":
    main()
