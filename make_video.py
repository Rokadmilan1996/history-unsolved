#!/usr/bin/env python3
"""
History Unsolved - automatic history-mystery video maker (YouTube only, no Telegram).

One run = one video:
  1. Gemini (free API, Flash-Lite first) writes the script, title, description and tags,
     then a second Gemini pass fact-checks it (disputed or invented claims -> rewritten or dropped)
  2. Pictures: real public-domain / free-licence archive images from Wikimedia Commons first,
     then Pixabay photos, then Gemini images; a plain title card only if everything fails
  3. Edge TTS (free) records the English voiceover with word timings
  4. FFmpeg builds the HD video (slow zoom, big word-by-word captions)
  5. The video is uploaded to YouTube (credits for licensed pictures go in the description)

Usage:
  python make_video.py short    -> one YouTube Short (1080x1920, ~40-55 s)
  python make_video.py long     -> one long video   (1920x1080, ~7-9 min)
  python make_video.py upload   -> upload output/video.mp4 to YouTube
"""

import asyncio
import html
import json
import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path

import requests
from PIL import Image, ImageDraw, ImageFilter, ImageFont

# ----------------------------------------------------------------- settings
ROOT = Path(__file__).resolve().parent
OUT = ROOT / "output"
WORK = ROOT / "work"
HISTORY_FILE = ROOT / "history.json"
MUSIC_FILE = ROOT / "music.mp3"          # optional: add your own royalty-free track

CHANNEL_NAME = os.getenv("CHANNEL_NAME", "History Unsolved")
VOICE = os.getenv("TTS_VOICE", "en-US-ChristopherNeural")   # deep, calm documentary voice
GEMINI_KEY = os.getenv("GEMINI_API_KEY", "").strip()
# Free plan (Dec 2026): Flash-Lite ~500 requests/day per model (fast), Flash only ~20/day and often
# slow to answer. Every draft is fact-checked and rewritten if needed, so Flash-Lite goes first.
GEMINI_MODELS = [m for m in [
    os.getenv("GEMINI_MODEL", "").strip(),
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.8-flash",
    "gemini-flash-latest",
] if m]
GEMINI_IMAGE_MODELS = [m for m in [
    os.getenv("GEMINI_IMAGE_MODEL", "").strip(),
    "gemini-3.1-flash-image",
    "gemini-2.5-flash-image",
] if m]
PIXABAY_KEY = os.getenv("PIXABAY_API_KEY", "").strip()
TEST_MODE = os.getenv("TEST_MODE") == "1"   # offline test: no APIs called
UA = {"User-Agent": "HistoryUnsolvedBot/1.0 (https://github.com/Rokadmilan1996/history-unsolved; "
                    "thehistoryunsolved@gmail.com)"}

FPS = 30
FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
]

PROFILES = {
    "short": dict(W=1080, H=1920, gen_w=768, gen_h=1344, scenes="8 to 10",
                  words="120 to 150", font=88, cap_y=0.81, chunk=3,
                  aspect="vertical 9:16", ratio="9:16"),
    "long": dict(W=1920, H=1080, gen_w=1344, gen_h=768, scenes="45 to 55",
                 words="1100 to 1300", font=64, cap_y=0.84, chunk=4,
                 aspect="horizontal 16:9", ratio="16:9"),
}

IMAGE_STYLE = ("cinematic historical documentary still, realistic, period-accurate clothing and "
               "architecture, moody natural light, film grain, no text, no letters, no watermark")
CAPTION_HIGHLIGHT = (255, 196, 0)   # gold colour for the word being spoken
CREDITS = []                        # attributions for licensed archive pictures used in this video


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=900)
    if r.returncode != 0:
        print(r.stderr[-3000:])
        raise RuntimeError("command failed: " + " ".join(cmd[:4]))
    return r.stdout


# ----------------------------------------------------------------- history
def load_history():
    if HISTORY_FILE.exists():
        try:
            return json.loads(HISTORY_FILE.read_text())
        except Exception:
            pass
    return []


def save_history(items):
    HISTORY_FILE.write_text(json.dumps(items[-1000:], indent=1))



# ----------------------------------------------------------------- 1. script
def gemini(prompt, temperature=0.9, rounds=5):
    """Try every model; if all fail (network drop, short outage, rate limit), wait and try again."""
    for rnd in range(1, rounds + 1):
        try:
            return _gemini_once(prompt, temperature)
        except RuntimeError as e:
            if rnd == rounds:
                raise
            log(f"  {e} - waiting {60 * rnd} s, then trying all models again ({rnd}/{rounds - 1})")
            time.sleep(60 * rnd)


def _gemini_once(prompt, temperature):
    last_err = None
    for model in GEMINI_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        body = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": temperature, "responseMimeType": "application/json"},
        }
        for attempt in range(2):
            try:
                r = requests.post(url, json=body, timeout=75,
                                  headers={"x-goog-api-key": GEMINI_KEY})
                if r.status_code in (400, 403, 404, 429):
                    last_err = f"{model}: {r.status_code} {r.text[:150]}"
                    log("  Gemini", last_err)
                    break                       # quota / not available -> next model now
                if r.status_code in (500, 503):
                    last_err = f"{model}: {r.status_code}"
                    time.sleep(15)
                    continue
                r.raise_for_status()
                text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                text = re.sub(r"^```(json)?|```$", "", text.strip()).strip()
                log("Gemini model used:", model)
                return json.loads(text)
            except (ValueError, KeyError) as e:
                last_err = f"{model}: bad answer {e}"
            except requests.RequestException as e:
                last_err = f"{model}: {type(e).__name__}"
                log("  Gemini", last_err, "- trying the next model")
                break                           # slow / unreachable model -> next model now
    raise RuntimeError("Gemini failed. Last error: " + str(last_err))



def write_script(mode, history):
    """Two different topics at most; each gets up to 3 fact-checked drafts."""
    skip = []
    for _ in range(3):
        try:
            return _write_script(mode, history + skip)
        except FactCheckFailed as e:
            log(str(e), "- trying a different mystery")
            skip.append(e.topic)
    raise RuntimeError("Three topics failed the fact-check - no video this time")


class FactCheckFailed(RuntimeError):
    def __init__(self, topic):
        super().__init__(f"Topic '{topic}' did not pass the fact-check")
        self.topic = topic


_GENERIC = {"the", "a", "an", "of", "and", "in", "on", "at", "to", "with", "that", "who", "this",
            "lost", "mystery", "mysteries", "disappearance", "disappeared", "vanished", "vanishing",
            "unsolved", "unexplained", "strange", "secret", "secrets", "shorts", "incident", "case",
            "story", "truth", "real", "history", "historical", "animal", "animals", "space", "facts",
            "fact", "why", "how", "what", "its", "his", "her", "their", "was", "were", "is", "are",
            "can", "has", "have", "from", "into", "over", "still", "most", "world", "worlds"}


def _key_words(text):
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower())
            if w not in _GENERIC and (len(w) > 2 or w.isdigit())}


def _repeat_of(data, history):
    """Return the earlier topic this draft repeats (e.g. 'flight 19' again), or None."""
    if not isinstance(data, dict):
        return None
    new = _key_words(f"{data.get('topic', '')} {data.get('title', '')}")
    for old in history:
        ok = _key_words(old)
        if ok and len(new & ok) >= min(2, len(ok)):
            return old
    return None



def season_rule():
    """Holiday greeting for the last scene (owner asked 21 Dec 2026). Turns itself off after 1 Jan."""
    import datetime as _dt
    t = _dt.datetime.now(_dt.timezone.utc)
    if t.month == 12 and 14 <= t.day <= 26:
        g = "Merry Christmas!"
    elif (t.month == 12 and t.day >= 27) or (t.month == 1 and t.day <= 1):
        g = "Happy New Year!"
    else:
        return ""
    return (f"- HOLIDAY: in the final scene say '{g}' just before the subscribe line, and make the viewer question "
            f"festive if it fits naturally (for example 'Which one would you want under your tree?'). "
            f"Final scene may be up to 24 words.\n")

