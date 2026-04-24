"""
Content Harvester — Notion Social Media Analyzer
Powered by SociaVault API for scraping + Claude AI for analysis.
Polls Notion for new URLs, extracts content, and writes results back.
"""

import os
import re
import json
import base64
import logging
import time
from datetime import datetime

import requests
from notion_client import Client
import anthropic

# ──────────────────────────────────────────────
# CONFIG
# ──────────────────────────────────────────────
NOTION_TOKEN       = os.environ.get("NOTION_TOKEN", "")
NOTION_DATABASE_ID = os.environ.get("NOTION_DATABASE_ID", "")
ANTHROPIC_API_KEY  = os.environ.get("ANTHROPIC_API_KEY", "")
SOCIAVAULT_API_KEY = os.environ.get("SOCIAVAULT_API_KEY", "")

POLL_INTERVAL_SECONDS = 30
BUSINESS_CONTEXT = (
    "an e-commerce product brand. Focus on marketing tactics, "
    "content strategy, product positioning, ad creative ideas, "
    "and growth hacks that a product brand can apply directly."
)

SOCIAVAULT_BASE = "https://api.sociavault.com/v1/scrape"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

notion    = Client(auth=NOTION_TOKEN)
ai_client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)


# ──────────────────────────────────────────────
# SOCIAVAULT HELPER
# ──────────────────────────────────────────────

def sv_get(endpoint: str, params: dict) -> dict:
    """Make a GET request to SociaVault API."""
    resp = requests.get(
        f"{SOCIAVAULT_BASE}/{endpoint}",
        headers={"X-API-Key": SOCIAVAULT_API_KEY},
        params=params,
        timeout=30,
    )
    if resp.status_code == 200:
        data = resp.json()
        if data.get("success"):
            return data.get("data", {})
    log.warning("SociaVault [%s] error %s: %s", endpoint, resp.status_code, resp.text[:200])
    return {}


# ──────────────────────────────────────────────
# NOTION HELPERS
# ──────────────────────────────────────────────

def get_pending_pages():
    return notion.databases.query(
        database_id=NOTION_DATABASE_ID,
        filter={"property": "Status", "select": {"equals": "Pending"}},
    ).get("results", [])


def update_page(page_id, props):
    notion.pages.update(page_id=page_id, properties=props)


def set_status(page_id, status):
    update_page(page_id, {"Status": {"select": {"name": status}}})


def get_url(page) -> str:
    try:
        return page["properties"]["URL"]["url"] or ""
    except (KeyError, TypeError):
        return ""


def write_results(page_id, data):
    props = {"Status": {"select": {"name": "Done"}}}
    mapping = {
        "platform":          ("Platform",            "select"),
        "content_type":      ("Content Type",        "select"),
        "caption":           ("Caption / Post Text", "rich_text"),
        "media_description": ("Media Description",   "rich_text"),
        "summary":           ("Summary",             "rich_text"),
        "business_insight":  ("Business Insight",    "rich_text"),
        "name":              ("Name",                "title"),
    }
    for key, (col, kind) in mapping.items():
        val = data.get(key)
        if not val:
            continue
        if kind == "select":
            props[col] = {"select": {"name": val}}
        elif kind == "rich_text":
            props[col] = {"rich_text": [{"text": {"content": str(val)[:2000]}}]}
        elif kind == "title":
            props[col] = {"title": [{"text": {"content": str(val)[:100]}}]}

    if data.get("tags"):
        props["Tags"] = {"multi_select": [{"name": t} for t in data["tags"][:5]]}

    update_page(page_id, props)


# ──────────────────────────────────────────────
# PLATFORM DETECTION + ID EXTRACTION
# ──────────────────────────────────────────────

def detect_platform(url: str) -> str:
    u = url.lower()
    if "instagram.com" in u:                    return "Instagram"
    if "tiktok.com" in u:                       return "TikTok"
    if "twitter.com" in u or "x.com" in u:      return "X / Twitter"
    if "threads.net" in u:                       return "Threads"
    if "youtube.com" in u or "youtu.be" in u:   return "YouTube"
    return "Other"


