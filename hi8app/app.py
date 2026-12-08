import os
import re
import signal
import subprocess
import shlex
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, jsonify, render_template, request, send_file

from modules.clips import delete_clip, list_clips, merge_clips, reorder_clips, split_clip_at_time, update_clip_title
from modules.publisher import publish_project
from modules.splitter import split_project
import utils
from utils import list_projects, load_project, sanitize_name, save_project
from utils import load_settings, save_settings

app = Flask(__name__)
ACTIVE_PUBLISHES: dict[str, dict] = {}

# Load persisted settings and apply projects_dir if one has been saved
_settings = load_settings()
if _settings.get("projects_dir"):
    utils.PROJECTS_DIR = Path(_settings["projects_dir"])

# Subdirectories created inside every project folder
PROJECT_SUBDIRS = ["source", "clips", "thumbs", "deleted", "menu", "output"]


def _is_valid_project_name(name: str) -> bool:
    """Reject characters that are illegal in Windows/Linux directory names."""
    return bool(name) and not name.isspace() and not re.search(r'[\\/:*?"<>|]', name)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _append_publish_log(project_data: dict, message: str) -> None:
    progress = project_data.setdefault("publish_progress", {})
    logs = progress.setdefault("logs", [])
    if not logs or logs[-1] != message:
        logs.append(message)


def _set_publish_progress(
    project_data: dict,
    *,
    state: str,
    message: str,
    step: int | None = None,
    total_steps: int | None = None,
    detail: str = "",
    error: str = "",
) -> None:
    now = _utc_now()
    progress = project_data.setdefault("publish_progress", {})
    if "started_at" not in progress:
        progress["started_at"] = now
    progress.update({
        "state": state,
        "message": message,
        "step": step,
        "total_steps": total_steps,
        "detail": detail,
        "error": error,
        "updated_at": now,
    })
    line = message if not detail else f"{message} — {detail}"
    _append_publish_log(project_data, line)


def _coerce_publish_liveness(sanitized: str, project_data: dict) -> dict:
    """Convert orphaned 'publishing' state into a stalled publish record.

    Publishing runs synchronously inside this Flask process. If a project is
    marked as running but is not present in ACTIVE_PUBLISHES, the request that
    owned that work is gone and the persisted state is stale.
    """
    progress = project_data.get("publish_progress")
    if sanitized in ACTIVE_PUBLISHES:
        return project_data

    running = (
        project_data.get("status") == "publishing" or
        (progress and progress.get("state") == "running")
    )
    if not running:
        return project_data

    project_data["status"] = "clips_ready"
    _set_publish_progress(
        project_data,
        state="stalled",
        message="Publish is no longer running",
        step=progress.get("step") if progress else None,
        total_steps=progress.get("total_steps") if progress else None,
        detail="The previous publish request ended before completion.",
    )
    save_project(sanitized, project_data)
    return project_data


def _terminate_publish_process(sanitized: str) -> bool:
    tracker = ACTIVE_PUBLISHES.get(sanitized)
    if not tracker:
        return False

    tracker["cancel_requested"] = True
    proc = tracker.get("process")
    if proc is None or proc.poll() is not None:
        return False

    try:
        os.killpg(proc.pid, signal.SIGTERM)
        for _ in range(10):
            if proc.poll() is not None:
                return True
            time.sleep(0.1)
        os.killpg(proc.pid, signal.SIGKILL)
        return True
    except ProcessLookupError:
        return False


def _run_publish_command(sanitized: str, cmd: list[str], env: dict | None = None) -> tuple[bool, str]:
    tracker = ACTIVE_PUBLISHES[sanitized]
    command = " ".join(shlex.quote(part) for part in cmd)
    if tracker.get("cancel_requested"):
        return False, f"$ {command}\nPublish cancelled."

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, **(env or {})},
        start_new_session=True,
    )
    tracker["process"] = proc
    try:
        stdout, stderr = proc.communicate()
    finally:
        tracker["process"] = None

    output = stderr or stdout or ""
    text = f"$ {command}\n{output}".strip()
    if tracker.get("cancel_requested"):
        return False, (text + "\nPublish cancelled.").strip()
    if proc.returncode != 0:
        return False, text
    return True, text


