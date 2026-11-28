"""Content-keyed result cache: identical tasks run once, ever (docs/12 L5).

Field record: deterministic workloads repeat themselves far more than it looks -- two
arms that compile to the same artifact, a control arm identical to the baseline, a
re-read of yesterday's inputs. Keying every task by (version of the code that runs it,
canonical arguments) and reading a shared cache first meant identical tasks were played
once and written to every requester; ~1,400 un-cached builds in one day had cost ~$18.

* :func:`task_key` -- sha256 of ``fn_version`` + canonical JSON of the arguments (sorted
  keys, no whitespace). ``fn_version`` MUST change whenever results could change (hash of
  the binary / source, engine version, flags): a stale key serves wrong results silently.
* :func:`dedupe` -- unique keys of a batch, with the request indices each one feeds.
* :class:`ResultCache` -- SQLite (WAL, one file shared by every process and worktree on
  the box); ``get_many`` / ``put_many``. Only cache DETERMINISTIC results.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any


def task_key(fn_version: str, args: Any) -> str:
    blob = json.dumps(args, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(f"{fn_version}\0{blob}".encode()).hexdigest()


def dedupe(keys: Sequence[str]) -> dict[str, list[int]]:
    """``{key: [request indices]}`` in first-seen order."""
    out: dict[str, list[int]] = {}
    for i, k in enumerate(keys):
        out.setdefault(k, []).append(i)
    return out


class ResultCache:
    def __init__(self, path: str | Path = ".hwsched_runs/result_cache.sqlite") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS results (key TEXT PRIMARY KEY, value TEXT NOT NULL, "
            "created_at REAL NOT NULL)"
        )

    def get_many(self, keys: Iterable[str]) -> dict[str, Any]:
        ks = list(dict.fromkeys(keys))
        out: dict[str, Any] = {}
        for i in range(0, len(ks), 500):
            part = ks[i : i + 500]
            marks = ",".join("?" * len(part))
            q = f"SELECT key, value FROM results WHERE key IN ({marks})"
            for k, v in self._conn.execute(q, part):
                out[k] = json.loads(v)
        return out

    def put_many(self, items: Mapping[str, Any]) -> int:
        now = time.time()
        rows = [(k, json.dumps(v, default=str), now) for k, v in items.items()]
        self._conn.execute("BEGIN")
        try:
            self._conn.executemany(
                "INSERT OR REPLACE INTO results (key, value, created_at) VALUES (?, ?, ?)", rows
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        return len(rows)

    def __len__(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) FROM results").fetchone()[0])

    def close(self) -> None:
        self._conn.close()


def run_cached(
    cache: ResultCache,
    fn_version: str,
    args_list: Sequence[Any],
    compute: Any,
) -> tuple[list[Any], dict[str, int]]:
    """Results for ``args_list``: cache hits first, ``compute(unique_missing_args) ->
    results`` for the rest (each unique task once), written back. Returns
    ``(results in request order, {"hits", "computed", "deduped"})``."""
    keys = [task_key(fn_version, a) for a in args_list]
    groups = dedupe(keys)
    have = cache.get_many(groups)
    missing = [k for k in groups if k not in have]
    fresh: dict[str, Any] = {}
    if missing:
        outs = list(compute([args_list[groups[k][0]] for k in missing]))
        if len(outs) != len(missing):
            raise RuntimeError(f"compute returned {len(outs)} results for {len(missing)} tasks")
        fresh = dict(zip(missing, outs, strict=True))
        cache.put_many(fresh)
    allv = {**have, **fresh}
    stats = {
        "hits": sum(len(groups[k]) for k in have),
        "computed": len(missing),
        "deduped": len(keys) - len(groups),
    }
    return [allv[k] for k in keys], stats
