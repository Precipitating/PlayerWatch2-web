"""Match loading, calibration and compilation, with no user-interface code.

The web server (server.py) calls these functions; everything the old command
line asked interactively now arrives as plain arguments.
"""
import json
import os
import re
import subprocess
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

import action_analyser
import clipper
import database
from curl_cffi import requests as curl_requests
from database import VIDEO_CONFIG
from lxml import html
from player import Player

IMPERSONATE_TARGETS = ["chrome131", "chrome133a", "chrome136", "chrome", "safari17_0"]
LINK_PATTERN = r"^https://www\.whoscored\.com/matches/(\d+)/live(?:/.*)?$"

# Settings the user may change, with the type and lowest value allowed
TUNABLES = {
    "post_action_padding": 0.0, "goal_celebration_duration": 0.0,
    "pass_fallback": 0.5, "max_pass_extension": 0.5,
    "shot_fallback": 0.5, "max_shot_extension": 0.5,
    "action_fallback": 0.5, "max_action_extension": 0.5,
    "transition_time": 0.1,
}


# --------------------------------------------------------------------------
# Match data
# --------------------------------------------------------------------------

def parse_match_id(link: str) -> str:
    match = re.match(LINK_PATTERN, (link or "").strip())
    if not match:
        raise ValueError("The link must look like https://www.whoscored.com/matches/<id>/live/...")
    return match.group(1)


def fetch_page(url: str, marker: str | None = None, headers: dict | None = None) -> str | None:
    """Download a WhoScored page, trying several browser identities. If marker is
    given, the page only counts when it contains that text."""
    for target in IMPERSONATE_TARGETS:
        try:
            page = curl_requests.get(url, impersonate=target, timeout=20, headers=headers)
        except Exception as e:
            print(f"{target}: request error ({e})")
            continue
        text = page.text
        blocked = "Just a moment" in text[:6000] or "cf-chl" in text[:6000]
        if page.status_code == 200 and not blocked and (marker is None or marker in text):
            print(f"Fetched OK using {target}")
            return text
        print(f"{target}: HTTP {page.status_code}{' (blocked by a challenge page)' if blocked else ''}")
    return None


def fetch_match_page(link: str) -> str | None:
    return fetch_page(link, "matchCentreData")


def load_match(link: str) -> tuple[str, dict[str, Any], list[dict[str, Any]], bool]:
    """Returns (match_id, match_dict, events, came_from_cache). Raises ValueError
    with a message that is safe to show to the user."""
    match_id = parse_match_id(link)
    VIDEO_CONFIG["match_id"] = match_id

    if database.init_db():
        match_dict = database.get_db_dict(match_id, "match_dict")
        events = database.get_db_dict(match_id, "events")
        if match_dict and events:
            return match_id, match_dict, events, True

    page = fetch_match_page(link.strip())
    if page is None:
        raise ValueError("Couldn't fetch the match page from WhoScored. Check the link, "
                         "or try again in a minute.")
    elements = html.fromstring(page).xpath('//script[contains(text(), "matchCentreData")]')
    if not elements:
        raise ValueError("The page loaded but has no match data. Use the match's live link.")

    raw = elements[0].text.split("matchCentreData:", 1)[1].lstrip()
    match_dict, _ = json.JSONDecoder().raw_decode(raw)
    events = match_dict["events"]
    database.add_to_db(match_id, json.dumps(match_dict),
                       json.dumps(match_dict["playerIdNameDictionary"]), json.dumps(events))
    return match_id, match_dict, events, False


def players_from_match(match_dict: dict[str, Any]) -> list[dict[str, str]]:
    names = match_dict["playerIdNameDictionary"]
    return sorted(({"id": str(pid), "name": name} for pid, name in names.items()),
                  key=lambda p: p["name"].lower())


# --------------------------------------------------------------------------
# Finding a club's latest match
# --------------------------------------------------------------------------

WHOSCORED = "https://www.whoscored.com"
TEAM_LINK = re.compile(r"""<a\b[^>]*?href=["']/teams/(\d+)/show/([^"'#?\s]+)["'][^>]*>(.*?)</a>""",
                       re.I | re.S)
