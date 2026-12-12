"""
GtR Search connector for Claude (MCP server, stdio).

Lets Claude search UKRI Gateway to Research through gtr_search.py: search, refine and
rescore results, read full awards, summarise the landscape, list partners and export CSVs.
Claude Desktop starts it; see the README for the claude_desktop_config.json entry.

Needs Python 3.10+ and the MCP SDK:  pip install -r requirements-mcp.txt
Needs gtr_search.py 1.1.0 or later in the same folder.

Result sets (r1, r2, ...) and the lookup cache are kept in Documents\\GtR Search,
shared with the desktop app. Result sets older than KEEP_DAYS are deleted at start-up.
CSV exports go to the folder Claude is given, else to GTR_EXPORT_DIR (set in the Claude
Desktop config entry by add_to_claude_desktop.py --export-dir); with neither, Claude asks.
Messages go to stderr: stdout carries the connection to Claude.
"""
__version__ = "1.0.2"

import datetime
import functools
import json
import os
import re
import sys
import threading
import time

import gtr_search as gs
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

# ---------------------------------------------------------------- settings

DEFAULT_LIMIT = 30            # rows shown per list
DEFAULT_PAGES = 2             # GtR result pages per term (100 projects each)
MAX_PAGES = 10
DEFAULT_MAX_LOOKUPS = 150     # new (uncached) detail lookups per call
MAX_LOOKUPS = 1000
KEEP_DAYS = 7                 # result sets older than this are deleted at start-up
EXPORT_ENV = "GTR_EXPORT_DIR"  # default export folder, set in the Claude Desktop config entry
TITLE_CHARS = 80
SNIPPET_WORDS = 22
COMPANY_RE = re.compile(r"\b(ltd|limited|plc|llp|llc|inc|gmbh|ag|bv|sas|s\.?a\.?)\b\.?", re.I)
ACADEMIC_RE = re.compile(r"universit|college|institute|school|hospital|council|trust\b", re.I)

INSTRUCTIONS = """Searches UKRI Gateway to Research (GtR), the database of UK research council and
Innovate UK awards. Typical use: map the funded landscape around a research topic, check
whether something has been funded, and find academic or industry partners.

- search_awards first. GtR matches the words of each term strictly, so pass several short
  terms (2-3 words) rather than one long one. It returns a result set id (r1, r2, ...).
- Rows include a short snippet of the abstract around the matched keywords; use it to judge
  relevance, and get_awards for the full abstract of the ones that matter.
- refine_results narrows, rescores or pages a result set without new GtR requests.
- landscape_stats and partner_list summarise a result set; export_csv saves it for Excel.
  If the user names a folder, pass it as out_dir. Otherwise export_csv uses the default
  export folder; if none is set it saves nothing and you ask the user where to save.
- Projects whose details are still pending (abstract not yet fetched, because of the
  per-call lookup cap) are scored on their title only; refine_results with
  fetch_details=true fetches the rest.
- Numeric grant refs (e.g. 2599507) are PhD studentships: no PI and no value. Drop them with
  refine_results(exclude_categories=["Studentship"]) when they crowd the list.
- Loose matches bring in off-topic projects; give partner_list and landscape_stats a
  min_score (or refine first) so they count only relevant ones.
GtR data: UKRI, Open Government Licence v3.0."""

# ---------------------------------------------------------------- set-up

gs.set_logger(lambda text: print(text, file=sys.stderr, flush=True))
_lock = threading.Lock()      # gtr_search keeps per-run state in module globals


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