def extract_instagram_shortcode(url):
    m = re.search(r"/(?:p|reel|tv)/([A-Za-z0-9_-]+)", url)
    return m.group(1) if m else ""

def extract_tiktok_video_id(url):
    m = re.search(r"/video/(\d+)", url)
    return m.group(1) if m else ""

def extract_tweet_id(url):
    m = re.search(r"/status(?:es)?/(\d+)", url)
    return m.group(1) if m else ""

def extract_youtube_id(url):
    m = re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})", url)
    return m.group(1) if m else ""

def extract_threads_post_id(url):
    m = re.search(r"/post/([A-Za-z0-9_-]+)", url)
    return m.group(1) if m else ""


# ──────────────────────────────────────────────
# PLATFORM SCRAPERS
# ──────────────────────────────────────────────

def scrape_instagram(url):
    shortcode = extract_instagram_shortcode(url)
    if not shortcode:
        return {}

    raw   = sv_get("instagram/post-info", {"shortcode": shortcode})
    media = raw.get("xdt_shortcode_media", {})
    if not media:
        return {}

    caption = ""
    try:
        caption = media["edge_media_to_caption"]["edges"]["0"]["node"]["text"]
    except (KeyError, TypeError):
        pass

    typename    = media.get("__typename", "")
    is_video    = media.get("is_video", False) or typename == "XDTGraphVideo"
    is_carousel = typename == "XDTGraphSidecar"
    image_urls  = []
    video_url   = ""

    if is_carousel:
        edges = media.get("edge_sidecar_to_children", {}).get("edges", {})
        for k in sorted(edges.keys()):
            node = edges[k].get("node", {})
            if node.get("is_video"):
                video_url = node.get("video_url", "")
            else:
                img = node.get("display_url", "")
                if img:
                    image_urls.append(img)
    elif is_video:
        video_url = media.get("video_url", "")
        thumb = media.get("thumbnail_src", "") or media.get("display_url", "")
        if thumb:
            image_urls = [thumb]
    else:
        img = media.get("display_url", "")
        if img:
            image_urls = [img]

    transcript = ""
    if is_video and not is_carousel:
        t = sv_get("instagram/transcript", {"shortcode": shortcode})
        transcript = t.get("transcript", "") if isinstance(t, dict) else str(t)

    return {
        "caption": caption, "image_urls": image_urls, "video_url": video_url,
        "is_video": is_video, "is_carousel": is_carousel, "transcript": transcript,
    }


def scrape_tiktok(url):
    video_id = extract_tiktok_video_id(url)
    raw = sv_get("tiktok/video-info", {"video_id": video_id} if video_id else {"url": url})
    if not raw:
        return {}

    caption = raw.get("desc", "") or raw.get("title", "")
    cover   = raw.get("cover", "") or raw.get("origin_cover", "")
    vid_id  = video_id or str(raw.get("id", ""))

    transcript = ""
    t = sv_get("tiktok/transcript", {"video_id": vid_id})
    if isinstance(t, str):
        transcript = t
    elif isinstance(t, list):
        transcript = " ".join(s.get("text", "") for s in t)
    elif isinstance(t, dict):
        transcript = t.get("transcript", "")

    return {
        "caption": caption, "image_urls": [cover] if cover else [],
        "is_video": True, "is_carousel": False, "transcript": transcript[:4000],
    }


