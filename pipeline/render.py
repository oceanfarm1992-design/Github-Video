"""RENDER: Pillow frames + FFmpeg. 1080x1920, H.264/AAC. Assets cached by content hash.

Visuals: the project's official preview image (GitHub social-preview card, or the page's og:image).
Voice: one TTS clip per scene so each slide lasts exactly as long as its narration.
"""
import asyncio
import io
import json
import logging
import os
import re
import shutil
import subprocess
import urllib.parse
from pathlib import Path

from PIL import Image

from . import browser, config, db, fx, ghdata, motion, music, sfx, storyboard, visuals
from .theme import for_source, kind as series_kind
from .http import request

log = logging.getLogger("render")
W, H = 1080, 1920
WPS = 2.6  # spoken words/sec, only used when TTS is unavailable
PAD = 0.4  # seconds of breathing room after each narrated scene
MAX_SECONDS = 58.0  # Facebook Reels limit is 60 s
MAX_SECONDS_TOOLS = 88.0  # tools lists: YouTube Shorts + Instagram Reels (90 s); Facebook is skipped > 60 s


DISCLAIMER = os.environ.get("DISCLAIMER_TEXT", "For educational purposes only")


MUSIC_VOLUME = os.environ.get("MUSIC_VOLUME", "0.22")  # music level before ducking (1.0 = full)


LOUDNESS = "I=-14:TP=-1.5:LRA=11"  # the level Reels, Shorts and TikTok play at
# final encode: platforms re-compress every upload, so start from a clean master (one Short a day: time is cheap)
VIDEO_ENC = ["-c:v", "libx264", "-preset", "slow", "-crf", "18", "-profile:v", "high",
             "-c:a", "aac", "-b:a", "192k"]
MID_AUDIO = ["-c:a", "aac", "-b:a", "256k"]  # intermediate mixes: high enough that re-encoding loses nothing audible


def loudnorm(audio):
    """Two-pass loudness normalisation: measure the mix, then return a linear loudnorm filter that lands
    on -14 LUFS (one pass undershoots on short clips). Falls back to the one-pass filter."""
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(audio), "-af",
                            f"loudnorm={LOUDNESS}:print_format=json", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=120)
        m = json.loads(r.stderr[r.stderr.rindex("{"):r.stderr.rindex("}") + 1])
        return (f"loudnorm={LOUDNESS}:linear=true:measured_I={m['input_i']}:measured_TP={m['input_tp']}:"
                f"measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}:offset={m['target_offset']}")
    except Exception as e:
        log.warning("loudness measurement failed (%s); using one-pass normalisation", e)
        return f"loudnorm={LOUDNESS}"


def mix_sfx(audio, track, total, dest):
    """Lays the sound-effects track over the voice + music (SFX_VOLUME, default 0.6)."""
    try:
        vol = min(2.0, max(0.0, float(os.environ.get("SFX_VOLUME", "0.6"))))
    except ValueError:
        vol = 0.6
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(audio), "-i", str(track), "-filter_complex",
           f"[1:a]aresample=44100,volume={vol}[s];[0:a]aresample=44100[v];"
           "[v][s]amix=inputs=2:duration=first:normalize=0[out]", "-map", "[out]",
           "-t", f"{total:.3f}", *MID_AUDIO, str(dest)]
    subprocess.run(cmd, check=True, timeout=120)
    return dest


def music_automation(cues):
    """Music that follows the edit: it swells into the call to action, drops out for the beat before the
    circle-wipe impact, comes back on the hit, and carries the end card (no voice there)."""
    at = dict((k, t) for t, k in cues if k in ("cta", "end"))
    expr = "1"
    if "end" in at:
        expr = f"if(gte(t,{at['end']:.3f}),1.3,{expr})"
    if "cta" in at and at["cta"] > 3:
        a, b, c = at["cta"] - 2.5, at["cta"] - 0.35, at["cta"]
        expr = (f"if(between(t,{a:.3f},{b:.3f}),1+0.5*(t-{a:.3f})/{b - a:.3f},"
                f"if(between(t,{b:.3f},{c:.3f}),0.12,{expr}))")
    return f"volume='{expr}':eval=frame"


