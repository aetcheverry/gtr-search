"""
Search UKRI Gateway to Research (GtR) for projects and save the results as a CSV.
Uses the GtR API v3 (https://gtr.ukri.org/api/v3, launched November 2026).

Usage (Python 3.8+, standard library only):
    python gtr_search.py "exoplanet atmospheres" "radio telescope"
    python gtr_search.py "housing affordability" --funder ESRC --since 2018
    python gtr_search.py "earth observation" --funder "Innovate UK" --region "South West" --status active
    python gtr_search.py "dark matter" --keywords "dark matter,cosmology,detector"
    python gtr_search.py "dark matter" --compare gtr_2026-10-20_a.csv gtr_2026-10-27_b.csv
    python gtr_search.py --version

At least one search term is needed (or default terms in gtr_defaults.json, see below).

Which projects are fetched (filters are applied by GtR, so excluded projects cost nothing):
    --funder LIST     funders, comma-separated; "all" for every funder (default all)
    --status S        active, closed or both (default both)
    --since YEAR      projects starting in or after YEAR
    --until YEAR      projects starting in or before YEAR
    --region LIST     lead organisation regions, e.g. "North West,Yorkshire and the Humber"
    --category LIST   grant categories, e.g. "Research Grant,Fellowship"
    --amount LIST     value bands: lt100k, 100k-1m, 1m-10m, gte10m
    --fetch F         which matches to fetch first: relevance (default), recent, ending, value
    --pages N         result pages per term (default 2; page size PAGE_SIZE)

What happens to them:
    --sort S          CSV order: score, recent, ending, value or gtr (GtR's order)
    --score / --no-score   switch keyword scoring on or off (default USE_SCORING)
    --keywords LIST   keywords for the relevance score (whole words only; default:
                      the words of the search terms)
    --exclude LIST    phrases to ignore when scoring, e.g. "star rating"
    --no-coi          leave out co-investigators
    --quick           skip the per-project detail lookups (no abstract, co-investigators,
                      score or postcode; much faster)
    --compare FILES   add new=yes/no against earlier result files
    --out FILE        output file (default gtr_<date>_<first-term>.csv; never overwrites)
    --out-dir FOLDER  folder for the output file (default: current folder)
    --refresh         ignore the disk cache
    --list-values     show the funders, categories, regions etc. GtR has for these terms
                      and filters, with counts, then stop (no CSV)
    --version         show the installed version and whether a newer release exists
    --no-update-check skip the once-a-day check for a newer release

Personal defaults (optional): a file gtr_defaults.json in Documents\\GtR Search, e.g.
    {"terms": ["dark matter"], "keywords": ["cosmology", "detector"],
     "exclude": ["star rating"], "funder": "STFC,EPSRC"}
Any of the four keys may be left out. Without the file there are no default terms,
keywords or ignored phrases, and every funder is searched.

Once a day (at most) the script asks GitHub whether a newer release exists and says so at
the end of a run. Nothing about the user or the search is sent.

Run python gtr_search.py -h for the full list. Lookups are cached in gtr_cache_v3.json.
No registration or API key is needed. GtR allows 10 requests per second; the script
stays well below that and slows down by itself if it gets HTTP 429 responses.

Use from other programs (the GUI and the MCP connector):
    args = make_args(terms=[...], funder="all")   # same names as the command-line options
    run(args)          # search, write the CSV; returns a summary including "rows"
    collect(args)      # search only, no CSV; returns the records
    score_rows(rows, keywords, exclude)            # rescore records without API calls
    data_dir()         # Documents\\GtR Search, shared by the GUI and the connector
    personal_defaults()            # contents of gtr_defaults.json, if any
    keywords_from_terms(terms)     # scoring keywords used when none are given
    check_for_update(force=False)  # {"status", "current", "latest", "url", "how"}
Messages go through log(); set_logger() redirects them. A program that uses stdout
for something else (the MCP connector) must redirect them, e.g. to stderr.
"""
__version__ = "1.2.0"

import argparse
import csv
import datetime
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# ---------------------------------------------------------------- settings

# Built-in defaults are deliberately empty/neutral; personal ones go in gtr_defaults.json
# (see personal_defaults()).
DEFAULT_TERMS = []
DEFAULT_FUNDERS = "all"
DEFAULT_STATUS = "both"       # active, closed or both
DEFAULT_FETCH = "relevance"   # relevance, recent, ending or value
DEFAULT_SORT = None           # None = "score" with scoring on, "gtr" with scoring off
DEFAULT_PAGES = 2
PAGE_SIZE = 100               # results per page requested from GtR (falls back to 20 if refused)
USE_SCORING = True            # set to False to skip keyword scoring by default
DEFAULT_KEYWORDS = []         # empty: the words of the search terms are used
EXCLUDE_PHRASES = []          # phrases ignored before scoring, e.g. ["star rating"]
DEFAULTS_FILE = "gtr_defaults.json"
# Words left out when search terms are turned into scoring keywords
STOPWORDS = {"a", "an", "and", "as", "at", "by", "for", "from", "in", "into", "of", "on",
             "or", "the", "to", "with", "via", "using", "based", "new", "novel", "towards"}
# Person links on an award whose rel or relName matches this are treated as
# co-investigators. API v3 uses PROJECT_CO_LEAD_UK ("Project co-lead (UK)");
# the pattern also catches international co-leads and older CoI labels.
COI_PATTERN = r"co[\s_-]?lead|co[\s_-]?i"
CACHE_FILE = "gtr_cache_v3.json"
APP_NAME = "GtR Search"       # name of the shared folder in Documents (see data_dir)
RETRIES = 4                   # extra attempts after a timeout, HTTP 429 or 5xx