TEAM_URL = re.compile(r"^https://www\.whoscored\.com/teams/(\d+)(?:/[a-z]+/([a-z0-9\-]+))?", re.I)
STATUS_WORDS = {"FT", "HT", "ET", "AET", "PEN", "PK", "NS", "LIVE"}
SNAPSHOT = os.path.join("FootballData", "last_fixtures_page.html")
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _strip_tags(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", text)).strip()


def _title_from_slug(slug: str) -> str:
    return " ".join(part.capitalize() for part in slug.split("-"))


def parse_club_results(page: str) -> list[dict[str, str]]:
    """Clubs listed on a WhoScored search page"""
    clubs: dict[str, dict[str, str]] = {}
    for m in TEAM_LINK.finditer(page):
        team_id, slug, inner = m.group(1), m.group(2).strip("/"), m.group(3)
        if team_id in clubs:
            continue
        name = _strip_tags(inner) or _title_from_slug(slug)
        # The country sits in the next table cell when the results are a table
        after = page[m.end():m.end() + 400]
        cell = re.match(r"\s*</td>\s*<td[^>]*>\s*(?:<[^>]*>\s*)*([^<]+)", after, re.I)
        country = cell.group(1).strip() if cell else ""
        clubs[team_id] = {"id": team_id, "slug": slug, "name": name, "country": country}
    return list(clubs.values())


def find_clubs(query: str) -> list[dict[str, str]]:
    """Search WhoScored for a club by name, or accept a team page link"""
    query = (query or "").strip()
    if not query:
        raise ValueError("Type a club name.")
    link = TEAM_URL.match(query)
    if link:
        slug = (link.group(2) or "").lower()
        return [{"id": link.group(1), "slug": slug,
                 "name": _title_from_slug(slug.split("-", 1)[-1]) if slug else f"Team {link.group(1)}",
                 "country": ""}]
    if len(query) > 60:
        raise ValueError("That's too long for a club name.")
    from urllib.parse import quote
    page = fetch_page(f"{WHOSCORED}/search/?t={quote(query)}")
    if page is None:
        raise ValueError("Couldn't search WhoScored just now. Paste the club's team page link instead, "
                         "or try again in a minute.")
    clubs = parse_club_results(page)
    if not clubs:
        raise ValueError(f"No clubs found for '{query}'. Check the spelling, or paste the club's "
                         "WhoScored team page link.")
    return clubs[:12]


def _parse_when(strings: list[str]) -> tuple[datetime | None, bool]:
    """A date (and time if one is present) from text pieces. Returns (datetime, has_time)."""
    found, has_time = None, False
    for s in strings:
        s = s.strip()
        try:
            if m := re.match(r"(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{1,2}):(\d{2}))?", s):
                y, mo, d, h, mi = (int(x) if x else None for x in m.groups())
            elif m := re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})", s):
                d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3)); h = mi = None
            elif m := re.fullmatch(r"(\d{2})-(\d{2})-(\d{2})", s):
                d, mo, y = int(m.group(1)), int(m.group(2)), 2000 + int(m.group(3)); h = mi = None
            elif m := re.search(r"(\d{1,2})\s+([A-Za-z]{3})[a-z]*\.?,?\s+(\d{4})", s):
                d, mo, y = int(m.group(1)), MONTHS.get(m.group(2).lower()), int(m.group(3)); h = mi = None
            elif m := re.search(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})", s):
                mo, d, y = MONTHS.get(m.group(1).lower()), int(m.group(2)), int(m.group(3)); h = mi = None
            else:
                continue
            if mo is None:
                continue
            found = datetime(y, mo, d, h or 0, mi or 0)
            has_time = h is not None
            break
        except ValueError:
            continue
    if found and not has_time:
        for s in strings:
            if m := re.fullmatch(r"(\d{1,2}):(\d{2})", s.strip()):
                if int(m.group(1)) < 24:
                    found = found.replace(hour=int(m.group(1)), minute=int(m.group(2)))
                    has_time = True
                    break
    return found, has_time


def _is_score(s: str) -> bool:
    """A result such as '3 : 0' (spaces around the colon tell it apart from a time)"""
    return bool(re.fullmatch(r"\d{1,2}\s+[:\-]\s+\d{1,2}(\s*\([^)]*\))?", s.strip())
                or re.fullmatch(r"\d{1,2}\s*-\s*\d{1,2}", s.strip()))


def _row(match_id: int, strings: list[str], team_ids: set[int]) -> dict | None:
    when, has_time = _parse_when(strings)
    if when is None:
        return None
    scores = [s for s in strings if _is_score(s)]
    names = [s.strip() for s in strings
             if re.search(r"[A-Za-z]{2}", s) and not _is_score(s) and _parse_when([s])[0] is None
             and not re.fullmatch(r"\d{1,2}:\d{2}", s.strip())
             and s.strip().upper() not in STATUS_WORDS]
    return {"id": match_id, "when": when, "has_time": has_time, "team_ids": team_ids,
            "score": scores[0].strip() if scores else "",
            "home": names[0] if len(names) > 1 else "", "away": names[1] if len(names) > 1 else ""}


