import asyncio
import csv
import json
import ipaddress
import os
import shutil
import sqlite3
import subprocess
import time
import uuid
from collections import Counter, deque
from contextlib import closing, contextmanager
from pathlib import Path
from threading import RLock

import psutil

from .addresses import LAN
from .progress import request_id


HOUR = 3600
DAY = 24 * HOUR
WEEK = 7 * DAY
GROUP_LIMIT = 32768
MEMORY_LOG_LIMIT = 2000
LOG_LIMIT = 100
WEB_OPERATIONS = ("web_search", "web_fetch")


def count(value):
    return value if type(value) is int and value >= 0 else 0


def duration(value):
    return float(value) if type(value) in (int, float) and 0 <= value < 1e12 else 0.0


def totals(row):
    requests = row["requests"]
    executions = row["executions"]
    result = {
        "requests": requests,
        "errors": row["errors"],
        "tokens": row["tokens"],
        "input_tokens": row["input_tokens"],
        "output_tokens": row["output_tokens"],
        "cached_tokens": row["cached_tokens"],
        "average_seconds": round(row["seconds"] / requests, 3) if requests else None,
        "average_execution_seconds": round(row["execution_seconds"] / executions, 3) if executions else None,
        "average_queue_seconds": round(row["queue_seconds"] / executions, 3) if executions else None,
        "prefill_tps": round(row["prefill_tokens"] / row["prefill_seconds"], 2) if row["prefill_seconds"] else None,
        "decode_tps": round(row["decode_tokens"] / row["decode_seconds"], 2) if row["decode_seconds"] else None,
    }
    for operation in WEB_OPERATIONS:
        calls = row[f"{operation}_calls"]
        result[f"{operation}_calls"] = calls
        result[f"{operation}_errors"] = row[f"{operation}_errors"]
        result[f"{operation}_average_seconds"] = round(row[f"{operation}_seconds"] / calls, 3) if calls else None
    return result


def gpu_rows(stdout):
    parsed = []
    for row in csv.reader(stdout.splitlines(), skipinitialspace=True):
        if len(row) != 5:
            continue
        index, name, used, total, utilization = row
        try:
            item = {"index": int(index), "name": name, "used_mib": int(used), "total_mib": int(total)}
        except ValueError:
            continue
        item["percent"] = int(utilization) if utilization.isdecimal() else None
        parsed.append(item)
    return parsed


async def query_gpus(binary):
    if not binary:
        return []
    try:
        process = await asyncio.create_subprocess_exec(
            binary, "--query-gpu=index,name,memory.used,memory.total,utilization.gpu", "--format=csv,noheader,nounits",
            stdout=asyncio.subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        return []
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), 3)
        return gpu_rows(stdout.decode("utf-8", errors="replace")) if not process.returncode else []
    except TimeoutError:
        return []
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


class ActivityStore:
    def __init__(self, path):
        self.path = path
        self.lock = RLock()

    @contextmanager
    def connect(self, create=True):
        with self.lock:
            if not create and not self.path.is_file():
                yield None
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=1)) as db, db:
                db.execute("PRAGMA secure_delete = ON")
                db.execute("CREATE TABLE IF NOT EXISTS records (id TEXT PRIMARY KEY, at INTEGER NOT NULL,"
                           " owner TEXT NOT NULL, model TEXT NOT NULL, kind TEXT NOT NULL, body TEXT NOT NULL)")
                db.execute("CREATE INDEX IF NOT EXISTS records_at ON records (at)")
                yield db

    def save(self, rows):
        if not rows:
            return
        with self.connect() as db:
            db.executemany("INSERT INTO records VALUES (?, ?, ?, ?, ?, ?) "
                           "ON CONFLICT(id) DO UPDATE SET body=excluded.body",
                           [(identifier, row["at"], row["owner"], row["model"], row["kind"],
                             json.dumps(row, ensure_ascii=False)) for identifier, row in rows])

    def read(self, cutoff, limit, owner="", model="", kind=""):
        with self.connect(create=False) as db:
            if db is None:
                return []
            rows = db.execute("SELECT id, body FROM records WHERE at >= ? "
                              "AND (? = '' OR owner = ?) AND (? = '' OR model = ?) "
                              "AND (? = '' OR kind = ?) ORDER BY at DESC, rowid DESC LIMIT ?",
                              (cutoff, owner, owner, model, model, kind, kind, limit))
            return [(identifier, json.loads(body)) for identifier, body in rows]

    def prune(self, now, days):
        if days == 0:
            with self.lock:
                self.path.unlink(missing_ok=True)
                self.path.with_name(self.path.name + "-journal").unlink(missing_ok=True)
            return
        with self.connect(create=False) as db:
            if db is not None:
                db.execute("DELETE FROM records WHERE at < ?", (now - days * DAY,))


