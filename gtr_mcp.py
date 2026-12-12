"""
GtR Search connector for Claude (MCP server, stdio).

Lets Claude search UKRI Gateway to Research through gtr_search.py: search, narrow and
re-rank results, read full awards, summarise the landscape, list partners, export CSVs,
list saved searches and check for updates. Claude Desktop starts it; see the README and
docs/gtr-search-guide.pdf for setup (add_to_claude_desktop.py).

Needs Python 3.10+ and the MCP SDK:  pip install -r requirements-mcp.txt
Needs gtr_search.py 1.2.0 or later in the same folder.

Saved searches ("search 1", "search 2", ...; files r1.json, r2.json) and the lookup cache
are kept in Documents\\GtR Search, shared with the desktop app, for KEEP_DAYS days.
CSV exports go to the folder Claude is given, else to GTR_EXPORT_DIR (set in the Claude
Desktop config entry by add_to_claude_desktop.py --export-dir); with neither, Claude asks.
Every tool takes a "purpose" sentence, so permission prompts say in plain words what the
call will do. Messages go to stderr: stdout carries the connection to Claude.
"""
__version__ = "1.1.0"

import datetime
import functools
import json
import os
import re
import sys
import threading
import time
from typing import Annotated

from pydantic import Field

import gtr_search as gs
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

# ---------------------------------------------------------------- settings

DEFAULT_LIMIT = 30            # rows shown per list
DEFAULT_PAGES = 2             # GtR result pages per term (100 projects each)
MAX_PAGES = 10
DEFAULT_MAX_LOOKUPS = 150     # new (uncached) detail lookups per call
MAX_LOOKUPS = 1000
KEEP_DAYS = 7                 # saved searches older than this are deleted at start-up
EXPORT_ENV = "GTR_EXPORT_DIR"  # default export folder, set in the Claude Desktop config entry
TITLE_CHARS = 80
SNIPPET_WORDS = 22
COMPANY_RE = re.compile(r"\b(ltd|limited|plc|llp|llc|inc|gmbh|ag|bv|sas|s\.?a\.?)\b\.?", re.I)
ACADEMIC_RE = re.compile(r"universit|college|institute|school|hospital|council|trust\b", re.I)
STARTED_WITH = {"gtr_mcp": __version__, "gtr_search": gs.__version__}

INSTRUCTIONS = """Searches UKRI Gateway to Research (GtR), the database of UK research council and
Innovate UK awards. Typical use: map the funded landscape around a research topic, check
whether something has been funded, and find academic or industry partners.

- Every tool takes "purpose": one plain sentence, for someone who has not followed the chat,
  saying what the call will do. Name the search by its topic and number, the number of
  projects, and for exports the folder. It is shown to the user when they approve the call.
- search_awards first. GtR matches the words of each term strictly, so pass several short
  terms (2-3 words) rather than one long one. Use the user's keywords for ranking if they
  give any; otherwise the words of the search terms are used.
- Each search is saved and numbered: "search 1", "search 2", ... Refer to them by topic and
  number ("your exoplanet search (search 3)"), never by internal codes. The other tools use
  the latest search unless you pass "search" (a number, "search 3", or words from its
  topic). If it is unclear which search the user means, call list_searches or ask.
- Rows include a short snippet of the abstract around the matched keywords; use it to judge
  relevance, and get_awards for the full abstract of the ones that matter.
- refine_results narrows, re-ranks or pages a search without new GtR requests.
- landscape_stats and partner_list summarise a search; export_csv saves it for Excel. If the
  user names a folder, pass it as "folder". Otherwise the default export folder is used; if
  none is set nothing is saved and you ask the user where to save.
- Projects whose details are still pending (abstract not yet fetched, because of the
  per-call lookup cap) are scored on their title only; refine_results with
  fetch_details=true fetches the rest.
- Numeric grant refs (e.g. 2599507) are PhD studentships: no PI and no value. Drop them with
  refine_results(exclude_categories=["Studentship"]) when they crowd the list.
- Loose matches bring in off-topic projects; give partner_list and landscape_stats a
  min_score (or refine first) so they count only relevant ones.
- A result that starts with "Note for the user:" carries an update notice: pass it on once.
GtR data: UKRI, Open Government Licence v3.0."""

Purpose = Annotated[str, Field(description=(
    "One plain sentence for the user saying what this call will do, naming the search by "
    "topic and number, e.g. 'Save your exoplanet search (search 3, 46 projects) as a "
    "spreadsheet in Downloads'. Shown when the user approves the call."))]
SearchRef = Annotated[str | None, Field(description=(
    "Which saved search: its number ('3' or 'search 3') or words from its topic. "
    "Leave out for the latest search."))]

# ---------------------------------------------------------------- set-up

gs.set_logger(lambda text: print(text, file=sys.stderr, flush=True))
_lock = threading.Lock()      # gtr_search keeps per-run state in module globals
_update_noted = False         # the update notice is added to one result per session


def results_dir():
    folder = os.path.join(gs.data_dir(), "mcp_results")
    os.makedirs(folder, exist_ok=True)
    return folder