# Pauses (seconds) between requests. GtR allows 10 per second; these keep well below.
# After each HTTP 429 the script also slows itself down for the rest of the run.
PAUSE_PAGE = 0.5              # between search result pages
PAUSE_DETAIL = 0.2            # after each award or organisation lookup
SLOWDOWN_STEP = 1.5           # pauses are multiplied by this after each 429 ...
SLOWDOWN_MAX = 4.0            # ... up to this many times their starting length

REPO = "aetcheverry/gtr-search"
RELEASES_URL = f"https://github.com/{REPO}/releases/latest"
RELEASE_API = f"https://api.github.com/repos/{REPO}/releases/latest"
UPDATE_CHECK_FILE = "update_check.json"
UPDATE_CHECK_HOURS = 24
API = "https://gtr.ukri.org/api/v3"
SITE = "https://gtr.ukri.org"
HEADERS = {"Accept": "application/json", "User-Agent": "gtr_search.py (research landscape script)"}

STATUSES = {"active": ["Active"], "closed": ["Closed"], "both": []}
FETCH_FIELDS = {"relevance": "score", "recent": "startDate", "ending": "endDate",
                "value": "totalGrantValue"}
SORTS = ["score", "recent", "ending", "value", "gtr"]
AMOUNTS = ["lt100k", "100k-1m", "1m-10m", "gte10m"]
MAX_RESULTS = 10000           # GtR returns at most this many results per query

# Original columns first (unchanged order), newer columns at the end. Records also carry
# fields that are not written to the CSV: award_id, lead_org_id, lead_person_id,
# co_investigator_list (names) and partner_list ([{"name", "region"}]).
COLUMNS = ["grant_ref", "title", "pi", "co_investigators", "lead_organisation", "department",
           "status", "start", "end", "value_gbp", "category", "funder", "search_term",
           "other_refs", "abstract", "gtr_link",
           "score", "matched_keywords", "new", "lead_org_town", "lead_org_region",
           "lead_org_postcode", "lead_org_country", "project_partners"]


# ---------------------------------------------------------------- shared folder

def documents_folder():
    """The user's Documents folder (follows OneDrive redirection on Windows)."""
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            from uuid import UUID

            class GUID(ctypes.Structure):
                _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                            ("Data3", wintypes.WORD), ("Data4", wintypes.BYTE * 8)]

            uid = UUID("{FDD39AD0-238F-46AF-ADB4-6C85480369C7}")   # FOLDERID_Documents
            guid = GUID(uid.time_low, uid.time_mid, uid.time_hi_version,
                        (wintypes.BYTE * 8).from_buffer_copy(uid.bytes[8:]))
            path = ctypes.c_wchar_p()
            if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None,
                                                         ctypes.byref(path)) == 0:
                folder = path.value
                ctypes.windll.ole32.CoTaskMemFree(path)
                return folder
        except Exception:
            pass
    return os.path.join(os.path.expanduser("~"), "Documents")


def data_dir(create=True):
    """Documents\\GtR Search: settings, lookup cache and results shared by the GUI and the
    MCP connector. The command line keeps using the current folder unless told otherwise."""
    folder = os.path.join(documents_folder(), APP_NAME)
    if create:
        os.makedirs(folder, exist_ok=True)
    return folder


def shared_cache_file():
    """The lookup cache in the shared folder."""
    return os.path.join(data_dir(), CACHE_FILE)


_personal = None


def personal_defaults(reload=False):
    """The user's own defaults from Documents\\GtR Search\\gtr_defaults.json, if the file
    exists: {"terms": [...], "keywords": [...], "exclude": [...], "funder": "..."}; each key
    optional. Returns {} when there is no file. A broken file is reported and ignored."""
    global _personal
    if _personal is not None and not reload:
        return _personal
    _personal = {}
    path = os.path.join(data_dir(create=False), DEFAULTS_FILE)
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8-sig") as f:
                raw = json.load(f)
            for key in ("terms", "keywords", "exclude"):
                v = raw.get(key)
                if isinstance(v, str):
                    v = split_list(v)
                if isinstance(v, list):
                    _personal[key] = [str(x).strip() for x in v if str(x).strip()]
            if isinstance(raw.get("funder"), str) and raw["funder"].strip():
                _personal["funder"] = raw["funder"].strip()
        except (OSError, ValueError, AttributeError) as e:
            log(f"Note: could not read {path} ({e}); ignoring it.")
    return _personal


def keywords_from_terms(terms):
    """Scoring keywords made from the search terms: their words, without short and very
    common ones, each once."""
    out = []
    for term in terms or []:
        for w in re.split(r"[\s,;]+", term.lower()):
            w = w.strip("\"'()[].")
            if len(w) > 2 and w not in STOPWORDS and w not in out:
                out.append(w)
    return out


def default_keywords(terms):
    """Keywords used when none are given: personal defaults, else the words of the terms."""
    return personal_defaults().get("keywords") or DEFAULT_KEYWORDS or keywords_from_terms(terms)


def default_exclude():
    return personal_defaults().get("exclude") or list(EXCLUDE_PHRASES)


# ---------------------------------------------------------------- update check

def _version_tuple(v):
    nums = re.findall(r"\d+", str(v or ""))
    return tuple(int(n) for n in nums[:3]) if nums else ()


