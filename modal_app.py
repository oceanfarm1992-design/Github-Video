"""The whole pipeline on Modal (replaces GitHub Actions + cron-job.org + GitHub release hosting).

    modal deploy modal_app.py                  # deploy (schedules start running)
    modal run modal_app.py::stage --name zernio  # run one stage now (e.g. the read-only check)

Schedules (UTC), one timer every 5 min: engage every 2 h, collect and research every 4 h, produce at
05/08/11/14/17:05, analyze 06:30. Rendering runs on 2 CPUs / 4 GB; everything else on 0.5 CPU / 1 GB with a slim
image. A shared lock keeps one writer of the saved state at a time across both machines. Long videos run as their own call (`long_video`, 2.5 h limit), started by the produce run.

State: the SQLite database lives on the `ai-news-data` volume; each run copies it to local disk, works, and copies it
back (runs that write state never overlap: max_containers=1). Videos and images for the social platforms are served
by the `media` web endpoint from the same volume, and removed after 14 days.

Secrets: one Modal secret named `ai-news` with the API keys (see MODAL.md). The voice-clone package and the voice
reference recordings are copied from this computer into the private image; nothing comes from GitHub.
"""
import os
import shutil
from pathlib import Path

import modal

APP = "ai-news-pipeline"
HERE = Path(__file__).resolve().parent
VOICE_PKG = HERE.parent / "my AI Voice"
VOICE_REF = HERE.parent / "tamil-voice-clone" / "voice-reference-audio"

app = modal.App(APP)
volume = modal.Volume.from_name("ai-news-data", create_if_missing=True)
# keys in `ai-news`; each channel's YouTube login in its own secret, written by tools/youtube_auth.py
secrets = [modal.Secret.from_name("ai-news")] + [modal.Secret.from_name(f"ai-news-youtube-{c}")
                                                for c in ("main", "kids", "everyday")]

# non-secret settings (what the GitHub workflow set); a value in the `ai-news` secret overrides any of them
SETTINGS = {
    "PIPELINE_CLOUD": "modal", "MODAL_APP": APP, "MODAL_VOLUME": "ai-news-data",
    "DB_PATH": "/tmp/state/pipeline.db", "OUT_DIR": "/tmp/out", "MEDIA_DIR": "/data/media",
    "VOICE_REF_DIR": "/opt/voice-ref", "VOICE_SPEED": "1.1", "VOICE_STYLE": "presentation",
    "VOICE_STYLE_REF": "style_reference.wav", "VOICE_STYLE_BETA": "0.3", "VOICE_EXPRESSIVENESS": "1.0",
    "SCROLL_SPEED": "200", "MUSIC_STYLE": "hacker", "MUSIC_VOLUME": "0.22", "SFX": "1", "SFX_VOLUME": "0.6",
    "WATERMARK_TEXT": "@Ai & Open Source News", "SCRIPT_MODEL": "claude-sonnet-5-5",
    "DAILY_AI_BUDGET_USD": "1.00", "MAX_LLM_CALLS_PER_DAY": "100", "MAX_VIDEOS_PER_DAY": "1",
    "MAX_VIDEOS_PER_RUN": "1", "ENGAGE_PLATFORMS": "facebook,instagram", "STORIES": "1",
    "DAILY_GITHUB_VIDEOS": "1", "DAILY_NEWS_VIDEOS": "0", "DAILY_SITES_VIDEOS": "1", "SITES_PER_VIDEO": "1",
    "DAILY_TOOLS_VIDEOS": "1", "DAILY_PROMO_VIDEOS": "1", "TOOLS_PER_VIDEO": "10", "RANKING_WEEKDAY": "-1",
    "RECAP_WEEKDAY": "-1", "WEEKLY_SHORTS": "1:github,2:sites,3:tools,4:promo", "PDF_TOUR_WEEKDAY": "2",
    "YT_FIRST_COMMENT": "1", "LONG_EVERY_DAYS": "0", "LONG_START": "2026-11-01",
    "LONG_SCHEDULE": "0:github_top10,5:tools_top10", "LONG_WRITER": "auto", "CATALOG_GROWTH": "0",
    "CHANNELS_ENABLED": "kids,everyday", "CHANNELS_START": "2026-11-14", "CHANNEL_SHORT_EVERY_DAYS": "2",
    "CHANNEL_LONG_EVERY_DAYS": "5", "SISTER_TO_MAIN": "instagram,linkedin", "IMAGE_POSTS": "1",
    "CHANNEL_ACCOUNTS": '{"main": {"facebook": "6ac50586831349f6a83530ad", "instagram": "6ac505c6b057e994645f6cd6"}, '
                        '"kids": {"facebook": "6af6b080df7676c7b4de96e3"}, '
                        '"everyday": {"facebook": "6af6af64ca37bb05c6f15e28"}}',
    # voice and model downloads are kept on the volume, so they happen once, not on every run
    "HF_HOME": "/data/cache/huggingface", "TORCH_HOME": "/data/cache/torch", "NLTK_DATA": "/data/cache/nltk_data",
    "LLM_MODEL": "claude-haiku-4-5-20251001", "PRIORITY_SCORE": "90",
    "MIN_TOPIC_SCORE": "65", "GENERATE_SCORE": "75", "GENERATE_SCORE_NEWS": "65", "MAX_RENDERS_PER_TOPIC": "2",
}