def parse_fixtures(page: str, team_id: str) -> list[dict]:
    """Every match with a date that can be read from the page's embedded data.

    The listing is built by the page's scripts, so this looks for match rows in
    two shapes: arrays that begin with the match id, and JSON objects that carry
    one. Rows are only kept when they include a readable date."""
    rows: dict[int, dict] = {}

    # Shape 1: [matchId, ..., '16-08-26', '16:30', teamId, 'Arsenal', ...]
    for m in re.finditer(r"\[\s*(\d{6,8})\s*,([^\[\]]{10,600})\]", page):
        pieces = re.findall(r"""'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)"|(-?\d+)""", m.group(2))
        strings = [a or b for a, b, _ in pieces if a or b]
        ints = {int(c) for _, _, c in pieces if c}
        if row := _row(int(m.group(1)), strings, ints):
            rows.setdefault(row["id"], row)

    # Shape 2: {"id": 1234567, "startTimeUtc": "2026-12-14T16:30:00", "homeTeamId": 13, ...}
    for m in re.finditer(r"\{[^{}]{20,1500}\}", page):
        text = m.group(0)
        if "id" not in text.lower():
            continue
        try:
            obj = json.loads(text)
        except ValueError:
            continue
        match_id = next((v for k, v in obj.items() if k.lower() in ("matchid", "id")
                         and isinstance(v, int) and 100000 <= v <= 99999999), None)
        if match_id is None or match_id in rows:
            continue
        strings = [v for v in obj.values() if isinstance(v, str)]
        ints = {v for k, v in obj.items() if isinstance(v, int) and "team" in k.lower()}
        row = _row(match_id, strings, ints)
        if row:
            home = next((v for k, v in obj.items() if isinstance(v, str) and "home" in k.lower()
                         and "name" in k.lower()), "")
            away = next((v for k, v in obj.items() if isinstance(v, str) and "away" in k.lower()
                         and "name" in k.lower()), "")
            if home and away:
                row["home"], row["away"] = home, away
            rows[match_id] = row

    found = list(rows.values())
    mine = [r for r in found if team_id.isdigit() and int(team_id) in r["team_ids"]]
    return mine or found


DATE_HEADING = re.compile(r"(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day,\s+([A-Za-z]{3})[a-z]*\s+(\d{1,2})\s+(\d{4})")


def parse_fixtures_html(page: str) -> list[dict]:
    """Matches written straight into a stage's fixtures page (the month it opens on):
    a date heading, then for each match a result link and the two team links."""
    events = []
    for m in DATE_HEADING.finditer(page):
        events.append((m.start(), "date", m.groups()))
    for m in re.finditer(r"""<a\b[^>]*?href=["']/matches/(\d+)/live/[^"']*["'][^>]*>(.*?)</a>""", page, re.I | re.S):
        events.append((m.start(), "match", (m.group(1), _strip_tags(m.group(2)))))
    for m in re.finditer(r"""<a\b[^>]*?href=["']/teams/(\d+)/show/[^"']*["'][^>]*>(.*?)</a>""", page, re.I | re.S):
        events.append((m.start(), "team", (int(m.group(1)), _strip_tags(m.group(2)))))
    events.sort(key=lambda e: e[0])

    rows, day, row, seen = [], None, None, set()
    for _, kind, data in events:
        if kind == "date":
            mon, d, y = data
            month = MONTHS.get(mon.lower())
            day = datetime(int(y), month, int(d)) if month else None
        elif kind == "match":
            if data[0] in seen or day is None:
                row = None
                continue
            seen.add(data[0])
            nums = re.findall(r"\d+", data[1])
            score = (f"{nums[0]} : {nums[1]}" if len(nums) == 2
                     else f"{nums[0][0]} : {nums[0][1]}" if len(nums) == 1 and len(nums[0]) == 2 else "")
            row = {"id": int(data[0]), "when": day, "has_time": False, "team_ids": set(),
                   "score": score, "home": "", "away": ""}
            rows.append(row)
        elif kind == "team" and row is not None and data[1]:
            if not row["home"]:
                row["home"] = data[1]
                row["team_ids"].add(data[0])
            elif not row["away"]:
                row["away"] = data[1]
                row["team_ids"].add(data[0])
    return [r for r in rows if r["home"] and r["away"]]


def recent_played(rows: list[dict], now: datetime | None = None, limit: int | None = 6) -> list[dict]:
    """The most recent matches that have already been played, newest first.
    now is in UTC. Times on the page are local, so a played match is taken to be
    one that started more than three hours ago (or, with no time, on an earlier day)."""
    now = (now or datetime.now(timezone.utc)).replace(tzinfo=None)
    played = []
    for r in rows:
        done = (r["when"] + timedelta(hours=3) <= now) if r["has_time"] else (r["when"].date() < now.date())
        if done:
            played.append(r)
    played.sort(key=lambda r: r["when"], reverse=True)
    return [{"id": str(r["id"]),
             "date": r["when"].strftime("%Y-%m-%d"),
             "time": r["when"].strftime("%H:%M") if r["has_time"] else "",
             "home": r["home"], "away": r["away"], "score": r["score"],
             "url": f"{WHOSCORED}/matches/{r['id']}/live"} for r in (played if limit is None else played[:limit])]


# --------------------------------------------------------------------------
# Whole tournaments: every match of any season
# --------------------------------------------------------------------------

TOURNAMENT_URL = re.compile(
    r"^https?://(?:www\.)?whoscored\.com/regions/(\d+)/tournaments/(\d+)"
    r"(?:/seasons/(\d+))?(?:/stages/(\d+))?(?:[/?#].*)?$", re.I)
FEED_DUMP = os.path.join("FootballData", "last_tournament_page.html")
FEED_SAMPLE = os.path.join("FootballData", "last_fixtures_feed.txt")


