import os
import time
import subprocess
import tempfile
import threading
import logging
import urllib.request
from flask import Flask, render_template, request, send_from_directory, jsonify, abort
from app.youtube import search_youtube, list_channel_videos, get_channel_avatar_url, CHANNEL_ID_PATTERN
from app.transcoder import start_transcode, sanitize_video_id, sanitize_filename, FORMAT_MODES, TARGET_COMPUTERS, TARGET_PROFILES

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)
app.config["VIDEO_DIR"] = os.path.join(tempfile.gettempdir(), "g3video")
os.makedirs(app.config["VIDEO_DIR"], exist_ok=True)

THUMB_DIR = os.path.join(app.config["VIDEO_DIR"], "thumbs")
os.makedirs(THUMB_DIR, exist_ok=True)

THUMBNAIL_URL = "https://i.ytimg.com/vi/{video_id}/default.jpg"
THUMBNAIL_TIMEOUT = 10

tasks = {}
tasks_lock = threading.Lock()

DEFAULT_TARGET_COMPUTER = "imac-g3"


def _target_computer():
    target = request.args.get("computer", DEFAULT_TARGET_COMPUTER)
    return target if target in TARGET_COMPUTERS else DEFAULT_TARGET_COMPUTER


@app.context_processor
def inject_target_computer():
    return {
        "target_computer": _target_computer(),
        "target_computers": TARGET_COMPUTERS,
        "target_profiles": TARGET_PROFILES,
        "default_target_computer": DEFAULT_TARGET_COMPUTER,
    }

CLEANUP_INTERVAL = 300
FILE_TTL = 3600


def _cleanup_old_files():
    while True:
        time.sleep(CLEANUP_INTERVAL)
        now = time.time()
        for fname in os.listdir(app.config["VIDEO_DIR"]):
            fpath = os.path.join(app.config["VIDEO_DIR"], fname)
            if os.path.isfile(fpath) and now - os.path.getmtime(fpath) > FILE_TTL:
                os.remove(fpath)
                logger.info("Nettoyage : supprimé %s", fname)


cleanup_thread = threading.Thread(target=_cleanup_old_files, daemon=True)
cleanup_thread.start()


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/search")
def search():
    query = request.args.get("q", "")
    if not query:
        return render_template("search.html", query="", results=[])
    try:
        results = search_youtube(query)
    except subprocess.TimeoutExpired:
        return render_template("search.html", query=query, results=[],
                              error="La recherche a pris trop de temps. Réessayez.")
    except RuntimeError as e:
        return render_template("search.html", query=query, results=[], error=str(e))
    except FileNotFoundError:
        return render_template("search.html", query=query, results=[],
                              error="yt-dlp introuvable. Vérifiez l'installation.")
    except Exception as e:
        return render_template("search.html", query=query, results=[],
                              error=f"Erreur inattendue : {e}")
    return render_template("search.html", query=query, results=results)


@app.route("/channel")
def channel():
    channel_id = request.args.get("id", "")
    if not channel_id or not channel_id.strip():
        return render_template("channel.html", channel_id="", channel_name="", results=[],
                               error="Aucun identifiant de chaîne fourni.")
    if not CHANNEL_ID_PATTERN.match(channel_id):
        return render_template("channel.html", channel_id=channel_id, channel_name="",
                               results=[], error=f"Identifiant de chaîne invalide : {channel_id}")
    try:
        channel_name, results = list_channel_videos(channel_id)
    except ValueError as e:
        return render_template("channel.html", channel_id=channel_id, channel_name="",
                               results=[], error=str(e))
    except subprocess.TimeoutExpired:
        return render_template("channel.html", channel_id=channel_id, channel_name="",
                               results=[], error="La requête a pris trop de temps. Réessayez.")
    except RuntimeError as e:
        return render_template("channel.html", channel_id=channel_id, channel_name="",
                               results=[], error=str(e))
    except Exception as e:
        return render_template("channel.html", channel_id=channel_id, channel_name="",
                               results=[], error=f"Erreur inattendue : {e}")
    return render_template("channel.html", channel_id=channel_id,
                           channel_name=channel_name, results=results)


