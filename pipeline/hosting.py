"""Public hosting for the rendered videos and images that Facebook, Instagram, TikTok and LinkedIn download.

On Modal (modal_app.py) files are copied into the media folder of the persistent volume (MEDIA_DIR) and served by
the app's `media` web endpoint (MEDIA_BASE_URL). The volume is committed after each copy, so the endpoint can
serve the file before the platform fetches it. Hosted files are removed after 14 days.
"""
import logging
import os
import shutil
import time
from pathlib import Path

log = logging.getLogger("hosting")


def enabled():
    return bool(os.environ.get("MEDIA_DIR") and os.environ.get("MEDIA_BASE_URL"))


def media_dir():
    d = Path(os.environ["MEDIA_DIR"])
    d.mkdir(parents=True, exist_ok=True)
    return d


def commit():
    """Makes new files visible to the web endpoint (Modal volumes are committed explicitly)."""
    name = os.environ.get("MODAL_VOLUME")
    if not name:
        return
    try:
        import modal
        modal.Volume.from_name(name).commit()
    except Exception as e:  # inside a Modal function the volume also commits when the call ends
        log.warning("volume commit failed: %s", e)


def url_for(name):
    return f"{os.environ['MEDIA_BASE_URL'].rstrip('/')}/{name}"


def host(path):
    """Public URL of `path` (copied into the media folder), or of an earlier copy when the file is gone."""
    name = os.path.basename(path)
    dest = media_dir() / name
    if not dest.exists():
        if not os.path.exists(path):
            return None
        shutil.copyfile(path, dest)
        commit()
    return url_for(name)


def local(name):
    """The hosted copy of a file by name, or None."""
    p = media_dir() / name
    return str(p) if p.exists() else None


def prune(days=14):
    cutoff, n = time.time() - days * 86400, 0
    for p in media_dir().iterdir():
        if p.is_file() and p.stat().st_mtime < cutoff:
            p.unlink()
            n += 1
    if n:
        commit()
    return n
