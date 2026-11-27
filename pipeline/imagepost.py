"""Daily image post for each channel (main, AI for Kids, AI for Normal People), a format per weekday:

top10   - one image listing 10 tools of one topic (name + a line from each tool's own site)
tool    - "Tool of the day" card
website - "Website of the day" card (main channel; the websites series' catalog)

Tools and sites are ones the channel never showed (in a video of that series or an earlier image). The background
art is made by FLUX Schnell on Replicate (about $0.003 an image, one per post); every word on an image is drawn by
the pipeline from the tool's or site's own homepage description, never by the image model.

Each channel's post goes to its Facebook Page (post + Story) and to the main Instagram (post + Story) and the main
LinkedIn. One channel per produce run, so the three spread over the day.
"""
import json
import logging
import os
import re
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
# weekday (0 = Monday) -> format, per channel
PLAN = {
    "main": {0: "top10", 1: "tool", 2: "website", 3: "tool", 4: "website", 5: "tool", 6: "tool"},
    "kids": {0: "top10", 1: "tool", 2: "tool", 3: "tool", 4: "top10", 5: "tool", 6: "tool"},
    "everyday": {0: "top10", 1: "tool", 2: "tool", 3: "tool", 4: "tool", 5: "tool", 6: "top10"},
}
TOP_N = 10
KEYWORD = {"tool": "TOOL", "website": "LINK", "top10": "LIST"}
LABEL = {"tool": "TOOL OF THE DAY", "website": "WEBSITE OF THE DAY"}