def tool_body(fn):
    """Run one tool at a time; turn errors into readable messages."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _lock:
            try:
                return fn(*args, **kwargs)
            except ToolError as e:
                return f"Error: {e}"
            except FileNotFoundError as e:
                return f"Error: {e}"
            except Exception as e:
                print(f"Unexpected error in {fn.__name__}: {e!r}", file=sys.stderr, flush=True)
                return f"Error: something went wrong ({type(e).__name__}: {e}). Try again or narrow the request."
    return wrapper


# ---------------------------------------------------------------- result sets

def _set_path(result_id):
    if not re.fullmatch(r"r\d+", result_id or ""):
        raise ToolError(f"'{result_id}' is not a result set id (they look like r1, r2, ...).")
    return os.path.join(results_dir(), f"{result_id}.json")


def new_id():
    nums = [int(m.group(1)) for m in (re.fullmatch(r"r(\d+)\.json", n) for n in os.listdir(results_dir())) if m]
    return f"r{max(nums, default=0) + 1}"


def save_set(data):
    path = _set_path(data["id"])
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp, path)


def load_set(result_id):
    path = _set_path(result_id)
    if not os.path.exists(path):
        raise ToolError(f"Result set {result_id} not found. Sets are kept for {KEEP_DAYS} days; "
                        "run search_awards again.")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def make_set(rows, **info):
    data = {"id": new_id(), "created": datetime.datetime.now().isoformat(timespec="seconds"),
            "rows": rows}
    data.update(info)
    save_set(data)
    return data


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
    return f"{n} {word}{'' if n == 1 else 's'}"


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


def format_list(data, rows, offset, limit, snippets, note=""):
    total = len(rows)
    shown = rows[offset:offset + limit]
    pending = sum(r.get("details") == "pending" for r in rows)
    head = f"{data['id']} · {pl(total, 'project')}"
    if data.get("found") and data["found"] != total and not data.get("parent"):
        gone = data["found"] - total
        head += f" ({data['found']} found, {gone} joint grant{'s' if gone != 1 else ''} merged or dropped)"
    if data.get("parent"):
        head += f" (from {data['parent']})"
    head += f" · {data.get('describe', '')} · by {data.get('sort', 'score')}"
    head += f" · {offset + 1}–{offset + len(shown)} of {total}" if shown else " · none to show"
    lines = [head]
    if pending:
        lines.append(f"{pl(pending, 'project')} with details pending (scored on title only); "
                     f"refine_results with fetch_details=true fetches them.")
    if note:
        lines.append(note)
    if shown:
        lines.append("#\tref\ttitle\tpi\torganisation\tstart\tend\tvalue\tstatus\tscore\tmatched")
    kws = data.get("keywords") or gs.DEFAULT_KEYWORDS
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
        lines.append(f"More: refine_results(result_id='{data['id']}', offset={offset + len(shown)}).")
    return "\n".join(lines)


def describe(params):
    parts = [", ".join(f"'{t}'" for t in params["terms"])]
    parts.append(params.get("funders") or "EPSRC")
    for key in ("status", "since", "until", "regions", "categories", "amounts"):
        v = params.get(key)
        if v and v != "both":
            parts.append(f"{key}={', '.join(v) if isinstance(v, list) else v}")
    return " · ".join(str(p) for p in parts)


# ---------------------------------------------------------------- server

mcp = MCPServer("gtr-search", instructions=INSTRUCTIONS, version=__version__)

# Read-only: reads public GtR data; only writes its own cache and result-set files.
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True,
                            open_world_hint=True)
# Additive: writes a new CSV file, never overwrites.
ADDITIVE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False,
                           open_world_hint=False)


@mcp.tool(structured_output=False, annotations=READ_ONLY)
@tool_body
def search_awards(terms: list[str], funders: str = "EPSRC", status: str = "both",
                  since: int | None = None, until: int | None = None,
                  regions: list[str] | None = None, categories: list[str] | None = None,
                  amounts: list[str] | None = None, fetch: str = "relevance",
                  pages: int = DEFAULT_PAGES, keywords: list[str] | None = None,
                  exclude: list[str] | None = None, sort: str = "score",
                  limit: int = DEFAULT_LIMIT, snippets: bool = True,
                  max_lookups: int = DEFAULT_MAX_LOOKUPS) -> str:
    """Search GtR awards and return a ranked list as a new result set (r1, r2, ...).

    terms: search terms, each searched separately; short 2-3 word phrases work best.
    funders: comma-separated, e.g. "EPSRC,Innovate UK", or "all" (default EPSRC).
    status: active, closed or both. since/until: project start years.
    regions: lead organisation regions, e.g. ["North West"]. categories: award types, e.g.
    ["Research Grant", "Fellowship"]. amounts: value bands lt100k, 100k-1m, 1m-10m, gte10m.
    Use available_values to see exact region/category spellings.
    fetch: which matches GtR returns first: relevance, recent, ending or value.
    pages: GtR pages per term, 100 projects each (default 2, max 10; more is slower).
    keywords/exclude: relevance scoring (keyword 2 points in title, 1 in abstract; exclude
    phrases are ignored before scoring). Leave out to use the user's defaults.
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
    data = make_set(rows, params=params, describe=describe(params), found=found,
                    keywords=kw, exclude=ex, sort=sort)
    note = f"{made} new abstract lookups this call." if made else ""
    return format_list(data, rows, 0, limit, snippets, note)