class Monitoring:
    def __init__(self, config):
        self.config = config
        self.buckets = {}
        self.stats_store = ActivityStore(config.state / "activity-statistics.sqlite3")
        self.log_store = ActivityStore(config.state / "activity-requests.sqlite3")
        self.logs = deque(maxlen=MEMORY_LOG_LIMIT)
        self.log_error = False
        self.statistics_error = False
        self.resources = {}
        self.last_prune = 0
        self.memory_lock = asyncio.Lock()
        self.nvidia_smi = shutil.which("nvidia-smi")
        if not self.nvidia_smi and os.name == "nt":
            path = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "NVIDIA Corporation/NVSMI/nvidia-smi.exe"
            if path.is_file():
                self.nvidia_smi = str(path)
        self.apply_retention()

    def prune(self, now):
        settings = self.config.settings
        for key in tuple(self.buckets):
            if key[0] < now - max(WEEK, settings.statistics_retention_days * DAY):
                del self.buckets[key]
        for store, days, error in (
            (self.stats_store, settings.statistics_retention_days, "statistics_error"),
            (self.log_store, settings.log_retention_days, "log_error"),
        ):
            try:
                store.prune(now, days)
                setattr(self, error, False)
            except (OSError, sqlite3.Error):
                setattr(self, error, True)
        self.last_prune = now

    @staticmethod
    def stored_bucket(key, counts):
        at, owner, model, kind = key
        return json.dumps(key), {"at": at, "owner": owner, "model": model, "kind": kind, "counts": counts}

    def apply_retention(self, previous=None):
        settings = self.config.settings
        now = int(time.time())
        self.prune(now)
        if not settings.statistics:
            self.buckets.clear()
        days = settings.statistics_retention_days
        if settings.statistics and days:
            cutoff = now - days * DAY
            try:
                if previous is not None and not previous.statistics_retention_days:
                    self.stats_store.save([self.stored_bucket(key, counts) for key, counts in self.buckets.items()
                                           if key[0] >= cutoff])
                if previous is None or not previous.statistics:
                    for _, row in reversed(self.stats_store.read(cutoff, GROUP_LIMIT)):
                        key = (row["at"], row["owner"], row["model"], row["kind"])
                        self.buckets[key] = Counter(row["counts"])
            except (OSError, sqlite3.Error, ValueError, KeyError):
                self.statistics_error = True
        if not settings.request_logging:
            self.logs.clear()
        if settings.request_logging and settings.log_retention_days and previous and not previous.log_retention_days:
            cutoff = now - settings.log_retention_days * DAY
            try:
                self.log_store.save([(identifier, row) for identifier, row in self.logs if row["at"] >= cutoff])
            except (OSError, sqlite3.Error):
                self.log_error = True

    async def sample(self):
        async with self.memory_lock:
            gpus = await query_gpus(self.nvidia_smi)
            ram = psutil.virtual_memory()
            self.resources = {
                "cpu_percent": psutil.cpu_percent(),
                "ram": {"used_bytes": ram.total - ram.available, "total_bytes": ram.total, "percent": ram.percent},
                "gpus": gpus,
                "at": int(time.time()),
            }
            return self.resources

    async def watch(self):
        while True:
            await self.sample()
            now = time.time()
            if now - self.last_prune >= HOUR:
                self.prune(now)
            await asyncio.sleep(4)

    def record(self, endpoint, model, status, seconds, *, owner="local", kind="other", device=None,
               usage=None, timings=None, queue_seconds=None, execution_seconds=None, operation=None):
        settings = self.config.settings
        if not settings.statistics and not settings.request_logging:
            return
        now = int(time.time())
        if owner == "admin":
            owner = "local"
        elif owner.startswith("local:"):
            try:
                peer = ipaddress.ip_address(owner[6:])
                owner = "local" if peer.is_loopback or any(peer in network for network in LAN) else "unkeyed"
            except ValueError:
                owner = "unkeyed"
        usage = usage if isinstance(usage, dict) else {}
        timings = timings if isinstance(timings, dict) else {}
        prompt_details = usage.get("prompt_tokens_details")
        prefill_tokens = count(timings.get("prompt_n"))
        decode_tokens = count(timings.get("predicted_n"))
        cached_tokens = count(prompt_details.get("cached_tokens")) if isinstance(prompt_details, dict) else 0
        cached_tokens = cached_tokens or count(timings.get("cache_n"))
        prompt_tokens = count(usage.get("prompt_tokens")) or prefill_tokens + cached_tokens
        completion_tokens = count(usage.get("completion_tokens")) or decode_tokens
        row = {
            "requests": 1, "errors": int(status >= 400), "seconds": seconds,
            "input_tokens": prompt_tokens, "output_tokens": completion_tokens, "cached_tokens": cached_tokens,
            "tokens": count(usage.get("total_tokens")) or prompt_tokens + completion_tokens,
            "prefill_tokens": prefill_tokens if duration(timings.get("prompt_ms")) else 0,
            "prefill_seconds": duration(timings.get("prompt_ms")) / 1000,
            "decode_tokens": decode_tokens if duration(timings.get("predicted_ms")) else 0,
            "decode_seconds": duration(timings.get("predicted_ms")) / 1000,
            "executions": int(execution_seconds is not None),
            "queue_seconds": duration(queue_seconds), "execution_seconds": duration(execution_seconds),
        }
        if operation in WEB_OPERATIONS:
            row = {f"{operation}_calls": 1, f"{operation}_errors": int(status >= 400),
                   f"{operation}_seconds": seconds}
        if settings.statistics:
            if now - self.last_prune >= HOUR:
                self.prune(now)
            key = (now - now % HOUR, owner, model, kind)
            if key not in self.buckets and len(self.buckets) >= GROUP_LIMIT:
                self.buckets.pop(next(iter(self.buckets)))
            bucket = self.buckets.setdefault(key, Counter())
            bucket.update(row)
            if settings.statistics_retention_days:
                try:
                    self.stats_store.save([self.stored_bucket(key, bucket)])
                    self.statistics_error = False
                except (OSError, sqlite3.Error):
                    self.statistics_error = True
        if settings.request_logging:
            event = {"at": now, "endpoint": endpoint, "model": model, "kind": kind, "owner": owner,
                     "device": device, "status": status, "operation": operation,
                     "request_id": request_id.get(), "seconds": round(seconds, 3), **totals(Counter(row))}
            entry = (uuid.uuid4().hex, event)
            self.logs.append(entry)
            if settings.log_retention_days:
                try:
                    self.log_store.save([entry])
                    self.log_error = False
                except (OSError, sqlite3.Error):
                    self.log_error = True

    @staticmethod
    def matches(owner, model, kind, source, selected, category):
        return ((source == "all" or source == owner)
                and (not selected or selected == model) and (not category or category == kind))

    def activity(self, hours, source, model, kind):
        now = int(time.time())
        interval = HOUR if hours <= 48 else 24 * HOUR
        first = now - now % interval - (hours * HOUR // interval - 1) * interval
        by_time = {at: Counter() for at in range(first, now + 1, interval)}
        by_model = {}
        aggregate = Counter()
        owners = set()
        for (at, owner, identifier, category), row in self.buckets.items():
            owners.add(owner)
            if at < first or not self.matches(owner, identifier, category, source, model, kind):
                continue
            by_time[at - at % interval].update(row)
            by_model.setdefault((identifier, category), Counter()).update(row)
            aggregate.update(row)
        return {
            "summary": totals(aggregate),
            "timeline": [{"at": at, **totals(row)} for at, row in by_time.items()],
            "interval_seconds": interval,
            "models": [{"model": identifier, "kind": category, **totals(row)}
                       for (identifier, category), row in sorted(by_model.items(), key=lambda pair: -pair[1]["requests"])],
            "owners": sorted(owners - {"local", "unkeyed"}),
        }

    def legacy_buckets(self):
        hours = {}
        for (at, _, model, _), row in self.buckets.items():
            aggregate = hours.setdefault(at, Counter())
            aggregate.update({"requests": row["requests"], "errors": row["errors"], "tokens": row["tokens"],
                              "seconds": row["seconds"], f"models/{model}": row["requests"]})
        return hours

    def recent_logs(self, hours, source, model, kind):
        now = int(time.time())
        cutoff = now - hours * HOUR
        memory = self.logs.copy()
        rows = {identifier: row for identifier, row in memory if row["at"] >= cutoff
                and self.matches(row["owner"], row["model"], row["kind"], source, model, kind)}
        if days := self.config.settings.log_retention_days:
            try:
                persisted = self.log_store.read(max(cutoff, now - days * DAY), LOG_LIMIT,
                                                "" if source == "all" else source, model, kind)
                rows = {**dict(reversed(persisted)), **rows}
            except (OSError, sqlite3.Error, ValueError):
                self.log_error = True
        newest = sorted(reversed(rows.values()), key=lambda row: row["at"], reverse=True)[:LOG_LIMIT]
        return [{key: row.get(key) for key in (
            "at", "endpoint", "model", "kind", "owner", "device", "status", "tokens",
            "input_tokens", "output_tokens", "prefill_tps", "decode_tps", "average_execution_seconds",
            "operation", "request_id")}
            | {"seconds": row.get("seconds", row.get("average_seconds"))} for row in newest]