def _ensure(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS image_posts (channel TEXT, url TEXT, day TEXT, PRIMARY KEY (channel, url))")


def enabled():
    return bool(os.environ.get("REPLICATE_API_KEY")) and os.environ.get("IMAGE_POSTS", "1") != "0"


def format_today(channel, today=None):
    import datetime
    today = today or datetime.datetime.now(datetime.timezone.utc).date()
    return PLAN.get(channel, PLAN["kids"])[today.weekday()]


# ------------------------------------------------------------------ pick
def _shown(conn, channel, series):
    return catalog.used_urls(conn, series) | {catalog.norm(r["url"]) for r in conn.execute(
        "SELECT url FROM image_posts WHERE channel=?", (channel,))}


def _verified(name, url):
    from .http import url_ok
    from .tools import describe
    try:
        return url_ok(url) and describe(name, url)
    except Exception:
        return None


def pick(conn, channel):
    """(category phrase, name, url, description) of a tool this channel never showed, or None."""
    shown = _shown(conn, channel, SERIES[channel])
    cats = catalog.merged(conn, SERIES[channel])
    order = sorted(cats, key=lambda k: -len(catalog.unused(cats[k][2], shown)))  # the best-stocked topic first
    for cat in order[:4]:
        phrase, _, entries = cats[cat]
        candidates = [(n, u) for n, u in catalog.unused(entries, shown) if "huggingface.co/spaces" not in u]
        for name, url in candidates[-6:]:  # established tools only (demos stay in videos); the first ones stay for videos
            desc = _verified(name, url)
            if desc:
                return phrase, name, url, desc
    return None


def pick_list(conn, channel, n=TOP_N):
    """(phrase, [(name, url, description)]) : n tools of one topic this channel never showed, or None."""
    shown = _shown(conn, channel, SERIES[channel])
    cats = catalog.merged(conn, SERIES[channel])
    for cat in sorted(cats, key=lambda k: -len(catalog.unused(cats[k][2], shown)))[:3]:
        phrase, _, entries = cats[cat]
        items = []
        for name, url in catalog.unused(entries, shown):
            if len(items) >= n:
                break
            desc = _verified(name, url)
            if desc:
                items.append((name, url, desc))
        if len(items) >= n:
            return phrase, items
    return None


def pick_site(conn, channel):
    """(name, url, description) of a 'Websites that feel illegal to know' site never shown, or None."""
    from . import sites
    shown = {catalog.norm(u) for u in sites.used_urls(conn)} | _shown(conn, channel, "sites")
    for name, url in sites.load_catalog():
        if catalog.norm(url) in shown:
            continue
        desc = _verified(name, url)
        if desc:
            return name, url, desc
    return None


# ------------------------------------------------------------------ art + drawing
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


def _theme(channel):
    from .theme import THEMES
    return THEMES["tools" if channel == "main" else channel]


def _canvas(channel, art, start=0.30, strength=235):
    """The art with a fade to the theme colour from `start` (share of the height) down."""
    from PIL import Image
    theme = _theme(channel)
    img = Image.open(art).convert("RGB").resize((W, H))
    fade = Image.new("L", (1, H))
    for y in range(H):
        fade.putpixel((0, y), int(strength * max(0.0, (y - H * start) / (H * (1 - start))) ** 0.8))
    img.paste(Image.new("RGB", (W, H), theme.bg_top), (0, 0), fade.resize((W, H)))
    return img


def _fit(text, size, lines, floor=56):
    """Largest font size (from `size` down) at which `text` fits in `lines` lines across the card."""
    from .visuals import font
    while size > floor and (max(font(size).getlength(w) for w in text.split()) > W - 128
                            or len(wrap(text, font(size), W - 128)) > lines):
        size -= 6
    return size


def _chrome(img, channel, d, button):
    from .visuals import font, pill
    theme = _theme(channel)
    tag = pill(theme.tag, font(34), theme.accent + (255,), (10, 10, 14), spacing=3)
    img.paste(tag, (64, 64), tag)
    mark = channels.watermark(channel)
    d.text((W - 64 - font(30).getlength(mark), 80), mark, font=font(30), fill=(235, 235, 245))
    if button:
        d.rounded_rectangle([64, H - 150, W - 64, H - 64], 43, fill=theme.accent)
        d.text(((W - font(44).getlength(button)) / 2, H - 132), button, font=font(44), fill=(10, 10, 14))


def card(channel, name, desc, art, dest, label="TOOL OF THE DAY", keyword="TOOL"):
    """Single post image: art, fade, series tag, label, name, the site's own words, comment button."""
    from PIL import ImageDraw
    from .visuals import font
    theme = _theme(channel)
    img = _canvas(channel, art)
    d = ImageDraw.Draw(img)
    _chrome(img, channel, d, f"Comment {keyword} for the link")
    d.text((64, H * 0.50), label, font=font(44), fill=theme.now)
    y, size = H * 0.50 + 70, _fit(name, 104, 2)
    for line in wrap(name, font(size), W - 128)[:2]:
        d.text((64, y), line, font=font(size), fill=(255, 255, 255))
        y += int(size * 1.14)
    y += 20
    for line in wrap(desc, font(46), W - 128)[:5]:
        d.text((64, y), line, font=font(46), fill=(225, 230, 240))
        y += 60
    img.save(dest, "JPEG", quality=90)
    return dest


def short_line(desc, fnt, width):
    """The start of the site's own description, cut at a word, that fits one line."""
    first = re.split(r"(?<=[.!?])\s", desc.strip())[0].rstrip(".")
    if fnt.getlength(first) <= width:
        return first
    words, out = first.split(), ""
    for w in words:
        if fnt.getlength(f"{out} {w}...".strip()) > width:
            break
        out = f"{out} {w}".strip()
    return (out.rstrip(",;:-") + "...") if out else ""


def _logo(url, size):
    """The tool's own icon (its site's favicon), rounded, or None."""
    from PIL import Image, ImageDraw
    from . import ghdata
    path = ghdata.logo(url, Path(config.OUT_DIR) / "images")
    if not path:
        return None
    try:
        icon = Image.open(path).convert("RGBA").resize((size, size), Image.LANCZOS)
    except Exception:
        return None
    tile = Image.new("RGBA", (size, size), (255, 255, 255, 255))
    tile.alpha_composite(icon)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, size - 1, size - 1], size // 5, fill=255)
    tile.putalpha(mask)
    return tile