# ---------------------------------------------------------------------------
# GET / and GET /api
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api")
def api_health():
    return jsonify({"status": "ok", "routes": [
        "POST /api/project/create",
        "GET  /api/projects",
        "POST /api/project/<project_name>/split",
        "GET  /api/project/<project_name>/clips",
        "GET  /api/project/<project_name>/publish_status",
        "POST /api/project/<project_name>/publish_log/clear",
        "POST /api/project/<project_name>/publish/cancel",
        "PATCH /api/project/<project_name>/clips/<clip_id>",
        "POST /api/project/<project_name>/clips/reorder",
        "DELETE /api/project/<project_name>/clips/<clip_id>",
        "GET  /api/project/<project_name>/thumbs/<filename>",
        "GET  /api/project/<project_name>/stream/<clip_id>",
        "POST /api/project/<project_name>/publish",
    ]})


# ---------------------------------------------------------------------------
# GET  /api/settings
# POST /api/settings
# ---------------------------------------------------------------------------

@app.route("/api/settings", methods=["GET"])
def get_settings():
    return jsonify({
        "projects_dir": str(utils.PROJECTS_DIR) if utils.PROJECTS_DIR else None,
        "is_default": not load_settings().get("projects_dir"),
    }), 200


@app.route("/api/settings", methods=["POST"])
def post_settings():
    body = request.get_json(silent=True) or {}
    projects_dir = body.get("projects_dir", "").strip()
    if not projects_dir:
        return jsonify({"error": "projects_dir is required"}), 400
    p = Path(projects_dir)
    if not p.is_absolute():
        return jsonify({"error": "projects_dir must be an absolute path"}), 400
    p.mkdir(parents=True, exist_ok=True)
    utils.PROJECTS_DIR = p
    save_settings({"projects_dir": str(p)})
    return jsonify({"projects_dir": str(p)}), 200


# ---------------------------------------------------------------------------
# GET /api/browse_dir  — opens a native folder-picker dialog, returns path
# ---------------------------------------------------------------------------

@app.route("/api/browse_dir", methods=["GET"])
def browse_dir():
    import subprocess
    ps_script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
        "$d.Description = 'Select projects folder'; "
        "$d.ShowNewFolderButton = $true; "
        "if ($d.ShowDialog() -eq 'OK') { $d.SelectedPath } else { '' }"
    )
    try:
        ps = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            capture_output=True, text=True, timeout=120,
        )
        win_path = ps.stdout.strip()
    except FileNotFoundError:
        return jsonify({"error": "powershell.exe not found"}), 500

    if not win_path:
        return jsonify({"path": None}), 200

    wsl = subprocess.run(["wslpath", win_path], capture_output=True, text=True)
    path = wsl.stdout.strip() if wsl.returncode == 0 else win_path
    return jsonify({"path": path}), 200


# ---------------------------------------------------------------------------
# GET /api/browse  — opens a native file-picker dialog, returns chosen path
# ---------------------------------------------------------------------------

@app.route("/api/browse", methods=["GET"])
def browse_file():
    import subprocess
    # Use a Windows file-picker dialog via PowerShell (works from WSL)
    ps_script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$d = New-Object System.Windows.Forms.OpenFileDialog; "
        "$d.Filter = 'Video files|*.avi;*.mp4;*.mov;*.mkv;*.mpg;*.mpeg;*.m4v;*.wmv|All files|*.*'; "
        "$d.Title = 'Select source video'; "
        "if ($d.ShowDialog() -eq 'OK') { $d.FileName } else { '' }"
    )
    try:
        ps = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            capture_output=True, text=True, timeout=120,
        )
        win_path = ps.stdout.strip()
    except FileNotFoundError:
        return jsonify({"error": "powershell.exe not found — cannot open file dialog"}), 500

    if not win_path:
        return jsonify({"path": None}), 200

    # Convert Windows path (e.g. E:\foo\bar.avi) to a WSL path (/mnt/e/foo/bar.avi)
    wsl = subprocess.run(["wslpath", win_path], capture_output=True, text=True)
    path = wsl.stdout.strip() if wsl.returncode == 0 else win_path
    return jsonify({"path": path}), 200