def how_to_update():
    """Instructions that fit the way this copy is installed."""
    if getattr(sys, "frozen", False):
        return f"Download the new GtR-Search.exe from {RELEASES_URL} and replace the old file."
    here = os.path.dirname(os.path.abspath(__file__))
    if os.path.isdir(os.path.join(here, ".git")):
        return (f"In the Anaconda Prompt: cd \"{here}\" then git pull "
                "(and restart Claude Desktop if you use the connector).")
    return f"Download the new version from {RELEASES_URL}."


def check_for_update(force=False, timeout=3):
    """Compare this version with the latest GitHub release, at most once a day unless
    force=True. Never raises. Returns {"status": "up_to_date" | "update_available" |
    "could_not_check", "current", "latest", "url", "how", "checked"}."""
    result = {"status": "could_not_check", "current": __version__, "latest": None,
              "url": RELEASES_URL, "how": how_to_update(), "checked": None}
    path = None
    cached = {}
    try:
        path = os.path.join(data_dir(), UPDATE_CHECK_FILE)
        with open(path, encoding="utf-8") as f:
            cached = json.load(f)
    except (OSError, ValueError):
        cached = {}
    latest, checked = cached.get("latest"), cached.get("checked")
    fresh = False
    if checked and not force:
        try:
            age = datetime.datetime.now() - datetime.datetime.fromisoformat(checked)
            fresh = age < datetime.timedelta(hours=UPDATE_CHECK_HOURS)
        except ValueError:
            fresh = False
    if not fresh:
        try:
            req = urllib.request.Request(RELEASE_API, headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"gtr_search/{__version__} (update check)"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.load(r)
            latest = str(data.get("tag_name") or "").lstrip("vV") or None
            checked = datetime.datetime.now().isoformat(timespec="seconds")
            if path and latest:
                try:
                    with open(path, "w", encoding="utf-8") as f:
                        json.dump({"latest": latest, "checked": checked,
                                   "url": data.get("html_url") or RELEASES_URL}, f)
                except OSError:
                    pass
        except Exception:
            if not latest:
                return result
    result.update(latest=latest, checked=checked)
    if latest:
        newer = _version_tuple(latest) > _version_tuple(__version__)
        result["status"] = "update_available" if newer else "up_to_date"
    return result


def update_message(info):
    """One or two lines for the user, or "" when up to date / unknown."""
    if info.get("status") != "update_available":
        return ""
    return (f"A newer version of GtR Search is available ({info['latest']}; you have "
            f"{info['current']}).\n  {info['how']}")


# ---------------------------------------------------------------- output, stopping

_logger = print               # replaced by the GUI / connector to send messages elsewhere
_stop = None                  # threading.Event set by the GUI's Stop button


class Stopped(Exception):
    """Raised when the GUI's Stop button is pressed."""


def set_logger(fn):
    """Send messages to fn(text) instead of printing them; None restores printing."""
    global _logger
    _logger = fn or print


def log(*parts, sep=" ", end="\n"):
    text = sep.join(str(p) for p in parts)
    if _logger is print:
        print(text, end=end)
    else:
        _logger(text)


def check_stop():
    if _stop is not None and _stop.is_set():
        raise Stopped()


def sleep(seconds):
    """time.sleep that returns early (raising Stopped) when Stop is pressed."""
    end = time.time() + seconds
    while True:
        check_stop()
        left = end - time.time()
        if left <= 0:
            return
        time.sleep(min(left, 0.2))


# ---------------------------------------------------------------- network

PAGE_SIZE_DEFAULT = PAGE_SIZE
_slow = 1.0                   # current pause multiplier (raised by 429 responses)


def pause(seconds):
    sleep(seconds * _slow)


def _slow_down():
    global _slow
    new = min(_slow * SLOWDOWN_STEP, SLOWDOWN_MAX)
    if new > _slow:
        _slow = new
        log(f"    Rate-limited: pauses now {_slow:.1f}x longer for the rest of this run.")


def _retry_after(err):
    try:
        return min(int(err.headers.get("Retry-After", "")), 60)
    except (TypeError, ValueError, AttributeError):
        return None


def error_detail(err):
    """GtR's error message from an HTTPError body, if there is one."""
    try:
        body = json.loads(err.read().decode("utf-8", "replace"))
        return body.get("detailedDescription") or body.get("errorMessage") or ""
    except Exception:
        return ""


def get_json(url):
    """GET a GtR URL, retrying with backoff on timeouts, 429 and 5xx."""
    delay = 2
    for attempt in range(RETRIES + 1):
        req = urllib.request.Request(url, headers=HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if (e.code != 429 and e.code < 500) or attempt == RETRIES:
                raise
            if e.code == 429:
                _slow_down()
            wait, msg = _retry_after(e) or delay, f"HTTP {e.code}"
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError) as e:
            if attempt == RETRIES:
                raise
            wait, msg = delay, str(e)
        log(f"    {msg}; retrying in {wait}s (attempt {attempt + 2}/{RETRIES + 1})")
        sleep(wait)
        delay *= 2


def awards_url(term, page, size, filters, sortfield):
    params = [("query", term), ("page", page), ("size", size),
              ("sortfield", sortfield), ("sortorder", "D")]
    for name, values in filters.items():
        params += [(name, v) for v in values]      # repeated parameter = OR
    return f"{API}/awards?{urllib.parse.urlencode(params)}"


# ---------------------------------------------------------------- disk cache

class Cache:
    """Small JSON cache for award and organisation lookups. Failed lookups are not cached."""

    def __init__(self, path, refresh=False):
        self.path, self.data, self.dirty = path, {}, False
        if not refresh and os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    self.data = json.load(f)
                log(f"Loaded {len(self.data)} cached lookups from {path}")
            except (OSError, ValueError) as e:
                log(f"  Could not read cache {path} ({e}); starting afresh.")

    def get(self, key, lookup):
        if key in self.data:
            return self.data[key]
        value = lookup()
        if value is not None:
            self.data[key] = value
            self.dirty = True
        return value

    def save(self):
        if not self.dirty:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f)
        os.replace(tmp, self.path)
        self.dirty = False