def mix_music(voice, track, total, dest, cues=()):
    """Voice + music: music fades in/out and is pushed down (sidechain) whenever the voice speaks."""
    fade_out = max(0.0, total - 1.5)
    mus = (f"aresample=44100,volume={MUSIC_VOLUME},{music_automation(cues)},afade=t=in:d=0.3,"
           f"afade=t=out:st={fade_out:.3f}:d=1.5")
    if voice:
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(voice), "-i", str(track), "-filter_complex",
               f"[1:a]{mus}[m];[0:a]aresample=44100,asplit=2[v][sc];"
               "[m][sc]sidechaincompress=threshold=0.02:ratio=6:attack=20:release=400[md];"
               "[v][md]amix=inputs=2:duration=first:normalize=0[aout]",
               "-map", "[aout]", "-t", f"{total:.3f}", *MID_AUDIO, str(dest)]
    else:
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(track), "-af", mus,
               "-t", f"{total:.3f}", *MID_AUDIO, str(dest)]
    subprocess.run(cmd, check=True, timeout=300)
    return dest


def promo_of(topic):
    """Raw data of a Privacy PDF Tools promo topic (tool + tour), else None."""
    try:
        if topic and str(topic["source"]).startswith("promo:"):
            raw = json.loads(topic["raw"] or "{}")
            return raw if raw.get("tour") and raw.get("tool") else None
    except (KeyError, IndexError, TypeError, ValueError):
        pass
    return None


def sections_of(topic):
    """Sections of a one-website video (heading, text, box), else None."""
    try:
        if topic and str(topic["source"]).startswith("sites:"):
            return json.loads(topic["raw"] or "{}").get("sections") or None
    except (KeyError, IndexError, TypeError, ValueError):
        pass
    return None


def tools_of(topic):
    """The verified tools list of an AI-tools topic, else None."""
    try:
        if topic and str(topic["source"]).startswith(("tools:", "sites:", "ranking:", "kids:", "everyday:")):
            return json.loads(topic["raw"] or "{}").get("tools") or None
    except (KeyError, IndexError, TypeError, ValueError):
        pass
    return None
VOICE = os.environ.get("TTS_VOICE", "en-US-AndrewMultilingualNeural")
try:  # narration speed multiplier (1.0 = natural pace)
    SPEED = min(1.4, max(0.8, float(os.environ.get("VOICE_SPEED", "1.1"))))
except ValueError:
    SPEED = 1.2
RATE = os.environ.get("TTS_RATE", f"{round((SPEED - 1) * 100):+d}%")


# ------------------------------------------------------------------ images
def image_url(topic):
    """Official, shareable preview image for the topic, or None."""
    if topic["source"] == "github" or "github.com/" in (topic["github_url"] or ""):
        m = re.search(r"github\.com/([^/]+/[^/?#]+)", topic["github_url"] or topic["url"])
        if m:
            return f"https://opengraph.githubassets.com/1/{m.group(1)}"
    try:
        _, _, body = request(topic["url"], headers={"Accept": "text/html"}, attempts=2)
    except RuntimeError:
        return None
    html = body[:300_000].decode("utf-8", "replace")
    for pat in (r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)',
                r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
                r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)'):
        m = re.search(pat, html, re.I)
        if m:
            return urllib.parse.urljoin(topic["url"], m.group(1).replace("&amp;", "&"))
    return None


def fetch_image(url, out_dir):
    """Download + validate with Pillow; cached by URL hash. Returns a Path or None."""
    if not url or not url.startswith("https://"):
        return None
    p = out_dir / f"img_{db.sha(url)[:24]}.png"
    if p.exists():
        return p
    try:
        _, _, body = request(url, attempts=2)
        if len(body) > 8_000_000:
            return None
        img = Image.open(io.BytesIO(body))
        img.load()
        if img.width < 400 or img.height < 200:
            return None
        img.convert("RGB").save(p)
        return p
    except Exception as e:
        log.info("image unavailable (%s): %s", url, e)
        return None


# ------------------------------------------------------------------- audio
async def _tts(text, out):
    import edge_tts
    await edge_tts.Communicate(text, VOICE, rate=RATE).save(out)


def _duration(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True, timeout=60, check=True)
    return float(r.stdout.strip())