# ---------------------------------------------------------------------------
# GET /api/preview_source?path=...  — stream a local video file for preview
# ---------------------------------------------------------------------------

_PREVIEW_MIMETYPES = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".avi": "video/x-msvideo",
    ".mov": "video/quicktime",
    ".mkv": "video/x-matroska",
    ".mpg": "video/mpeg",
    ".mpeg": "video/mpeg",
    ".wmv": "video/x-ms-wmv",
}


@app.route("/api/preview_source", methods=["GET"])
def preview_source():
    path = request.args.get("path", "").strip()
    if not path or not os.path.isabs(path):
        return jsonify({"error": "Invalid path"}), 400
    if not os.path.isfile(path):
        return jsonify({"error": "File not found"}), 404
    mimetype = _PREVIEW_MIMETYPES.get(Path(path).suffix.lower(), "video/mp4")
    return send_file(path, mimetype=mimetype, conditional=True)


# ---------------------------------------------------------------------------
# POST /api/project/create
# ---------------------------------------------------------------------------

@app.route("/api/project/create", methods=["POST"])
def create_project():
    body = request.get_json(silent=True) or {}

    source_video = body.get("source_video", "").strip()
    project_name = body.get("project_name", "").strip()

    # --- validation ---
    if not source_video or not project_name:
        return jsonify({"error": "source_video and project_name are required"}), 400

    if not _is_valid_project_name(project_name):
        return jsonify({"error": r'project_name must not contain \ / : * ? " < > |'}), 400

    if not os.path.isabs(source_video):
        return jsonify({"error": "source_video must be an absolute path"}), 400

    if not os.path.isfile(source_video):
        return jsonify({"error": "source_video path does not exist or is not a file"}), 400

    sanitized = sanitize_name(project_name)
    project_dir = utils.PROJECTS_DIR / sanitized

    # --- idempotency: return existing project if folder already exists ---
    if project_dir.exists():
        existing = load_project(sanitized)
        if existing:
            existing["working_dir"] = str(project_dir.resolve())
            return jsonify(existing), 409
        # Folder exists but no valid project.json — treat as collision too
        return jsonify({"error": "A project folder with that name already exists but has no valid project.json"}), 409

    # --- create directory structure ---
    for subdir in PROJECT_SUBDIRS:
        (project_dir / subdir).mkdir(parents=True, exist_ok=True)

    # --- write project.json ---
    now = _utc_now()
    project_data = {
        "project_id": str(uuid.uuid4()),
        "project_name": project_name,
        "source_video": source_video,
        "created_at": now,
        "status": "created",
        "clips": [],
    }
    save_project(sanitized, project_data)

    response = {
        "project_id": project_data["project_id"],
        "project_name": project_data["project_name"],
        "working_dir": str(project_dir.resolve()),
        "status": "created",
    }
    return jsonify(response), 200


# ---------------------------------------------------------------------------
# DELETE /api/project/<project_name>
# ---------------------------------------------------------------------------

@app.route("/api/project/<project_name>", methods=["DELETE"])
def delete_project(project_name):
    import shutil
    sanitized = sanitize_name(project_name)
    if sanitized in ACTIVE_PUBLISHES:
        return jsonify({"error": "Cannot delete a project while publishing is still running"}), 409
    project_dir = utils.PROJECTS_DIR / sanitized
    if not project_dir.is_dir():
        return jsonify({"error": f"Project '{project_name}' not found"}), 404
    shutil.rmtree(project_dir)
    return jsonify({"deleted": True, "project_name": project_name}), 200


# ---------------------------------------------------------------------------
# PATCH /api/project/<project_name>/rename
# ---------------------------------------------------------------------------