@mcp.tool(structured_output=False, annotations=READ_ONLY)
@tool_body
def refine_results(result_id: str, keywords: list[str] | None = None,
                   exclude: list[str] | None = None, funders: str | None = None,
                   status: str | None = None, since: int | None = None, until: int | None = None,
                   organisation: str | None = None, text: str | None = None,
                   categories: list[str] | None = None, exclude_categories: list[str] | None = None,
                   min_score: int | None = None, sort: str | None = None,
                   offset: int = 0, limit: int = DEFAULT_LIMIT, snippets: bool = True,
                   fetch_details: bool = False, max_lookups: int = DEFAULT_MAX_LOOKUPS) -> str:
    """Filter, rescore, re-sort or page an existing result set. No new GtR search.

    keywords/exclude: rescore with new relevance keywords / ignored phrases.
    funders (comma-separated), status (active/closed), since/until (start year),
    organisation (lead organisation contains), text (title or abstract contains),
    categories / exclude_categories (award types to keep / drop, e.g. ["Studentship"]),
    min_score: keep only matching projects; any of these makes a new result set.
    sort: score, recent, ending, value or gtr. offset/limit: paging.
    fetch_details: fetch abstracts still pending (up to max_lookups new lookups); the
    original set is updated too."""
    data = load_set(result_id)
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
        bits = [f"{k}={v}" for k, v in (("keywords", keywords), ("exclude", exclude), ("funders", funders),
                                       ("status", status), ("since", since), ("until", until),
                                       ("organisation", organisation), ("text", text),
                                       ("categories", categories),
                                       ("exclude_categories", exclude_categories),
                                       ("min_score", min_score)) if v not in (None, "", [])]
        out = make_set(rows, params=data.get("params"), parent=data["id"], found=len(rows),
                       describe=data.get("describe", "") + " · " + ", ".join(bits),
                       keywords=kw, exclude=ex, sort=how)
    else:
        out = dict(data, rows=rows, sort=how)
    return format_list(out, rows, offset, limit, snippets, note)


def find_award(ref):
    """A record for a grant ref: from a saved result set if possible, otherwise from GtR."""
    key = ref.strip().upper()
    names = sorted(os.listdir(results_dir()), key=lambda n: os.path.getmtime(os.path.join(results_dir(), n)),
                   reverse=True)
    for name in names:
        if not re.fullmatch(r"r\d+\.json", name):
            continue
        try:
            with open(os.path.join(results_dir(), name), encoding="utf-8") as f:
                rows = json.load(f).get("rows", [])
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


@mcp.tool(structured_output=False, annotations=READ_ONLY)
@tool_body
def get_awards(refs: list[str]) -> str:
    """Full details of up to 10 awards by grant reference (e.g. EP/N03337X/1): PI and
    co-investigators, organisation and department, dates, value, funder, partners, link
    and the full abstract. Works for any GtR award, not only ones in a result set."""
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


@mcp.tool(structured_output=False, annotations=READ_ONLY)
@tool_body
def available_values(terms: list[str], funders: str = "all", status: str = "both",
                     since: int | None = None, until: int | None = None,
                     regions: list[str] | None = None, categories: list[str] | None = None,
                     amounts: list[str] | None = None, top: int = 15) -> str:
    """Which funders, award types, regions etc. GtR has for these search terms and
    filters, with project counts. Quick (one request per term); use it to choose filters
    and their exact spellings, or to see where a topic's projects sit."""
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
    """Rows of a set, optionally only those scoring at least min_score."""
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


