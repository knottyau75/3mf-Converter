"""SQLite job store, background conversion job runner, and staged-file cleanup."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import sqlite3
import threading
import time
from typing import Any
import uuid

from cc2conv.config import settings
from cc2conv.ingest.archive import convert_archive
from cc2conv.ingest.discover import ARCHIVE_EXTS, MESH_EXTS, convert_single_3mf, prepare_loose_mesh

# Minimum spacing between intermediate progress writes for a running job (the UI polls every 1.5 s)
_PROGRESS_PERSIST_INTERVAL = 1.0
# Minimum spacing between opportunistic staged-upload TTL pruning sweeps
_PRUNE_INTERVAL_SEC = 900.0


def _is_under_uploads_dir(p: Path) -> bool:
    """True ONLY if `p` is strictly inside `settings.uploads_converted_dir` (never models/ or libraries/)."""
    try:
        rp = p.resolve()
        ru = settings.uploads_converted_dir.resolve()
        return ru in rp.parents and rp != ru
    except Exception:
        return False


def _find_batch_dir(p: Path) -> Path | None:
    """Return the `batch_*` directory under `uploads_converted_dir` containing `p`, if any."""
    if not _is_under_uploads_dir(p):
        return None
    ru = settings.uploads_converted_dir.resolve()
    curr = p.resolve()
    while curr != ru and ru in curr.parents:
        if curr.name.startswith("batch_"):
            return curr
        curr = curr.parent
    return None


def _cleanup_batch_dir(batch_dir: Path | None) -> None:
    if batch_dir and _is_under_uploads_dir(batch_dir) and batch_dir.exists():
        shutil.rmtree(batch_dir, ignore_errors=True)
        # Clean up empty parent date directory if nothing remains in it
        parent = batch_dir.parent
        ru = settings.uploads_converted_dir.resolve()
        if parent != ru and _is_under_uploads_dir(parent):
            try:
                if not any(parent.iterdir()):
                    parent.rmdir()
            except Exception:
                pass


class JobStore:
    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path or (settings.data_dir / "cc2_jobs.sqlite3")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._last_prune_mono: float = 0.0
        self._max_workers = max(1, settings.workers)
        self._executor = ThreadPoolExecutor(max_workers=self._max_workers)
        self._init_db()

    def reconfigure_workers(self, max_workers: int) -> int:
        """Safely resize the background thread pool without interrupting running jobs."""
        new_count = int(max_workers)
        if not (1 <= new_count <= 32):
            raise ValueError("workers must be between 1 and 32")
        with self._lock:
            if new_count == self._max_workers:
                return self._max_workers
            old_executor = self._executor
            self._executor = ThreadPoolExecutor(max_workers=new_count)
            self._max_workers = new_count
        # Let already-running jobs finish gracefully on the old pool; new jobs use the new pool
        old_executor.shutdown(wait=False)
        return self._max_workers

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    title TEXT,
                    source_type TEXT,
                    source_path TEXT,
                    status TEXT,
                    total_items INTEGER,
                    completed_items INTEGER,
                    converted_count INTEGER,
                    skipped_count INTEGER,
                    failed_count INTEGER,
                    created_at REAL,
                    finished_at REAL,
                    reports_json TEXT
                )
                """
            )
            # Mark any jobs that were mid-flight when the container restarted as interrupted
            conn.execute("UPDATE jobs SET status = 'interrupted' WHERE status = 'running'")
            conn.commit()

    def create_job(self, title: str, source_type: str, source_path: str, total_items: int = 0) -> str:
        job_id = uuid.uuid4().hex[:12]
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, title, source_type, source_path, status,
                    total_items, completed_items, converted_count, skipped_count, failed_count,
                    created_at, finished_at, reports_json
                ) VALUES (?, ?, ?, ?, 'running', ?, 0, 0, 0, 0, ?, 0, '[]')
                """,
                (job_id, title, source_type, source_path, total_items, now),
            )
            conn.commit()
        return job_id

    def update_job_progress(self, job_id: str, reports: list[dict[str, Any]], done: bool = False) -> None:
        conv = sum(1 for r in reports if r.get("status") == "converted")
        skip = sum(1 for r in reports if r.get("status") == "skipped")
        fail = sum(1 for r in reports if r.get("status") == "failed")
        status = "completed" if done else "running"
        fin = time.time() if done else 0.0
        # Serialize before taking the lock: this grows with the batch size and must not block job readers.
        reports_json = json.dumps(reports)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE jobs SET
                    status = ?,
                    total_items = MAX(total_items, ?),
                    completed_items = ?,
                    converted_count = ?,
                    skipped_count = ?,
                    failed_count = ?,
                    finished_at = ?,
                    reports_json = ?
                WHERE job_id = ?
                """,
                (status, len(reports), len(reports), conv, skip, fail, fin, reports_json, job_id),
            )
            conn.commit()

    def _mark_job_failed(self, job_id: str, reports: list[dict[str, Any]]) -> None:
        """Best-effort terminal update used when the normal progress update itself fails."""
        try:
            conv = sum(1 for r in reports if r.get("status") == "converted")
            skip = sum(1 for r in reports if r.get("status") == "skipped")
            fail = sum(1 for r in reports if r.get("status") == "failed")
            # `default=str` keeps an unexpected non-serializable value from wedging the job in 'running' forever
            reports_json = json.dumps(reports, default=str)
            with self._lock, self._connect() as conn:
                conn.execute(
                    """
                    UPDATE jobs SET
                        status = 'failed',
                        total_items = MAX(total_items, ?),
                        completed_items = ?,
                        converted_count = ?,
                        skipped_count = ?,
                        failed_count = ?,
                        finished_at = ?,
                        reports_json = ?
                    WHERE job_id = ?
                    """,
                    (len(reports), len(reports), conv, skip, fail, time.time(), reports_json, job_id),
                )
                conn.commit()
        except Exception:
            pass

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not row:
                return None
            d = dict(row)
            d["reports"] = json.loads(d.pop("reports_json", "[]") or "[]")
            return d

    def list_jobs(self, limit: int = 30) -> list[dict[str, Any]]:
        # The jobs table only renders counts/status, so don't drag every job's full reports_json into memory here.
        with self._lock, self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT job_id, title, source_type, source_path, status,
                       total_items, completed_items, converted_count, skipped_count, failed_count,
                       created_at, finished_at
                FROM jobs ORDER BY created_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["reports"] = []  # kept for schema compatibility; reports are fetched per-job via get_job()
                out.append(d)
            return out

    def delete_job(self, job_id: str) -> dict[str, Any]:
        """Delete a single non-running job and clean up its staged browser-upload folder if applicable."""
        cleanup_dir: Path | None = None
        with self._lock, self._connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if not row:
                return {"deleted": False, "reason": "Job not found"}
            if row["status"] == "running":
                return {"deleted": False, "reason": "Cannot delete a currently running job"}
            if row["source_type"] == "upload" and row["source_path"]:
                cleanup_dir = _find_batch_dir(Path(row["source_path"]))
            conn.execute("DELETE FROM jobs WHERE job_id = ?", (job_id,))
            conn.commit()
        # Filesystem deletion can be slow; do it after releasing the DB lock other threads are waiting on
        _cleanup_batch_dir(cleanup_dir)
        return {"deleted": True, "job_id": job_id}

    def clear_completed_jobs(self) -> dict[str, Any]:
        """Delete completed jobs and clean up their staged browser-upload folders (preserving failed/interrupted)."""
        removed = 0
        cleanup_dirs: set[Path] = set()
        with self._lock, self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT job_id, source_type, source_path FROM jobs WHERE status = 'completed'").fetchall()
            for row in rows:
                if row["source_type"] == "upload" and row["source_path"]:
                    bdir = _find_batch_dir(Path(row["source_path"]))
                    if bdir:
                        cleanup_dirs.add(bdir)
                conn.execute("DELETE FROM jobs WHERE job_id = ?", (row["job_id"],))
                removed += 1
            conn.commit()
        for bdir in cleanup_dirs:
            _cleanup_batch_dir(bdir)
        return {"cleared": removed}

    def prune_expired_uploads(
        self,
        max_age_hours: int | None = None,
        force_run: bool = False,
    ) -> dict[str, int]:
        """Prune expired non-running staged `upload` jobs and orphan `batch_*` directories.

        Never touches `running` jobs, `server` jobs, `/data/models`, or `/libraries`.
        Setting `UPLOAD_RETENTION_HOURS=0` disables automatic pruning.
        """
        eff_hours = settings.upload_retention_hours if max_age_hours is None else int(max_age_hours)
        if eff_hours <= 0:
            return {"jobs_pruned": 0, "batches_pruned": 0}

        now_mono = time.monotonic()
        with self._lock:
            if not force_run and self._last_prune_mono > 0 and (now_mono - self._last_prune_mono) < _PRUNE_INTERVAL_SEC:
                return {"jobs_pruned": 0, "batches_pruned": 0}
            self._last_prune_mono = now_mono

        cutoff = time.time() - (eff_hours * 3600.0)
        protected_batches: set[Path] = set()
        candidate_batches: set[Path] = set()
        expired_ids: list[str] = []

        def _collect_row_batches(row_obj: sqlite3.Row, bucket: set[Path]) -> None:
            sp_raw = (row_obj["source_path"] or "").split("::")[0]
            if sp_raw:
                bdir = _find_batch_dir(Path(sp_raw))
                if bdir:
                    bucket.add(bdir)
            for rep in json.loads(row_obj["reports_json"] or "[]"):
                for k in ("source_file", "output_file"):
                    val = (rep.get(k) or "").split("::")[0]
                    if val:
                        bdir = _find_batch_dir(Path(val))
                        if bdir:
                            bucket.add(bdir)

        with self._lock, self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT job_id, source_type, source_path, status, created_at, finished_at, reports_json FROM jobs"
            ).fetchall()
            for row in rows:
                is_upload = row["source_type"] == "upload"
                is_running = row["status"] == "running"
                fin = float(row["finished_at"] or 0.0)
                cre = float(row["created_at"] or 0.0)
                age_ts = fin if fin > 0.0 else cre

                if is_upload and not is_running and age_ts < cutoff:
                    expired_ids.append(row["job_id"])
                    _collect_row_batches(row, candidate_batches)
                else:
                    _collect_row_batches(row, protected_batches)

            for jid in expired_ids:
                conn.execute("DELETE FROM jobs WHERE job_id = ?", (jid,))
            if expired_ids:
                conn.commit()

        protected_resolved: set[Path] = set()
        for pb in protected_batches:
            try:
                protected_resolved.add(pb.resolve())
            except Exception:
                protected_resolved.add(pb)

        batches_pruned = 0
        cleaned_resolved: set[Path] = set()
        for bdir in candidate_batches:
            try:
                bres = bdir.resolve()
            except Exception:
                bres = bdir
            if bres in protected_resolved or bres in cleaned_resolved:
                continue
            if bdir.exists():
                _cleanup_batch_dir(bdir)
                cleaned_resolved.add(bres)
                batches_pruned += 1

        # Also sweep orphan batch_* folders under uploads_converted_dir older than cutoff
        uploads_root = settings.uploads_converted_dir
        if uploads_root and uploads_root.exists():
            orphan_candidates: list[Path] = []
            try:
                orphan_candidates.extend(uploads_root.glob("batch_*"))
                orphan_candidates.extend(uploads_root.glob("*/batch_*"))
            except Exception:
                orphan_candidates = []
            for ob in orphan_candidates:
                if not ob.is_dir() or not _is_under_uploads_dir(ob):
                    continue
                try:
                    ores = ob.resolve()
                except Exception:
                    ores = ob
                if ores in protected_resolved or ores in cleaned_resolved:
                    continue
                try:
                    mtimes = [ob.stat().st_mtime]
                    for child in ob.rglob("*"):
                        try:
                            mtimes.append(child.stat().st_mtime)
                        except OSError:
                            continue
                    if max(mtimes) < cutoff:
                        _cleanup_batch_dir(ob)
                        cleaned_resolved.add(ores)
                        batches_pruned += 1
                except OSError:
                    continue

        return {"jobs_pruned": len(expired_ids), "batches_pruned": batches_pruned}

    def remove_uploaded_files(self, file_paths: list[str]) -> dict[str, Any]:
        """
        Called after a package is successfully uploaded to Manyfold:
        1. Deletes any staged browser-upload files under `uploads_converted_dir` (and cleans empty batch dirs)
           only when not referenced by any running job or remaining unselected model files.
           Server-folder (/data/models) and Manyfold library (/libraries) files are NEVER deleted.
        2. Removes matching reports from non-running jobs in SQLite; deletes any job that has 0 reports left.
        """
        norm_targets: set[str] = set()
        for fp_str in file_paths:
            if not fp_str:
                continue
            p = Path(fp_str.split("::")[0])
            try:
                norm_targets.add(str(p.resolve()))
            except Exception:
                norm_targets.add(str(p))

        # Snapshot running-job paths/batches under lock so we never delete files from active jobs
        protected_paths: set[str] = set()
        protected_batches: set[Path] = set()
        with self._lock, self._connect() as conn:
            conn.row_factory = sqlite3.Row
            running_rows = conn.execute("SELECT source_path, reports_json FROM jobs WHERE status = 'running'").fetchall()
            for r_row in running_rows:
                if r_row["source_path"]:
                    sp = Path(r_row["source_path"].split("::")[0])
                    try:
                        protected_paths.add(str(sp.resolve()))
                    except Exception:
                        protected_paths.add(str(sp))
                    rb = _find_batch_dir(sp)
                    if rb:
                        protected_batches.add(rb)
                for rep in json.loads(r_row["reports_json"] or "[]"):
                    for k in ("source_file", "output_file"):
                        val = (rep.get(k) or "").split("::")[0]
                        if val:
                            vp = Path(val)
                            try:
                                protected_paths.add(str(vp.resolve()))
                            except Exception:
                                protected_paths.add(str(vp))
                            rb = _find_batch_dir(vp)
                            if rb:
                                protected_batches.add(rb)

        affected_batches: set[Path] = set()
        unlink_errors: list[str] = []
        deleted_targets: set[str] = set()
        for fp_str in file_paths:
            if not fp_str:
                continue
            p = Path(fp_str.split("::")[0])
            try:
                p_res = str(p.resolve())
            except Exception:
                p_res = str(p)
            bdir = _find_batch_dir(p) if _is_under_uploads_dir(p) else None
            if p_res in protected_paths or (bdir is not None and bdir in protected_batches):
                continue
            if _is_under_uploads_dir(p):
                if bdir:
                    affected_batches.add(bdir)
                if p.exists() and p.is_file():
                    try:
                        p.unlink(missing_ok=True)
                        deleted_targets.add(p_res)
                    except Exception as exc:
                        unlink_errors.append(f"{p}: {exc}")
            else:
                deleted_targets.add(p_res)

        # Only remove a staged batch directory when it has no protected running jobs and no remaining model files
        removed_batches: set[str] = set()
        for bdir in affected_batches:
            if bdir in protected_batches:
                continue
            if bdir.exists():
                remaining_models = [
                    x
                    for x in bdir.rglob("*")
                    if x.is_file() and x.suffix.lower() in (".3mf", ".zip", ".stl", ".obj", ".ply", ".step", ".stp", ".rar", ".7z")
                ]
                if not remaining_models:
                    _cleanup_batch_dir(bdir)
                    removed_batches.add(str(bdir))

        jobs_deleted = 0
        jobs_updated = 0
        job_cleanup_dirs: set[Path] = set()
        with self._lock, self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM jobs WHERE status != 'running'").fetchall()
            for row in rows:
                reports = json.loads(row["reports_json"] or "[]")
                kept_reports = []
                changed = False
                for r in reports:
                    src_base = (r.get("source_file") or "").split("::")[0]
                    out_base = (r.get("output_file") or "").split("::")[0]
                    matched = False
                    for cand in (src_base, out_base):
                        if not cand:
                            continue
                        cp = Path(cand)
                        try:
                            c_res = str(cp.resolve())
                        except Exception:
                            c_res = cand
                        if c_res in deleted_targets:
                            matched = True
                            break
                        bdir = _find_batch_dir(cp)
                        if bdir and str(bdir) in removed_batches:
                            matched = True
                            break
                    if matched:
                        changed = True
                    else:
                        kept_reports.append(r)

                if changed:
                    if not kept_reports:
                        if row["source_type"] == "upload" and row["source_path"]:
                            # Deferred until after the DB lock is released (see clear_completed_jobs)
                            bdir = _find_batch_dir(Path(row["source_path"]))
                            if bdir:
                                job_cleanup_dirs.add(bdir)
                        conn.execute("DELETE FROM jobs WHERE job_id = ?", (row["job_id"],))
                        jobs_deleted += 1
                    else:
                        conv = sum(1 for r in kept_reports if r.get("status") == "converted")
                        skip = sum(1 for r in kept_reports if r.get("status") == "skipped")
                        fail = sum(1 for r in kept_reports if r.get("status") == "failed")
                        conn.execute(
                            """
                            UPDATE jobs SET
                                total_items = ?,
                                completed_items = ?,
                                converted_count = ?,
                                skipped_count = ?,
                                failed_count = ?,
                                reports_json = ?
                            WHERE job_id = ?
                            """,
                            (len(kept_reports), len(kept_reports), conv, skip, fail, json.dumps(kept_reports), row["job_id"]),
                        )
                        jobs_updated += 1
            conn.commit()

        for bdir in job_cleanup_dirs:
            _cleanup_batch_dir(bdir)

        return {"jobs_deleted": jobs_deleted, "jobs_updated": jobs_updated, "batches_cleaned": len(removed_batches), "errors": unlink_errors}

    def submit_batch(
        self,
        title: str,
        source_type: str,
        targets: list[Path],
        force: bool = False,
    ) -> str:
        job_id = self.create_job(title, source_type, str(targets[0]) if targets else "", total_items=len(targets))

        def _worker():
            reports: list[dict[str, Any]] = []
            terminal_failure = False
            last_persist = time.monotonic()
            try:
                for t in targets:
                    try:
                        ext = t.suffix.lower()
                        if ext in ARCHIVE_EXTS:
                            sub_reps = convert_archive(t, force=force)
                            for sr in sub_reps:
                                reports.append(sr.to_dict())
                        elif ext in MESH_EXTS:
                            rep = prepare_loose_mesh(t)
                            reports.append(rep.to_dict())
                        else:
                            rep = convert_single_3mf(t, force=force)
                            reports.append(rep.to_dict())
                    except Exception as exc:
                        reports.append(
                            {
                                "source_file": str(t),
                                "output_file": "",
                                "status": "failed",
                                "error": str(exc),
                                "warnings": [],
                                "warning_codes": [],
                                "warning_details": [],
                                "clamped": [],
                                "carried": {},
                                "dropped": [],
                            }
                        )
                    # Each progress write re-serialises every report so far, so writing after every
                    # single target makes the total work grow with the square of the batch size.
                    # Throttle intermediate writes; the final update below always runs.
                    if time.monotonic() - last_persist < _PROGRESS_PERSIST_INTERVAL:
                        continue
                    last_persist = time.monotonic()
                    try:
                        self.update_job_progress(job_id, reports, done=False)
                    except Exception:
                        # Persistence failed (e.g. DB locked/unavailable); stop here and let the
                        # finally-block make one terminal attempt instead of converting on blindly.
                        terminal_failure = True
                        break
            except Exception as exc:  # defensive: nothing outside the per-target handler should escape
                terminal_failure = True
                reports.append(
                    {
                        "source_file": "",
                        "output_file": "",
                        "status": "failed",
                        "error": str(exc),
                        "warnings": [],
                        "warning_codes": [],
                        "warning_details": [],
                        "clamped": [],
                        "carried": {},
                        "dropped": [],
                    }
                )
            finally:
                # Always reach a terminal state: a job stuck in 'running' can neither be inspected
                # to completion nor deleted through the API.
                if terminal_failure:
                    self._mark_job_failed(job_id, reports)
                else:
                    try:
                        self.update_job_progress(job_id, reports, done=True)
                    except Exception:
                        self._mark_job_failed(job_id, reports)

        try:
            with self._lock:
                self._executor.submit(_worker)
        except Exception as exc:
            self._mark_job_failed(
                job_id,
                [
                    {
                        "source_file": str(targets[0]) if targets else "",
                        "output_file": "",
                        "status": "failed",
                        "error": f"Failed to schedule job: {exc}",
                        "warnings": [],
                        "warning_codes": [],
                        "warning_details": [],
                        "clamped": [],
                        "carried": {},
                        "dropped": [],
                    }
                ],
            )
            if source_type == "upload" and targets:
                _cleanup_batch_dir(_find_batch_dir(targets[0]))
            raise
        return job_id


job_store = JobStore()