# Used only if WhoScored's own list can't be read: the five biggest leagues
MAIN_LEAGUES = [
    {"region_id": "252", "tournament_id": "2", "label": "England - Premier League"},
    {"region_id": "206", "tournament_id": "4", "label": "Spain - La Liga"},
    {"region_id": "108", "tournament_id": "5", "label": "Italy - Serie A"},
    {"region_id": "81", "tournament_id": "3", "label": "Germany - Bundesliga"},
    {"region_id": "74", "tournament_id": "22", "label": "France - Ligue 1"},
]
_tournament_cache: dict | None = None


def parse_all_regions(page: str) -> list[dict[str, str]]:
    """Every tournament on WhoScored, from the allRegions data on its home page"""
    pos = 0
    while (i := page.find("allRegions", pos)) >= 0:
        pos = i + 10
        start = page.find("[", i, i + 60)
        if start < 0:
            continue
        try:
            regions, _ = json.JSONDecoder().raw_decode(page[start:])
            out = [{"region_id": str(region["id"]), "tournament_id": str(t["id"]),
                    "label": f"{region['name']} - {t['name']}"}
                   for region in regions for t in region.get("tournaments", [])]
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if out:
            return out
    return []


def list_tournaments() -> dict:
    global _tournament_cache
    if _tournament_cache is None:
        found = parse_all_regions(fetch_page(WHOSCORED) or "")
        if not found:
            return {"tournaments": MAIN_LEAGUES, "partial": True}  # not cached, so the next try asks again
        _tournament_cache = {"tournaments": found, "partial": False}
    return _tournament_cache


def parse_tournament_link(link: str) -> dict[str, str]:
    """Region, tournament and, when the link has them, the season and stage"""
    m = TOURNAMENT_URL.match((link or "").strip())
    if not m:
        raise ValueError("Paste a tournament or fixtures link, like https://www.whoscored.com/regions/252/"
                         "tournaments/2/seasons/10743/stages/24533/fixtures/england-premier-league-2025-2026")
    region, tournament, season, stage = m.groups()
    slug = re.search(r"/([a-z0-9\-]*?(\d{4}(?:-\d{4})?))/?(?:[?#].*)?$", link.strip(), re.I)
    return {"region": region, "tournament": tournament, "season": season or "", "stage": stage or "",
            "name": slug.group(2).replace("-", "/") if slug else ""}


def _dump(path: str, text: str) -> None:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError:
        pass


SEASON_NAME = re.compile(r"(?<!\d)(\d{4})\s*/\s*(\d{4})(?!\d)|^\s*(\d{4})\s*$")


def _season_label(text: str) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return re.sub(r"\s+", "", text) if SEASON_NAME.fullmatch(text) else ""


def parse_seasons(page: str) -> list[dict[str, str]]:
    """The seasons on a tournament page, newest first. Tries the season dropdown, then any
    element that links to a season, then the page's season ids and names in order."""
    seasons: dict[str, str] = {}
    season_id = re.compile(r"/seasons/(\d+)", re.I)
    try:
        tree = html.fromstring(page)
    except Exception:
        tree = None

    if tree is not None:
        # 1. A dropdown whose id or name mentions seasons (what soccerdata reads)
        for node in tree.xpath("//select[contains(translate(@id,'SEASON','season'),'season') or "
                               "contains(translate(@name,'SEASON','season'),'season')]/option"):
            ref = season_id.search(node.get("value") or "")
            label = _season_label(node.text_content())
            if ref and label:
                seasons.setdefault(ref.group(1), label)
        # 2. Any element whose value, href or data attribute points at a season
        if not seasons:
            for node in tree.iter():
                if not isinstance(node.tag, str):
                    continue
                label = _season_label(node.text_content()) if len(node) < 3 else ""
                if not label:
                    continue
                for attr in ("value", "href", "data-value", "data-href", "data-url", "data-season"):
                    ref = season_id.search(node.get(attr) or "")
                    if ref:
                        seasons.setdefault(ref.group(1), label)
                        break
    # 3. Same idea on the raw text, for markup lxml can't use
    if not seasons:
        for m in re.finditer(r"<(option|a)\b([^>]*)>(.*?)</\1>", page, re.I | re.S):
            ref = season_id.search(m.group(2))
            label = _season_label(_strip_tags(m.group(3)))
            if ref and label:
                seasons.setdefault(ref.group(1), label)
    # 4. Ids and names appear in the same order: pair them up if the counts agree
    if not seasons:
        ids = list(dict.fromkeys(season_id.findall(page)))
        names = list(dict.fromkeys(re.sub(r"\s+", "", m.group(0)) for m in
                                   re.finditer(r"(?<!\d)\d{4}\s*/\s*\d{4}(?!\d)", _strip_tags(page))))
        if ids and len(ids) == len(names):
            seasons = dict(zip(ids, names))
    return [{"id": i, "name": n} for i, n in seasons.items()]


