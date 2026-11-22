"""New AI tools from two free official APIs, added to the AI-tools catalogs (pipeline/catalog.py).

Hugging Face Spaces - public API, trending AI apps (main channel's AI-tools series).
Hacker News         - public Algolia API (no key), this week's 'Show HN' AI launches (main, AI for Normal People).
App Store           - Apple's public search API (no key): well-rated apps with their developer's website
                      (AI for Kids, rated 4+; AI for Normal People).
Product Hunt        - official GraphQL API (PRODUCT_HUNT_API token), new AI products (main, AI for Kids,
                      AI for Normal People). Product Hunt's API terms restrict commercial use without their
                      permission; the owner chose to use it.

Only names and links come from these lists. Each tool is sorted into a topic by keywords (no AI, free), checked
live like every catalog entry (site answers, has its own description, name matches the site), and what a video
says about it still comes from the tool's own page at build time. Found tools are kept for one year.
"""
import json
import logging
import os
import re
import time
import urllib.parse
import urllib.request

from . import catalog, db
from .http import request

log = logging.getLogger("sources")
KEEP_DAYS = 365
MAX_CHECKS = 30            # live checks per source per day (each fetches the tool's site)
HF_MIN_LIKES = 30
HF_API = "https://huggingface.co/api/spaces?sort=trendingScore&limit=100&full=true"
PH_API = "https://api.producthunt.com/v2/api/graphql"
PH_QUERY = """query($topic: String!, $after: DateTime!) { posts(first: 50, order: VOTES, topic: $topic, postedAfter: $after) { edges { node {
  name tagline website votesCount topics(first: 6) { edges { node { slug } } } } } } }"""

# series -> [(category, keyword regex)], first match wins; categories are the catalogs' own keys
TOPICS = {
    "tools": [
        ("video", r"\bvideos?\b|animat|\bclips?\b|lip ?sync"), ("music", r"\bmusic|\bsongs?\b|\bbeats?\b"),
        ("voice", r"\bvoices?\b|speech|text.to.speech|\btts\b|transcri|dubb"),
        ("image", r"\bimages?\b|\bphotos?\b|\bpictures?\b|illustrat|\bdiffusion\b|\bart\b"),
        ("coding", r"\bcod(e|ing)\b|developer|programm|\bapi\b|github|\bsql\b"),
        ("automation", r"\bagents?\b|automat|workflow"), ("design", r"design|presentation|slides|\blogo|\bui\b"),
        ("research", r"research|papers?\b|summar|\bpdfs?\b|documents?|notes?\b"),
        ("assistants", r"\bchat|assistant")],
    "everyday": [
        ("writing", r"\bwrit|\bemails?\b|grammar"), ("photos", r"\bphotos?\b|background remov|\bselfie"),
        ("travel", r"\btravel|\btrips?\b|flights?\b|itinerar"), ("cooking", r"recipe|\bcook|\bmeals?\b|\bfood"),
        ("accessibility", r"accessib|\bblind|\bdeaf|captions?\b|dyslex"),
        ("learning", r"\blearn|\bcourses?\b|languages?\b|\bstudy"),
        ("organised", r"productiv|\btasks?\b|calendar|schedul|to.?do|reminder"),
        ("home", r"\bhome\b|\bplants?\b|\bpets?\b|garden|\bdiy\b")],
    "kids": [
        ("teachers", r"teacher|classroom|lesson"), ("homework", r"homework|\bmath|tutor"),
        ("reading", r"\bread(ing)?\b|stor(y|ies)|\bbooks?\b"), ("coding", r"\bcod(e|ing)\b|programm"),
        ("drawing", r"\bdraw|\bart\b|colou?r"), ("music", r"\bmusic|\bsongs?\b"),
        ("languages", r"languages?\b|vocabular")],
}
KIDS_RE = re.compile(r"\bkids?\b|child|student|teacher|classroom|parent|school|toddler", re.I)
EVERYDAY_TOPICS = {"productivity", "writing", "photography", "travel", "food-drink", "education", "lifestyle",
                   "home", "languages", "accessibility", "personal-finance-2", "health-fitness"}
NOT_FOR_VIDEOS = re.compile(r"\b(nsfw|adult|porn|nude|undress|casino|betting|crypto|forex|loan)\b", re.I)


def topic_for(series, text):
    for cat, pat in TOPICS[series]:
        if re.search(pat, text, re.I):
            return cat
    return None


def final_url(url):
    """The tool's homepage behind a redirect link (Product Hunt's /r/ links), without tracking parameters."""
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        u = urllib.parse.urlparse(r.geturl())
    return f"https://{u.netloc}{u.path if u.path not in ('', '/') else '/'}"