@app.route("/api/project/<project_name>/rename", methods=["PATCH"])
def rename_project(project_name):
    sanitized = sanitize_name(project_name)
    project_data = load_project(sanitized)
    if project_data is None:
        return jsonify({"error": f"Project '{project_name}' not found"}), 404

    body = request.get_json(silent=True) or {}
    new_name = body.get("project_name", "").strip()

    if not new_name:
        return jsonify({"error": "project_name is required"}), 400
    if not _is_valid_project_name(new_name):
        return jsonify({"error": r'project_name must not contain \ / : * ? " < > |'}), 400

    new_sanitized = sanitize_name(new_name)
    old_dir = utils.PROJECTS_DIR / sanitized
    new_dir = utils.PROJECTS_DIR / new_sanitized

    if new_sanitized != sanitized:
        if new_dir.exists():
            return jsonify({"error": "A project with that name already exists"}), 409
        old_dir.rename(new_dir)

    project_data["project_name"] = new_name
    save_project(new_sanitized, project_data)

    return jsonify({"project_name": new_name, "sanitized_name": new_sanitized}), 200


# ---------------------------------------------------------------------------
# POST /api/project/<project_name>/split
# ---------------------------------------------------------------------------

@app.route("/api/project/<project_name>/split", methods=["POST"])
def split(project_name):
    sanitized = sanitize_name(project_name)
    project_data = load_project(sanitized)
    if project_data is None:
        return jsonify({"error": f"Project '{project_name}' not found"}), 404

    if project_data.get("status") != "created":
        return jsonify({"error": "Project has already been split. Delete all clips first to re-split."}), 409

    project_dir = utils.PROJECTS_DIR / sanitized
    ok, payload = split_project(project_data, project_dir)
    if not ok:
        return jsonify(payload), 500

    project_data["status"] = "clips_ready"
    project_data["clips"] = payload["clips"]
    save_project(sanitized, project_data)

    return jsonify({
        "status": "clips_ready",
        "clip_count": len(payload["clips"]),
        "clips": payload["clips"],
    }), 200


# ---------------------------------------------------------------------------
# MODULE 3 — Clip Management
# ---------------------------------------------------------------------------

@app.route("/api/project/<project_name>/clips", methods=["GET"])
def get_clips(project_name):
    sanitized = sanitize_name(project_name)
    project_data = load_project(sanitized)
    if project_data is None:
        return jsonify({"error": f"Project '{project_name}' not found"}), 404
    return jsonify({"clips": list_clips(project_data, sanitized)}), 200


@app.route("/api/project/<project_name>/clips/reorder", methods=["POST"])
def reorder(project_name):
    sanitized = sanitize_name(project_name)
    project_data = load_project(sanitized)
    if project_data is None:
        return jsonify({"error": f"Project '{project_name}' not found"}), 404

    body = request.get_json(silent=True) or {}
    order = body.get("order")
    if not isinstance(order, list):
        return jsonify({"error": "'order' must be a list of clip ids"}), 400

    updated, payload, status = reorder_clips(project_data, order)
    if updated:
        save_project(sanitized, updated)
    return jsonify(payload), status


@app.route("/api/project/<project_name>/clips/<clip_id>", methods=["PATCH"])
def patch_clip(project_name, clip_id):
    sanitized = sanitize_name(project_name)
    project_data = load_project(sanitized)
    if project_data is None:
        return jsonify({"error": f"Project '{project_name}' not found"}), 404

    body = request.get_json(silent=True) or {}
    title = body.get("title", "").strip()

    updated, payload, status = update_clip_title(project_data, sanitized, clip_id, title)
    if updated:
        save_project(sanitized, updated)
    return jsonify(payload), status


@app.route("/api/project/<project_name>/clips/<clip_id>/merge_next", methods=["POST"])
def merge_clip_next(project_name, clip_id):
    sanitized = sanitize_name(project_name)
    project_data = load_project(sanitized)
    if project_data is None:
        return jsonify({"error": f"Project '{project_name}' not found"}), 404

    project_dir = utils.PROJECTS_DIR / sanitized
    updated, payload, status = merge_clips(project_data, project_dir, sanitized, clip_id)
    if updated:
        save_project(sanitized, updated)
    return jsonify(payload), status