def describe_page(page: str) -> str:
    """One line saying what a page looks like, for the console when reading it fails"""
    title = re.search(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)
    return (f"{len(page)} characters, title {_strip_tags(title.group(1))[:80] if title else None!r}, "
            f"{len(re.findall(r'<option', page, re.I))} option tags, "
            f"{len(re.findall(r'/seasons/', page, re.I))} season links, "
            f"{len(re.findall(r'<select', page, re.I))} select boxes")


def tournament_seasons(link: str) -> dict:
    info = parse_tournament_link(link)
    seasons: list[dict[str, str]] = []
    page = fetch_page(link.strip().split("#")[0])
    if page is not None:
        seasons = parse_seasons(page)
    if not seasons and page:
        # No dropdown in the page, but its own Fixtures/Summary links name the current season and stage
        link_ref = re.search(r"/seasons/(\d+)/stages/(\d+)/[a-z]+/([a-z0-9\-]*?(\d{4}(?:-\d{4})?))(?=[\"'?#\s]|$)",
                             page, re.I)
        if link_ref:
            info = {**info, "season": link_ref.group(1), "stage": link_ref.group(2),
                    "name": link_ref.group(4).replace("-", "/")}
            seasons = [{"id": info["season"], "name": info["name"]}]
            print(f"[tournament] no season list in the page, using the current season {info['name']} "
                  f"(season {info['season']}, stage {info['stage']})")
    if info["season"] and not any(s["id"] == info["season"] for s in seasons):
        # The link itself names a season, so that one can always be loaded
        seasons.insert(0, {"id": info["season"], "name": info["name"] or "Season from the link"})
    if not seasons:
        if page is None:
            raise ValueError("WhoScored didn't let this request through. Try again in a minute.")
        _dump(FEED_DUMP, page)
        print(f"[tournament] couldn't read seasons from {link}: {describe_page(page)}")
        raise ValueError("The page loaded, but no seasons could be read from it. "
                         f"The page was saved to {FEED_DUMP}.")
    return {**info, "seasons": seasons}


