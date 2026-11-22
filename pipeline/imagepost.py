"""Daily image post: "Tool of the day" for each channel (main, AI for Kids, AI for Normal People).

The tool comes from the channel's own catalog (never shown in a video of that series, never shown as an image
before). The background art is made by FLUX Schnell on Replicate (about $0.003 an image); every word on the
card is drawn by the pipeline from the tool's own homepage description, never by the image model.

Each channel's image goes to its Facebook Page (post + Story) and to the main Instagram (post + Story) and the
main LinkedIn. One image per produce run, so the three spread over the day.
"""
import io
import json
import logging
import os
import re
import time
from pathlib import Path

from . import catalog, channels, config, db, zernio
from .http import request

log = logging.getLogger("imagepost")
W, H = 1080, 1350           # 4:5, the tallest feed size Facebook, Instagram and LinkedIn all show uncropped
REPLICATE = "https://api.replicate.com/v1/models/black-forest-labs/flux-schnell/predictions"
SERIES = {"main": "tools", "kids": "kids", "everyday": "everyday"}
STYLE = {
    "main": "sleek futuristic digital art, glowing neon circuits, deep purple and blue",
    "kids": "bright friendly cartoon illustration for children's learning, soft shapes, sunny colours",
    "everyday": "warm modern flat illustration of everyday life, calm teal and orange",
}
KEYWORD = "TOOL"