@app.route("/api/project/<project_name>/clips/<clip_id>/split_at", methods=["POST"])
def split_clip(project_name, clip_id):
    sanitized = sanitize_name(project_name)
    project_data = load_project(sanitized)
    if project_data is None:
        return jsonify({"error": f"Project '{project_name}' not found"}), 404

    body = request.get_json(silent=True) or {}
    try:
        at = float(body["at"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "'at' (seconds) is required and must be a number"}), 400

    project_dir = utils.PROJECTS_DIR / sanitized
    updated, payload, status = split_clip_at_time(project_data, project_dir, sanitized, clip_id, at)
    if updated:
        save_project(sanitized, updated)
    return jsonify(payload), status


@app.route("/api/project/<project_name>/clips/<clip_id>", methods=["DELETE"])
def soft_delete_clip(project_name, clip_id):
    sanitized = sanitize_name(project_name)
    project_data = load_project(sanitized)
    if project_data is None:
        return jsonify({"error": f"Project '{project_name}' not found"}), 404

    project_dir = utils.PROJECTS_DIR / sanitized
    updated, payload, status = delete_clip(project_data, project_dir, clip_id)
    if updated:
        save_project(sanitized, updated)
    return jsonify(payload), status


@app.route("/api/project/<project_name>/thumbs/<filename>", methods=["GET"])
def serve_thumb(project_name, filename):
    sanitized = sanitize_name(project_name)
    thumb_path = (utils.PROJECTS_DIR / sanitized / "thumbs" / filename).resolve()
    # Guard against path traversal
    allowed_dir = (utils.PROJECTS_DIR / sanitized / "thumbs").resolve()
    if not str(thumb_path).startswith(str(allowed_dir)):
        return jsonify({"error": "Invalid path"}), 400
    if not thumb_path.is_file():
        return jsonify({"error": "Thumbnail not found"}), 404
    return send_file(thumb_path, mimetype="image/jpeg")


@app.route("/api/project/<project_name>/stream/<clip_id>", methods=["GET"])
def stream_clip(project_name, clip_id):
    sanitized = sanitize_name(project_name)
    project_data = load_project(sanitized)
    if project_data is None:
        return jsonify({"error": f"Project '{project_name}' not found"}), 404

    clip = next(
        (c for c in project_data.get("clips", [])
         if c["id"] == clip_id and not c.get("deleted")),
        None,
    )
    if clip is None:
        return jsonify({"error": f"Clip '{clip_id}' not found"}), 404

    clip_path = (utils.PROJECTS_DIR / sanitized / "clips" / clip["filename"]).resolve()
    if not clip_path.is_file():
        return jsonify({"error": "Clip file missing from disk"}), 404
    return send_file(clip_path, mimetype="video/mp4", conditional=True)


# ---------------------------------------------------------------------------
# GET /api/project/<project_name>  — project metadata (no clips array)
# ---------------------------------------------------------------------------

@app.route("/api/project/<project_name>", methods=["GET"])
def get_project(project_name):
    sanitized = sanitize_name(project_name)
    project_data = load_project(sanitized)
    if project_data is None:
        return jsonify({"error": f"Project '{project_name}' not found"}), 404
    # Return everything except the (potentially large) clips array
    summary = {k: v for k, v in project_data.items() if k != "clips"}
    summary["sanitized_name"] = sanitized
    summary["clip_count"] = len([c for c in project_data.get("clips", []) if not c.get("deleted")])
    return jsonify(summary), 200


# ---------------------------------------------------------------------------
# PATCH /api/project/<project_name>/output_settings
# ---------------------------------------------------------------------------

@app.route("/api/project/<project_name>/output_settings", methods=["PATCH"])
def set_output_settings(project_name):
    sanitized = sanitize_name(project_name)
    project_data = load_project(sanitized)
    if project_data is None:
        return jsonify({"error": f"Project '{project_name}' not found"}), 404

    body = request.get_json(silent=True) or {}
    transition = body.get("transition", "none")
    if transition not in ("none", "fade", "title"):
        return jsonify({"error": "transition must be 'none', 'fade', or 'title'"}), 400

    project_data["output_settings"] = {
        "transition":     transition,
        "fade_duration":  float(body.get("fade_duration", 0.5)),
        "title_duration": float(body.get("title_duration", 3.0)),
    }
    save_project(sanitized, project_data)
    return jsonify(project_data["output_settings"]), 200


