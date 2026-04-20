from __future__ import annotations

import shutil
import tempfile
import threading
import time
import uuid
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from polyclaw.shootproof.downloader import (
    DownloadProgress,
    GalleryAccess,
    RunManifest,
    ShootProofAlbumDownloader,
    ShootProofError,
)


@dataclass
class ShootProofJobProgress:
    phase: str = "queued"
    total_discovered: int = 0
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    current_item: str | None = None
    message: str | None = None


@dataclass
class ShootProofJobSummary:
    url: str
    event_id: int | None = None
    album_id: int | None = None
    photo_count: int = 0
    auth_status: str | None = None
    download_authorized: bool = False
    notes: list[str] = field(default_factory=list)
    artifact_name: str | None = None


@dataclass
class ShootProofJob:
    id: str
    url: str
    album_password: str
    state: str
    created_at: float
    updated_at: float
    progress: ShootProofJobProgress = field(default_factory=ShootProofJobProgress)
    summary: ShootProofJobSummary | None = None
    error: str | None = None
    work_dir: Path | None = None
    downloads_dir: Path | None = None
    zip_path: Path | None = None
    started_at: float | None = None
    finished_at: float | None = None
    expires_at: float | None = None


class ShootProofJobService:
    def __init__(
        self,
        *,
        default_email: str,
        ttl_seconds: int = 3600,
        max_concurrent_jobs: int = 2,
        work_root: str | Path | None = None,
        downloader_factory: Callable[[], ShootProofAlbumDownloader] | None = None,
        time_fn: Callable[[], float] | None = None,
    ) -> None:
        self.default_email = default_email.strip()
        self.ttl_seconds = max(int(ttl_seconds), 60)
        self.max_concurrent_jobs = max(int(max_concurrent_jobs), 1)
        self.work_root = Path(work_root or (Path(tempfile.gettempdir()) / "polyclaw-shootproof-jobs")).resolve()
        self.work_root.mkdir(parents=True, exist_ok=True)
        self.downloader_factory = downloader_factory or ShootProofAlbumDownloader
        self.time_fn = time_fn or time.time
        self._jobs: dict[str, ShootProofJob] = {}
        self._lock = threading.Lock()
        self._semaphore = threading.BoundedSemaphore(self.max_concurrent_jobs)

    def create_job(self, *, url: str, album_password: str) -> ShootProofJob:
        self.cleanup_expired_jobs()
        if not self.default_email:
            raise ShootProofError("ShootProof downloader is not configured. Set POLYCLAW_SHOOTPROOF_DEFAULT_EMAIL.")

        normalized_url = url.strip()
        if not normalized_url:
            raise ValueError("Album URL is required.")
        if not album_password.strip():
            raise ValueError("Album password is required.")

        try:
            ShootProofAlbumDownloader.parse_url(normalized_url)
        except ShootProofError as exc:
            raise ValueError(str(exc)) from exc

        created_at = self.time_fn()
        job_id = uuid.uuid4().hex
        work_dir = Path(tempfile.mkdtemp(prefix=f"shootproof-{job_id[:8]}-", dir=str(self.work_root)))
        downloads_dir = work_dir / "downloads"
        downloads_dir.mkdir(parents=True, exist_ok=True)

        job = ShootProofJob(
            id=job_id,
            url=normalized_url,
            album_password=album_password,
            state="queued",
            created_at=created_at,
            updated_at=created_at,
            work_dir=work_dir,
            downloads_dir=downloads_dir,
        )
        with self._lock:
            self._jobs[job_id] = job

        thread = threading.Thread(target=self._run_job, args=(job_id,), daemon=True, name=f"shootproof-{job_id[:8]}")
        thread.start()
        return self._snapshot(job)

    def get_job(self, job_id: str) -> ShootProofJob | None:
        self.cleanup_expired_jobs()
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            return self._snapshot(job)

    def get_job_zip_path(self, job_id: str) -> Path | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.state != "ready" or job.zip_path is None or not job.zip_path.exists():
                return None
            return job.zip_path

    def delete_job(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return False
            if job.state in {"queued", "running", "packaging"}:
                raise ValueError("This job is still running and cannot be deleted yet.")
            self._jobs.pop(job_id, None)
        self._cleanup_job_files(job)
        return True

    def cleanup_expired_jobs(self) -> None:
        now = self.time_fn()
        expired: list[ShootProofJob] = []
        with self._lock:
            for job_id, job in list(self._jobs.items()):
                if job.state in {"queued", "running", "packaging"}:
                    continue
                if job.expires_at is None or job.expires_at > now:
                    continue
                expired.append(job)
                self._jobs.pop(job_id, None)

        for job in expired:
            self._cleanup_job_files(job)

    def serialize_job(self, job: ShootProofJob) -> dict:
        payload = {
            "jobId": job.id,
            "state": job.state,
            "createdAt": job.created_at,
            "updatedAt": job.updated_at,
            "startedAt": job.started_at,
            "finishedAt": job.finished_at,
            "expiresAt": job.expires_at,
            "progress": asdict(job.progress),
            "summary": None if job.summary is None else asdict(job.summary),
            "error": job.error,
            "downloadUrl": None,
        }
        if job.state == "ready":
            payload["downloadUrl"] = f"/api/shootproof/jobs/{job.id}/download"
        return payload

    def _run_job(self, job_id: str) -> None:
        with self._semaphore:
            self._transition_state(job_id, state="running", phase="starting", message="Download job started.")
            job = self._get_job_for_update(job_id)
            if job is None:
                return

            try:
                with self.downloader_factory() as downloader:
                    access, manifest = downloader.download_album(
                        url=job.url,
                        dest_dir=job.downloads_dir or job.work_dir,
                        email=self.default_email,
                        album_password=job.album_password,
                        mode="individual",
                        resume=True,
                        progress_callback=lambda progress: self._update_progress(job_id, progress),
                    )

                if manifest.failed:
                    raise ShootProofError(
                        f"Download incomplete: {manifest.downloaded} downloaded, {manifest.failed} failed."
                    )

                self._set_summary(job_id, access=access, manifest=manifest)
                self._transition_state(job_id, state="packaging", phase="packaging", message="Packaging ZIP download.")
                artifact_path = self._build_artifact(job_id)
                self._mark_ready(job_id, artifact_path)
            except Exception as exc:  # noqa: BLE001 - keep exact message for the UI.
                self._mark_failed(job_id, str(exc))

    def _build_artifact(self, job_id: str) -> Path:
        job = self._get_job_for_update(job_id)
        if job is None or job.work_dir is None or job.downloads_dir is None:
            raise ShootProofError("Download job is missing its working directory.")

        download_files = sorted(
            path for path in job.downloads_dir.iterdir() if path.is_file() and not path.name.startswith(".")
        )
        if not download_files:
            raise ShootProofError("The ShootProof download completed, but no files were saved for packaging.")

        if len(download_files) == 1 and download_files[0].suffix.lower() == ".zip":
            source = download_files[0]
            artifact_name = self._artifact_name(job)
            final_path = job.work_dir / artifact_name
            if source != final_path:
                shutil.copy2(source, final_path)
            return final_path

        artifact_path = job.work_dir / self._artifact_name(job)
        with zipfile.ZipFile(artifact_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in download_files:
                archive.write(path, arcname=path.name)
        return artifact_path

    def _artifact_name(self, job: ShootProofJob) -> str:
        album_ref = None
        if job.summary is not None and job.summary.album_id is not None:
            album_ref = str(job.summary.album_id)
        if not album_ref:
            try:
                _, event_slug, album_id = ShootProofAlbumDownloader.parse_url(job.url)
                album_ref = str(album_id) if album_id is not None else event_slug
            except Exception:  # noqa: BLE001 - fallback only.
                album_ref = job.id[:8]
        return f"shootproof-{_sanitize_filename(album_ref)}.zip"

    def _set_summary(self, job_id: str, *, access: GalleryAccess, manifest: RunManifest) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.summary = ShootProofJobSummary(
                url=access.url,
                event_id=access.event_id,
                album_id=access.album_id,
                photo_count=manifest.total_discovered,
                auth_status=access.auth_status,
                download_authorized=access.download_authorized,
                notes=list(access.notes),
            )
            job.updated_at = self.time_fn()

    def _mark_ready(self, job_id: str, artifact_path: Path) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.state = "ready"
            job.zip_path = artifact_path
            job.finished_at = self.time_fn()
            job.expires_at = job.finished_at + self.ttl_seconds
            job.updated_at = job.finished_at
            job.progress.phase = "ready"
            job.progress.message = "ZIP download is ready."
            if job.summary is not None:
                job.summary.artifact_name = artifact_path.name

    def _mark_failed(self, job_id: str, error: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            now = self.time_fn()
            job.state = "failed"
            job.error = error
            job.finished_at = now
            job.expires_at = now + self.ttl_seconds
            job.updated_at = now
            job.progress.phase = "failed"
            job.progress.message = error

    def _transition_state(self, job_id: str, *, state: str, phase: str, message: str | None = None) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            now = self.time_fn()
            if state != job.state:
                job.state = state
            if job.started_at is None and state in {"running", "packaging"}:
                job.started_at = now
            job.updated_at = now
            job.progress.phase = phase
            job.progress.message = message

    def _update_progress(self, job_id: str, progress: DownloadProgress) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.progress = ShootProofJobProgress(
                phase=progress.phase,
                total_discovered=progress.total_discovered,
                downloaded=progress.downloaded,
                skipped=progress.skipped,
                failed=progress.failed,
                current_item=progress.current_item,
                message=progress.message,
            )
            job.updated_at = self.time_fn()

    def _get_job_for_update(self, job_id: str) -> ShootProofJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def _cleanup_job_files(self, job: ShootProofJob) -> None:
        if job.work_dir is None:
            return
        shutil.rmtree(job.work_dir, ignore_errors=True)

    @staticmethod
    def _snapshot(job: ShootProofJob) -> ShootProofJob:
        return ShootProofJob(
            id=job.id,
            url=job.url,
            album_password=job.album_password,
            state=job.state,
            created_at=job.created_at,
            updated_at=job.updated_at,
            progress=ShootProofJobProgress(**asdict(job.progress)),
            summary=None if job.summary is None else ShootProofJobSummary(**asdict(job.summary)),
            error=job.error,
            work_dir=job.work_dir,
            downloads_dir=job.downloads_dir,
            zip_path=job.zip_path,
            started_at=job.started_at,
            finished_at=job.finished_at,
            expires_at=job.expires_at,
        )


def _sanitize_filename(value: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "-" for ch in value.strip().lower())
    cleaned = "-".join(part for part in cleaned.split("-") if part)
    return cleaned or "album"