def clone_enabled():
    """Own-voice cloning (StyleTTS2 via the styletts2-voice-clone package) when configured + installed."""
    local = os.environ.get("VOICE_REF_DIR") and os.path.isdir(os.environ["VOICE_REF_DIR"])
    if not (local or (os.environ.get("VOICE_REF_REPO") and os.environ.get("VOICE_REPO_PAT"))):
        return False
    try:
        import voiceclone  # noqa: F401
        return True
    except ImportError:
        return False


def clone_style():
    """Speaking style: a style block in the voice reference repo's profile.json (the
    'presentation' explainer delivery by default). Set VOICE_STYLE to another style name,
    or to 'default' for the plain delivery."""
    return os.environ.get("VOICE_STYLE", "").strip() or "presentation"


def style_key():
    return clone_style()


def voice_id():
    if not clone_enabled():
        return VOICE + RATE
    return f"clone-styletts2-{SPEED}" + (f"-{style_key()}" if style_key() else "")


def speech_text(t):
    """StyleTTS2 treats ALL-CAPS as emphasis/spelling; say the CTA keywords naturally."""
    for k, v in (("GITHUB", "GitHub"), ("TOOL", "tool"), ("CODE", "code"), ("DOCS", "docs"),
                 ("DEMO", "demo"), ("SOURCE", "source")):
        t = t.replace(k, v)
    return t


CLONE_CHARS = 220  # StyleTTS2 reads at most 512 sound units at a time: longer text is read in pieces


def clone_chunks(text, limit=CLONE_CHARS):
    """Sentence-sized pieces of at most `limit` characters (long sentences split at commas, then words)."""
    out = []
    for sent in re.split(r"(?<=[.!?])\s+", text.strip()):
        while len(sent) > limit:
            cut = max(sent.rfind(", ", 0, limit), sent.rfind("; ", 0, limit))
            cut = cut + 1 if cut > limit // 3 else (sent.rfind(" ", 0, limit) if sent.rfind(" ", 0, limit) > 0 else limit)
            out.append(sent[:cut].strip())
            sent = sent[cut:].strip()
        if not sent:
            continue
        if out and len(out[-1]) + 1 + len(sent) <= limit:
            out[-1] = out[-1] + " " + sent
        else:
            out.append(sent)
    return out or [text]


def narrate_clone(texts, out_dir):
    from voiceclone import synthesize
    style = style_key()
    clips = []

    def say(text, dest):
        # rvc="off": this job installs only the StyleTTS2 engine, not the RVC one
        return synthesize(text, str(dest), engine="styletts2", style=style, rvc="off",
                          voice_ref_repo=os.environ.get("VOICE_REF_REPO") or None,
                          voice_ref_cache=str(out_dir / ".voice_reference.mp3"))
    for t in texts:
        p = out_dir / f"{db.sha(f'clone{SPEED}{style}' + t)[:24]}.wav"
        if not p.exists():
            raw = out_dir / f"{db.sha(f'clone{style}' + t)[:24]}.raw.wav"
            if not raw.exists():
                pieces = clone_chunks(speech_text(t))
                if len(pieces) == 1:
                    used = say(pieces[0], raw)
                else:  # one clip per piece, joined into the paragraph's clip
                    parts = [out_dir / f"{raw.stem}.{i}.wav" for i in range(len(pieces))]
                    for piece, part in zip(pieces, parts):
                        used = say(piece, part)
                    lst = out_dir / f"{raw.stem}.txt"
                    lst.write_text("".join(f"file '{x.resolve().as_posix()}'\n" for x in parts), encoding="utf-8")
                    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
                                    "-c", "copy", str(raw)], check=True, timeout=120)
                log.info("voice engine: %s", used)
            # pitch-preserving speed-up (atempo)
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(raw), "-filter:a",
                            f"atempo={SPEED}", str(p)], check=True, timeout=120)
        clips.append((p, _duration(p)))
    return clips


