"""Google Web Stories for History Unsolved.

After a Short is uploaded, the same pictures and narration become a Web Story
(AMP story) on the GitHub Pages site. Everything here is best-effort: any error
is logged and ignored, so the YouTube video is never affected.

build step : save_story_assets(data, work, out)   -> output/story/NN.jpg + output/story.json
upload step: publish_story(out, docs, video_id)   -> docs/stories/<slug>/ + index + sitemap
"""
import datetime as _dt
import hashlib
import html
import json
import re
import shutil
import subprocess
from pathlib import Path

from PIL import Image, ImageFilter, ImageDraw, ImageFont

SITE = "https://rokadmilan1996.github.io/history-unsolved/"
CHANNEL = "https://www.youtube.com/@thehistoryunsolved1"
PUBLISHER = "History Unsolved"
PICKS_LINK = SITE + "#mysteries"
INDEXNOW_KEY = "ff985784eec739e344ede2956439687a"   # public key; the same text is in docs/<key>.txt
MAX_PAGES = 10

AMP_BOILERPLATE = (
    "<style amp-boilerplate>body{-webkit-animation:-amp-start 8s steps(1,end) 0s 1 normal both;"
    "-moz-animation:-amp-start 8s steps(1,end) 0s 1 normal both;-ms-animation:-amp-start 8s "
    "steps(1,end) 0s 1 normal both;animation:-amp-start 8s steps(1,end) 0s 1 normal both}"
    "@-webkit-keyframes -amp-start{from{visibility:hidden}to{visibility:visible}}"
    "@-moz-keyframes -amp-start{from{visibility:hidden}to{visibility:visible}}"
    "@-ms-keyframes -amp-start{from{visibility:hidden}to{visibility:visible}}"
    "@-o-keyframes -amp-start{from{visibility:hidden}to{visibility:visible}}"
    "@keyframes -amp-start{from{visibility:hidden}to{visibility:visible}}</style>"
    "<noscript><style amp-boilerplate>body{-webkit-animation:none;-moz-animation:none;"
    "-ms-animation:none;animation:none}</style></noscript>")

CSS = """
amp-story{font-family:'Helvetica Neue',Arial,sans-serif;color:#fff}
amp-story-page{background:#1a1208}
.space{background:radial-gradient(ellipse at 30% 20%,#6b4a1f 0%,#2a1c0b 45%,#0f0904 100%)}
.shade{background:linear-gradient(to top,rgba(0,0,0,.85) 0%,rgba(0,0,0,.35) 45%,rgba(0,0,0,0) 70%)}
.txt{align-content:end;padding:0 24px 72px}
.txt p{font-size:23px;line-height:1.35;font-weight:600;margin:0;text-shadow:0 2px 6px rgba(0,0,0,.7)}
.top{align-content:start;padding:28px 24px 0}
.top h1{font-size:30px;line-height:1.15;margin:0;font-weight:800;text-shadow:0 2px 8px rgba(0,0,0,.8)}
.brand{font-size:13px;letter-spacing:.06em;opacity:.85;margin:0 0 8px}
.end{align-content:center;text-align:center;padding:0 28px}
.end h2{font-size:28px;line-height:1.2;margin:0 0 14px}
.end p{font-size:18px;line-height:1.4;margin:0;opacity:.9}
.qs{list-style:none;padding:0;margin:0;text-align:left}.qs li{font-size:19px;line-height:1.35;margin:0 0 12px;padding-left:22px;position:relative}.qs li:before{content:"?";position:absolute;left:0;color:#ffd666;font-weight:800}
""".strip()


def _log(*a):
    print("  [web story]", *a, flush=True)