# ---------------------------------------------------------------- record parsing

def iso_date(v):
    """'2020-10-01T00:00:00Z' -> '2020-10-01'."""
    return str(v or "")[:10]


def person_label(name):
    name = name or {}
    return name.get("preferredName") or " ".join(filter(None, [name.get("firstName"), name.get("surname")]))


def award_row(item, term):
    """One record from an award in the search results."""
    a = item.get("awardListItem") or item          # list entries wrap the award
    value = a.get("totalGrantValue", "")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    ui = a.get("uiPath") or ""
    return {
        "award_id": a.get("id", ""),
        "lead_org_id": a.get("leadOrgId", ""),
        "lead_person_id": a.get("leadPersonId", ""),
        "search_term": term,
        "grant_ref": a.get("grantRefNumber", ""),
        "title": a.get("projectTitle", ""),
        "pi": person_label(a.get("leadPersonName")),
        "lead_organisation": a.get("leadOrgName", ""),
        "lead_org_region": a.get("leadOrgRegion", ""),
        "department": "",                          # filled from the award detail
        "status": a.get("projectStatus", ""),
        "start": iso_date(a.get("startDate")),
        "end": iso_date(a.get("endDate")),
        "value_gbp": value,
        "category": a.get("grantCategory", ""),
        "funder": a.get("fundingOrgName", ""),
        "gtr_link": SITE + ui if ui else "",
        "abstract": "", "co_investigators": "", "lead_org_town": "",
        "lead_org_postcode": "", "lead_org_country": "", "project_partners": "",
        "co_investigator_list": [], "partner_list": [],
        "score": "", "matched_keywords": "", "new": "",
    }


def award_detail(cache, award_id):
    """Abstract plus person and organisation links from /awards/{id} (best effort)."""
    def lookup():
        try:
            d = get_json(f"{API}/awards/{urllib.parse.quote(award_id)}")
        except Exception:
            return None
        finally:
            pause(PAUSE_DETAIL)
        extra = d.get("projectAdditionalData") or {}
        people, orgs = [], []
        for link in d.get("links") or []:
            el = link.get("entityLink") or {}
            p, o = link.get("personListItem"), link.get("organisationListItem")
            if p:
                people.append({"id": p.get("id", ""), "name": person_label(p.get("personName")),
                               "rel": el.get("rel", ""), "relName": el.get("relName", "")})
            elif o:
                orgs.append({"name": o.get("name", ""), "region": o.get("region", ""),
                             "rel": el.get("rel", "")})
        return {"abstract": " ".join((extra.get("abstractText") or "").split()),
                "people": people, "orgs": orgs}
    return cache.get(f"award2:{award_id}", lookup) or {}


def org_detail(cache, org_id):
    """Postcode and country from /organisations/{id} (best effort)."""
    def lookup():
        try:
            o = get_json(f"{API}/organisations/{urllib.parse.quote(org_id)}")
        except Exception:
            return None
        finally:
            pause(PAUSE_DETAIL)
        return {"postcode": o.get("postcode", ""), "country": o.get("country", "")}
    return cache.get(f"org:{org_id}", lookup) or {}


def add_details(r, cache, coi_re, with_coi=True):
    """Fill a record's abstract, department, partners, co-investigators and lead
    organisation postcode/country from the (cached) detail lookups. Returns the person
    link types seen, for diagnostics."""
    d = award_detail(cache, r["award_id"]) if r.get("award_id") else {}
    r["abstract"] = d.get("abstract", "")
    people, orgs = d.get("people") or [], d.get("orgs") or []
    r["department"] = "; ".join(o["name"] for o in orgs if o["rel"] == "LEAD_RO_DEPARTMENT")
    r["partner_list"] = [{"name": o["name"], "region": o["region"]}
                         for o in orgs if o["rel"] == "PROJECT_PARTNER"]
    r["project_partners"] = "; ".join(
        p["name"] + (f" ({p['region']})" if p["region"] else "") for p in r["partner_list"])
    if with_coi:
        r["co_investigator_list"] = [
            p["name"] for p in people
            if p["id"] != r.get("lead_person_id") and (coi_re.search(p["rel"]) or coi_re.search(p["relName"]))]
        r["co_investigators"] = "; ".join(r["co_investigator_list"])
    if r.get("lead_org_id"):
        o = org_detail(cache, r["lead_org_id"])
        r["lead_org_postcode"] = o.get("postcode", "")
        r["lead_org_country"] = o.get("country", "")
    return {f"{p['rel']} ({p['relName']})" for p in people}


# ---------------------------------------------------------------- helpers

def split_list(s):
    return [x.strip() for x in (s or "").split(",") if x.strip()]


def norm_title(t):
    return " ".join((t or "").lower().split())


def slugify(s, n=40):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:n].strip("-") or "search"


def default_outfile(terms, using_defaults, folder=None):
    date = datetime.date.today().isoformat()
    slug = "default-terms" if using_defaults else slugify(terms[0])
    if not using_defaults and len(terms) > 1:
        slug += f"-plus{len(terms) - 1}"
    folder = folder or ""
    name, n = os.path.join(folder, f"gtr_{date}_{slug}.csv"), 2
    while os.path.exists(name):
        name, n = os.path.join(folder, f"gtr_{date}_{slug}_{n}.csv"), n + 1
    return name


