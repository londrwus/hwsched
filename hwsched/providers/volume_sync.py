"""Content-addressed inputs on a Volume; many small files go up as ONE tarball (docs/12 L6).

Field record: uploading 2,931 small input files (~300 B each, 0.9 MB total) with one
volume RPC per file through a ~300 ms-RTT line took 175-420 s -- longer than the work.
Sending them as one gzip tarball argument to a tiny function that has the volume mounted,
writes each file atomically and commits: 300 files in 14.9 s, the whole set in ~40 s.
Latency-bound transfers: bundle.

* :func:`content_name` -- ``<sha256[:16]><suffix>``: identical bytes share one name, so a
  re-run uploads nothing and a changed file can never be served stale.
* :func:`plan_upload` -- which local files are missing remotely (by name).
* :func:`bundle` / :func:`extract_bundle` -- the tarball pair (extract refuses paths,
  hidden names and non-files; writes via temp file + rename so readers never see halves).
* :func:`push_bundle_modal` -- the live path (lazy ``modal`` import): one call.
"""

from __future__ import annotations

import hashlib
import io
import os
import tarfile
from collections.abc import Iterable, Mapping
from pathlib import Path

#: Below this many missing files, per-file upload is fine; at/above, bundle.
BUNDLE_MIN_FILES = 100


def content_name(path: str | Path, *, suffix: str | None = None, digits: int = 16) -> str:
    p = Path(path)
    h = hashlib.sha256(p.read_bytes()).hexdigest()[:digits]
    return f"{h}{p.suffix if suffix is None else suffix}"


def plan_upload(local: Iterable[str | Path], remote_names: Iterable[str]) -> dict[str, str]:
    """``{local path: content name}`` for files whose content name is not on the remote."""
    have = set(remote_names)
    out: dict[str, str] = {}
    for p in local:
        n = content_name(p)
        if n not in have and n not in out.values():
            out[str(p)] = n
    return out


def should_bundle(n_missing: int, threshold: int = BUNDLE_MIN_FILES) -> bool:
    return n_missing >= threshold


def bundle(files: Mapping[str, str], *, compresslevel: int = 6) -> bytes:
    """``{local path: remote flat name}`` -> gzip tar bytes."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=compresslevel) as tf:
        for local, name in files.items():
            data = Path(local).read_bytes()
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def extract_bundle(blob: bytes, dest: str | Path) -> int:
    """Write every flat regular file of ``blob`` into ``dest`` atomically; returns the count.
    Names with ``/``, ``..`` or a leading dot are skipped (no path traversal)."""
    d = Path(dest)
    d.mkdir(parents=True, exist_ok=True)
    n = 0
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
        for m in tf.getmembers():
            if not m.isfile() or "/" in m.name or "\\" in m.name or m.name.startswith("."):
                continue
            fh = tf.extractfile(m)
            if fh is None:
                continue
            tmp = d / f".{m.name}.tmp"
            tmp.write_bytes(fh.read())
            os.replace(tmp, d / m.name)
            n += 1
    return n


def push_bundle_modal(
    files: Mapping[str, str],
    *,
    volume: str,
    subdir: str = "inputs",
    app_name: str = "hwsched-volume-push",
) -> int:  # pragma: no cover - live path, needs credentials
    """Upload ``files`` into ``volume:/subdir`` in ONE remote call. Raises on failure (the
    caller falls back to per-file upload)."""
    import modal  # noqa: PLC0415 - lazy, provider-only

    mnt = "/vol"
    app = modal.App(app_name)
    vol = modal.Volume.from_name(volume, create_if_missing=True)

    @app.function(
        image=modal.Image.debian_slim(),
        volumes={mnt: vol},
        cpu=(0.25, 0.25),
        memory=256,
        timeout=600,
        serialized=True,
    )
    def _extract(blob: bytes) -> int:
        # Self-contained (the image has no hwsched): same rules as extract_bundle().
        import io as _io  # noqa: PLC0415
        import os as _os  # noqa: PLC0415
        import tarfile as _tf  # noqa: PLC0415

        d = f"{mnt}/{subdir}"
        _os.makedirs(d, exist_ok=True)
        n = 0
        with _tf.open(fileobj=_io.BytesIO(blob), mode="r:gz") as tf:
            for m in tf.getmembers():
                if not m.isfile() or "/" in m.name or m.name.startswith("."):
                    continue
                fh = tf.extractfile(m)
                if fh is None:
                    continue
                tmp = f"{d}/.{m.name}.tmp"
                with open(tmp, "wb") as out:
                    out.write(fh.read())
                _os.replace(tmp, f"{d}/{m.name}")
                n += 1
        vol.commit()
        return n

    blob = bundle(files)
    with app.run():
        n = _extract.remote(blob)
    if n != len(files):
        raise RuntimeError(f"volume push wrote {n} of {len(files)} files")
    return int(n)