image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("ffmpeg", "fonts-dejavu-core", "espeak-ng", "libsndfile1", "sqlite3", "git")
    .pip_install("torch==2.8.0", "torchaudio==2.8.0", index_url="https://download.pytorch.org/whl/cpu")
    .pip_install_from_requirements(str(HERE / "requirements.txt"))
    .pip_install("playwright", "fastapi[standard]")
    .run_commands("playwright install --with-deps chromium")
    .add_local_dir(str(VOICE_PKG), "/opt/voiceclone-src", copy=True,
                   ignore=[".git", "**/__pycache__", "tests", "*.wav", "*.mp3", "*.pth", "*.index"])
    .run_commands("pip install '/opt/voiceclone-src[styletts2]'")
    .env(SETTINGS)
    .add_local_dir(str(VOICE_REF), "/opt/voice-ref", ignore=[".git", ".github"])
    .add_local_python_source("pipeline")
)
# jobs that do not render (comment replies, collection, research, analytics): no voice model, no browser, no ffmpeg
light_image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install_from_requirements(str(HERE / "requirements.txt"))
    .env(SETTINGS)
    .add_local_python_source("pipeline")
)
web_image = modal.Image.debian_slim(python_version="3.12").pip_install("fastapi[standard]")
LIGHT = {"engage", "collect", "research", "analyze", "zernio"}

# one writer of the saved state at a time, across both machines
lock = modal.Dict.from_name("ai-news-lock", create_if_missing=True)
LOCK_STALE = 4200  # s: longer than any run's time limit, so only a crashed run's lock is ever taken over


def _acquire(max_wait):
    """Waits for the state lock (a run on the other machine may hold it). Returns a token, or None on timeout."""
    import time
    import uuid
    me, start = uuid.uuid4().hex, time.time()
    while True:
        if lock.put("state", {"owner": me, "t": time.time()}, skip_if_exists=True):
            return me
        cur = lock.get("state")
        if cur and time.time() - cur.get("t", 0) > LOCK_STALE:
            try:
                lock.pop("state")
            except KeyError:
                pass
            continue
        if time.time() - start > max_wait:
            return None
        time.sleep(15)


def _release(me):
    cur = lock.get("state")
    if cur and cur.get("owner") == me:
        try:
            lock.pop("state")
        except KeyError:
            pass


def _restore():
    """The state database from the volume to local disk (SQLite is not safe to write on a network volume)."""
    volume.reload()
    src, dst = Path("/data/pipeline.db"), Path(os.environ["DB_PATH"])
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.exists():
        shutil.copyfile(src, dst)
    os.environ["MEDIA_BASE_URL"] = media.get_web_url()


def _save():
    import sqlite3
    db = Path(os.environ["DB_PATH"])
    if db.exists():
        with sqlite3.connect(db) as c:
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        shutil.copyfile(db, "/data/pipeline.db.tmp")
        os.replace("/data/pipeline.db.tmp", "/data/pipeline.db")
    volume.commit()


