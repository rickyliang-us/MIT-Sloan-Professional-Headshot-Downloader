from __future__ import annotations

import json
from pathlib import Path

import httpx

from polyclaw.shootproof.downloader import (
    DownloadProgress,
    GalleryAccess,
    ShootProofAlbumDownloader,
    _extract_error_detail,
)


GALLERY_URL = "https://example.shootproof.com/gallery/MITMBA25/album/21566126"
EVENT_ENDPOINT = "https://api.shootproof.com/client/brand/31566/event/28742690"
TOKEN_ENDPOINT = "https://api.shootproof.com/client/authorization/token"


def build_gallery_html(*, album_id: int = 21566126, requires_password: bool = True) -> str:
    app_data = {
        "urls": {"apiRoot": "https://api.shootproof.com/client"},
        "brandData": {"id": "31566"},
        "eventData": {
            "id": "28742690",
            "uriId": "MITMBA25",
            "name": "MIT Sloan . 2025 . MBA Headshots",
            "settings": {
                "allowFreeDigitals": False,
                "totalCount": 10116,
            },
        },
        "albumData": {
            "id": album_id,
            "requiresPassword": requires_password,
        },
    }
    return f"<html><script>angularAppData={json.dumps(app_data)}; //]]></script></html>"


def transport_for(handler):
    return httpx.MockTransport(handler)


def json_response(data: dict, status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, json=data)


def test_bootstrap_parses_gallery_html_fixture():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert str(request.url) == GALLERY_URL
        return httpx.Response(200, text=build_gallery_html())

    with ShootProofAlbumDownloader(transport=transport_for(handler)) as downloader:
        bootstrap = downloader.bootstrap_from_url(GALLERY_URL)

    assert bootstrap.brand_id == 31566
    assert bootstrap.event_id == 28742690
    assert bootstrap.album_id == 21566126
    assert bootstrap.album_requires_password is True
    assert bootstrap.total_count == 10116