def _phrase_pattern(phrase):
    """Whole-word pattern for a keyword or phrase: plural -s/-es allowed, spaces and
    hyphens interchangeable ('break junction' = 'break-junctions'), nothing else
    ('sensor' does not match 'sensory')."""
    words = [re.escape(w) for w in re.split(r"[\s-]+", phrase.lower().strip()) if w]
    return re.compile(r"\b" + r"[\s-]+".join(words) + r"(?:s|es)?\b")


def make_scorer(keywords, exclude=()):
    """Each keyword scores 2 if in the title, 1 if in the abstract. Whole words only,
    and any excluded phrase is blanked out of the text before matching."""
    pats = [(k, _phrase_pattern(k)) for k in keywords]
    excl = [_phrase_pattern(e) for e in exclude]

    def clean(text):
        text = text.lower()
        for pat in excl:
            text = pat.sub(" ", text)
        return text

    def score(title, abstract):
        t, a = clean(title), clean(abstract)
        total, hits = 0, []
        for k, pat in pats:
            s = (2 if pat.search(t) else 0) + (1 if pat.search(a) else 0)
            if s:
                total += s
                hits.append(k)
        return total, "; ".join(hits)
    return score


def score_rows(rows, keywords=None, exclude=None):
    """Set score and matched_keywords on each record (in place) from its title and abstract.
    keywords=None: personal defaults, else the words of each record's search terms.
    exclude=None: personal defaults, else none. No API calls."""
    if keywords is None:
        terms = []
        for r in rows:
            terms += [t.strip() for t in r.get("search_term", "").split(";")]
        keywords = default_keywords(terms)
    scorer = make_scorer(keywords, default_exclude() if exclude is None else exclude)
    for r in rows:
        r["score"], r["matched_keywords"] = scorer(r.get("title", ""), r.get("abstract", ""))
    return rows


def load_known(paths):
    """Grant refs and normalised titles from earlier result files."""
    refs, titles = set(), set()
    for path in paths:
        if not os.path.exists(path):
            raise FileNotFoundError(f"Comparison file not found: {path}")
        with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
            for row in csv.DictReader(f):
                for field in ("grant_ref", "other_refs"):
                    refs.update(r.strip() for r in (row.get(field) or "").split(";") if r.strip())
                if row.get("title"):
                    titles.add(norm_title(row["title"]))
    log(f"Comparing against {len(refs)} grant refs from {len(paths)} earlier file(s).")
    return refs, titles


def is_known(r, known):
    """True if a record's grant ref, other refs or title appear in load_known()'s result."""
    refs = [r["grant_ref"]] + [x.strip() for x in r.get("other_refs", "").split(";") if x.strip()]
    return any(x in known[0] for x in refs if x) or norm_title(r["title"]) in known[1]


def merge_duplicates(rows):
    """Joint grants appear once per institution with the same title. Keep one row per
    title (the first, usually the lead), and record the other grant refs and search terms."""
    merged, by_title = [], {}
    for r in rows:
        key = norm_title(r["title"])
        if key in by_title:
            keep = by_title[key]
            if r["grant_ref"] and r["grant_ref"] != keep["grant_ref"]:
                keep["other_refs"] = "; ".join(filter(None, [keep.get("other_refs"), r["grant_ref"]]))
            if r["search_term"] not in keep["search_term"]:
                keep["search_term"] += "; " + r["search_term"]
            continue
        r["other_refs"] = ""
        by_title[key] = r
        merged.append(r)
    log(f"Removed {len(rows) - len(merged)} duplicate entries (same project at partner institutions); "
          f"{len(merged)} unique projects left.")
    return merged


def sort_rows(rows, how):
    def num(v):
        return v if isinstance(v, (int, float)) else -1
    if how == "score":
        rows.sort(key=lambda r: (num(r["score"]), r["start"]), reverse=True)
    elif how == "recent":
        rows.sort(key=lambda r: (r["start"], r["end"]), reverse=True)
    elif how == "ending":
        rows.sort(key=lambda r: (r["end"], r["start"]), reverse=True)
    elif how == "value":
        rows.sort(key=lambda r: num(r["value_gbp"]), reverse=True)
    # "gtr": keep the order GtR returned