def scrape_twitter(url):
    tweet_id = extract_tweet_id(url)
    if not tweet_id:
        return {}

    raw  = sv_get("twitter/tweet", {"tweet_id": tweet_id})
    if not raw:
        return {}

    text       = raw.get("full_text", "") or raw.get("text", "")
    media_list = (raw.get("extended_entities") or {}).get("media", []) or \
                 (raw.get("entities") or {}).get("media", [])
    image_urls = [m["media_url_https"] for m in media_list if m.get("type") == "photo"]
    is_video   = any(m.get("type") in ("video", "animated_gif") for m in media_list)
    video_url  = ""
    for m in media_list:
        if m.get("type") in ("video", "animated_gif"):
            mp4s = [v for v in m.get("video_info", {}).get("variants", [])
                    if v.get("content_type") == "video/mp4"]
            if mp4s:
                video_url = max(mp4s, key=lambda v: v.get("bitrate", 0))["url"]

    transcript = ""
    if is_video:
        t = sv_get("twitter/tweet-transcript", {"tweet_id": tweet_id})
        transcript = t.get("transcript", "") if isinstance(t, dict) else str(t or "")

    return {
        "caption": text, "image_urls": image_urls, "is_video": is_video,
        "is_carousel": len(image_urls) > 1, "transcript": transcript,
    }


def scrape_threads(url):
    post_id = extract_threads_post_id(url)
    if not post_id:
        return {}

    raw = sv_get("threads/post", {"post_id": post_id})
    if not raw:
        return {}

    text   = raw.get("caption", "") or raw.get("text", "") or raw.get("content", "")
    images = raw.get("image_versions", []) or raw.get("images", [])
    image_urls = []
    if isinstance(images, list):
        for img in images:
            u = img if isinstance(img, str) else img.get("url", "")
            if u:
                image_urls.append(u)

    is_video  = bool(raw.get("video_url"))
    return {
        "caption": text, "image_urls": image_urls,
        "is_video": is_video, "is_carousel": len(image_urls) > 1, "transcript": "",
    }


def scrape_youtube(url):
    video_id = extract_youtube_id(url)
    if not video_id:
        return {}

    info        = sv_get("youtube/video", {"video_id": video_id})
    title       = info.get("title", "YouTube Video")
    description = (info.get("description", "") or "")[:800]
    thumbnail   = info.get("thumbnail", "")
    if isinstance(thumbnail, list) and thumbnail:
        thumbnail = thumbnail[-1].get("url", "")

    transcript = ""
    t = sv_get("youtube/transcript", {"video_id": video_id})
    if isinstance(t, list):
        transcript = " ".join(s.get("text", "") for s in t)[:4000]
    elif isinstance(t, dict):
        transcript = t.get("transcript", "")[:4000]
    elif isinstance(t, str):
        transcript = t[:4000]

    return {
        "title": title, "caption": description,
        "image_urls": [thumbnail] if thumbnail else [],
        "is_video": True, "is_carousel": False, "transcript": transcript,
    }


# ──────────────────────────────────────────────
# IMAGE ANALYSIS
# ──────────────────────────────────────────────

def analyze_image_url(image_url, index=0, total=1):
    try:
        resp = requests.get(image_url, timeout=20)
        if resp.status_code != 200:
            return f"[Photo {index+1}: could not fetch]"
        img_b64      = base64.standard_b64encode(resp.content).decode()
        content_type = resp.headers.get("Content-Type", "image/jpeg").split(";")[0]
        label = f"Photo {index+1} of {total}" if total > 1 else "the image"
        msg = ai_client.messages.create(
            model="claude-opus-4-5", max_tokens=400,
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": content_type, "data": img_b64}},
                {"type": "text",  "text": f"Describe {label} in 2-4 sentences: what's shown, the style/mood, any visible text, and what kind of content it is (product, lifestyle, meme, infographic, etc.)."}
            ]}]
        )
        return msg.content[0].text.strip()
    except Exception as e:
        log.error("Image analysis error: %s", e)
        return f"[Photo {index+1}: analysis failed]"


def build_media_description(scraped, content_type):
    if content_type == "Video":
        transcript = (scraped.get("transcript") or "").strip()
        if transcript:
            return f"[Transcript]\n{transcript}"
        if scraped.get("image_urls"):
            return "[Thumbnail] " + analyze_image_url(scraped["image_urls"][0])
        return ""

    image_urls = scraped.get("image_urls", [])
    if not image_urls:
        return ""
    if len(image_urls) == 1:
        return analyze_image_url(image_urls[0], 0, 1)
    parts = []
    for i, url in enumerate(image_urls[:8]):
        parts.append(f"Photo {i+1}: {analyze_image_url(url, i, len(image_urls))}")
    return "\n\n".join(parts)