def list_card(channel, phrase, items, art, dest):
    """One image listing the tools as a two-column grid of cards: number, the tool's own logo, its name and two
    lines from its own site; a bold header over the art; comment and save buttons."""
    from PIL import Image, ImageDraw, ImageFilter
    from .visuals import font, pill
    theme = _theme(channel)
    n = len(items)
    img = Image.new("RGB", (W, H), theme.bg_top)
    head_h = 330
    art_img = Image.open(art).convert("RGB").resize((W, int(W * 1.25)))
    img.paste(art_img.crop((0, 0, W, head_h)), (0, 0))
    shade = Image.new("L", (1, head_h))
    for y in range(head_h):
        shade.putpixel((0, y), int(120 + 135 * (y / head_h) ** 2))
    img.paste(Image.new("RGB", (W, head_h), theme.bg_top), (0, 0), shade.resize((W, head_h)))
    d = ImageDraw.Draw(img)
    tag = pill(theme.tag, font(30), theme.accent + (255,), (10, 10, 14), spacing=3)
    img.paste(tag, (48, 40), tag)
    mark = channels.watermark(channel)
    d.text((W - 48 - font(28).getlength(mark), 50), mark, font=font(28), fill=(235, 235, 245))
    big = f"{n} AI TOOLS"
    d.text(((W - font(118).getlength(big)) / 2, 100), big, font=font(118), fill=theme.accent)
    sub = f"for {phrase}"
    sz = _fit(sub, 56, 1, floor=36)
    d.text(((W - font(sz).getlength(sub)) / 2, 236), sub, font=font(sz), fill=(255, 255, 255))
    # grid of cards
    cols, gap, x0, y0 = 2, 20, 40, head_h + 16
    rows = (n + 1) // 2
    cw = (W - 2 * x0 - gap) // cols
    ch = (H - 130 - y0 - gap * (rows - 1)) // rows
    logo_s = min(84, ch - 40)
    for k, (name, url, desc) in enumerate(items):
        cx, cy = x0 + (k % cols) * (cw + gap), y0 + (k // cols) * (ch + gap)
        box = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        ImageDraw.Draw(box).rounded_rectangle([0, 0, cw - 1, ch - 1], 22, fill=(255, 255, 255, 34),
                                              outline=theme.accent + (150,), width=2)
        img.paste(box, (cx, cy), box)
        num = str(k + 1)
        d.ellipse([cx + 12, cy + 12, cx + 52, cy + 52], fill=theme.accent)
        d.text((cx + 32 - font(24).getlength(num) / 2, cy + 18), num, font=font(24), fill=(10, 10, 14))
        icon = _logo(url, logo_s)
        lx, ly = cx + 18, cy + (ch - logo_s) // 2 + 14
        if icon:
            img.paste(icon, (lx, ly), icon)
        else:  # no logo on the site: its initial
            d.rounded_rectangle([lx, ly, lx + logo_s, ly + logo_s], logo_s // 5, fill=theme.edge)
            d.text((lx + (logo_s - font(40).getlength(name[0])) / 2, ly + logo_s / 2 - 24), name[0].upper(),
                   font=font(40), fill=(10, 10, 14))
        tx, tw = lx + logo_s + 18, cw - (logo_s + 18 + 18 + 18)
        nsz = 34
        while nsz > 22 and font(nsz).getlength(name) > tw:
            nsz -= 2
        d.text((tx, cy + 22), name, font=font(nsz), fill=(255, 255, 255))
        lines = wrap(re.split(r"(?<=[.!?])\s", desc.strip())[0], font(22), tw)
        if len(lines) > 3:
            lines = lines[:3]
            lines[-1] = short_line(lines[-1] + " x" * 20, font(22), tw)
        for m, line in enumerate(lines[:3]):
            d.text((tx, cy + 22 + nsz + 12 + m * 28), line, font=font(22), fill=theme.now)
    # footer buttons
    fy = H - 104
    half = (W - 2 * x0 - gap) // 2
    for bx, text, fill, colour in ((x0, f"Comment LIST: all {n} links", theme.accent, (10, 10, 14)),
                                   (x0 + half + gap, "Save this post", (255, 255, 255), (10, 10, 14))):
        d.rounded_rectangle([bx, fy, bx + half, fy + 72], 36, fill=fill)
        fs = 32
        while fs > 22 and font(fs).getlength(text) > half - 40:
            fs -= 2
        d.text((bx + (half - font(fs).getlength(text)) / 2, fy + 36 - fs * 0.62), text, font=font(fs), fill=colour)
    img.save(dest, "JPEG", quality=92)
    return dest


# ------------------------------------------------------------------ post
TAGS = {"main": "#AITools #AI #TechTips", "kids": "#AIForKids #EdTech #Parenting",
        "everyday": "#AIMadeSimple #AITools #LifeHacks"}


def caption(channel, fmt, phrase, name, desc, n=None):
    if fmt == "top10":
        return (f"{n} AI tools for {phrase} 👇\n\nWhich one will you try first?\n\n"
                f"Comment LIST and I'll DM you all {n} links 📩\n\n{TAGS[channel]}")
    what = "Website" if fmt == "website" else "Tool"
    return (f"{what} of the day: {name}\n\n{desc}\n\n" + (f"Great for {phrase}. " if phrase else "") +
            f"Would you try it?\n\nComment {KEYWORD[fmt]} and I'll DM you the link 📩\n\n{TAGS[channel]}")


def _post(platform, channel, text, image_urls, links, keyword, title, story=False):
    """One Zernio image post or Story on the channel's account. Returns the post id."""
    acct = zernio.account(platform, channel)
    if not acct:
        return None
    urls = image_urls[:1] if story else image_urls
    data = {"contentType": "story"} if story else ({"firstComment": links} if platform == "facebook" else {})
    body = {"mediaItems": [{"type": "image", "url": u} for u in urls],
            "platforms": [{"platform": platform, "accountId": acct["_id"], "platformSpecificData": data}],
            "publishNow": True, **({} if story else {"content": text[:2000]})}
    post = zernio._call("/posts", body, timeout=300, api=acct.get("_api", zernio.MAIN_KEY)).get("post", {})
    pid = post.get("_id")
    if pid and not story and platform == "instagram":  # comment KEYWORD -> DM with the link(s)
        try:
            zernio.create_automation(platform, acct, None, pid, {"title": title[:60], "_cta": {
                "keyword": keyword, "response": links if links.startswith("Here are") else f"Here's the link: {links[6:]}"}})
        except Exception as e:
            log.warning("instagram automation failed: %s", e)
    return pid


def linkedin(text, image_urls, links, keyword):
    from . import buffer
    if not (buffer.enabled() and buffer.available("linkedin")):
        return None
    body = re.sub(rf"Comment {keyword} and I'll DM you[^\n]*", links, text)  # no keyword DMs on LinkedIn
    base = {"channelId": buffer.channel("linkedin")["id"], "text": body, "schedulingType": "automatic",
            "assets": [{"image": {"url": u}} for u in image_urls[:20]], "metadata": {}}
    res = buffer._create(base)
    if res.get("message"):
        raise RuntimeError(f"buffer linkedin: {res['message']}")
    return (res.get("post") or {}).get("id")


def _material(conn, channel, fmt):
    """(fmt, phrase, [(name, url, desc)]) for today's post; falls back to a tool card when the format has none."""
    if fmt == "top10":
        found = pick_list(conn, channel)
        if found:
            return "top10", found[0], found[1]
    if fmt == "website":
        found = pick_site(conn, channel)
        if found:
            return "website", None, [found]
    found = pick(conn, channel)
    return ("tool", found[0], [found[1:]]) if found else (None, None, [])


def post_for(conn, channel, fmt=None):
    """Makes and posts today's image post for one channel. Returns {target: id or error}."""
    from .publish import public_asset_url
    fmt, phrase, items = _material(conn, channel, fmt or format_today(channel))
    if not fmt:
        return {"skipped": "nothing new to show"}
    out_dir = Path(config.OUT_DIR) / "images"
    out_dir.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", (phrase if fmt == "top10" else items[0][0]).lower())[:30]
    stem = out_dir / f"{fmt}_{channel}_{db.today()}_{slug}"
    art = background(channel, phrase or "the internet and useful websites", out_dir / f"{stem.name}_art.jpg")
    if fmt == "top10":
        jpgs = [list_card(channel, phrase, items, art, Path(f"{stem}.jpg"))]
        links = "Here are the links:\n" + "\n".join(f"{i}. {n} - {u}" for i, (n, u, _) in enumerate(items, 1))
        title, text = f"{len(items)} AI tools for {phrase}", caption(channel, fmt, phrase, None, None, len(items))
    else:
        name, url, desc = items[0]
        jpgs = [card(channel, name, desc, art, Path(f"{stem}.jpg"), LABEL[fmt], KEYWORD[fmt])]
        links, title, text = f"Link: {url}", name, caption(channel, fmt, phrase, name, desc)
    image_urls = [public_asset_url(str(p), "image/jpeg") for p in jpgs]
    if not all(image_urls):
        raise RuntimeError("no public image URL (run inside GitHub Actions)")
    kw = KEYWORD[fmt]
    shared = os.environ.get("SISTER_TO_MAIN", "instagram,linkedin")
    ig = channel if zernio.available("instagram", channel) else ("main" if channel == "main" or "instagram" in shared else None)
    from . import fbpages
    if not zernio.available("facebook", channel) and fbpages.configured(channel):  # the Page via Facebook's API
        fb_text = re.sub(rf"Comment {kw} and I'll DM you[^\n]*", "Links in the first comment 👇", text)
        jobs = [("facebook", lambda: fbpages.photo(channel, fb_text, image_urls[0], links)),
                ("facebook_story", lambda: fbpages.photo_story(channel, image_urls[0]))]
    else:
        jobs = [("facebook", lambda: _post("facebook", channel, text, image_urls, links, kw, title)),
                ("facebook_story", lambda: _post("facebook", channel, text, image_urls, links, kw, title, story=True))]
    if ig:
        jobs += [("instagram", lambda: _post("instagram", ig, text, image_urls, links, kw, title)),
                 ("instagram_story", lambda: _post("instagram", ig, text, image_urls, links, kw, title, story=True))]
    if channel == "main" or "linkedin" in shared:
        jobs.append(("linkedin", lambda: linkedin(text, image_urls, links, kw)))
    result = {"format": fmt, "title": title}
    for target, fn in jobs:
        try:
            result[target] = fn()
        except Exception as e:
            result[target] = f"failed: {str(e)[:150]}"
            log.warning("image post %s/%s failed: %s", channel, target, e)
    if any(isinstance(v, str) and not v.startswith("failed") for k, v in result.items() if k not in ("format", "title")):
        for _, url, _ in items:
            conn.execute("INSERT OR IGNORE INTO image_posts VALUES (?,?,?)", (channel, url, db.today()))
    return result


def run(conn):
    """One channel's post per produce run (main first), each channel once a day."""
    if not enabled():
        return {"skipped": "REPLICATE_API_KEY not set or IMAGE_POSTS=0"}
    _ensure(conn)
    for channel in ["main", *channels.enabled()]:
        if db.kv_get(conn, f"image_day:{channel}") == db.today():
            continue
        from . import fbpages
        if channel != "main" and not (zernio.available("facebook", channel) or fbpages.configured(channel)):
            continue
        db.kv_set(conn, f"image_day:{channel}", db.today())  # one try a day, success or not (no double posts)
        try:
            return {channel: post_for(conn, channel)}
        except Exception as e:
            log.warning("image post for %s failed: %s", channel, e)
            return {channel: f"failed: {str(e)[:200]}"}
    return {"skipped": "all channels posted today"}