def _write_script(mode, history):
    p = PROFILES[mode]
    used = ", ".join(history[-300:]) or "none yet"
    if mode == "short":
        task = (
            "Write ONE YouTube Short about ONE real unsolved (or still debated) mystery of history: "
            "a disappearance, a lost city or treasure, a strange artifact, an undeciphered text, an "
            "unexplained event or an ancient structure. Prefer mysteries that people in the USA and UK "
            "love (American history, shipwrecks, lost expeditions, ancient Egypt, Rome, Vikings, etc.). "
            "WHAT WORKS ON THIS CHANNEL (real data): real people, ships, planes or soldiers who VANISHED "
            "(a judge who stepped into a cab and was never seen again, a battalion that marched into a "
            "cloud, a Navy ship lost with 300 men) and lost treasure (Oak Island). WHAT FAILS: UFO/alien "
            "stories like Roswell, and topics already covered recently. "
            "WHAT VIEWERS SEARCH NOW (YouTube Research, Dec 2026): real archaeological discoveries "
            "(strange burials, bones or objects found in caves, under deserts or in bogs), abandoned "
            "places and ghost towns with a dark true story, myths about the past that new evidence "
            "busted, and 'mysteries that will never be solved'. PREFERRED REAL TOPICS TO CONSIDER NOW: the Phaistos Disc (a clay disc from Crete, 3,000+ years old, its symbols still undeciphered), and the 1622 Spanish treasure fleet wrecked in a hurricane off Florida (what was recovered and what is still missing - framed as a documented wreck, never as a vanishing without trace). Good angle: 'they found X - and "
            "something did not add up'. Use only real, documented finds; never present fringe claims "
            "(lost civilisations hundreds of thousands of years old, giants, aliens) as fact. "
            "FIRST 2 SECONDS (most viewers decide here): scene 1 is ONE punchy statement of max 10 words that names the subject and its single most shocking TRUE fact, e.g. 'In 1872 a ship was found sailing with nobody aboard.'. A statement, not a question; no setup, no 'Did you know'. The first 2 seconds must show the subject on screen already, not a title card.  Scene 2 immediately opens a question that only the last scenes answer. SHORT TITLE: max 50 characters before #Shorts, starts with the subject's name or 'This', one strong verb, a clear curiosity gap that the video itself answers, and it must not repeat the thumbnail text word for word. Best titles here: 'The Judge Who Vanished Into Thin Air', 'The Navy Ship That Vanished With 300 Men', 'The Medieval Book No One Can Read' - use 'The [person/thing] That/Who [shocking verb]...'. Tell what is KNOWN, then what is "
            "still UNEXPLAINED, then the main theories, clearly called theories. Last scene: ask viewers "
            "which theory they believe, then 'Subscribe for more unsolved history!'"
        )
    else:
        task = (
            "Write ONE long YouTube video (about 8 minutes) as a countdown list, for example "
            "'10 Disappearances History Still Can't Explain', '12 Lost Cities Nobody Has Found', "
            "'10 Strange Things Found Deep Inside Caves', '10 Mysteries That Will Never Be Solved', "
            "'10 Abandoned Places With Dark Secrets' or '10 History Myths Busted by New Discoveries' or '5 Ancient Civilizations That Abandoned Their Cities' (real, documented collapses only) "
            "(these themes are what viewers search for now; real, documented cases only). "
            "Strong hook, short intro, then each item (name + 3-4 scenes: what is known, what is "
            "unexplained, the theories), then an outro asking viewers to subscribe and comment."
        )
        task += (
            " LONG-VIDEO RETENTION (people must keep watching): "
            "1) First 30 seconds: open with a short teaser of the most shocking moment of the whole "
            "list (do not say which number it is), then promise a payoff, e.g. 'and number one is the "
            "one nobody can explain'. No channel intro, no 'welcome'; the intro is at most 2 scenes. "
            "2) Order the items from good to BEST - the strongest item is always number 1, at the end. "
            "3) Each item is a mini-story: a hook line, the key facts, then a surprising twist. "
            "4) Between items, one short bridge sentence that teases the next item "
            "('but the next one is even stranger'). "
            "5) About every 45 seconds change the pace: a direct question to the viewer, a vivid "
            "comparison, or 'but here is the crazy part'. "
            "6) Never repeat a fact, never pad, never say goodbye early. Outro at most 2 scenes: a "
            "one-word question for the comments, then the subscribe line. "
            "7) Every fact must be true and checkable; if unsure, leave it out."
        )
    prompt = f"""You are the head writer of the YouTube channel "{CHANNEL_NAME}" (real unsolved mysteries of history for teens and adults in the USA, UK, Canada and Australia).

{task}

RETENTION (very important - viewers swipe away within 2 seconds)
- Scene 1 (max 12 words, the first 3 words must already hook): open with the single most surprising TRUE detail or a direct question, right in the middle of the story. Never start with "Did you know", "Hey guys", "In this video", "Welcome" or the channel name.
- Open a curiosity loop early (for example "but the strangest part came later") and pay it off near the end, so people keep watching.
- Every scene must add a new surprising fact. No filler, no repeating, no slow introductions.
- Final scene: one short, specific question viewers can answer in one or two words (for example "Aliens, weather or human error?" or "Would you touch it - yes or no?"), then the subscribe line (these videos are on YouTube: say 'Subscribe', never 'Follow'). Keep the final scene under 20 words.
- LOOP (Shorts): after the subscribe line, end with 3-7 words that lead straight back into scene 1's first sentence (e.g. scene 1 opens 'This frog breaks its own bones' and the video ends '...because this frog...'), so the replay feels seamless and people watch twice. Never say 'watch again'.
{season_rule()}- Choose topics people already search for and talk about (famous names, places, creatures, events) and tell them from a fresh angle.
- Title: put the most famous name or keyword in it (what people would type in search) plus a curiosity gap - still 100% honest.

STRICT RULES
- Accuracy first. Use only facts that mainstream historians and encyclopedias agree on: real names, real places, real dates. Never invent quotes, numbers, names or events. If a detail is uncertain, say "historians believe" or leave it out. Theories must be presented as theories, never as facts. No conspiracy claims presented as true, no politics, no graphic violence. Only REAL, documented events: never use stories that historians consider hoaxes, fabrications or later inventions (for example the Anjikuni Lake village, the Philadelphia Experiment); check every place, date and name.
- Simple, gripping American English, like a documentary narrator. Short sentences. Total narration: {p['words']} words.
- {p['scenes']} scenes. Each scene: narration of 1-2 sentences (max 30 words). Build suspense: hook, the known facts with vivid real details, the strange clues, the theories, an open ending.
- For EVERY scene give:
  * "search": 2-5 words to find a REAL historical picture of exactly this on Wikimedia Commons (a painting, old photograph, map, artifact, document or the real place), e.g. "Roanoke Colony Croatoan", "Mary Celeste ship painting", "Voynich manuscript page".
  * "image_prompt": a {p['aspect']} picture description for an AI image if no real picture is found: the real place, people in period-accurate clothing, objects, mood. Never ask for text in the image.
  Every scene must show something different (map, place, object, person, ship, document...).
- Do NOT repeat these already-used topics: {used}
- Title: gripping, curiosity-driven, max 70 characters, honest (no false claims){', end it with #Shorts' if mode == 'short' else ''}.
- Description: 2-3 engaging sentences, a line "Sources: <2-3 well-known reference works or encyclopedia articles on this topic>", a subscribe line, then 5 relevant hashtags.
- Tags: 15 relevant search tags.
- search_question: the exact question a curious person would type into Google about this topic (max 60 characters, e.g. 'What happened to the Roanoke colony?').
- related_questions: 2-3 other short questions people search that THIS script really answers (each max 60 characters).
- THUMBNAIL: thumb_text = 2 to 4 gripping words in CAPITALS that are TRUE to the video (e.g. "THEY VANISHED", "NEVER DECODED"). thumb_search = 2-5 words for the single most striking real picture of this mystery. thumb_prompt = one dramatic picture description of it.

Return ONLY valid JSON in this exact shape:
{{
  "topic": "short unique topic name, e.g. 'roanoke lost colony'",
  "title": "...",
  "description": "...",
  "search_question": "...",
  "related_questions": ["...", "..."],
  "tags": ["...", "..."],
  "thumb_text": "2-4 WORDS",
  "thumb_search": "...",
  "thumb_prompt": "...",
  "scenes": [{{"text": "narration", "search": "...", "image_prompt": "..."}}]
}}"""
    data = gemini(prompt)
    _rejected = []
    for _rep in range(5):                 # never make the same topic twice
        same = _repeat_of(data, history)
        if not same:
            break
        log(f"Topic repeats an earlier video ('{same}') - asking for a different one")
        _rejected.append(same)
        data = gemini(prompt + "\n\nIMPORTANT: these were ALREADY covered: "
                      + "; ".join(f"'{x}'" for x in _rejected) + ". Pick a completely "
                      "different subject (not a variation of these) that is not in the used list.")
    else:
        if _repeat_of(data, history):
            log("Gemini kept repeating old topics"); raise FactCheckFailed((data or {}).get("topic") or "repeat")
    data = ensure_length(data, prompt, p)
    for attempt in range(3):
        if not isinstance(data, dict):
            data = {}
        scenes = [s for s in data.get("scenes", [])
                  if isinstance(s, dict) and s.get("text") and s.get("image_prompt")]
        if len(scenes) < 4:
            if attempt > 0:      # a broken re-draft: try the next topic instead of crashing
                log("Re-draft came back broken, trying another topic")
                raise FactCheckFailed(data.get("topic") or data.get("title", "?"))
            raise RuntimeError("Script too short, Gemini answer: " + json.dumps(data)[:500])
        data["scenes"] = scenes
        problems = fact_check(data)
        if not problems:
            log("Fact-check: OK")
            return data
        log("Fact-check found problems:", problems)
        if attempt == 2:
            break
        data = gemini(prompt + "\n\nKeep the SAME mystery. Your previous draft had these accuracy "
                      "problems - fix exactly these (correct the claim, or remove it if unsure; mark "
                      "theories as theories) and change nothing else that is correct:\n- "
                      + "\n- ".join(problems) + "\n\nPrevious draft:\n" + json.dumps(data))
    raise FactCheckFailed(data.get("topic") or data.get("title", "?"))