@app.route("/watch")
def watch():
    video_id = request.args.get("id", "")
    try:
        sanitize_video_id(video_id)
    except ValueError as e:
        return render_template("watch.html", video_id=video_id, status="error", error=str(e))

    raw_format = request.args.get("format", "crop")
    if raw_format not in FORMAT_MODES:
        raw_format = "crop"

    target_computer = _target_computer()

    back = request.args.get("back", "")
    if not (back.startswith("/search?q=") or back.startswith("/channel?id=")):
        back = ""

    start_transcode(video_id, app.config["VIDEO_DIR"], tasks, tasks_lock, format_mode=raw_format, target_computer=target_computer)

    with tasks_lock:
        task = tasks.get(video_id, {})

    return render_template("watch.html",
                           video_id=video_id,
                           title=task.get("title", "Vidéo"),
                           description=task.get("description", ""),
                           status=task.get("status", ""),
                           progress=task.get("progress", 0),
                           error=task.get("error", ""),
                           format_mode=task.get("format_mode", raw_format),
                           target_computer=task.get("target_computer", target_computer),
                           back=back,)


@app.route("/status/<video_id>")
def status(video_id):
    with tasks_lock:
        task = tasks.get(video_id, {"status": "unknown"})
    return jsonify(task)


@app.route("/thumb/<video_id>")
def serve_thumbnail(video_id):
    try:
        sanitize_video_id(video_id)
    except ValueError:
        abort(404)

    fpath = os.path.join(THUMB_DIR, f"{video_id}.jpg")
    if not os.path.exists(fpath):
        try:
            req = urllib.request.Request(
                THUMBNAIL_URL.format(video_id=video_id),
                headers={"User-Agent": "G3Video/1.0 (+https://github.com/ruhtrajer/G3Video)"},
            )
            with urllib.request.urlopen(req, timeout=THUMBNAIL_TIMEOUT) as resp, open(fpath, "wb") as f:
                f.write(resp.read())
        except Exception as e:
            logger.warning("Impossible de récupérer la miniature de %s : %s", video_id, e)
            if os.path.exists(fpath):
                os.remove(fpath)
            abort(404)
    return send_from_directory(THUMB_DIR, f"{video_id}.jpg", mimetype="image/jpeg")


@app.route("/chanimg/<channel_id>")
def serve_channel_image(channel_id):
    if not CHANNEL_ID_PATTERN.match(channel_id):
        abort(404)

    fname = f"chanimg_{channel_id}.jpg"
    fpath = os.path.join(THUMB_DIR, fname)
    if not os.path.exists(fpath):
        try:
            avatar_url = get_channel_avatar_url(channel_id)
            if not avatar_url:
                abort(404)
            req = urllib.request.Request(
                avatar_url,
                headers={"User-Agent": "G3Video/1.0 (+https://github.com/ruhtrajer/G3Video)"},
            )
            with urllib.request.urlopen(req, timeout=THUMBNAIL_TIMEOUT) as resp, open(fpath, "wb") as f:
                f.write(resp.read())
        except Exception as e:
            logger.warning("Impossible de récupérer le logo de la chaîne %s : %s", channel_id, e)
            if os.path.exists(fpath):
                os.remove(fpath)
            abort(404)
    if not os.path.exists(fpath):
        abort(404)
    return send_from_directory(THUMB_DIR, fname, mimetype="image/jpeg")


@app.route("/videos/<video_id>.mov")
def serve_video(video_id):
    with tasks_lock:
        task = tasks.get(video_id, {})
        title = task.get("title")

    if title and title.strip():
        download_name = sanitize_filename(title) + ".mov"
    else:
        download_name = f"{video_id}.mov"

    return send_from_directory(
        app.config["VIDEO_DIR"], f"{video_id}.mov",
        mimetype="video/quicktime",
        as_attachment=True,
        download_name=download_name
    )


@app.route("/videos/<video_id>.qtl")
def serve_qtl(video_id):
    return send_from_directory(
        app.config["VIDEO_DIR"], f"{video_id}.mov",
        mimetype="video/quicktime"
    )


if __name__ == "__main__":
    debug = os.getenv("FLASK_DEBUG", "").lower() in ("1", "true")
    app.run(host="0.0.0.0", port=5000, debug=debug)
