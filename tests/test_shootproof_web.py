from __future__ import annotations

import time
from pathlib import Path

import pytest

import polyclaw.web.app as app_module
from polyclaw.shootproof.downloader import DownloadProgress, GalleryAccess, RunManifest, ShootProofError
from polyclaw.web.shootproof_service import ShootProofJobService


class FakeDownloader:
    def __enter__(self) -> "FakeDownloader":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None

    def download_album(
        self,
        *,
        url: str,
        dest_dir: Path,
        email: str,
        album_password: str | None = None,
        mode: str = "individual",
        resume: bool = False,
        progress_callback=None,
        **_: object,
    ) -> tuple[GalleryAccess, RunManifest]:
        dest_dir.mkdir(parents=True, exist_ok=True)

        if progress_callback is not None:
            progress_callback(
                DownloadProgress(
                    phase="downloading",
                    total_discovered=2,
                    downloaded=1,
                    skipped=0,
                    failed=0,
                    current_item="photo-1.jpg",
                    message="Downloaded photo.",
                )
            )

        (dest_dir / "photo-1.jpg").write_bytes(b"one")
        (dest_dir / "photo-2.jpg").write_bytes(b"two")
        (dest_dir / ".shootproof-manifest.json").write_text("{}", encoding="utf-8")
        access = GalleryAccess(
            url=url,
            event_id=28742690,
            album_id=21566126,
            auth_status="authorized",
            album_requires_access_code=True,
            photo_count=2,
            download_authorized=True,
            download_all_supported=False,
            notes=["Enumerated 2 photo(s) from the authorized album."],
        )
        manifest = RunManifest(
            url=url,
            event_id=28742690,
            album_id=21566126,
            mode=mode,
            started_at=time.time(),
            total_discovered=2,
            downloaded=2,
            skipped=0,
            failed=0,
        )
        return access, manifest


class ExplodingDownloader(FakeDownloader):
    def download_album(self, **kwargs: object) -> tuple[GalleryAccess, RunManifest]:
        raise ShootProofError("Synthetic download failure")


class PartialDownloader(FakeDownloader):
    def download_album(self, **kwargs: object) -> tuple[GalleryAccess, RunManifest]:
        access, manifest = super().download_album(**kwargs)
        manifest.downloaded = 1
        manifest.failed = 1
        manifest.failures.append({"photo_id": 2, "error": "HTTP 429: Too many requests"})
        return access, manifest


def wait_for_job(service: ShootProofJobService, job_id: str, *, timeout: float = 2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = service.get_job(job_id)
        if job is not None and job.state in {"ready", "failed"}:
            return job
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for job {job_id}")


def test_job_service_requires_configured_email(tmp_path: Path):
    service = ShootProofJobService(
        default_email="",
        work_root=tmp_path,
        downloader_factory=FakeDownloader,
    )

    with pytest.raises(ShootProofError):
        service.create_job(
            url="https://example.shootproof.com/gallery/MITMBA25/album/21566126",
            album_password="6992",
        )


def test_job_service_rejects_invalid_album_url(tmp_path: Path):
    service = ShootProofJobService(
        default_email="person@example.com",
        work_root=tmp_path,
        downloader_factory=FakeDownloader,
    )

    with pytest.raises(ValueError):
        service.create_job(url="https://example.shootproof.com/gallery/MITMBA25", album_password="6992")


def test_job_service_creates_ready_zip_and_tracks_progress(tmp_path: Path):
    service = ShootProofJobService(
        default_email="person@example.com",
        work_root=tmp_path,
        downloader_factory=FakeDownloader,
    )

    job = service.create_job(
        url="https://example.shootproof.com/gallery/MITMBA25/album/21566126",
        album_password="6992",
    )
    finished = wait_for_job(service, job.id)

    assert finished.state == "ready"
    assert finished.progress.downloaded >= 1
    assert finished.summary is not None
    assert finished.summary.album_id == 21566126

    zip_path = service.get_job_zip_path(job.id)
    assert zip_path is not None
    assert zip_path.exists()


def test_job_service_cleanup_removes_expired_artifacts(tmp_path: Path):
    current_time = [1_700_000_000.0]
    service = ShootProofJobService(
        default_email="person@example.com",
        work_root=tmp_path,
        downloader_factory=FakeDownloader,
        ttl_seconds=60,
        time_fn=lambda: current_time[0],
    )

    job = service.create_job(
        url="https://example.shootproof.com/gallery/MITMBA25/album/21566126",
        album_password="6992",
    )
    finished = wait_for_job(service, job.id)
    assert finished.work_dir is not None
    assert finished.work_dir.exists()

    current_time[0] += 61
    service.cleanup_expired_jobs()

    assert service.get_job(job.id) is None
    assert not finished.work_dir.exists()


def test_flask_routes_report_job_status_and_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    service = ShootProofJobService(
        default_email="person@example.com",
        work_root=tmp_path,
        downloader_factory=FakeDownloader,
    )
    monkeypatch.setattr(app_module, "_shootproof_service", service)
    client = app_module.app.test_client()

    create_response = client.post(
        "/api/shootproof/jobs",
        json={
            "url": "https://example.shootproof.com/gallery/MITMBA25/album/21566126",
            "albumPassword": "6992",
        },
    )
    assert create_response.status_code == 202
    job_id = create_response.get_json()["jobId"]

    finished = wait_for_job(service, job_id)
    assert finished.state == "ready"

    status_response = client.get(f"/api/shootproof/jobs/{job_id}")
    assert status_response.status_code == 200
    payload = status_response.get_json()
    assert payload["state"] == "ready"
    assert payload["downloadUrl"] == f"/api/shootproof/jobs/{job_id}/download"

    download_response = client.get(f"/api/shootproof/jobs/{job_id}/download")
    assert download_response.status_code == 200
    assert download_response.headers["Content-Type"].startswith("application/zip")


def test_flask_download_endpoint_rejects_non_ready_job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    service = ShootProofJobService(
        default_email="person@example.com",
        work_root=tmp_path,
        downloader_factory=ExplodingDownloader,
    )
    monkeypatch.setattr(app_module, "_shootproof_service", service)
    client = app_module.app.test_client()

    create_response = client.post(
        "/api/shootproof/jobs",
        json={
            "url": "https://example.shootproof.com/gallery/MITMBA25/album/21566126",
            "albumPassword": "6992",
        },
    )
    job_id = create_response.get_json()["jobId"]
    finished = wait_for_job(service, job_id)

    assert finished.state == "failed"
    download_response = client.get(f"/api/shootproof/jobs/{job_id}/download")
    assert download_response.status_code == 409


def test_job_service_does_not_mark_partial_album_ready(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    service = ShootProofJobService(
        default_email="person@example.com",
        work_root=tmp_path,
        downloader_factory=PartialDownloader,
    )
    monkeypatch.setattr(app_module, "_shootproof_service", service)
    client = app_module.app.test_client()

    create_response = client.post(
        "/api/shootproof/jobs",
        json={
            "url": "https://example.shootproof.com/gallery/MITMBA25/album/21566126",
            "albumPassword": "6992",
        },
    )
    job_id = create_response.get_json()["jobId"]
    finished = wait_for_job(service, job_id)

    assert finished.state == "failed"
    assert finished.error is not None
    assert "Download incomplete" in finished.error