def hugging_face():
    """[(series, category, name, url)] from trending Spaces."""
    _, _, body = request(HF_API, attempts=2)
    out = []
    for s in json.loads(body):
        card = s.get("cardData") or {}
        desc = card.get("short_description") or ""
        title = card.get("title") or s["id"].split("/")[-1]
        if " " not in title:  # 'Qwen-Image-Edit-LoRAs' -> 'Qwen Image Edit LoRAs'
            title = re.sub(r"\s+", " ", title.replace("-", " ").replace("_", " ")).strip()
        if (s.get("likes") or 0) < HF_MIN_LIKES or not desc or NOT_FOR_VIDEOS.search(f"{title} {desc}"):
            continue
        cat = topic_for("tools", f"{title} {desc} {' '.join(s.get('tags', []))}")
        if cat:
            out.append(("tools", cat, title.strip()[:60], f"https://huggingface.co/spaces/{s['id']}"))
    return out


HN_API = "https://hn.algolia.com/api/v1/search_by_date?tags=show_hn&query=AI&hitsPerPage=100&numericFilters="
HN_MIN_POINTS = 30
SKIP_HOSTS = ("github.com", "gitlab.com", "news.ycombinator.com", "youtube.com", "x.com", "twitter.com",
              "medium.com", "substack.com", "reddit.com", "huggingface.co")


def hacker_news():
    """[(series, category, name, url)] from this week's 'Show HN' AI launches (public Algolia API, no key).
    Product sites only: code repositories are the GitHub series' job."""
    since = int(time.time() - 7 * 86400)
    _, _, body = request(HN_API + urllib.parse.quote(f"points>={HN_MIN_POINTS},created_at_i>{since}"), attempts=2)
    out = []
    for h in json.loads(body).get("hits", []):
        url, title = h.get("url") or "", h.get("title") or ""
        host = urllib.parse.urlparse(url).netloc.lower().removeprefix("www.")
        if not url.startswith("https://") or any(host == d or host.endswith("." + d) for d in SKIP_HOSTS):
            continue
        rest = re.sub(r"^Show HN:\s*", "", title)
        name = re.split(r"\s+[–—-]\s+|:\s+|,\s+", rest, maxsplit=1)[0].strip()
        if not 2 <= len(name) <= 40 or NOT_FOR_VIDEOS.search(rest):
            continue
        home = f"https://{urllib.parse.urlparse(url).netloc}/"
        if cat := topic_for("tools", rest):
            out.append(("tools", cat, name, home))
        if cat := topic_for("everyday", rest):
            out.append(("everyday", cat, name, home))
    return out


APPSTORE_API = "https://itunes.apple.com/search?entity=software&country=us&limit=50&term="
APPSTORE_MIN_RATINGS = 2000   # established apps only
APPSTORE_MIN_STARS = 4.0
# series -> {category: search terms}; the category comes from the search, not from guessing
APPSTORE_SEARCH = {
    "kids": {"drawing": "AI drawing kids", "reading": "kids reading AI", "coding": "coding for kids",
             "homework": "AI homework help", "teachers": "AI teacher tools", "languages": "kids language learning",
             "music": "kids music learning", "learn-ai": "AI for kids learning"},
    "everyday": {"writing": "AI writing assistant", "photos": "AI photo editor", "travel": "AI trip planner",
                 "cooking": "AI recipe", "organised": "AI planner", "learning": "AI language learning",
                 "accessibility": "AI accessibility", "home": "AI plant identifier"},
}


APPSTORE_GENRES = {"kids": {"Education", "Books"},
                   "everyday": {"Productivity", "Photo & Video", "Travel", "Food & Drink", "Education", "Lifestyle",
                                "Utilities", "Navigation", "Reference", "Health & Fitness"}}


APPSTORE_BAD_HOSTS = re.compile(r"(^|\.)(apple\.com|notion\.site|web\.app|firebaseapp\.com|github\.io|google\.com|"
                                r"linktr\.ee|wixsite\.com|carrd\.co|blogspot\.com|wordpress\.com)$|^support\.")
GENERIC = {"ai", "chat", "chatbot", "bot", "assistant", "writer", "writing", "photo", "photos", "editor", "generator",
           "helper", "homework", "keyboard", "app", "video", "math", "solver", "calculator", "learn", "learning",
           "language", "languages", "coding", "code", "for", "kids", "and", "&", "the", "plus", "pro", "ask",
           "unlimited", "answer", "answers", "study", "drawing", "draw", "games", "game", "planner", "recipe",
           "recipes", "trip", "travel", "+", "-", "5", "0", "gpt", "&amp;"}
CHEAT_RE = re.compile(r"solv|answers?\b|scan|calculator|cheat|gpt|\bsnap", re.I)


def generic_name(name):
    """'AI Chat', 'Homework Helper': a description, not a product name."""
    return all(w in GENERIC for w in re.findall(r"[\w&+]+", name.lower()))


