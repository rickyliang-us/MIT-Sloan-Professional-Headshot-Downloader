import logging
from pathlib import Path

from flask import Flask, abort, jsonify, request, send_file, send_from_directory


logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
FRONTEND_BUILD_DIR = STATIC_DIR / "app"

app = Flask(__name__, static_folder=str(STATIC_DIR))

_shootproof_service = None


def get_shootproof_service():
    global _shootproof_service
    if _shootproof_service is None:
        from polyclaw.config import settings
        from polyclaw.web.shootproof_service import ShootProofJobService

        _shootproof_service = ShootProofJobService(
            default_email=settings.shootproof_default_email,
            ttl_seconds=settings.shootproof_job_ttl_seconds,
            max_concurrent_jobs=settings.shootproof_max_concurrent_jobs,
        )
    return _shootproof_service


def frontend_entry_dir() -> Path:
    return FRONTEND_BUILD_DIR if (FRONTEND_BUILD_DIR / "index.html").exists() else STATIC_DIR


@app.after_request
def add_cors(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "*"
    return response


@app.route("/")
def index():
    directory = frontend_entry_dir()
    return send_from_directory(str(directory), "index.html")


@app.route("/api/healthz")
def healthz():
    return jsonify({"status": "ok"})


@app.route("/api/shootproof/jobs", methods=["POST"])
def create_shootproof_job():
    payload = request.get_json(silent=True) or {}
    album_url = str(payload.get("url") or "").strip()
    album_password = str(payload.get("albumPassword") or "").strip()

    if not album_url:
        return jsonify({"error": "Album URL is required."}), 400
    if not album_password:
        return jsonify({"error": "Album password is required."}), 400

    service = get_shootproof_service()
    try:
        job = service.create_job(url=album_url, album_password=album_password)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:  # noqa: BLE001
        logger.exception("Failed to create headshot download job")
        status = 503 if "SHOOTPROOF_DEFAULT_EMAIL" in str(exc) else 500
        return jsonify({"error": str(exc)}), status

    return jsonify({"jobId": job.id}), 202


@app.route("/api/shootproof/jobs/<job_id>")
def get_shootproof_job(job_id: str):
    service = get_shootproof_service()
    job = service.get_job(job_id)
    if job is None:
        return jsonify({"error": f"Unknown headshot download job {job_id}"}), 404
    return jsonify(service.serialize_job(job))


@app.route("/api/shootproof/jobs/<job_id>/download")
def download_shootproof_job(job_id: str):
    service = get_shootproof_service()
    job = service.get_job(job_id)
    if job is None:
        return jsonify({"error": f"Unknown headshot download job {job_id}"}), 404
    if job.state != "ready":
        return jsonify({"error": "The ZIP file is not ready yet."}), 409

    zip_path = service.get_job_zip_path(job_id)
    if zip_path is None:
        return jsonify({"error": "The ZIP artifact is no longer available."}), 410

    return send_file(
        str(zip_path),
        mimetype="application/zip",
        as_attachment=True,
        download_name=zip_path.name,
        max_age=0,
    )


@app.route("/api/shootproof/jobs/<job_id>", methods=["DELETE"])
def delete_shootproof_job(job_id: str):
    service = get_shootproof_service()
    try:
        deleted = service.delete_job(job_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409

    if not deleted:
        return jsonify({"error": f"Unknown headshot download job {job_id}"}), 404
    return jsonify({"deleted": True, "jobId": job_id})


@app.route("/<path:full_path>")
def frontend_routes(full_path: str):
    if full_path.startswith("api/"):
        abort(404)

    directory = frontend_entry_dir()
    requested = directory / full_path

    if requested.is_file():
        return send_from_directory(str(directory), full_path)

    if "." in Path(full_path).name:
        abort(404)

    return send_from_directory(str(directory), "index.html")
