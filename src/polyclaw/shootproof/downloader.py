from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import time
from dataclasses import asdict, dataclass, field
from http.cookiejar import CookieJar, LWPCookieJar, MozillaCookieJar
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

import httpx


SHOOTPROOF_API_MEDIA_TYPE = "application/vnd.shootproof+json"
DEFAULT_USER_AGENT = "PolyClaw ShootProof Downloader/0.1"


class ShootProofError(RuntimeError):
    """Base exception for ShootProof download failures."""


class AccessRequiredError(ShootProofError):
    """Raised when the album cannot be accessed with the provided credentials."""


class DownloadAuthorizationError(ShootProofError):
    """Raised when downloads are not authorized for the provided access."""


class RateLimitError(ShootProofError):
    """Raised when ShootProof rate limits the current request."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


@dataclass
class BootstrapData:
    gallery_url: str
    api_root: str
    brand_id: int
    event_id: int
    event_slug: str
    event_name: str
    album_id: int | None
    album_requires_password: bool
    allow_free_digitals: bool
    total_count: int
    raw_app_data: dict[str, Any] = field(default_factory=dict)


@dataclass
class DigitalRule:
    id: int
    name: str
    download_all: bool
    download_limit: int | None
    download_limit_used: int
    has_download_pin: bool
    downloaded_photo_ids: list[int] = field(default_factory=list)
    resolution: str | None = None
    is_for_event_contact: bool = False

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> "DigitalRule":
        downloaded_ids = data.get("downloadedPhotoIds") or data.get("downloaded_photo_ids") or []
        return cls(
            id=int(data["id"]),
            name=str(data.get("name") or f"rule-{data['id']}"),
            download_all=bool(data.get("downloadAll", False)),
            download_limit=data.get("downloadLimit"),
            download_limit_used=int(data.get("downloadLimitUsed", 0) or 0),
            has_download_pin=bool(data.get("hasDownloadPin", False)),
            downloaded_photo_ids=[int(photo_id) for photo_id in downloaded_ids],
            resolution=data.get("resolution"),
            is_for_event_contact=bool(data.get("isForEventContact", False)),
        )


@dataclass
class GalleryAccess:
    url: str
    event_id: int
    album_id: int | None
    auth_status: str
    album_requires_access_code: bool
    photo_count: int | None
    download_authorized: bool
    download_all_supported: bool
    digital_rules: list[DigitalRule] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class PhotoRecord:
    id: int
    album_id: int | None
    display_name: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class DownloadJob:
    id: str
    status: str
    retries: int = 0
    url: str | None = None
    zip_bundle_key: str | None = None
    files: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class RunManifest:
    url: str
    event_id: int
    album_id: int | None
    mode: str
    started_at: float
    finished_at: float | None = None
    total_discovered: int = 0
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    failures: list[dict[str, Any]] = field(default_factory=list)
    downloads: dict[str, dict[str, Any]] = field(default_factory=dict)
    bundle_jobs: list[dict[str, Any]] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True)


@dataclass
class DownloadProgress:
    phase: str
    total_discovered: int = 0
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    current_item: str | None = None
    message: str | None = None


class ShootProofAlbumDownloader:
    """Downloader that mirrors ShootProof's public gallery + client API flows."""

    def __init__(
        self,
        *,
        cookies_path: str | Path | None = None,
        timeout: float = 30.0,
        user_agent: str = DEFAULT_USER_AGENT,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.client = httpx.Client(
            follow_redirects=True,
            timeout=timeout,
            headers={
                "User-Agent": user_agent,
                "Accept": f"{SHOOTPROOF_API_MEDIA_TYPE}, application/json;q=0.9, text/html;q=0.8",
            },
            transport=transport,
        )
        if cookies_path:
            self._load_cookies(cookies_path)

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> "ShootProofAlbumDownloader":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    @staticmethod
    def manifest_path(dest_dir: Path) -> Path:
        return dest_dir / ".shootproof-manifest.json"

    @staticmethod
    def parse_url(url: str) -> tuple[str, str, int | None]:
        parsed = urlparse(url)
        match = re.match(r"^/gallery/([^/]+)(?:/album/(\d+))?/?$", parsed.path)
        if not match:
            raise ShootProofError(f"Unsupported ShootProof URL: {url}")
        event_slug = match.group(1)
        album_id = int(match.group(2)) if match.group(2) else None
        gallery_url = f"{parsed.scheme}://{parsed.netloc}/gallery/{event_slug}"
        return gallery_url, event_slug, album_id

    def bootstrap_from_url(self, url: str) -> BootstrapData:
        response = self.client.get(url)
        response.raise_for_status()
        html = response.text

        match = re.search(r"angularAppData=(\{.*?\});\s*//\]\]>", html, re.S)
        if not match:
            raise ShootProofError("Unable to find ShootProof bootstrap data in the gallery HTML.")

        app_data = json.loads(match.group(1))
        event_data = app_data.get("eventData") or {}
        album_data = app_data.get("albumData") or {}
        brand_data = app_data.get("brandData") or {}
        gallery_url, event_slug, album_id_from_url = self.parse_url(url)

        album_id = album_id_from_url
        if album_id is None and isinstance(album_data.get("id"), int):
            album_id = int(album_data["id"])

        return BootstrapData(
            gallery_url=gallery_url,
            api_root=str(app_data.get("urls", {}).get("apiRoot") or "https://api.shootproof.com/client"),
            brand_id=int(brand_data["id"]),
            event_id=int(event_data["id"]),
            event_slug=event_slug,
            event_name=str(event_data.get("name") or event_slug),
            album_id=album_id,
            album_requires_password=bool(album_data.get("requiresPassword", False)),
            allow_free_digitals=bool(event_data.get("settings", {}).get("allowFreeDigitals", False)),
            total_count=int(event_data.get("settings", {}).get("totalCount") or 0),
            raw_app_data=app_data,
        )

    def get_event_metadata(self, bootstrap: BootstrapData) -> dict[str, Any]:
        url = self._event_endpoint(bootstrap)
        return self._get_json(url)

    def get_album_metadata(
        self,
        bootstrap: BootstrapData,
        album_id: int,
        *,
        authorization_token: str | None = None,
    ) -> dict[str, Any]:
        url = f"{self._event_endpoint(bootstrap)}/album/{album_id}"
        return self._get_json(url, authorization_token=authorization_token)

    def create_authorization_token(
        self,
        bootstrap: BootstrapData,
        *,
        album_id: int | None = None,
        album_password: str | None = None,
        email: str | None = None,
        event_authorization_token: str | None = None,
    ) -> str:
        token_url = f"{bootstrap.api_root.rstrip('/')}/authorization/token"
        payload: dict[str, Any] = {
            "grant_type": "https://developer.shootproof.com/auth#event-grant",
            "event_id": bootstrap.event_id,
        }
        if album_id is not None:
            payload["album_id"] = album_id
        if album_password:
            payload["password"] = album_password
        if email:
            payload["email"] = email

        headers = {"Content-Type": SHOOTPROOF_API_MEDIA_TYPE}
        if event_authorization_token:
            headers["Authorization"] = f"Bearer {event_authorization_token}"

        response = self._request_with_retry("POST", token_url, headers=headers, content=json.dumps(payload))
        if response.status_code in (401, 403):
            detail = _extract_error_detail(response)
            raise AccessRequiredError(f"Failed to create ShootProof authorization token: {detail}")
        response.raise_for_status()
        data = response.json()
        token = data.get("access_token")
        if not token:
            raise ShootProofError("ShootProof authorization token response did not include access_token.")
        return str(token)

    def list_digital_rules(
        self,
        bootstrap: BootstrapData,
        *,
        email: str,
        album_id: int | None = None,
        pins: list[str] | None = None,
        does_accept_terms: bool = False,
    ) -> list[DigitalRule]:
        if not email:
            raise ShootProofError("An email address is required to resolve ShootProof digital rules.")

        if album_id is not None:
            url = f"{self._event_endpoint(bootstrap)}/album/{album_id}/digital-rule"
        else:
            url = f"{self._event_endpoint(bootstrap)}/digital-rule"

        params: list[tuple[str, str]] = [("email", email)]
        for pin in pins or []:
            params.append(("pins[]", pin))
        if does_accept_terms:
            params.append(("doesAcceptTerms", "1"))

        response = self.client.get(url, params=params)
        if response.status_code >= 400:
            detail = _extract_error_detail(response)
            raise DownloadAuthorizationError(f"Failed to list digital rules: {detail}")
        data = response.json()
        items = data.get("items") or []
        return [DigitalRule.from_api(item) for item in items]

    def iter_child_albums(
        self,
        bootstrap: BootstrapData,
        parent_album_id: int,
        *,
        authorization_token: str,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            url = f"{self._event_endpoint(bootstrap)}/album/{parent_album_id}/children"
            data = self._get_json(url, authorization_token=authorization_token, params={"page": page})
            items.extend(data.get("items") or [])
            meta = data.get("meta") or {}
            if page >= int(meta.get("totalPages") or 1):
                break
            page += 1
        return items

    def iter_album_photos(
        self,
        bootstrap: BootstrapData,
        album_id: int,
        *,
        authorization_token: str,
    ) -> list[PhotoRecord]:
        photos: list[PhotoRecord] = []
        page = 1
        while True:
            data = self._get_json(
                f"{self._event_endpoint(bootstrap)}/photo",
                authorization_token=authorization_token,
                params={"filterAlbumId": album_id, "page": page},
            )
            for item in data.get("items") or []:
                photos.append(
                    PhotoRecord(
                        id=int(item["id"]),
                        album_id=album_id,
                        display_name=item.get("filename") or item.get("name") or item.get("title"),
                        raw=item,
                    )
                )
            meta = data.get("meta") or {}
            if page >= int(meta.get("totalPages") or 1):
                break
            page += 1
        return photos

    def inspect_access(
        self,
        url: str,
        *,
        album_password: str | None = None,
        email: str | None = None,
        pins: list[str] | None = None,
        does_accept_terms: bool = False,
    ) -> GalleryAccess:
        bootstrap = self.bootstrap_from_url(url)
        event = self.get_event_metadata(bootstrap)
        notes: list[str] = []
        download_rules: list[DigitalRule] = []
        download_authorized = False
        auth_status = "public"
        download_all_supported = False
        photo_count: int | None = None

        album_requires_access_code = bootstrap.album_requires_password
        if bootstrap.album_id is not None:
            album_meta = self.get_album_metadata(bootstrap, bootstrap.album_id)
            album_requires_access_code = bool(album_meta.get("requiresAccessCode", False))
            photo_count = int(album_meta.get("photosCount") or 0)

        if bootstrap.album_id is not None and album_requires_access_code and not album_password:
            auth_status = "album-password-required"
            notes.append("Album requires an access code before photo enumeration is possible.")
            return GalleryAccess(
                url=url,
                event_id=bootstrap.event_id,
                album_id=bootstrap.album_id,
                auth_status=auth_status,
                album_requires_access_code=album_requires_access_code,
                photo_count=photo_count,
                download_authorized=False,
                download_all_supported=False,
                digital_rules=[],
                notes=notes,
            )

        event_token = self.create_authorization_token(bootstrap, email=email)
        album_token = event_token
        if bootstrap.album_id is not None:
            album_token = self.create_authorization_token(
                bootstrap,
                album_id=bootstrap.album_id,
                album_password=album_password,
                email=email,
                event_authorization_token=event_token,
            )

        auth_status = "authorized"
        if bootstrap.album_id is not None:
            photos = self.iter_album_photos(bootstrap, bootstrap.album_id, authorization_token=album_token)
            photo_count = len(photos)
            notes.append(f"Enumerated {photo_count} photo(s) from the authorized album.")

        if email:
            candidate_rules = self.list_digital_rules(
                bootstrap,
                email=email,
                album_id=bootstrap.album_id,
                pins=pins,
                does_accept_terms=does_accept_terms,
            )
            download_rules = candidate_rules
            download_authorized = bool(candidate_rules)
            download_all_supported = any(rule.download_all for rule in candidate_rules)
            if not candidate_rules:
                notes.append("Digital rule lookup returned no downloadable rules for the provided access.")
        else:
            event_rules = event.get("digitalRules", {}).get("items") or []
            download_rules = [DigitalRule.from_api(item) for item in event_rules]
            download_all_supported = any(rule.download_all for rule in download_rules)
            notes.append("Email not provided, so the access check only used public metadata rules.")

        return GalleryAccess(
            url=url,
            event_id=bootstrap.event_id,
            album_id=bootstrap.album_id,
            auth_status=auth_status,
            album_requires_access_code=album_requires_access_code,
            photo_count=photo_count,
            download_authorized=download_authorized,
            download_all_supported=download_all_supported,
            digital_rules=download_rules,
            notes=notes,
        )

    def download_album(
        self,
        *,
        url: str,
        dest_dir: str | Path,
        email: str,
        album_password: str | None = None,
        pins: list[str] | None = None,
        mode: str = "auto",
        dry_run: bool = False,
        resume: bool = False,
        does_accept_terms: bool = False,
        zip_poll_interval: float = 5.0,
        zip_timeout: float = 300.0,
        progress_callback: Callable[[DownloadProgress], None] | None = None,
    ) -> tuple[GalleryAccess, RunManifest]:
        if mode not in {"auto", "zip", "individual"}:
            raise ShootProofError(f"Unsupported mode: {mode}")

        self._emit_progress(
            progress_callback,
            phase="starting",
            message="Bootstrapping ShootProof album metadata.",
        )
        bootstrap = self.bootstrap_from_url(url)
        if bootstrap.album_id is None:
            raise ShootProofError("The provided ShootProof URL does not point to a specific album.")

        dest_path = Path(dest_dir).expanduser().resolve()
        dest_path.mkdir(parents=True, exist_ok=True)
        manifest = self._load_manifest(dest_path, bootstrap, mode)

        self._emit_progress(
            progress_callback,
            phase="authorizing",
            total_discovered=manifest.total_discovered,
            downloaded=manifest.downloaded,
            skipped=manifest.skipped,
            failed=manifest.failed,
            message="Validating album access and download permissions.",
        )
        access = self.inspect_access(
            url,
            album_password=album_password,
            email=email,
            pins=pins,
            does_accept_terms=does_accept_terms,
        )

        manifest.total_discovered = access.photo_count or 0
        self._save_manifest(dest_path, manifest)
        self._emit_progress(
            progress_callback,
            phase="enumerating",
            total_discovered=manifest.total_discovered,
            downloaded=manifest.downloaded,
            skipped=manifest.skipped,
            failed=manifest.failed,
            message="Album access verified.",
        )

        if dry_run:
            manifest.finished_at = time.time()
            self._save_manifest(dest_path, manifest)
            return access, manifest

        if access.auth_status != "authorized":
            raise AccessRequiredError("Album access is not fully authorized; rerun with the album password.")
        if not access.download_authorized:
            raise DownloadAuthorizationError(
                "ShootProof did not return any downloadable digital rules for the provided email/access."
            )

        event_token = self.create_authorization_token(bootstrap, email=email)
        album_token = self.create_authorization_token(
            bootstrap,
            album_id=bootstrap.album_id,
            album_password=album_password,
            email=email,
            event_authorization_token=event_token,
        )
        rules = access.digital_rules
        photos = self.iter_album_photos(bootstrap, bootstrap.album_id, authorization_token=album_token)
        manifest.total_discovered = len(photos)
        self._emit_progress(
            progress_callback,
            phase="downloading",
            total_discovered=manifest.total_discovered,
            downloaded=manifest.downloaded,
            skipped=manifest.skipped,
            failed=manifest.failed,
            message=f"Preparing to download {manifest.total_discovered} photo(s).",
        )

        zip_failure: str | None = None
        if mode in {"auto", "zip"}:
            zip_rule = next((rule for rule in rules if rule.download_all), None)
            if zip_rule is None:
                zip_failure = "No download-all digital rule is available for this album."
            else:
                try:
                    self._download_via_zip_bundle(
                        bootstrap=bootstrap,
                        album_token=album_token,
                        event_token=event_token,
                        album_id=bootstrap.album_id,
                        email=email,
                        pins=pins or [],
                        digital_rule=zip_rule,
                        dest_dir=dest_path,
                        manifest=manifest,
                        poll_interval=zip_poll_interval,
                        timeout=zip_timeout,
                        progress_callback=progress_callback,
                    )
                    manifest.finished_at = time.time()
                    self._save_manifest(dest_path, manifest)
                    return access, manifest
                except ShootProofError as exc:
                    zip_failure = str(exc)
                    manifest.bundle_jobs.append(
                        {
                            "id": "zip-fallback",
                            "status": "fallback",
                            "reason": zip_failure,
                        }
                    )
                    self._save_manifest(dest_path, manifest)
                    if mode == "zip":
                        raise

        if zip_failure:
            access.notes.append(f"ZIP mode unavailable, falling back to individual downloads: {zip_failure}")

        photo_rule = self._pick_photo_rule(rules)
        self._download_individual_photos(
            bootstrap=bootstrap,
            album_token=album_token,
            album_id=bootstrap.album_id,
            email=email,
            pins=pins or [],
            digital_rule=photo_rule,
            photos=photos,
            dest_dir=dest_path,
            manifest=manifest,
            resume=resume,
            progress_callback=progress_callback,
        )
        manifest.finished_at = time.time()
        self._save_manifest(dest_path, manifest)
        return access, manifest

    def _download_via_zip_bundle(
        self,
        *,
        bootstrap: BootstrapData,
        album_token: str,
        event_token: str,
        album_id: int,
        email: str,
        pins: list[str],
        digital_rule: DigitalRule,
        dest_dir: Path,
        manifest: RunManifest,
        poll_interval: float,
        timeout: float,
        progress_callback: Callable[[DownloadProgress], None] | None,
    ) -> None:
        create_url = f"{self._event_endpoint(bootstrap)}/album/{album_id}/zip-bundle"
        payload = {
            "type": "zip-bundle",
            "digitalRuleId": digital_rule.id,
            "email": email,
            "pins": pins,
            "photoIds": None,
        }
        created = self._post_json(create_url, payload, authorization_token=album_token)
        bundle_id = _first_int(
            created,
            "id",
            "zipBundleId",
            "zip_bundle_id",
        )
        bundle_key = _first_str(created, "zipBundleKey", "bundleKey", "zip_bundle_key")
        bundle_url = _first_str(created, "url", "downloadUrl")

        if bundle_id is None and bundle_url:
            bundle_id = _extract_last_int_from_url(bundle_url)
        if bundle_id is None:
            raise ShootProofError("ZIP bundle creation succeeded but no bundle id was returned.")

        job = DownloadJob(
            id=str(bundle_id),
            status="created",
            url=bundle_url,
            zip_bundle_key=bundle_key,
        )
        manifest.bundle_jobs.append(asdict(job))
        self._save_manifest(dest_dir, manifest)

        ready_data = self._poll_zip_bundle(
            bootstrap,
            bundle_id=bundle_id,
            bundle_key=bundle_key,
            poll_interval=poll_interval,
            timeout=timeout,
            progress_callback=progress_callback,
            manifest=manifest,
        )

        file_entries = self._extract_bundle_file_entries(ready_data)
        if not file_entries and bundle_url:
            bundle_auth = self._authenticate_bundle_via_legacy_endpoint(
                bootstrap,
                bundle_id=bundle_id,
                email=email,
                does_accept_terms=False,
            )
            file_entries = self._extract_bundle_file_entries(bundle_auth)

        if not file_entries:
            raise ShootProofError(
                "ShootProof created a ZIP bundle, but the downloader could not resolve downloadable files from the bundle status."
            )

        for index, file_entry in enumerate(file_entries, start=1):
            file_url = file_entry["url"]
            suggested_name = file_entry.get("filename") or file_entry.get("name") or f"bundle-{bundle_id}-{index}.zip"
            local_path = self._download_binary(file_url, dest_dir, suggested_name=suggested_name)
            manifest.downloaded += 1
            manifest.downloads[f"bundle:{bundle_id}:{index}"] = {
                "path": str(local_path),
                "kind": "zip-bundle-file",
                "source_url": file_url,
            }
            self._save_manifest(dest_dir, manifest)
            self._emit_progress(
                progress_callback,
                phase="downloading",
                total_discovered=manifest.total_discovered,
                downloaded=manifest.downloaded,
                skipped=manifest.skipped,
                failed=manifest.failed,
                current_item=local_path.name,
                message="Downloaded ShootProof ZIP bundle.",
            )

    def _authenticate_bundle_via_legacy_endpoint(
        self,
        bootstrap: BootstrapData,
        *,
        bundle_id: int,
        email: str,
        does_accept_terms: bool,
    ) -> dict[str, Any]:
        endpoint = f"{bootstrap.gallery_url}/bundle/{bundle_id}/auth"
        response = self._request_with_retry(
            "POST",
            endpoint,
            data={
                "zip_bundle_id": str(bundle_id),
                "email": email,
                "doesAcceptTerms": "1" if does_accept_terms else "0",
            },
        )
        if response.status_code >= 400:
            detail = _extract_error_detail(response)
            raise ShootProofError(f"Failed to authenticate legacy ZIP bundle endpoint: {detail}")
        return response.json()

    def _poll_zip_bundle(
        self,
        bootstrap: BootstrapData,
        *,
        bundle_id: int,
        bundle_key: str | None,
        poll_interval: float,
        timeout: float,
        progress_callback: Callable[[DownloadProgress], None] | None = None,
        manifest: RunManifest | None = None,
    ) -> dict[str, Any]:
        url = f"{self._event_endpoint(bootstrap)}/zip-bundle/{bundle_id}"
        deadline = time.time() + timeout
        last_data: dict[str, Any] | None = None

        while time.time() < deadline:
            params = {"zipBundleKey": bundle_key} if bundle_key else None
            data = self._get_json(url, params=params)
            last_data = data
            if self._zip_bundle_ready(data):
                return data
            self._emit_progress(
                progress_callback,
                phase="downloading",
                total_discovered=0 if manifest is None else manifest.total_discovered,
                downloaded=0 if manifest is None else manifest.downloaded,
                skipped=0 if manifest is None else manifest.skipped,
                failed=0 if manifest is None else manifest.failed,
                message=f"Waiting for ShootProof ZIP bundle {bundle_id} to finish preparing.",
            )
            time.sleep(poll_interval)

        raise ShootProofError(
            f"Timed out waiting for ShootProof ZIP bundle {bundle_id} to become ready."
            + ("" if last_data is None else f" Last status: {last_data.get('zipBundleStatusId')!r}.")
        )

    @staticmethod
    def _zip_bundle_ready(data: dict[str, Any]) -> bool:
        if bool(data.get("ready")):
            return True
        return int(data.get("zipBundleStatusId") or 0) == 3

    @staticmethod
    def _extract_bundle_file_entries(data: dict[str, Any]) -> list[dict[str, Any]]:
        candidates = data.get("files") or data.get("zipBundleFiles") or data.get("zipBundleData", {}).get("files")
        if isinstance(candidates, list):
            entries: list[dict[str, Any]] = []
            for item in candidates:
                url = item.get("url") or item.get("downloadUrl")
                if url:
                    entries.append(item)
            if entries:
                return entries

        url = _first_str(data, "downloadUrl", "url")
        if url and url.lower().endswith(".zip"):
            return [{"url": url, "filename": Path(urlparse(url).path).name or "bundle.zip"}]

        return []

    def _download_individual_photos(
        self,
        *,
        bootstrap: BootstrapData,
        album_token: str,
        album_id: int,
        email: str,
        pins: list[str],
        digital_rule: DigitalRule,
        photos: list[PhotoRecord],
        dest_dir: Path,
        manifest: RunManifest,
        resume: bool,
        progress_callback: Callable[[DownloadProgress], None] | None,
    ) -> None:
        pending_photos = list(photos)
        rate_limit_attempts: dict[int, int] = {}
        max_rate_limit_attempts = 6

        while pending_photos:
            next_pending: list[PhotoRecord] = []
            cooldown_seconds = 0.0

            for photo in pending_photos:
                key = str(photo.id)
                existing = manifest.downloads.get(key)
                if resume and existing and Path(existing["path"]).exists():
                    manifest.skipped += 1
                    self._emit_progress(
                        progress_callback,
                        phase="downloading",
                        total_discovered=manifest.total_discovered,
                        downloaded=manifest.downloaded,
                        skipped=manifest.skipped,
                        failed=manifest.failed,
                        current_item=Path(existing["path"]).name,
                        message="Skipping already-downloaded photo.",
                    )
                    continue

                try:
                    photo_download = self._request_photo_download(
                        bootstrap,
                        album_id=album_id,
                        authorization_token=album_token,
                        photo_id=photo.id,
                        digital_rule_id=digital_rule.id,
                        email=email,
                        pins=pins,
                    )
                    download_url = _first_str(photo_download, "downloadUrl", "download_url", "url")
                    if not download_url:
                        raise ShootProofError(f"ShootProof did not return a download URL for photo {photo.id}.")
                    local_path = self._download_binary(download_url, dest_dir, suggested_name=photo.display_name)
                    manifest.downloaded += 1
                    manifest.downloads[key] = {
                        "path": str(local_path),
                        "kind": "photo",
                        "photo_id": photo.id,
                    }
                    rate_limit_attempts.pop(photo.id, None)
                    self._emit_progress(
                        progress_callback,
                        phase="downloading",
                        total_discovered=manifest.total_discovered,
                        downloaded=manifest.downloaded,
                        skipped=manifest.skipped,
                        failed=manifest.failed,
                        current_item=local_path.name,
                        message="Downloaded photo.",
                    )
                except RateLimitError as exc:
                    attempt = rate_limit_attempts.get(photo.id, 0) + 1
                    rate_limit_attempts[photo.id] = attempt
                    if attempt >= max_rate_limit_attempts:
                        manifest.failed += 1
                        manifest.failures.append(
                            {
                                "photo_id": photo.id,
                                "error": (
                                    f"Rate limited after {attempt} attempts: {exc}"
                                ),
                            }
                        )
                        self._emit_progress(
                            progress_callback,
                            phase="downloading",
                            total_discovered=manifest.total_discovered,
                            downloaded=manifest.downloaded,
                            skipped=manifest.skipped,
                            failed=manifest.failed,
                            current_item=photo.display_name or str(photo.id),
                            message=f"Giving up after repeated rate limits: {photo.display_name or photo.id}",
                        )
                    else:
                        next_pending.append(photo)
                        fallback_delay = min(90.0, 5.0 * (2 ** (attempt - 1)))
                        cooldown_seconds = max(cooldown_seconds, exc.retry_after or fallback_delay)
                        self._emit_progress(
                            progress_callback,
                            phase="downloading",
                            total_discovered=manifest.total_discovered,
                            downloaded=manifest.downloaded,
                            skipped=manifest.skipped,
                            failed=manifest.failed,
                            current_item=photo.display_name or str(photo.id),
                            message=(
                                f"ED Collier Photography is rate limiting requests. "
                                f"Retrying {photo.display_name or photo.id} after a cooldown."
                            ),
                        )
                except Exception as exc:  # noqa: BLE001 - manifest should retain the exact failure.
                    manifest.failed += 1
                    manifest.failures.append({"photo_id": photo.id, "error": str(exc)})
                    self._emit_progress(
                        progress_callback,
                        phase="downloading",
                        total_discovered=manifest.total_discovered,
                        downloaded=manifest.downloaded,
                        skipped=manifest.skipped,
                        failed=manifest.failed,
                        current_item=photo.display_name or str(photo.id),
                        message=str(exc),
                    )
                self._save_manifest(dest_dir, manifest)

            if next_pending:
                wait_seconds = max(cooldown_seconds, 5.0)
                self._emit_progress(
                    progress_callback,
                    phase="downloading",
                    total_discovered=manifest.total_discovered,
                    downloaded=manifest.downloaded,
                    skipped=manifest.skipped,
                    failed=manifest.failed,
                    message=(
                        f"Rate limit cooldown in progress. Waiting {int(wait_seconds)}s before retrying "
                        f"{len(next_pending)} photo(s)."
                    ),
                )
                time.sleep(wait_seconds)

            pending_photos = next_pending

    def _request_photo_download(
        self,
        bootstrap: BootstrapData,
        *,
        album_id: int | None,
        authorization_token: str,
        photo_id: int,
        digital_rule_id: int,
        email: str,
        pins: list[str],
    ) -> dict[str, Any]:
        if album_id is not None:
            url = f"{self._event_endpoint(bootstrap)}/album/{album_id}/photo/{photo_id}/download"
        else:
            url = f"{self._event_endpoint(bootstrap)}/photo/{photo_id}/download"
        payload = {
            "type": "download-request",
            "digitalRuleId": digital_rule_id,
            "email": email,
            "pins": pins,
        }
        return self._post_json(url, payload, authorization_token=authorization_token)

    def _download_binary(
        self,
        url: str,
        dest_dir: Path,
        *,
        suggested_name: str | None = None,
    ) -> Path:
        delays = (0.0, 1.0, 2.5, 5.0)
        last_error: httpx.HTTPStatusError | None = None

        for attempt, delay in enumerate(delays, start=1):
            if delay:
                time.sleep(delay)

            with self.client.stream("GET", url) as response:
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    last_error = exc
                    if response.status_code == 429 and attempt < len(delays):
                        continue
                    if response.status_code == 429:
                        raise RateLimitError(
                            _extract_error_detail(response),
                            retry_after=_retry_after_seconds(response),
                        ) from exc
                    raise

                filename = _filename_from_response(response, suggested_name)
                final_path = _unique_path(dest_dir / filename)
                with final_path.open("wb") as handle:
                    for chunk in response.iter_bytes():
                        handle.write(chunk)
                return final_path

        if last_error is not None:
            raise last_error
        raise ShootProofError(f"Failed to download binary content from {url}.")

    def _get_json(
        self,
        url: str,
        *,
        authorization_token: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {}
        if authorization_token:
            headers["Authorization"] = f"Bearer {authorization_token}"
        response = self._request_with_retry("GET", url, headers=headers, params=params)
        if response.status_code >= 400:
            detail = _extract_error_detail(response)
            raise ShootProofError(f"GET {url} failed: {detail}")
        return response.json()

    def _post_json(
        self,
        url: str,
        payload: dict[str, Any],
        *,
        authorization_token: str | None = None,
    ) -> dict[str, Any]:
        headers = {"Content-Type": SHOOTPROOF_API_MEDIA_TYPE}
        if authorization_token:
            headers["Authorization"] = f"Bearer {authorization_token}"
        response = self._request_with_retry("POST", url, headers=headers, content=json.dumps(payload))
        if response.status_code >= 400:
            detail = _extract_error_detail(response)
            raise ShootProofError(f"POST {url} failed: {detail}")
        return response.json()

    def _request_with_retry(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        delays = (0.0, 1.0, 2.5, 5.0)
        last_response: httpx.Response | None = None

        for attempt, delay in enumerate(delays, start=1):
            if delay:
                time.sleep(delay)

            response = self.client.request(method, url, **kwargs)
            last_response = response
            if response.status_code != 429:
                return response

            if attempt == len(delays):
                raise RateLimitError(
                    _extract_error_detail(response),
                    retry_after=_retry_after_seconds(response),
                )

        if last_response is None:
            raise ShootProofError(f"{method} {url} failed before a response was received.")
        return last_response

    @staticmethod
    def _emit_progress(
        callback: Callable[[DownloadProgress], None] | None,
        *,
        phase: str,
        total_discovered: int = 0,
        downloaded: int = 0,
        skipped: int = 0,
        failed: int = 0,
        current_item: str | None = None,
        message: str | None = None,
    ) -> None:
        if callback is None:
            return
        callback(
            DownloadProgress(
                phase=phase,
                total_discovered=total_discovered,
                downloaded=downloaded,
                skipped=skipped,
                failed=failed,
                current_item=current_item,
                message=message,
            )
        )

    def _event_endpoint(self, bootstrap: BootstrapData) -> str:
        api_root = bootstrap.api_root.rstrip("/")
        return f"{api_root}/brand/{bootstrap.brand_id}/event/{bootstrap.event_id}"

    def _load_cookies(self, cookies_path: str | Path) -> None:
        path = Path(cookies_path).expanduser().resolve()
        text = path.read_text(encoding="utf-8")

        if text.lstrip().startswith("{") or text.lstrip().startswith("["):
            self._load_json_cookies(text)
            return

        for jar_type in (MozillaCookieJar, LWPCookieJar):
            jar: CookieJar = jar_type(str(path))
            try:
                jar.load(ignore_discard=True, ignore_expires=True)
            except Exception:  # noqa: BLE001 - we intentionally probe a couple of formats.
                continue

            for cookie in jar:
                self.client.cookies.set(cookie.name, cookie.value, domain=cookie.domain, path=cookie.path)
            return

        raise ShootProofError(f"Unsupported cookie file format: {path}")

    def _load_json_cookies(self, text: str) -> None:
        payload = json.loads(text)
        if isinstance(payload, dict) and "cookies" in payload:
            payload = payload["cookies"]

        if not isinstance(payload, list):
            raise ShootProofError("Cookie JSON must be a list or an object containing a cookies list.")

        for item in payload:
            name = item.get("name")
            value = item.get("value")
            if not name:
                continue
            self.client.cookies.set(
                name,
                value or "",
                domain=item.get("domain"),
                path=item.get("path") or "/",
            )

    def _load_manifest(self, dest_dir: Path, bootstrap: BootstrapData, mode: str) -> RunManifest:
        path = self.manifest_path(dest_dir)
        if not path.exists():
            return RunManifest(
                url=bootstrap.gallery_url if bootstrap.album_id is None else f"{bootstrap.gallery_url}/album/{bootstrap.album_id}",
                event_id=bootstrap.event_id,
                album_id=bootstrap.album_id,
                mode=mode,
                started_at=time.time(),
            )

        data = json.loads(path.read_text(encoding="utf-8"))
        return RunManifest(
            url=data["url"],
            event_id=int(data["event_id"]),
            album_id=data.get("album_id"),
            mode=data.get("mode", mode),
            started_at=float(data.get("started_at") or time.time()),
            finished_at=data.get("finished_at"),
            total_discovered=int(data.get("total_discovered") or 0),
            downloaded=int(data.get("downloaded") or 0),
            skipped=int(data.get("skipped") or 0),
            failed=int(data.get("failed") or 0),
            failures=list(data.get("failures") or []),
            downloads=dict(data.get("downloads") or {}),
            bundle_jobs=list(data.get("bundle_jobs") or []),
        )

    def _save_manifest(self, dest_dir: Path, manifest: RunManifest) -> None:
        self.manifest_path(dest_dir).write_text(manifest.to_json() + "\n", encoding="utf-8")

    @staticmethod
    def _pick_photo_rule(rules: list[DigitalRule]) -> DigitalRule:
        if not rules:
            raise DownloadAuthorizationError("No ShootProof digital rules are available for photo downloads.")
        unlimited = [rule for rule in rules if rule.download_limit is None]
        if unlimited:
            return unlimited[0]
        return rules[0]


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="polyclaw shootproof-download",
        description="Download authorized ShootProof album photos using album access codes and digital rules.",
    )
    parser.add_argument("--url", required=True, help="ShootProof album URL")
    parser.add_argument("--dest", required=True, help="Destination directory")
    parser.add_argument("--email", help="Email address used to resolve ShootProof digital rules")
    parser.add_argument("--album-password", help="Album access code / password for protected albums")
    parser.add_argument("--cookies", help="Optional cookie jar export (Netscape/LWP/JSON)")
    parser.add_argument(
        "--pin",
        action="append",
        default=[],
        help="Optional download PIN. Repeat for multiple PINs.",
    )
    parser.add_argument(
        "--mode",
        choices=["auto", "zip", "individual"],
        default="auto",
        help="Download strategy. 'auto' prefers ZIP bundles and falls back to individual downloads.",
    )
    parser.add_argument("--resume", action="store_true", help="Skip files already recorded in the manifest")
    parser.add_argument("--dry-run", action="store_true", help="Validate access and count photos without downloading")
    parser.add_argument(
        "--accept-terms",
        action="store_true",
        help="Set doesAcceptTerms=1 when resolving digital rules",
    )
    parser.add_argument(
        "--zip-timeout",
        type=float,
        default=300.0,
        help="Seconds to wait for a queued ZIP bundle before failing or falling back",
    )
    parser.add_argument(
        "--zip-poll-interval",
        type=float,
        default=5.0,
        help="Seconds between ZIP bundle status polls",
    )
    return parser


def run_cli(argv: list[str] | None = None) -> int:
    parser = build_argument_parser()
    args = parser.parse_args(argv)

    if not args.dry_run and not args.email:
        parser.error("--email is required unless --dry-run is used")

    with ShootProofAlbumDownloader(cookies_path=args.cookies) as downloader:
        access, manifest = downloader.download_album(
            url=args.url,
            dest_dir=args.dest,
            email=args.email or "",
            album_password=args.album_password,
            pins=args.pin,
            mode=args.mode,
            dry_run=args.dry_run,
            resume=args.resume,
            does_accept_terms=args.accept_terms,
            zip_poll_interval=args.zip_poll_interval,
            zip_timeout=args.zip_timeout,
        )

    print(f"ShootProof event: {access.event_id}")
    print(f"Album id: {access.album_id}")
    print(f"Auth status: {access.auth_status}")
    print(f"Album access code required: {access.album_requires_access_code}")
    print(f"Photos discovered: {manifest.total_discovered}")
    if access.digital_rules:
        print(
            "Digital rules: "
            + ", ".join(
                f"{rule.name}#{rule.id}{' (download-all)' if rule.download_all else ''}"
                for rule in access.digital_rules
            )
        )
    else:
        print("Digital rules: none")
    if access.notes:
        print("Notes:")
        for note in access.notes:
            print(f"  - {note}")

    if not args.dry_run:
        print(
            f"Downloaded: {manifest.downloaded} | Skipped: {manifest.skipped} | Failed: {manifest.failed}"
        )
        print(f"Manifest: {ShootProofAlbumDownloader.manifest_path(Path(args.dest).resolve())}")
    return 0


def _extract_error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        return f"HTTP {response.status_code}"

    detail = payload.get("detail") or payload.get("statusText") or payload.get("title")
    if detail:
        return f"HTTP {response.status_code}: {detail}"
    return f"HTTP {response.status_code}"


def _retry_after_seconds(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if not value:
        return None

    try:
        return max(float(value), 0.0)
    except ValueError:
        return None


def _first_str(payload: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _first_int(payload: dict[str, Any], *keys: str) -> int | None:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
    return None


def _extract_last_int_from_url(url: str) -> int | None:
    parts = [part for part in urlparse(url).path.split("/") if part]
    for part in reversed(parts):
        if part.isdigit():
            return int(part)
    return None


def _filename_from_response(response: httpx.Response, suggested_name: str | None) -> str:
    content_disposition = response.headers.get("content-disposition", "")
    filename = None

    match = re.search(r"filename\*=UTF-8''([^;]+)", content_disposition, re.I)
    if match:
        filename = unquote(match.group(1))
    else:
        match = re.search(r'filename="?([^";]+)"?', content_disposition, re.I)
        if match:
            filename = match.group(1)

    if not filename:
        parsed = urlparse(str(response.request.url))
        query_name = parse_qs(parsed.query).get("filename", [None])[0]
        filename = query_name or Path(parsed.path).name or suggested_name

    if not filename:
        extension = mimetypes.guess_extension(response.headers.get("content-type", "").split(";")[0].strip())
        filename = f"download{extension or ''}"

    filename = os.path.basename(filename)
    return filename or "download.bin"


def _unique_path(path: Path) -> Path:
    if not path.exists():
        return path

    stem = path.stem
    suffix = path.suffix
    counter = 1
    while True:
        candidate = path.with_name(f"{stem}-{counter}{suffix}")
        if not candidate.exists():
            return candidate
        counter += 1