def _season_months(name: str, now: datetime | None = None) -> list[str]:
    """YYYYMM for every month a season could have matches in.
    '2025/2026' runs June 2025 to August 2026 (covers delayed seasons); '2026' is the calendar year."""
    years = [int(y) for y in re.findall(r"(?<!\d)\d{4}(?!\d)", name)]
    now = now or datetime.now(timezone.utc)
    if not years:  # a season whose years are unknown: look at the last 14 months
        y, m, months = now.year, now.month, []
        for _ in range(14):
            months.append(f"{y}{m:02d}")
            y, m = (y - 1, 12) if m == 1 else (y, m - 1)
        return months[::-1]
    if len(years) >= 2:
        start, end = (years[0], 6), (years[1], 8)
    else:
        start, end = (years[0], 1), (years[0], 12)
    end = min(end, (now.year, now.month))
    months, (y, m) = [], start
    while (y, m) <= end:
        months.append(f"{y}{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return months


def parse_tournament_json(text: str) -> list[dict]:
    """Matches from a month's JSON: {"tournaments": [{"matches": [{"id", "startTimeUtc",
    "homeTeamName", "awayTeamName", ...}]}]}. Falls back to the older array format."""
    try:
        data = json.loads(text)
    except ValueError:
        return parse_fixtures(text, "")
    rows = []
    for tournament in (data.get("tournaments") or []) if isinstance(data, dict) else []:
        for mt in tournament.get("matches") or []:
            try:
                match_id = int(mt["id"])
            except (KeyError, TypeError, ValueError):
                continue
            when = re.match(r"(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}))?",
                            str(mt.get("startTimeUtc") or mt.get("startTime") or ""))
            if not when:
                continue
            y, mo, d, h, mi = (int(x) if x else None for x in when.groups())
            hs, as_ = mt.get("homeScore"), mt.get("awayScore")
            score = f"{hs} : {as_}" if isinstance(hs, int) and isinstance(as_, int) else ""
            if not score:
                score = next((str(v).strip() for k, v in mt.items()
                              if "score" in k.lower() and isinstance(v, str) and _is_score(v)), "")
            team_ids = set()
            for key in ("homeTeamId", "awayTeamId"):
                try:
                    team_ids.add(int(mt[key]))
                except (KeyError, TypeError, ValueError):
                    pass
            rows.append({"id": match_id, "when": datetime(y, mo, d, h or 0, mi or 0), "has_time": h is not None,
                         "team_ids": team_ids, "score": score,
                         "home": str(mt.get("homeTeamName") or ""), "away": str(mt.get("awayTeamName") or "")})
    return rows


def parse_calendar(page: str) -> list[str]:
    """The months a stage has matches in, as YYYYMM, from the page's wsCalendar data.
    Its months are counted from 0 (January), so 7 means August."""
    i = page.find("wsCalendar")
    if i < 0:
        return []
    start = page.find("{", i, i + 60)
    if start < 0:
        return []
    try:
        calendar, _ = json.JSONDecoder().raw_decode(page[start:])
        mask = calendar["mask"]
        return sorted((f"{year}{int(month) + 1:02d}" for year in mask for month in mask[year]), reverse=True)
    except (ValueError, KeyError, TypeError):
        return []


def season_matches(region: str, tournament: str, season_id: str, season_name: str, stage_id: str = "",
                   team_id: str = "") -> list[dict]:
    """Every played match of one tournament season, newest first. With team_id, only that club's."""
    if not (region.isdigit() and tournament.isdigit() and season_id.isdigit()
            and (not stage_id or stage_id.isdigit()) and (not team_id or team_id.isdigit())):
        raise ValueError("That isn't a valid season.")
    base = f"{WHOSCORED}/regions/{region}/tournaments/{tournament}/seasons/{season_id}"
    if stage_id:
        stages = [stage_id]
    else:
        page = fetch_page(base)
        if page is None:
            raise ValueError("WhoScored didn't let this request through. Try again in a minute.")
        stages = list(dict.fromkeys(re.findall(rf"/seasons/{season_id}/stages/(\d+)", page, re.I)))[:6]
        if not stages:
            _dump(FEED_DUMP, page)
            raise ValueError("That season's page loaded, but its fixtures could not be found. "
                             f"The page was saved to {FEED_DUMP}. Opening the season's Fixtures page on "
                             "WhoScored and pasting that link instead also works.")
    rows: dict[int, dict] = {}
    sampled = False
    for stage in stages:
        referer = f"{base}/stages/{stage}/fixtures"
        fixtures_page = fetch_page(referer) or ""
        for r in parse_fixtures_html(fixtures_page):  # the month the page opens on
            rows.setdefault(r["id"], r)
        months = parse_calendar(fixtures_page) or parse_calendar(fetch_page(f"{base}/stages/{stage}") or "")
        if months:
            print(f"[tournament] stage {stage}: calendar lists {len(months)} months")
        else:
            months = _season_months(season_name)
            print(f"[tournament] stage {stage}: no calendar found, trying {len(months)} months by date")
        headers = {"Referer": referer, "Accept": "application/json, text/plain, */*"}
        if mode := re.search(r"""Model-Last-Mode['"]?\s*:\s*['"]([^'"]+)""", fixtures_page):
            headers["Model-Last-Mode"] = mode.group(1)

        def month(ym: str) -> tuple[str, str | None]:
            return ym, fetch_page(f"{WHOSCORED}/tournaments/{stage}/data/?d={ym}", headers=headers)
        with ThreadPoolExecutor(max_workers=4) as pool:
            fetched = list(pool.map(month, months))
        if all(text is None for _, text in fetched):
            print(f"[tournament] stage {stage}: every month request failed")
        for ym, text in fetched:
            if text is None:
                print(f"[tournament] stage {stage} {ym}: request failed")
                continue
            found = parse_tournament_json(text)
            print(f"[tournament] stage {stage} {ym}: {len(found)} matches")
            if text.strip() not in ("", "[]") and not sampled:
                _dump(FEED_SAMPLE, text)  # one real response, for checking how it is read
                sampled = True
            for r in found:
                rows[r["id"]] = r  # the data has kick-off times, so it wins over the page
    found_rows = list(rows.values())
    if team_id:  # rows with no team ids at all are kept, so the search box can still decide
        found_rows = [r for r in found_rows if not r["team_ids"] or int(team_id) in r["team_ids"]]
        if not found_rows:
            raise ValueError("That club has no matches in this tournament that season.")
    matches = recent_played(found_rows, limit=None)
    if not matches:
        raise ValueError("No played matches could be read for that season. "
                         f"If WhoScored showed matches, a sample response is in {FEED_SAMPLE}.")
    return matches


def club_tournaments(team_id: str, slug: str) -> list[dict[str, str]]:
    """Tournaments a club is linked to on its team page, using stage links (which the page's
    general menus don't have). Named from WhoScored's own tournament list."""
    if not team_id.isdigit() or (slug and not re.fullmatch(r"[a-z0-9\-]+", slug)):
        raise ValueError("That isn't a valid club.")
    page = fetch_page(f"{WHOSCORED}/teams/{team_id}/show" + (f"/{slug}" if slug else "")) or ""
    pairs = list(dict.fromkeys(re.findall(r"/regions/(\d+)/tournaments/(\d+)/seasons/\d+/stages/\d+", page, re.I)))
    names = {(t["region_id"], t["tournament_id"]): t["label"] for t in list_tournaments()["tournaments"]}
    return [{"region_id": r, "tournament_id": t, "label": names.get((r, t), f"Tournament {t}")} for r, t in pairs]


def club_recent_matches(team_id: str, slug: str) -> list[dict]:
    if not team_id.isdigit():
        raise ValueError("That isn't a valid club.")
    if slug and not re.fullmatch(r"[a-z0-9\-]+", slug):
        raise ValueError("That isn't a valid club.")
    url = f"{WHOSCORED}/teams/{team_id}/fixtures" + (f"/{slug}" if slug else "")
    page = fetch_page(url)
    if page is None:
        raise ValueError("WhoScored didn't let this request through. Its fixtures pages are protected "
                         "more strictly than match pages.")
    matches = recent_played(parse_fixtures(page, team_id), limit=None)
    if not matches:
        try:
            os.makedirs(os.path.dirname(SNAPSHOT), exist_ok=True)
            with open(SNAPSHOT, "w", encoding="utf-8") as f:
                f.write(page)
        except OSError:
            pass
        raise ValueError("The fixtures page loaded, but no played matches could be read from it. "
                         f"The page was saved to {SNAPSHOT}.")
    return matches


# --------------------------------------------------------------------------
# Video helpers
# --------------------------------------------------------------------------

def probe(path: str) -> dict[str, Any]:
    width, height, duration, has_audio = clipper.probe_video(path)
    return {"width": width, "height": height, "duration": duration, "has_audio": has_audio}


def grab_frame(path: str, minute: float) -> bytes:
    """One JPEG frame, `minute` minutes into the video, for reading the match clock"""
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
         "-ss", str(minute * 60), "-i", path, "-frames:v", "1", "-an", "-sn",
         "-vf", "scale='min(1280,iw)':-2", "-q:v", "3", "-f", "mjpeg", "pipe:1"],
        capture_output=True, timeout=60)
    if result.returncode != 0 or not result.stdout:
        raise ValueError("Couldn't read a frame at that point. The video may be shorter than that.")
    return result.stdout