def narrate(texts, out_dir):
    """One cached clip per scene. Own-voice clone first, then Edge neural TTS, else None (silent)."""
    if clone_enabled():
        try:
            return narrate_clone(texts, out_dir)
        except Exception as e:  # never mix two voices in one video: redo every scene with Edge
            log.warning("voice clone failed (%s); falling back to Edge TTS", e)
    clips = []
    try:
        for t in texts:
            p = out_dir / f"{db.sha(VOICE + RATE + t)[:24]}.mp3"
            if not p.exists():
                asyncio.run(_tts(t, str(p)))
            clips.append((p, _duration(p)))
        return clips
    except Exception as e:
        log.warning("TTS unavailable (%s); using silent audio", e)
        return None


def scenes_for(script):
    s = json.loads(script)
    return [s["hook"]] + s["beats"] + [s["outro"]]


def srt(scenes, path, offset=0.0):
    def ts(t):
        return f"{int(t // 3600):02}:{int(t % 3600 // 60):02}:{int(t % 60):02},{int(t % 1 * 1000):03}"
    t, out = offset, []
    for i, (text, dur) in enumerate(scenes, 1):
        out.append(f"{i}\n{ts(t)} --> {ts(t + dur)}\n{text}\n")
        t += dur
    Path(path).write_text("\n".join(out), encoding="utf-8")