def _ensure(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS image_posts (channel TEXT, url TEXT, day TEXT, PRIMARY KEY (channel, url))")


def enabled():
    return bool(os.environ.get("REPLICATE_API_KEY")) and os.environ.get("IMAGE_POSTS", "1") != "0"


# ------------------------------------------------------------------ pick
def pick(conn, channel):
    """(category phrase, name, url, description) of a tool this channel never showed, or None."""
    from .tools import describe
    from .http import url_ok
    series = SERIES[channel]
    shown = catalog.used_urls(conn, series) | {catalog.norm(r["url"]) for r in conn.execute(
        "SELECT url FROM image_posts WHERE channel=?", (channel,))}
    cats = catalog.merged(conn, series)
    order = sorted(cats, key=lambda k: -len(catalog.unused(cats[k][2], shown)))  # the best-stocked topic first
    for cat in order[:4]:
        phrase, _, entries = cats[cat]
        candidates = [(n, u) for n, u in catalog.unused(entries, shown) if "huggingface.co/spaces" not in u]
        for name, url in candidates[-6:]:  # established tools only (demos stay in videos); the first ones stay for videos
            try:
                desc = url_ok(url) and describe(name, url)
            except Exception:
                desc = None
            if desc:
                return phrase, name, url, desc
    return None


# ------------------------------------------------------------------ art + card
def background(channel, phrase, dest):
    """FLUX Schnell art for the topic (no words: the model cannot write reliably)."""
    prompt = (f"{STYLE[channel]}, abstract scene about {phrase}, high detail, centered composition, "
              "no text, no letters, no words, no logos, no people's faces")
    body = {"input": {"prompt": prompt, "aspect_ratio": "4:5", "output_format": "jpg", "num_outputs": 1,
                      "go_fast": True, "output_quality": 90}}
    _, _, resp = request(REPLICATE, method="POST", data=json.dumps(body).encode(), timeout=120, attempts=2,
                         headers={"Authorization": f"Bearer {os.environ['REPLICATE_API_KEY']}",
                                  "Content-Type": "application/json", "Prefer": "wait"})
    out = json.loads(resp).get("output")
    url = out[0] if isinstance(out, list) and out else out
    if not url:
        raise RuntimeError(f"replicate: no image ({json.loads(resp).get('status')})")
    _, _, img = request(url, attempts=2, timeout=60)
    Path(dest).write_bytes(img)
    return dest


def wrap(text, fnt, width):
    lines, line = [], ""
    for w in text.split():
        trial = f"{line} {w}".strip()
        if fnt.getlength(trial) <= width:
            line = trial
        else:
            lines.append(line)
            line = w
    return lines + ([line] if line else [])


def card(channel, name, desc, art, dest):
    """The post image: art, dark fade, series tag, 'TOOL OF THE DAY', name, the site's own words, CTA."""
    from PIL import Image, ImageDraw
    from .theme import THEMES
    from .visuals import font, pill
    theme = THEMES["tools" if channel == "main" else channel]
    img = Image.open(art).convert("RGB").resize((W, H))
    fade = Image.new("L", (1, H))
    for y in range(H):
        fade.putpixel((0, y), int(235 * max(0.0, (y - H * 0.30) / (H * 0.70)) ** 0.8))
    img.paste(Image.new("RGB", (W, H), theme.bg_top), (0, 0), fade.resize((W, H)))
    d = ImageDraw.Draw(img)
    tag = pill(theme.tag, font(34), theme.accent + (255,), (10, 10, 14), spacing=3)
    img.paste(tag, (64, 64), tag)
    d.text((64, H * 0.50), "TOOL OF THE DAY", font=font(44), fill=theme.now)
    y = H * 0.50 + 70
    size = 104
    while size > 56 and (max(font(size).getlength(w) for w in name.split()) > W - 128
                         or len(wrap(name, font(size), W - 128)) > 2):
        size -= 6  # long names shrink to fit (never off the card)
    for line in wrap(name, font(size), W - 128)[:2]:
        d.text((64, y), line, font=font(size), fill=(255, 255, 255))
        y += int(size * 1.14)
    y += 20
    for line in wrap(desc, font(46), W - 128)[:5]:
        d.text((64, y), line, font=font(46), fill=(225, 230, 240))
        y += 60
    d.rounded_rectangle([64, H - 150, W - 64, H - 64], 43, fill=theme.accent)
    cta = f"Comment {KEYWORD} for the link"
    d.text(((W - font(44).getlength(cta)) / 2, H - 132), cta, font=font(44), fill=(10, 10, 14))
    d.text((W - 64 - font(30).getlength(channels.watermark(channel)), 80), channels.watermark(channel),
           font=font(30), fill=(235, 235, 245))
    img.save(dest, "JPEG", quality=90)
    return dest


# ------------------------------------------------------------------ post
def caption(channel, phrase, name, desc):
    tags = {"main": "#AITools #AI #TechTips", "kids": "#AIForKids #EdTech #Parenting",
            "everyday": "#AIMadeSimple #AITools #LifeHacks"}[channel]
    return (f"Tool of the day: {name}\n\n{desc}\n\nGreat for {phrase}. Would you try it?\n\n"
            f"Comment {KEYWORD} and I'll DM you the link 📩\n\n{tags}")


def _post(platform, channel, text, image_url, link, story=False):
    """One Zernio image post (or Story) on the channel's account for that platform. Returns the post id."""
    acct = zernio.account(platform, channel)
    if not acct:
        return None
    data = {"contentType": "story"} if story else ({"firstComment": f"Link: {link}"} if platform == "facebook" else {})
    body = {"mediaItems": [{"type": "image", "url": image_url}],
            "platforms": [{"platform": platform, "accountId": acct["_id"], "platformSpecificData": data}],
            "publishNow": True, **({} if story else {"content": text[:2000]})}
    post = zernio._call("/posts", body, timeout=180, api=acct.get("_api", zernio.MAIN_KEY)).get("post", {})
    pid = post.get("_id")
    if pid and not story and platform == "instagram":  # comment TOOL -> DM with the link
        try:
            zernio.create_automation(platform, acct, None, pid, {"title": text.split("\n")[0][:60],
                                                                  "_cta": {"keyword": KEYWORD,
                                                                           "response": f"Here's the link: {link}"}})
        except Exception as e:
            log.warning("instagram automation failed: %s", e)
    return pid


def linkedin(text, image_url, link):
    from . import buffer
    if not (buffer.enabled() and buffer.available("linkedin")):
        return None
    base = {"channelId": buffer.channel("linkedin")["id"], "text": text.replace(
        f"Comment {KEYWORD} and I'll DM you the link 📩", f"Link: {link}"), "schedulingType": "automatic",
        "assets": [{"image": {"url": image_url}}], "metadata": {}}
    res = buffer._create(base)
    if res.get("message"):
        raise RuntimeError(f"buffer linkedin: {res['message']}")
    return (res.get("post") or {}).get("id")


def post_for(conn, channel):
    """Makes and posts today's image for one channel. Returns {target: id or error}."""
    from .publish import public_asset_url
    found = pick(conn, channel)
    if not found:
        return {"skipped": "no unused tool"}
    phrase, name, url, desc = found
    out_dir = Path(config.OUT_DIR) / "images"
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"tool_{channel}_{db.today()}_{re.sub(r'[^a-z0-9]+', '-', name.lower())[:30]}"
    art = background(channel, phrase, out_dir / f"{stem}_art.jpg")
    jpg = card(channel, name, desc, art, out_dir / f"{stem}.jpg")
    image_url = public_asset_url(str(jpg), "image/jpeg")
    if not image_url:
        raise RuntimeError("no public image URL (run inside GitHub Actions)")
    text = caption(channel, phrase, name, desc)
    shared = channel == "main" or "instagram" in os.environ.get("SISTER_TO_MAIN", "instagram,linkedin")
    ig_channel = channel if zernio.available("instagram", channel) else ("main" if shared else None)
    jobs = [("facebook", lambda: _post("facebook", channel, text, image_url, url)),
            ("facebook_story", lambda: _post("facebook", channel, text, image_url, url, story=True))]
    if ig_channel:
        jobs += [("instagram", lambda: _post("instagram", ig_channel, text, image_url, url)),
                 ("instagram_story", lambda: _post("instagram", ig_channel, text, image_url, url, story=True))]
    if channel == "main" or "linkedin" in os.environ.get("SISTER_TO_MAIN", "instagram,linkedin"):
        jobs.append(("linkedin", lambda: linkedin(text, image_url, url)))
    result = {"tool": name}
    for target, fn in jobs:
        try:
            result[target] = fn()
        except Exception as e:
            result[target] = f"failed: {str(e)[:150]}"
            log.warning("image post %s/%s failed: %s", channel, target, e)
    if any(isinstance(v, str) and not v.startswith("failed") for k, v in result.items() if k != "tool"):
        conn.execute("INSERT OR IGNORE INTO image_posts VALUES (?,?,?)", (channel, url, db.today()))
    return result


def run(conn):
    """One channel's image per produce run (main first), each channel once a day."""
    if not enabled():
        return {"skipped": "REPLICATE_API_KEY not set or IMAGE_POSTS=0"}
    _ensure(conn)
    for channel in ["main", *channels.enabled()]:
        if db.kv_get(conn, f"image_day:{channel}") == db.today():
            continue
        if channel != "main" and not zernio.available("facebook", channel):
            continue
        db.kv_set(conn, f"image_day:{channel}", db.today())  # one try a day, success or not (no double posts)
        try:
            return {channel: post_for(conn, channel)}
        except Exception as e:
            log.warning("image post for %s failed: %s", channel, e)
            return {channel: f"failed: {str(e)[:200]}"}
    return {"skipped": "all channels posted today"}