def _cover(src, dst, w=1080, h=1920):
    """Make a sharp 9:16 story picture (1080x1920). Photos that fit are filled edge to edge;
    very wide or tall pictures are shown whole over a dark blurred copy of themselves."""
    im = Image.open(src).convert("RGB")
    sw, sh = im.size
    target = w / h
    if sw / sh > target:
        kept = (sh * target) / sw
    else:
        kept = (sw / target) / sh
    if kept >= 0.30:                       # most photos: fill the whole screen
        if sw / sh > target:
            nw = int(sh * target)
            im = im.crop(((sw - nw) // 2, 0, (sw - nw) // 2 + nw, sh))
        else:
            nh = int(sw / target)
            im = im.crop((0, (sh - nh) // 2, sw, (sh - nh) // 2 + nh))
        out = im.resize((w, h), Image.LANCZOS)
    else:
        sc = max(w / sw, h / sh)
        bg = im.resize((max(w, round(sw * sc)), max(h, round(sh * sc))), Image.LANCZOS)
        l, t = (bg.width - w) // 2, (bg.height - h) // 2
        bg = bg.crop((l, t, l + w, t + h)).filter(ImageFilter.GaussianBlur(40))
        out = Image.blend(bg, Image.new("RGB", (w, h), (0, 0, 0)), 0.5)
        sc = min(w / sw, h * 0.62 / sh)
        fg = im.resize((round(sw * sc), round(sh * sc)), Image.LANCZOS)
        out.paste(fg, ((w - fg.width) // 2, int(h * 0.30 - fg.height / 2) if fg.height < h * 0.6 else int(h * 0.04)))
    out = out.filter(ImageFilter.UnsharpMask(radius=1.5, percent=50, threshold=2))
    out.save(dst, "JPEG", quality=90)


def _too_dark(path):
    """True for an (almost) empty black picture - e.g. a clip that fades in from black.
    Dark star fields are fine: they still have stars (some brightness variation)."""
    from PIL import ImageStat
    st = ImageStat.Stat(Image.open(path).convert("L").resize((64, 64)))
    return st.mean[0] < 3 or (st.mean[0] < 10 and st.stddev[0] < 4)


def _is_title_card(path):
    """True for the plain 'title card' the video uses when no photo fits (one colour + text).
    Such a page looks empty in a story, so it is skipped."""
    from PIL import ImageStat
    im = Image.open(path).convert("RGB").resize((64, 64))
    colours = len(set(im.get_flattened_data() if hasattr(im, "get_flattened_data") else im.getdata()))
    return colours < 1200 and ImageStat.Stat(im.convert("L")).stddev[0] < 30


def _frame(video, dst):
    """Take a bright frame from the clip (some stock clips start black or fade in)."""
    for t in ("2", "4", "1", "6", "0.5"):
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", t, "-i", str(video),
                        "-frames:v", "1", "-q:v", "2", str(dst)], check=True, timeout=60)
        if Path(dst).exists() and Path(dst).stat().st_size > 0 and not _too_dark(dst):
            return
    raise RuntimeError("clip has no bright frame")


def save_story_assets(data, work, out):
    """Called at the end of build() for Shorts: keep one picture + narration per scene."""
    try:
        work, out = Path(work), Path(out)
        sdir = out / "story"
        if sdir.exists():
            shutil.rmtree(sdir)
        sdir.mkdir(parents=True)
        pages, seen = [], set()
        for i, sc in enumerate(data.get("scenes", [])):
            text = (sc.get("text") or "").strip()
            raw, img, vid = (work / f"raw{i:03d}.jpg", work / f"img{i:03d}.jpg",
                             work / f"vid{i:03d}.mp4")
            src = None
            if vid.exists():                       # a moving clip was used in this scene
                tmp = work / f"storyframe{i:03d}.jpg"
                try:
                    _frame(vid, tmp)
                    src = tmp
                except Exception:
                    src = None
            elif raw.exists():                     # the original full-size photo (sharpest)
                src = raw
            elif img.exists():
                src = img
            if src and src != vid and (_too_dark(src) or _is_title_card(src)):
                src = None                         # a black picture is not worth a page
            key = hashlib.md5(src.read_bytes()).hexdigest() if src else None
            if not src or key in seen or len(pages) >= MAX_PAGES:
                if pages and text:                 # no new picture: keep the words, no repeat photo
                    pages[-1]["text"] = (pages[-1]["text"] + " " + text).strip()
                continue
            seen.add(key)
            name = f"{len(pages) + 1:02d}.jpg"
            try:
                _cover(src, sdir / name)
            except Exception as e:
                _log("picture skipped:", e)
                if pages and text:
                    pages[-1]["text"] = (pages[-1]["text"] + " " + text).strip()
                continue
            pages.append({"img": name, "text": text})
        if len(pages) < 4:
            _log("too few pictures, no story this time")
            return
        title = re.sub(r"\s*#\w+", "", data.get("title", "")).strip()
        (out / "story.json").write_text(json.dumps(
            {"title": title, "topic": data.get("topic", ""),
             "question": (data.get("search_question") or "").strip()[:90],
             "related": [str(q).strip()[:90] for q in (data.get("related_questions") or [])
                         if str(q).strip()][:3],
             "pages": pages},
            indent=1, ensure_ascii=False))
        _log(f"assets saved ({len(pages)} pages)")
    except Exception as e:
        _log("assets skipped:", e)


def _slug(text):
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:60].strip("-") or "story"


def _logo(path):
    """Square publisher logo (required by Web Stories), made once."""
    if path.exists():
        return
    im = Image.new("RGB", (192, 192), (8, 12, 38))
    d = ImageDraw.Draw(im)
    for x, y, r in ((40, 40, 2), (150, 30, 2), (160, 150, 3), (30, 160, 2), (100, 20, 1)):
        d.ellipse((x - r, y - r, x + r, y + r), fill=(255, 255, 255))
    try:
        f = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 46)
    except Exception:
        f = ImageFont.load_default()
    d.text((96, 96), "HU", font=f, fill=(255, 214, 102), anchor="mm")
    im.save(path, "PNG")


def _page(pid, img_url, inner_layers, outlink=None):
    link = ""
    if outlink:
        href, label = outlink
        link = (f'<amp-story-page-outlink layout="nodisplay"><a href="{html.escape(href)}">'
                f'{html.escape(label)}</a></amp-story-page-outlink>')
    if img_url:
        bg = (f'<amp-story-grid-layer template="fill"><amp-img src="{img_url}" width="1080" '
              f'height="1920" layout="fill" alt=""></amp-img></amp-story-grid-layer>'
              f'<amp-story-grid-layer template="fill" class="shade"></amp-story-grid-layer>')
    else:
        bg = '<amp-story-grid-layer template="fill" class="space"></amp-story-grid-layer>'
    return f'<amp-story-page id="{pid}">{bg}{inner_layers}{link}</amp-story-page>'


def render_story(story, base_url, video_id):
    title = html.escape(story["title"])
    q = story.get("question") or ""
    head_title = html.escape(f"{q} | {story['title']}" if q else story["title"])[:140]
    pages = story["pages"]
    imgs = [base_url + p["img"] for p in pages]
    video_url = f"https://www.youtube.com/watch?v={video_id}" if video_id else CHANNEL
    out = []
    first = pages[0]
    out.append(_page("cover", imgs[0],
                     '<amp-story-grid-layer template="vertical" class="top">'
                     f'<p class="brand">HISTORY UNSOLVED</p><h1>{title}</h1></amp-story-grid-layer>'
                     '<amp-story-grid-layer template="vertical" class="txt">'
                     f'<p>{html.escape(first["text"])}</p></amp-story-grid-layer>'))
    for n, p in enumerate(pages[1:], start=2):
        out.append(_page(f"p{n}", imgs[n - 1],
                         '<amp-story-grid-layer template="vertical" class="txt">'
                         f'<p>{html.escape(p["text"])}</p></amp-story-grid-layer>'))
    qs = [q for q in [story.get("question")] + story.get("related", []) if q]
    if qs:
        items = "".join(f"<li>{html.escape(q)}</li>" for q in qs[:4])
        out.append(_page("answers", None,
                         '<amp-story-grid-layer template="vertical" class="end">'
                         f'<h2>This story answers</h2><ul class="qs">{items}</ul>'
                         '</amp-story-grid-layer>'))
    out.append(_page("picks", None,
                     '<amp-story-grid-layer template="vertical" class="end">'
                     '<h2>Read the real cases</h2><p>The best books on history\'s strangest unsolved mysteries.</p></amp-story-grid-layer>',
                     outlink=(PICKS_LINK, "See our mystery book picks")))
    out.append(_page("watch", None,
                     '<amp-story-grid-layer template="vertical" class="end">'
                     f'<h2>Watch the full video</h2><p>{title}</p></amp-story-grid-layer>',
                     outlink=(video_url, "Watch on YouTube")))
    canonical = base_url
    extra = " ".join(story.get("related", [])[:2])
    desc = html.escape((pages[0]["text"] + (" " + extra if extra else ""))[:158])
    ld = json.dumps({"@context": "https://schema.org", "@type": "Article", "headline": story["title"],
                     "image": [imgs[0]], "datePublished": story.get("date", ""),
                     "publisher": {"@type": "Organization", "name": PUBLISHER,
                                   "logo": {"@type": "ImageObject",
                                            "url": SITE + "stories/logo.png"}}},
                    ensure_ascii=False)
    return ("<!doctype html><html amp lang=\"en\"><head><meta charset=\"utf-8\">"
            "<script async src=\"https://cdn.ampproject.org/v0.js\"></script>"
            "<script async custom-element=\"amp-story\" "
            "src=\"https://cdn.ampproject.org/v0/amp-story-1.0.js\"></script>"
            f"<title>{head_title}</title><meta name=\"description\" content=\"{desc}\">"
            f"<link rel=\"canonical\" href=\"{canonical}\">"
            "<meta name=\"viewport\" content=\"width=device-width,minimum-scale=1,initial-scale=1\">"
            "<meta name=\"robots\" content=\"max-image-preview:large\">"
            # Open Graph: lets Pinterest, Facebook, WhatsApp etc. find the picture and title
            f"<meta property=\"og:type\" content=\"article\">"
            f"<meta property=\"og:title\" content=\"{title}\">"
            f"<meta property=\"og:description\" content=\"{desc}\">"
            f"<meta property=\"og:url\" content=\"{canonical}\">"
            f"<meta property=\"og:image\" content=\"{imgs[0]}\">"
            "<meta property=\"og:image:width\" content=\"1080\">"
            "<meta property=\"og:image:height\" content=\"1920\">"
            f"<meta name=\"twitter:card\" content=\"summary_large_image\">"
            f"<meta name=\"twitter:image\" content=\"{imgs[0]}\">"
            f"<script type=\"application/ld+json\">{ld}</script>"
            f"{AMP_BOILERPLATE}<style amp-custom>{CSS}</style></head><body>"
            f"<amp-story standalone title=\"{title}\" publisher=\"{PUBLISHER}\" "
            f"publisher-logo-src=\"{SITE}stories/logo.png\" "
            f"poster-portrait-src=\"{imgs[0]}\">"
            "<amp-pixel src=\"https://scamcheckerusa.goatcounter.com/count?p=CANONICAL_PATH&amp;t=TITLE&amp;r=DOCUMENT_REFERRER&amp;rnd=RANDOM\" layout=\"nodisplay\"></amp-pixel>"
            + "".join(out) + "</amp-story></body></html>")


def _write_index(sdir):
    items = []
    for d in sdir.iterdir():
        meta = d / "story.json"
        if d.is_dir() and meta.exists():
            try:
                m = json.loads(meta.read_text())
                items.append((m.get("date", ""), d.name, m.get("title", d.name)))
            except Exception:
                continue
    items.sort(reverse=True)
    cards = "".join(
        f'<a class="c" href="{html.escape(slug)}/"><img src="{html.escape(slug)}/01.jpg" '
        f'alt="" loading="lazy"><span>{html.escape(t)}</span></a>' for _, slug, t in items)
    (sdir / "index.html").write_text(
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<title>History Unsolved - History Stories</title>"
        "<meta name=\"description\" content=\"Short visual history stories: real mysteries, lost treasures and strange discoveries." "\">"
        "<style>body{margin:0;background:#1a1208;color:#fff;font:16px/1.5 Arial,sans-serif}"
        "h1{text-align:center;margin:24px 12px 4px}p.s{text-align:center;opacity:.8;margin:0 12px 20px}"
        ".g{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:12px;"
        "padding:0 12px 32px;max-width:980px;margin:0 auto}.c{color:#fff;text-decoration:none;"
        "background:#30220f;border-radius:12px;overflow:hidden}.c img{width:100%;aspect-ratio:9/16;"
        "object-fit:cover;display:block}.c span{display:block;padding:8px;font-weight:700;font-size:14px}"
        "a.b{color:#ffd666}</style></head><body><h1>🏺 History Stories</h1>"
        f"<p class=\"s\">From <a class=\"b\" href=\"{CHANNEL}\">History Unsolved</a> · "
        f"<a class=\"b\" href=\"{SITE}\">our history picks</a></p>"
        + (f"<div class=\"g\">{cards}</div>" if cards else "<p class=\"s\">The first story arrives with the next Short. Check back soon!</p>") + "</body></html>")
    return items


def _write_feed(sdir, items):
    """RSS feed for Pinterest auto-publish (one Pin per story, newest first)."""
    import email.utils as eu
    entries = []
    for date, slug, title in items[:50]:
        try:
            m = json.loads((sdir / slug / "story.json").read_text())
        except Exception:
            continue
        url = SITE + f"stories/{slug}/"
        img = url + "01.jpg"
        text = (m.get("question") + " " if m.get("question") else "") + m["pages"][0]["text"]
        try:
            pub = eu.format_datetime(_dt.datetime.fromisoformat(date))
        except Exception:
            pub = eu.format_datetime(_dt.datetime.now(_dt.timezone.utc))
        entries.append(
            f"<item><title>{html.escape(title)}</title><link>{url}</link><guid>{url}</guid>"
            f"<pubDate>{pub}</pubDate><description>{html.escape(text[:480])}</description>"
            f'<enclosure url="{img}" type="image/jpeg" length="0"/>'
            f'<media:content url="{img}" medium="image" type="image/jpeg"/></item>')
    (sdir / "feed.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/"><channel>'
        f"<title>History Unsolved - History Stories</title><link>{SITE}stories/</link>"
        "<description>Visual history stories: real mysteries, lost treasures and strange discoveries." "</description><language>en</language>"
        + "".join(entries) + "</channel></rss>\n")


def _write_sitemap(docs, items):
    today = _dt.date.today().isoformat()
    urls = [(SITE, today), (SITE + "stories/", today)]
    urls += [(SITE + f"stories/{slug}/", (date or today)[:10]) for date, slug, _ in items]
    body = "".join(f"<url><loc>{html.escape(u)}</loc><lastmod>{d}</lastmod></url>" for u, d in urls)
    (docs / "sitemap.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{body}</urlset>\n')


def _dest(sdir, title):
    slug = _slug(title)
    dest, n = sdir / slug, 2
    while dest.exists():
        dest = sdir / f"{slug}-{n}"
        n += 1
    return dest


def story_url(out, docs):
    """URL the story will get (same rule as publish_story), or None if no story this time."""
    try:
        sj = Path(out) / "story.json"
        if not sj.exists():
            return None
        title = json.loads(sj.read_text())["title"]
        return SITE + f"stories/{_dest(Path(docs) / 'stories', title).name}/"
    except Exception:
        return None


def _indexnow(urls):
    """Tell Bing (and other IndexNow search engines) about new pages right away.
    Google has no such free API for normal pages; it finds new stories via sitemap.xml."""
    import urllib.request
    body = json.dumps({
        "host": "rokadmilan1996.github.io",
        "key": INDEXNOW_KEY,
        "keyLocation": SITE + INDEXNOW_KEY + ".txt",
        "urlList": urls,
    }).encode()
    req = urllib.request.Request("https://api.indexnow.org/indexnow", data=body,
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            _log("IndexNow:", r.status)
    except Exception as e:
        _log("IndexNow skipped:", e)


def publish_story(out, docs, video_id):
    """Called after a successful YouTube upload. Writes the story into docs/ and stages it
    with git, so the workflow's normal 'Used topic' commit publishes it."""
    try:
        out, docs = Path(out), Path(docs)
        sj = out / "story.json"
        if not sj.exists():
            return
        story = json.loads(sj.read_text())
        story["date"] = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
        story["video_id"] = video_id
        sdir = docs / "stories"
        sdir.mkdir(parents=True, exist_ok=True)
        _logo(sdir / "logo.png")
        dest = _dest(sdir, story["title"])
        dest.mkdir()
        for p in story["pages"]:
            shutil.copyfile(out / "story" / p["img"], dest / p["img"])
        base = SITE + f"stories/{dest.name}/"
        (dest / "index.html").write_text(render_story(story, base, video_id))
        (dest / "story.json").write_text(json.dumps(story, indent=1, ensure_ascii=False))
        items = _write_index(sdir)
        _write_sitemap(docs, items)
        _write_feed(sdir, items)
        subprocess.run(["git", "add", str(sdir), str(docs / "sitemap.xml")], check=False,
                       timeout=60)
        _log("published:", base)
        _indexnow([base, SITE + "stories/", SITE + "sitemap.xml"])
    except Exception as e:
        _log("skipped:", e)