def calibration_offset(half: int, minute: int, shown: str) -> int:
    """Seconds between the match clock shown in the video and where it should be.

    half is 1 or 2, minute is how far into the video the frame was taken, shown
    is the match clock read from that frame as MM:SS."""
    try:
        mm, ss = shown.strip().split(":")
        mm, ss = int(mm), int(ss)
    except ValueError:
        raise ValueError("Use the format MM:SS, for example 45:27.")
    if not (0 <= mm <= 120 and 0 <= ss <= 59):
        raise ValueError("That time isn't valid. Minutes are 0 to 120, seconds 0 to 59.")
    expected = (minute if half == 1 else minute + 45) * 60
    return mm * 60 + ss - expected


# --------------------------------------------------------------------------
# Building the compilations
# --------------------------------------------------------------------------

class Job:
    """State of one run, safe to read from the web server while it works"""

    def __init__(self):
        self.lock = threading.Lock()
        self.state = "idle"          # idle, running, done, failed, cancelled
        self.log: list[str] = []
        self.players: dict[str, dict] = {}
        self.error: str | None = None

    def snapshot(self, since: int) -> dict:
        with self.lock:
            return {"state": self.state, "error": self.error, "log_next": len(self.log),
                    "log": self.log[since:], "players": json.loads(json.dumps(self.players))}

    def add_log(self, text: str) -> None:
        with self.lock:
            self.log.extend(line for line in text.splitlines() if line.strip())
            del self.log[:-3000]

    def update(self, pid: str, **values) -> None:
        with self.lock:
            self.players[pid].update(values)

    def update_half(self, pid: str, period: str, **values) -> None:
        with self.lock:
            self.players[pid]["halves"][period].update(values)


def _half_entry():
    return {"state": "waiting", "done": 0, "total": 0, "events": 0}


def build_player(spec: dict[str, Any], name: str) -> Player:
    player = Player(name, spec["id"])
    player.manual_end = bool(spec.get("manual_end"))
    if player.manual_end:
        player.end_offset = max(0, int(spec.get("end_offset") or 0))
    player.custom_audio = spec.get("custom_audio") or None
    if spec.get("action_conclusion") in ("Successful", "Unsuccessful"):
        player.action_conclusion = spec["action_conclusion"]
    player.filtered_events = spec.get("filtered_events") or None
    transition = spec.get("transition")
    player.chosen_transition = transition if transition in database.VIDEO_TRANSITIONS else None
    return player


def calculate_events(match_events: list, players: dict[str, Player]) -> None:
    """Fill each player's first/second half events, adjusted for video calibration"""
    analysed = action_analyser.analyse_player_actions(match_events, players, VIDEO_CONFIG)
    for player_id, events in analysed.items():
        player = players.get(str(player_id))
        if player is None:
            continue
        for event_data in events:
            period = event_data["period"]
            offset_key = "first_half_offset" if period == "FirstHalf" else "second_half_offset"
            calibration = float(VIDEO_CONFIG.get(offset_key, 0) or 0)
            adjusted = {**event_data,
                        "start": float(event_data["start"]) - calibration,
                        "end": float(event_data["end"]) - calibration}
            (player.first_half_events if period == "FirstHalf" else player.second_half_events).append(adjusted)


def _clip_half(job: Job, player: Player, events: list, period: str) -> None:
    os.makedirs(player.name, exist_ok=True)
    output_file = os.path.join(player.name, f"{VIDEO_CONFIG['match_id']}_{player.name}_{period}_comp.mp4")
    video_path = VIDEO_CONFIG["first_half_path"] if period == "FirstHalf" else VIDEO_CONFIG["second_half_path"]

    job.update_half(player.id, period, state="working")
    print(f"Started clipping: {output_file}")

    def progress(done, total):
        job.update_half(player.id, period, done=done, total=total)

    if not clipper.render(events, video_path, output_file, player.chosen_transition,
                          player.custom_audio, progress):
        job.update_half(player.id, period, state="empty")
        print(f"{player.name}: no clips inside the video for {period}")
        return
    setattr(player, "first_half_output" if period == "FirstHalf" else "second_half_output", output_file)
    job.update_half(player.id, period, state="done")
    print(f"Saved to: {output_file}")