def app_store():
    """[(series, category, name, url)]: well-rated App Store apps with their developer's own website (Apple's
    public search API, no key). Kids apps must be rated 4+ by Apple."""
    out = []
    for series, searches in APPSTORE_SEARCH.items():
        for cat, term in searches.items():
            try:
                _, _, body = request(APPSTORE_API + urllib.parse.quote(term), attempts=2)
            except RuntimeError as e:
                log.info("app store search %r failed: %s", term, e)
                continue
            for a in json.loads(body).get("results", []):
                site = (a.get("sellerUrl") or "").replace("http://", "https://", 1)
                name = re.split(r"\s+[–—-]\s+|:\s+", a.get("trackName") or "", maxsplit=1)[0].strip()
                if (not site.startswith("https://") or not 2 <= len(name) <= 40
                        or (a.get("userRatingCount") or 0) < APPSTORE_MIN_RATINGS
                        or (a.get("averageUserRating") or 0) < APPSTORE_MIN_STARS
                        or generic_name(name) or APPSTORE_BAD_HOSTS.search(urllib.parse.urlparse(site).netloc.lower())
                        or (series == "kids" and (a.get("contentAdvisoryRating") != "4+" or CHEAT_RE.search(name)))
                        or a.get("primaryGenreName") not in APPSTORE_GENRES[series]
                        or topic_for(series, f"{a.get('trackName')} {(a.get('description') or '')[:600]}") != cat
                        or NOT_FOR_VIDEOS.search(f"{name} {a.get('description', '')[:500]}")):
                    continue
                out.append((series, cat, name, f"https://{urllib.parse.urlparse(site).netloc}/"))
            time.sleep(3)  # Apple allows about 20 searches a minute
    return out


def product_hunt(token):
    """[(series, category, name, link)] from new AI products on Product Hunt."""
    out = []
    for topic in ("artificial-intelligence",):
        after = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 7 * 86400))  # this week's most voted
        _, _, body = request(PH_API, method="POST", data=json.dumps({"query": PH_QUERY,
                                                                     "variables": {"topic": topic, "after": after}}).encode(),
                             headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                                      "Accept": "application/json"}, attempts=2)
        data = json.loads(body)
        if data.get("errors"):
            raise RuntimeError(f"product hunt: {str(data['errors'])[:300]}")
        edges = (data.get("data") or {}).get("posts", {}).get("edges", [])
        log.info("product hunt: %d AI products this week", len(edges))
        for e in edges:
            p = e["node"]
            text = f"{p['name']} {p.get('tagline') or ''}"
            if not p.get("website") or NOT_FOR_VIDEOS.search(text) or (p.get("votesCount") or 0) < 20:
                continue
            slugs = {t["node"]["slug"] for t in p.get("topics", {}).get("edges", [])}
            cat = topic_for("tools", text)
            if cat:
                out.append(("tools", cat, p["name"][:60], p["website"]))
            if slugs & EVERYDAY_TOPICS and (cat := topic_for("everyday", text)):
                out.append(("everyday", cat, p["name"][:60], p["website"]))
            if KIDS_RE.search(text) and (cat := topic_for("kids", text)):
                out.append(("kids", cat, p["name"][:60], p["website"]))
    return out


def add(conn, found, label):
    """Checks and stores new tools; returns how many were added."""
    catalog._ensure(conn)
    known = {s: {catalog.norm(u) for _, _, e in catalog.merged(conn, s).values() for _, u in e} for s in TOPICS}
    added = checks = 0
    homes = {}
    for series, cat, name, link in found:
        if checks >= MAX_CHECKS:
            break
        try:
            url = homes.get(link) or (final_url(link) if "producthunt.com/r/" in link else link)
            homes[link] = url
            if catalog.norm(url) in known[series]:
                continue
            checks += 1
            if not catalog.verify(name, url):
                log.info("%s: %s (%s) not verified; skipped", label, name, url)
                continue
        except Exception as e:
            log.info("%s: %s skipped (%s)", label, name, e)
            continue
        phrase, tag, _ = catalog.base(series)[cat]
        conn.execute("INSERT OR IGNORE INTO catalog_tools VALUES (?,?,?,?,?,?,?)",
                     (series, cat, phrase, tag, name, url, time.time()))
        known[series].add(catalog.norm(url))
        added += 1
    return added


def run(conn):
    """Once a day: new tools from Hugging Face and Product Hunt; tools found more than a year ago are dropped."""
    catalog._ensure(conn)
    conn.execute("DELETE FROM catalog_tools WHERE added_at < ?", (time.time() - KEEP_DAYS * 86400,))
    out = {}
    jobs = [("hugging_face", lambda: hugging_face()), ("hacker_news", lambda: hacker_news()),
            ("app_store", lambda: app_store())]
    # Product Hunt hides every product's own link behind producthunt.com/r/ redirects, which Cloudflare blocks
    # for scripts; it stays off (PRODUCT_HUNT=1 turns it back on if that changes)
    token = os.environ.get("PRODUCT_HUNT_API") if os.environ.get("PRODUCT_HUNT") == "1" else None
    if token:
        jobs.append(("product_hunt", lambda: product_hunt(token)))
    for name, fetch in jobs:  # each source once a day; a failed one retries on the next run
        if db.kv_get(conn, f"sources_done:{name}") == db.today():
            continue
        try:
            found = fetch()
            out[name] = add(conn, found, name.replace("_", " "))
            if found:  # an empty answer is retried on the next run
                db.kv_set(conn, f"sources_done:{name}", db.today())
        except Exception as e:
            log.warning("%s failed: %s", name, e)
    return out