def narration_words(data):
    return sum(len(str(s.get("text", "")).split()) for s in data.get("scenes", [])
               if isinstance(s, dict))


def ensure_length(data, prompt, p):
    """Flash-Lite often writes too little. If the draft is clearly shorter than asked, ask once
    for a longer version of the same topic (keeps Shorts around 60-70 s)."""
    want = int(p["words"].split()[0])
    have = narration_words(data)
    if have >= want * 0.85:
        return data
    log(f"Script has {have} words, wanted {p['words']} - asking for a longer version")
    tries = 3 if want >= 600 else 1           # long videos: a 2-minute "long" video is not OK
    best = data
    for _ in range(tries):
        have = narration_words(best)
        try:
            longer = gemini(prompt + f"\n\nYour previous draft (below) has only {have} words of narration. "
                            f"Rewrite it about the SAME topic with {p['words']} words: add scenes with more "
                            f"real, vivid details. Keep every fact accurate.\n\nPrevious draft:\n"
                            + json.dumps(best))
            if (isinstance(longer, dict) and narration_words(longer) > have
                    and len(longer.get("scenes", [])) >= 4):
                log(f"  longer draft: {narration_words(longer)} words")
                best = longer
        except Exception as e:
            log("  could not get a longer draft:", e)
        if narration_words(best) >= want * 0.85:
            break
    return best


def fact_check(data):
    """Second, strict Gemini pass. Returns a list of MAJOR problems (empty = OK).
    Minor wording or precision notes are logged but do not stop the video."""
    narration = "\n".join(s["text"] for s in data["scenes"])
    prompt = f"""You are a careful history fact-checker for a documentary channel.

Check this narration and title. Report a problem ONLY if you are confident it is real:
- MAJOR: a statement presented as fact that is false or invented, a wrong name/date/place/number,
  or a theory/legend presented as proven fact.
- MINOR: anything else (slightly vague wording, missing context, simplification, spelling style).
Do not report claims that are correctly marked as theories, legends or "historians believe".
Do not report a problem if the text already says the correct thing.
Ignore the friendly closing line (a holiday greeting such as "Merry Christmas!" or "Happy New Year!", a question to viewers, "Subscribe"): it is not a factual claim and is never a problem.
Always MAJOR: a hoax, myth or debunked story told as if it really happened; a wrong place or country;
a wrong person; anything that is "actually" different from what the narration says.

TITLE: {data.get('title', '')}
NARRATION:
{narration}

Return ONLY JSON: {{"problems": [{{"severity": "MAJOR" or "MINOR", "issue": "short description"}}]}}
(empty list if all is fine)."""
    try:
        res = gemini(prompt, temperature=0.0)
    except Exception as e:
        log("  fact-check unavailable:", e)
        return ["fact-check could not run"]
    major = []
    if isinstance(res, dict):
        items = res.get("problems", [])
    elif isinstance(res, list):          # the model sometimes returns the list directly
        items = res
    else:
        return ["fact-check answer could not be read"]
    for x in items:
        if isinstance(x, dict):
            sev, issue = str(x.get("severity", "")).upper(), str(x.get("issue", "")).strip()
        else:
            sev, issue = "MAJOR", str(x).strip()
        if not issue:
            continue
        low = issue.lower()
        # Safer rule: every note blocks the video UNLESS it is clearly only about style.
        style_only = any(w in low for w in (
            "vague", "wording", "phrasing", "simplif", "style", "spelling", "grammar",
            "could be clearer", "more precise", "nitpick", "slightly", "tone"))
        serious = not style_only or any(w in low for w in (
            "hoax", "myth", "false", "incorrect", "wrong", "inaccurate", "not true", "actually",
            "understatement", "overstatement", "exaggerat", "outdated", "not "))
        if sev.startswith("MAJOR") or serious:       # the checker sometimes calls real errors "minor"
            major.append(issue)
        else:
            log("  fact-check note (minor, ignored):", issue[:160])
    return major


def fake_script(mode):
    n = 6 if mode == "short" else 12
    return {
        "topic": f"test topic {random.randint(1, 9999)}",
        "title": "Test: The Colony That Vanished Without a Trace #Shorts",
        "description": "Test description.\nSubscribe for more!\n#history #mystery",
        "tags": ["history mystery", "roanoke"],
        "thumb_text": "THEY ALL VANISHED",
        "thumb_search": "Roanoke Colony",
        "thumb_prompt": "an abandoned colonial settlement",
        "scenes": [{"text": f"Scene number {i + 1}. In 1590 the Roanoke colonists were gone, "
                            f"leaving one carved word behind.", "search": "Roanoke",
                    "image_prompt": "abandoned fort"} for i in range(n)],
    }

# ----------------------------------------------------------------- AI images (backup)
GEMINI_IMAGE_OFF = False   # set to True after a "no quota" answer, so we stop asking


def gemini_image(full, path, ratio):
    """Gemini native image generation ("Nano Banana") with the GEMINI_API_KEY.
    Needs billing turned on in Google AI Studio (the free tier has no image quota)."""
    global GEMINI_IMAGE_OFF
    import base64
    if GEMINI_IMAGE_OFF:
        return False
    quota_fails = 0
    for model in GEMINI_IMAGE_MODELS:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        use_cfg = True
        for attempt in range(3):
            gen_cfg = {"responseModalities": ["TEXT", "IMAGE"]}
            if use_cfg:
                gen_cfg["imageConfig"] = {"aspectRatio": ratio}
            body = {"contents": [{"parts": [{"text": f"Generate an image ({ratio}): {full}"}]}],
                    "generationConfig": gen_cfg}
            try:
                r = requests.post(url, json=body, timeout=180,
                                  headers={"x-goog-api-key": GEMINI_KEY})
                if r.status_code == 400 and use_cfg:
                    use_cfg = False             # older model: retry without imageConfig
                    continue
                if r.status_code in (400, 403, 404):
                    log(f"  gemini-image {model}: {r.status_code} {r.text[:200]}")
                    break                       # model not available -> next model
                if r.status_code == 429:
                    log(f"  gemini-image {model}: 429 quota/rate limit {r.text[:150]}")
                    if ("PerDay" in r.text or "limit: 0" in r.text
                            or "exceeded your current quota" in r.text):
                        quota_fails += 1
                        break                   # quota gone -> next model
                    time.sleep(25 * (attempt + 1))
                    continue
                if r.status_code >= 500:
                    time.sleep(10)
                    continue
                r.raise_for_status()
                parts = r.json()["candidates"][0]["content"]["parts"]
                for part in parts:
                    blob = part.get("inlineData") or part.get("inline_data")
                    if blob and blob.get("data"):
                        path.write_bytes(base64.b64decode(blob["data"]))
                        Image.open(path).verify()
                        log(f"  image by {model}")
                        return True
                log(f"  gemini-image {model}: no image in answer, retrying")
            except Exception as e:
                log(f"  gemini-image {model} error {e}")
                time.sleep(5)
    if quota_fails == len(GEMINI_IMAGE_MODELS):
        GEMINI_IMAGE_OFF = True
        log("  Gemini images: no quota on this key (turn on billing in AI Studio). "
            "Using archive pictures and photos instead.")
    return False



# ----------------------------------------------------------------- 2. pictures
FREE_LICENCE = re.compile(r"public domain|^pd\b|pd-|cc0|cc[ -]by(-sa)?[ -]\d", re.I)
NEEDS_CREDIT = re.compile(r"cc[ -]by", re.I)


def _plain(htmltext):
    return html.unescape(re.sub(r"<[^>]+>", "", htmltext or "")).strip()