@mcp.tool(structured_output=False, annotations=READ_ONLY)
@tool_body
def landscape_stats(result_id: str, by: list[str] | None = None, top: int = 10,
                    min_score: int | None = None) -> str:
    """Counts and total value of the projects in a result set, grouped by any of: funder,
    year (start year), organisation, value_band, status, category, region.
    Default: funder, year, organisation. min_score: count only projects scoring at least
    this, to leave out loose matches."""
    data = load_set(result_id)
    by = as_list(by) or ["funder", "year", "organisation"]
    bad = [b for b in by if b not in GROUPS]
    if bad:
        raise ToolError(f"Unknown grouping {', '.join(bad)}; use {', '.join(GROUPS)}.")
    check_range("top", top, 1, 100)
    rows, chosen = select(data, min_score)
    values = [r["value_gbp"] for r in rows if has_value(r)]
    starts = sorted(r["start"] for r in rows if r["start"])
    lines = [f"{data['id']} · {pl(len(rows), 'project')} · {money(sum(values)) if values else 'n/a'} in total"
             + (f" · starts {starts[0][:4]}–{starts[-1][:4]}" if starts else "")
             + f" · {data.get('describe', '')}{chosen}"]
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


@mcp.tool(structured_output=False, annotations=READ_ONLY)
@tool_body
def partner_list(result_id: str, include_lead_companies: bool = True, companies_only: bool = False,
                 min_count: int = 1, top: int = 30, min_score: int | None = None) -> str:
    """Organisations named as project partners across a result set (plus companies that
    lead Innovate UK projects), with how many projects each appears on, the total value of
    those grants (the whole grants, not the organisation's share) and up to 3 example refs.
    Useful for finding industry partners. companies_only: keep only names that look like
    companies (Ltd, plc, ...). min_score: use only projects scoring at least this, to leave
    out partners of loosely matching projects."""
    data = load_set(result_id)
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
    lines = [f"{data['id']} · {pl(len(items), 'organisation')}" + (" (companies only)" if companies_only else "")
             + f" · {data.get('describe', '')}{chosen}",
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


@mcp.tool(structured_output=False, annotations=ADDITIVE)
@tool_body
def export_csv(result_id: str, out_dir: str | None = None) -> str:
    """Save a result set as a CSV for Excel (same columns as the desktop app).

    out_dir: folder to save in. Pass it when the user names a folder. Without it the
    default export folder is used (set once per computer); if there is no default, nothing
    is saved and you should ask the user which folder to use, then call again with out_dir.
    Existing files are never overwritten; the folder is created if needed."""
    data = load_set(result_id)
    folder = out_dir.strip().strip('"') if out_dir and out_dir.strip() else default_export_dir()
    if not folder:
        return ("Not saved: no default export folder is set on this computer. Ask the user which "
                f"folder to save the CSV in, then call export_csv(result_id='{data['id']}', out_dir=...). "
                "To set a default, the user can run: python add_to_claude_desktop.py --export-dir FOLDER")
    folder = os.path.abspath(os.path.expandvars(os.path.expanduser(folder)))
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as e:
        raise ToolError(f"Can't use the folder {folder} ({e.strerror or e}). Ask the user for another one.")
    terms = (data.get("params") or {}).get("terms") or ["results"]
    date = datetime.date.today().isoformat()
    slug = gs.slugify(terms[0]) + (f"-plus{len(terms) - 1}" if len(terms) > 1 else "")
    outfile = unique_path(os.path.join(folder, f"gtr_{date}_{slug}_{data['id']}.csv"))
    rows = list(data["rows"])
    gs.sort_rows(rows, data.get("sort", "score"))
    gs.write_csv(rows, outfile)
    pending = sum(r.get("details") == "pending" for r in rows)
    msg = f"Saved {len(rows)} projects from {data['id']} to {outfile}"
    if pending:
        msg += f" ({pending} without abstracts: details were pending)"
    if not out_dir:
        msg += " (default export folder)"
    return msg + "."


def main():
    if not hasattr(gs, "add_details"):
        sys.exit(f"gtr_search.py at {gs.__file__} is too old; gtr_mcp.py needs version 1.1.0 or later.")
    purge_old()
    mcp.run("stdio")


if __name__ == "__main__":
    main()