def write_csv(rows, outfile):
    """Write records to a CSV that opens cleanly in Excel. Extra fields are left out."""
    with open(outfile, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def build_parser():
    ap = argparse.ArgumentParser(description="Search UKRI Gateway to Research (API v3) and save a CSV.")
    ap.add_argument("terms", nargs="*", help="search terms (default: the built-in list)")
    g = ap.add_argument_group("which projects are fetched (filtered by GtR)")
    g.add_argument("--funder", default=None,
                   help='funders, comma-separated, e.g. "ESRC,Innovate UK"; "all" for every funder '
                        '(default: all, or "funder" in gtr_defaults.json)')
    g.add_argument("--status", choices=list(STATUSES), default=DEFAULT_STATUS,
                   help=f"project status (default {DEFAULT_STATUS})")
    g.add_argument("--since", type=int, metavar="YEAR", help="projects starting in or after YEAR")
    g.add_argument("--until", type=int, metavar="YEAR", help="projects starting in or before YEAR")
    g.add_argument("--region", help='lead organisation regions, comma-separated, e.g. "North West"')
    g.add_argument("--category", help='grant categories, comma-separated, e.g. "Research Grant,Fellowship"')
    g.add_argument("--amount", help="value bands, comma-separated: " + ", ".join(AMOUNTS))
    g.add_argument("--fetch", choices=list(FETCH_FIELDS), default=DEFAULT_FETCH,
                   help="which matches GtR returns first (default relevance)")
    g.add_argument("--pages", type=int, default=DEFAULT_PAGES, help="pages per term")
    o = ap.add_argument_group("output")
    o.add_argument("--sort", choices=SORTS, default=DEFAULT_SORT,
                   help="CSV order (default: score with scoring on, gtr with scoring off)")
    o.add_argument("--score", dest="score", action="store_true", default=USE_SCORING,
                   help="score by keywords" + (" (default)" if USE_SCORING else ""))
    o.add_argument("--no-score", dest="score", action="store_false",
                   help="skip keyword scoring" + ("" if USE_SCORING else " (default)"))
    o.add_argument("--keywords", help="comma-separated relevance keywords (default: the words of the "
                                      "search terms, or \"keywords\" in gtr_defaults.json)")
    o.add_argument("--exclude", help="comma-separated phrases to ignore when scoring "
                                     "(default: none, or \"exclude\" in gtr_defaults.json)")
    o.add_argument("--no-coi", action="store_true", help="leave out co-investigators")
    o.add_argument("--quick", action="store_true",
                   help="skip per-project lookups: no abstract, co-investigators, score or postcode")
    o.add_argument("--compare", nargs="+", metavar="CSV", help="earlier result files to flag new projects against")
    o.add_argument("--out", help="output CSV (default: dated name that never overwrites)")
    o.add_argument("--out-dir", metavar="FOLDER", help="folder for the output CSV (default: current folder)")
    o.add_argument("--refresh", action="store_true", help="ignore the disk cache")
    o.add_argument("--list-values", action="store_true",
                   help="list the funders, categories, regions etc. GtR has for these terms and "
                        "filters, with counts, then stop (no CSV)")
    o.add_argument("--version", action="store_true",
                   help="show the installed version and whether a newer release exists, then stop")
    o.add_argument("--no-update-check", action="store_true",
                   help="don't check GitHub for a newer release")
    return ap


def finalise_args(args):
    """Check option combinations and fill in dependent defaults. Raises ValueError."""
    mine = personal_defaults()
    args.terms = [t.strip() for t in (args.terms or []) if t and t.strip()]
    args.using_defaults = False
    if not args.terms:
        args.terms = list(mine.get("terms") or DEFAULT_TERMS)
        args.using_defaults = bool(args.terms)
    if not args.terms:
        raise ValueError('Give at least one search term, e.g. python gtr_search.py "dark matter" '
                         '"gravitational waves"')
    if not args.funder:
        args.funder = mine.get("funder") or DEFAULT_FUNDERS
    bad = [a for a in split_list(args.amount) if a not in AMOUNTS]
    if bad:
        raise ValueError(f"Unknown value band(s) {', '.join(bad)}; use {', '.join(AMOUNTS)}")
    if args.since and args.until and args.since > args.until:
        raise ValueError("The 'since' start year is later than the 'until' start year.")
    if args.pages < 1:
        raise ValueError("Pages per term must be at least 1.")
    if args.quick:
        args.score, args.no_coi = False, True
    if args.sort is None:
        args.sort = "score" if args.score else "gtr"
    elif args.sort == "score" and not args.score:
        log("Note: sorting by score needs keyword scoring, which is off; sorting by most recent instead.")
        args.sort = "recent"
    return args


def parse_args():
    ap = build_parser()
    args = ap.parse_args()
    if args.version:
        print(f"GtR Search {__version__}")
        info = check_for_update(force=True)
        if info["status"] == "update_available":
            print(update_message(info))
        elif info["status"] == "up_to_date":
            print("This is the latest version.")
        else:
            print("Could not check for a newer version (no connection to GitHub).")
        sys.exit(0)
    try:
        return finalise_args(args)
    except ValueError as e:
        ap.error(str(e))


def make_args(**options):
    """Options for run() or collect() without a command line (used by the GUI and the
    connector). Takes the same names as the command-line options, e.g.
    make_args(terms=[...], funder="all", status="active"), plus cache_file."""
    args = build_parser().parse_args([])
    args.terms = None
    for key, value in options.items():
        if not hasattr(args, key) and key not in ("cache_file",):
            raise TypeError(f"Unknown option: {key}")
        setattr(args, key, value)
    return finalise_args(args)


def build_filters(args):
    filters = {}
    if (args.funder or "all").strip().lower() not in ("", "all"):
        filters["funder"] = split_list(args.funder)
    if STATUSES[args.status]:
        filters["status"] = STATUSES[args.status]
    if args.since or args.until:
        this_year = datetime.date.today().year
        first = args.since or 2006               # earliest year GtR accepts
        last = args.until or max(this_year + 5, first)
        filters["year"] = [str(y) for y in range(first, last + 1)]
    for name in ("region", "category", "amount"):
        if getattr(args, name):
            filters[name] = split_list(getattr(args, name))
    return filters


def describe_filters(filters):
    shown = {k: (v if k != "year" else [f"{v[0]}-{v[-1]}"]) for k, v in filters.items()}
    return "; ".join(f"{k}={', '.join(v)}" for k, v in shown.items()) or "none"


# ---------------------------------------------------------------- searching

def search(terms, filters, pages, sortfield):
    global PAGE_SIZE
    seen, rows, checked = set(), [], False
    for term in terms:
        page = 1
        while page <= pages:
            check_stop()
            try:
                data = get_json(awards_url(term, page, PAGE_SIZE, filters, sortfield))
            except urllib.error.HTTPError as e:
                detail = error_detail(e)
                if e.code == 400 and PAGE_SIZE > 20 and not checked:
                    log(f"  GtR refused page size {PAGE_SIZE} ({detail or 'HTTP 400'}); using 20 instead.")
                    PAGE_SIZE, checked = 20, True
                    continue
                if e.code != 404:
                    log(f"  '{term}' page {page}: request failed ({e}{': ' + detail if detail else ''})")
                break
            except Stopped:
                raise
            except Exception as e:
                log(f"  '{term}' page {page}: request failed ({e})")
                break
            items = data.get("awardList") or []
            paging = data.get("paging") or {}
            if not checked:
                checked = True
                got = paging.get("size")
                if got and got != PAGE_SIZE:
                    log(f"  Note: GtR returned pages of {got}, not {PAGE_SIZE}.")
                    PAGE_SIZE = got
                if items and not (items[0].get("awardListItem") or {}).get("projectTitle"):
                    log("  Unexpected response format. Keys returned:", sorted(items[0].keys()))
            if not items:
                break
            kept = 0
            for item in items:
                r = award_row(item, term)
                if not r["award_id"] or r["award_id"] in seen:
                    continue
                seen.add(r["award_id"])
                rows.append(r)
                kept += 1
            total = paging.get("totalSize", "?")
            log(f"  '{term}' page {page}: {len(items)} projects, {kept} new kept ({total} matches in GtR)")
            # Past the last page GtR repeats the last page, so stop using its page count
            if page >= (paging.get("totalPages") or page) or page * PAGE_SIZE >= MAX_RESULTS:
                break
            page += 1
            pause(PAUSE_PAGE)
        pause(PAUSE_PAGE)
    return rows


def collect_values(terms, filters):
    """Facet values (funder, category, region, ...) GtR reports for each search, summed
    across the search terms. One small request per term.
    Returns {"per_term": {term: matches}, "matches": total, "facets": {name: [(value, count)]}}."""
    totals, per_term, matches = {}, {}, 0
    for term in terms:
        check_stop()
        data = None
        for size in (1, 20):                       # tiny page; 20 if GtR refuses size=1
            try:
                data = get_json(awards_url(term, 1, size, filters, "score"))
                break
            except urllib.error.HTTPError as e:
                if e.code != 400:
                    log(f"  '{term}': request failed ({e})")
                    break
            except Stopped:
                raise
            except Exception as e:
                log(f"  '{term}': request failed ({e})")
                break
        if data is None:
            continue
        n = (data.get("paging") or {}).get("totalSize", 0) or 0
        per_term[term] = n
        matches += n
        log(f"  '{term}': {n} matches")
        for facet in data.get("facets") or []:
            name = facet.get("facetName") or "?"
            bucket = totals.setdefault(name, {})
            for v in facet.get("values") or []:
                key = str(v.get("value", ""))
                bucket[key] = bucket.get(key, 0) + (v.get("count") or 0)
        pause(PAUSE_PAGE)
    facets = {name: sorted(vals.items(), key=lambda kv: (-kv[1], kv[0])) for name, vals in totals.items()}
    return {"per_term": per_term, "matches": matches, "facets": facets}


def print_values(result, n_terms):
    if not result["facets"]:
        log("GtR returned no value lists for these searches." if result["per_term"] else "No value lists retrieved.")
        return
    note = " (counts summed across terms, so a project matching two terms counts twice)" if n_terms > 1 else ""
    log(f"\n{result['matches']} matches in total{note}.")
    for name in sorted(result["facets"]):
        log(f"\n{name}:")
        for value, count in result["facets"][name]:
            log(f"  {count:>7}  {value}")
    if _logger is print:
        log('\nUse these exactly as shown, e.g. --category "Research Grant" or --funder "Innovate UK".')


def _print_progress(i, n, remaining, r):
    title = r["title"][:45] + ("..." if len(r["title"]) > 45 else "")
    log(f"  [{i}/{n}] {i * 100 // n:3d}%  ~{int(remaining // 60)}m{int(remaining % 60):02d}s left  "
        f"{r['grant_ref'] or '-':<14} {r['pi'] or '?':<22.22} "
        f"{r['lead_organisation'] or '?':<22.22} {title}")


def _begin(stop):
    """Reset per-run state (stop event, rate-limit slowdown, page size)."""
    global _stop, _slow, PAGE_SIZE
    _stop, _slow, PAGE_SIZE = stop, 1.0, PAGE_SIZE_DEFAULT


def collect(args, progress=None, stop=None):
    """Search GtR as described by args (from parse_args() or make_args()) and return the
    records, without writing a file. args.list_values is ignored; see collect_values().

    Returns {"rows", "terms", "using_defaults", "filters", "dropped", "stopped",
    "stopped_early", "compared", "person_rels"}. "stopped_early" means Stop came before
    any project was looked up (rows is then empty). Rows are merged, looked up, scored
    and marked new/old, in GtR's order (use sort_rows()). Each row has the CSV columns
    plus award_id, lead_org_id, lead_person_id, co_investigator_list and partner_list.
    Raises FileNotFoundError if a comparison file is missing."""
    _begin(stop)
    using_defaults = getattr(args, "using_defaults", False)
    terms = args.terms
    if not terms:
        raise ValueError("Give at least one search term.")
    filters = build_filters(args)
    out = {"rows": [], "terms": terms, "using_defaults": using_defaults, "filters": filters,
           "dropped": 0, "stopped": False, "stopped_early": False, "compared": False,
           "person_rels": set()}
    known = load_known(args.compare) if args.compare else None
    out["compared"] = bool(known)
    log("Filters:", describe_filters(filters), f"| fetching by {args.fetch} | sorting by {args.sort}")

    try:
        rows = search(terms, filters, args.pages, FETCH_FIELDS[args.fetch])
    except Stopped:
        out["stopped"] = out["stopped_early"] = True
        return out
    if not rows:
        return out
    rows = merge_duplicates(rows)

    cache = Cache(getattr(args, "cache_file", None) or CACHE_FILE, refresh=args.refresh)
    coi_re = re.compile(COI_PATTERN, re.I)
    n = len(rows)
    log(f"Looking up abstracts, co-investigators and postcodes for {n} projects..."
        if not args.quick else f"Quick mode: no per-project lookups for {n} projects.")
    done, t0 = [], time.time()
    try:
        for i, r in enumerate(rows, 1):
            check_stop()
            # Backstop for the year filter (GtR filters by start year already)
            year = r["start"][:4]
            if year.isdigit() and ((args.since and int(year) < args.since) or
                                   (args.until and int(year) > args.until)):
                out["dropped"] += 1
                continue
            if not args.quick:
                out["person_rels"] |= add_details(r, cache, coi_re, with_coi=not args.no_coi)
            if known:
                r["new"] = "no" if is_known(r, known) else "yes"
            done.append(r)

            elapsed = time.time() - t0
            remaining = elapsed / i * (n - i)
            if progress:
                progress(i, n, remaining, r)
            elif not args.quick:
                _print_progress(i, n, remaining, r)
            if i % 25 == 0:
                cache.save()
    except (KeyboardInterrupt, Stopped):
        log(f"\nStopped. Keeping the {len(done)} projects looked up so far (re-runs reuse the cache).")
        out["stopped"] = True
    finally:
        cache.save()

    if args.score:
        keywords = split_list(args.keywords) if args.keywords else default_keywords(terms)
        exclude = split_list(args.exclude) if args.exclude is not None else default_exclude()
        out["keywords"], out["exclude"] = keywords, exclude
        score_rows(done, keywords, exclude)
    out["rows"] = done
    return out


# ---------------------------------------------------------------- main

def run(args, progress=None, stop=None):
    """Run a search (or a value listing) described by args, from parse_args() or make_args(),
    and write the CSV.

    progress(i, n, seconds_left, row) is called after each project's lookups; without it,
    progress lines are logged. stop is a threading.Event; setting it ends the run early.
    Returns a dict with "outfile", "saved", "new", "dropped", "stopped", "rows" (the records
    written, in CSV order) and "values" (for a value listing).
    Raises FileNotFoundError if a comparison file is missing."""
    result = {"outfile": None, "saved": 0, "new": None, "dropped": 0, "stopped": False,
              "values": None, "rows": []}

    if args.list_values:
        _begin(stop)
        terms = args.terms
        filters = build_filters(args)
        log("Filters:", describe_filters(filters))
        try:
            result["values"] = collect_values(terms, filters)
        except Stopped:
            log("Stopped.")
            result["stopped"] = True
            return result
        print_values(result["values"], len(terms))
        return result

    if args.compare:                                 # fail before any network calls
        for path in args.compare:
            if not os.path.exists(path):
                raise FileNotFoundError(f"Comparison file not found: {path}")
    if args.out_dir:
        os.makedirs(args.out_dir, exist_ok=True)

    got = collect(args, progress=progress, stop=stop)
    if got["stopped_early"]:
        log("Stopped before any projects were looked up; no file written.")
        result["stopped"] = True
        return result
    done = got["rows"]
    if not done and not got["dropped"]:
        log("No results. If every request failed, check your internet connection.")
        return result

    outfile = (os.path.join(args.out_dir or "", args.out) if args.out
               else default_outfile(got["terms"], got["using_defaults"], args.out_dir))
    sort_rows(done, args.sort)
    write_csv(done, outfile)

    funders = got["filters"].get("funder")
    msg = f"Saved {len(done)} {', '.join(funders) if funders else 'UKRI'} projects to {outfile}"
    if got["dropped"]:
        msg += f" ({got['dropped']} dropped by the year check)"
    if got["compared"]:
        result["new"] = sum(r["new"] == "yes" for r in done)
        msg += f"; {result['new']} new since the compared files"
    log(msg + ".")
    if args.score and not args.keywords and got.get("keywords"):
        log("  Scored with: " + ", ".join(got["keywords"]) + "  (set your own with --keywords)")
    if got["person_rels"] and _logger is print:   # diagnostics for the command line only
        log("  Person link types seen:", ", ".join(sorted(got["person_rels"])))
    if (_logger is print and not args.quick and not args.no_coi and done
            and not any(r["co_investigators"] for r in done)):
        log("  Note: no co-investigators found. If a co-investigator type is listed above, "
            "adjust COI_PATTERN to match it.")
    result.update(outfile=outfile, saved=len(done), dropped=got["dropped"], stopped=got["stopped"],
                  rows=done)
    return result


def main():
    args = parse_args()
    try:
        run(args)
    except FileNotFoundError as e:
        sys.exit(str(e))
    except KeyboardInterrupt:
        sys.exit("\nStopped before any projects were looked up; no file written.")
    if not args.no_update_check:
        msg = update_message(check_for_update())
        if msg:
            log("\n" + msg)


if __name__ == "__main__":
    main()