STOP = {"the", "a", "an", "of", "and", "in", "on", "at", "to", "for", "with", "from", "by",
        "painting", "photo", "photograph", "map", "old", "image", "picture", "drawing", "illustration"}


def _keywords(text):
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2 and w not in STOP}


def commons_image(query, path, avoid, topic=""):
    """A real archive picture from Wikimedia Commons with a free licence (public domain, CC0,
    CC BY, CC BY-SA). Credits for CC BY / BY-SA pictures are collected for the description."""
    if not query:
        return False
    params = {"action": "query", "format": "json", "generator": "search",
              "gsrsearch": f"{query} filetype:bitmap", "gsrnamespace": 6, "gsrlimit": 12,
              "prop": "imageinfo", "iiprop": "url|size|mime|extmetadata", "iiurlwidth": 1600}
    try:
        r = requests.get("https://commons.wikimedia.org/w/api.php", params=params, headers=UA,
                         timeout=40)
        pages = sorted((r.json().get("query") or {}).get("pages", {}).values(),
                       key=lambda pg: pg.get("index", 99))
    except Exception as e:
        log("  commons search error", e)
        return False
    for pg in pages:
        info = (pg.get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata") or {}
        lic = _plain((meta.get("LicenseShortName") or {}).get("value", ""))
        url = info.get("thumburl") or info.get("url")
        title = pg.get("title", "")
        # the file name must really be about the search (e.g. not a baseball player called Briggs)
        want, have, about = _keywords(query), _keywords(title), _keywords(topic)
        if len(want & have) < min(2, len(want)):
            continue
        if about and not (about & have) and len(want & have) < 3:
            continue                    # generic match (e.g. "personal items") from another story
        if (not url or title in avoid or info.get("mime") not in ("image/jpeg", "image/png")
                or info.get("width", 0) < 500 or info.get("height", 0) < 400
                or not FREE_LICENCE.search(lic)):
            continue
        try:
            img = requests.get(url, headers=UA, timeout=60)
            if img.status_code != 200:
                continue
            path.write_bytes(img.content)
            Image.open(path).verify()
        except Exception:
            continue
        avoid.add(title)
        if NEEDS_CREDIT.search(lic):
            artist = _plain((meta.get("Artist") or {}).get("value", ""))[:80] or "unknown author"
            CREDITS.append(f"{title.replace('File:', '')} — {artist} ({lic}), via Wikimedia Commons")
        log(f"  archive picture: {title} [{lic}]")
        return "archive"
    return False


PX_BAD_TAGS = {"programming", "html", "javascript", "laptop", "smartphone", "selfie", "fashion",
               "model", "business", "office", "website", "cartoon", "illustration", "render",
               "eiffel", "toy", "logo", "stolperstein", "stolpersteine", "holocaust", "memorial", "grave",
               "gravestone", "tombstone", "cemetery", "funeral", "coffin", "corpse", "blood",
               # fantasy art and modern scenes that do not show the real place (16 Dec, Pharos video)
               "fantasy", "surreal", "manipulation", "photomontage", "dream", "fairytale", "fairy",
               "car", "mirror", "traffic", "highway", "vehicle"}


MUST_WORDS = {"winter", "snow", "snowy", "ice", "frozen", "desert", "night", "underwater",
              "jungle", "ocean", "sea", "storm", "fire", "ship", "plane", "aircraft"}


def pixabay_image(query, path, avoid):
    if not (PIXABAY_KEY and query):
        return False
    try:
        r = requests.get("https://pixabay.com/api/", timeout=40, params={
            "key": PIXABAY_KEY, "q": query[:100], "image_type": "photo", "safesearch": "true",
            "per_page": 20, "min_width": 1280, "min_height": 1280, "order": "popular"})
        hits = r.json().get("hits", [])
    except Exception as e:
        log("  pixabay error", e)
        return False
    want = _keywords(query)
    for h in hits:
        url = h.get("fullHDURL") or h.get("imageURL") or h.get("largeImageURL")
        if not url or url in avoid:
            continue
        # the photo's tags must really be about the search (no Eiffel Tower for an 'iron
        # lockbox', no laptop code or modern people in a history/space story)
        tags = _keywords(h.get("tags", ""))
        if len(want & tags) < min(2, len(want)) or tags & PX_BAD_TAGS:
            continue
        if (want & MUST_WORDS) - tags:   # 'winter mountains' must not show a green summer meadow
            continue
        try:
            img = requests.get(url, timeout=60)
            path.write_bytes(img.content)
            Image.open(path).verify()
            if min(Image.open(path).size) < 720:          # HD only: skip small pictures
                continue
        except Exception:
            continue
        avoid.add(url)
        log(f"  pixabay photo for '{query}'")
        return "photo"
    return False


def get_image(scene, path, p, seed, avoid, topic=""):
    """Real archive picture -> Pixabay photo -> Gemini image. Returns the kind found, or False."""
    q = (scene.get("search") or "").strip()
    tries = [q]
    if topic and not (_keywords(topic) & _keywords(q)):
        tries.append(f"{topic} {q}")
    for query in tries:
        kind = commons_image(query, path, avoid, topic)
        if kind:
            return kind
    for query in [q, " ".join(q.split()[:2])]:
        kind = pixabay_image(query, path, avoid)
        if kind:
            return kind
    if GEMINI_KEY and gemini_image(f"{scene['image_prompt']}, {IMAGE_STYLE}", path, p["ratio"]):
        return "ai"
    return False


def title_card(path, W, H, text):
    """Last resort: a dark parchment card with the topic, so a video is never stopped."""
    img = Image.new("RGB", (W, H), (28, 22, 16))
    d = ImageDraw.Draw(img)
    for y in range(H):
        v = int(28 + 30 * (1 - abs(y - H / 2) / (H / 2)))
        d.line([(0, y), (W, y)], fill=(v, int(v * 0.8), int(v * 0.55)))
    font = load_font(int(min(W, H) * 0.07))
    words, lines, cur = text.upper().split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if d.textlength(t, font=font) <= W * 0.8:
            cur = t
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    lh = int(font.size * 1.3)
    y = (H - lh * len(lines)) // 2
    for line in lines:
        d.text(((W - d.textlength(line, font=font)) / 2, y), line, font=font,
               fill=CAPTION_HIGHLIGHT, stroke_width=4, stroke_fill=(0, 0, 0))
        y += lh
    img.save(path, quality=95)


def fit_contain_blur(src, W, H, dst):
    """Show the WHOLE archive picture (maps, paintings, documents) on a blurred copy of itself."""
    img = Image.open(src).convert("RGB")
    bg_scale = max(W / img.width, H / img.height)
    bg = img.resize((round(img.width * bg_scale), round(img.height * bg_scale)), Image.LANCZOS)
    left, top = (bg.width - W) // 2, (bg.height - H) // 2
    bg = bg.crop((left, top, left + W, top + H)).filter(ImageFilter.GaussianBlur(40))
    bg = Image.blend(bg, Image.new("RGB", (W, H), (0, 0, 0)), 0.45)
    fg_scale = min(W * 0.96 / img.width, H * 0.80 / img.height)
    fg = img.resize((round(img.width * fg_scale), round(img.height * fg_scale)), Image.LANCZOS)
    fg = fg.filter(ImageFilter.UnsharpMask(radius=2, percent=60, threshold=2))
    y = int(H * 0.40 - fg.height / 2) if H > W else (H - fg.height) // 2
    bg.paste(fg, ((W - fg.width) // 2, max(0, y)))
    bg.save(dst, quality=95)


def fit_feature(src, W, H, dst):
    """Archive picture shown BIG in a frame over a dark blurred copy of itself (vertical video):
    filled edge to edge when little is lost by cropping, otherwise shown whole."""
    img = Image.open(src).convert("RGB")
    bg_scale = max(W / img.width, H / img.height)
    bg = img.resize((round(img.width * bg_scale), round(img.height * bg_scale)), Image.LANCZOS)
    left, top = (bg.width - W) // 2, (bg.height - H) // 2
    bg = bg.crop((left, top, left + W, top + H)).filter(ImageFilter.GaussianBlur(45))
    bg = Image.blend(bg, Image.new("RGB", (W, H), (0, 0, 0)), 0.55)
    bw, bh = W, int(H * 0.64)                       # the picture frame: full width, 64% height
    cover = max(bw / img.width, bh / img.height)
    kept = (bw * bh) / (img.width * cover * img.height * cover)
    if kept >= 0.62:                                # crop keeps most of the picture -> fill the frame
        fg = img.resize((round(img.width * cover), round(img.height * cover)), Image.LANCZOS)
        l, t = (fg.width - bw) // 2, (fg.height - bh) // 2
        fg = fg.crop((l, t, l + bw, t + bh))
    else:                                           # maps, documents: show the whole picture
        sc = min(bw / img.width, bh / img.height)
        fg = img.resize((round(img.width * sc), round(img.height * sc)), Image.LANCZOS)
    fg = fg.filter(ImageFilter.UnsharpMask(radius=2, percent=70, threshold=2))
    y = int(H * 0.09) + (bh - fg.height) // 2
    bg.paste(fg, ((W - fg.width) // 2, y))
    bg.save(dst, quality=95)


def place_picture(raw, kind, W, H, dst):
    """Archive pictures: big framed picture in vertical videos, whole picture in wide videos
    when the shape is very different; photos and AI pictures fill the screen."""
    with Image.open(raw) as im:
        ratio = im.width / im.height
    if kind == "archive" and H > W:
        fit_feature(raw, W, H, dst)
    elif kind == "archive" and abs(ratio - W / H) > 0.35:
        fit_contain_blur(raw, W, H, dst)
    else:
        fit_cover(raw, W, H, dst)


def fake_image(path, w, h, i):
    colors = [(46, 125, 50), (255, 160, 0), (2, 119, 189), (142, 36, 170), (216, 67, 21)]
    c = colors[i % len(colors)]
    img = Image.new("RGB", (w, h), c)
    d = ImageDraw.Draw(img)
    for k in range(0, max(w, h), 60):
        d.line([(k, 0), (0, k)], fill=tuple(min(255, x + 40) for x in c), width=8)
    d.ellipse([w * .3, h * .3, w * .7, h * .55], fill=(255, 255, 255))
    img.save(path)


def fit_cover(src, W, H, dst):
    img = Image.open(src).convert("RGB")
    scale = max(W / img.width, H / img.height)
    img = img.resize((round(img.width * scale), round(img.height * scale)), Image.LANCZOS)
    left, top = (img.width - W) // 2, (img.height - H) // 2
    img = img.crop((left, top, left + W, top + H))
    img = img.filter(ImageFilter.UnsharpMask(radius=2, percent=60, threshold=2))
    img.save(dst, quality=95)




# ----------------------------------------------------------------- captions
def load_font(size):
    for f in FONT_PATHS:
        if os.path.exists(f):
            return ImageFont.truetype(f, size)
    return ImageFont.load_default()


def caption_png(text, W, H, p, dst, show_brand):
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    font = load_font(p["font"])
    max_w = W * 0.86
    # wrap words to width
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if d.textlength(t, font=font) <= max_w:
            cur = t
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    lh = int(p["font"] * 1.25)
    block_h = lh * len(lines)
    y0 = int(H * p["cap_y"] - block_h / 2)
    y0 = max(20, min(y0, H - block_h - 40))
    pad = 28
    widest = max(d.textlength(l, font=font) for l in lines)
    d.rounded_rectangle([(W - widest) / 2 - pad, y0 - pad, (W + widest) / 2 + pad,
                         y0 + block_h + pad * 0.6], radius=30, fill=(0, 0, 0, 120))
    for i, line in enumerate(lines):
        tw = d.textlength(line, font=font)
        d.text(((W - tw) / 2, y0 + i * lh), line, font=font, fill=(255, 255, 255),
               stroke_width=5, stroke_fill=(0, 0, 0))
    if show_brand:
        draw_brand(d, W, H, p)
    img.save(dst)


def draw_brand(d, W, H, p):
    bf = load_font(int(p["font"] * 0.45))
    bw = d.textlength(CHANNEL_NAME, font=bf)
    by = int(H * 0.07) if W < H else int(H * 0.05)
    d.text(((W - bw) / 2, by), CHANNEL_NAME, font=bf, fill=CAPTION_HIGHLIGHT,
           stroke_width=4, stroke_fill=(0, 0, 0))


def chunk_png(words, active, W, H, p, dst, show_brand):
    """Short TikTok-style caption: 2-4 big words in the lower part of the screen,
    the word being spoken in yellow, no dark box."""
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    size = p["font"]
    words = [w.upper() for w in words]
    max_w = W * 0.88
    # shrink the font if one word is too wide
    font = load_font(size)
    while size > 40 and max(d.textlength(w, font=font) for w in words) > max_w:
        size -= 4
        font = load_font(size)
    space = d.textlength(" ", font=font)
    # wrap into lines (normally 1 line, max 2)
    lines, cur = [], []
    for i, w in enumerate(words):
        test = " ".join(words[j] for j in cur + [i])
        if cur and d.textlength(test, font=font) > max_w:
            lines.append(cur)
            cur = [i]
        else:
            cur.append(i)
    if cur:
        lines.append(cur)
    lh = int(size * 1.2)
    y0 = int(H * p["cap_y"] - lh * len(lines) / 2)
    stroke = max(6, size // 9)
    for li, idxs in enumerate(lines):
        line_w = sum(d.textlength(words[i], font=font) for i in idxs) + space * (len(idxs) - 1)
        x = (W - line_w) / 2
        y = y0 + li * lh
        for i in idxs:
            colour = CAPTION_HIGHLIGHT if i == active else (255, 255, 255)
            # soft shadow, then thick black outline
            d.text((x + 5, y + 7), words[i], font=font, fill=(0, 0, 0, 150))
            d.text((x, y), words[i], font=font, fill=colour,
                   stroke_width=stroke, stroke_fill=(0, 0, 0))
            x += d.textlength(words[i], font=font) + space
    if show_brand:
        draw_brand(d, W, H, p)
    img.save(dst)


def caption_track(text, timings, total, W, H, p, prefix, show_brand):
    """Make one PNG per spoken word. Returns [(png, start, end)]."""
    words = text.split()
    if len(timings) != len(words):
        # word timings missing / do not match -> spread words over the audio
        weights = [len(w) + 2 for w in words]
        t, step, timings = 0.15, (total - 0.3) / sum(weights), []
        for wt in weights:
            timings.append((t, t + wt * step))
            t += wt * step
    n = p.get("chunk", 3)
    out = []
    for c in range(0, len(words), n):
        group = words[c:c + n]
        for k in range(len(group)):
            i = c + k
            start = 0.0 if i == 0 else timings[i][0]
            end = timings[i + 1][0] if i + 1 < len(words) else total
            png = WORK / f"{prefix}_{i:03d}.png"
            chunk_png(group, k, W, H, p, png, show_brand)
            out.append((png, start, max(end, start + 0.05)))
    return out


# ----------------------------------------------------------------- thumbnail
THUMB_FONT_URL = "https://github.com/google/fonts/raw/main/ofl/anton/Anton-Regular.ttf"


def thumb_font(size):
    """Anton = the heavy condensed font most big YouTube thumbnails use.
    Downloaded once (free Google Font); falls back to DejaVu Bold."""
    local = ROOT / "fonts" / "Anton-Regular.ttf"
    for f in [local, Path("/usr/share/fonts/truetype/google-fonts/ofl/anton/Anton-Regular.ttf")]:
        if f.exists():
            return ImageFont.truetype(str(f), size)
    if not TEST_MODE:
        try:
            r = requests.get(THUMB_FONT_URL, timeout=60)
            if r.status_code == 200 and len(r.content) > 10000:
                local.parent.mkdir(exist_ok=True)
                local.write_bytes(r.content)
                return ImageFont.truetype(str(local), size)
        except Exception as e:
            log("  font download failed", e)
    return load_font(int(size * 0.8))


def _text_layer(text, font, fill, box=None, pad=(34, 14), stroke=0, shadow=True):
    """One line of thumbnail text on its own transparent layer (optionally on a coloured box)."""
    tmp = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    l, t, r, b = tmp.textbbox((0, 0), text, font=font, stroke_width=stroke)
    w, h = r - l, b - t
    px, py = pad if box else (stroke + 12, stroke + 12)
    layer = Image.new("RGBA", (w + px * 2 + 20, h + py * 2 + 20), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    if box:
        d.rectangle([10 + 8, 10 + 10, 10 + w + px * 2 + 8, 10 + h + py * 2 + 10], fill=(0, 0, 0, 140))
        d.rectangle([10, 10, 10 + w + px * 2, 10 + h + py * 2], fill=box)
    elif shadow:
        d.text((10 + px - l + 7, 10 + py - t + 9), text, font=font, fill=(0, 0, 0, 200),
               stroke_width=stroke, stroke_fill=(0, 0, 0, 200))
    d.text((10 + px - l, 10 + py - t), text, font=font, fill=fill,
           stroke_width=stroke, stroke_fill=(0, 0, 0))
    return layer


def _split_lines(words, max_lines=3):
    if len(words) <= 2:
        return [" ".join(words)]
    if len(words) == 3:
        return [" ".join(words[:1]), " ".join(words[1:])] if len(words[0]) > 4 \
            else [" ".join(words[:2]), words[2]]
    if len(words) == 4:
        return [" ".join(words[:2]), " ".join(words[2:])]
    return [" ".join(words[:2]), " ".join(words[2:4]), " ".join(words[4:])][:max_lines]


def _thumb_extras(img, data, W, H):
    """Long videos: a red arrow from the words to the subject, and for list videos
    ("7 Animals...", "10 Stars...") a big number badge - both raise click-through."""
    import math
    d = ImageDraw.Draw(img)
    x0, y0, x1, y1 = W * 0.555, H * 0.66, W * 0.70, H * 0.52
    ang = math.atan2(y1 - y0, x1 - x0)
    def pt(dx, dy):
        return (x0 + dx * math.cos(ang) - dy * math.sin(ang), y0 + dx * math.sin(ang) + dy * math.cos(ang))
    L = math.hypot(x1 - x0, y1 - y0)
    shaft, head = 16, 42
    poly = [pt(0, -shaft), pt(L - head, -shaft), pt(L - head, -head), pt(L, 0),
            pt(L - head, head), pt(L - head, shaft), pt(0, shaft)]
    d.polygon([(x + 5, y + 6) for x, y in poly], fill=(0, 0, 0, 150))
    d.polygon(poly, fill=(235, 30, 35, 255), outline=(255, 255, 255, 255), width=5)
    m = re.match(r"\s*(\d{1,2})\b", data.get("title", ""))
    if m:
        r, cx, cy = 74, 104, 100
        d.ellipse([cx - r + 5, cy - r + 7, cx + r + 5, cy + r + 7], fill=(0, 0, 0, 150))
        d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(235, 30, 35, 255), outline=(255, 255, 255, 255), width=6)
        f = thumb_font(120 if len(m.group(1)) == 1 else 96)
        d.text((cx, cy + 4), m.group(1), font=f, fill=(255, 255, 255), anchor="mm",
               stroke_width=3, stroke_fill=(0, 0, 0))


def make_thumbnail(data, mode, fallback_img, seed):
    """Professional thumbnail:
       - a real archive picture (or photo / AI image) for the mystery
       - cinematic colour grade + dark gradient behind the text
       - huge Anton font, last line on a tilted yellow box (the 'punch' words)."""
    from PIL import ImageEnhance
    short = mode == "short"
    W, H = (1080, 1920) if short else (1280, 720)
    p = PROFILES[mode]
    raw = WORK / "thumb_raw.jpg"
    scene = {"search": data.get("thumb_search") or data["scenes"][0].get("search", ""),
             "image_prompt": data.get("thumb_prompt") or data["scenes"][0]["image_prompt"]}
    if TEST_MODE:
        fake_image(raw, p["gen_w"], p["gen_h"], 3)
        ok = True
    else:
        # AI picture of the exact moment first (matches the story); stock/archive photos are the fallback
        ok = False
        if GEMINI_KEY and gemini_image(f"{scene['image_prompt']}, {IMAGE_STYLE}, absolutely no text, no letters, no words, no numbers, no signs, no captions", raw, p["ratio"]):
            ok = "ai"
        else:
            ok = get_image(scene, raw, p, seed, avoid=set(), topic=data.get("topic", ""))
    base = WORK / "thumb_base.jpg"
    fit_cover(raw if ok else fallback_img, W, H, base)
    img = Image.open(base).convert("RGB")
    if not short:
        # long-video thumbnail: zoom in toward the right side so the subject is bigger
        # (subjects looked small on phones), and lift the brightness a little
        zw, zh = int(W * 0.84), int(H * 0.84)
        img = img.crop((W - zw, (H - zh) // 2, W, (H - zh) // 2 + zh)).resize((W, H), Image.LANCZOS)
        img = ImageEnhance.Brightness(img).enhance(1.08)

    # cinematic grade: punchy colour, contrast, a little warmth, sharp
    img = ImageEnhance.Color(img).enhance(1.35)
    img = ImageEnhance.Contrast(img).enhance(1.18)
    r_, g_, b_ = img.split()
    img = Image.merge("RGB", (r_.point(lambda v: min(255, int(v * 1.05))), g_,
                              b_.point(lambda v: int(v * 0.95))))
    img = img.filter(ImageFilter.UnsharpMask(radius=3, percent=90, threshold=2))

    # dark gradient where the text goes + soft vignette
    grad = Image.new("L", (W, H), 0)
    gd = ImageDraw.Draw(grad)
    if short:
        for y in range(int(H * 0.45)):
            gd.line([(0, y), (W, y)], fill=int(215 * (1 - y / (H * 0.45)) ** 1.3))
    else:
        for x in range(int(W * 0.62)):
            gd.line([(x, 0), (x, H)], fill=int(225 * (1 - x / (W * 0.62)) ** 1.2))
    img = Image.composite(Image.new("RGB", (W, H), (0, 0, 0)), img, grad)
    vig = Image.new("L", (W, H), 0)
    ImageDraw.Draw(vig).ellipse([-W * 0.2, -H * 0.12, W * 1.2, H * 1.12], fill=255)
    vig = vig.filter(ImageFilter.GaussianBlur(min(W, H) // 5))
    img = Image.composite(img, Image.new("RGB", (W, H), (0, 0, 0)), vig).convert("RGBA")

    # ---- text
    text = (data.get("thumb_text") or data["title"]).upper().replace("#SHORTS", "")
    words = re.sub(r"[^A-Z0-9'!?% ]", " ", text).split()[:6]
    lines = _split_lines(words)
    area_w = W * 0.88 if short else W * 0.56
    size = 260 if short else 150
    while True:
        font = thumb_font(size)
        widths = [ImageDraw.Draw(img).textlength(l, font=font) for l in lines]
        if max(widths) + 80 <= area_w or size <= 60:
            break
        size -= 6
    stroke = max(4, size // 22)
    layers = []
    for i, line in enumerate(lines):
        last = i == len(lines) - 1 and len(lines) > 1
        if last:   # punch line: black text on a yellow box, tilted
            lay = _text_layer(line, font, (15, 15, 15), box=CAPTION_HIGHLIGHT + (255,))
            lay = lay.rotate(3, resample=Image.BICUBIC, expand=True)
        else:
            lay = _text_layer(line, font, (255, 255, 255), stroke=stroke, shadow=False)
        layers.append(lay)
    total_h = sum(l.height for l in layers) - 18 * (len(layers) - 1)
    # centred block: Instagram/grid covers crop the top and bottom, so text must stay in the middle
    y = int((H - total_h) / 2)
    for lay in layers:
        x = int((W - lay.width) / 2) if short else int(W * 0.04)
        img.alpha_composite(lay, (max(0, x), y))
        y += lay.height - 18

    if not short:
        _thumb_extras(img, data, W, H)
    out = OUT / "thumbnail.jpg"
    img.convert("RGB").save(out, quality=95)
    log("Thumbnail ready:", " / ".join(lines))
    return out


def add_hook_text(video, text, W, H):
    """Shorts: the punch words (same as the thumbnail) big at the top for the first ~2.3 s,
    so a viewer knows in the first second why to keep watching. Never blocks the video."""
    words = re.sub(r"[^A-Z0-9'!?% ]", " ", (text or "").upper().replace("#SHORTS", "")).split()[:5]
    if not words:
        return
    lines = _split_lines(words)
    canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    size = 150
    while True:
        font = thumb_font(size)
        widths = [ImageDraw.Draw(canvas).textlength(l, font=font) for l in lines]
        if max(widths) + 80 <= W * 0.88 or size <= 60:
            break
        size -= 6
    stroke = max(4, size // 22)
    # inside the band Instagram keeps for grid covers (it crops the top edge)
    y = int(H * 0.2)
    for i, line in enumerate(lines):
        last = i == len(lines) - 1 and len(lines) > 1
        lay = (_text_layer(line, font, (15, 15, 15), box=CAPTION_HIGHLIGHT + (255,)).rotate(
            3, resample=Image.BICUBIC, expand=True) if last
            else _text_layer(line, font, (255, 255, 255), stroke=stroke, shadow=False))
        canvas.alpha_composite(lay, (max(0, int((W - lay.width) / 2)), y))
        y += lay.height - 18
    png = WORK / "hook_text.png"
    canvas.save(png)
    tmp = Path(str(video) + ".hook.mp4")
    run(["ffmpeg", "-nostdin", "-y", "-i", str(video), "-i", str(png), "-filter_complex",
         "[0:v]format=yuv420p,setsar=1[b];[1:v]format=rgba[h];"
         "[b][h]overlay=0:0:enable='lt(t,2.6)'[v]",
         "-map", "[v]", "-map", "0:a?", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
         "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", str(tmp)])
    os.replace(tmp, video)
    log("  hook text added:", " / ".join(lines))


def thumb_clip(thumb, dst, W, H, secs=0.6):
    """A short still clip of the thumbnail (added to the end of a Short, so you can
    pick it as the cover frame in the YouTube app)."""
    run(["ffmpeg", "-y", "-loop", "1", "-i", str(thumb), "-f", "lavfi", "-i",
         "anullsrc=channel_layout=stereo:sample_rate=44100",
         "-vf", f"scale={W}:{H},setsar=1,format=yuv420p", "-t", f"{secs}", "-r", str(FPS),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "192k", "-ac", "2", str(dst)])


# ----------------------------------------------------------------- 3. voice
async def _tts(text, path, rate):
    """Edge TTS voice + the start/end time of every spoken word."""
    import edge_tts
    try:
        com = edge_tts.Communicate(text, VOICE, rate=rate, boundary="WordBoundary")
    except TypeError:                      # older edge-tts gives word timings by default
        com = edge_tts.Communicate(text, VOICE, rate=rate)
    timings = []
    with open(path, "wb") as f:
        async for chunk in com.stream():
            if chunk["type"] == "audio":
                f.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                s = chunk["offset"] / 1e7
                timings.append((s, s + chunk["duration"] / 1e7))
    return timings


def make_voice(text, path, mode):
    if TEST_MODE:
        dur = max(2.0, len(text.split()) / 2.6)
        run(["ffmpeg", "-y", "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}",
             "-q:a", "4", str(path)])
        return []
    global VOICE
    rate = "+6%" if mode == "short" else "+3%"
    backups = [VOICE, VOICE, VOICE, "en-US-ChristopherNeural", "en-US-GuyNeural",
               "en-US-EricNeural", VOICE, "en-US-BrianNeural"]
    for attempt, voice in enumerate(backups):
        try:
            VOICE = voice
            timings = asyncio.run(_tts(text, path, rate))
            if path.exists() and path.stat().st_size > 1000:
                VOICE = backups[0]
                return timings
        except Exception as e:
            log(f"  tts error ({voice}, try {attempt + 1}/{len(backups)}):", str(e)[:120])
        time.sleep(min(15 * (attempt + 1), 60))     # Microsoft limits: wait longer each time
    VOICE = backups[0]
    raise RuntimeError("Voice generation failed")


def trim_voice(src, timings, dst):
    """Edge TTS puts ~0.7 s of silence before and after every clip, which made the narration
    stop-and-go between scenes. Cut the audio to the spoken words and shift the word timings."""
    if not timings:
        return src, timings
    start = max(0.0, timings[0][0] - 0.06)
    end = min(duration(src), timings[-1][1] + 0.18)
    run(["ffmpeg", "-y", "-i", str(src), "-ss", f"{start:.3f}", "-to", f"{end:.3f}",
         "-c:a", "aac", "-b:a", "192k", str(dst)])
    return dst, [(a - start, b - start) for a, b in timings]


def duration(path):
    return float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                      "-of", "default=nw=1:nk=1", str(path)]).strip())


# ----------------------------------------------------------------- 4. video
def scene_clip(img, caps, audio, dst, W, H, idx, dur):
    """caps = [(png, start, end)] - each caption shown only while its word is spoken."""
    frames = int(dur * FPS) + 1
    zoom_in = idx % 2 == 0
    step = 0.12 / frames
    z = (f"min(1+{step:.6f}*on,1.12)" if zoom_in else f"max(1.12-{step:.6f}*on,1.0)")
    # gentle side drift for variety
    drift = ["iw/2-(iw/zoom/2)", "(iw-iw/zoom)*on/" + str(frames), "(iw-iw/zoom)*(1-on/" + str(frames) + ")"][idx % 3]
    vf = (f"[0:v]scale={W * 2}:{H * 2},zoompan=z='{z}':d={frames}:x='{drift}':"
          f"y='ih/2-(ih/zoom/2)':s={W}x{H}:fps={FPS},setsar=1[v0];")
    inputs = ["-i", str(img), "-i", str(audio)]
    last = "v0"
    for k, (png, s, e) in enumerate(caps):
        inputs += ["-i", str(png)]
        vf += (f"[{last}][{k + 2}:v]overlay=0:0:format=auto:"
               f"enable='between(t,{s:.3f},{e:.3f})'[v{k + 1}];")
        last = f"v{k + 1}"
    vf += f"[{last}]format=yuv420p[v];[1:a]apad=pad_dur=0.12,aresample=44100[a]"
    run(["ffmpeg", "-y", *inputs,
         "-filter_complex", vf, "-map", "[v]", "-map", "[a]",
         "-t", f"{dur:.3f}", "-r", str(FPS),
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "192k", "-ac", "2", str(dst)])




def _subscribe_line(data):
    """Videos go to YouTube, so the closing line must say 'subscribe', not 'follow'."""
    subs = [(r"\bfollow us\b", "subscribe"), (r"\bfollow the channel\b", "subscribe to the channel"),
            (r"\bfollow (?=for|along|now)", "subscribe ")]
    for sc in data.get("scenes", []) if isinstance(data, dict) else []:
        if isinstance(sc, dict) and isinstance(sc.get("text"), str):
            t = sc["text"]
            for a, b in subs:
                t = re.sub(a, lambda m, b=b: b[0].upper() + b[1:] if m.group(0)[0] == "F" else b,
                           t, flags=re.I)
            sc["text"] = t
    return data


def build(mode):
    p = PROFILES[mode]
    W, H = p["W"], p["H"]
    for d in (OUT, WORK):
        d.mkdir(exist_ok=True)
        for f in d.iterdir():
            f.unlink()

    history = load_history()
    log("Writing script with Gemini...")
    data = fake_script(mode) if TEST_MODE else write_script(mode, history)
    data = _subscribe_line(data)
    log("Topic:", data.get("topic"), "| scenes:", len(data["scenes"]))

    base_seed = random.randint(1, 10_000_000)
    used = set()
    clips, last_good, kinds = [], None, []
    for i, sc in enumerate(data["scenes"]):
        log(f"Scene {i + 1}/{len(data['scenes'])}")
        raw, img = WORK / f"raw{i:03d}.jpg", WORK / f"img{i:03d}.jpg"
        if TEST_MODE:
            fake_image(raw, p["gen_w"], p["gen_h"], i)
            kind = "photo"
        else:
            kind = get_image(sc, raw, p, base_seed + i, used, data.get("topic", ""))
        if kind:
            try:
                place_picture(raw, kind, W, H, img)
            except Exception as e:      # a broken picture file must not stop the video
                log("  picture file broken:", e)
                kind = False
        if kind:
            last_good = img
            kinds.append(kind)
        elif last_good:
            log("  no picture found, reusing the previous one")
            img = last_good
        else:
            log("  no picture found, using a title card")
            title_card(img, W, H, data.get("topic") or data["title"])
            last_good = img
        aud = WORK / f"voice{i:03d}.mp3"
        timings = make_voice(sc["text"], aud, mode)
        aud, timings = trim_voice(aud, timings, WORK / f"voicet{i:03d}.m4a")
        dur = duration(aud) + 0.12
        caps = caption_track(sc["text"], timings, dur, W, H, p, f"cap{i:03d}",
                             show_brand=(mode == "short" or i == 0))
        clip = WORK / f"clip{i:03d}.mp4"
        scene_clip(img, caps, aud, clip, W, H, i, dur)
        clips.append(clip)
    log("Pictures used:", {k: kinds.count(k) for k in set(kinds)})

    log("Making thumbnail...")
    try:
        thumb = make_thumbnail(data, mode, WORK / "img000.jpg", base_seed + 999)
    except Exception as e:
        log("  thumbnail failed, the video continues without it:", e)
        thumb = None
    if thumb and mode == "short":   # the designed cover is also the first frame of the Short
        try:
            tclip = WORK / "clip_thumb.mp4"
            thumb_clip(thumb, tclip, W, H, secs=0.5)
            clips.insert(0, tclip)
        except Exception as e:
            log("  thumbnail frame not added:", e)

    lst = WORK / "list.txt"
    lst.write_text("".join(f"file '{c.name}'\n" for c in clips))
    joined = WORK / "joined.mp4"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(joined)])

    final = OUT / "video.mp4"
    add_music(joined, final)
    if mode == "short" and os.getenv("HOOK_TEXT", "true").lower() == "true":
        try:
            add_hook_text(final, data.get("thumb_text") or "", W, H)
        except Exception as e:
            log("  hook text skipped:", e)

    description = data.get("description", "").strip()
    if mode == "short":           # Google Web Story from the same pictures (never blocks the video)
        try:
            import web_story
            web_story.save_story_assets(data, WORK, OUT)
            url = web_story.story_url(OUT, ROOT / "docs")
            if url:
                description += f"\n\n📖 Read the picture story: {url}"
        except Exception as e:
            log("  web story assets skipped:", e)
    note = ("\n\nNarration is AI-assisted. Archive pictures are public domain or freely licensed "
            "(Wikimedia Commons); some photos from Pixabay.")
    if CREDITS:
        note += "\nPicture credits:\n" + "\n".join(f"• {c}" for c in dict.fromkeys(CREDITS))
    description = (description + note)[:4900]
    tags = [t.strip().lstrip("#") for t in data.get("tags", []) if t.strip()]
    meta = {"mode": mode, "topic": data.get("topic", ""), "title": data["title"][:100],
            "description": description, "tags": tags, "seconds": round(duration(final), 1)}
    (OUT / "meta.json").write_text(json.dumps(meta, indent=1, ensure_ascii=False))
    (OUT / "title.txt").write_text(meta["title"])
    (OUT / "upload_text.txt").write_text(
        f"TITLE:\n{meta['title']}\n\nDESCRIPTION:\n{meta['description']}\n\n"
        f"TAGS:\n{', '.join(tags)}\n")
    history.append(meta["topic"])
    _t = re.sub(r"\s*#\w+", "", meta.get("title", "")).strip()
    if _t and _t != meta["topic"]:
        history.append(_t)      # the title too, so the repeat check also sees its wording
    save_history(history)
    log(f"DONE: {final} ({meta['seconds']} s)")


# ----------------------------------------------------------------- background music
# 4 chords x 3 notes (Hz); tempo = arpeggio steps per second
MUSIC_MOODS = {
  "mystery": dict(ch=[[220.0,261.63,329.63],[174.61,220.0,261.63],[196.0,246.94,293.66],[164.81,207.65,246.94]], step=4, seg=4.0, kick=1.0),
  "space":   dict(ch=[[293.66,440.0,587.33],[233.08,349.23,466.16],[349.23,523.25,698.46],[261.63,392.0,523.25]], step=3, seg=5.0, kick=2.0),
  "nature":  dict(ch=[[261.63,329.63,392.0],[196.0,246.94,293.66],[220.0,261.63,329.63],[174.61,220.0,261.63]], step=5, seg=3.2, kick=0.6),
}
def _chord_note(ch, i, seg):
    e = str(ch[3][i])
    for k in (2, 1, 0):
        e = f"if(eq(mod(floor(t/{seg}),4),{k}),{ch[k][i]},{e})"
    return e
def _music_expr(m):
    ch, step, seg, kick = m["ch"], m["step"], m["seg"], m["kick"]
    n = [_chord_note(ch, i, seg) for i in range(3)]
    # arpeggio: up-down pattern 0 1 2 1, plucked
    idx = f"mod(floor(t*{step}),4)"
    arp_f = f"if(eq({idx},0),{n[0]},if(eq({idx},2),{n[2]},{n[1]}))*2"
    arp = f"0.30*exp(-7*mod(t,1/{step}))*(sin(2*PI*({arp_f})*t)+0.3*sin(4*PI*({arp_f})*t))"
    pad = "0.10*(" + "+".join(f"sin(2*PI*({x})*t)+0.33*sin(6*PI*({x})*t)" for x in n) + ")"
    bass = f"0.28*sin(2*PI*({n[0]})/4*t)*(0.6+0.4*(1-exp(-4*mod(t,{kick}))))"
    kk = f"0.55*sin(2*PI*(45+90*exp(-30*mod(t,{kick})))*mod(t,{kick}))*exp(-9*mod(t,{kick}))"
    return f"{arp}+{pad}+{bass}+{kk}"
def make_music(dur, out, mood):
    """Copyright-free background music made right here: soft beat, bass, pad and a plucked
    arpeggio over 4 chords (different mood per channel)."""
    e = _music_expr(MUSIC_MOODS[mood])
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"aevalsrc='{e}':s=44100:d={dur}",
                    "-af", f"aecho=0.8:0.6:90|180:0.25|0.15,highpass=f=35,lowpass=f=6000,"
                           f"afade=t=in:d=1.5,afade=t=out:st={max(0, dur - 2.5)}:d=2.5,loudnorm=I=-18:TP=-2",
                    "-ac", "2", "-ar", "44100", out], check=True)


MUSIC_MOOD = os.getenv("MUSIC_MOOD", "mystery")


def add_music(joined, final):
    """Own music file (music.mp3) if present, else generated music; music ducks under the voice."""
    music = MUSIC_FILE
    if not MUSIC_FILE.exists():
        music = WORK / "music.wav"
        try:
            make_music(round(duration(joined) + 0.5, 2), str(music), MUSIC_MOOD)
        except Exception as e:
            log("music could not be made, video without music:", e)
            run(["ffmpeg", "-y", "-i", str(joined), "-c", "copy", "-movflags", "+faststart", str(final)])
            return
    log("Adding background music")
    run(["ffmpeg", "-y", "-i", str(joined), "-stream_loop", "-1", "-i", str(music),
         "-filter_complex",
         "[1:a]volume=0.55,aresample=44100[m];[0:a]asplit=2[v][vs];"
         "[m][vs]sidechaincompress=threshold=0.03:ratio=4:attack=40:release=600[md];"
         "[v][md]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[a]",
         "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
         "-movflags", "+faststart", str(final)])
    log("  music added")


# ----------------------------------------------------------------- 5. youtube
SHOP_URL = "https://rokadmilan1996.github.io/history-unsolved/"


def with_shop_link(description, title=""):
    """Add the channel's recommended-products page (Amazon Associates) to the YouTube description.
    Long videos: link on the FIRST lines (visible without "more"; links in long-video descriptions
    are clickable). Shorts: at the end, as before."""
    if SHOP_URL in description:
        return description
    link = "🛒 Mystery & history books we recommend: " + SHOP_URL + "\n(As an Amazon Associate I earn from qualifying purchases.)"
    if "#shorts" not in title.lower():
        return (link + "\n\n" + description.strip())[:4990]
    return (description.rstrip() + "\n\n" + link)[:4990]


def upload():
    if os.getenv("AUTO_UPLOAD", "true").lower() != "true":
        log("AUTO_UPLOAD is false, skipping YouTube upload")
        return
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build as gbuild
    from googleapiclient.http import MediaFileUpload
    creds = Credentials(None, refresh_token=os.environ["YT_REFRESH_TOKEN"],
                        client_id=os.environ["YT_CLIENT_ID"],
                        client_secret=os.environ["YT_CLIENT_SECRET"],
                        token_uri="https://oauth2.googleapis.com/token",
                        scopes=["https://www.googleapis.com/auth/youtube.upload"])
    yt = gbuild("youtube", "v3", credentials=creds)
    meta = json.loads((OUT / "meta.json").read_text())
    body = {"snippet": {"title": meta["title"], "description": with_shop_link(meta["description"], meta["title"]),
                        "tags": meta["tags"][:30], "categoryId": "27",   # 27 = Education
                        "defaultLanguage": "en", "defaultAudioLanguage": "en"},
            "status": {"privacyStatus": os.getenv("YT_PRIVACY", "public"),
                       "selfDeclaredMadeForKids": False,
                       "containsSyntheticMedia": True}}
    req = yt.videos().insert(part="snippet,status", body=body,
                             media_body=MediaFileUpload(str(OUT / "video.mp4"), resumable=True,
                                                        chunksize=8 * 1024 * 1024))
    resp = None
    while resp is None:
        _, resp = req.next_chunk(num_retries=8)   # retries network drops / 5xx by itself
    vid = resp["id"]
    log("Uploaded: https://youtu.be/" + vid)
    (OUT / "youtube_id.txt").write_text(vid)
    try:                          # publish the Web Story only after the video is safely up
        import web_story
        web_story.publish_story(OUT, ROOT / "docs", vid)
    except Exception as e:
        log("  web story skipped:", e)
    thumb = OUT / "thumbnail.jpg"
    if thumb.exists():
        try:
            yt.thumbnails().set(videoId=vid, media_body=MediaFileUpload(str(thumb))).execute()
        except Exception as e:
            log("thumbnail not set (verify the phone number on the channel):", e)


# ----------------------------------------------------------------- main
if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "short"
    if cmd in PROFILES:
        if not TEST_MODE and not GEMINI_KEY:
            sys.exit("GEMINI_API_KEY secret is missing")
        build(cmd)
    elif cmd == "upload":
        upload()
    else:
        sys.exit(__doc__)