# ──────────────────────────────────────────────
# AI SUMMARIZER
# ──────────────────────────────────────────────

def ai_summarize(platform, content_type, caption, media_description):
    prompt = f"""You are analyzing social media content saved by {BUSINESS_CONTEXT}

Platform: {platform}
Content Type: {content_type}
Caption / Post Text:
{caption or "(no text)"}

Media Description:
{media_description or "(no media)"}

Return ONLY a JSON object with these keys:
- "summary": 3-5 sentence summary of what this content is and why it's interesting
- "business_insight": 2-4 actionable sentences on how this e-commerce brand can apply or adapt this
- "tags": array of 2-5 strings from: ["Marketing","Content Idea","Ad Creative","Product Strategy","Trend","Technical","Copywriting","Growth Hack","Visual Inspiration","Community Building"]

Valid JSON only. No markdown, no explanation."""

    msg = ai_client.messages.create(
        model="claude-opus-4-5", max_tokens=600,
        messages=[{"role": "user", "content": prompt}]
    )
    raw = re.sub(r"^```json|^```|```$", "", msg.content[0].text.strip(), flags=re.MULTILINE).strip()
    try:
        return json.loads(raw)
    except Exception:
        return {"summary": raw, "business_insight": "", "tags": []}


# ──────────────────────────────────────────────
# MAIN PROCESSOR
# ──────────────────────────────────────────────

def process_page(page):
    page_id  = page["id"]
    url      = get_url(page)
    if not url:
        set_status(page_id, "Error — No URL")
        return

    log.info("Processing: %s", url)
    set_status(page_id, "Processing")
    platform = detect_platform(url)
    scraped  = {}

    try:
        if platform == "Instagram":     scraped = scrape_instagram(url)
        elif platform == "TikTok":      scraped = scrape_tiktok(url)
        elif platform == "X / Twitter": scraped = scrape_twitter(url)
        elif platform == "Threads":     scraped = scrape_threads(url)
        elif platform == "YouTube":     scraped = scrape_youtube(url)
        else:
            set_status(page_id, "Error — Unsupported Platform")
            return
    except Exception as e:
        log.error("Scrape error: %s", e)
        set_status(page_id, "Error — Scrape Failed")
        return

    if not scraped:
        set_status(page_id, "Error — Scrape Failed")
        return

    if scraped.get("is_video"):          content_type = "Video"
    elif scraped.get("is_carousel"):     content_type = "Carousel"
    elif scraped.get("image_urls"):      content_type = "Photo"
    else:                                content_type = "Text Post"

    caption           = scraped.get("caption", "")
    media_description = build_media_description(scraped, content_type)
    ai_data           = ai_summarize(platform, content_type, caption, media_description)
    name              = scraped.get("title") or f"{platform} — {datetime.now().strftime('%b %d, %Y')}"

    write_results(page_id, {
        "name": name[:80], "platform": platform, "content_type": content_type,
        "caption": caption, "media_description": media_description,
        "summary": ai_data.get("summary", ""),
        "business_insight": ai_data.get("business_insight", ""),
        "tags": ai_data.get("tags", []),
    })
    log.info("✅ Done: %s", name)


# ──────────────────────────────────────────────
# POLL LOOP
# ──────────────────────────────────────────────

def run():
    log.info("🚀 Content Harvester (SociaVault) polling every %ds…", POLL_INTERVAL_SECONDS)
    while True:
        try:
            pages = get_pending_pages()
            if pages:
                log.info("Found %d pending page(s)", len(pages))
                for page in pages:
                    process_page(page)
            else:
                log.info("Waiting for new pages…")
        except Exception as e:
            log.error("Poll error: %s", e)
        time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    run()
