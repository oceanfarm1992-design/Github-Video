"""Facebook Pages through Facebook's own Graph API, for channels whose Page is not in Zernio.

FACEBOOK_PAGE_ID_<MAIN|KIDS|EVERYDAY> names each channel's Page; FACEBOOK_PAGE_TOKEN is a token with access to them
(a Page token, or a user/system-user token from which each Page's own token is fetched). Reels, video Stories, photo
posts, photo Stories, long videos and the links comment. Zernio stays first wherever it has the Page.
"""
import json
import logging
import os
import re
import time
import urllib.parse

from .http import request

log = logging.getLogger("fbpages")
GRAPH = "https://graph.facebook.com/v21.0"
_tokens = {}


def page_id(channel):
    return (os.environ.get(f"FACEBOOK_PAGE_ID_{channel.upper()}") or "").strip() or None


def _clean(e):
    """An error message with every access token hidden (urllib errors can contain the full URL)."""
    msg = str(e)
    for tok in {os.environ.get("FACEBOOK_PAGE_TOKEN", ""), *_tokens.values()}:
        if tok:
            msg = msg.replace(tok, "***")
    return re.sub(r"access_token=[^&\s'\"]+", "access_token=***", msg)


def configured(channel):
    return bool(page_id(channel) and os.environ.get("FACEBOOK_PAGE_TOKEN"))


def _get(path, token, **params):
    try:
        _, _, r = request(f"{GRAPH}/{path}?" + urllib.parse.urlencode({**params, "access_token": token}), attempts=2)
    except Exception as e:
        raise RuntimeError(_clean(e)) from None
    return json.loads(r)


def _post(path, token, **data):
    try:
        _, _, r = request(f"{GRAPH}/{path}", method="POST", attempts=2, timeout=300,
                          data=urllib.parse.urlencode({**data, "access_token": token}).encode(),
                          headers={"Content-Type": "application/x-www-form-urlencoded"})
    except Exception as e:
        raise RuntimeError(_clean(e)) from None
    return json.loads(r)


def token(page):
    """The Page's own token (fetched with FACEBOOK_PAGE_TOKEN when that is a user token), else the token given."""
    if page not in _tokens:
        given = os.environ["FACEBOOK_PAGE_TOKEN"]
        try:
            _tokens[page] = _get(page, given, fields="access_token").get("access_token") or given
        except Exception:
            _tokens[page] = given
    return _tokens[page]


def check(page):
    """Name of the Page and whether posting is possible (for the diagnostics; no token is returned)."""
    tok = token(page)
    info = _get(page, tok, fields="name,category")
    return {"name": info.get("name"), "is_page": bool(info.get("category")),
            "page_token": tok != os.environ["FACEBOOK_PAGE_TOKEN"]}


def comment(object_id, page, text):
    try:
        _post(f"{object_id}/comments", token(page), message=text[:8000])
    except RuntimeError as e:
        log.warning("facebook comment failed: %s", e)


def _upload_video(edge, page, video_url, **finish):
    tok = token(page)
    s = _post(f"{page}/{edge}", tok, upload_phase="start")
    request(s["upload_url"], method="POST", data=b"", timeout=300,
            headers={"Authorization": f"OAuth {tok}", "file_url": video_url})
    _post(f"{page}/{edge}", tok, upload_phase="finish", video_id=s["video_id"], **finish)
    return s["video_id"]


def reel(channel, text, video_url, links=None):
    page = page_id(channel)
    vid = _upload_video("video_reels", page, video_url, video_state="PUBLISHED", description=text[:2200])
    if links:
        time.sleep(20)  # the Reel needs a moment before it takes comments
        comment(vid, page, links)
    return vid, f"https://www.facebook.com/reel/{vid}"


def video_story(channel, video_url):
    page = page_id(channel)
    vid = _upload_video("video_stories", page, video_url)
    return vid, ""


def video(channel, title, text, video_url, links=None):
    """A long video on the Page (feed video)."""
    page = page_id(channel)
    r = _post(f"{page}/videos", token(page), file_url=video_url, title=title[:250], description=text[:5000])
    vid = r.get("id")
    if links and vid:
        comment(vid, page, links)
    return vid, f"https://www.facebook.com/{page}/videos/{vid}" if vid else ""


def photo(channel, text, image_url, links=None):
    page = page_id(channel)
    r = _post(f"{page}/photos", token(page), url=image_url, message=text[:5000], published="true")
    pid = r.get("post_id") or r.get("id")
    if links and pid:
        comment(pid, page, links)
    return pid


def photo_story(channel, image_url):
    page = page_id(channel)
    tok = token(page)
    ph = _post(f"{page}/photos", tok, url=image_url, published="false")
    r = _post(f"{page}/photo_stories", tok, photo_id=ph["id"])
    return r.get("post_id") or ph["id"]
