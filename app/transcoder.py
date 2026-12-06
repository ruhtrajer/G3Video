import os
import re
import glob
import shutil
import unicodedata
import subprocess
import threading
import json
import logging

logger = logging.getLogger(__name__)

DOWNLOAD_FORMAT = "bestvideo[height<=480]+bestaudio/best[height<=480]"


def _node_runtime_args():
    """Renvoie les arguments yt-dlp pour utiliser node comme runtime JS si disponible.

    yt-dlp ne trouve pas toujours node seul (ex. node installé via nvm hors PATH du
    serveur). On localise node explicitement pour activer l'extraction YouTube complète
    et éviter l'avertissement de déprécation. Retourne [] si aucun runtime n'est trouvé.
    """
    candidates = []
    node_in_path = shutil.which("node")
    if node_in_path:
        candidates.append(node_in_path)
    nvm_dir = os.path.expanduser("~/.nvm/versions/node")
    if os.path.isdir(nvm_dir):
        for path in sorted(glob.glob(os.path.join(nvm_dir, "*", "bin", "node"))):
            candidates.append(path)
    for path in ("/usr/local/bin/node", "/usr/bin/node", "/opt/homebrew/bin/node"):
        if os.path.exists(path):
            candidates.append(path)

    for node in candidates:
        if os.path.exists(node):
            return ["--js-runtimes", f"node:{node}"]
    return []


def sanitize_filename(title: str) -> str:
    if not title:
        return ""
    normalized = unicodedata.normalize("NFD", title)
    ascii_only = normalized.encode("ascii", "ignore").decode("ascii")
    ascii_only = ascii_only.replace("-", "_").replace(" ", "_")
    ascii_only = re.sub(r"[^a-zA-Z0-9_]", "", ascii_only)
    ascii_only = re.sub(r"_+", "_", ascii_only)
    ascii_only = ascii_only.strip("_")
    ascii_only = ascii_only.lower()
    return ascii_only[:64]


VIDEO_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{11}$")

_VIDEO_ENCODER = None
_AUDIO_ENCODER = None
_ENCODER_LOCK = threading.Lock()


def _detect_encoders():
    global _VIDEO_ENCODER, _AUDIO_ENCODER
    with _ENCODER_LOCK:
        if _VIDEO_ENCODER is not None:
            return _VIDEO_ENCODER, _AUDIO_ENCODER

        try:
            r = subprocess.run(
                ["ffmpeg", "-encoders"],
                capture_output=True, text=True, timeout=10
            )
            encoders = r.stdout + r.stderr

            if "svq3" in encoders:
                _VIDEO_ENCODER = "svq3"
            else:
                logger.info("svq3 non disponible, utilisation de mpeg4")
                _VIDEO_ENCODER = "mpeg4"

            if "qdm2" in encoders:
                _AUDIO_ENCODER = "qdm2"
            else:
                logger.info("qdm2 non disponible, utilisation de adpcm_ima_qt")
                _AUDIO_ENCODER = "adpcm_ima_qt"
        except Exception as e:
            logger.warning("Détection d'encodeurs échouée, utilisation des valeurs par défaut: %s", e)
            _VIDEO_ENCODER = "mpeg4"
            _AUDIO_ENCODER = "adpcm_ima_qt"

        logger.info("Encodeurs détectés : vidéo=%s, audio=%s", _VIDEO_ENCODER, _AUDIO_ENCODER)
        return _VIDEO_ENCODER, _AUDIO_ENCODER


TARGET_COMPUTERS = ("imac-g3", "imac-g5", "powerbook-g4")

TARGET_PROFILES = {
    "imac-g3": {
        "video_bitrate": "300k",
        "audio_sample_rate": "22050",
        "audio_channels": 1,
        "description": "iMac G3 (macOS 8.6/9, QuickTime 5)",
    },
    "imac-g5": {
        "video_bitrate": "400k",
        "audio_sample_rate": "22050",
        "audio_channels": 1,
        "description": "iMac G5 (macOS X 10.5.8, QuickTime 7)",
    },
    "powerbook-g4": {
        "video_bitrate": "400k",
        "audio_sample_rate": "44100",
        "audio_channels": 1,
        "description": "Powerbook G4 (macOS X 10.5.8, QuickTime 7)",
    },
}

FORMAT_MODES = ("crop", "original")