def test_inspect_access_reports_password_required_without_password():
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == GALLERY_URL:
            return httpx.Response(200, text=build_gallery_html())
        if str(request.url) == EVENT_ENDPOINT:
            return json_response(
                {
                    "id": 28742690,
                    "digitalRules": {"items": [], "meta": {"downloadAllMaximumPhotoCount": 2499}},
                }
            )
        if str(request.url) == f"{EVENT_ENDPOINT}/album/21566126":
            return json_response(
                {
                    "id": 21566126,
                    "photosCount": 97,
                    "requiresAccessCode": True,
                    "digitalRules": {"items": [], "meta": {"downloadAllMaximumPhotoCount": 2499}},
                }
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    with ShootProofAlbumDownloader(transport=transport_for(handler)) as downloader:
        access = downloader.inspect_access(GALLERY_URL)

    assert isinstance(access, GalleryAccess)
    assert access.auth_status == "album-password-required"
    assert access.album_requires_access_code is True
    assert access.photo_count == 97
    assert access.download_authorized is False


def test_individual_download_handles_pagination_and_resume(tmp_path: Path):
    requests_seen: list[str] = []
    download_counter = {"photo-1": 0, "photo-2": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(f"{request.method} {request.url}")
        url = str(request.url)

        if url == GALLERY_URL:
            return httpx.Response(200, text=build_gallery_html())

        if url == EVENT_ENDPOINT:
            return json_response(
                {
                    "id": 28742690,
                    "digitalRules": {
                        "items": [{"id": 42, "name": "Original", "downloadAll": False, "downloadLimit": None}],
                        "meta": {"downloadAllMaximumPhotoCount": 2499},
                    },
                }
            )

        if url == f"{EVENT_ENDPOINT}/album/21566126":
            return json_response(
                {
                    "id": 21566126,
                    "photosCount": 2,
                    "requiresAccessCode": True,
                    "digitalRules": {"items": [], "meta": {"downloadAllMaximumPhotoCount": 2499}},
                }
            )

        if url == TOKEN_ENDPOINT:
            payload = json.loads(request.content.decode("utf-8"))
            if payload.get("album_id") == 21566126:
                return json_response({"access_token": "album-token"})
            return json_response({"access_token": "event-token"})

        if request.method == "GET" and request.url.path == "/client/brand/31566/event/28742690/photo":
            page = request.url.params.get("page")
            assert request.headers["Authorization"] == "Bearer album-token"
            assert request.url.params["filterAlbumId"] == "21566126"
            if page == "1":
                return json_response(
                    {
                        "meta": {"currentPage": 1, "totalPages": 2, "totalItems": 2, "rows": 25},
                        "items": [{"id": 1, "filename": "headshot-1.jpg"}],
                    }
                )
            return json_response(
                {
                    "meta": {"currentPage": 2, "totalPages": 2, "totalItems": 2, "rows": 25},
                    "items": [{"id": 2, "filename": "headshot-2.jpg"}],
                }
            )

        if request.method == "GET" and request.url.path == "/client/brand/31566/event/28742690/album/21566126/digital-rule":
            assert request.url.params["email"] == "person@example.com"
            return json_response(
                {
                    "items": [
                        {
                            "id": 77,
                            "name": "Original",
                            "downloadAll": False,
                            "downloadLimit": None,
                            "downloadLimitUsed": 0,
                            "hasDownloadPin": False,
                            "downloadedPhotoIds": [],
                        }
                    ]
                }
            )

        if request.method == "POST" and request.url.path.endswith("/photo/1/download"):
            assert request.headers["Authorization"] == "Bearer album-token"
            download_counter["photo-1"] += 1
            return json_response({"downloadUrl": "https://files.example.com/photo-1.jpg"})

        if request.method == "POST" and request.url.path.endswith("/photo/2/download"):
            assert request.headers["Authorization"] == "Bearer album-token"
            download_counter["photo-2"] += 1
            return json_response({"downloadUrl": "https://files.example.com/photo-2.jpg"})

        if url == "https://files.example.com/photo-1.jpg":
            headers = {"Content-Disposition": 'attachment; filename="photo-1.jpg"'}
            return httpx.Response(200, headers=headers, content=b"one")

        if url == "https://files.example.com/photo-2.jpg":
            headers = {"Content-Disposition": 'attachment; filename="photo-2.jpg"'}
            return httpx.Response(200, headers=headers, content=b"two")

        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    dest = tmp_path / "downloads"
    with ShootProofAlbumDownloader(transport=transport_for(handler)) as downloader:
        access, manifest = downloader.download_album(
            url=GALLERY_URL,
            dest_dir=dest,
            email="person@example.com",
            album_password="secret",
            mode="individual",
            resume=False,
        )

    assert access.download_authorized is True
    assert manifest.total_discovered == 2
    assert manifest.downloaded == 2
    assert manifest.failed == 0
    assert (dest / "photo-1.jpg").read_bytes() == b"one"
    assert (dest / "photo-2.jpg").read_bytes() == b"two"

    with ShootProofAlbumDownloader(transport=transport_for(handler)) as downloader:
        _, resumed_manifest = downloader.download_album(
            url=GALLERY_URL,
            dest_dir=dest,
            email="person@example.com",
            album_password="secret",
            mode="individual",
            resume=True,
        )

    assert resumed_manifest.skipped >= 2
    assert download_counter["photo-1"] == 1
    assert download_counter["photo-2"] == 1


def test_zip_bundle_polling_downloads_ready_bundle_file(tmp_path: Path):
    zip_status_calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)

        if url == GALLERY_URL:
            return httpx.Response(200, text=build_gallery_html())

        if url == EVENT_ENDPOINT:
            return json_response(
                {
                    "id": 28742690,
                    "digitalRules": {
                        "items": [{"id": 99, "name": "Album ZIP", "downloadAll": True, "downloadLimit": None}],
                        "meta": {"downloadAllMaximumPhotoCount": 2499},
                    },
                }
            )

        if url == f"{EVENT_ENDPOINT}/album/21566126":
            return json_response(
                {
                    "id": 21566126,
                    "photosCount": 2,
                    "requiresAccessCode": True,
                    "digitalRules": {"items": [], "meta": {"downloadAllMaximumPhotoCount": 2499}},
                }
            )

        if url == TOKEN_ENDPOINT:
            payload = json.loads(request.content.decode("utf-8"))
            if payload.get("album_id") == 21566126:
                return json_response({"access_token": "album-token"})
            return json_response({"access_token": "event-token"})

        if request.method == "GET" and request.url.path == "/client/brand/31566/event/28742690/photo":
            return json_response(
                {
                    "meta": {"currentPage": 1, "totalPages": 1, "totalItems": 2, "rows": 25},
                    "items": [{"id": 1}, {"id": 2}],
                }
            )

        if request.method == "GET" and request.url.path == "/client/brand/31566/event/28742690/album/21566126/digital-rule":
            return json_response(
                {
                    "items": [
                        {
                            "id": 99,
                            "name": "Album ZIP",
                            "downloadAll": True,
                            "downloadLimit": None,
                            "downloadLimitUsed": 0,
                            "hasDownloadPin": False,
                            "downloadedPhotoIds": [],
                        }
                    ]
                }
            )

        if request.method == "POST" and request.url.path.endswith("/album/21566126/zip-bundle"):
            return json_response(
                {
                    "id": 501,
                    "zipBundleKey": "bundle-key",
                    "url": "https://example.shootproof.com/gallery/MITMBA25/bundle/501",
                    "email": "person@example.com",
                }
            )

        if request.method == "GET" and request.url.path.endswith("/zip-bundle/501"):
            zip_status_calls["count"] += 1
            if zip_status_calls["count"] == 1:
                return json_response({"zipBundleStatusId": 1, "ready": False})
            return json_response(
                {
                    "zipBundleStatusId": 3,
                    "ready": True,
                    "files": [{"filename": "album.zip", "url": "https://files.example.com/album.zip"}],
                }
            )

        if url == "https://files.example.com/album.zip":
            headers = {"Content-Disposition": 'attachment; filename="album.zip"'}
            return httpx.Response(200, headers=headers, content=b"zip-bytes")

        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    dest = tmp_path / "zip-downloads"
    with ShootProofAlbumDownloader(transport=transport_for(handler)) as downloader:
        access, manifest = downloader.download_album(
            url=GALLERY_URL,
            dest_dir=dest,
            email="person@example.com",
            album_password="secret",
            mode="zip",
            zip_poll_interval=0,
            zip_timeout=1,
        )

    assert access.download_all_supported is True
    assert manifest.downloaded == 1
    assert manifest.failed == 0
    assert (dest / "album.zip").read_bytes() == b"zip-bytes"
    assert zip_status_calls["count"] >= 2


def test_download_album_emits_progress_updates(tmp_path: Path):
    progress_events: list[DownloadProgress] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)

        if url == GALLERY_URL:
            return httpx.Response(200, text=build_gallery_html())

        if url == EVENT_ENDPOINT:
            return json_response(
                {
                    "id": 28742690,
                    "digitalRules": {
                        "items": [{"id": 42, "name": "Original", "downloadAll": False, "downloadLimit": None}],
                        "meta": {"downloadAllMaximumPhotoCount": 2499},
                    },
                }
            )

        if url == f"{EVENT_ENDPOINT}/album/21566126":
            return json_response(
                {
                    "id": 21566126,
                    "photosCount": 1,
                    "requiresAccessCode": True,
                    "digitalRules": {"items": [], "meta": {"downloadAllMaximumPhotoCount": 2499}},
                }
            )

        if url == TOKEN_ENDPOINT:
            payload = json.loads(request.content.decode("utf-8"))
            if payload.get("album_id") == 21566126:
                return json_response({"access_token": "album-token"})
            return json_response({"access_token": "event-token"})

        if request.method == "GET" and request.url.path == "/client/brand/31566/event/28742690/photo":
            return json_response(
                {
                    "meta": {"currentPage": 1, "totalPages": 1, "totalItems": 1, "rows": 25},
                    "items": [{"id": 1, "filename": "headshot-1.jpg"}],
                }
            )

        if request.method == "GET" and request.url.path == "/client/brand/31566/event/28742690/album/21566126/digital-rule":
            return json_response(
                {
                    "items": [
                        {
                            "id": 77,
                            "name": "Original",
                            "downloadAll": False,
                            "downloadLimit": None,
                            "downloadLimitUsed": 0,
                            "hasDownloadPin": False,
                            "downloadedPhotoIds": [],
                        }
                    ]
                }
            )

        if request.method == "POST" and request.url.path.endswith("/photo/1/download"):
            return json_response({"downloadUrl": "https://files.example.com/photo-1.jpg"})

        if url == "https://files.example.com/photo-1.jpg":
            headers = {"Content-Disposition": 'attachment; filename="photo-1.jpg"'}
            return httpx.Response(200, headers=headers, content=b"one")

        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    with ShootProofAlbumDownloader(transport=transport_for(handler)) as downloader:
        _, manifest = downloader.download_album(
            url=GALLERY_URL,
            dest_dir=tmp_path / "progress-downloads",
            email="person@example.com",
            album_password="secret",
            mode="individual",
            progress_callback=progress_events.append,
        )

    assert manifest.downloaded == 1
    assert [event.phase for event in progress_events[:3]] == ["starting", "authorizing", "enumerating"]
    assert any(event.phase == "downloading" and event.downloaded == 1 for event in progress_events)