# ---------------------------------------------------------------------------
# POST /api/project/<project_name>/publish
# ---------------------------------------------------------------------------

@app.route("/api/project/<project_name>/publish", methods=["POST"])
def publish(project_name):
    sanitized = sanitize_name(project_name)
    project_data = load_project(sanitized)
    if project_data is None:
        return jsonify({"error": f"Project '{project_name}' not found"}), 404

    if sanitized in ACTIVE_PUBLISHES:
        return jsonify({"error": "Publish is already running for this project"}), 409

    project_dir = utils.PROJECTS_DIR / sanitized
    project_data["status"] = "publishing"
    project_data["publish_progress"] = {
        "state": "running",
        "message": "Queued publish",
        "step": 0,
        "total_steps": None,
        "detail": "",
        "error": "",
        "started_at": _utc_now(),
        "updated_at": _utc_now(),
        "logs": [],
    }
    _append_publish_log(project_data, "Starting DVD authoring pipeline...")
    save_project(sanitized, project_data)
    ACTIVE_PUBLISHES[sanitized] = {"process": None, "cancel_requested": False}

    try:
        def progress_callback(step: int, total_steps: int, message: str, detail: str = "") -> None:
            _set_publish_progress(
                project_data,
                state="running",
                message=message,
                step=step,
                total_steps=total_steps,
                detail=detail,
            )
            save_project(sanitized, project_data)

        ok, payload = publish_project(
            project_data,
            project_dir,
            progress=progress_callback,
            run_cmd=lambda cmd, env=None: _run_publish_command(sanitized, cmd, env),
        )
        tracker = ACTIVE_PUBLISHES.get(sanitized, {})
        if tracker.get("cancel_requested"):
            project_data["status"] = "clips_ready"
            _set_publish_progress(
                project_data,
                state="cancelled",
                message="Publish cancelled",
                step=project_data.get("publish_progress", {}).get("step"),
                total_steps=project_data.get("publish_progress", {}).get("total_steps"),
                detail="Publish was stopped before completion.",
            )
            save_project(sanitized, project_data)
            return jsonify({"error": "Publish cancelled", "step": "cancelled", "stderr": payload.get("stderr", "")}), 409
        if not ok:
            project_data["status"] = "clips_ready"  # roll back status on failure
            _set_publish_progress(
                project_data,
                state="failed",
                message=f"Publish failed [{payload.get('step', 'unknown')}]",
                step=project_data.get("publish_progress", {}).get("step"),
                total_steps=project_data.get("publish_progress", {}).get("total_steps"),
                detail=payload.get("error", ""),
                error=payload.get("stderr", ""),
            )
            save_project(sanitized, project_data)
            return jsonify(payload), 500

        project_data["status"] = "done"
        project_data["iso_path"] = payload["iso_path"]
        _set_publish_progress(
            project_data,
            state="done",
            message="Publish complete",
            step=project_data.get("publish_progress", {}).get("total_steps"),
            total_steps=project_data.get("publish_progress", {}).get("total_steps"),
            detail=payload["iso_path"],
        )
        save_project(sanitized, project_data)

        return jsonify({"status": "done", "iso_path": payload["iso_path"]}), 200
    finally:
        ACTIVE_PUBLISHES.pop(sanitized, None)