def render(content, topic=None, conn=None):
    out = Path(config.OUT_DIR)
    for sub in ("video", "audio", "assets"):
        (out / sub).mkdir(parents=True, exist_ok=True)
    texts = scenes_for(content["script"])
    h = db.sha(content["script"] + content["title"] + voice_id())[:24]
    mp4 = out / "video" / f"{h}.mp4"
    if mp4.exists():
        return str(mp4)  # never regenerate an unchanged asset
    if topic and str(topic["source"]).startswith("recap:"):
        from . import recap
        return recap.render(content, topic, mp4)

    theme = for_source(topic["source"] if topic else "")
    kind = series_kind(topic["source"] if topic else "")
    scene_visuals = scene_logos = None
    gh = {}
    tools = tools_of(topic)
    # 10-tool lists may run to 88 s (YouTube/Instagram); website parts stay under Facebook's 60 s
    max_seconds = MAX_SECONDS_TOOLS if tools and kind in ("tools", "ranking", "kids", "everyday") else MAX_SECONDS
    scene_pages = scene_labels = scene_focus = None
    card = page = page_url = None
    sections = sections_of(topic)
    is_sites = bool(topic) and str(topic["source"]).startswith("sites:")
    promo_raw = promo_of(topic)
    if promo_raw:
        # owner's own tool page, guided tour: each beat spotlights its section of the page
        tool, beats = promo_raw["tool"], promo_raw["tour"]["beats"]
        shot = browser.capture(tool["url"], out / "assets", any_site=True, max_css_height=2600)
        if shot and len(texts) == len(beats) + 2:  # hook, beats, outro
            scene_pages = [(shot, tool["url"])] * len(texts)
            scene_focus = [None] + [b.get("box") for b in beats] + [None]
            scene_labels = [f"{promo_raw.get('brand', '')}  ·  {tool['name']}"] * len(texts)
            scene_logos = [ghdata.logo(tool["url"], out / "assets")] * len(texts)
    elif tools and sections and len(tools) == 1:
        # one website, guided tour: every scene on its page; the camera glides and zooms to each section
        site = tools[0]
        shot = browser.capture(site["url"], out / "assets", any_site=True, max_css_height=2600)
        if shot and len(texts) == len(sections) + 3:  # hook, description, one per section, outro
            scene_pages = [(shot, site["url"])] * len(texts)
            scene_focus = [None, None] + [s["box"] for s in sections] + [None]
            part = json.loads(topic["raw"] or "{}").get("part", 1)
            scene_labels = [f"Part {part}  ·  {site['name']}"] * len(texts)
            scene_logos = [ghdata.logo(site["url"], out / "assets")] * len(texts)
    elif tools:  # one scene per tool: its homepage live in a browser window, labelled "#i/N  Name"
        n = len(tools)
        scene_pages = [None] + [(browser.capture(t["url"], out / "assets", any_site=True, max_css_height=2600),
                                 t["url"]) for t in tools] + [None]
        scene_pages = [p if p and p[0] else None for p in scene_pages]
        scene_labels = [None] + [f"#{i}/{n}  {t['name']}" for i, t in enumerate(tools, 1)] + [None]
        if kind == "ranking":  # countdown: "#5 ... #1", each repo's owner avatar as its badge
            scene_labels = [None] + [f"#{t.get('rank', i)}  {t['name'].split('/')[-1]}"
                                     for i, t in enumerate(tools, 1)] + [None]
            avatars, podium = storyboard.ranking_media(tools, out / "assets")
            scene_logos = [None] + avatars + [None]
            scene_visuals = [None] * (n + 1) + [("podium", podium) if podium else None]
        else:
            scene_logos = storyboard.tool_logos(tools, out / "assets")
            scene_visuals = storyboard.tool_compares(tools, out / "assets")
        if len(scene_pages) != len(texts):  # script and tool list disagree: show text-only scenes
            scene_pages = scene_labels = scene_logos = scene_visuals = None
    else:
        card = fetch_image(image_url(topic), out / "assets") if topic else None
        if topic and os.environ.get("PAGE_SCROLL", "1") != "0":
            page_url = next((u for u in (topic["github_url"], topic["url"]) if browser.supported(u)), None)
        page = browser.capture(page_url, out / "assets") if page_url else None
        if kind == "github" and topic["github_url"]:
            gh = ghdata.for_video(topic["github_url"], out / "assets", conn)
            scene_visuals = storyboard.github_visuals(len(texts), gh) if gh else None
    clips = narrate(texts, out / "audio")
    cloud = os.environ.get("GITHUB_ACTIONS") or os.environ.get("PIPELINE_CLOUD")
    if not clips and cloud and os.environ.get("ALLOW_SILENT") != "1":
        # never publish a silent Short: fail this render so the topic retries on a later run
        raise RuntimeError("narration failed (voice engines unavailable); not rendering a silent video")
    if clips:
        scenes = [(t, dur + PAD) for t, (_, dur) in zip(texts, clips)]
    else:
        scenes = [(t, max(3.0, len(t.split()) / WPS + 0.6)) for t in texts]
    extras = visuals.INTRO + visuals.ENDCARD  # hook frame before, end card after the narration
    # stay under the platform limit: drop the last middle beat(s) instead of failing the whole video
    while sum(d for _, d in scenes) + extras > max_seconds and len(scenes) > 3:
        del scenes[-2]
        if clips:
            del clips[-2]
        for lst in (scene_pages, scene_labels, scene_focus, scene_visuals, scene_logos):
            if lst:
                del lst[-2]
    total = sum(d for _, d in scenes) + extras
    if total < 30:  # pad the last scene (silence) to the 30s floor
        scenes[-1] = (scenes[-1][0], scenes[-1][1] + 30 - total)
        total = 30.0
    if total > max_seconds:
        raise RuntimeError(f"script too long for a Short: {total:.0f}s")
    n_items = len(scenes) - 2 if kind in ("tools", "ranking", "kids", "everyday") else None
    intro = storyboard.intro(kind, topic, content["title"], n_items, gh)
    endcard = storyboard.endcard(kind, topic, n_items)

    srt(scenes, out / "video" / f"{h}.srt", offset=visuals.INTRO)
    try:  # the settled hook frame is the cover / thumbnail
        backdrop = fx.Backdrop(theme.bg_top, theme.bg_bot, accent=theme.accent)
        visuals.cover(intro, theme, backdrop.frame(0)).save(out / "video" / f"{h}.jpg", quality=90)
    except Exception as e:
        log.warning("cover image skipped: %s", e)

    # 1) narration track, each clip padded to its scene length so audio and slides stay in lockstep
    audio = None
    if clips:
        audio = out / "audio" / f"{h}.m4a"
        cmd = ["ffmpeg", "-y", "-loglevel", "error"]
        for p, _ in clips:
            cmd += ["-i", str(p)]
        # 15 ms fade in/out per clip: no clicks or pops where one sentence ends and the next starts
        parts = "".join(
            f"[{i}:a]aresample=44100,afade=t=in:d=0.015,afade=t=out:st={max(0.0, clips[i][1] - 0.02):.3f}:d=0.02,"
            f"apad=whole_dur={scenes[i][1]:.3f}[a{i}];" for i in range(len(clips)))
        fc = (parts + "".join(f"[a{i}]" for i in range(len(clips)))
              + f"concat=n={len(clips)}:v=0:a=1,adelay={int(visuals.INTRO * 1000)}:all=1,apad[aout]")
        cmd += ["-filter_complex", fc, "-map", "[aout]", "-t", f"{total:.3f}", *MID_AUDIO, str(audio)]
        subprocess.run(cmd, check=True, timeout=300)

    # 2) lay out the video: fills the cues (transitions, call to action, end card) for the sound design
    events = []
    from .channels import of_source, watermark
    gen = motion.frames(scenes, card, audio, watermark(of_source(topic["source"] if topic else "")) or None, page, page_url,
                        scene_pages=scene_pages, scene_labels=scene_labels, scene_focus=scene_focus,
                        disclaimer=DISCLAIMER if is_sites else None, events=events, theme=theme,
                        intro=intro, endcard=endcard, scene_visuals=scene_visuals, scene_logos=scene_logos)
    first = next(gen)

    # 3) synthetic background music in the series flavour, following the edit, ducked under the voice
    source = topic["source"] if topic else ""
    style = music.style_for(source)
    if style != "off":
        try:
            track = music.track(style, total, out / "audio", music.flavor_for(source))
            audio = mix_music(audio, track, total, out / "audio" / f"{h}.mix.m4a", events)
        except Exception as e:  # music is a nice-to-have; never lose the video over it
            log.warning("background music skipped: %s", e)
    if audio and events and os.environ.get("SFX", "1") != "0":
        try:
            track = sfx.track(events, total, out / "audio" / f"{h}.sfx.wav")
            audio = mix_sfx(audio, track, total, out / "audio" / f"{h}.sfxmix.m4a")
        except Exception as e:  # sound effects are a nice-to-have; never lose the video over them
            log.warning("sound effects skipped: %s", e)
    # no fade-in: frame 0 is the cover; fade out to black; audio normalised to -14 LUFS (Reels/Shorts/TikTok)
    fade = f"fade=t=out:st={total - 0.5:.3f}:d=0.5,format=yuv420p"
    afilter = f"{loudnorm(audio) + ',alimiter=limit=0.84:level=false' if audio else 'anull'},aresample=44100,afade=t=out:st={total - 0.5:.3f}:d=0.5"
    enc = ["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}",
           "-r", str(motion.FPS), "-i", "-"]
    enc += ["-i", str(audio)] if audio else ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"]
    enc += ["-t", f"{total:.3f}", "-vf", fade, "-af", afilter,
            *VIDEO_ENC, "-movflags", "+faststart", str(mp4)]
    proc = subprocess.Popen(enc, stdin=subprocess.PIPE)
    try:
        proc.stdin.write(first)
        for raw in gen:
            proc.stdin.write(raw)
        proc.stdin.close()
        if proc.wait(timeout=600) != 0:
            raise RuntimeError("ffmpeg encode failed")
    except BrokenPipeError:
        raise RuntimeError("ffmpeg closed the pipe early")
    finally:
        if proc.poll() is None:
            proc.kill()
    return str(mp4)


def run(conn):
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg not found")
    n = 0
    rows = conn.execute(
        """SELECT c.*, t.id AS tid FROM contents c JOIN topics t ON t.id=c.topic_id
        WHERE t.status='RENDERING' AND c.video_path IS NULL""").fetchall()
    for c in rows:
        try:
            topic = conn.execute("SELECT * FROM topics WHERE id=?", (c["tid"],)).fetchone()
            path = render(dict(c), topic, conn)
            conn.execute("UPDATE contents SET video_path=?, template='card-v2' WHERE id=?", (path, c["id"]))
            conn.execute("UPDATE topics SET renders=renders+1 WHERE id=?", (c["tid"],))
            db.set_status(conn, c["tid"], "QC")
            n += 1
        except Exception as e:
            log.warning("render %s failed: %s", c["title"], e)
            conn.execute("DELETE FROM contents WHERE id=?", (c["id"],))
            conn.execute("DELETE FROM cta_map WHERE video_id=?", (c["id"],))
            db.fail(conn, c["tid"], e, resume_status="QUEUED")
        conn.commit()
    return n