def test_individual_download_retries_rate_limited_photos_until_success(tmp_path: Path, monkeypatch):
    post_attempts = {"photo-1": 0}
    sleep_calls: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)

        if url == GALLERY_URL:
            return httpx.Response(200, text=build_gallery_html())

        if url == EVENT_ENDPOINT:
            return json_response(
                {
                    "id": 28742690,
                    "digitalRules": {
                        "items": [{"id": 42, "name": "Original", "downloadAll": False, "downloadLimit": None}],
                        "meta": {"downloadAllMaximumPhotoCount": 2499},
                    },
                }
            )

        if url == f"{EVENT_ENDPOINT}/album/21566126":
            return json_response(
                {
                    "id": 21566126,
                    "photosCount": 1,
                    "requiresAccessCode": True,
                    "digitalRules": {"items": [], "meta": {"downloadAllMaximumPhotoCount": 2499}},
                }
            )

        if url == TOKEN_ENDPOINT:
            payload = json.loads(request.content.decode("utf-8"))
            if payload.get("album_id") == 21566126:
                return json_response({"access_token": "album-token"})
            return json_response({"access_token": "event-token"})

        if request.method == "GET" and request.url.path == "/client/brand/31566/event/28742690/photo":
            return json_response(
                {
                    "meta": {"currentPage": 1, "totalPages": 1, "totalItems": 1, "rows": 25},
                    "items": [{"id": 1, "filename": "headshot-1.jpg"}],
                }
            )

        if request.method == "GET" and request.url.path == "/client/brand/31566/event/28742690/album/21566126/digital-rule":
            return json_response(
                {
                    "items": [
                        {
                            "id": 77,
                            "name": "Original",
                            "downloadAll": False,
                            "downloadLimit": None,
                            "downloadLimitUsed": 0,
                            "hasDownloadPin": False,
                            "downloadedPhotoIds": [],
                        }
                    ]
                }
            )

        if request.method == "POST" and request.url.path.endswith("/photo/1/download"):
            post_attempts["photo-1"] += 1
            if post_attempts["photo-1"] == 1:
                return httpx.Response(429, json={"detail": "Too many requests"}, headers={"Retry-After": "0"})
            return json_response({"downloadUrl": "https://files.example.com/photo-1.jpg"})

        if url == "https://files.example.com/photo-1.jpg":
            headers = {"Content-Disposition": 'attachment; filename="photo-1.jpg"'}
            return httpx.Response(200, headers=headers, content=b"one")

        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    monkeypatch.setattr("polyclaw.shootproof.downloader.time.sleep", sleep_calls.append)

    with ShootProofAlbumDownloader(transport=transport_for(handler)) as downloader:
        _, manifest = downloader.download_album(
            url=GALLERY_URL,
            dest_dir=tmp_path / "rate-limit-downloads",
            email="person@example.com",
            album_password="secret",
            mode="individual",
        )

    assert manifest.downloaded == 1
    assert manifest.failed == 0
    assert post_attempts["photo-1"] >= 2
    assert sleep_calls


def test_extract_error_detail_handles_structured_json():
    response = httpx.Response(403, json={"detail": "No authorization credentials provided."})
    assert "No authorization credentials provided." in _extract_error_detail(response)