@app.route("/api/project/<project_name>/publish/cancel", methods=["POST"])
def cancel_publish(project_name):
    sanitized = sanitize_name(project_name)
    project_data = load_project(sanitized)
    if project_data is None:
        return jsonify({"error": f"Project '{project_name}' not found"}), 404

    tracker = ACTIVE_PUBLISHES.get(sanitized)
    if not tracker:
        project_data = _coerce_publish_liveness(sanitized, project_data)
        return jsonify({
            "status": project_data.get("status"),
            "publish_progress": project_data.get("publish_progress"),
            "cancelled": False,
            "message": "No active publish process was found.",
        }), 200

    terminated = _terminate_publish_process(sanitized)
    _set_publish_progress(
        project_data,
        state="cancelling",
        step=project_data.get("publish_progress", {}).get("step"),
        total_steps=project_data.get("publish_progress", {}).get("total_steps"),
        message="Stopping publish",
        detail="Waiting for the current encoder/authoring step to exit.",
    )
    save_project(sanitized, project_data)
    return jsonify({
        "status": project_data.get("status"),
        "publish_progress": project_data.get("publish_progress"),
        "cancelled": terminated or tracker.get("cancel_requested"),
    }), 200


@app.route("/api/project/<project_name>/publish_status", methods=["GET"])
def get_publish_status(project_name):
    sanitized = sanitize_name(project_name)
    project_data = load_project(sanitized)
    if project_data is None:
        return jsonify({"error": f"Project '{project_name}' not found"}), 404

    project_data = _coerce_publish_liveness(sanitized, project_data)
    progress = project_data.get("publish_progress")
    if progress:
        return jsonify({
            "status": project_data.get("status"),
            "iso_path": project_data.get("iso_path"),
            "is_running": sanitized in ACTIVE_PUBLISHES,
            **progress,
        }), 200

    if project_data.get("status") == "publishing":
        return jsonify({
            "status": "publishing",
            "state": "stalled",
            "message": "Publish was marked as running, but no live progress was saved.",
            "step": None,
            "total_steps": None,
            "detail": "This likely came from an older interrupted publish attempt.",
            "error": "",
            "started_at": None,
            "updated_at": None,
            "logs": [
                "Publish was marked as running, but no live progress was saved.",
                "This likely came from an older interrupted publish attempt.",
            ],
            "is_running": False,
        }), 200

    return jsonify({
        "status": project_data.get("status"),
        "state": "idle",
        "message": "",
        "step": None,
        "total_steps": None,
        "detail": "",
        "error": "",
        "started_at": None,
        "updated_at": None,
        "logs": [],
        "iso_path": project_data.get("iso_path"),
        "is_running": False,
    }), 200


@app.route("/api/project/<project_name>/publish_log/clear", methods=["POST"])
def clear_publish_log(project_name):
    sanitized = sanitize_name(project_name)
    project_data = load_project(sanitized)
    if project_data is None:
        return jsonify({"error": f"Project '{project_name}' not found"}), 404

    project_data = _coerce_publish_liveness(sanitized, project_data)
    progress = project_data.get("publish_progress") or {}
    state = progress.get("state")
    if sanitized in ACTIVE_PUBLISHES or state in {"running", "cancelling"}:
        return jsonify({"error": "Cannot clear the publish log while a publish is running"}), 409

    if "publish_progress" in project_data:
        project_data.pop("publish_progress", None)
        save_project(sanitized, project_data)

    return jsonify({
        "status": project_data.get("status"),
        "state": "idle",
        "message": "",
        "step": None,
        "total_steps": None,
        "detail": "",
        "error": "",
        "started_at": None,
        "updated_at": None,
        "logs": [],
        "iso_path": project_data.get("iso_path"),
        "is_running": False,
    }), 200


# ---------------------------------------------------------------------------
# GET /api/projects
# ---------------------------------------------------------------------------

@app.route("/api/projects", methods=["GET"])
def get_projects():
    projects = list_projects()
    projects.sort(key=lambda p: p.get("created_at", ""), reverse=True)
    for p in projects:
        sanitized = sanitize_name(p["project_name"])
        p = _coerce_publish_liveness(sanitized, p)
        p["sanitized_name"] = sanitized
        p["clip_count"] = len([c for c in p.get("clips", []) if not c.get("deleted")])
    return jsonify(projects), 200


# ---------------------------------------------------------------------------

if __name__ == "__main__":
    utils.PROJECTS_DIR.mkdir(exist_ok=True)
    app.run(debug=True, port=5000, threaded=True)