def _combine(player: Player, output_file: str) -> None:
    with tempfile.TemporaryDirectory() as work_dir:
        # The halves can be built differently, so give both the same timescale
        # and audio format first. Video is copied, so this is quick.
        parts = []
        for i, half in enumerate((player.first_half_output, player.second_half_output)):
            part = os.path.join(work_dir, f"half{i}.mp4")
            clipper.run_ffmpeg(["-i", half, "-c:v", "copy", "-video_track_timescale", "90000",
                                "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                                part], part)
            parts.append(part)

        list_path = os.path.join(work_dir, "halves.txt")
        clipper.write_concat_list(list_path, parts)
        args = ["-f", "concat", "-safe", "0", "-i", list_path]
        if player.custom_audio is not None:
            args += ["-stream_loop", "-1", "-i", player.custom_audio,
                     "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                     "-map", "0:v", "-map", "1:a", "-shortest"]
        else:
            args += ["-c", "copy"]
        clipper.run_ffmpeg([*args, output_file], output_file)
    print(f"Combined to: {output_file}")


def _process_player(job: Job, player: Player) -> None:
    job.update(player.id, state="working")
    try:
        if not player.first_half_events and not player.second_half_events:
            job.update(player.id, state="no_actions")
            print(f"{player.name}: no matching actions found")
            return
        for period, events in (("FirstHalf", player.first_half_events),
                               ("SecondHalf", player.second_half_events)):
            if events:
                _clip_half(job, player, events, period)

        outputs = [p for p in (player.first_half_output, player.second_half_output) if p]
        if player.first_half_output and player.second_half_output:
            job.update(player.id, state="combining")
            full = os.path.join(player.name, f"{VIDEO_CONFIG['match_id']}_{player.name}_full_comp.mp4")
            _combine(player, full)
            outputs.insert(0, full)
        job.update(player.id, state="done", outputs=[os.path.abspath(p) for p in outputs])
    except clipper.Cancelled:
        job.update(player.id, state="cancelled")
        raise
    except Exception as e:
        job.update(player.id, state="failed", error=f"{type(e).__name__}: {e}")
        print(f"{player.name} failed: {type(e).__name__}: {e}")


class _LogTee:
    """Sends print() output from every thread into the job's log"""

    def __init__(self, job: Job, original):
        self.job, self.original = job, original

    def write(self, text):
        if text.strip():
            self.job.add_log(text)
        return self.original.write(text)

    def flush(self):
        self.original.flush()


def run_job(job: Job, params: dict[str, Any], match_events: list, names: dict[str, str]) -> None:
    """Runs on a background thread. params has been validated by the server."""
    import sys
    original = sys.stdout
    sys.stdout = _LogTee(job, original)
    try:
        clipper.reset_cancel()
        VIDEO_CONFIG.update({
            "first_half_path": params["first_half_path"],
            "second_half_path": params["second_half_path"],
            "watermark_path": params.get("watermark_path"),
            "first_half_offset": params["first_half_offset"],
            "second_half_offset": params["second_half_offset"],
            "start_offset": params["start_offset"],
            **{key: params[key] for key in TUNABLES},
        })

        players = {spec["id"]: build_player(spec, names[spec["id"]]) for spec in params["players"]}
        VIDEO_CONFIG["players_list"] = players
        with job.lock:
            job.players = {pid: {"name": p.name, "state": "waiting", "error": None, "outputs": [],
                                 "halves": {"FirstHalf": _half_entry(), "SecondHalf": _half_entry()}}
                           for pid, p in players.items()}

        calculate_events(match_events, players)
        for pid, p in players.items():
            job.update_half(pid, "FirstHalf", events=len(p.first_half_events))
            job.update_half(pid, "SecondHalf", events=len(p.second_half_events))

        cancelled = False
        with ThreadPoolExecutor(max_workers=max(1, min(os.cpu_count() or 4, len(players)))) as executor:
            futures = [executor.submit(_process_player, job, p) for p in players.values()]
            for future in as_completed(futures):
                try:
                    future.result()
                except clipper.Cancelled:
                    cancelled = True

        with job.lock:
            failed = [p["name"] for p in job.players.values() if p["state"] == "failed"]
            if cancelled or clipper.CANCEL.is_set():
                job.state = "cancelled"
            elif failed and len(failed) == len(players):
                job.state, job.error = "failed", "Every player failed. See the messages below."
            else:
                job.state = "done"
                if failed:
                    job.error = "These players failed: " + ", ".join(failed)
    except Exception as e:
        with job.lock:
            job.state, job.error = "failed", f"{type(e).__name__}: {e}"
    finally:
        sys.stdout = original