def _build_vf_filter(format_mode: str) -> str:
    if format_mode == "crop":
        return "scale=320:240:force_original_aspect_ratio=increase,crop=320:240"
    elif format_mode == "original":
        return "scale=320:240:force_original_aspect_ratio=decrease,pad=320:240:(ow-iw)/2:(oh-ih)/2:color=black"
    else:
        raise ValueError(f"format_mode invalide : {format_mode!r}. Accepté : 'crop' ou 'original'.")


def sanitize_video_id(video_id: str) -> str:
    if not VIDEO_ID_PATTERN.match(video_id):
        raise ValueError("ID de vidéo invalide")
    return video_id


def _fetch_title(video_id):
    try:
        result = subprocess.run(
            ["yt-dlp", *_node_runtime_args(), "--dump-json", video_id],
            capture_output=True, text=True, timeout=15
        )
        if result.returncode != 0:
            logger.warning("yt-dlp metadata fetch failed for %s: %s", video_id, result.stderr.strip())
            return "Vidéo", ""
        data = json.loads(result.stdout)
        desc = data.get("description", "")[:200]
        return data.get("title", "Vidéo"), desc
    except Exception as e:
        logger.error("Metadata fetch error for %s: %s", video_id, e)
        return "Vidéo", ""


def _run_transcode(video_id, output_dir, tasks, lock, format_mode="crop", target_computer="imac-g3"):
    intermediary = None
    profile = TARGET_PROFILES.get(target_computer, TARGET_PROFILES["imac-g3"])
    try:
        with lock:
            tasks[video_id] = {"status": "downloading", "progress": 5, "title": "Vidéo", "description": "", "format_mode": format_mode, "target_computer": target_computer}

        title, description = _fetch_title(video_id)
        intermediary = os.path.join(output_dir, f"{video_id}.mp4")
        output_path = os.path.join(output_dir, f"{video_id}.mov")

        with lock:
            tasks[video_id] = {"status": "downloading", "progress": 10, "title": title, "description": description, "format_mode": format_mode, "target_computer": target_computer}

        d = subprocess.run(
            ["yt-dlp", *_node_runtime_args(), "-f", DOWNLOAD_FORMAT, "--merge-output-format", "mp4", "-o", intermediary, video_id],
            capture_output=True, text=True, timeout=300
        )
        if d.returncode != 0:
            raise RuntimeError(f"yt-dlp a échoué : {d.stderr.strip()}")

        with lock:
            tasks[video_id] = {"status": "transcoding", "progress": 40, "title": title, "description": description, "format_mode": format_mode, "target_computer": target_computer}

        video_enc, audio_enc = _detect_encoders()

        cmd = [
            "ffmpeg", "-y",
            "-i", intermediary,
            "-c:v", video_enc,
            "-b:v", profile["video_bitrate"],
            "-vf", _build_vf_filter(format_mode),
        ]
        if video_enc == "mpeg4":
            cmd += ["-vtag", "mp4v"]
        cmd += [
            "-c:a", audio_enc,
            "-b:a", "32k",
            "-ar", profile["audio_sample_rate"],
            "-ac", str(profile["audio_channels"]),
            "-movflags", "+faststart",
            output_path,
        ]
        f = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if f.returncode != 0:
            raise RuntimeError(f"ffmpeg a échoué : {f.stderr.strip()}")

        if os.path.exists(intermediary):
            os.remove(intermediary)

        with lock:
            tasks[video_id] = {
                "status": "ready", "progress": 100,
                "title": title, "description": description,
                "format_mode": format_mode,
                "target_computer": target_computer,
            }

    except subprocess.TimeoutExpired:
        logger.error("Timeout during transcode for %s", video_id)
        with lock:
            tasks[video_id] = {"status": "error", "error": "Le téléchargement ou transcodage a pris trop de temps."}
        if intermediary and os.path.exists(intermediary):
            os.remove(intermediary)
    except Exception as e:
        logger.error("Transcode error for %s: %s", video_id, e)
        with lock:
            tasks[video_id] = {"status": "error", "error": str(e)}


def start_transcode(video_id, output_dir, tasks, lock, format_mode="crop", target_computer="imac-g3"):
    if target_computer not in TARGET_COMPUTERS:
        target_computer = "imac-g3"
    with lock:
        if video_id in tasks and tasks[video_id].get("status") not in ("error",):
            return
        tasks[video_id] = {"status": "queued", "progress": 0, "format_mode": format_mode, "target_computer": target_computer}
    thread = threading.Thread(target=_run_transcode, args=(video_id, output_dir, tasks, lock, format_mode, target_computer), daemon=True)
    thread.start()