def purge_old():
    cutoff = time.time() - KEEP_DAYS * 86400
    for name in os.listdir(results_dir()):
        path = os.path.join(results_dir(), name)
        if re.fullmatch(r"r\d+\.json", name) and os.path.getmtime(path) < cutoff:
            try:
                os.remove(path)
            except OSError:
                pass


class ToolError(Exception):
    """A problem to report to Claude as a plain sentence."""


def update_note():
    """'Note for the user: ...' once per session if a newer release exists, else ''."""
    global _update_noted
    if _update_noted:
        return ""
    _update_noted = True
    msg = gs.update_message(gs.check_for_update())
    return f"Note for the user: {msg}\n\n" if msg else ""


def tool_body(fn):
    """Run one tool at a time; turn errors into readable messages; add the update notice."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _lock:
            try:
                out = fn(*args, **kwargs)
            except ToolError as e:
                return f"Error: {e}"
            except (FileNotFoundError, ValueError) as e:
                return f"Error: {e}"
            except Exception as e:
                print(f"Unexpected error in {fn.__name__}: {e!r}", file=sys.stderr, flush=True)
                return f"Error: something went wrong ({type(e).__name__}: {e}). Try again or narrow the request."
            if fn.__name__ != "check_for_updates":
                try:
                    out = update_note() + out
                except Exception:
                    pass
            return out
    return wrapper


# ---------------------------------------------------------------- saved searches

def _numbers():
    return sorted(int(m.group(1)) for m in (re.fullmatch(r"r(\d+)\.json", n)
                                            for n in os.listdir(results_dir())) if m)


def _path(num):
    return os.path.join(results_dir(), f"r{num}.json")


def _read(num):
    with open(_path(num), encoding="utf-8") as f:
        data = json.load(f)
    data["num"] = num                                   # searches saved by 1.0.x lack these
    data.setdefault("id", f"r{num}")
    if not data.get("name"):
        data["name"] = set_name((data.get("params") or {}).get("terms"))
    if isinstance(data.get("parent"), str):
        data["parent"] = int(re.sub(r"\D", "", data["parent"]) or 0) or None
    return data


def save_set(data):
    path = _path(data["num"])
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def label(data):
    return f"search {data['num']}"


def resolve(ref):
    """The saved search a reference points to: None/'' = latest; '3', 'search 3', 'r3',
    '#3', 'search 3: exoplanets ...' = number 3; other text = latest search whose topic
    contains it."""
    nums = _numbers()
    if not nums:
        raise ToolError("There are no saved searches yet (they are kept for "
                        f"{KEEP_DAYS} days). Run a search first.")
    text = (ref or "").strip()
    if not text or text.lower() in ("latest", "last", "the latest", "the last one"):
        return _read(nums[-1])
    m = re.match(r"(?i)^\s*(?:search|result(?:s| set)?|r|#|no\.?)?\s*(\d+)\b", text)
    if m:
        num = int(m.group(1))
        if num not in nums:
            raise ToolError(f"Search {num} is not saved (any more). Saved searches: "
                            + ", ".join(str(n) for n in nums[-15:]) + ". Searches are kept for "
                            f"{KEEP_DAYS} days.")
        return _read(num)
    words = text.lower()
    for num in reversed(nums):
        try:
            data = _read(num)
        except (OSError, ValueError):
            continue
        if words in (data.get("name", "") + " " + data.get("describe", "")).lower():
            return data
    raise ToolError(f"No saved search matches '{text}'. Use list_searches to see them.")


def make_set(rows, **info):
    num = max(_numbers(), default=0) + 1
    data = {"id": f"r{num}", "num": num,
            "created": datetime.datetime.now().isoformat(timespec="seconds"), "rows": rows}
    data.update(info)
    save_set(data)
    return data


def set_name(terms):
    terms = terms or ["search"]
    return terms[0] + (f" (+{len(terms) - 1} more)" if len(terms) > 1 else "")


# ---------------------------------------------------------------- lookups

def look_up(rows, max_lookups):
    """Fill details for rows not yet done. Cached lookups are free; at most max_lookups
    uncached ones. Returns (new lookups made, rows still pending)."""
    cache = gs.Cache(gs.shared_cache_file())
    coi_re = re.compile(gs.COI_PATTERN, re.I)
    made = pending = 0
    try:
        for r in rows:
            if r.get("details") == "done" or not r.get("award_id"):
                continue
            uncached = f"award2:{r['award_id']}" not in cache.data
            if uncached and made >= max_lookups:
                r["details"] = "pending"
                pending += 1
                continue
            gs.add_details(r, cache, coi_re)
            r["details"] = "done"
            if uncached:
                made += 1
                if made % 25 == 0:
                    cache.save()
    finally:
        cache.save()
    return made, pending


def check_range(name, value, low, high):
    if value is None or not low <= value <= high:
        raise ToolError(f"{name} must be between {low} and {high}.")


def as_list(value):
    """Accept a list or a comma-separated string."""
    if value is None:
        return None
    if isinstance(value, str):
        return gs.split_list(value)
    return [str(v).strip() for v in value if str(v).strip()]


# ---------------------------------------------------------------- formatting

def pl(n, word):
    """'1 project', '2 projects'."""
    if n == 1:
        return f"{n} {word}"
    return f"{n} {word}{'es' if word.endswith(('ch', 'sh', 's', 'x')) else 's'}"


def money(v):
    if not isinstance(v, (int, float)):
        return ""
    if v >= 1e6:
        return f"£{v / 1e6:.1f}m"
    if v >= 1e3:
        return f"£{v / 1e3:.0f}k"
    return f"£{v:.0f}"


def ym(date):
    return (date or "")[:7]


def short(text, n):
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def cell(text):
    return " ".join(str(text or "").replace("\t", " ").split())


def snippet(abstract, keywords):
    """About SNIPPET_WORDS words of the abstract around the first keyword found."""
    words = (abstract or "").split()
    if not words:
        return ""
    low = " ".join(words).lower()
    pos = None
    for k in keywords or []:
        m = gs._phrase_pattern(k).search(low)
        if m and (pos is None or m.start() < pos):
            pos = m.start()
    start = 0 if pos is None else max(0, low[:pos].count(" ") - 7)
    part = words[start:start + SNIPPET_WORDS]
    return ("…" if start else "") + " ".join(part) + ("…" if start + SNIPPET_WORDS < len(words) else "")


def heading(data, extra=""):
    """'Search 4 · exoplanet atmospheres (+1 more) · ...' with where it came from."""
    head = f"Search {data['num']} · {data.get('name', '')}"
    if data.get("parent"):
        head += f" (from search {data['parent']}: {data.get('change', 'refined')})"
    return head + extra


def format_list(data, rows, offset, limit, snippets, note=""):
    total = len(rows)
    shown = rows[offset:offset + limit]
    pending = sum(r.get("details") == "pending" for r in rows)
    head = heading(data, f" · {pl(total, 'project')}")
    if data.get("found") and data["found"] != total and not data.get("parent"):
        gone = data["found"] - total
        head += f" ({data['found']} found, {gone} joint grant{'s' if gone != 1 else ''} merged or dropped)"
    head += f" · sorted by {data.get('sort', 'score')}"
    head += f" · showing {offset + 1}–{offset + len(shown)}" if shown else " · none to show"
    lines = [head, f"Searched: {data.get('describe', '')}"]
    kws = data.get("keywords") or []
    if kws:
        lines.append("Ranked by: " + ", ".join(kws)
                     + (" (the words of the search terms)" if data.get("kw_from_terms") else ""))
    if pending:
        lines.append(f"{pl(pending, 'project')} with details pending (scored on title only); "
                     f"refine_results with fetch_details=true fetches them.")
    if note:
        lines.append(note)
    if shown:
        lines.append("#\tref\ttitle\tpi\torganisation\tstart\tend\tvalue\tstatus\tscore\tmatched")
    for i, r in enumerate(shown, offset + 1):
        score = "" if r.get("score") in ("", None) else str(r["score"])
        if r.get("details") == "pending" and score:
            score += "*"
        lines.append("\t".join(cell(x) for x in (
            i, r["grant_ref"], short(r["title"], TITLE_CHARS), r["pi"], r["lead_organisation"],
            ym(r["start"]), ym(r["end"]), money(r["value_gbp"]), r["status"], score,
            r.get("matched_keywords", ""))))
        if snippets:
            s = snippet(r.get("abstract"), [k for k in kws if k in (r.get("matched_keywords") or "")] or kws)
            if s:
                lines.append("\t" + s)
    if offset + len(shown) < total:
        lines.append(f"{total - offset - len(shown)} more: refine_results with offset="
                     f"{offset + len(shown)} shows the next ones.")
    return "\n".join(lines)


def describe(params):
    parts = [", ".join(f"'{t}'" for t in params["terms"])]
    f = params.get("funders") or "all"
    parts.append("all funders" if f.lower() == "all" else f)
    for key in ("status", "since", "until", "regions", "categories", "amounts"):
        v = params.get(key)
        if v and v != "both":
            parts.append(f"{key} {', '.join(v) if isinstance(v, list) else v}")
    return " · ".join(str(p) for p in parts)


# ---------------------------------------------------------------- server

mcp = MCPServer("gtr-search", instructions=INSTRUCTIONS, version=__version__)


def read_only(title):
    """Reads public GtR data; only writes its own cache and saved-search files."""
    return ToolAnnotations(title=title, read_only_hint=True, destructive_hint=False,
                           idempotent_hint=True, open_world_hint=True)


@mcp.tool(title="Search GtR", annotations=read_only("Search GtR"), structured_output=False)
@tool_body
def search_awards(purpose: Purpose, terms: list[str], funders: str = "all", status: str = "both",
                  since: int | None = None, until: int | None = None,
                  regions: list[str] | None = None, categories: list[str] | None = None,
                  amounts: list[str] | None = None, fetch: str = "relevance",
                  pages: int = DEFAULT_PAGES, keywords: list[str] | None = None,
                  exclude: list[str] | None = None, sort: str = "score",
                  limit: int = DEFAULT_LIMIT, snippets: bool = True,
                  max_lookups: int = DEFAULT_MAX_LOOKUPS) -> str:
    """Search GtR awards and return a ranked list, saved as a new numbered search.

    terms: search terms, each searched separately; short 2-3 word phrases work best.
    funders: comma-separated, e.g. "ESRC,Innovate UK", or "all" (default).
    status: active, closed or both. since/until: project start years.
    regions: lead organisation regions, e.g. ["North West"]. categories: award types, e.g.
    ["Research Grant", "Fellowship"]. amounts: value bands lt100k, 100k-1m, 1m-10m, gte10m.
    Use available_values to see exact region/category spellings.
    fetch: which matches GtR returns first: relevance, recent, ending or value.
    pages: GtR pages per term, 100 projects each (default 2, max 10; more is slower).
    keywords/exclude: relevance scoring (keyword 2 points in title, 1 in abstract; exclude
    phrases are ignored before scoring). Leave keywords out to rank by the words of the
    search terms (or the user's saved defaults).
    sort: score, recent, ending, value or gtr. limit: rows shown (default 30).
    snippets: show ~20 words of abstract under each row (default true).
    max_lookups: new abstract lookups this call (default 150, ~0.5 s each; cached ones are
    free). Use 0 for a quick title-only list; raise it if the user asks for all details."""
    terms = as_list(terms)
    if not terms:
        raise ToolError("Give at least one search term.")
    check_range("pages", pages, 1, MAX_PAGES)
    check_range("limit", limit, 1, 500)
    check_range("max_lookups", max_lookups, 0, MAX_LOOKUPS)
    if sort not in gs.SORTS:
        raise ToolError(f"sort must be one of {', '.join(gs.SORTS)}.")
    funders_s = ",".join(as_list(funders) or []) or "all"
    kw, ex = as_list(keywords), as_list(exclude)
    kw_from_terms = not kw and not gs.personal_defaults().get("keywords")
    kw = kw or gs.default_keywords(terms)
    ex = ex if ex is not None else gs.default_exclude()
    try:
        args = gs.make_args(terms=terms, funder=funders_s, status=status, since=since, until=until,
                            region=",".join(as_list(regions) or []) or None,
                            category=",".join(as_list(categories) or []) or None,
                            amount=",".join(as_list(amounts) or []) or None,
                            fetch=fetch, pages=pages, sort=sort)
    except (ValueError, TypeError) as e:
        raise ToolError(str(e))
    gs._begin(None)
    filters = gs.build_filters(args)
    raw = gs.search(terms, filters, pages, gs.FETCH_FIELDS[fetch])
    if not raw:
        return f"No awards found for {', '.join(terms)} with these filters ({gs.describe_filters(filters)})."
    found = len(raw)
    rows = []
    for r in gs.merge_duplicates(raw):
        year = r["start"][:4]
        if year.isdigit() and ((since and int(year) < since) or (until and int(year) > until)):
            continue
        rows.append(r)
    made, pending = look_up(rows, max_lookups)
    gs.score_rows(rows, kw, ex)
    gs.sort_rows(rows, sort)
    params = dict(terms=terms, funders=funders_s, status=status, since=since, until=until,
                  regions=as_list(regions), categories=as_list(categories), amounts=as_list(amounts))
    data = make_set(rows, params=params, name=set_name(terms), describe=describe(params), found=found,
                    keywords=kw, exclude=ex, kw_from_terms=kw_from_terms, sort=sort)
    note = f"{made} new abstract lookups this call." if made else ""
    return format_list(data, rows, 0, limit, snippets, note)


@mcp.tool(title="Narrow or re-rank a saved search", annotations=read_only("Narrow or re-rank a saved search"),
          structured_output=False)
@tool_body
def refine_results(purpose: Purpose, search: SearchRef = None, keywords: list[str] | None = None,
                   exclude: list[str] | None = None, funders: str | None = None,
                   status: str | None = None, since: int | None = None, until: int | None = None,
                   organisation: str | None = None, text: str | None = None,
                   categories: list[str] | None = None, exclude_categories: list[str] | None = None,
                   min_score: int | None = None, sort: str | None = None,
                   offset: int = 0, limit: int = DEFAULT_LIMIT, snippets: bool = True,
                   fetch_details: bool = False, max_lookups: int = DEFAULT_MAX_LOOKUPS) -> str:
    """Filter, re-rank, re-sort or page a saved search (the latest unless "search" is given).
    No new GtR search.

    keywords/exclude: re-rank with new relevance keywords / ignored phrases.
    funders (comma-separated), status (active/closed), since/until (start year),
    organisation (lead organisation contains), text (title or abstract contains),
    categories / exclude_categories (award types to keep / drop, e.g. ["Studentship"]),
    min_score: keep only matching projects; any of these makes a new numbered search.
    sort: score, recent, ending, value or gtr. offset/limit: paging (same search number).
    fetch_details: fetch abstracts still pending (up to max_lookups new lookups); the
    saved search is updated."""
    data = resolve(search)
    check_range("limit", limit, 1, 500)
    check_range("offset", offset, 0, 10 ** 6)
    check_range("max_lookups", max_lookups, 0, MAX_LOOKUPS)
    if sort is not None and sort not in gs.SORTS:
        raise ToolError(f"sort must be one of {', '.join(gs.SORTS)}.")
    note = ""
    if fetch_details:
        made, pending = look_up(data["rows"], max_lookups)
        if made:
            gs.score_rows(data["rows"], data.get("keywords"), data.get("exclude"))
        save_set(data)
        note = f"{made} abstracts fetched; {pending} still pending."
    rows = [dict(r) for r in data["rows"]]
    changed = False
    kw = as_list(keywords) if keywords is not None else data.get("keywords")
    ex = as_list(exclude) if exclude is not None else data.get("exclude")
    if keywords is not None or exclude is not None:
        gs.score_rows(rows, kw, ex)
        changed = True
    tests = []
    if funders:
        wanted = {f.lower() for f in as_list(funders)}
        tests.append(lambda r: r["funder"].lower() in wanted)
    if status and status != "both":
        tests.append(lambda r: r["status"].lower() == status.lower())
    if since:
        tests.append(lambda r: r["start"][:4].isdigit() and int(r["start"][:4]) >= since)
    if until:
        tests.append(lambda r: r["start"][:4].isdigit() and int(r["start"][:4]) <= until)
    if organisation:
        tests.append(lambda r: organisation.lower() in r["lead_organisation"].lower())
    if text:
        tests.append(lambda r: text.lower() in (r["title"] + " " + r.get("abstract", "")).lower())
    if categories:
        keep = {c.lower() for c in as_list(categories)}
        tests.append(lambda r: r["category"].lower() in keep)
    if exclude_categories:
        drop = {c.lower() for c in as_list(exclude_categories)}
        tests.append(lambda r: r["category"].lower() not in drop)
    if min_score is not None:
        tests.append(lambda r: isinstance(r.get("score"), int) and r["score"] >= min_score)
    if tests:
        rows = [r for r in rows if all(t(r) for t in tests)]
        changed = True
    how = sort or data.get("sort", "score")
    gs.sort_rows(rows, how)
    if changed:
        bits = []
        if keywords is not None:
            bits.append("re-ranked by " + ", ".join(kw or []))
        if exclude is not None:
            bits.append("ignoring " + (", ".join(ex) if ex else "nothing"))
        for name, v in (("funders", funders), ("status", status), ("from", since), ("until", until),
                        ("lead organisation contains", organisation), ("mentions", text),
                        ("only", ", ".join(as_list(categories) or [])),
                        ("without", ", ".join(as_list(exclude_categories) or [])),
                        ("score at least", min_score)):
            if v not in (None, "", []):
                bits.append(f"{name} {v}")
        out = make_set(rows, params=data.get("params"), parent=data["num"], change="; ".join(bits),
                       name=data.get("name", ""), describe=data.get("describe", ""), found=len(rows),
                       keywords=kw, exclude=ex,
                       kw_from_terms=data.get("kw_from_terms") and keywords is None, sort=how)
    else:
        out = dict(data, rows=rows, sort=how)
    return format_list(out, rows, offset, limit, snippets, note)


def find_award(ref):
    """A record for a grant ref: from a saved search if possible, otherwise from GtR."""
    key = ref.strip().upper()
    for num in reversed(_numbers()):
        try:
            rows = _read(num).get("rows", [])
        except (OSError, ValueError):
            continue
        for r in rows:
            refs = [r["grant_ref"]] + [x.strip() for x in r.get("other_refs", "").split(";")]
            if key in (x.upper() for x in refs if x):
                return dict(r)
    gs._begin(None)
    for r in gs.search([ref.strip()], {}, 1, "score"):
        if r["grant_ref"].upper() == key:
            return r
    return None


@mcp.tool(title="Read full project records", annotations=read_only("Read full project records"),
          structured_output=False)
@tool_body
def get_awards(purpose: Purpose, refs: list[str]) -> str:
    """Full details of up to 10 awards by grant reference (e.g. ST/X001234/1): PI and
    co-investigators, organisation and department, dates, value, funder, partners, link
    and the full abstract. Works for any GtR award, not only ones in a saved search."""
    refs = as_list(refs)
    if not refs:
        raise ToolError("Give at least one grant reference.")
    if len(refs) > 10:
        raise ToolError("At most 10 references per call.")
    blocks = []
    for ref in refs:
        r = find_award(ref)
        if r is None:
            blocks.append(f"{ref}: not found in GtR.")
            continue
        if r.get("details") != "done":
            look_up([r], 1)
        dept = "; ".join(d for d in (r.get("department") or "").split("; ") if d and d.lower() != "unknown")
        org = r["lead_organisation"] + (f", {dept}" if dept else "")
        lines = [f"{r['grant_ref']} · {r['title']}",
                 f"PI: {r['pi'] or 'none listed'} ({org})"]
        if r.get("co_investigators"):
            lines.append(f"Co-investigators: {r['co_investigators']}")
        lines.append(" · ".join(x for x in (f"{ym(r['start'])} to {ym(r['end'])}", money(r["value_gbp"]),
                                             f"{r['funder']} {r['category']}".strip(), r["status"]) if x))
        if r.get("project_partners"):
            lines.append(f"Partners: {r['project_partners']}")
        if r.get("other_refs"):
            lines.append(f"Joint grant, also: {r['other_refs']}")
        if r.get("gtr_link"):
            lines.append(f"Link: {r['gtr_link']}")
        lines.append(f"Abstract: {r.get('abstract') or '(none in GtR)'}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


@mcp.tool(title="Count projects by funder, type and region",
          annotations=read_only("Count projects by funder, type and region"), structured_output=False)
@tool_body
def available_values(purpose: Purpose, terms: list[str], funders: str = "all", status: str = "both",
                     since: int | None = None, until: int | None = None,
                     regions: list[str] | None = None, categories: list[str] | None = None,
                     amounts: list[str] | None = None, top: int = 15) -> str:
    """Which funders, award types, regions etc. GtR has for these search terms and
    filters, with project counts. Quick (one request per term); use it to choose filters
    and their exact spellings, or to see where a topic's projects sit. Saves nothing."""
    terms = as_list(terms)
    if not terms:
        raise ToolError("Give at least one search term.")
    check_range("top", top, 1, 100)
    try:
        args = gs.make_args(terms=terms, funder=",".join(as_list(funders) or []) or "all", status=status,
                            since=since, until=until, region=",".join(as_list(regions) or []) or None,
                            category=",".join(as_list(categories) or []) or None,
                            amount=",".join(as_list(amounts) or []) or None)
    except (ValueError, TypeError) as e:
        raise ToolError(str(e))
    gs._begin(None)
    res = gs.collect_values(terms, gs.build_filters(args))
    if not res["facets"]:
        return "GtR returned no value lists for these searches."
    lines = [f"{res['matches']} matches: " + ", ".join(f"'{t}' {n}" for t, n in res["per_term"].items())
             + (" (counts summed across terms)" if len(terms) > 1 else "")]
    for name in sorted(res["facets"]):
        vals = res["facets"][name]
        lines.append(f"\n{name} ({len(vals)} values)")
        lines += [f"{count}\t{value or '(blank)'}" for value, count in vals[:top]]
        if len(vals) > top:
            lines.append(f"… {len(vals) - top} more")
    return "\n".join(lines)


def has_value(r):
    return isinstance(r.get("value_gbp"), (int, float)) and r["value_gbp"] > 0


def select(data, min_score):
    """Rows of a search, optionally only those scoring at least min_score."""
    rows = data["rows"]
    if min_score is None:
        return rows, ""
    kept = [r for r in rows if isinstance(r.get("score"), int) and r["score"] >= min_score]
    return kept, f" · score ≥ {min_score}: {len(kept)} of {len(rows)} projects"


def value_note(rows):
    n = sum(not has_value(r) for r in rows)
    return f"{pl(n, 'project')} with no value in GtR (mostly studentships); 'n/a' where a group has none." if n else ""


def value_band(v):
    if not isinstance(v, (int, float)):
        return "unknown"
    return "<£100k" if v < 1e5 else "£100k–1m" if v < 1e6 else "£1m–10m" if v < 1e7 else "≥£10m"


GROUPS = {
    "funder": lambda r: r["funder"],
    "year": lambda r: r["start"][:4],
    "organisation": lambda r: r["lead_organisation"],
    "value_band": lambda r: value_band(r["value_gbp"]),
    "status": lambda r: r["status"],
    "category": lambda r: r["category"],
    "region": lambda r: r["lead_org_region"],
}


@mcp.tool(title="Summarise a saved search", annotations=read_only("Summarise a saved search"),
          structured_output=False)
@tool_body
def landscape_stats(purpose: Purpose, search: SearchRef = None, by: list[str] | None = None,
                    top: int = 10, min_score: int | None = None) -> str:
    """Counts and total value of the projects in a saved search (the latest unless "search"
    is given), grouped by any of: funder, year (start year), organisation, value_band,
    status, category, region. Default: funder, year, organisation. min_score: count only
    projects scoring at least this, to leave out loose matches."""
    data = resolve(search)
    by = as_list(by) or ["funder", "year", "organisation"]
    bad = [b for b in by if b not in GROUPS]
    if bad:
        raise ToolError(f"Unknown grouping {', '.join(bad)}; use {', '.join(GROUPS)}.")
    check_range("top", top, 1, 100)
    rows, chosen = select(data, min_score)
    values = [r["value_gbp"] for r in rows if has_value(r)]
    starts = sorted(r["start"] for r in rows if r["start"])
    lines = [heading(data, f" · {pl(len(rows), 'project')} · {money(sum(values)) if values else 'n/a'} in total"
                     + (f" · starts {starts[0][:4]}–{starts[-1][:4]}" if starts else "") + chosen),
             f"Searched: {data.get('describe', '')}"]
    note = value_note(rows)
    if note:
        lines.append(note)
    for name in by:
        groups = {}
        for r in rows:
            g = groups.setdefault(GROUPS[name](r) or "(blank)", [0, 0.0, 0])
            g[0] += 1
            if has_value(r):
                g[1] += r["value_gbp"]
                g[2] += 1
        order = sorted(groups.items(), key=(lambda kv: kv[0]) if name == "year"
                       else (lambda kv: (-kv[1][0], -kv[1][1])))
        if name == "year":
            order = order[::-1]
        lines.append(f"\nBy {name} ({pl(len(groups), 'group')})\n{name}\tprojects\tvalue")
        lines += [f"{cell(k)}\t{n}\t{money(v) if valued else 'n/a'}" for k, (n, v, valued) in order[:top]]
        if len(order) > top:
            lines.append(f"… {len(order) - top} more")
    return "\n".join(lines)


def is_company(name, funder=""):
    if COMPANY_RE.search(name or ""):
        return True
    return funder == "Innovate UK" and not ACADEMIC_RE.search(name or "")


@mcp.tool(title="List partner organisations", annotations=read_only("List partner organisations"),
          structured_output=False)
@tool_body
def partner_list(purpose: Purpose, search: SearchRef = None, include_lead_companies: bool = True,
                 companies_only: bool = False, min_count: int = 1, top: int = 30,
                 min_score: int | None = None) -> str:
    """Organisations named as project partners across a saved search (the latest unless
    "search" is given), plus companies that lead Innovate UK projects, with how many
    projects each appears on, the total value of those grants (the whole grants, not the
    organisation's share) and up to 3 example refs. Useful for finding industry partners.
    companies_only: keep only names that look like companies (Ltd, plc, ...). min_score:
    use only projects scoring at least this, to leave out partners of loose matches."""
    data = resolve(search)
    check_range("top", top, 1, 500)
    found = {}

    def add(name, region, r, role):
        key = " ".join(name.lower().split())
        e = found.setdefault(key, {"name": name, "region": region, "refs": [], "value": 0.0, "valued": 0,
                                   "roles": set(), "company": is_company(name, r["funder"] if role == "lead" else "")})
        if r["grant_ref"] not in e["refs"]:
            e["refs"].append(r["grant_ref"])
            if has_value(r):
                e["value"] += r["value_gbp"]
                e["valued"] += 1
        e["roles"].add(role)
        e["region"] = e["region"] or region

    rows, chosen = select(data, min_score)
    for r in rows:
        for p in r.get("partner_list") or []:
            if p.get("name"):
                add(p["name"], p.get("region", ""), r, "partner")
        if include_lead_companies and is_company(r["lead_organisation"], r["funder"]):
            add(r["lead_organisation"], r["lead_org_region"], r, "lead")
    items = [e for e in found.values() if len(e["refs"]) >= min_count and (e["company"] or not companies_only)]
    items.sort(key=lambda e: (-len(e["refs"]), -e["value"], e["name"]))
    pending = sum(r.get("details") == "pending" for r in rows)
    lines = [heading(data, f" · {pl(len(items), 'organisation')}"
                     + (" (companies only)" if companies_only else "") + chosen),
             f"Searched: {data.get('describe', '')}",
             "grants_value = total value of the grants each organisation appears on, not its share."]
    if pending:
        lines.append(f"{pl(pending, 'project')} with details pending, so their partners are missing; "
                     "refine_results with fetch_details=true fetches them.")
    if items:
        lines.append("organisation\tregion\tprojects\tgrants_value\trole\tcompany\trefs")
        for e in items[:top]:
            refs = ", ".join(e["refs"][:3]) + (" …" if len(e["refs"]) > 3 else "")
            lines.append("\t".join(cell(x) for x in (e["name"], e["region"], len(e["refs"]),
                                                    money(e["value"]) if e["valued"] else "n/a",
                                                    "/".join(sorted(e["roles"])), "yes" if e["company"] else "",
                                                    refs)))
        if len(items) > top:
            lines.append(f"… {len(items) - top} more (raise top to see them)")
    return "\n".join(lines)


def default_export_dir():
    """The export folder from the config entry (GTR_EXPORT_DIR), or None if not set."""
    value = os.environ.get(EXPORT_ENV, "").strip().strip('"')
    return os.path.expandvars(os.path.expanduser(value)) if value else None


def unique_path(path):
    base, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(path):
        path, n = f"{base}_{n}{ext}", n + 1
    return path


@mcp.tool(title="Save search as spreadsheet",
          annotations=ToolAnnotations(title="Save search as spreadsheet", read_only_hint=False,
                                      destructive_hint=False, idempotent_hint=False, open_world_hint=False),
          structured_output=False)
@tool_body
def export_csv(purpose: Purpose, search: SearchRef = None, folder: str | None = None) -> str:
    """Save a saved search (the latest unless "search" is given) as a CSV for Excel, with
    the same columns as the desktop app.

    folder: where to save. Pass it when the user names a folder. Without it the default
    export folder is used (set once per computer); if there is no default, nothing is saved
    and you should ask the user which folder to use, then call again with folder.
    Existing files are never overwritten; the folder is created if needed."""
    data = resolve(search)
    target = folder.strip().strip('"') if folder and folder.strip() else default_export_dir()
    if not target:
        return ("Not saved: no default export folder is set on this computer. Ask the user which "
                f"folder to save search {data['num']} in, then call export_csv again with folder=... "
                "To set a default, the user can run: python add_to_claude_desktop.py --export-dir FOLDER")
    target = os.path.abspath(os.path.expandvars(os.path.expanduser(target)))
    try:
        os.makedirs(target, exist_ok=True)
    except OSError as e:
        raise ToolError(f"Can't use the folder {target} ({e.strerror or e}). Ask the user for another one.")
    terms = (data.get("params") or {}).get("terms") or ["results"]
    date = datetime.date.today().isoformat()
    slug = gs.slugify(terms[0]) + (f"-plus{len(terms) - 1}" if len(terms) > 1 else "")
    outfile = unique_path(os.path.join(target, f"gtr_{date}_{slug}_search{data['num']}.csv"))
    rows = list(data["rows"])
    gs.sort_rows(rows, data.get("sort", "score"))
    gs.write_csv(rows, outfile)
    pending = sum(r.get("details") == "pending" for r in rows)
    msg = f"Saved {pl(len(rows), 'project')} from search {data['num']} ({data.get('name', '')}) to {outfile}"
    if pending:
        msg += f" ({pending} without abstracts: details were pending)"
    if not folder:
        msg += " (default export folder)"
    return msg + "."


@mcp.tool(title="List saved searches", annotations=read_only("List saved searches"), structured_output=False)
@tool_body
def list_searches(purpose: Purpose, limit: int = 20) -> str:
    """The searches saved in the last 7 days, newest first: number, date, topic,
    filters, number of projects, and what a refined search came from."""
    check_range("limit", limit, 1, 200)
    nums = _numbers()
    if not nums:
        return f"No saved searches (they are kept for {KEEP_DAYS} days)."
    lines = [f"{pl(len(nums), 'saved search')} (kept for {KEEP_DAYS} days), newest first:",
             "search\tdate\ttopic\tprojects\tdetails"]
    for num in reversed(nums[-limit:]):
        try:
            d = _read(num)
        except (OSError, ValueError):
            continue
        when = (d.get("created") or "").replace("T", " ")[:16]
        detail = d.get("describe", "")
        if d.get("parent"):
            detail = f"from search {d['parent']}: {d.get('change', 'refined')}"
        lines.append("\t".join(cell(x) for x in (num, when, d.get("name") or set_name(
            (d.get("params") or {}).get("terms")), len(d.get("rows", [])), detail)))
    if len(nums) > limit:
        lines.append(f"… {len(nums) - limit} older ones (raise limit to see them)")
    return "\n".join(lines)


def _version_on_disk(path):
    try:
        with open(path, encoding="utf-8") as f:
            m = re.search(r'^__version__\s*=\s*"([^"]+)"', f.read(), re.M)
        return m.group(1) if m else None
    except OSError:
        return None


@mcp.tool(title="Check for updates", annotations=read_only("Check for updates"), structured_output=False)
@tool_body
def check_for_updates(purpose: Purpose) -> str:
    """Whether GtR Search is up to date: compares the running version with the latest
    release on GitHub, and with the files on disk (restart needed after an update)."""
    here = os.path.dirname(os.path.abspath(__file__))
    disk = {"gtr_mcp": _version_on_disk(os.path.join(here, "gtr_mcp.py")),
            "gtr_search": _version_on_disk(os.path.join(here, "gtr_search.py"))}
    info = gs.check_for_update(force=True)
    lines = [f"Running: GtR Search {STARTED_WITH['gtr_search']} (connector {STARTED_WITH['gtr_mcp']})."]
    if any(disk[k] and disk[k] != STARTED_WITH[k] for k in disk):
        lines.append(f"restart_needed: the files on disk are newer (GtR Search {disk['gtr_search']}, connector "
                     f"{disk['gtr_mcp']}). Quit Claude Desktop from the system tray, start it again, and "
                     "use a new chat.")
    if info["status"] == "update_available":
        lines.append(f"update_available: {info['latest']} on GitHub. {info['how']}")
    elif info["status"] == "up_to_date":
        lines.append(f"up_to_date: the latest release on GitHub is {info['latest']}.")
    else:
        lines.append("could_not_check: GitHub could not be reached; searches still work.")
    return "\n".join(lines)


def main():
    if not hasattr(gs, "check_for_update"):
        sys.exit(f"gtr_search.py at {gs.__file__} is too old; gtr_mcp.py needs version 1.2.0 or later.")
    purge_old()
    mcp.run("stdio")


if __name__ == "__main__":
    main()