def _settings():
    """The pipeline's own settings always win: the secret supplies keys only (a copied .env could otherwise
    change paths or the daily volume). Key names used in older setups are accepted too."""
    os.environ.update(SETTINGS)
    for alias, key in (("BUFFER_API", "BUFFER_API_KEY"), ("GEMINI_API", "GEMMINI_API"), ("GROQ_API_KEY", "GROQ_API")):
        if os.environ.get(alias) and not os.environ.get(key):
            os.environ[key] = os.environ[alias]


def _run(name, sources=None, save=True, max_wait=1800):
    _settings()
    if sources:
        os.environ["GENERATE_SOURCES"] = sources
    token = _acquire(max_wait) if save else None
    if save and not token:
        print(f"{name}: the state is busy with another run; skipped (the next schedule runs it)")
        return
    try:
        _restore()
        from pipeline.__main__ import main
        try:
            main([name])
        finally:
            if save:
                _save()
            else:
                volume.commit()  # hosted media only; the state copy is not written back
    finally:
        if token:
            _release(token)


@app.function(image=image, secrets=secrets, volumes={"/data": volume}, cpu=2.0, memory=4096, timeout=3600,
              max_containers=1)
def stage(name: str = "collect", sources: str = ""):
    """A stage that renders (produce, previews, tests) on the full machine; light jobs go to `light_stage`."""
    if name in LIGHT:
        light_stage.spawn(name, sources)
        return
    _run(name, sources or None)


@app.function(image=light_image, secrets=secrets, volumes={"/data": volume}, cpu=0.5, memory=1024, timeout=1800,
              max_containers=1)
def light_stage(name: str = "engage", sources: str = ""):
    """Comment replies, collection, research, analytics: small machine, no voice model or browser. Skips (does
    not wait long) when a render holds the state; the next schedule runs it."""
    _run(name, sources or None, max_wait=600)


@app.function(image=image, secrets=secrets, volumes={"/data": volume}, cpu=2.0, memory=4096, timeout=9000)
def long_video(fmt: str = ""):
    """A long video (8-15 min). Reads the state, never writes it back (records go to Supabase)."""
    _run("long", fmt or None, save=False)


@app.function(image=web_image, volumes={"/data": volume}, min_containers=0)
@modal.asgi_app()
def media():
    """Public file server for the platforms: GET /<file name> from the volume's media folder."""
    from fastapi import FastAPI, HTTPException
    from fastapi.responses import FileResponse
    web = FastAPI()

    @web.api_route("/{name}", methods=["GET", "HEAD"])  # Buffer checks a video with HEAD before fetching it
    def get(name: str):
        if "/" in name or name.startswith("."):
            raise HTTPException(404)
        p = Path("/data/media") / name
        if not p.exists():
            volume.reload()
        if not p.exists():
            raise HTTPException(404)
        kind = "video/mp4" if name.endswith(".mp4") else "image/jpeg" if name.endswith(".jpg") else None
        return FileResponse(p, media_type=kind)

    return web


# One timer for every schedule (the Starter plan allows 5 scheduled functions per workspace). Every 5 minutes (UTC)
# it starts the stages that are due: engage every 2 h at :30, collect every 4 h at :15, research every 4 h at :40,
# produce at 05/08/11/14/17:05, analyze at 06:30.
def due(hour, minute):
    out = []
    if hour % 2 == 0 and minute == 30:
        out.append("engage")
    if hour % 4 == 2 and minute == 15:
        out.append("collect")
    if hour % 4 == 0 and minute == 40:
        out.append("research")
    if hour in (5, 8, 11, 14, 17) and minute == 5:
        out.append("produce")
    if hour == 6 and minute == 30:
        out.append("analyze")
    return out


@app.function(image=web_image, schedule=modal.Cron("*/5 * * * *"))
def scheduler():
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc)
    for name in due(now.hour, now.minute - now.minute % 5):
        (light_stage if name in LIGHT else stage).spawn(name)


@app.local_entrypoint()
def upload_state(path: str = "data/pipeline.db"):
    """One-time: copy the local state database to the volume (`modal run modal_app.py --path data/pipeline.db`)."""
    with volume.batch_upload(force=True) as batch:
        batch.put_file(path, "/pipeline.db")
    print("state uploaded")
