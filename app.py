import os
import threading
import time
import requests
from collections import defaultdict
from flask import Flask, jsonify, Response
from dotenv import load_dotenv
from datetime import datetime, timezone, timedelta
import statistics

load_dotenv()

app = Flask(__name__)

JIRA_BASE_URL    = os.getenv("JIRA_BASE_URL")
JIRA_EMAIL       = os.getenv("JIRA_EMAIL")
JIRA_API_TOKEN   = os.getenv("JIRA_API_TOKEN")
BOARD_ID         = os.getenv("JIRA_BOARD_ID")

# Confluence settings (same auth as Jira for Atlassian)
CONFLUENCE_BASE_URL = "https://cybereason.atlassian.net/wiki"
CONFLUENCE_SPACE = "CE"
RETRO_PAGE_ID_OVERRIDE = None  # Set to specific page ID (e.g., "32699646003") to force a specific retro for testing
RETRO_SEARCH_WINDOW_DAYS = 45  # Search for retros within this many days before sprint start

AUTH    = (JIRA_EMAIL, JIRA_API_TOKEN)
HEADERS = {"Accept": "application/json"}

SP_FIELD         = "customfield_13812"
SEVERITY_FIELD   = "customfield_15132"
PROJECT_FIELD    = "customfield_15604"
BUG_ORIGIN_FIELD = "customfield_18318"
RND_LEAD_FIELD   = "customfield_15509"
PRIORITY_FIELD   = "customfield_16002"

EXTRA_DONE_STATUSES = ["Ready for Release"]

SP_UNDERALLOCATED = 5   # ≤ this SP = flagged as very under-allocated
SP_AT_RISK_LOW    = 10  # Changed from 15 for 2-week sprints
SP_CRITICAL_LOW   = 15  # Changed from 20 for 2-week sprints

CACHE_TTL_SECONDS = 600   # background refresh interval (10 minutes) — adjust as needed

_cache = {
    "data":  None,
    "error": None,
    "lock":  threading.Lock(),
}

# -------------------------
# API HELPERS
# -------------------------
def safe_get(url, params=None):
    return requests.get(url, auth=AUTH, headers=HEADERS, params=params, timeout=10)

def get_done_statuses():
    url  = f"{JIRA_BASE_URL}/rest/agile/1.0/board/{BOARD_ID}/configuration"
    data = safe_get(url).json()
    return set(s["id"] for s in data["columnConfig"]["columns"][-1]["statuses"])

def fetch_issues(sprint_id):
    url    = f"{JIRA_BASE_URL}/rest/agile/1.0/sprint/{sprint_id}/issue"
    issues = []
    start  = 0
    while True:
        r = safe_get(url, {
            "startAt":    start,
            "maxResults": 50,
            "fields": (
                f"summary,status,assignee,{SP_FIELD},created,resolutiondate,"
                f"issuetype,{SEVERITY_FIELD},{PROJECT_FIELD},{BUG_ORIGIN_FIELD},{RND_LEAD_FIELD},"
                f"{PRIORITY_FIELD},priority,customfield_10007"
            ),
        })
        data = r.json()
        issues.extend(data.get("issues", []))
        if start + 50 >= data.get("total", 0):
            break
        start += 50
    return issues

# -------------------------
# CONFLUENCE RETROSPECTIVE
# -------------------------
def fetch_retrospective(sprint_start_date):
    """
    Fetch the most recent retrospective BEFORE the sprint start date.
    
    Strategy:
    1. Check for manual override (RETRO_PAGE_ID_OVERRIDE)
    2. Search for all retrospective pages in the last RETRO_SEARCH_WINDOW_DAYS
    3. Sort by date, pick most recent before sprint start
    
    Returns dict with 'went_well', 'to_improve', 'page_url', 'retro_date', 'retro_title', or None if not found.
    """
    try:
        from datetime import datetime, timedelta
        
        sprint_dt = datetime.strptime(sprint_start_date, "%Y-%m-%d")
        search_start_date = (sprint_dt - timedelta(days=RETRO_SEARCH_WINDOW_DAYS)).strftime("%Y-%m-%d")
        
        print(f"\n[Confluence] ═══ Retrospective Search ═══", flush=True)
        print(f"[Confluence] Sprint start: {sprint_start_date}", flush=True)
        print(f"[Confluence] Search window: {search_start_date} to {sprint_start_date}", flush=True)
        
        # Manual override for testing
        if RETRO_PAGE_ID_OVERRIDE:
            print(f"[Confluence] ⚠️  MANUAL OVERRIDE: Fetching page ID {RETRO_PAGE_ID_OVERRIDE}", flush=True)
            page_response = safe_get(f"{CONFLUENCE_BASE_URL}/rest/api/content/{RETRO_PAGE_ID_OVERRIDE}", {
                "expand": "body.storage,version,history"
            })
            page_data = page_response.json()
            
            return _parse_retro_page(page_data)
        
        # Search for all retrospective pages in time window using CQL
        # CQL date format: YYYY-MM-DD or YYYY/MM/DD
        cql_query = (
            f"type=page AND space={CONFLUENCE_SPACE} "
            f"AND title~'Retrospective' "
            f"AND created >= '{search_start_date}'"
        )
        
        print(f"[Confluence] CQL: {cql_query}", flush=True)
        
        search_response = safe_get(f"{CONFLUENCE_BASE_URL}/rest/api/content/search", {
            "cql": cql_query,
            "expand": "body.storage,version,history",
            "limit": 50,  # Get up to 50 results
            "orderby": "created desc"  # Most recent first
        })
        
        search_data = search_response.json()
        results = search_data.get("results", [])
        
        print(f"[Confluence] Found {len(results)} retrospective pages in search window", flush=True)
        
        if not results:
            print(f"[Confluence] ❌ No retrospective pages found in last {RETRO_SEARCH_WINDOW_DAYS} days", flush=True)
            return None
        
        # List all candidates with dates
        candidates = []
        for page in results:
            page_title = page.get("title", "")
            created = page.get("history", {}).get("createdDate", "")
            page_id = page.get("id", "")
            
            # Try to extract date from title (YYYY-MM-DD format)
            import re
            date_match = re.search(r'(\d{4}-\d{2}-\d{2})', page_title)
            page_date = date_match.group(1) if date_match else created.split("T")[0] if "T" in created else None
            
            if page_date:
                candidates.append({
                    "page": page,
                    "title": page_title,
                    "date": page_date,
                    "id": page_id
                })
                print(f"[Confluence]   • {page_date} - {page_title} (ID: {page_id})", flush=True)
        
        if not candidates:
            print(f"[Confluence] ❌ No candidates with valid dates found", flush=True)
            return None
        
        # Sort by date descending (most recent first)
        candidates.sort(key=lambda x: x["date"], reverse=True)
        
        # Always pick the most recent retrospective
        selected = candidates[0]
        
        print(f"[Confluence] ✅ Selected: {selected['date']} - {selected['title']}", flush=True)
        
        return _parse_retro_page(selected["page"], selected["date"], selected["title"])
        
    except Exception as e:
        print(f"[Confluence] ❌ Error fetching retrospective: {e}", flush=True)
        import traceback
        traceback.print_exc()
        return None

def _parse_retro_page(page_data, retro_date=None, retro_title=None):
    """
    Parse a Confluence page and extract retrospective sections.
    Returns dict with went_well, to_improve, page_url, retro_date, retro_title.
    """
    try:
        html_content = page_data["body"]["storage"]["value"]
        page_title = retro_title or page_data.get("title", "Unknown")
        
        # Extract date from title if not provided
        if not retro_date:
            import re
            date_match = re.search(r'(\d{4}-\d{2}-\d{2})', page_title)
            retro_date = date_match.group(1) if date_match else "Unknown"
        
        print(f"[Confluence] Parsing page: {page_title}", flush=True)
        
        # Parse sections
        went_well = parse_retro_section(html_content, "What went well")
        to_improve = parse_retro_section(html_content, "What could be improved")
        
        print(f"[Confluence] Parsed {len(went_well)} 'went well' items and {len(to_improve)} 'to improve' items", flush=True)
        
        if len(went_well) == 0 and len(to_improve) == 0:
            print(f"[Confluence] ⚠️  WARNING: No retrospective sections found. Check section headings.", flush=True)
        
        return {
            "went_well": went_well,
            "to_improve": to_improve,
            "page_url": f"{CONFLUENCE_BASE_URL}{page_data['_links']['webui']}",
            "retro_date": retro_date,
            "retro_title": page_title
        }
    except Exception as e:
        print(f"[Confluence] Error parsing retro page: {e}", flush=True)
        import traceback
        traceback.print_exc()
        return None

def parse_retro_section(html, section_title):
    """
    Extract bullet points from a Confluence section.
    Looks for heading matching section_title, then extracts <li> items until next heading.
    Handles Confluence @mentions properly.
    """
    import re
    from html.parser import HTMLParser
    
    class RetroParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.in_target_section = False
            self.items = []
            self.current_text = ""
            self.in_mention = False
            self.in_link_body = False
            
        def handle_starttag(self, tag, attrs):
            # Check if we're entering a heading with our section title
            if tag in ['h1', 'h2', 'h3', 'h4', 'h5', 'h6']:
                self.current_heading = True
            # Stop collecting if we hit another heading
            elif tag in ['h1', 'h2', 'h3', 'h4', 'h5', 'h6'] and self.in_target_section:
                self.in_target_section = False
            elif tag == 'li' and self.in_target_section:
                self.current_text = ""
            
            # Handle Confluence mention tags
            if self.in_target_section:
                # Confluence mentions: <ac:link><ri:user .../>
                if tag == 'ac:link':
                    self.in_mention = True
                elif tag == 'ac:plain-text-link-body':
                    self.in_link_body = True
                # Handle ri:user tag with username attribute
                elif tag == 'ri:user' and self.in_mention:
                    # Extract username from attributes if available
                    attrs_dict = dict(attrs)
                    username = attrs_dict.get('ri:username', attrs_dict.get('ri:userkey', ''))
                    if username and not self.in_link_body:
                        # Use username as fallback if no link body found
                        self.current_text += f"@{username} "
                
        def handle_endtag(self, tag):
            if tag == 'li' and self.in_target_section and self.current_text.strip():
                # Clean up extra spaces and colons
                cleaned = self.current_text.strip()
                # Remove leading colons that appear from empty mentions
                cleaned = re.sub(r'^:\s*', '', cleaned)
                # Remove multiple spaces
                cleaned = re.sub(r'\s+', ' ', cleaned)
                if cleaned:
                    self.items.append(cleaned)
                self.current_text = ""
            elif hasattr(self, 'current_heading') and tag in ['h1', 'h2', 'h3', 'h4', 'h5', 'h6']:
                self.current_heading = False
            
            # End mention handling
            if tag == 'ac:link':
                self.in_mention = False
            elif tag == 'ac:plain-text-link-body':
                self.in_link_body = False
                
        def handle_data(self, data):
            if hasattr(self, 'current_heading') and self.current_heading:
                # Check if this heading matches our section
                if section_title.lower() in data.lower():
                    self.in_target_section = True
                self.current_heading = False
            elif self.in_target_section:
                # If we're in a mention link body, this is the display name
                if self.in_link_body or self.in_mention:
                    # This is the actual name to display
                    self.current_text += data.strip() + " "
                else:
                    self.current_text += data
    
    parser = RetroParser()
    parser.feed(html)
    return parser.items[:5]  # Return max 5 items to keep widget compact

# -------------------------
# NORMALIZATION
# -------------------------
def normalize_project(f):
    raw = f.get(PROJECT_FIELD)
    if not raw:
        return "Other"
    if isinstance(raw, dict):
        raw = raw.get("value") or raw.get("name") or ""
    if not isinstance(raw, str):
        return "Other"
    raw = raw.strip()
    if not raw:
        return "Other"
    if "phoenix" in raw.lower():
        return "Phoenix"
    if "core" in raw.lower():
        return "Core"
    return "Other"

def get_rnd_lead_name(f):
    """Return the display name of the RnD Lead field, or 'Unassigned'."""
    raw = f.get(RND_LEAD_FIELD)
    if isinstance(raw, dict):
        return (raw.get("displayName") or "").strip() or "Unassigned"
    if isinstance(raw, str):
        return raw.strip() or "Unassigned"
    return "Unassigned"

def empty_bug_struct():
    return {
        "Blocker":      {"open": 0, "total": 0},
        "Critical":     {"open": 0, "total": 0},
        "Major":        {"open": 0, "total": 0},
        "Minor":        {"open": 0, "total": 0},
        "Unclassified": {"open": 0, "total": 0},
        "origin": {
            "Internal": {"open": 0, "total": 0},
            "Customer": {"open": 0, "total": 0},
            "Empty":    {"open": 0, "total": 0},
        },
    }

def issue_link(issue):
    key          = issue["key"]
    f            = issue["fields"]
    full_summary = (f.get("summary") or "").strip()
    display      = full_summary[:57] + "..." if len(full_summary) > 60 else full_summary

    status_name  = (f.get("status") or {}).get("name") or ""
    itype        = (f.get("issuetype") or {}).get("name") or ""
    assignee_raw = f.get("assignee") or {}
    assignee     = assignee_raw.get("displayName") or "Unassigned"

    sev_raw  = f.get(SEVERITY_FIELD)
    severity = (sev_raw or {}).get("value") if isinstance(sev_raw, dict) else None
    severity = severity or ""

    sp     = f.get(SP_FIELD)
    sp_str = str(int(sp)) if sp and float(sp) > 0 else ""

    created_raw = f.get("created") or ""
    age_str     = ""
    if created_raw:
        try:
            created  = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
            age_days = (datetime.now(timezone.utc) - created).days
            age_str  = f"{age_days}d"
        except Exception:
            pass

    return {
        "key":      key,
        "summary":  display,
        "full":     full_summary,
        "url":      f"{JIRA_BASE_URL}/browse/{key}",
        "status":   status_name,
        "type":     itype,
        "assignee": assignee,
        "severity": severity,
        "sp":       sp_str,
        "age":      age_str,
    }

# -------------------------
# BLOCKED CLASSIFICATION
# -------------------------
def _is_status_blocked(status):
    return "block" in status["name"].lower()

def _is_severity_blocker(f):
    if f.get("issuetype", {}).get("name") != "Bug":
        return False
    raw = f.get(SEVERITY_FIELD)
    sev = (raw or {}).get("value") if isinstance(raw, dict) else None
    return sev == "Blocker"

def _is_blocked(f, status):
    return _is_status_blocked(status) or _is_severity_blocker(f)

# -------------------------
# SLOWEST TICKET LINKS
# -------------------------
def _slowest_links(items, n=5):
    items.sort(key=lambda x: x[0], reverse=True)
    out = []
    for days, i in items[:n]:
        lnk             = issue_link(i)
        lnk["age_days"] = round(days)
        out.append(lnk)
    return out

# -------------------------
# SPRINT CARRYOVER DETECTION
# -------------------------
def _get_sprints_ago(issue, current_sprint_id):
    """
    Determine how many sprints ago this ticket first appeared.
    Returns 0 if this is the first sprint, 1 if from previous sprint, etc.
    Uses the Sprint field (customfield_10007) to count sprint history.
    """
    f = issue.get("fields", {})
    sprint_field = f.get("customfield_10007")
    
    # Sprint field can be None, a list, or empty
    if not sprint_field:
        return 0  # No sprint history, assume new
    
    # If it's a list, count how many sprints
    if isinstance(sprint_field, list):
        num_sprints = len(sprint_field)
        # If ticket is in only 1 sprint (current), it's new
        # If in 2 sprints, it came from 1 sprint ago, etc.
        return max(0, num_sprints - 1)
    
    # If it's a single value (not a list), assume it's new to this sprint
    return 0

# -------------------------
# ENGINEER LOAD
# -------------------------
def compute_engineer_load(issues):
    load = {}
    for i in issues:
        f  = i["fields"]
        sp = float(f.get(SP_FIELD) or 0)
        if sp <= 0:
            continue
        assignee = f.get("assignee") or {}
        name     = assignee.get("displayName") or "Unassigned"
        
        if name not in load:
            load[name] = {"sp": 0.0, "tickets": []}
        load[name]["sp"] += sp
        load[name]["tickets"].append(issue_link(i))

    result = []
    for name, data in sorted(load.items(), key=lambda x: x[1]["sp"], reverse=True):
        sp   = round(data["sp"], 1)
        tier = "critical" if sp >= SP_CRITICAL_LOW else "at_risk" if sp >= SP_AT_RISK_LOW else "under" if sp <= SP_UNDERALLOCATED else "ok"
        result.append({"name": name, "committed_sp": sp, "tier": tier, "tickets": data["tickets"]})
    return result

# -------------------------
# METRICS
# -------------------------
def compute_metrics(issues, sprint, done_ids):
    total = done = blocked = 0
    status_blocked_sp   = 0.0
    severity_blocker_sp = 0.0

    done_tickets = []
    not_done_tickets = []

    lead_bug       = []
    lead_bug_items = []
    lead_story        = []
    lead_story_items  = []
    lead_task        = []
    lead_task_items  = []

    now = datetime.now(timezone.utc)

    wip_0_3 = wip_4_7 = wip_8_plus = 0
    oldest_wip_days = 0

    lead_by_rnd = {}

    bug_project = {
        "Phoenix": empty_bug_struct(),
        "Core":    empty_bug_struct(),
        "Other":   empty_bug_struct(),
    }

    # Sprint carryover tracking
    carryover = {
        "new": {"count": 0, "sp": 0.0, "tickets": []},
        "prev_1": {"count": 0, "sp": 0.0, "tickets": []},
        "prev_2": {"count": 0, "sp": 0.0, "tickets": []},
        "prev_3": {"count": 0, "sp": 0.0, "tickets": []},
        "prev_4plus": {"count": 0, "sp": 0.0, "tickets": []},
    }

    current_sprint_id = sprint.get("id") if sprint else None

    for i in issues:
        f       = i["fields"]
        sp      = float(f.get(SP_FIELD) or 0)
        status  = f["status"]
        created = datetime.fromisoformat(f["created"].replace("Z", "+00:00"))

        is_done = (
            status["id"] in done_ids
            or status["name"] in EXTRA_DONE_STATUSES
        )
        
        # Get issue type for filtering
        itype = f.get("issuetype", {}).get("name")
        
        # Check if this is a subtask (handles both "Sub-task" and "Subtask")
        is_subtask = itype and itype.lower().replace("-", "") == "subtask"

        if f.get("issuetype", {}).get("name") == "Bug":
            raw      = f.get(SEVERITY_FIELD)
            severity = (raw or {}).get("value") if isinstance(raw, dict) else None
            if not severity or severity not in ["Blocker", "Critical", "Major", "Minor"]:
                severity = "Unclassified"

            project = normalize_project(f)
            bug_project[project][severity]["total"] += 1
            if not is_done:
                bug_project[project][severity]["open"] += 1

            raw_origin = f.get(BUG_ORIGIN_FIELD)
            if isinstance(raw_origin, dict):
                origin_val = (raw_origin.get("value") or "").strip()
            elif isinstance(raw_origin, str):
                origin_val = raw_origin.strip()
            else:
                origin_val = ""

            origin_key = (
                "Internal" if origin_val.lower() == "internal" else
                "Customer" if origin_val.lower() == "customer" else
                "Empty"
            )
            bug_project[project]["origin"][origin_key]["total"] += 1
            if not is_done:
                bug_project[project]["origin"][origin_key]["open"] += 1

        is_cancelled = "cancel" in status["name"].lower()
        res_raw      = f.get("resolutiondate")

        if res_raw and is_done and not is_cancelled:
            try:
                resolved = datetime.fromisoformat(res_raw.replace("Z", "+00:00"))
                days     = (resolved - created).total_seconds() / 86400
                if itype == "Bug":
                    lead_bug.append(days)
                elif itype == "Story":
                    lead_story.append(days)
                elif itype == "Task":
                    lead_task.append(days)
            except Exception:
                pass

        _TERMINAL_KEYWORDS = (
            "done", "cancel", "close", "resolv", "won't", "wont",
            "reject", "invalid", "duplicate", "release",
        )
        status_lower = status["name"].lower()
        is_terminal  = (
            is_done
            or any(kw in status_lower for kw in _TERMINAL_KEYWORDS)
        )

        if not is_terminal:
            age_days = (now - created).total_seconds() / 86400
            if itype == "Bug":
                lead_bug_items.append((age_days, i))
            elif itype == "Story":
                lead_story_items.append((age_days, i))
            elif itype == "Task":
                lead_task_items.append((age_days, i))

        if not is_done and itype != "Sub-task":
            age_days        = (now - created).total_seconds() / 86400
            oldest_wip_days = max(oldest_wip_days, age_days)
            if age_days <= 3:
                wip_0_3 += 1
            elif age_days <= 7:
                wip_4_7 += 1
            else:
                wip_8_plus += 1

        if sp <= 0:
            continue
        
        # EXCLUDE SUBTASKS from delivery metrics (check both "Sub-task" and "Subtask")
        # A story isn't done until ALL its subtasks are done, so count only parent-level items
        if is_subtask:
            continue

        total += sp
        if is_done:
            done += sp
            done_tickets.append(issue_link(i))
        else:
            not_done_tickets.append(issue_link(i))

        if not is_done:
            sb  = _is_status_blocked(status)
            svb = _is_severity_blocker(f)
            if sb or svb:
                blocked += sp
            if sb:
                status_blocked_sp += sp
            if svb:
                severity_blocker_sp += sp

        raw_lead  = f.get(RND_LEAD_FIELD)
        lead_name = get_rnd_lead_name(f)
        if lead_name not in lead_by_rnd:
            lead_by_rnd[lead_name] = {"done": 0.0, "total": 0.0, "tickets": []}
        lead_by_rnd[lead_name]["total"] += sp
        if is_done:
            lead_by_rnd[lead_name]["done"] += sp
        lead_by_rnd[lead_name]["tickets"].append(issue_link(i))

        # Determine sprint carryover category (exclude subtasks)
        if sp > 0 and current_sprint_id and not is_subtask:
            sprints_ago = _get_sprints_ago(i, current_sprint_id)
            category = None
            if sprints_ago == 0:
                category = "new"
            elif sprints_ago == 1:
                category = "prev_1"
            elif sprints_ago == 2:
                category = "prev_2"
            elif sprints_ago == 3:
                category = "prev_3"
            elif sprints_ago >= 4:
                category = "prev_4plus"
            
            if category:
                carryover[category]["count"] += 1
                carryover[category]["sp"] += sp
                carryover[category]["tickets"].append(issue_link(i))

    delivery    = (done / total) * 100    if total else 0
    blocked_pct = (blocked / total) * 100 if total else 0

    # Combine story and task for backward compatibility with lead_story_task metric
    lead_st = lead_story + lead_task
    lead_st_items = lead_story_items + lead_task_items

    return {
        "delivery":  round(delivery, 1),
        "blocked":    round(blocked_pct, 1),
        "blocked_sp": round(blocked, 1),
        "total_sp":   round(total, 1),
        "done_sp":    round(done, 1),
        "done_tickets": done_tickets,
        "not_done_tickets": not_done_tickets,
        "status_blocked_sp":   round(status_blocked_sp, 1),
        "severity_blocker_sp": round(severity_blocker_sp, 1),
        "lead_bug":              round(statistics.mean([days for days, _ in lead_bug_items]), 1) if lead_bug_items else 0,
        "lead_bug_n":            len(lead_bug_items),
        "lead_bug_slowest":      _slowest_links(lead_bug_items, 5),
        "lead_story":            round(statistics.mean([days for days, _ in lead_story_items]), 1) if lead_story_items else 0,
        "lead_story_n":          len(lead_story_items),
        "lead_story_slowest":    _slowest_links(lead_story_items, 5),
        "lead_task":             round(statistics.mean([days for days, _ in lead_task_items]), 1) if lead_task_items else 0,
        "lead_task_n":           len(lead_task_items),
        "lead_task_slowest":     _slowest_links(lead_task_items, 5),
        "lead_story_task":         round(statistics.mean([days for days, _ in lead_st_items]), 1) if lead_st_items else 0,
        "lead_story_task_n":       len(lead_st_items),
        "lead_story_task_slowest": _slowest_links(lead_st_items, 5),
        "wip_0_3":    wip_0_3,
        "wip_4_7":    wip_4_7,
        "wip_8_plus": wip_8_plus,
        "wip_oldest": round(oldest_wip_days, 1),
        "bug_project": bug_project,
        "lead_breakdown": sorted(
            [
                {
                    "name":     name,
                    "done_sp":  round(v["done"], 1),
                    "total_sp": round(v["total"], 1),
                    "pct":      round((v["done"] / v["total"]) * 100, 1) if v["total"] else 0,
                    "tickets":  v["tickets"],
                }
                for name, v in lead_by_rnd.items()
            ],
            key=lambda x: x["total_sp"], reverse=True
        ),
        "carryover": {
            "new": {
                "count": carryover["new"]["count"],
                "sp": round(carryover["new"]["sp"], 1),
                "tickets": carryover["new"]["tickets"],
            },
            "prev_1": {
                "count": carryover["prev_1"]["count"],
                "sp": round(carryover["prev_1"]["sp"], 1),
                "tickets": carryover["prev_1"]["tickets"],
            },
            "prev_2": {
                "count": carryover["prev_2"]["count"],
                "sp": round(carryover["prev_2"]["sp"], 1),
                "tickets": carryover["prev_2"]["tickets"],
            },
            "prev_3": {
                "count": carryover["prev_3"]["count"],
                "sp": round(carryover["prev_3"]["sp"], 1),
                "tickets": carryover["prev_3"]["tickets"],
            },
            "prev_4plus": {
                "count": carryover["prev_4plus"]["count"],
                "sp": round(carryover["prev_4plus"]["sp"], 1),
                "tickets": carryover["prev_4plus"]["tickets"],
            },
        },
    }

# -------------------------
# CRITICAL LINKS
# -------------------------
def extract_critical_links(issues, done_ids):
    now                    = datetime.now(timezone.utc)
    status_blocked_links   = []
    severity_blocker_links = []
    wip_aged               = []
    bugs_by_proj = {
        "Phoenix": {"Blocker": [], "Critical": [], "Major": [], "Minor": [], "Unclassified": []},
        "Core":    {"Blocker": [], "Critical": [], "Major": [], "Minor": [], "Unclassified": []},
        "Other":   {"Blocker": [], "Critical": [], "Major": [], "Minor": [], "Unclassified": []},
    }
    origin_by_proj = {
        "Phoenix": {"Internal": [], "Customer": [], "Empty": []},
        "Core":    {"Internal": [], "Customer": [], "Empty": []},
        "Other":   {"Internal": [], "Customer": [], "Empty": []},
    }

    for i in issues:
        f       = i["fields"]
        status  = f["status"]
        is_done = (
            status["id"] in done_ids
            or status["name"] in EXTRA_DONE_STATUSES
        )

        if not is_done:
            if _is_status_blocked(status):
                status_blocked_links.append(issue_link(i))
            if _is_severity_blocker(f):
                severity_blocker_links.append(issue_link(i))

        if not is_done and f.get("issuetype", {}).get("name") == "Bug":
            raw      = f.get(SEVERITY_FIELD)
            severity = (raw or {}).get("value") if isinstance(raw, dict) else None
            if not severity or severity not in ["Blocker", "Critical", "Major", "Minor"]:
                severity = "Unclassified"
            
            proj = normalize_project(f)
            bugs_by_proj[proj][severity].append(issue_link(i))

            raw_origin = f.get(BUG_ORIGIN_FIELD)
            if isinstance(raw_origin, dict):
                origin_val = (raw_origin.get("value") or "").strip().lower()
            elif isinstance(raw_origin, str):
                origin_val = raw_origin.strip().lower()
            else:
                origin_val = ""
            okey = "Internal" if origin_val == "internal" else "Customer" if origin_val == "customer" else "Empty"
            proj = normalize_project(f)
            origin_by_proj[proj][okey].append(issue_link(i))

        if not is_done and f.get("issuetype", {}).get("name") != "Sub-task":
            created  = datetime.fromisoformat(f["created"].replace("Z", "+00:00"))
            age_days = (now - created).total_seconds() / 86400
            if age_days >= 8:
                wip_aged.append((age_days, i))

    wip_aged.sort(key=lambda x: x[0], reverse=True)
    wip_oldest_links = []
    for age, i in wip_aged[:3]:
        lnk             = issue_link(i)
        lnk["age_days"] = round(age)
        wip_oldest_links.append(lnk)

    # All three WIP buckets as ticket lists for hover cards
    now2      = datetime.now(timezone.utc)
    wip_new   = []   # 0-3d
    wip_aging = []   # 4-7d
    wip_old   = []   # 8+d

    for i in issues:
        f      = i["fields"]
        status = f["status"]
        itype  = f.get("issuetype", {}).get("name")
        is_done = (
            status["id"] in done_ids
            or status["name"] in EXTRA_DONE_STATUSES
        )
        if is_done or itype == "Sub-task":
            continue
        created  = datetime.fromisoformat(f["created"].replace("Z", "+00:00"))
        age_days = (now2 - created).total_seconds() / 86400
        lnk             = issue_link(i)
        lnk["age_days"] = round(age_days)
        if age_days <= 3:
            wip_new.append((age_days, lnk))
        elif age_days <= 7:
            wip_aging.append((age_days, lnk))
        else:
            wip_old.append((age_days, lnk))

    def _sort_links(pairs):
        pairs.sort(key=lambda x: x[0], reverse=True)
        return [lnk for _, lnk in pairs]

    return {
        "status_blocked":   status_blocked_links[:10],
        "severity_blocker": severity_blocker_links[:10],
        "blocked": (status_blocked_links + [
            x for x in severity_blocker_links
            if x["key"] not in {y["key"] for y in status_blocked_links}
        ])[:10],
        "bugs_by_proj":   bugs_by_proj,
        "origin_by_proj": origin_by_proj,
        "wip_oldest":     wip_oldest_links,
        "wip_new":        _sort_links(wip_new),
        "wip_aging":      _sort_links(wip_aging),
        "wip_old":        _sort_links(wip_old),
    }

# -------------------------
# EXECUTIVE SUMMARY
# -------------------------
def compute_executive_summary(metrics):
    m  = metrics
    bp = m["bug_project"]

    open_blockers  = sum(bp[proj]["Blocker"]["open"]  for proj in bp)
    open_criticals = sum(bp[proj]["Critical"]["open"] for proj in bp)

    if m["delivery"] < 50 or m["blocked"] > 10 or open_blockers > 0:
        rag = "RED"
    elif m["delivery"] < 70 or m["blocked"] > 5 or open_criticals > 0:
        rag = "AMBER"
    else:
        rag = "GREEN"

    if rag == "RED":
        headline = "Delivery of planned content is significantly at risk \u2014 action needed."
    elif rag == "AMBER":
        headline = "Delivery of planned content has some concerns \u2014 monitor closely."
    else:
        headline = "Delivery of planned content is on track and healthy."

    highlights = []

    if m["blocked"] > 0:
        sb    = m["status_blocked_sp"]
        svb   = m["severity_blocker_sp"]
        parts = []
        if sb  > 0: parts.append(f"{sb} SP in Blocked status")
        if svb > 0: parts.append(f"{svb} SP from Blocker-severity bugs")
        detail = " / ".join(parts) if parts else ""
        highlights.append(
            f"{m['blocked']}% of points are blocked"
            + (f" ({detail})" if detail else "") + " \u2014 needs unblocking."
        )

    if open_blockers > 0:
        highlights.append(f"{open_blockers} open Blocker bug(s) across projects \u2014 resolve immediately.")
    elif open_criticals > 0:
        highlights.append(f"{open_criticals} open Critical bug(s) require attention this sprint.")
    else:
        highlights.append("No open Blocker or Critical bugs \u2014 quality is in good shape.")

    if m["wip_8_plus"] > 0:
        highlights.append(f"{m['wip_8_plus']} item(s) stuck in WIP for 8+ days \u2014 investigate blockers.")

    if m["total_sp"] > 0:
        highlights.append(
            f"{m['done_sp']} of {m['total_sp']} SP completed "
            f"({m['delivery']}% delivery rate)."
        )

    return {"rag": rag, "headline": headline, "highlights": highlights[:4]}

# -------------------------
# SPRINT PROGRESS
# -------------------------
def compute_sprint_progress(sprint):
    now   = datetime.now(timezone.utc)
    start = datetime.fromisoformat(sprint["startDate"].replace("Z", "+00:00"))
    end_original = datetime.fromisoformat(sprint["endDate"].replace("Z", "+00:00"))
    
    # Jira's endDate is typically set to END of previous day (or START of final day)
    # The sprint NAME shows the correct final working day, so add 1 day to match
    end_calc = end_original + timedelta(days=1)

    total_days   = max((end_calc - start).total_seconds() / 86400, 1)
    elapsed_days = min(max((now - start).total_seconds() / 86400, 0), total_days)
    remain_days  = max(total_days - elapsed_days, 0)
    pct          = round((elapsed_days / total_days) * 100, 1)

    return {
        "elapsed_days":   round(elapsed_days, 1),
        "remaining_days": round(remain_days, 1),
        "total_days":     round(total_days, 1),
        "pct_elapsed":    pct,
        "start_date":     start.strftime("%d %b"),
        "end_date":       end_calc.strftime("%d %b %Y"),  # Display the adjusted date to match sprint name
    }

# -------------------------
# PLANNING DATA (Sprint Planning Tab)
# -------------------------
def fetch_jql_issues(jql, max_results=100):
    """Fetch issues using JQL query."""
    url = f"{JIRA_BASE_URL}/rest/api/2/search"
    issues = []
    start = 0
    
    while True:
        r = safe_get(url, {
            "jql": jql,
            "startAt": start,
            "maxResults": 50,
            "fields": (
                f"summary,status,assignee,{SP_FIELD},created,"
                f"issuetype,{SEVERITY_FIELD},{PROJECT_FIELD},{RND_LEAD_FIELD}"
            ),
        })
        data = r.json()
        issues.extend(data.get("issues", []))
        
        if start + 50 >= data.get("total", 0) or len(issues) >= max_results:
            break
        start += 50
    
    return issues[:max_results]

def get_planning_data(current_sprint_name, current_sprint_id):
    """Fetch planning data for Sprint Planning tab."""
    try:
        # Shared JQL filters - exclude completed, non-active statuses, Epics, and Sub-tasks
        base_jql = 'project = ENG AND status NOT IN ("Done", "Cancelled", "Canceled", "PM Review", "Ready for Release", "In QA Review") AND issuetype NOT IN (Epic, Sub-task)'
        
        print(f"[planning_data] Starting planning data fetch...", flush=True)
        print(f"[planning_data] Base JQL: {base_jql}", flush=True)
        
        # 1. Current sprint open tickets
        current_sprint_url = f"{JIRA_BASE_URL}/rest/agile/1.0/sprint/{current_sprint_id}/issue"
        current_params = {
            "jql": base_jql,
            "maxResults": 500,
            "fields": (
                f"summary,status,assignee,{SP_FIELD},created,"
                f"issuetype,{SEVERITY_FIELD},{PROJECT_FIELD},{RND_LEAD_FIELD},"
                f"{PRIORITY_FIELD},priority"
            ),
        }
        
        try:
            current_resp = safe_get(current_sprint_url, current_params).json()
            current_sprint_open_raw = current_resp.get("issues", [])
            print(f"[planning_data] Current sprint open: {len(current_sprint_open_raw)} tickets", flush=True)
        except Exception as e:
            print(f"[planning_data] ERROR fetching current sprint: {e}", flush=True)
            current_sprint_open_raw = []
        
        # 2. Get all future sprints - find ALL planning sprints AND "Ready For Sprint"
        sprints_url = f"{JIRA_BASE_URL}/rest/agile/1.0/board/{BOARD_ID}/sprint?state=future"
        sprints_data = safe_get(sprints_url).json().get("values", [])
        print(f"[planning_data] Found {len(sprints_data)} future sprints", flush=True)
        
        planning_sprints = []  # List of {name, tickets}
        ready_bucket = []
        
        for sprint in sprints_data:
            sprint_name = sprint.get("name", "")
            sprint_id = sprint.get("id")
            print(f"[planning_data] Checking sprint: '{sprint_name}' (ID: {sprint_id})", flush=True)
            
            # Check for planning sprint (collect ALL, not just first)
            if "planning" in sprint_name.lower():
                print(f"[planning_data] Found planning sprint: '{sprint_name}'", flush=True)
                planning_sprint_url = f"{JIRA_BASE_URL}/rest/agile/1.0/sprint/{sprint_id}/issue"
                planning_params = {
                    "jql": base_jql,
                    "maxResults": 500,
                    "fields": (
                        f"summary,status,assignee,{SP_FIELD},created,"
                        f"issuetype,{SEVERITY_FIELD},{PROJECT_FIELD},{RND_LEAD_FIELD},"
                        f"{PRIORITY_FIELD},priority"
                    ),
                }
                try:
                    planning_resp = safe_get(planning_sprint_url, planning_params).json()
                    planning_tickets_raw = planning_resp.get("issues", [])
                    planning_tickets = [ticket_to_dict(t) for t in planning_tickets_raw]
                    planning_sprints.append({
                        "name": sprint_name,
                        "tickets": planning_tickets
                    })
                    print(f"[planning_data] Planning sprint '{sprint_name}': {len(planning_tickets)} tickets", flush=True)
                except Exception as e:
                    print(f"[planning_data] ERROR fetching planning sprint '{sprint_name}': {e}", flush=True)
            
            # Check for Ready For Sprint
            if "ready for sprint" in sprint_name.lower() and not ready_bucket:
                print(f"[planning_data] Found Ready For Sprint: '{sprint_name}'", flush=True)
                ready_sprint_url = f"{JIRA_BASE_URL}/rest/agile/1.0/sprint/{sprint_id}/issue"
                ready_params = {
                    "jql": base_jql,
                    "maxResults": 500,
                    "fields": (
                        f"summary,status,assignee,{SP_FIELD},created,"
                        f"issuetype,{SEVERITY_FIELD},{PROJECT_FIELD},{RND_LEAD_FIELD},"
                        f"{PRIORITY_FIELD},priority"
                    ),
                }
                try:
                    ready_resp = safe_get(ready_sprint_url, ready_params).json()
                    ready_bucket_raw = ready_resp.get("issues", [])
                    ready_bucket = [ticket_to_dict(t) for t in ready_bucket_raw]
                    print(f"[planning_data] Ready For Sprint: {len(ready_bucket)} tickets", flush=True)
                except Exception as e:
                    print(f"[planning_data] ERROR fetching ready bucket: {e}", flush=True)
        
        # Convert current sprint tickets
        current_sprint_open = [ticket_to_dict(t) for t in current_sprint_open_raw]
        
        result = {
            "current_sprint_open": current_sprint_open,
            "planning_sprints": planning_sprints,  # Changed: Array of {name, tickets}
            "ready_bucket": ready_bucket,
        }
        print(f"[planning_data] SUCCESS - Final counts - Current: {len(current_sprint_open)}, Planning sprints: {len(planning_sprints)}, Ready: {len(ready_bucket)}", flush=True)
        return result
    except Exception as e:
        print(f"[planning_data] FATAL ERROR: {e}", flush=True)
        import traceback
        traceback.print_exc()
        # Return empty data instead of None to prevent crashes
        return {
            "current_sprint_open": [],
            "planning_sprints": [],  # Changed to match new structure
            "ready_bucket": [],
        }

def ticket_to_dict(issue):
    """Convert Jira issue to planning ticket dict."""
    f = issue["fields"]
    key = issue["key"]
    assignee_raw = f.get("assignee") or {}
    assignee = assignee_raw.get("displayName") or ""
    
    sp = f.get(SP_FIELD)
    sp_val = int(sp) if sp and float(sp) > 0 else 0
    
    # Get issue type
    issue_type = (f.get("issuetype") or {}).get("name") or "Unknown"
    
    # Only get severity for bugs
    severity = ""
    if issue_type == "Bug":
        sev_raw = f.get(SEVERITY_FIELD)
        severity = (sev_raw or {}).get("value") if isinstance(sev_raw, dict) else None
        severity = severity or "Unclassified"
    
    # Get RnD Lead
    raw_lead = f.get(RND_LEAD_FIELD)
    lead = (raw_lead or {}).get("displayName") if isinstance(raw_lead, dict) else None
    
    # Get Priority - try both custom field and standard field
    priority_custom = f.get(PRIORITY_FIELD)
    priority_standard = f.get("priority")
    
    # Try custom field first, then standard field
    priority_raw = priority_custom or priority_standard
    
    # Extract priority value
    if priority_raw is None:
        priority = "Medium"
    elif isinstance(priority_raw, dict):
        priority = priority_raw.get("value") or priority_raw.get("name") or "Medium"
    elif isinstance(priority_raw, str):
        priority = priority_raw
    else:
        priority = "Medium"
    
    return {
        "key": key,
        "summary": (f.get("summary") or "").strip(),
        "assignee": assignee,
        "lead": lead or "",
        "sp": sp_val,
        "status": (f.get("status") or {}).get("name") or "",
        "project": normalize_project(f),
        "severity": severity,
        "type": issue_type,
        "priority": priority,
        "url": f"{JIRA_BASE_URL}/browse/{key}",
    }

# -------------------------
# PAYLOAD BUILDER
# -------------------------
def _build_payload():
    done_ids = get_done_statuses()

    active_values = safe_get(
        f"{JIRA_BASE_URL}/rest/agile/1.0/board/{BOARD_ID}/sprint?state=active"
    ).json().get("values", [])
    if not active_values:
        raise RuntimeError("No active sprint found for this board.")
    active = active_values[0]

    issues_now     = fetch_issues(active["id"])
    metrics_now    = compute_metrics(issues_now, active, done_ids)
    critical_links = extract_critical_links(issues_now, done_ids)
    engineer_load  = compute_engineer_load(issues_now)
    sprint_prog    = compute_sprint_progress(active)
    exec_summary   = compute_executive_summary(metrics_now)

    total_committed  = sum(e["committed_sp"] for e in engineer_load)
    critical_engs    = [e for e in engineer_load if e["tier"] == "critical"]
    at_risk_engs     = [e for e in engineer_load if e["tier"] == "at_risk"]
    under_alloc_engs = [e for e in engineer_load if e["tier"] == "under"]

    capacity = {
        "committed_sp":      round(total_committed, 1),
        "engineers":         engineer_load,
        "critical":          critical_engs,
        "at_risk":           at_risk_engs,
        "under_allocated":   under_alloc_engs,
        "sp_at_risk_low":    SP_AT_RISK_LOW,
        "sp_critical_low":   SP_CRITICAL_LOW,
        "sp_underallocated": SP_UNDERALLOCATED,
    }

    # ── Per-RnD-Lead breakdown ────────────────────────────────────────
    # Group issues by RnD Lead, then compute the full metric stack for each.
    # The frontend uses this to switch all tiles to a single lead's view.
    lead_issue_map = defaultdict(list)
    for i in issues_now:
        lead_issue_map[get_rnd_lead_name(i["fields"])].append(i)

    per_lead = {}
    for ln, li in sorted(lead_issue_map.items()):
        lm   = compute_metrics(li, active, done_ids)
        lcl  = extract_critical_links(li, done_ids)
        lel  = compute_engineer_load(li)
        le   = compute_executive_summary(lm)
        lt   = sum(e["committed_sp"] for e in lel)
        per_lead[ln] = {
            "metrics":           lm,
            "critical_links":    lcl,
            "executive_summary": le,
            "capacity": {
                "committed_sp":      round(lt, 1),
                "engineers":         lel,
                "critical":          [e for e in lel if e["tier"] == "critical"],
                "at_risk":           [e for e in lel if e["tier"] == "at_risk"],
                "under_allocated":   [e for e in lel if e["tier"] == "under"],
                "sp_at_risk_low":    SP_AT_RISK_LOW,
                "sp_critical_low":   SP_CRITICAL_LOW,
                "sp_underallocated": SP_UNDERALLOCATED,
            },
        }

    refreshed_at = datetime.now(timezone.utc).strftime("%d %b %Y, %H:%M UTC")

    # ── Planning Data for Sprint Planning tab ─────────────────────────
    planning_data = get_planning_data(active.get("name", ""), active["id"])
    
    # ── Retrospective from previous sprint ────────────────────────────
    # Calculate previous sprint's retrospective date
    # Sprint startDate format: "2026-05-14T00:00:00.000Z"
    retrospective = None
    if active.get("startDate"):
        try:
            # Parse current sprint start date
            start_date = datetime.fromisoformat(active["startDate"].replace("Z", "+00:00"))
            # Assume 2-week sprints - previous sprint ended ~14 days before current start
            # Retrospective typically happens on sprint end date (day before new sprint starts)
            prev_sprint_end = start_date - timedelta(days=1)
            retro_date = prev_sprint_end.strftime("%Y-%m-%d")
            
            print(f"[Confluence] Fetching retrospective for date: {retro_date}", flush=True)
            retrospective = fetch_retrospective(retro_date)
            
            if retrospective:
                print(f"[Confluence] Found retrospective with {len(retrospective.get('went_well', []))} positives and {len(retrospective.get('to_improve', []))} improvements", flush=True)
            else:
                print(f"[Confluence] No retrospective found for {retro_date}", flush=True)
        except Exception as e:
            print(f"[Confluence] Error calculating retrospective date: {e}", flush=True)

    return {
        "metrics":           metrics_now,
        "executive_summary": exec_summary,
        "critical_links":    critical_links,
        "capacity":          capacity,
        "sprint_progress":   sprint_prog,
        "sprint_name":       active.get("name", "Active Sprint"),
        "refreshed_at":      refreshed_at,
        "per_lead":          per_lead,   # NEW — keyed by RnD Lead display name
        "planning_data":     planning_data,  # NEW — Sprint Planning tab data
        "retrospective":     retrospective,  # NEW — Previous sprint's retrospective
    }


# -------------------------
# BACKGROUND REFRESH THREAD
# -------------------------
CACHE_RETRY_SECONDS = 15
CACHE_MAX_RETRIES   = 3

def _refresh_loop():
    while True:
        retries = 0
        while retries <= CACHE_MAX_RETRIES:
            try:
                payload = _build_payload()
                with _cache["lock"]:
                    _cache["data"]  = payload
                    _cache["error"] = None
                print(f"[cache] refreshed at {payload['refreshed_at']}", flush=True)
                break
            except Exception as exc:
                retries += 1
                with _cache["lock"]:
                    _cache["error"] = str(exc)
                if retries <= CACHE_MAX_RETRIES:
                    print(
                        f"[cache] refresh failed (attempt {retries}/{CACHE_MAX_RETRIES}): {exc} "
                        f"-- retrying in {CACHE_RETRY_SECONDS}s",
                        flush=True,
                    )
                    time.sleep(CACHE_RETRY_SECONDS)
                else:
                    print(
                        f"[cache] refresh failed after {CACHE_MAX_RETRIES} retries: {exc} "
                        f"-- next attempt in {CACHE_TTL_SECONDS}s",
                        flush=True,
                    )
        time.sleep(CACHE_TTL_SECONDS)


_werkzeug_child = os.environ.get('WERKZEUG_RUN_MAIN') == 'true'
_not_reloader   = 'WERKZEUG_RUN_MAIN' not in os.environ
if _werkzeug_child or _not_reloader:
    _bg_thread = threading.Thread(target=_refresh_loop, daemon=True)
    _bg_thread.start()


# -------------------------
# ROUTES
# -------------------------
@app.route("/api/dashboard")
def dashboard():
    with _cache["lock"]:
        payload = _cache["data"]
        error   = _cache["error"]

    if payload is None:
        msg = (
            f"Dashboard data is loading ({CACHE_TTL_SECONDS}s first build) — "
            f"please refresh in a moment."
            + (f" Last error: {error}" if error else "")
        )
        return jsonify({"error": msg}), 503

    if error:
        payload = dict(payload)
        payload["refreshed_at"] += f"  ⚠ last refresh failed: {error}"

    return jsonify(payload)

# -------------------------
# UI
# -------------------------
@app.route("/ui")
def ui():
    import json as _json

    with _cache["lock"]:
        payload = _cache["data"]
        error   = _cache["error"]

    if payload is None:
        msg = (
            f"Dashboard data is loading — please wait ~{CACHE_TTL_SECONDS}s and refresh."
            + (f" Last error: {error}" if error else "")
        )
        loading_html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="15">
<title>Sprint Health — Loading</title>
<style>
body{{font-family:Inter,system-ui,Arial,sans-serif;background:#f0f2f5;
     display:flex;align-items:center;justify-content:center;height:100vh;margin:0}}
.box{{background:white;padding:32px 40px;border-radius:12px;
      box-shadow:0 1px 4px rgba(0,0,0,.1);border-left:4px solid #d29922;max-width:480px}}
.lbl{{font-size:11px;font-weight:700;color:#d29922;text-transform:uppercase;
      letter-spacing:.06em;margin-bottom:10px}}
.msg{{font-size:14px;color:#333;line-height:1.5}}
.note{{font-size:11px;color:#aaa;margin-top:10px}}
</style></head>
<body><div class="box">
<div class="lbl">Loading&hellip;</div>
<div class="msg">{msg}</div>
<div class="note">This page will auto-refresh every 15 seconds.</div>
</div></body></html>"""
        return Response(loading_html, mimetype="text/html")

    if error:
        payload = dict(payload)
        payload["refreshed_at"] += f"  \u26a0 last refresh failed: {error}"

    data_js = _json.dumps(payload)

    return Response(f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>Sprint Health</title>
<style>
*, *::before, *::after {{ box-sizing: border-box; }}
body {{
    font-family: Inter, system-ui, Arial, sans-serif;
    background: #f0f2f5;
    padding: 28px 32px;
    margin: 0;
    color: #111;
}}

/* Hide spinner arrows on SP input fields (allow typing decimals freely) */
.planning-sp-input::-webkit-outer-spin-button,
.planning-sp-input::-webkit-inner-spin-button {{
    -webkit-appearance: none;
    margin: 0;
}}
.planning-sp-input[type=number] {{
    -moz-appearance: textfield;
}}

/* ── Page header ──────────────────────────────────────────────── */
.page-header {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 20px;
    gap: 16px;
    flex-wrap: wrap;
}}
.page-title  {{ font-size: 20px; font-weight: 700; color: #111; margin: 0; }}
.page-subtitle {{
    font-size: 14px;
    font-weight: 500;
    color: #666;
    margin: 4px 0 0 0;
    display: flex;
    align-items: center;
    gap: 12px;
}}
.page-subtitle strong {{ color: #333; }}
.refresh-stamp {{ font-size: 11px; color: #aaa; font-style: italic; }}

/* ── RnD Lead filter bar ──────────────────────────────────────── */
.lead-filter-bar {{
    display: flex;
    align-items: center;
    gap: 10px;
    background: white;
    border: 1px solid #e2e6ea;
    border-radius: 8px;
    padding: 6px 12px;
    box-shadow: 0 1px 3px rgba(0,0,0,0.06);
}}
.lead-filter-label {{
    font-size: 11px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: #888;
    white-space: nowrap;
}}
/* ── RnD Lead multi-select ────────────────────────────────── */
.lead-multiselect {{
    position: relative;
}}
.lead-ms-trigger {{
    font-family: Inter, system-ui, Arial, sans-serif;
    font-size: 13px;
    font-weight: 600;
    color: #0052cc;
    border: 1px solid #d0d7de;
    border-radius: 6px;
    padding: 5px 10px;
    background: #f6f8fb;
    cursor: pointer;
    display: flex;
    align-items: center;
    gap: 7px;
    min-width: 160px;
    max-width: 280px;
    transition: border-color 0.15s;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
}}
.lead-ms-trigger:focus {{
    outline: none;
    border-color: #0052cc;
    box-shadow: 0 0 0 2px rgba(0,82,204,0.15);
}}
.lead-ms-trigger:hover {{ border-color: #0052cc; }}
.lead-ms-arrow {{
    flex-shrink: 0;
    transition: transform 0.15s;
}}
.lead-ms-arrow.open {{ transform: rotate(180deg); }}
.lead-ms-panel {{
    display: none;
    position: absolute;
    top: calc(100% + 6px);
    left: 0;
    min-width: 220px;
    background: white;
    border: 1px solid #d0d7de;
    border-radius: 8px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.12);
    z-index: 1000;
    overflow: hidden;
}}
.lead-ms-panel.open {{ display: block; }}
.lead-ms-actions {{
    display: flex;
    gap: 0;
    border-bottom: 1px solid #eee;
}}
.lead-ms-action-btn {{
    font-family: Inter, system-ui, Arial, sans-serif;
    font-size: 11px;
    font-weight: 600;
    color: #0052cc;
    background: none;
    border: none;
    padding: 7px 14px;
    cursor: pointer;
    flex: 1;
    transition: background 0.1s;
}}
.lead-ms-action-btn:hover {{ background: #f0f4ff; }}
.lead-ms-action-btn + .lead-ms-action-btn {{ border-left: 1px solid #eee; }}
.lead-ms-list {{
    max-height: 260px;
    overflow-y: auto;
    padding: 4px 0;
}}
.lead-ms-item {{
    display: flex;
    align-items: center;
    gap: 9px;
    padding: 7px 14px;
    cursor: pointer;
    transition: background 0.1s;
    user-select: none;
}}
.lead-ms-item:hover {{ background: #f6f8fb; }}
.lead-ms-item input[type="checkbox"] {{
    width: 14px; height: 14px;
    accent-color: #0052cc;
    cursor: pointer;
    flex-shrink: 0;
}}
.lead-ms-item-label {{
    font-size: 13px;
    color: #333;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
}}
.lead-filter-badge {{
    font-size: 10px;
    font-weight: 700;
    border-radius: 10px;
    padding: 2px 8px;
    white-space: nowrap;
    transition: background 0.2s, color 0.2s;
}}
.lead-filter-badge.all  {{ background: #e8eeff; color: #2c4db5; }}
.lead-filter-badge.lead {{ background: #fef3cd; color: #b45309; }}

/* ── Section dividers ─────────────────────────────────────────── */
.section-label {{
    width: 100%;
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: #999;
    padding: 14px 0 6px;
    border-top: 1px solid #e2e6ea;
    margin-top: 4px;
}}
.section-label:first-child {{ border-top: none; padding-top: 0; }}

/* ── Grid ─────────────────────────────────────────────────────── */
.grid {{
    display: flex;
    gap: 16px;
    flex-wrap: wrap;
    align-items: flex-start;
}}

/* ── Base card ────────────────────────────────────────────────── */
.card {{
    background: white;
    padding: 14px 16px;
    border-radius: 10px;
    width: 220px;
    box-shadow: 0 1px 3px rgba(0,0,0,0.07);
    border-left: 4px solid #e2e6ea;
    display: flex;
    flex-direction: column;
}}
.card-leadtime {{
    background: white;
    padding: 14px 16px;
    border-radius: 10px;
    width: 240px;
    box-shadow: 0 1px 3px rgba(0,0,0,0.07);
    border-left: 4px solid #e2e6ea;
    display: flex;
    flex-direction: column;
}}
.card-blocked {{
    background: white;
    padding: 14px 16px;
    border-radius: 10px;
    width: 240px;
    box-shadow: 0 1px 3px rgba(0,0,0,0.07);
    border-left: 4px solid #e2e6ea;
    display: flex;
    flex-direction: column;
}}
.cap-card {{
    background: white;
    padding: 14px 16px;
    border-radius: 10px;
    width: 260px;
    box-shadow: 0 1px 3px rgba(0,0,0,0.07);
    border-left: 4px solid #e2e6ea;
}}

/* ── Executive card ───────────────────────────────────────────── */
.exec-card {{
    background: white;
    padding: 20px 24px;
    border-radius: 10px;
    width: 100%;
    box-shadow: 0 1px 3px rgba(0,0,0,0.07);
    margin-bottom: 8px;
    display: flex;
    gap: 20px;
    align-items: flex-start;
}}
.rag-badge {{
    flex-shrink: 0;
    width: 62px; height: 62px;
    border-radius: 50%;
    display: flex; align-items: center; justify-content: center;
    font-size: 12px; font-weight: 700; letter-spacing: 0.06em; color: white;
}}
.rag-GREEN {{ background: #2da44e; }}
.rag-AMBER {{ background: #d29922; }}
.rag-RED   {{ background: #cf222e; }}
.exec-body    {{ flex: 1; min-width: 0; }}
.exec-meta    {{ display: flex; align-items: baseline; gap: 12px; margin-bottom: 5px; }}
.exec-sprint  {{ font-size: 13px; font-weight: 700; color: #111; }}
.exec-dates   {{ font-size: 11px; color: #888; }}
.exec-headline {{ font-size: 15px; font-weight: 600; color: #333; margin-bottom: 10px; line-height: 1.4; }}
.exec-highlights {{ margin: 0; padding: 0; list-style: none; }}
.exec-highlights li {{
    font-size: 12px; color: #444;
    padding: 4px 0 4px 14px; position: relative;
    border-bottom: 1px solid #f0f0f0; line-height: 1.5;
}}
.exec-highlights li:last-child {{ border-bottom: none; }}
.exec-highlights li::before {{
    content: ""; position: absolute;
    left: 0; top: 50%; transform: translateY(-50%);
    width: 5px; height: 5px; border-radius: 50%; background: #ccc;
}}
.insight-card:hover {{
    transform: translateY(-2px);
    box-shadow: 0 4px 8px rgba(0,0,0,0.1) !important;
}}

/* ── Sprint progress arc ──────────────────────────────────────── */
.sprint-arc-wrap {{
    display: flex; align-items: center; gap: 16px;
}}
.sprint-arc-meta {{ display: flex; flex-direction: column; gap: 3px; }}
.sprint-arc-label {{ font-size: 10px; font-weight: 700; color: #999;
    text-transform: uppercase; letter-spacing: 0.07em; margin-bottom: 2px; }}
.sprint-arc-stat {{ font-size: 11px; color: #555; line-height: 1.6; }}
.sprint-arc-dates {{ font-size: 10px; color: #aaa; margin-top: 2px; }}

/* ── Card typography ──────────────────────────────────────────── */
.title        {{ font-size: 11px; color: #888; font-weight: 500; text-transform: uppercase; letter-spacing: 0.05em; }}
.project-title {{ font-size: 14px; font-weight: 700; color: #111; margin-bottom: 8px; }}
.value        {{ font-size: 22px; font-weight: 700; margin: 6px 0 2px; }}
.value-sub    {{ font-size: 12px; color: #888; margin-bottom: 4px; }}
.sub          {{ font-size: 11px; color: #888; }}

/* ── Lead time badge ──────────────────────────────────────────── */
.lt-type-badge {{
    display: inline-flex; align-items: center; gap: 5px;
    font-size: 11px; font-weight: 700; letter-spacing: 0.03em;
    text-transform: uppercase; border-radius: 4px;
    padding: 3px 8px; margin: 4px 0 6px;
}}
.lt-type-badge-bug   {{ background: #fde8e8; color: #9a1616; }}
.lt-type-badge-story {{ background: #dbeafe; color: #1e40af; }}
.lt-type-icon {{ font-size: 13px; line-height: 1; }}


/* ── KPI bar ──────────────────────────────────────────────────── */
.bar  {{ height: 6px; background: #eee; border-radius: 4px; margin-top: 6px;
         position: relative; overflow: visible; }}
.fill {{ height: 6px; border-radius: 4px; }}
/* Single combined KPI marker — floats above the bar, triangle tip points down onto it */
.kpi-marker {{
    position: absolute;
    bottom: calc(100% + 2px);
    transform: translateX(-50%);
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 1px;
    pointer-events: none;
    z-index: 4;
}}
.kpi-label {{
    font-size: 9px; font-weight: 700;
    color: #b91c1c;
    background: #fef2f2;
    border: 1px solid #fecaca;
    border-radius: 3px;
    padding: 1px 5px;
    white-space: nowrap;
    letter-spacing: 0.03em;
    line-height: 1.4;
}}
.kpi-tri {{
    font-size: 10px;
    color: #b91c1c;
    line-height: 1;
}}

/* ── Bug rows ─────────────────────────────────────────────────── */
.bug-row {{ display: flex; align-items: flex-start; gap: 8px; margin-top: 10px; }}
.bug-row-left {{
    width: 76px; flex-shrink: 0;
    display: flex; flex-direction: column; gap: 3px; padding-top: 2px;
}}
.bug-severity {{ font-size: 11px; font-weight: 600; color: #444; white-space: nowrap; }}
.bug-target-badge {{
    display: inline-block; font-size: 9px; font-weight: 700;
    color: #b91c1c; background: #fef2f2;
    border: 1px solid #fecaca; border-radius: 3px;
    padding: 1px 5px; white-space: nowrap; letter-spacing: 0.03em;
}}
.bug-target-triage {{ font-size: 9px; color: #ccc; font-style: italic; }}
.bug-row-right {{ flex: 1; min-width: 0; }}
.bug-count {{ font-size: 10px; color: #999; text-align: right; margin-bottom: 3px; }}
.bug-tkt-area {{ min-height: 22px; }}

/* ── Blocked sub-row ──────────────────────────────────────────── */
.blocked-type-badge {{
    display: inline-block; font-size: 9px; font-weight: 500;
    border-radius: 3px; padding: 1px 5px; white-space: nowrap;
}}
.blocked-type-status   {{ background: #e8eeff; color: #2c4db5; }}
.blocked-type-severity {{ background: #fde8e8; color: #9a1616; }}
.blocked-subrow-divider {{
    border: none; border-top: 1px dashed #e8e8e8;
    margin: 10px 0 8px;
}}

/* ── Expand toggles ───────────────────────────────────────────── */
.expand-toggle {{
    display: inline-block; margin-top: 4px;
    font-size: 10px; font-weight: 600; color: #0052cc;
    cursor: pointer; user-select: none;
    background: none; border: none; padding: 0; line-height: 1.4;
}}
.expand-toggle:hover {{ text-decoration: underline; }}
.expand-panel {{
    display: none; margin-top: 5px; padding-top: 5px;
    border-top: 1px solid #f0f0f0;
    flex-direction: column; gap: 5px;
}}
.expand-panel.open {{ display: flex; }}

/* ── Jira hover card ──────────────────────────────────────────── */
#jira-hover-card {{
    position: fixed;
    z-index: 9999;
    background: #1c2333;
    border: 1px solid #2d3a52;
    border-radius: 10px;
    box-shadow: 0 12px 32px rgba(0,0,0,0.45);
    padding: 12px 16px;
    width: 280px;
    max-height: 85vh;  /* Prevent overflow beyond viewport */
    overflow-y: auto;   /* Scroll entire card if needed */
    pointer-events: auto;
    display: none;
    font-family: Inter, system-ui, Arial, sans-serif;
}}
#jira-hover-card.visible {{ display: block; }}
#jira-hover-card .hc-key {{
    font-size: 12px; font-weight: 700; color: #58a6ff;
    margin-bottom: 6px; display: block; letter-spacing: 0.02em;
}}
#jira-hover-card .hc-summary {{
    font-size: 12px; color: #e6edf3; line-height: 1.5;
    margin-bottom: 10px; display: block;
}}
#jira-hover-card .hc-fields {{
    display: grid; grid-template-columns: auto 1fr;
    gap: 4px 10px; margin-bottom: 10px;
}}
#jira-hover-card .hc-label {{
    font-size: 10px; font-weight: 600; text-transform: uppercase;
    letter-spacing: 0.06em; white-space: nowrap; line-height: 1.6;
}}
#jira-hover-card .hc-val {{
    font-size: 11px; color: #e6edf3; line-height: 1.6;
}}
#jira-hover-card .hc-label.lbl-status   {{ color: #7ee787; }}
#jira-hover-card .hc-label.lbl-type     {{ color: #79c0ff; }}
#jira-hover-card .hc-label.lbl-assignee {{ color: #ffa657; }}
#jira-hover-card .hc-label.lbl-severity {{ color: #ff7b72; }}
#jira-hover-card .hc-label.lbl-sp       {{ color: #d2a8ff; }}
#jira-hover-card .hc-label.lbl-age      {{ color: #a8daff; }}
#jira-hover-card .hc-footer {{
    font-size: 10px; color: #6e7681;
    border-top: 1px solid #2d3a52;
    padding-top: 7px; display: block;
}}

/* ── Ticket items ─────────────────────────────────────────────── */
.tkt-item {{ display: flex; flex-direction: column; gap: 1px; padding-bottom: 4px;
    border-bottom: 1px solid #f6f6f6; border-radius: 4px;
    padding: 3px 4px; margin: 0 -4px; transition: background 0.1s; }}
.tkt-item:last-child {{ border-bottom: none; }}
.tkt-item:hover {{ background: #f0f4ff; }}
.tkt-key {{ font-size: 10px; font-weight: 700; color: #0052cc; text-decoration: none; white-space: nowrap; }}
.tkt-key:hover {{ text-decoration: underline; }}
.tkt-summary {{ font-size: 10px; color: #666; line-height: 1.3; word-break: break-word;
    cursor: default; }}
.tkt-summary[title] {{ cursor: help; }}

/* ── Engineer items ───────────────────────────────────────────── */
.eng-item {{ display: flex; align-items: center; justify-content: space-between; padding: 3px 0; border-bottom: 1px solid #f6f6f6; }}
.eng-item:last-child {{ border-bottom: none; }}
.eng-item-name {{ font-size: 10px; color: #444; flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
.eng-item-sp {{ font-size: 10px; font-weight: 700; margin-left: 8px; white-space: nowrap; }}
.eng-item-sp.critical    {{ color: #cf222e; }}
.eng-item-sp.at-risk     {{ color: #d29922; }}
.eng-item-sp.under-alloc {{ color: #0369a1; }}

/* ── Origin pills ─────────────────────────────────────────────── */
.origin-row {{ display: flex; gap: 6px; margin-top: 10px; padding-top: 8px; border-top: 1px solid #f0f0f0; }}
.origin-pill {{ display: flex; flex-direction: column; align-items: center; background: #f6f8fb;
    border-radius: 6px; padding: 4px 6px; flex: 1;
    transition: background 0.12s; }}
.origin-pill.has-tickets {{ cursor: pointer; }}
.origin-pill.has-tickets:hover {{ background: #e8eeff; }}
.origin-pill-label {{ font-size: 9px; color: #888; font-weight: 500; text-transform: uppercase; letter-spacing: 0.04em; }}
.origin-pill-count {{ font-size: 15px; font-weight: 700; color: #333; line-height: 1.2; }}
.origin-pill-empty .origin-pill-count {{ color: #bbb; }}

/* ── Capacity internals ───────────────────────────────────────── */
.cap-summary {{ display: flex; gap: 8px; margin-bottom: 10px; padding-bottom: 10px; border-top: 1px solid #f0f0f0; flex-wrap: wrap; }}
.cap-stat {{ display: flex; flex-direction: column; align-items: center; background: #f6f8fb; border-radius: 6px; padding: 5px 10px; }}
.cap-stat-label {{ font-size: 9px; color: #888; font-weight: 500; text-transform: uppercase; letter-spacing: 0.04em; }}
.cap-stat-value {{ font-size: 15px; font-weight: 700; color: #333; line-height: 1.3; }}
.cap-flag-row   {{ margin-top: 8px; }}
.cap-flag-header {{ display: flex; align-items: center; gap: 8px; margin-bottom: 2px; }}
.cap-flag-badge {{ display: inline-block; font-size: 10px; font-weight: 700; border-radius: 4px; padding: 2px 8px; white-space: nowrap; }}
.cap-flag-badge.critical    {{ background: #fde8e8; color: #cf222e; }}
.cap-flag-badge.at-risk     {{ background: #fef3cd; color: #b45309; }}
.cap-flag-badge.under-alloc {{ background: #e0f2fe; color: #0369a1; }}

/* ── Export Report Button ───────────────────────────────────────── */
.chart-picker-container {{
    position: relative;
    display: inline-block;
    margin-left: 16px;
}}
.chart-picker-btn {{
    background: white;
    color: #172B4D;
    border: 1px solid #DFE1E6;
    border-radius: 3px;
    padding: 8px 12px;
    font-size: 14px;
    font-weight: 500;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 6px;
    transition: background 0.1s ease;
}}
.chart-picker-btn:hover {{
    background: #F4F5F7;
}}
.chart-picker-btn svg {{
    width: 16px;
    height: 16px;
    transition: transform 0.2s ease;
}}
.chart-picker-btn.open svg {{
    transform: rotate(180deg);
}}
.chart-picker-dropdown {{
    position: absolute;
    top: 100%;
    right: 0;
    margin-top: 4px;
    background: white;
    border: 1px solid #DFE1E6;
    border-radius: 3px;
    box-shadow: 0 4px 12px rgba(0,0,0,0.15);
    padding: 8px 0;
    min-width: 280px;
    z-index: 1000;
    display: none;
}}
.chart-picker-dropdown.show {{
    display: block;
}}
.chart-picker-option {{
    padding: 8px 16px;
    display: flex;
    align-items: center;
    gap: 8px;
    cursor: pointer;
    transition: background 0.1s ease;
}}
.chart-picker-option:hover {{
    background: #F4F5F7;
}}
.chart-picker-option input[type="checkbox"] {{
    width: 16px;
    height: 16px;
    cursor: pointer;
}}
.chart-picker-option label {{
    cursor: pointer;
    flex: 1;
    font-size: 14px;
    color: #172B4D;
    user-select: none;
}}
.chart-picker-divider {{
    height: 1px;
    background: #DFE1E6;
    margin: 4px 0;
}}
.chart-picker-all {{
    padding: 8px 16px;
    font-weight: 600;
    color: #0052CC;
}}

.export-report-btn {{
    background: #0052CC;
    color: white;
    border: none;
    border-radius: 3px;
    padding: 8px 16px;
    font-size: 14px;
    font-weight: 500;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 6px;
    transition: background 0.1s ease;
    margin-left: 16px;
}}
.export-report-btn:hover {{
    background: #0065FF;
}}
.export-report-btn:active {{
    background: #0747A6;
}}
.export-report-btn:disabled {{
    opacity: 0.6;
    cursor: not-allowed;
    background: #0052CC;
}}
.export-report-btn svg {{
    width: 16px;
    height: 16px;
}}
@keyframes spin {{
    to {{ transform: rotate(360deg); }}
}}

/* ── Tabs Navigation ─────────────────────────────────────────────── */
.tabs-nav {{
    display: flex;
    gap: 0;
    margin-bottom: 20px;
    border-bottom: 1px solid #DFE1E6;
}}
.tab-btn {{
    background: transparent;
    border: none;
    padding: 12px 20px;
    font-size: 14px;
    font-weight: 500;
    color: #5E6C84;
    cursor: pointer;
    position: relative;
    transition: color 0.1s ease;
    border-bottom: 2px solid transparent;
    margin-bottom: -1px;
}}
.tab-btn:hover {{
    color: #172B4D;
}}
.tab-btn.active {{
    color: #0052CC;
    border-bottom-color: #0052CC;
}}
.tab-content {{
    display: none;
}}
.tab-content.active {{
    display: block;
}}
</style>
<script src="https://cdnjs.cloudflare.com/ajax/libs/html2canvas/1.4.1/html2canvas.min.js"></script>
</head>

<body>
<div class="page-header">
    <h1 class="page-title">Sprint Health Dashboard</h1>
    <div class="page-subtitle" id="page-subtitle"></div>

    <!-- ── RnD Lead filter (Sprint Health only) ───────────────────────────────────── -->
    <div class="lead-filter-bar" id="health-filter-bar">
        <span class="lead-filter-label">RnD Lead</span>
        <div class="lead-multiselect" id="lead-multiselect">
            <button class="lead-ms-trigger" id="lead-ms-trigger" type="button">
                <span id="lead-ms-label">All Sprint</span>
                <svg class="lead-ms-arrow" width="11" height="7" viewBox="0 0 11 7" fill="none">
                    <path d="M1 1l4.5 4.5L10 1" stroke="#888" stroke-width="1.6" stroke-linecap="round"/>
                </svg>
            </button>
            <div class="lead-ms-panel" id="lead-ms-panel">
                <div class="lead-ms-actions">
                    <button class="lead-ms-action-btn" id="lead-ms-all" type="button">All</button>
                    <button class="lead-ms-action-btn" id="lead-ms-none" type="button">None</button>
                </div>
                <div class="lead-ms-list" id="lead-ms-list"></div>
            </div>
        </div>
        <span class="lead-filter-badge all" id="lead-filter-badge">Full Sprint</span>
        
        <!-- Chart Picker -->
        <div class="chart-picker-container">
            <button class="chart-picker-btn" id="chart-picker-btn" type="button">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                    <rect x="3" y="3" width="7" height="7"/>
                    <rect x="14" y="3" width="7" height="7"/>
                    <rect x="14" y="14" width="7" height="7"/>
                    <rect x="3" y="14" width="7" height="7"/>
                </svg>
                Charts
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:12px;height:12px;">
                    <polyline points="6 9 12 15 18 9"/>
                </svg>
            </button>
            <div class="chart-picker-dropdown" id="chart-picker-dropdown">
                <div class="chart-picker-option chart-picker-all" id="select-all-charts">
                    <input type="checkbox" id="chart-all" checked>
                    <label for="chart-all">All Charts</label>
                </div>
                <div class="chart-picker-divider"></div>
                <div class="chart-picker-option">
                    <input type="checkbox" class="chart-toggle" data-chart="delivery" id="chart-delivery" checked>
                    <label for="chart-delivery">Delivery Pace</label>
                </div>
                <div class="chart-picker-option">
                    <input type="checkbox" class="chart-toggle" data-chart="blockers" id="chart-blockers" checked>
                    <label for="chart-blockers">Blockers</label>
                </div>
                <div class="chart-picker-option">
                    <input type="checkbox" class="chart-toggle" data-chart="bugs-severity" id="chart-bugs-severity" checked>
                    <label for="chart-bugs-severity">Open Bugs by Severity</label>
                </div>
                <div class="chart-picker-option">
                    <input type="checkbox" class="chart-toggle" data-chart="team-balance" id="chart-team-balance" checked>
                    <label for="chart-team-balance">Team Balance and Capacity</label>
                </div>
                <div class="chart-picker-option">
                    <input type="checkbox" class="chart-toggle" data-chart="carryover" id="chart-carryover" checked>
                    <label for="chart-carryover">Sprint Carryover</label>
                </div>
                <div class="chart-picker-option">
                    <input type="checkbox" class="chart-toggle chart-toggle-group" data-chart-group="bug-exposure-critical,bug-exposure-high,bug-exposure-medium" id="chart-bug-exposure" checked>
                    <label for="chart-bug-exposure">Bug Exposure (Phoenix, Core, Other)</label>
                </div>
                <div class="chart-picker-option">
                    <input type="checkbox" class="chart-toggle" data-chart="lead-time" id="chart-lead-time" checked>
                    <label for="chart-lead-time">Lead Time</label>
                </div>
            </div>
        </div>
        
        <!-- Export Report Button -->
        <button class="export-report-btn" id="export-report-btn" type="button">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M7 10l5 5 5-5M12 15V3"/>
            </svg>
            Export Report
        </button>
    </div>

    <span class="refresh-stamp" id="refresh-stamp"></span>
</div>

<!-- ── Tab Navigation ─────────────────────────────────────────────── -->
<div class="tabs-nav">
    <button class="tab-btn active" data-tab="health" type="button">
        Sprint Health
    </button>
    <button class="tab-btn" data-tab="planning" type="button">
        Sprint Planning
    </button>
</div>

<!-- ── Sprint Health Tab (Existing Dashboard - DO NOT MODIFY) ──────── -->
<div id="tab-health" class="tab-content active">
    <div id="app">Loading&hellip;</div>
</div>

<!-- ── Sprint Planning Tab (New Feature) ────────────────────────────── -->
<div id="tab-planning" class="tab-content">
    <!-- Planning Tab has its own RnD Lead Filter -->
    <div class="lead-filter-bar" style="margin-bottom: 24px;">
        <span class="lead-filter-label">RnD Lead</span>
        <div class="lead-multiselect" id="planning-lead-multiselect">
            <button class="lead-ms-trigger" id="planning-lead-ms-trigger" type="button">
                <span id="planning-lead-ms-label">All Sprint</span>
                <svg class="lead-ms-arrow" width="11" height="7" viewBox="0 0 11 7" fill="none">
                    <path d="M1 1l4.5 4.5L10 1" stroke="#888" stroke-width="1.6" stroke-linecap="round"/>
                </svg>
            </button>
            <div class="lead-ms-panel" id="planning-lead-ms-panel">
                <div class="lead-ms-actions">
                    <button class="lead-ms-action-btn" id="planning-lead-ms-all" type="button">All</button>
                    <button class="lead-ms-action-btn" id="planning-lead-ms-none" type="button">None</button>
                </div>
                <div class="lead-ms-list" id="planning-lead-ms-list"></div>
            </div>
        </div>
        <span class="lead-filter-badge all" id="planning-lead-filter-badge">Full Sprint</span>
        
        <!-- Engineer Filter -->
        <span class="lead-filter-label" style="margin-left: 24px;">Engineer</span>
        <div class="lead-multiselect" id="planning-eng-multiselect">
            <button class="lead-ms-trigger" id="planning-eng-ms-trigger" type="button">
                <span id="planning-eng-ms-label">All Engineers</span>
                <svg class="lead-ms-arrow" width="11" height="7" viewBox="0 0 11 7" fill="none">
                    <path d="M1 1l4.5 4.5L10 1" stroke="#888" stroke-width="1.6" stroke-linecap="round"/>
                </svg>
            </button>
            <div class="lead-ms-panel" id="planning-eng-ms-panel">
                <div class="lead-ms-actions">
                    <button class="lead-ms-action-btn" id="planning-eng-ms-all" type="button">All</button>
                    <button class="lead-ms-action-btn" id="planning-eng-ms-none" type="button">None</button>
                </div>
                <div class="lead-ms-list" id="planning-eng-ms-list"></div>
            </div>
        </div>
        <span class="lead-filter-badge all" id="planning-eng-filter-badge">All Engineers</span>
    </div>
    
    <div id="planning-app">
        <div style="padding: 40px; text-align: center; color: #666;">
            <h2 style="font-size: 24px; font-weight: 600; color: #333; margin-bottom: 16px;">
                🚧 Sprint Planning Tool
            </h2>
            <p style="font-size: 16px; margin-bottom: 24px;">
                Loading planning interface...
            </p>
        </div>
    </div>
</div>

<script>
// ── Embedded payload ───────────────────────────────────────────────────
var data = {data_js};

// ── Define leadNames immediately after data is available ────────────────
var leadNames = Object.keys(data.per_lead || {{}}).sort();
console.log('[INIT] leadNames defined:', leadNames);
    // ── Assignment Overrides for Planning ──────────────────────────────────
    var planningAssignmentOverrides = {{}};  // {{ ticketKey: newEngineerName }}
    var planningSpOverrides = {{}};  // {{ ticketKey: newSpValue }}
    var planningVacationDays = {{}};  // {{ engineerName: vacationDays }}
    var planningTeamHolidayDays = {{}};  // {{ leadName: teamHolidayDays }} - per RND Lead
    var planningEngineerToLead = {{}};  // {{ engineerName: leadName }} - persistent mapping
    
    // ── Jira Commit Tracking (GLOBAL) ──────────────────────────────────────
    window.pendingJiraChanges = {{}};  // {{ ticketKey: {{ assignee: {{old, new}}, story_points: {{old, new}} }} }}
    
    // Restore assignment overrides from sessionStorage
    try {{
        var savedOverrides = sessionStorage.getItem('planning_assignment_overrides');
        if (savedOverrides) {{
            planningAssignmentOverrides = JSON.parse(savedOverrides);
            console.log('[Planning] Restored', Object.keys(planningAssignmentOverrides).length, 'assignment overrides');
        }}
    }} catch(ex) {{
        console.error('[Planning] Error restoring overrides:', ex);
    }}
    
    // Restore SP overrides from sessionStorage
    try {{
        var savedSpOverrides = sessionStorage.getItem('planning_sp_overrides');
        if (savedSpOverrides) {{
            planningSpOverrides = JSON.parse(savedSpOverrides);
            console.log('[Planning] Restored', Object.keys(planningSpOverrides).length, 'SP overrides');
        }}
    }} catch(ex) {{
        console.error('[Planning] Error restoring SP overrides:', ex);
    }}
    
    // Restore vacation/holiday data from sessionStorage
    try {{
        var savedVacation = sessionStorage.getItem('planning_vacation_days');
        if (savedVacation) {{
            planningVacationDays = JSON.parse(savedVacation);
            console.log('[Planning] Restored vacation for', Object.keys(planningVacationDays).length, 'engineers');
        }}
        var savedHolidays = sessionStorage.getItem('planning_team_holidays');
        if (savedHolidays) {{
            planningTeamHolidayDays = JSON.parse(savedHolidays) || {{}};
            console.log('[Planning] Restored team holidays for', Object.keys(planningTeamHolidayDays).length, 'teams');
        }}
        var savedEngToLead = sessionStorage.getItem('planning_engineer_to_lead');
        if (savedEngToLead) {{
            planningEngineerToLead = JSON.parse(savedEngToLead) || {{}};
            console.log('[Planning] Restored engineer-to-lead mapping for', Object.keys(planningEngineerToLead).length, 'engineers');
        }}
    }} catch(ex) {{
        console.error('[Planning] Error restoring vacation/holiday data:', ex);
    }}



// ── SPLIT GAP AND REMAINING TICKETS ────────────────────────────────────
function splitGapAndRemaining(notDoneTickets, gapSP, carryover) {{
    // SAFETY: Filter out any Done tickets (shouldn't be here but just in case)
    notDoneTickets = notDoneTickets.filter(function(t) {{
        return t.status !== 'Done';
    }});
    
    // Build a priority-sorted list of incomplete tickets
    var ticketsWithAge = [];
    
    // Helper to tag tickets with their age bucket
    function tagTickets(tickets, ageBucket, priority) {{
        tickets.forEach(function(t) {{
            // Skip Done tickets
            if (t.status === 'Done') return;
            
            ticketsWithAge.push({{
                ticket: t,
                ageBucket: ageBucket,
                priority: priority,
                sp: parseFloat(t.sp) || 0
            }});
        }});
    }}
    
    // Add tickets from oldest to newest (higher priority = older)
    if (carryover) {{
        tagTickets(carryover.prev_4plus.tickets || [], 'prev_4plus', 5);
        tagTickets(carryover.prev_3.tickets || [], 'prev_3', 4);
        tagTickets(carryover.prev_2.tickets || [], 'prev_2', 3);
        tagTickets(carryover.prev_1.tickets || [], 'prev_1', 2);
        tagTickets(carryover.new.tickets || [], 'new', 1);
    }}
    
    // For any tickets not in carryover data, add them as lowest priority
    var carryoverKeys = new Set(ticketsWithAge.map(function(tw) {{ return tw.ticket.key; }}));
    notDoneTickets.forEach(function(t) {{
        // Skip if in carryover or Done
        if (carryoverKeys.has(t.key) || t.status === 'Done') return;
        
        ticketsWithAge.push({{
            ticket: t,
            ageBucket: 'unknown',
            priority: 0,
            sp: parseFloat(t.sp) || 0
        }});
    }});
    
    // Sort by priority (highest first)
    ticketsWithAge.sort(function(a, b) {{ return b.priority - a.priority; }});
    
    // Allocate to gap until we reach gapSP
    var gapTickets = [];
    var remainingTickets = [];
    var allocatedSP = 0;
    
    ticketsWithAge.forEach(function(tw) {{
        if (allocatedSP < gapSP) {{
            gapTickets.push(tw.ticket);
            allocatedSP += tw.sp;
        }} else {{
            remainingTickets.push(tw.ticket);
        }}
    }});
    
    return {{
        gap: gapTickets,
        remaining: remainingTickets
    }};
}}

console.log('[INIT] splitGapAndRemaining function loaded');

// ── Tab Switching Logic ───────────────────────────────────────────────
document.querySelectorAll('.tab-btn').forEach(function(btn) {{
    btn.addEventListener('click', function() {{
        var tabName = this.getAttribute('data-tab');
        
        // Update buttons
        document.querySelectorAll('.tab-btn').forEach(function(b) {{
            b.classList.remove('active');
        }});
        this.classList.add('active');
        
        // Update content
        document.querySelectorAll('.tab-content').forEach(function(content) {{
            content.classList.remove('active');
        }});
        document.getElementById('tab-' + tabName).classList.add('active');
        
        // Show/hide health filter bar based on tab
        var healthFilterBar = document.getElementById('health-filter-bar');
        if (healthFilterBar) {{
            healthFilterBar.style.display = tabName === 'health' ? 'flex' : 'none';
        }}
        
        // Initialize planning tab on first visit
        if (tabName === 'planning' && !window.planningInitialized) {{
            initializePlanningTab();
            window.planningInitialized = true;
        }}
    }});
}});

// Restore active tab from before reload
(function() {{
    var savedTab = sessionStorage.getItem('active_tab');
    if (savedTab && savedTab !== 'health') {{
        // Find and click the saved tab button
        var tabBtn = document.querySelector('.tab-btn[data-tab="' + savedTab + '"]');
        if (tabBtn) {{
            tabBtn.click();
        }}
    }}
}})();

// Auto-reload every TTL so the page stays fresh without manual refresh.
// Save the current lead selection and active tab so we can restore after reload.
setTimeout(function(){{
    console.log('[Auto-Reload] ⏰ 2-minute timer expired, saving state before reload...');
    
    // Save HEALTH tab lead filter
    var names = _checkedNames();
    if (names.length > 0 && names.length < leadNames.length) {{
        sessionStorage.setItem('sprint_lead_filter', JSON.stringify(names));
        console.log('[Auto-Reload] Saved Health tab filter:', names);
    }} else {{
        sessionStorage.removeItem('sprint_lead_filter');
        console.log('[Auto-Reload] Cleared Health tab filter (all or none selected)');
    }}
    
    // Save PLANNING tab lead filter
    console.log('[Auto-Reload] Current planningLeadFilter:', planningLeadFilter);
    if (planningLeadFilter && planningLeadFilter.length > 0) {{
        sessionStorage.setItem('planning_lead_filter_autoreload', JSON.stringify(planningLeadFilter));
        console.log('[Auto-Reload] ✅ Saved Planning tab filter:', planningLeadFilter);
    }} else {{
        sessionStorage.removeItem('planning_lead_filter_autoreload');
        console.log('[Auto-Reload] ⚠️ Planning filter is null/empty, not saving');
    }}
    
    // Save active tab
    var activeTab = document.querySelector('.tab-btn.active');
    if (activeTab) {{
        sessionStorage.setItem('active_tab', activeTab.getAttribute('data-tab'));
        console.log('[Auto-Reload] Saved active tab:', activeTab.getAttribute('data-tab'));
    }}
    
    // Save planning selected tickets
    sessionStorage.setItem('planning_selected_tickets', JSON.stringify(planningSelectedTickets));
    
    // Save scroll position and expanded pools
    var planningApp = document.getElementById('planning-app');
    if (planningApp) {{
        sessionStorage.setItem('planning_scroll_top', planningApp.scrollTop || 0);
    }}
    
    // Save which pools are expanded
    var expandedPools = [];
    document.querySelectorAll('[id^="pool-content-"]').forEach(function(pool) {{
        if (pool.style.display !== 'none') {{
            expandedPools.push(pool.id.replace('pool-content-', ''));
        }}
    }});
    sessionStorage.setItem('planning_expanded_pools', JSON.stringify(expandedPools));
    
    location.reload();
}}, {CACHE_TTL_SECONDS} * 1000);

// ── Sprint progress is always sprint-wide (not per-lead) ───────────────
var sp = data.sprint_progress;

// ── RAG colour helpers ─────────────────────────────────────────────────
var C_GREEN   = '#2da44e';
var C_AMBER   = '#d29922';
var C_RED     = '#cf222e';
var C_NEUTRAL = '#e2e6ea';

function ragColor(ok, near){{ return ok ? C_GREEN : near ? C_AMBER : C_RED; }}
function ragHigh(val, target){{ return ragColor(val >= target, val >= target * 0.7); }}
function ragLow(val, target) {{ return ragColor(val <= target, val <= target * 1.3); }}
function ragPace(val, finalTarget, elapsedPct){{
    if (elapsedPct < 20) return C_GREEN;
    var expected = finalTarget * (elapsedPct / 100);
    return ragColor(val >= expected, val >= expected * 0.7);
}}

function bugCardColor(data){{
    if (data.Blocker.open > 0)  return C_RED;
    if (data.Critical.open > 0) return C_AMBER;
    if (data.Major.open > 5)    return C_AMBER;
    return C_GREEN;
}}
function wipCardColor(m){{
    if (m.wip_8_plus > 10) return C_RED;
    if (m.wip_4_7 > 15)    return C_AMBER;
    return C_GREEN;
}}
function capCardColor(cap){{
    if ((cap.critical       || []).length > 0) return C_RED;
    if ((cap.at_risk        || []).length > 0) return C_AMBER;
    if ((cap.under_allocated|| []).length > 0) return '#0ea5e9';  // sky-blue for under-alloc
    return C_GREEN;
}}

// ── Helpers ────────────────────────────────────────────────────────────
var _uid = 0;
function _uid_next(){{ return 'p' + (++_uid); }}
function _safe(s){{ return (s||'').replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/</g,'&lt;'); }}

function _ticketRows(items, showAge){{
    return items.map(function(lnk){{
        var keyLabel = lnk.key + (showAge && lnk.age_days ? ' (' + lnk.age_days + 'd)' : '');
        var full     = lnk.full || lnk.summary;
        var display  = full.length > 50 ? full.slice(0,47)+'...' : full;
        return '<div class="tkt-item">'
            + '<a class="tkt-key jira-hover-link" href="' + lnk.url + '" target="_blank"'
            +    ' data-key="'      + _safe(lnk.key)      + '"'
            +    ' data-summary="'  + _safe(full)          + '"'
            +    ' data-status="'   + _safe(lnk.status)    + '"'
            +    ' data-type="'     + _safe(lnk.type)      + '"'
            +    ' data-assignee="' + _safe(lnk.assignee)  + '"'
            +    ' data-severity="' + _safe(lnk.severity)  + '"'
            +    ' data-sp="'       + _safe(lnk.sp)        + '"'
            +    ' data-age="'      + _safe(lnk.age)       + '"'
            +    ' data-url="'      + _safe(lnk.url)       + '"'
            +    '>' + keyLabel + '</a>'
            + '<span class="tkt-summary">' + display + '</span>'
            + '</div>';
    }}).join('');
}}

function _collapsible(lbl, rowsHtml, toggleColor){{
    var id  = _uid_next();
    var sty = toggleColor ? ' style="color:' + toggleColor + ';"' : '';
    return '<span class="expand-toggle" data-panel="' + id + '" data-label="' + lbl + '"' + sty + '>'
        + '&#9658; ' + lbl
        + '</span>'
        + '<div class="expand-panel" id="' + id + '">' + rowsHtml + '</div>';
}}

function collapsibleList(items, singular, showAge){{
    if (!items || items.length === 0) return '';
    var n   = items.length;
    var lbl = n + ' ' + singular + (n !== 1 ? 's' : '');
    return _collapsible(lbl, _ticketRows(items, showAge), null);
}}

function bugTicketList(items){{ return collapsibleList(items, 'ticket', false); }}

function _engRows(engs, tierClass){{
    return engs.map(function(e){{
        return '<div class="eng-item">'
            + '<span class="eng-item-name" title="' + e.name + '">' + e.name + '</span>'
            + '<span class="eng-item-sp ' + tierClass + '">' + e.committed_sp + ' SP</span>'
            + '</div>';
    }}).join('');
}}

function engCollapsible(engs, lbl, tierClass, color){{
    if (!engs || engs.length === 0) return '';
    var n = engs.length;
    return _collapsible(n + ' ' + lbl + (n !== 1 ? 's' : ''), _engRows(engs, tierClass), color);
}}

function withBorder(cls, color, innerHtml){{
    return '<div class="' + cls + '" style="border-left-color:' + color + ';">'
        + innerHtml
        + '</div>';
}}

// ── Executive summary + sprint progress ───────────────────────────────
// CHANGE: accepts `m` (metrics), `cap` (capacity), and `cl` (critical_links) 
// to render the compact bug-severity chart (with hover) and team-balance chart 
// alongside the sprint-progress arc.
function execSummaryCard(es, sprintName, leadLabel, m, cap, cl, retro){{
    // Transform highlights into mini-cards with icons and severity colors
    var highlightCards = es.highlights.map(function(h) {{
        var icon, borderColor, bgColor;
        var lower = h.toLowerCase();
        
        // POSITIVE first
        if (lower.indexOf('good shape') >= 0 || 
            lower.indexOf('in good') >= 0 ||
            lower.indexOf('quality is good') >= 0 ||
            lower.indexOf('healthy') >= 0 || 
            lower.indexOf('on track') >= 0 ||
            lower.indexOf('no open blocker') >= 0 ||
            lower.indexOf('no open critical') >= 0 ||
            lower.indexOf('no blocker') >= 0 ||
            lower.indexOf('no critical') >= 0) {{
            icon = '✅';
            borderColor = '#22c55e';
            bgColor = '#f0fdf4';
        }} 
        // CRITICAL
        else if (lower.indexOf('blocker') >= 0 || 
                 lower.indexOf('critical') >= 0 ||
                 lower.indexOf('severe') >= 0 || 
                 lower.indexOf('urgent') >= 0 ||
                 lower.indexOf('action needed') >= 0 ||
                 lower.indexOf('significantly') >= 0) {{
            icon = '🔴';
            borderColor = '#dc2626';
            bgColor = '#fef2f2';
        }} 
        // WARNING
        else if (lower.indexOf('at risk') >= 0 || 
                 lower.indexOf('risk') >= 0 ||
                 lower.indexOf('concern') >= 0 || 
                 lower.indexOf('behind') >= 0 || 
                 lower.indexOf('struggling') >= 0) {{
            icon = '⚠️';
            borderColor = '#f59e0b';
            bgColor = '#fffbeb';
        }} 
        else {{
            icon = '📊';
            borderColor = '#0052CC';
            bgColor = '#f0f7ff';
        }}
        
        var emphasized = h.replace(/(\\d+%?|\\d+\\/\\d+)/g, '<strong>$1</strong>');
        
        return '<div class="insight-card" style="'
            + 'border-left: 3px solid ' + borderColor + ';'
            + 'background: ' + bgColor + ';'
            + 'padding: 10px 12px;'
            + 'border-radius: 4px;'
            + 'box-shadow: 0 1px 3px rgba(0,0,0,0.05);'
            + 'transition: all 0.15s ease;'
            + '">'
            + '<div style="display: flex; align-items: flex-start; gap: 8px;">'
            + '<span style="font-size: 16px; flex-shrink: 0; line-height: 1;">' + icon + '</span>'
            + '<div style="font-size: 12px; color: #374151; line-height: 1.5;">' + emphasized + '</div>'
            + '</div>'
            + '</div>';
    }}).join('');
    
    // Smart color-coding for headline
    var h = es.headline.toLowerCase();
    var headlineIcon, headlineColor, headlineBg;
    
    if (h.indexOf('good shape') >= 0 || h.indexOf('in good') >= 0 || h.indexOf('healthy') >= 0 || 
        h.indexOf('on track') >= 0 || h.indexOf('no open blocker') >= 0 || h.indexOf('no open critical') >= 0) {{
        headlineIcon = '✅';
        headlineColor = '#166534';
        headlineBg = '#f0fdf4';
    }}
    else if (h.indexOf('at risk') >= 0 || h.indexOf('caution') >= 0 || h.indexOf('behind') >= 0) {{
        headlineIcon = '⚠️';
        headlineColor = '#92400e';
        headlineBg = '#fffbeb';
    }}
    else if (h.indexOf('action needed') >= 0 || h.indexOf('urgent') >= 0 || h.indexOf('significantly') >= 0) {{
        headlineIcon = '🔴';
        headlineColor = '#991b1b';
        headlineBg = '#fef2f2';
    }}
    else {{
        headlineIcon = '📊';
        headlineColor = '#1e40af';
        headlineBg = '#eff6ff';
    }}
    
    var pct      = sp.pct_elapsed;
    var fillCol  = '#0052cc';
    var remLabel = sp.remaining_days < 1
        ? 'Last day'
        : Math.ceil(sp.remaining_days) + ' day' + (Math.ceil(sp.remaining_days) !== 1 ? 's' : '') + ' remaining';

    var arcLen    = 119.4;
    var arcOffset = arcLen * (1 - pct / 100);
    var pctLabel  = Math.round(pct) + '%';

    var filterNote = leadLabel
        ? '<span style="display:inline-block;margin-left:10px;font-size:11px;'
          + 'font-weight:600;color:#b45309;background:#fef3cd;border-radius:4px;'
          + 'padding:1px 8px;">&#9654; ' + leadLabel + '</span>'
        : '';

    // Calculate pill colors FIRST (before using in progressHtml)
    var daysLeft = sp.remaining_days;
    var pillBg, pillBorder, pillColor;
    
    // Color based on sprint progress
    if (daysLeft > sp.total_days * 0.6) {{
        // Beginning of sprint - GREEN
        pillBg = 'linear-gradient(135deg, #dcfce7, #bbf7d0)';
        pillBorder = '#22c55e';
        pillColor = '#166534';
    }} else if (daysLeft > sp.total_days * 0.3) {{
        // Middle of sprint - YELLOW
        pillBg = 'linear-gradient(135deg, #fef3c7, #fde047)';
        pillBorder = '#eab308';
        pillColor = '#854d0e';
    }} else if (daysLeft > 2) {{
        // Towards end - AMBER/ORANGE
        pillBg = 'linear-gradient(135deg, #fed7aa, #fdba74)';
        pillBorder = '#f97316';
        pillColor = '#9a3412';
    }} else {{
        // Last 2 days - RED
        pillBg = 'linear-gradient(135deg, #fecaca, #fca5a5)';
        pillBorder = '#ef4444';
        pillColor = '#991b1b';
    }}
    
    var daysLabel = daysLeft < 1 ? 'Last day!' 
                  : daysLeft < 2 ? '1 day left'
                  : Math.ceil(daysLeft) + ' days left';

    var progressHtml =
        '<div style="display:flex;flex-direction:column;align-items:center;border-top:2px solid ' + pillBorder + ';padding-top:8px;">'
      // Title at top (aligned with other charts)
      + '<div style="font-size:10px;font-weight:700;text-transform:uppercase;'
      +      'letter-spacing:0.07em;color:#999;margin-bottom:6px;align-self:flex-start;">Sprint Timeline</div>'
      // Arc
      + '<svg width="96" height="58" viewBox="0 0 96 58">'
      +   '<path d="M9,48 A39,39 0 0,1 87,48" fill="none" stroke="#eee" stroke-width="9" stroke-linecap="round"/>'
      +   '<path d="M9,48 A39,39 0 0,1 87,48" fill="none" stroke="#0052cc" stroke-width="9" stroke-linecap="round"'
      +     ' stroke-dasharray="' + arcLen + '" stroke-dashoffset="' + arcOffset + '"/>'
      +   '<text x="48" y="44" text-anchor="middle" font-size="14" font-weight="700" fill="#0052cc" font-family="Inter,system-ui,Arial,sans-serif">' + pctLabel + '</text>'
      + '</svg>'
      // Separator line below arc (like Blockers chart)
      + '<div style="width:100%;height:1px;background:#e5e7eb;margin:8px 0 6px 0;"></div>'
      // Status below separator
      + '<span class="sprint-arc-stat" style="margin-top:0;">' + Math.round(sp.elapsed_days) + ' days elapsed</span>';
    
    progressHtml +=
          // Pill below "days elapsed" - smaller, more proportional
          '<div style="display:inline-block;margin-top:6px;'
        +      'background:' + pillBg + ';'
        +      'border:1.5px solid ' + pillBorder + ';'
        +      'border-radius:6px;padding:3px 10px;'
        +      'box-shadow:0 1px 3px rgba(0,0,0,0.08);">'
        + '<span style="font-size:10px;color:' + pillColor + ';font-weight:700;">⏱ ' + daysLabel + '</span>'
        + '</div>'
        // Dates below pill
        +   '<span class="sprint-arc-dates" style="margin-top:4px;">' + sp.start_date + ' \u2013 ' + sp.end_date + '</span>'
        + '</div>';  // Close flex container

    // ── Dedicated BLOCKERS chart (severity + status) ──────────────────
    var blockersHtml = '';
    if (m && cl) {{
        var blockerSeverityTickets = [];
        var blockedStatusTickets = [];
        
        // Get Blocker severity bugs
        if (cl.bugs_by_proj) {{
            ['Phoenix', 'Core', 'Other'].forEach(function(proj) {{
                var projTickets = (cl.bugs_by_proj[proj] || {{}})['Blocker'] || [];
                projTickets.forEach(function(t) {{ blockerSeverityTickets.push(t); }});
            }});
        }}
        
        // Get Blocked status tickets (workflow blockers)
        if (cl.status_blocked) {{
            blockedStatusTickets = cl.status_blocked;
        }}
        
        var blockerRows = [
            {{ 
                key: 'BlockerSeverity', 
                label: 'Blocker', 
                sublabel: '(Severity)',
                bg: '#fde8e8', 
                bar: '#dc2626', 
                tx: '#991b1b',
                count: blockerSeverityTickets.length,
                tickets: blockerSeverityTickets
            }},
            {{ 
                key: 'BlockedStatus', 
                label: 'Blocked', 
                sublabel: '(Status)',
                bg: '#fef3c7', 
                bar: '#f59e0b', 
                tx: '#92400e',
                count: blockedStatusTickets.length,
                tickets: blockedStatusTickets
            }},
        ];
        
        var maxBlk = Math.max.apply(null, blockerRows.map(function(r){{ return r.count; }})) || 1;
        var rHBlk = 28, lWBlk = 65, cWBlk = 20, bGBlk = 6, bMWBlk = 80, pVBlk = 6;
        var sWBlk = lWBlk + bGBlk + bMWBlk + bGBlk + cWBlk;
        var sHBlk = blockerRows.length * (rHBlk + pVBlk) - pVBlk;
        
        var svgRBlk = blockerRows.map(function(r, i) {{
            var yBlk = i * (rHBlk + pVBlk);
            var fwBlk = r.count > 0 ? Math.max(Math.round((r.count / maxBlk) * bMWBlk), 5) : 0;
            var byBlk = yBlk + (rHBlk - 14) / 2;
            
            // Make row hoverable if it has ticket data
            var hasTicketsBlk = r.tickets.length > 0;
            var gClassBlk = hasTicketsBlk ? ' class="blocker-hover-row"' : '';
            var gStyleBlk = hasTicketsBlk ? ' style="cursor:pointer;"' : '';
            var gDataBlk = '';
            if (hasTicketsBlk) {{
                var safeTicketsBlk = JSON.stringify(r.tickets).replace(/"/g, '&quot;');
                gDataBlk = ' data-blocker-label="' + r.label + '" data-blocker-tickets="' + safeTicketsBlk + '"';
            }}
            
            var rowContent = '<rect x="0" y="' + yBlk + '" width="' + lWBlk + '" height="' + rHBlk + '" rx="4" fill="' + r.bg + '"/>'
                 + '<text x="' + (lWBlk/2) + '" y="' + (yBlk+rHBlk/2) + '" text-anchor="middle" font-size="9"'
                 +   ' font-weight="700" fill="' + r.tx + '" font-family="Inter,system-ui,Arial,sans-serif">' + r.label + '</text>'
                 + '<text x="' + (lWBlk/2) + '" y="' + (yBlk+rHBlk/2+10) + '" text-anchor="middle" font-size="7"'
                 +   ' fill="' + r.tx + '" opacity="0.7" font-family="Inter,system-ui,Arial,sans-serif">' + r.sublabel + '</text>'
                 + '<rect x="' + (lWBlk+bGBlk) + '" y="' + byBlk + '" width="' + bMWBlk + '" height="14" rx="3" fill="#f5f5f5"/>'
                 + (fwBlk > 0 ? '<rect x="' + (lWBlk+bGBlk) + '" y="' + byBlk + '" width="' + fwBlk + '" height="14" rx="3" fill="' + r.bar + '"/>' : '')
                 + '<text x="' + (lWBlk+bGBlk+bMWBlk+bGBlk) + '" y="' + (yBlk+rHBlk/2+4) + '" font-size="13" font-weight="700"'
                 +   ' fill="' + (r.count > 0 ? r.tx : '#ccc') + '" font-family="Inter,system-ui,Arial,sans-serif">' + r.count + '</text>';
            
            return '<g' + gClassBlk + gStyleBlk + gDataBlk + '>' + rowContent + '</g>';
        }}).join('');
        
        // Calculate SP percentage and context
        var blockedSP = (m.status_blocked_sp || 0) + (m.severity_blocker_sp || 0);
        var totalSP = m.total_sp || 1;
        var blockedPct = Math.round((blockedSP / totalSP) * 100);
        var spColor = blockedPct > 5 ? '#dc2626' : '#22c55e';  // Green if ≤5% (meeting KPI), Red if >5%
        
        var spContext = '<div style="margin-top:8px;padding-top:6px;border-top:1px solid #e5e7eb;'
                      +      'display:flex;flex-direction:column;align-items:center;gap:1px;">'
                      + '<div style="font-size:14px;font-weight:700;color:' + spColor + ';">'
                      +   blockedPct + '%</div>'
                      + '<div style="font-size:8px;color:#666;text-align:center;line-height:1.3;">'
                      +   blockedSP.toFixed(1) + ' SP blocked<br>of ' + totalSP.toFixed(1) + ' SP total'
                      + '</div>'
                      + '</div>';
        
        // KPI status indicator
        var blockersKpiColor = blockedPct <= 5 ? '#22c55e' : '#ef4444';
        
        blockersHtml =
            '<div data-chart-id="blockers">'
          + '<div style="padding-left:20px;border-left:1px solid #e2e6ea;margin-left:8px;">'
          + '<div style="border-top:2px solid ' + blockersKpiColor + ';padding-top:8px;"></div>'
          + '<div style="font-size:10px;font-weight:700;text-transform:uppercase;'
          +      'letter-spacing:0.07em;color:#999;margin-bottom:2px;">Blockers</div>'
          + '<div style="font-size:8px;color:#dc2626;font-weight:600;margin-bottom:6px;">KPI: ≤5% of Story Points</div>'
          + '<svg width="' + sWBlk + '" height="' + sHBlk + '" viewBox="0 0 ' + sWBlk + ' ' + sHBlk + '"'
          +      ' xmlns="http://www.w3.org/2000/svg">' + svgRBlk + '</svg>'
          + spContext
          + '</div>'
          + '</div>';
    }}

    // ── Compact bug-severity chart embedded in the exec card ──────────
    var bugSevHtml = '';
    if (m) {{
        var bp2 = m.bug_project;
        
        // Collect ticket data for all severity levels (including Blocker for complete picture)
        var sevTickets = {{}};
        if (cl && cl.bugs_by_proj) {{
            ['Blocker', 'Critical', 'Major', 'Minor', 'Unclassified'].forEach(function(sev) {{
                var allTickets = [];
                ['Phoenix', 'Core', 'Other'].forEach(function(proj) {{
                    var projTickets = (cl.bugs_by_proj[proj] || {{}})[sev] || [];
                    projTickets.forEach(function(t) {{ allTickets.push(t); }});
                }});
                sevTickets[sev] = allTickets;
            }});
        }}
        
        var SEV2 = [
            {{ key: 'Blocker',      label: 'Blocker',      bg: '#fde8e8', bar: '#cf222e', tx: '#9a1616' }},
            {{ key: 'Critical',     label: 'Critical',     bg: '#fef3cd', bar: '#d29922', tx: '#7d5800' }},
            {{ key: 'Major',        label: 'Major',        bg: '#fff0e6', bar: '#e07b2a', tx: '#7c3b00' }},
            {{ key: 'Minor',        label: 'Minor',        bg: '#dcfce7', bar: '#2da44e', tx: '#15602a' }},
            {{ key: 'Unclassified', label: 'Unclassified', bg: '#f1f3f5', bar: '#8b949e', tx: '#4a5568' }},
        ];
        var rows2 = SEV2.map(function(s) {{
            var open2 = ['Phoenix','Core','Other'].reduce(function(a,p){{ return a + bp2[p][s.key].open; }}, 0);
            var tickets2 = sevTickets[s.key] || [];
            return {{ key: s.key, label: s.label, bg: s.bg, bar: s.bar, tx: s.tx, open: open2, tickets: tickets2 }};
        }});
        
        var maxO2 = Math.max.apply(null, rows2.map(function(r){{ return r.open; }})) || 1;
        var rH2 = 22, lW2 = 80, cW2 = 20, bG2 = 6, bMW2 = 120, pV2 = 5;
        var sW2 = lW2 + bG2 + bMW2 + bG2 + cW2;
        var sH2 = rows2.length * (rH2 + pV2) - pV2;
        var svgR2 = rows2.map(function(r, i) {{
            var y2  = i * (rH2 + pV2);
            var fw2 = r.open > 0 ? Math.max(Math.round((r.open / maxO2) * bMW2), 5) : 0;
            var by2 = y2 + (rH2 - 14) / 2;
            
            // Make row hoverable if it has ticket data
            var hasTickets2 = r.tickets.length > 0;
            var gClass2 = hasTickets2 ? ' class="bug-sev-hover-row"' : '';
            var gStyle2 = hasTickets2 ? ' style="cursor:pointer;"' : '';
            var gData2 = '';
            if (hasTickets2) {{
                var safeTickets2 = JSON.stringify(r.tickets).replace(/"/g, '&quot;');
                gData2 = ' data-severity-label="' + r.label + '" data-severity-tickets="' + safeTickets2 + '"';
            }}
            
            var rowContent = '<rect x="0" y="' + y2 + '" width="' + lW2 + '" height="' + rH2 + '" rx="4" fill="' + r.bg + '"/>'
                 + '<text x="' + (lW2/2) + '" y="' + (y2+rH2/2+4) + '" text-anchor="middle" font-size="10"'
                 +   ' font-weight="700" fill="' + r.tx + '" font-family="Inter,system-ui,Arial,sans-serif">' + r.label + '</text>'
                 + '<rect x="' + (lW2+bG2) + '" y="' + by2 + '" width="' + bMW2 + '" height="14" rx="3" fill="#f0f0f0"/>'
                 + (fw2 > 0 ? '<rect x="' + (lW2+bG2) + '" y="' + by2 + '" width="' + fw2 + '" height="14" rx="3" fill="' + r.bar + '"/>' : '')
                 + '<text x="' + (lW2+bG2+bMW2+bG2) + '" y="' + (y2+rH2/2+4) + '" font-size="11" font-weight="700"'
                 +   ' fill="' + (r.open > 0 ? r.tx : '#bbb') + '" font-family="Inter,system-ui,Arial,sans-serif">' + r.open + '</text>';
            
            return '<g' + gClass2 + gStyle2 + gData2 + '>' + rowContent + '</g>';
        }}).join('');
        
        // KPI status indicator: 0 Blocker, <5 Critical
        var blockerCount = rows2.find(function(r) {{ return r.key === 'Blocker'; }}).open;
        var criticalCount = rows2.find(function(r) {{ return r.key === 'Critical'; }}).open;
        var bugSevKpiColor = (blockerCount === 0 && criticalCount < 5) ? '#22c55e' : '#ef4444';
        
        bugSevHtml =
            '<div data-chart-id="bugs-severity">'
          + '<div style="padding-left:20px;border-left:1px solid #e2e6ea;margin-left:8px;">'
          + '<div style="border-top:2px solid ' + bugSevKpiColor + ';padding-top:8px;"></div>'
          + '<div style="font-size:10px;font-weight:700;text-transform:uppercase;'
          +      'letter-spacing:0.07em;color:#999;margin-bottom:2px;">Open Bugs by Severity</div>'
          + '<div style="font-size:8px;color:#dc2626;font-weight:600;margin-bottom:6px;">KPI: 0 Blocker, <5 Critical</div>'
          + '<svg width="' + sW2 + '" height="' + sH2 + '" viewBox="0 0 ' + sW2 + ' ' + sH2 + '"'
          +      ' xmlns="http://www.w3.org/2000/svg">' + svgR2 + '</svg>'
          + '</div>'
          + '</div>';
    }}

    // ── Compact team-balance chart embedded in the exec card ──────────
    var teamBalHtml = '';
    if (cap && cap.engineers) {{
        var engs3   = cap.engineers || [];
        var total3  = engs3.length;
        var nCrit3  = (cap.critical        || []).length;
        var nRisk3  = (cap.at_risk         || []).length;
        var nUnder3 = (cap.under_allocated || []).length;
        var nOk3    = Math.max(total3 - nCrit3 - nRisk3 - nUnder3, 0);

        if (total3 > 0) {{
            // Compute healthy engineers (not in any other tier)
            var critSet3 = new Set((cap.critical || []).map(function(e) {{ return e.name; }}));
            var riskSet3 = new Set((cap.at_risk || []).map(function(e) {{ return e.name; }}));
            var underSet3 = new Set((cap.under_allocated || []).map(function(e) {{ return e.name; }}));
            var healthyEngs3 = engs3.filter(function(e) {{
                return !critSet3.has(e.name) && !riskSet3.has(e.name) && !underSet3.has(e.name);
            }});

            var segs3 = [
                {{ val: nCrit3,  color: '#cf222e', label: 'Critical',   light: '#fde8e8', engineers: cap.critical || [] }},
                {{ val: nRisk3,  color: '#d29922', label: 'At Risk',    light: '#fef3cd', engineers: cap.at_risk || [] }},
                {{ val: nOk3,    color: '#2da44e', label: 'Healthy',    light: '#dcfce7', engineers: healthyEngs3 }},
                {{ val: nUnder3, color: '#0ea5e9', label: 'Under',      light: '#e0f2fe', engineers: cap.under_allocated || [] }},
            ].filter(function(s) {{ return s.val > 0; }});

            // Donut geometry (compact)
            var cx3 = 52, cy3 = 54, r3 = 36, sw3 = 12;
            var circ3 = 2 * Math.PI * r3;
            var gap3  = 2.5;
            var arcs3 = '';

            // Grey background ring
            arcs3 += '<circle cx="' + cx3 + '" cy="' + cy3 + '" r="' + r3 + '"'
                   + ' fill="none" stroke="#eee" stroke-width="' + sw3 + '"/>';

            if (segs3.length > 0) {{
                var cumDeg3 = -90;
                segs3.forEach(function(s) {{
                    var frac3 = s.val / total3;
                    var dash3 = Math.max(frac3 * circ3 - gap3, 1);
                    
                    // Calculate segment midpoint angle for smart hover positioning
                    var segmentMidAngle = cumDeg3 + (frac3 * 360 / 2);
                    
                    // Make each segment hoverable
                    var safeEngs3 = JSON.stringify(s.engineers).replace(/"/g, '&quot;');
                    arcs3 += '<g class="team-bal-hover-segment" style="cursor:pointer;"'
                           + ' data-tier-label="' + s.label + '" data-tier-engineers="' + safeEngs3 + '"'
                           + ' data-angle="' + segmentMidAngle.toFixed(1) + '">'
                           + '<circle cx="' + cx3 + '" cy="' + cy3 + '" r="' + r3 + '"'
                           + ' fill="none" stroke="' + s.color + '" stroke-width="' + sw3 + '"'
                           + ' stroke-linecap="round"'
                           + ' stroke-dasharray="' + dash3.toFixed(1) + ' ' + (circ3 - dash3).toFixed(1) + '"'
                           + ' transform="rotate(' + cumDeg3.toFixed(1) + ' ' + cx3 + ' ' + cy3 + ')"/>'
                           + '</g>';
                    cumDeg3 += frac3 * 360;
                }});
            }}

            // Centre: total engineers
            var centerTxt3 =
                '<text x="' + cx3 + '" y="' + (cy3 + 5) + '" text-anchor="middle"'
              +   ' font-size="18" font-weight="700" fill="#111"'
              +   ' font-family="Inter,system-ui,Arial,sans-serif">' + total3 + '</text>'
              + '<text x="' + cx3 + '" y="' + (cy3 + 16) + '" text-anchor="middle"'
              +   ' font-size="8" fill="#999" font-family="Inter,system-ui,Arial,sans-serif">engineers</text>';

            var svgW3 = 104;
            var svgH3 = cy3 + r3 + sw3 / 2 + 6;
            var svg3  =
                '<svg width="' + svgW3 + '" height="' + svgH3 + '"'
              +     ' viewBox="0 0 ' + svgW3 + ' ' + svgH3 + '"'
              +     ' xmlns="http://www.w3.org/2000/svg">'
              +   arcs3 + centerTxt3
              + '</svg>';

            // Tier pill legend (compact 2x2 grid with hover)
            var ALL_SEGS3 = [
                {{ val: nCrit3,  color: '#cf222e', light: '#fde8e8', label: 'Critical',  range: '≥15 SP', engineers: cap.critical || [] }},
                {{ val: nRisk3,  color: '#d29922', light: '#fef3cd', label: 'At Risk',   range: '10-14 SP', engineers: cap.at_risk || [] }},
                {{ val: nOk3,    color: '#2da44e', light: '#dcfce7', label: 'Healthy',   range: '6-9 SP', engineers: healthyEngs3 }},
                {{ val: nUnder3, color: '#0ea5e9', light: '#e0f2fe', label: 'Under',     range: '≤5 SP', engineers: cap.under_allocated || [] }},
            ];
            var pills3 = ALL_SEGS3.map(function(s) {{
                var dimmed3 = s.val === 0;
                var hasEngs3 = s.val > 0;
                var safeEngs3 = hasEngs3 ? JSON.stringify(s.engineers).replace(/"/g, '&quot;') : '';
                var hoverClass3 = hasEngs3 ? ' team-bal-hover-pill' : '';
                var hoverData3 = hasEngs3 
                    ? ' data-tier-label="' + s.label + '" data-tier-engineers="' + safeEngs3 + '"'
                    : '';
                var hoverStyle3 = hasEngs3 ? 'cursor:pointer;' : '';
                
                return '<div class="team-bal-pill' + hoverClass3 + '"' + hoverData3
                     + ' style="display:flex;flex-direction:column;'
                     +             'background:' + (dimmed3 ? '#f8f8f8' : s.light) + ';'
                     +             'border-radius:4px;padding:3px 6px;flex:1;'
                     +             hoverStyle3 + '">'
                     + '<div style="display:flex;align-items:center;gap:4px;">'
                     +   '<span style="font-size:11px;font-weight:700;color:' + (dimmed3 ? '#ccc' : s.color) + ';">'
                     +     s.val + '</span>'
                     +   '<span style="font-size:8px;color:' + (dimmed3 ? '#ccc' : '#555') + ';font-weight:500;">'
                     +     s.label + '</span>'
                     + '</div>'
                     + '<span style="font-size:7px;color:' + (dimmed3 ? '#ddd' : '#888') + ';margin-top:1px;">'
                     +   s.range + '</span>'
                     + '</div>';
            }}).join('');

            var pillGrid3 =
                '<div style="display:grid;grid-template-columns:1fr 1fr;gap:3px;margin-top:6px;">'
              + pills3
              + '</div>';

            // KPI status indicator: 0 Critical, <3 At Risk
            var teamBalKpiColor = (nCrit3 === 0 && nRisk3 < 3) ? '#22c55e' : '#ef4444';

            teamBalHtml =
                '<div data-chart-id="team-balance">'
              + '<div style="padding-left:20px;border-left:1px solid #e2e6ea;margin-left:8px;">'
              + '<div style="border-top:2px solid ' + teamBalKpiColor + ';padding-top:8px;"></div>'
              + '<div style="font-size:10px;font-weight:700;text-transform:uppercase;'
              +      'letter-spacing:0.07em;color:#999;margin-bottom:2px;">Team Balance and Capacity</div>'
              + '<div style="font-size:8px;color:#dc2626;font-weight:600;margin-bottom:4px;">KPI: 0 Critical, <3 At Risk</div>'
              + '<div style="display:flex;justify-content:center;">' + svg3 + '</div>'
              + pillGrid3
              + '</div>'
              + '</div>';
        }}
    }}

    // ── Compact delivery donut chart embedded in the exec card ─────────
    var deliveryHtml = '';
    if (m && sp) {{
        var pct4      = m.delivery || 0;
        var elapsed4  = sp.pct_elapsed || 0;
        var target4   = 70;  // Target 70% at sprint end
        var expected4 = Math.max(target4 * (elapsed4 / 100), 10);
        var gap4      = Math.max(0, expected4 - pct4);
        var remaining4 = Math.max(0, 100 - pct4 - gap4);

        // Calculate actual SP values
        var totalSP4    = m.total_sp || 0;
        var doneSP4     = m.done_sp || 0;
        var expectedSP4 = totalSP4 * (expected4 / 100);
        var gapSP4      = Math.max(0, expectedSP4 - doneSP4);
        var remainingSP4 = totalSP4 - doneSP4 - gapSP4;

        // Determine status color
        var statusColor4 = '#2da44e';  // green (on pace)
        if (elapsed4 >= 20) {{  // Only assess pace after 20% elapsed
            if (pct4 < expected4 - 5) {{
                statusColor4 = '#cf222e';  // red (behind)
            }} else if (pct4 < expected4) {{
                statusColor4 = '#d29922';  // amber (slightly behind)
            }}
        }}

        var cx4 = 52, cy4 = 54, r4 = 36, sw4 = 12;
        var circ4 = 2 * Math.PI * r4;
        var gap4px = 2.5;
        var arcs4 = '';

        // Grey background ring
        arcs4 += '<circle cx="' + cx4 + '" cy="' + cy4 + '" r="' + r4 + '"'
               + ' fill="none" stroke="#eee" stroke-width="' + sw4 + '"/>';

        // Build segments: Done (green), Gap (RED), Remaining (BRIGHT YELLOW)
        var splitTickets = splitGapAndRemaining(m.not_done_tickets || [], gapSP4, m.carryover);
        
        var segs4 = [
            {{ val: pct4,       sp: doneSP4,     color: '#2da44e', label: 'Done',      tickets: m.done_tickets || [] }},
            {{ val: gap4,       sp: gapSP4,      color: '#cf222e', label: 'Gap',       tickets: splitTickets.gap }},
            {{ val: remaining4, sp: remainingSP4, color: '#fbbf24', label: 'Remaining', tickets: splitTickets.remaining }},
        ].filter(function(s) {{ return s.val > 0; }});

        if (segs4.length > 0) {{
            var cumDeg4 = -90;
            segs4.forEach(function(s) {{
                var frac4 = s.val / 100;
                var dash4 = Math.max(frac4 * circ4 - gap4px, 1);
                
                // Make segment hoverable and clickable with ticket data
                var safeTickets4 = JSON.stringify(s.tickets).replace(/"/g, '&quot;');
                var hoverData4 = 'data-delivery-label="' + s.label + '" '
                               + 'data-delivery-pct="' + s.val.toFixed(1) + '" '
                               + 'data-delivery-sp="' + s.sp.toFixed(1) + '" '
                               + 'data-delivery-tickets="' + safeTickets4 + '"';
                
                arcs4 += '<g class="delivery-hover-segment delivery-click-segment" style="cursor:pointer;" ' + hoverData4 + '>'
                       + '<circle cx="' + cx4 + '" cy="' + cy4 + '" r="' + r4 + '"'
                       + ' fill="none" stroke="' + s.color + '" stroke-width="' + sw4 + '"'
                       + ' stroke-linecap="round"'
                       + ' stroke-dasharray="' + dash4.toFixed(1) + ' ' + (circ4 - dash4).toFixed(1) + '"'
                       + ' transform="rotate(' + cumDeg4.toFixed(1) + ' ' + cx4 + ' ' + cy4 + ')"/>'
                       + '</g>';
                cumDeg4 += frac4 * 360;
            }});
        }}

        // Center: completion percentage with status color
        var centerTxt4 =
            '<text x="' + cx4 + '" y="' + (cy4 + 5) + '" text-anchor="middle"'
          +   ' font-size="18" font-weight="700" fill="' + statusColor4 + '"'
          +   ' font-family="Inter,system-ui,Arial,sans-serif">' + Math.round(pct4) + '%</text>'
          + '<text x="' + cx4 + '" y="' + (cy4 + 16) + '" text-anchor="middle"'
          +   ' font-size="8" fill="#999" font-family="Inter,system-ui,Arial,sans-serif">complete</text>';

        var svgW4 = 104;
        var svgH4 = cy4 + r4 + sw4 / 2 + 6;
        var svg4  =
            '<svg width="' + svgW4 + '" height="' + svgH4 + '"'
          +     ' viewBox="0 0 ' + svgW4 + ' ' + svgH4 + '"'
          +     ' xmlns="http://www.w3.org/2000/svg">'
          +   arcs4 + centerTxt4
          + '</svg>';

        // Legend pills showing what each segment represents
        var ALL_SEGS4 = [
            {{ val: pct4,       sp: doneSP4,      color: '#2da44e', light: '#dcfce7', label: 'Done',      tickets: m.done_tickets || [] }},
            {{ val: gap4,       sp: gapSP4,       color: '#cf222e', light: '#fde8e8', label: 'Gap',       tickets: m.not_done_tickets || [] }},
            {{ val: remaining4, sp: remainingSP4, color: '#fbbf24', light: '#fef3c7', label: 'Remaining', tickets: m.not_done_tickets || [] }},
        ];
        var pills4 = ALL_SEGS4.map(function(s) {{
            var dimmed4 = s.val === 0;
            var hasSP4 = s.val > 0;
            var safeTickets4 = hasSP4 ? JSON.stringify(s.tickets).replace(/"/g, '&quot;') : '';
            var hoverClass4 = hasSP4 ? ' delivery-hover-pill' : '';
            var clickClass4 = hasSP4 ? ' delivery-click-pill' : '';
            var hoverData4 = hasSP4 
                ? ' data-delivery-label="' + s.label + '" data-delivery-pct="' + s.val.toFixed(1) + '" data-delivery-sp="' + s.sp.toFixed(1) + '" data-delivery-tickets="' + safeTickets4 + '"'
                : '';
            var hoverStyle4 = hasSP4 ? 'cursor:pointer;' : '';
            
            return '<div class="delivery-pill' + hoverClass4 + clickClass4 + '"' + hoverData4
                 + ' style="display:flex;align-items:center;gap:4px;'
                 +             'background:' + (dimmed4 ? '#f8f8f8' : s.light) + ';'
                 +             'border-radius:4px;padding:2px 6px;flex:1;'
                 +             hoverStyle4 + '">'
                 + '<span style="display:inline-block;width:8px;height:8px;border-radius:2px;'
                 +        'background:' + (dimmed4 ? '#ccc' : s.color) + ';"></span>'
                 + '<span style="font-size:8px;color:' + (dimmed4 ? '#ccc' : '#555') + ';font-weight:500;">'
                 +   s.label + '</span>'
                 + '</div>';
        }}).join('');

        var pillGrid4 =
            '<div style="display:flex;gap:3px;margin-top:6px;">'
          + pills4
          + '</div>';

        // Pace status explanation
        var statusText4 = '';
        var statusColor4Text = '#999';
        if (elapsed4 < 20) {{
            statusText4 = 'Too early to assess pace';
            statusColor4Text = '#999';
        }} else if (gap4 === 0) {{
            statusText4 = 'On pace \u2014 meeting expected progress';
            statusColor4Text = '#2da44e';
        }} else if (gap4 > 0 && gap4 <= 5) {{
            statusText4 = 'Slightly behind \u2014 ' + gap4.toFixed(1) + '% behind expected';
            statusColor4Text = '#d29922';
        }} else {{
            statusText4 = 'Behind pace \u2014 ' + gap4.toFixed(1) + '% behind expected';
            statusColor4Text = '#cf222e';
        }}

        var statusLine4 =
            '<div style="font-size:9px;color:' + statusColor4Text + ';'
          +      'text-align:center;margin-top:6px;line-height:1.3;">'
          +   statusText4
          + '</div>';
        
        // Integrated progress statement combining status and numbers
        var clearStatement4 =
            '<div style="margin-top:8px;padding-top:6px;border-top:1px solid #e5e7eb;'
          +      'font-size:8px;color:#666;text-align:center;line-height:1.5;">'
          +   '<div style="font-weight:600;color:#111;margin-bottom:3px;">'
          +     doneSP4.toFixed(1) + ' / ' + totalSP4.toFixed(1) + ' SP completed'
          +   '</div>'
          +   '<div style="margin-bottom:2px;">'
          +     'Expected now: <strong>' + expected4.toFixed(0) + '%</strong> \u2014 '
          +     'Target: <strong>' + target4 + '%</strong> at sprint end'
          +   '</div>'
          +   '<div style="color:' + statusColor4Text + ';font-weight:600;">'
          +     (gap4 === 0 ? 'On pace' : statusText4)
          +   '</div>'
          + '</div>';

        // KPI status indicator
        var deliveryKpiColor = pct4 >= 70 ? '#22c55e' : '#ef4444';
        
        deliveryHtml =
            '<div data-chart-id="delivery">'
          + '<div style="padding-left:20px;border-left:1px solid #e2e6ea;margin-left:8px;">'
          + '<div style="border-top:2px solid ' + deliveryKpiColor + ';padding-top:8px;"></div>'
          + '<div style="font-size:10px;font-weight:700;text-transform:uppercase;'
          +      'letter-spacing:0.07em;color:#999;margin-bottom:2px;">Delivery Pace</div>'
          + '<div style="font-size:8px;color:#dc2626;font-weight:600;margin-bottom:6px;">KPI: ≥70% delivery</div>'
          + '<div style="display:flex;justify-content:center;">' + svg4 + '</div>'
          + pillGrid4
          + clearStatement4
          + '</div>'
          + '</div>';
    }}

    // ── Compact sprint carryover bar chart embedded in the exec card ────
    var carryoverHtml = '';
    if (m && m.carryover) {{
        var co = m.carryover;
        var bars5 = [
            {{ key: 'new',        label: 'New',        count: co.new.count,        sp: co.new.sp,        color: '#22c55e', light: '#dcfce7', tickets: co.new.tickets || [] }},
            {{ key: 'prev_1',     label: '+1',         count: co.prev_1.count,     sp: co.prev_1.sp,     color: '#fbbf24', light: '#fef3c7', tickets: co.prev_1.tickets || [] }},
            {{ key: 'prev_2',     label: '+2',         count: co.prev_2.count,     sp: co.prev_2.sp,     color: '#f97316', light: '#fed7aa', tickets: co.prev_2.tickets || [] }},
            {{ key: 'prev_3',     label: '+3',         count: co.prev_3.count,     sp: co.prev_3.sp,     color: '#991b1b', light: '#fecaca', tickets: co.prev_3.tickets || [] }},
            {{ key: 'prev_4plus', label: '+4 or more', count: co.prev_4plus.count, sp: co.prev_4plus.sp, color: '#ff0000', light: '#fee2e2', tickets: co.prev_4plus.tickets || [] }},
        ];
        
        var maxCount5 = Math.max.apply(null, bars5.map(function(b) {{ return b.count; }})) || 1;
        var barW5 = 22, barGap5 = 8, chartH5 = 65, labelH5 = 28, topPad5 = 15;
        var chartW5 = bars5.length * (barW5 + barGap5) - barGap5;
        var totalH5 = topPad5 + chartH5 + labelH5;
        
        var barsSvg5 = bars5.map(function(b, i) {{
            var x5 = i * (barW5 + barGap5);
            var barH5 = b.count > 0 ? Math.max((b.count / maxCount5) * chartH5, 3) : 0;
            var y5 = topPad5 + chartH5 - barH5;
            
            var safeTickets5 = JSON.stringify(b.tickets).replace(/"/g, '&quot;');
            var hoverData5 = 'data-carryover-label="' + b.label + '" '
                           + 'data-carryover-count="' + b.count + '" '
                           + 'data-carryover-sp="' + b.sp + '" '
                           + 'data-carryover-tickets="' + safeTickets5 + '"';
            
            // Always show count above bar when count > 0
            var countText5 = b.count > 0
                ? '<text x="' + (x5 + barW5/2) + '" y="' + (y5 - 3) + '" text-anchor="middle"'
                + ' font-size="10" font-weight="700" fill="' + b.color + '"'
                + ' font-family="Inter,system-ui,Arial,sans-serif">' + b.count + '</text>'
                : '';
            
            // Split label into multiple lines if needed for "+4 or more"
            var labelLines5 = b.label === '+4 or more' 
                ? ['<tspan x="' + (x5 + barW5/2) + '" dy="0">+4 or</tspan>',
                   '<tspan x="' + (x5 + barW5/2) + '" dy="9">more</tspan>']
                : ['<tspan x="' + (x5 + barW5/2) + '" dy="0">' + b.label + '</tspan>'];
            
            var labelText5 = '<text x="' + (x5 + barW5/2) + '" y="' + (topPad5 + chartH5 + 12) + '" text-anchor="middle"'
                           + ' font-size="7" fill="#666" font-family="Inter,system-ui,Arial,sans-serif">'
                           + labelLines5.join('') + '</text>';
            
            return '<g class="carryover-hover-bar carryover-click-bar" style="cursor:pointer;" ' + hoverData5 + '>'
                 + '<rect x="' + x5 + '" y="' + y5 + '" width="' + barW5 + '" height="' + barH5 + '"'
                 + ' rx="2" fill="' + b.color + '"/>'
                 + countText5
                 + labelText5
                 + '</g>';
        }}).join('');
        
        var svg5 = '<svg width="' + chartW5 + '" height="' + totalH5 + '"'
                 +     ' viewBox="0 0 ' + chartW5 + ' ' + totalH5 + '"'
                 +     ' xmlns="http://www.w3.org/2000/svg">' + barsSvg5 + '</svg>';
        
        // KPI status indicator: 0 tickets >2 sprints (prev_3 and prev_4plus should be 0)
        var carryoverKpiColor = (co.prev_3.count === 0 && co.prev_4plus.count === 0) ? '#22c55e' : '#ef4444';
        
        carryoverHtml =
            '<div data-chart-id="carryover">'
          + '<div style="padding-left:20px;border-left:1px solid #e2e6ea;margin-left:8px;">'
          + '<div style="border-top:2px solid ' + carryoverKpiColor + ';padding-top:8px;"></div>'
          + '<div style="font-size:10px;font-weight:700;text-transform:uppercase;'
          +      'letter-spacing:0.07em;color:#999;margin-bottom:2px;">Sprint Carryover</div>'
          + '<div style="font-size:8px;color:#dc2626;font-weight:600;margin-bottom:4px;">KPI: 0 tickets >2 sprints</div>'
          + svg5
          + '</div>'
          + '</div>';
    }}

    // ── Compact Bug Exposure heatmap charts (Phoenix, Core, Other) ──────
    var bugExpPhoenixHtml = '';
    var bugExpCoreHtml = '';
    var bugExpOtherHtml = '';
    
    if (m && cl) {{
        // Helper function to create one bug exposure chart
        function createBugExpChart(projName, projKey, bugData, bugLinks, originLinks, isFirst) {{
            var SEV = [
                {{ key: 'Blocker',      label: 'Blocker',      target: 0,    amberBuf: 1, kpiLabel: '0', tickets: (bugLinks.Blocker || []) }},
                {{ key: 'Critical',     label: 'Critical',     target: 2,    amberBuf: 2, kpiLabel: '≤2', tickets: (bugLinks.Critical || []) }},
                {{ key: 'Major',        label: 'Major',        target: 5,    amberBuf: 3, kpiLabel: '≤5', tickets: (bugLinks.Major || []) }},
                {{ key: 'Minor',        label: 'Minor',        target: 10,   amberBuf: 5, kpiLabel: '≤10', tickets: (bugLinks.Minor || []) }},
                {{ key: 'Unclassified', label: 'Unclassified', target: null, amberBuf: 0, kpiLabel: 'Triage', tickets: (bugLinks.Unclassified || []) }},
            ];
            
            // Determine overall KPI status for top indicator (match old bugCardColor logic)
            var blocker = bugData.Blocker.open;
            var critical = bugData.Critical.open;
            var major = bugData.Major.open;
            var kpiColor;
            if (blocker > 0) {{
                kpiColor = '#ef4444';  // Red
            }} else if (critical > 0 || major > 5) {{
                kpiColor = '#f59e0b';  // Amber
            }} else {{
                kpiColor = '#22c55e';  // Green
            }}
            
            // Build severity rows
            var sevRows = SEV.map(function(s) {{
                var count = bugData[s.key].open;
                var color;
                if (count === 0 || (s.target !== null && count <= s.target)) {{
                    color = '#22c55e';  // Green
                }} else if (s.target !== null && count <= s.target + s.amberBuf) {{
                    color = '#f59e0b';  // Amber
                }} else {{
                    color = '#ef4444';  // Red
                }}
                
                // Make row clickable if tickets available
                var hasTickets = s.tickets && s.tickets.length > 0;
                var ticketCount = s.tickets ? s.tickets.length : 0;
                var safeTickets = '';
                if (hasTickets) {{
                    try {{
                        safeTickets = JSON.stringify(s.tickets).replace(/"/g, '&quot;').replace(/'/g, '&#39;');
                    }} catch(e) {{
                        hasTickets = false;
                    }}
                }}
                var clickClass = hasTickets ? 'bug-exp-click-row bug-exp-hover-row' : '';
                var clickData = hasTickets 
                    ? ' data-severity="' + s.label + '" data-proj="' + projName + '" data-tickets="' + safeTickets + '"'
                    : '';
                var hoverStyle = hasTickets ? 'cursor:pointer;position:relative;z-index:100;' : '';
                
                return '<div class="' + clickClass + '"' + clickData
                     + ' style="display:flex;align-items:center;justify-content:space-between;'
                     +      'padding:2px 6px;border-left:3px solid ' + color + ';'
                     +      'background:#fafafa;margin-bottom:1px;' + hoverStyle + '">'
                     + '<div style="display:flex;align-items:center;gap:6px;flex:1;">'
                     + '<span style="font-size:9px;font-weight:600;color:#555;width:60px;">' + s.label + '</span>'
                     + '<span style="font-size:7px;color:#999;font-weight:600;">' + s.kpiLabel + '</span>'
                     + '</div>'
                     + '<span style="font-size:11px;font-weight:700;color:' + color + ';">' + count + '</span>'
                     + '</div>';
            }}).join('');
            
            // Build origin pills - full words with count on next line
            var origin = bugData.origin;
            var oPills = [
                {{ label: 'Internal', key: 'Internal', count: origin.Internal.open }},
                {{ label: 'Customer', key: 'Customer', count: origin.Customer.open }},
                {{ label: 'Unknown',  key: 'Empty',    count: origin.Empty.open }},
            ].map(function(o) {{
                var links = originLinks[o.key] || [];
                var hasLinks = links.length > 0;
                var safeLinks = '';
                if (hasLinks) {{
                    try {{
                        safeLinks = JSON.stringify(links).replace(/"/g, '&quot;').replace(/'/g, '&#39;');
                    }} catch(e) {{
                        hasLinks = false;
                    }}
                }}
                var clickClass = hasLinks ? 'bug-origin-click-pill bug-origin-hover-pill' : '';
                var clickData = hasLinks
                    ? ' data-origin-label="' + o.label + '" data-origin-proj="' + projName + '" data-origin-tickets="' + safeLinks + '"'
                    : '';
                var hoverStyle = hasLinks ? 'cursor:pointer;position:relative;z-index:100;' : '';
                var dimmed = o.count === 0;
                
                return '<div class="' + clickClass + '"' + clickData
                     + ' style="display:inline-flex;flex-direction:column;align-items:center;gap:1px;'
                     +      'background:' + (dimmed ? '#f8f8f8' : '#e0f2fe') + ';'
                     +      'border-radius:3px;padding:3px 6px;font-size:8px;white-space:nowrap;' + hoverStyle + '">'
                     + '<span style="font-weight:600;color:' + (dimmed ? '#ccc' : '#0369a1') + ';">' + o.label + '</span>'
                     + '<span style="font-weight:700;color:' + (dimmed ? '#ccc' : '#0c4a6e') + ';font-size:10px;">' + o.count + '</span>'
                     + '</div>';
            }}).join('');
            
            // First chart has no left border/padding
            var leftStyle = isFirst ? '' : 'padding-left:20px;border-left:1px solid #e2e6ea;margin-left:8px;';
            
            return '<div style="' + leftStyle + 'width:170px;min-width:170px;">'
                 + '<div style="border-top:2px solid ' + kpiColor + ';padding-top:8px;"></div>'
                 + '<div style="font-size:10px;font-weight:700;text-transform:uppercase;'
                 +      'letter-spacing:0.07em;color:#999;margin-bottom:2px;">Bug Exposure</div>'
                 + '<div style="font-size:10px;font-weight:700;color:#0052cc;margin-bottom:6px;">' + projName + '</div>'
                 + sevRows
                 + '<div style="margin-top:6px;padding-top:4px;border-top:1px solid #e5e7eb;">'
                 + '<div style="font-size:7px;font-weight:600;color:#666;margin-bottom:2px;">Bug Origin</div>'
                 + '<div style="display:flex;gap:3px;flex-wrap:wrap;">' + oPills + '</div>'
                 + '</div>'
                 + '</div>';
        }}
        
        // Create all three charts
        var bpPhoenix = m.bug_project.Phoenix;
        var bpCore = m.bug_project.Core;
        var bpOther = m.bug_project.Other;
        
        var bugLinksPhoenix = (cl.bugs_by_proj || {{}})['Phoenix'] || {{}};
        var bugLinksCore = (cl.bugs_by_proj || {{}})['Core'] || {{}};
        var bugLinksOther = (cl.bugs_by_proj || {{}})['Other'] || {{}};
        
        var originLinksPhoenix = (cl.origin_by_proj || {{}})['Phoenix'] || {{}};
        var originLinksCore = (cl.origin_by_proj || {{}})['Core'] || {{}};
        var originLinksOther = (cl.origin_by_proj || {{}})['Other'] || {{}};
        
        bugExpPhoenixHtml = '<div data-chart-id="bug-exposure-critical">' + createBugExpChart('Phoenix', 'Phoenix', bpPhoenix, bugLinksPhoenix, originLinksPhoenix, true) + '</div>';
        bugExpCoreHtml = '<div data-chart-id="bug-exposure-high">' + createBugExpChart('Core', 'Core', bpCore, bugLinksCore, originLinksCore, false) + '</div>';
        bugExpOtherHtml = '<div data-chart-id="bug-exposure-medium">' + createBugExpChart('Other', 'Other', bpOther, bugLinksOther, originLinksOther, false) + '</div>';
    }}

    // ── Compact lead time chart (Bug + Story + Task) ──────────────────────
    var leadTimeHtml = '';
    if (m) {{
        var leadData = [
            {{
                key: 'bug',
                label: 'Bug',
                avgDays: m.lead_bug || 0,
                count: m.lead_bug_n || 0,
                slowest: (m.lead_bug_slowest && Array.isArray(m.lead_bug_slowest)) ? m.lead_bug_slowest : [],
                color: '#f59e0b',
                bg: '#fef3c7',
                tx: '#92400e'
            }},
            {{
                key: 'story',
                label: 'Story',
                avgDays: m.lead_story || 0,
                count: m.lead_story_n || 0,
                slowest: (m.lead_story_slowest && Array.isArray(m.lead_story_slowest)) ? m.lead_story_slowest : [],
                color: '#0ea5e9',
                bg: '#e0f2fe',
                tx: '#075985'
            }},
            {{
                key: 'task',
                label: 'Task',
                avgDays: m.lead_task || 0,
                count: m.lead_task_n || 0,
                slowest: (m.lead_task_slowest && Array.isArray(m.lead_task_slowest)) ? m.lead_task_slowest : [],
                color: '#14b8a6',
                bg: '#ccfbf1',
                tx: '#115e59'
            }}
        ];
        
        var maxLead = Math.max.apply(null, leadData.map(function(d) {{ return d.avgDays; }})) || 1;
        var rHLead = 28, lWLead = 50, cWLead = 38, bGLead = 6, bMWLead = 70, pVLead = 6;
        var sWLead = lWLead + bGLead + bMWLead + bGLead + cWLead;
        var sHLead = leadData.length * (rHLead + pVLead) - pVLead;
        
        var svgRLead = leadData.map(function(d, i) {{
            var yLead = i * (rHLead + pVLead);
            var fwLead = d.avgDays > 0 ? Math.max(Math.round((d.avgDays / maxLead) * bMWLead), 5) : 0;
            var byLead = yLead + (rHLead - 14) / 2;
            
            // Make row hoverable and clickable
            var gClassLead = ' class="lead-time-hover-row lead-time-click-row"';
            var gStyleLead = ' style="cursor:pointer;"';
            var safeData = JSON.stringify(d).replace(/"/g, '&quot;');
            var gDataLead = ' data-lead-info="' + safeData + '"';
            
            var rowContent = '<rect x="0" y="' + yLead + '" width="' + lWLead + '" height="' + rHLead + '" rx="4" fill="' + d.bg + '"/>'
                 + '<text x="' + (lWLead/2) + '" y="' + (yLead+rHLead/2+4) + '" text-anchor="middle" font-size="10"'
                 +   ' font-weight="700" fill="' + d.tx + '" font-family="Inter,system-ui,Arial,sans-serif">' + d.label + '</text>'
                 + '<rect x="' + (lWLead+bGLead) + '" y="' + byLead + '" width="' + bMWLead + '" height="14" rx="3" fill="#f5f5f5"/>'
                 + (fwLead > 0 ? '<rect x="' + (lWLead+bGLead) + '" y="' + byLead + '" width="' + fwLead + '" height="14" rx="3" fill="' + d.color + '"/>' : '')
                 + '<text x="' + (lWLead+bGLead+bMWLead+bGLead+cWLead/2) + '" y="' + (yLead+rHLead/2+4) + '" text-anchor="middle" font-size="11" font-weight="700"'
                 +   ' fill="' + (d.avgDays > 0 ? d.tx : '#ccc') + '" font-family="Inter,system-ui,Arial,sans-serif">' + d.avgDays.toFixed(1) + 'd</text>';
            
            return '<g' + gClassLead + gStyleLead + gDataLead + '>' + rowContent + '</g>';
        }}).join('');
        
        // KPI status indicator: <5d Bug, <8d Story, <8d Task
        var bugAvg = leadData[0].avgDays;
        var storyAvg = leadData[1].avgDays;
        var taskAvg = leadData[2].avgDays;
        var leadTimeKpiColor = (bugAvg < 5 && storyAvg < 8 && taskAvg < 8) ? '#22c55e' : '#ef4444';
        
        leadTimeHtml =
            '<div data-chart-id="lead-time">'
          + '<div style="padding-left:20px;border-left:1px solid #e2e6ea;margin-left:12px;">'
          + '<div style="border-top:2px solid ' + leadTimeKpiColor + ';padding-top:8px;"></div>'
          + '<div style="font-size:10px;font-weight:700;text-transform:uppercase;'
          +      'letter-spacing:0.07em;color:#999;margin-bottom:2px;">Lead Time</div>'
          + '<div style="font-size:8px;color:#dc2626;font-weight:600;margin-bottom:2px;">KPI: <5d Bug, <8d Story, <8d Task</div>'
          + '<div style="font-size:7px;color:#666;margin-bottom:6px;font-style:italic;">(Time from creation to Done)</div>'
          + '<svg width="' + sWLead + '" height="' + sHLead + '" viewBox="0 0 ' + sWLead + ' ' + sHLead + '"'
          +      ' xmlns="http://www.w3.org/2000/svg">' + svgRLead + '</svg>'
          + '<div style="font-size:7px;color:#999;margin-top:6px;text-align:center;font-style:italic;">'
          +   'Average days for in-progress items this sprint'
          + '</div>'
          + '</div>'
          + '</div>';
    }}

    // Bottom row: sprint timeline + delivery pace + blockers + bug severity + team balance + carryover
    var bottomHtml =
        '<div style="display:flex;align-items:flex-start;gap:0;'
      +      'margin-top:12px;padding-top:10px;border-top:1px solid #f0f0f0;">'
      + progressHtml
      + deliveryHtml
      + blockersHtml
      + bugSevHtml
      + teamBalHtml
      + carryoverHtml
      + '</div>'
      // Second row: Bug Exposure (Phoenix, Core, Other) + Lead Time
      + '<div style="display:flex;align-items:flex-start;gap:0;'
      +      'margin-top:8px;padding-top:8px;border-top:1px solid #f0f0f0;">'
      + bugExpPhoenixHtml
      + bugExpCoreHtml
      + bugExpOtherHtml
      + leadTimeHtml
      + '</div>';

    // ── Build retrospective content (if available) ────────────────────
    var retroHtml = '';
    if (retro && (retro.went_well || retro.to_improve)) {{
        var wentWellItems = retro.went_well ? retro.went_well.slice(0, 4).map(function(item) {{
            return '<li style="margin-bottom:3px;line-height:1.2;color:#166534;font-size:10px;">' + item + '</li>';
        }}).join('') : '';
        
        var toImproveItems = retro.to_improve ? retro.to_improve.slice(0, 4).map(function(item) {{
            return '<li style="margin-bottom:3px;line-height:1.2;color:#9a3412;font-size:10px;">' + item + '</li>';
        }}).join('') : '';
        
        var linkHtml = retro.page_url
            ? '<div style="grid-column:1/-1;margin-top:8px;text-align:center;">'
              + '<a href="' + retro.page_url + '" target="_blank" '
              + 'style="font-size:9px;color:#0969da;text-decoration:none;font-weight:600;border-bottom:1px solid transparent;"'
              + ' onmouseover="this.style.borderBottomColor=\\'#0969da\\';" '
              + ' onmouseout="this.style.borderBottomColor=\\'transparent\\';">View Full Retrospective →</a>'
              + '</div>'
            : '';
        
        var retroDateDisplay = retro.retro_date ? ' (' + retro.retro_date + ')' : '';
        
        retroHtml = 
            '<div style="padding-left:8px;border-left:1px solid #e5e7eb;margin-left:6px;flex-shrink:0;width:480px;">'
          + '<div style="font-size:9px;font-weight:700;text-transform:uppercase;'
          + 'letter-spacing:0.07em;color:#8b5cf6;margin-bottom:8px;">Last Sprint Retrospective'
          + '<span style="font-weight:400;color:#666;text-transform:none;">' + retroDateDisplay + '</span></div>'
          + '<div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;">'
          // Left column
          + '<div style="display:flex;flex-direction:column;">'
          +   '<div style="font-size:8px;font-weight:700;text-transform:uppercase;'
          +        'letter-spacing:0.07em;color:#16a34a;margin-bottom:4px;min-height:10px;">✅ Went Well</div>'
          +   '<ul style="margin:0;padding-left:14px;">' + wentWellItems + '</ul>'
          + '</div>'
          // Right column
          + '<div style="display:flex;flex-direction:column;">'
          +   '<div style="font-size:8px;font-weight:700;text-transform:uppercase;'
          +        'letter-spacing:0.07em;color:#ea580c;margin-bottom:4px;min-height:10px;">⚠️ To Improve</div>'
          +   '<ul style="margin:0;padding-left:14px;">' + toImproveItems + '</ul>'
          + '</div>'
          + '</div>'
          + linkHtml
          + '</div>';
    }}

    return '<div class="exec-card">'
        + '<div class="exec-body">'
        +   '<div style="display:flex;align-items:flex-start;gap:0;">'
        +     '<div style="flex:1;min-width:0;max-width:700px;">'  // Limit main content width
        +       '<div class="exec-meta">'
        +         '<span class="exec-sprint">' + sprintName + '</span>'
        +         filterNote
        +         '<span class="exec-dates">' + sp.start_date + ' \u2013 ' + sp.end_date + '</span>'
        +       '</div>'
        +       '<div class="exec-insights-grid" style="display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px; margin-top: 12px; align-items: start;">' + highlightCards + '</div>'
        +       '<div style="margin-top: 16px; padding: 10px 12px; border-top: 1px solid #e5e7eb; background: ' + headlineBg + '; border-radius: 4px; display: flex; align-items: center; gap: 8px;">'
        +         '<span style="font-size: 18px; flex-shrink: 0;">' + headlineIcon + '</span>'
        +         '<div style="font-size: 13px; font-weight: 500; color: ' + headlineColor + '; line-height: 1.4;">' + es.headline + '</div>'
        +       '</div>'
        +     '</div>'
        +     retroHtml
        +   '</div>'
        +   bottomHtml
        + '</div>'
        + '</div>';
}}

// ── Delivery card ──────────────────────────────────────────────────────
function deliveryCard(m){{
    var pct      = m.delivery;
    var elapsed  = sp.pct_elapsed;
    var paceTarget = Math.max(70 * (elapsed / 100), 10);
    var color    = ragPace(pct, 70, elapsed);

    var paceLabel;
    if (elapsed < 20) {{
        paceLabel = 'Too early to assess pace \u2014 target: 70% at sprint end';
    }} else {{
        paceLabel = 'Expected now: ' + Math.round(paceTarget) + '% \u2014 target: 70% at sprint end';
    }}

    var leadRows = (m.lead_breakdown || []).map(function(lead){{
        var lc   = ragPace(lead.pct, 70, elapsed);
        var barW = Math.min(lead.pct, 100);
        var safeTickets = JSON.stringify(lead.tickets || []).replace(/"/g, '&quot;');
        var hasTickets = (lead.tickets || []).length > 0;
        
        return '<div style="margin-bottom:10px;">'
            + '<div style="display:flex;justify-content:space-between;'
            +      'align-items:baseline;margin-bottom:3px;">'
            +   '<span class="rnd-lead-hover' + (hasTickets ? '' : '') + '" '
            +      (hasTickets ? 'data-lead-name="' + lead.name + '" data-lead-sp="' + lead.total_sp + '" data-lead-tickets="' + safeTickets + '" ' : '')
            +      'style="font-size:11px;font-weight:600;color:' + (hasTickets ? '#58a6ff' : '#333') + ';'
            +      'overflow:hidden;text-overflow:ellipsis;white-space:nowrap;'
            +      'max-width:120px;' + (hasTickets ? 'cursor:pointer;text-decoration:underline;' : '') + '" '
            +      'title="' + lead.name + (hasTickets ? ' — Click to see tickets' : '') + '">'
            +      lead.name + '</span>'
            +   '<span style="font-size:11px;font-weight:700;color:' + lc + ';'
            +        'white-space:nowrap;margin-left:6px;">'
            +       lead.done_sp + ' / ' + lead.total_sp + ' SP'
            +       ' <span style="font-size:10px;color:' + lc + ';">(' + lead.pct + '%)</span>'
            +   '</span>'
            + '</div>'
            + '<div class="bar" style="margin-top:0;">'
            +   '<div class="fill" style="width:' + barW + '%;background:' + lc + ';"></div>'
            + '</div>'
            + '</div>';
    }}).join('');

    var leadsHtml = leadRows.length
        ? _collapsible(
            (m.lead_breakdown.length) + ' team lead' + (m.lead_breakdown.length !== 1 ? 's' : ''),
            leadRows, null)
        : '';

    var inner = '<div class="title">Delivery</div>'
        + '<div class="value" style="color:' + color + ';">' + pct + '%</div>'
        + '<div class="value-sub">' + m.done_sp + ' / ' + m.total_sp + ' SP completed</div>'
        + '<div style="font-size:10px;color:#aaa;margin-bottom:0;font-style:italic;">' + paceLabel + '</div>'
        + '<div class="bar" style="margin-top:18px;">'
        +   '<div class="fill" style="width:' + Math.min(pct,100) + '%;background:' + color + ';"></div>'
        +   '<div class="kpi-marker" style="left:70%;"><span class="kpi-label">KPI: 70%</span><span class="kpi-tri">\u25bc</span></div>'
        + '</div>'
        + leadsHtml;
    return withBorder('card', color, inner);
}}

// ── Blocked card ───────────────────────────────────────────────────────
function blockedSubRow(label, badgeCls, badgeLabel, spVal, total_sp, n, links, color){{
    var hasItems  = n > 0;
    var spLabel   = hasItems
        ? (spVal > 0 ? spVal + ' SP' : n + ' ticket' + (n !== 1 ? 's' : ''))
        : '\u2014';
    var spCol     = hasItems ? color : '#bbb';
    var fillWidth = total_sp > 0 && spVal > 0
        ? Math.min((spVal / total_sp) * 100, 100)
        : 0;

    return '<div class="bug-row">'
        + '<div class="bug-row-left">'
        +   '<span class="bug-severity" style="font-size:10px;">' + label + '</span>'
        +   '<span class="blocked-type-badge ' + badgeCls + '">' + badgeLabel + '</span>'
        + '</div>'
        + '<div class="bug-row-right">'
        +   '<div class="bug-count" style="color:' + spCol + ';font-weight:700;">' + spLabel + '</div>'
        +   '<div class="bar" style="margin-top:0;">'
        +     '<div class="fill" style="width:' + fillWidth + '%;background:' + color + ';"></div>'
        +   '</div>'
        +   '<div class="bug-tkt-area">' + collapsibleList(links || [], 'ticket', false) + '</div>'
        + '</div>'
        + '</div>';
}}

function blockedCard(m, cl){{
    var pct   = m.blocked;
    var color = ragLow(pct, 5);
    var sbSp  = m.status_blocked_sp   || 0;
    var svSp  = m.severity_blocker_sp || 0;
    var sbN   = (cl.status_blocked   || []).length;
    var svN   = (cl.severity_blocker || []).length;
    var spStr = m.blocked_sp > 0
        ? m.blocked_sp + ' SP blocked of ' + m.total_sp + ' SP total'
        : 'No SP blocked';

    var inner =
        '<div class="title">Blocked</div>'
      + '<div class="value" style="color:' + color + ';">' + pct + '%</div>'
      + '<div class="value-sub" style="color:' + (m.blocked_sp > 0 ? color : '#aaa') + ';">' + spStr + '</div>'
      + '<div class="bar" style="margin-top:36px;margin-bottom:10px;">'
      +   '<div class="fill" style="width:' + Math.min(pct,100) + '%;background:' + color + ';"></div>'
      +   '<div class="kpi-marker" style="left:5%;"><span class="kpi-label">KPI: \u22645%</span><span class="kpi-tri">\u25bc</span></div>'
      + '</div>'
      + '<hr class="blocked-subrow-divider">'
      + blockedSubRow(
            'Status Blocked', 'blocked-type-status', 'Workflow',
            sbSp, m.total_sp, sbN, cl.status_blocked,
            sbN > 0 ? C_RED : C_GREEN
        )
      + blockedSubRow(
            'Sev. Blocker', 'blocked-type-severity', 'Quality',
            svSp, m.total_sp, svN, cl.severity_blocker,
            svN > 0 ? C_RED : C_GREEN
        );

    return withBorder('card-blocked', color, inner);
}}

// ── Lead time card ─────────────────────────────────────────────────────
function kpiLeadTime(type, val, n, slowest, target){{
    var isBug    = type === 'bug';
    var badgeCls = isBug ? 'lt-type-badge lt-type-badge-bug' : 'lt-type-badge lt-type-badge-story';
    var icon     = isBug ? '&#128027;' : '&#128218;';
    var label    = isBug ? 'Bugs' : 'Stories &amp; Tasks';
    var color    = val === 0 ? C_NEUTRAL : ragLow(val, target);
    var slowestLabel = isBug ? 'slowest bug' : 'slowest item';

    var scale     = Math.max(val, target) * 1.15 || 1;
    var fillWidth = Math.min((val / scale) * 100, 100);
    var barPos    = Math.min((target / scale) * 100, 100);

    var sampleHtml = n > 0
        ? '<div class="sub" style="margin-top:8px;">Based on <strong>' + n
          + '</strong> resolved item' + (n !== 1 ? 's' : '') + ' this sprint</div>'
        : '<div class="sub" style="margin-top:8px;color:#bbb;">No resolved items yet</div>';

    var inner = '<div class="title">Lead Time</div>'
        + '<div class="' + badgeCls + '"><span class="lt-type-icon">' + icon + '</span>' + label + '</div>'
        + '<div class="value" style="color:' + color + ';">' + (val > 0 ? val + 'd' : '&#8212;') + '</div>'
        + '<div class="bar" style="margin-top:26px;">'
        +   '<div class="fill" style="width:' + fillWidth + '%;background:' + color + ';"></div>'
        +   '<div class="kpi-marker" style="left:' + barPos + '%;"><span class="kpi-label">KPI: ' + target + 'd</span><span class="kpi-tri">\u25bc</span></div>'
        + '</div>'
        + sampleHtml
        + collapsibleList(slowest || [], slowestLabel, true);

    return withBorder('card-leadtime', color, inner);
}}

// ── Bug row ────────────────────────────────────────────────────────────
function bugBar(label, open, total, target, maxScale, amberBuffer, links){{
    var fillPct = (maxScale > 0 && total > 0)
        ? Math.min((open / maxScale) * 100, 100)
        : (total === 0 ? 100 : 0);

    var color;
    if (total === 0 || open === 0 || (target !== null && open <= target)) {{
        color = C_GREEN;
    }} else if (target !== null && open <= target + amberBuffer) {{
        color = C_AMBER;
    }} else {{
        color = C_RED;
    }}

    var badge = target !== null
        ? '<span class="bug-target-badge">' + (target === 0 ? 'KPI: 0' : 'KPI: \u2264' + target) + '</span>'
        : '<span class="bug-target-triage" style="color:' + C_RED + ';font-weight:600;font-style:italic;">Needs triage</span>';

    var countHtml = '<span style="font-weight:700;color:' + color + ';">' + open + '</span>';
    var tktHtml   = '<div class="bug-tkt-area">' + bugTicketList(links) + '</div>';

    return '<div class="bug-row">'
        + '<div class="bug-row-left">'
        +   '<span class="bug-severity">' + label + '</span>'
        +   badge
        + '</div>'
        + '<div class="bug-row-right">'
        +   '<div class="bug-count">' + countHtml + '</div>'
        +   '<div class="bar" style="margin-top:0;">'
        +     '<div class="fill" style="width:' + fillPct + '%;background:' + color + ';"></div>'
        +   '</div>'
        +   tktHtml
        + '</div>'
        + '</div>';
}}

// ── Origin pills ───────────────────────────────────────────────────────
function originRow(origin, originLinks){{
    var o  = origin      || {{ Internal:{{open:0,total:0}}, Customer:{{open:0,total:0}}, Empty:{{open:0,total:0}} }};
    var ol = originLinks || {{ Internal:[], Customer:[], Empty:[] }};
    function pill(label, val, emptyCls, linkKey){{
        var links    = ol[linkKey] || [];
        var hasLinks = links.length > 0;
        var dataAttr = '';
        if (hasLinks) {{
            var safe = JSON.stringify(links).replace(/"/g, '&quot;');
            dataAttr = ' data-origin-label="' + label + '" data-origin-tickets="' + safe + '"';
        }}
        var hoverCls = hasLinks ? ' has-tickets origin-hover-pill' : '';
        return '<div class="origin-pill' + emptyCls + hoverCls + '"' + dataAttr + '>'
            + '<span class="origin-pill-label">' + label + '</span>'
            + '<span class="origin-pill-count">' + val + '</span>'
            + '</div>';
    }}
    return '<div class="origin-row">'
        + pill('Internal', o.Internal.open, '',                'Internal')
        + pill('Customer', o.Customer.open, '',                'Customer')
        + pill('Unknown',  o.Empty.open,    ' origin-pill-empty', 'Empty')
        + '</div>';
}}

// ── Bug card ───────────────────────────────────────────────────────────
function bugCard(title, bugData, projKey, cl){{
    var bugLinks    = (cl.bugs_by_proj   || {{}})[projKey] || {{}};
    var originLinks = (cl.origin_by_proj || {{}})[projKey] || {{}};
    var color       = bugCardColor(bugData);
    var inner       = '<div class="title">Bug Exposure</div>'
        + '<div class="project-title">' + title + '</div>'
        + bugBar('Blocker',      bugData.Blocker.open,      bugData.Blocker.total,       0,    5,  1, bugLinks.Blocker  || [])
        + bugBar('Critical',     bugData.Critical.open,     bugData.Critical.total,      2,   10,  2, bugLinks.Critical || [])
        + bugBar('Major',        bugData.Major.open,        bugData.Major.total,         5,   20,  3, null)
        + bugBar('Minor',        bugData.Minor.open,        bugData.Minor.total,        10,   30,  5, null)
        + bugBar('Unclassified', bugData.Unclassified.open, bugData.Unclassified.total, null, 20,  0, null)
        + '<div style="font-size:9px;font-weight:600;text-transform:uppercase;letter-spacing:0.05em;color:#555;margin-top:10px;margin-bottom:-2px;">Bug Origin</div>'
        + originRow(bugData.origin, originLinks);
    return withBorder('card', color, inner);
}}

// ── Bug severity summary chart ─────────────────────────────────────────
// (kept for backwards-compat; no longer called from renderAll)
function bugSummaryChart(m) {{
    var bp = m.bug_project;

    var SEV = [
        {{ key: 'Blocker',      label: 'Blocker',      bg: '#fde8e8', bar: '#cf222e', text: '#9a1616' }},
        {{ key: 'Critical',     label: 'Critical',     bg: '#fef3cd', bar: '#d29922', text: '#7d5800' }},
        {{ key: 'Major',        label: 'Major',        bg: '#fff0e6', bar: '#e07b2a', text: '#7c3b00' }},
        {{ key: 'Minor',        label: 'Minor',        bg: '#dcfce7', bar: '#2da44e', text: '#15602a' }},
        {{ key: 'Unclassified', label: 'Unclassified', bg: '#f1f3f5', bar: '#8b949e', text: '#4a5568' }},
    ];

    var rows = SEV.map(function(s) {{
        var open = ['Phoenix','Core','Other'].reduce(function(a,p){{ return a + bp[p][s.key].open; }}, 0);
        return Object.assign({{}}, s, {{ open: open }});
    }});

    var maxOpen = Math.max.apply(null, rows.map(function(r){{ return r.open; }})) || 1;

    var rowH    = 26;
    var labelW  = 82;
    var countW  = 24;
    var barGap  = 8;
    var barMaxW = 220;
    var padV    = 6;
    var svgW    = labelW + barGap + barMaxW + barGap + countW;
    var svgH    = rows.length * (rowH + padV) - padV;

    var svgRows = rows.map(function(r, i) {{
        var y      = i * (rowH + padV);
        var fillW  = r.open > 0 ? Math.max(Math.round((r.open / maxOpen) * barMaxW), 6) : 0;
        var barY   = y + (rowH - 16) / 2;

        return ''
            + '<rect x="0" y="' + y + '" width="' + labelW + '" height="' + rowH + '"'
            +   ' rx="5" fill="' + r.bg + '"/>'
            + '<text x="' + (labelW / 2) + '" y="' + (y + rowH / 2 + 4) + '"'
            +   ' text-anchor="middle" font-size="11" font-weight="700"'
            +   ' fill="' + r.text + '" font-family="Inter,system-ui,Arial,sans-serif">'
            +   r.label + '</text>'
            + '<rect x="' + (labelW + barGap) + '" y="' + barY + '" width="' + barMaxW + '" height="16"'
            +   ' rx="4" fill="#f0f0f0"/>'
            + (fillW > 0
                ? '<rect x="' + (labelW + barGap) + '" y="' + barY + '" width="' + fillW + '" height="16"'
                +   ' rx="4" fill="' + r.bar + '"/>'
                : '')
            + '<text x="' + (labelW + barGap + barMaxW + barGap) + '" y="' + (y + rowH / 2 + 4) + '"'
            +   ' font-size="12" font-weight="700" fill="' + (r.open > 0 ? r.text : '#bbb') + '"'
            +   ' font-family="Inter,system-ui,Arial,sans-serif">' + r.open + '</text>';
    }}).join('');

    var borderColor = C_NEUTRAL;
    if (rows[0].open > 0)      borderColor = C_RED;
    else if (rows[1].open > 0) borderColor = C_AMBER;
    else if (rows[2].open > 0) borderColor = '#e07b2a';
    else                       borderColor = C_GREEN;

    var inner =
        '<div style="display:flex;align-items:center;gap:24px;">'
      +   '<div>'
      +     '<div class="title" style="margin-bottom:4px;">Open Bugs by Severity</div>'
      +     '<div style="font-size:10px;color:#aaa;">All projects combined</div>'
      +   '</div>'
      +   '<svg width="' + svgW + '" height="' + svgH + '"'
      +       ' viewBox="0 0 ' + svgW + ' ' + svgH + '"'
      +       ' xmlns="http://www.w3.org/2000/svg">'
      +     svgRows
      +   '</svg>'
      + '</div>';

    return '<div class="card" style="border-left-color:' + borderColor + ';width:auto;min-width:360px;flex:0 0 auto;">'
        + inner
        + '</div>';
}}

// ── WIP bar & card ─────────────────────────────────────────────────────
function wipBar(label, val, total){{
    var pct   = total ? (val / total) * 100 : 0;
    var color = label === '0-3d' ? C_GREEN
              : label === '4-7d' ? (val <= 15 ? C_GREEN : val <= 20 ? C_AMBER : C_RED)
              : (val <= 10 ? C_GREEN : val <= 13 ? C_AMBER : C_RED);
    var badge = label === '0-3d'
        ? '<span class="bug-target-triage" style="color:#bbb;">Healthy zone</span>'
        : label === '4-7d'
        ? '<span class="bug-target-badge">KPI: \u226415</span>'
        : '<span class="bug-target-badge">KPI: \u226410</span>';

    return '<div class="bug-row">'
        + '<div class="bug-row-left">'
        +   '<span class="bug-severity">' + label + '</span>'
        +   badge
        + '</div>'
        + '<div class="bug-row-right">'
        +   '<div class="bug-count">' + val + ' item' + (val !== 1 ? 's' : '') + '</div>'
        +   '<div class="bar" style="margin-top:0;">'
        +     '<div class="fill" style="width:' + pct + '%;background:' + color + ';"></div>'
        +   '</div>'
        + '</div>'
        + '</div>';
}}

function wipCard(m, cl){{
    var totalWip = m.wip_0_3 + m.wip_4_7 + m.wip_8_plus;
    var color    = wipCardColor(m);
    var inner    = '<div class="title">WIP Aging</div>'
        + wipBar('0-3d', m.wip_0_3, totalWip)
        + wipBar('4-7d', m.wip_4_7, totalWip)
        + wipBar('8+d',  m.wip_8_plus, totalWip)
        + '<div class="sub" style="margin-top:8px;padding-top:6px;border-top:1px solid #f0f0f0;color:#444;">'
        + 'Oldest item: <span style="color:' + C_RED + ';font-weight:700;">' + Math.round(m.wip_oldest) + 'd</span></div>'
        + (cl.wip_oldest.length ? collapsibleList(cl.wip_oldest, 'oldest item', true) : '');
    return withBorder('card', color, inner);
}}

// ── Capacity card ──────────────────────────────────────────────────────
function capacityCard(cap){{
    var critLow = cap.sp_critical_low || 20;
    var riskLow = cap.sp_at_risk_low  || 15;
    var color   = capCardColor(cap);

    var summaryHtml =
        '<div class="cap-summary">'
      + '<div class="cap-stat">'
      +   '<span class="cap-stat-label">Total Committed</span>'
      +   '<span class="cap-stat-value">' + cap.committed_sp + ' SP</span>'
      + '</div>'
      + '</div>';

    var critEngs  = cap.critical        || [];
    var riskEngs  = cap.at_risk         || [];
    var underEngs = cap.under_allocated || [];
    var underMax  = cap.sp_underallocated || 5;
    var hasFlags  = critEngs.length > 0 || riskEngs.length > 0 || underEngs.length > 0;
    var flagsHtml = '';

    if (critEngs.length > 0) {{
        flagsHtml +=
            '<div class="cap-flag-row">'
          + '<div class="cap-flag-header">'
          +   '<span class="cap-flag-badge critical">\u26A0 Critical (\u2265' + critLow + ' SP)</span>'
          + '</div>'
          + engCollapsible(critEngs, 'engineer', 'critical', C_RED)
          + '</div>';
    }}
    if (riskEngs.length > 0) {{
        flagsHtml +=
            '<div class="cap-flag-row" style="margin-top:10px;">'
          + '<div class="cap-flag-header">'
          +   '<span class="cap-flag-badge at-risk">\u26A0 At Risk (' + riskLow + '\u2013' + (critLow-1) + ' SP)</span>'
          + '</div>'
          + engCollapsible(riskEngs, 'engineer', 'at-risk', C_AMBER)
          + '</div>';
    }}
    if (underEngs.length > 0) {{
        flagsHtml +=
            '<div class="cap-flag-row" style="margin-top:10px;">'
          + '<div class="cap-flag-header">'
          +   '<span class="cap-flag-badge under-alloc">\u2193 Under-allocated (\u2264' + underMax + ' SP)</span>'
          + '</div>'
          + engCollapsible(underEngs, 'engineer', 'under-alloc', '#0ea5e9')
          + '</div>';
    }}
    if (!hasFlags) {{
        flagsHtml =
            '<div style="font-size:11px;color:' + C_GREEN + ';margin-top:8px;">'
          + '&#10003; All engineers within healthy allocation range.'
          + '</div>';
    }}

    var inner = '<div class="title">Sprint Capacity \u2014 Allocation Flags</div>'
        + summaryHtml
        + flagsHtml;
    return withBorder('cap-card', color, inner);
}}

// ── WIP Composition stacked bar (replaces gauge) ──────────────────────
// One bar, three coloured segments proportional to item counts.
// Green = fresh, amber = aging, red = stuck. No derived maths — what you
// see is exactly what the data says.
function wipDonutChart(m, cl) {{
    var total = m.wip_0_3 + m.wip_4_7 + m.wip_8_plus;

    // Bar geometry
    var barW  = 156;
    var barH  = 22;
    var rx    = 6;

    var greenW = total > 0 ? Math.round((m.wip_0_3    / total) * barW) : 0;
    var amberW = total > 0 ? Math.round((m.wip_4_7    / total) * barW) : 0;
    var redW   = barW - greenW - amberW;

    var borderColor = wipCardColor(m);

    var barSvg;
    if (total === 0) {{
        barSvg =
            '<svg width="' + barW + '" height="' + barH + '" xmlns="http://www.w3.org/2000/svg">'
          + '<rect x="0" y="0" width="' + barW + '" height="' + barH + '" rx="' + rx + '" fill="#eee"/>'
          + '<text x="' + (barW/2) + '" y="' + (barH/2 + 4) + '" text-anchor="middle"'
          +   ' font-size="10" fill="#bbb" font-family="Inter,system-ui,Arial,sans-serif">No WIP</text>'
          + '</svg>';
    }} else {{
        var clipId = 'wip-clip-' + Math.floor(Math.random() * 99999);
        var rects  = '';
        if (greenW > 0) rects += '<rect x="0" y="0" width="' + greenW + '" height="' + barH + '" fill="' + C_GREEN + '"/>';
        if (amberW > 0) rects += '<rect x="' + greenW + '" y="0" width="' + amberW + '" height="' + barH + '" fill="' + C_AMBER + '"/>';
        if (redW   > 0) rects += '<rect x="' + (greenW+amberW) + '" y="0" width="' + redW + '" height="' + barH + '" fill="' + C_RED + '"/>';

        var dividers = '';
        if (greenW > 0 && amberW > 0)
            dividers += '<line x1="' + greenW + '" y1="0" x2="' + greenW + '" y2="' + barH + '" stroke="white" stroke-width="2"/>';
        if ((greenW + amberW) > 0 && redW > 0)
            dividers += '<line x1="' + (greenW+amberW) + '" y1="0" x2="' + (greenW+amberW) + '" y2="' + barH + '" stroke="white" stroke-width="2"/>';

        barSvg =
            '<svg width="' + barW + '" height="' + barH + '" xmlns="http://www.w3.org/2000/svg">'
          + '<defs><clipPath id="' + clipId + '"><rect x="0" y="0" width="' + barW + '" height="' + barH + '" rx="' + rx + '"/></clipPath></defs>'
          + '<g clip-path="url(#' + clipId + ')">' + rects + dividers + '</g>'
          + '</svg>';
    }}

    // Helper: build a hover pill exactly like origin pills
    function wipPill(label, count, color, tickets) {{
        var hasLinks = tickets && tickets.length > 0;
        var safe     = hasLinks ? JSON.stringify(tickets).replace(/"/g, '&quot;') : '';
        var hoverAttrs = hasLinks
            ? ' data-origin-label="' + label + '" data-origin-tickets="' + safe + '"'
            : '';
        var hoverCls = hasLinks ? ' has-tickets origin-hover-pill' : '';
        return '<div class="wip-count-pill' + hoverCls + '"' + hoverAttrs
             + ' style="text-align:center;cursor:' + (hasLinks ? 'pointer' : 'default') + ';">'
             + '<div style="font-size:16px;font-weight:700;color:' + (count > 0 ? color : '#ccc') + ';">'
             + count + '</div>'
             + '<div style="font-size:9px;color:#aaa;margin-top:1px;">' + label + '</div>'
             + '</div>';
    }}

    var newTickets   = (cl && cl.wip_new)   || [];
    var agingTickets = (cl && cl.wip_aging) || [];
    var oldTickets   = (cl && cl.wip_old)   || [];

    var countRow =
        '<div style="display:flex;justify-content:space-between;align-items:flex-start;'
      +              'margin-top:10px;width:' + barW + 'px;">'
      + wipPill('new',   m.wip_0_3,    C_GREEN, newTickets)
      + wipPill('aging', m.wip_4_7,    C_AMBER, agingTickets)
      + wipPill('old',   m.wip_8_plus, C_RED,   oldTickets)
      + '</div>';

    var oldestColor = m.wip_oldest > 14 ? C_RED : m.wip_oldest > 7 ? C_AMBER : '#555';
    var oldestRow =
        '<div style="margin-top:10px;padding-top:8px;border-top:1px solid #f0f0f0;'
      +              'font-size:10px;color:#555;width:' + barW + 'px;">'
      + 'Oldest item: <span style="font-weight:700;color:' + oldestColor + ';">'
      + Math.round(m.wip_oldest) + 'd</span>'
      + '</div>';

    return '<div class="card" style="border-left-color:' + borderColor + ';'
         + 'width:auto;display:flex;flex-direction:column;align-items:flex-start;padding:14px 16px;">'
         + '<div class="title" style="margin-bottom:10px;">WIP Composition</div>'
         + barSvg
         + countRow
         + oldestRow
         + '</div>';
}}

// ── Capacity team balance donut (replaces per-engineer bars) ───────────
// Shows how many engineers fall in each tier — always compact, never grows
// with team size. Executives see distribution instantly, not a name list.
function capacityBarChart(cap) {{
    var engs    = cap.engineers || [];
    var total   = engs.length;
    if (total === 0) return '';

    var nCrit  = (cap.critical        || []).length;
    var nRisk  = (cap.at_risk         || []).length;
    var nUnder = (cap.under_allocated || []).length;
    var nOk    = Math.max(total - nCrit - nRisk - nUnder, 0);

    var segs = [
        {{ val: nCrit,  color: '#cf222e', label: 'Critical',   light: '#fde8e8' }},
        {{ val: nRisk,  color: '#d29922', label: 'At Risk',    light: '#fef3cd' }},
        {{ val: nOk,    color: '#2da44e', label: 'Healthy',    light: '#dcfce7' }},
        {{ val: nUnder, color: '#0ea5e9', label: 'Under',      light: '#e0f2fe' }},
    ].filter(function(s) {{ return s.val > 0; }});

    // Donut geometry
    var cx = 65, cy = 68, r = 44, sw = 14;
    var circ  = 2 * Math.PI * r;
    var gap   = 2.5;
    var arcs  = '';

    // Grey background ring
    arcs += '<circle cx="' + cx + '" cy="' + cy + '" r="' + r + '"'
          + ' fill="none" stroke="#eee" stroke-width="' + sw + '"/>';

    if (segs.length > 0) {{
        var cumDeg = -90;
        segs.forEach(function(s) {{
            var frac = s.val / total;
            var dash = Math.max(frac * circ - gap, 1);
            arcs += '<circle cx="' + cx + '" cy="' + cy + '" r="' + r + '"'
                  + ' fill="none" stroke="' + s.color + '" stroke-width="' + sw + '"'
                  + ' stroke-linecap="round"'
                  + ' stroke-dasharray="' + dash.toFixed(1) + ' ' + (circ - dash).toFixed(1) + '"'
                  + ' transform="rotate(' + cumDeg.toFixed(1) + ' ' + cx + ' ' + cy + ')"/>';
            cumDeg += frac * 360;
        }});
    }}

    // Centre: total engineers
    var centerTxt =
        '<text x="' + cx + '" y="' + (cy + 6) + '" text-anchor="middle"'
      +   ' font-size="22" font-weight="700" fill="#111"'
      +   ' font-family="Inter,system-ui,Arial,sans-serif">' + total + '</text>'
      + '<text x="' + cx + '" y="' + (cy + 19) + '" text-anchor="middle"'
      +   ' font-size="9" fill="#999" font-family="Inter,system-ui,Arial,sans-serif">engineers</text>';

    var svgW = 130;
    var svgH = cy + r + sw / 2 + 8;
    var svg  =
        '<svg width="' + svgW + '" height="' + svgH + '"'
      +     ' viewBox="0 0 ' + svgW + ' ' + svgH + '"'
      +     ' xmlns="http://www.w3.org/2000/svg">'
      +   arcs + centerTxt
      + '</svg>';

    // Tier pill legend — 2×2 grid, always compact
    var ALL_SEGS = [
        {{ val: nCrit,  color: '#cf222e', light: '#fde8e8', label: 'Critical'  }},
        {{ val: nRisk,  color: '#d29922', light: '#fef3cd', label: 'At Risk'   }},
        {{ val: nOk,    color: '#2da44e', light: '#dcfce7', label: 'Healthy'   }},
        {{ val: nUnder, color: '#0ea5e9', light: '#e0f2fe', label: 'Under'     }},
    ];
    var pills = ALL_SEGS.map(function(s) {{
        var dimmed = s.val === 0;
        return '<div style="display:flex;align-items:center;gap:5px;'
             +             'background:' + (dimmed ? '#f8f8f8' : s.light) + ';'
             +             'border-radius:5px;padding:3px 7px;flex:1;">'
             + '<span style="font-size:13px;font-weight:700;color:' + (dimmed ? '#ccc' : s.color) + ';">'
             +   s.val + '</span>'
             + '<span style="font-size:9px;color:' + (dimmed ? '#ccc' : '#555') + ';font-weight:500;">'
             +   s.label + '</span>'
             + '</div>';
    }}).join('');

    var pillGrid =
        '<div style="display:grid;grid-template-columns:1fr 1fr;gap:4px;margin-top:8px;">'
      + pills
      + '</div>';

    var borderColor = capCardColor(cap);
    return '<div class="card" style="border-left-color:' + borderColor + ';'
         + 'width:180px;display:flex;flex-direction:column;align-items:center;padding:14px 12px;">'
         + '<div class="title" style="align-self:flex-start;margin-bottom:4px;">Team Balance</div>'
         + svg
         + pillGrid
         + '</div>';
}}

// ── Retrospective Card ──────────────────────────────────────────────────
function retrospectiveCard(retro) {{
    if (!retro || (!retro.went_well && !retro.to_improve)) {{
        return '';  // No retrospective data available
    }}
    
    var wentWellHtml = '';
    if (retro.went_well && retro.went_well.length > 0) {{
        var wentWellItems = retro.went_well.map(function(item) {{
            return '<li style="margin-bottom:6px;line-height:1.4;color:#166534;">' + item + '</li>';
        }}).join('');
        wentWellHtml = 
            '<div style="margin-bottom:12px;">'
          + '<div style="font-size:10px;font-weight:700;text-transform:uppercase;'
          + 'letter-spacing:0.07em;color:#16a34a;margin-bottom:6px;">✅ What Went Well</div>'
          + '<ul style="margin:0;padding-left:18px;font-size:12px;line-height:1.4;">'
          + wentWellItems
          + '</ul>'
          + '</div>';
    }}
    
    var toImproveHtml = '';
    if (retro.to_improve && retro.to_improve.length > 0) {{
        var toImproveItems = retro.to_improve.map(function(item) {{
            return '<li style="margin-bottom:6px;line-height:1.4;color:#9a3412;">' + item + '</li>';
        }}).join('');
        toImproveHtml = 
            '<div>'
          + '<div style="font-size:10px;font-weight:700;text-transform:uppercase;'
          + 'letter-spacing:0.07em;color:#ea580c;margin-bottom:6px;">⚠️ What to Improve</div>'
          + '<ul style="margin:0;padding-left:18px;font-size:12px;line-height:1.4;">'
          + toImproveItems
          + '</ul>'
          + '</div>';
    }}
    
    var linkHtml = retro.page_url
        ? '<a href="' + retro.page_url + '" target="_blank" '
          + 'style="display:inline-block;margin-top:12px;font-size:11px;color:#0969da;'
          + 'text-decoration:none;font-weight:600;border-bottom:1px solid transparent;"'
          + ' onmouseover="this.style.borderBottomColor=\\'#0969da\\';" '
          + ' onmouseout="this.style.borderBottomColor=\\'transparent\\';">View Full Retrospective →</a>'
        : '';
    
    return '<div class="card" style="border-left-color:#8b5cf6;padding:16px 20px;max-width:380px;">'
         + '<div class="title" style="margin-bottom:12px;">Last Sprint Retrospective</div>'
         + wentWellHtml
         + toImproveHtml
         + linkHtml
         + '</div>';
}}

// ── Master render function ─────────────────────────────────────────────
// Accepts a data context (metrics, cap, es, cl) and an optional leadLabel
// string that appears as a contextual badge in the exec summary card.
function renderAll(m, cap, es, cl, leadLabel) {{
    _uid = 0;   // reset UID counter so panel IDs are stable on re-render
    var html = '';

    // Executive Summary with integrated retrospective
    html += execSummaryCard(es, data.sprint_name, leadLabel || null, m, cap, cl, data.retrospective);
    html += '<div class="grid">';

    // NOTE: Old Bug Exposure tiles removed - now shown as compact charts in Executive Summary
    // NOTE: bugSummaryChart removed here — now lives inside execSummaryCard

    html += '</div>';

    document.getElementById('app').innerHTML = html;
    
    // Restore chart visibility based on saved state
    if (window.restoreChartVisibility) {{
        window.restoreChartVisibility();
    }}
}}

// ── Helpers ────────────────────────────────────────────────────────────
function _round1(v)  {{ return Math.round(v * 10) / 10; }}
function _dedup(arr) {{
    var seen = {{}};
    return arr.filter(function(x) {{
        if (seen[x.key]) return false;
        seen[x.key] = true; return true;
    }});
}}
function _sumField(list, field) {{
    return list.reduce(function(a, m) {{ return a + (m[field] || 0); }}, 0);
}}

// ── Merge bug_project across multiple metric objects ───────────────────
function _mergeBugProject(mList) {{
    var result = {{
        Phoenix: null, Core: null, Other: null,
    }};
    ['Phoenix', 'Core', 'Other'].forEach(function(proj) {{
        var sev = {{ Blocker:{{open:0,total:0}}, Critical:{{open:0,total:0}},
                     Major:{{open:0,total:0}}, Minor:{{open:0,total:0}},
                     Unclassified:{{open:0,total:0}},
                     origin:{{ Internal:{{open:0,total:0}}, Customer:{{open:0,total:0}}, Empty:{{open:0,total:0}} }} }};
        mList.forEach(function(m) {{
            var bp = m.bug_project[proj];
            ['Blocker','Critical','Major','Minor','Unclassified'].forEach(function(s) {{
                sev[s].open  += bp[s].open;
                sev[s].total += bp[s].total;
            }});
            ['Internal','Customer','Empty'].forEach(function(o) {{
                sev.origin[o].open  += bp.origin[o].open;
                sev.origin[o].total += bp.origin[o].total;
            }});
        }});
        result[proj] = sev;
    }});
    return result;
}}

// ── Merge lead_breakdown across multiple metric objects ────────────────
function _mergeLeadBreakdown(mList) {{
    var map = {{}};
    mList.forEach(function(m) {{
        (m.lead_breakdown || []).forEach(function(row) {{
            if (!map[row.name]) map[row.name] = {{done_sp:0, total_sp:0, tickets:[]}};
            map[row.name].done_sp  += row.done_sp;
            map[row.name].total_sp += row.total_sp;
            (row.tickets || []).forEach(function(t) {{ map[row.name].tickets.push(t); }});
        }});
    }});
    return Object.keys(map).map(function(name) {{
        var v = map[name];
        return {{
            name:     name,
            done_sp:  _round1(v.done_sp),
            total_sp: _round1(v.total_sp),
            pct:      v.total_sp > 0 ? _round1((v.done_sp / v.total_sp) * 100) : 0,
            tickets:  _dedup(v.tickets),
        }};
    }}).sort(function(a,b) {{ return b.total_sp - a.total_sp; }});
}}

// ── Merge slowest-ticket lists (dedup, sort desc by age, top 5) ────────
function _mergeSlowests(lists) {{
    var all = [];
    lists.forEach(function(l) {{ (l||[]).forEach(function(t) {{ all.push(t); }}); }});
    _dedup(all).sort(function(a,b) {{ return (b.age_days||0) - (a.age_days||0); }});
    return all.slice(0, 5);
}}

// ── Merge critical_links across multiple cl objects ────────────────────
function _mergeCriticalLinks(clList) {{
    function unionLinks(key) {{
        var all = [];
        clList.forEach(function(cl) {{ (cl[key]||[]).forEach(function(t) {{ all.push(t); }}); }});
        return _dedup(all).slice(0, 10);
    }}
    function unionNested(outerKey, innerKeys) {{
        var result = {{}};
        ['Phoenix','Core','Other'].forEach(function(proj) {{
            result[proj] = {{}};
            innerKeys.forEach(function(k) {{
                var all = [];
                clList.forEach(function(cl) {{
                    ((cl[outerKey]||{{}})[proj]||{{}})[k]||[];
                    var src = ((cl[outerKey]||{{}})[proj]||{{}})[k] || [];
                    src.forEach(function(t) {{ all.push(t); }});
                }});
                result[proj][k] = _dedup(all);
            }});
        }});
        return result;
    }}
    var sb  = unionLinks('status_blocked');
    var svb = unionLinks('severity_blocker');
    var sbKeys = new Set(sb.map(function(x){{ return x.key; }}));
    return {{
        status_blocked:   sb,
        severity_blocker: svb,
        blocked: (sb.concat(svb.filter(function(x){{ return !sbKeys.has(x.key); }}))).slice(0,10),
        bugs_by_proj:   unionNested('bugs_by_proj',   ['Blocker','Critical','Major','Minor','Unclassified']),
        origin_by_proj: unionNested('origin_by_proj', ['Internal','Customer','Empty']),
        wip_oldest: (function() {{
            var all = [];
            clList.forEach(function(cl) {{ (cl.wip_oldest||[]).forEach(function(t){{ all.push(t); }}); }});
            _dedup(all).sort(function(a,b){{ return (b.age_days||0)-(a.age_days||0); }});
            return all.slice(0,3);
        }})(),
        wip_new: (function() {{
            var all = [];
            clList.forEach(function(cl) {{ (cl.wip_new||[]).forEach(function(t){{ all.push(t); }}); }});
            return _dedup(all).sort(function(a,b){{ return (b.age_days||0)-(a.age_days||0); }});
        }})(),
        wip_aging: (function() {{
            var all = [];
            clList.forEach(function(cl) {{ (cl.wip_aging||[]).forEach(function(t){{ all.push(t); }}); }});
            return _dedup(all).sort(function(a,b){{ return (b.age_days||0)-(a.age_days||0); }});
        }})(),
        wip_old: (function() {{
            var all = [];
            clList.forEach(function(cl) {{ (cl.wip_old||[]).forEach(function(t){{ all.push(t); }}); }});
            return _dedup(all).sort(function(a,b){{ return (b.age_days||0)-(a.age_days||0); }});
        }})(),
    }};
}}

// ── Merge capacity across multiple cap objects ─────────────────────────
function _mergeCapacity(capList) {{
    var engMap = {{}};
    capList.forEach(function(cap) {{
        (cap.engineers||[]).forEach(function(e) {{
            if (!engMap[e.name]) engMap[e.name] = {{sp: 0, tickets: []}};
            engMap[e.name].sp += e.committed_sp;
            (e.tickets || []).forEach(function(t) {{ engMap[e.name].tickets.push(t); }});
        }});
    }});
    var spUnder = (capList[0]||{{}}).sp_underallocated || 5;
    var spRisk  = (capList[0]||{{}}).sp_at_risk_low    || 15;
    var spCrit  = (capList[0]||{{}}).sp_critical_low   || 20;
    var engineers = Object.keys(engMap).map(function(name) {{
        var sp   = _round1(engMap[name].sp);
        var tier = sp >= spCrit ? 'critical' : sp >= spRisk ? 'at_risk' : sp <= spUnder ? 'under' : 'ok';
        var tickets = _dedup(engMap[name].tickets);  // Deduplicate tickets
        return {{name: name, committed_sp: sp, tier: tier, tickets: tickets}};
    }}).sort(function(a,b){{ return b.committed_sp - a.committed_sp; }});
    var total = _round1(engineers.reduce(function(a,e){{ return a + e.committed_sp; }}, 0));
    return {{
        committed_sp:      total,
        engineers:         engineers,
        critical:          engineers.filter(function(e){{ return e.tier==='critical'; }}),
        at_risk:           engineers.filter(function(e){{ return e.tier==='at_risk'; }}),
        under_allocated:   engineers.filter(function(e){{ return e.tier==='under'; }}),
        sp_at_risk_low:    spRisk,
        sp_critical_low:   spCrit,
        sp_underallocated: spUnder,
    }};
}}

// ── Recompute executive summary from merged metrics (mirrors Python) ───
function _recomputeExecSummary(m) {{
    var bp = m.bug_project;
    var openBlockers  = ['Phoenix','Core','Other'].reduce(function(a,p){{ return a + bp[p].Blocker.open; }}, 0);
    var openCriticals = ['Phoenix','Core','Other'].reduce(function(a,p){{ return a + bp[p].Critical.open; }}, 0);
    var rag;
    if (m.delivery < 50 || m.blocked > 10 || openBlockers > 0) rag = 'RED';
    else if (m.delivery < 70 || m.blocked > 5 || openCriticals > 0) rag = 'AMBER';
    else rag = 'GREEN';

    var headline = rag==='RED'   ? 'Delivery of planned content is significantly at risk \u2014 action needed.'
                 : rag==='AMBER' ? 'Delivery of planned content has some concerns \u2014 monitor closely.'
                 :                 'Delivery of planned content is on track and healthy.';
    var highlights = [];
    if (m.blocked > 0) {{
        var parts = [];
        if (m.status_blocked_sp   > 0) parts.push(m.status_blocked_sp   + ' SP in Blocked status');
        if (m.severity_blocker_sp > 0) parts.push(m.severity_blocker_sp + ' SP from Blocker-severity bugs');
        highlights.push(m.blocked + '% of points are blocked'
            + (parts.length ? ' (' + parts.join(' / ') + ')' : '') + ' \u2014 needs unblocking.');
    }}
    if (openBlockers  > 0) highlights.push(openBlockers  + ' open Blocker bug(s) across projects \u2014 resolve immediately.');
    else if (openCriticals > 0) highlights.push(openCriticals + ' open Critical bug(s) require attention this sprint.');
    else highlights.push('No open Blocker or Critical bugs \u2014 quality is in good shape.');
    if (m.wip_8_plus  > 0) highlights.push(m.wip_8_plus + ' item(s) stuck in WIP for 8+ days \u2014 investigate blockers.');
    if (m.total_sp    > 0) highlights.push(m.done_sp + ' of ' + m.total_sp + ' SP completed (' + m.delivery + '% delivery rate).');
    return {{rag: rag, headline: headline, highlights: highlights.slice(0,4)}};
}}

// ── Master merge function: combine per-lead slices into one view ────────
function mergeLeadData(leadNames) {{
    if (leadNames.length === 0) return null;
    if (leadNames.length === 1) return data.per_lead[leadNames[0]];

    var mList   = leadNames.map(function(n){{ return data.per_lead[n].metrics; }});
    var clList  = leadNames.map(function(n){{ return data.per_lead[n].critical_links; }});
    var capList = leadNames.map(function(n){{ return data.per_lead[n].capacity; }});

    var total_sp            = _round1(_sumField(mList, 'total_sp'));
    var done_sp             = _round1(_sumField(mList, 'done_sp'));
    var blocked_sp          = _round1(_sumField(mList, 'blocked_sp'));
    var status_blocked_sp   = _round1(_sumField(mList, 'status_blocked_sp'));
    var severity_blocker_sp = _round1(_sumField(mList, 'severity_blocker_sp'));
    var delivery            = total_sp > 0 ? _round1((done_sp / total_sp) * 100) : 0;
    var blocked             = total_sp > 0 ? _round1((blocked_sp / total_sp) * 100) : 0;

    var bug_n    = _sumField(mList, 'lead_bug_n');
    var story_n  = _sumField(mList, 'lead_story_n');
    var task_n   = _sumField(mList, 'lead_task_n');
    var lead_bug = bug_n > 0
        ? _round1(mList.reduce(function(a,m){{ return a + m.lead_bug * m.lead_bug_n; }}, 0) / bug_n)
        : 0;
    var lead_story = story_n > 0
        ? _round1(mList.reduce(function(a,m){{ return a + m.lead_story * m.lead_story_n; }}, 0) / story_n)
        : 0;
    var lead_task = task_n > 0
        ? _round1(mList.reduce(function(a,m){{ return a + m.lead_task * m.lead_task_n; }}, 0) / task_n)
        : 0;

    var merged = {{
        delivery:             delivery,
        blocked:              blocked,
        blocked_sp:           blocked_sp,
        total_sp:             total_sp,
        done_sp:              done_sp,
        done_tickets:         _dedup(mList.reduce(function(a,m){{ return a.concat(m.done_tickets || []); }}, [])),
        not_done_tickets:     _dedup(mList.reduce(function(a,m){{ return a.concat(m.not_done_tickets || []); }}, [])),
        status_blocked_sp:    status_blocked_sp,
        severity_blocker_sp:  severity_blocker_sp,
        lead_bug:             lead_bug,
        lead_bug_n:           bug_n,
        lead_bug_slowest:     _mergeSlowests(mList.map(function(m){{ return m.lead_bug_slowest; }})),
        lead_story:           lead_story,
        lead_story_n:         story_n,
        lead_story_slowest:   _mergeSlowests(mList.map(function(m){{ return m.lead_story_slowest; }})),
        lead_task:            lead_task,
        lead_task_n:          task_n,
        lead_task_slowest:    _mergeSlowests(mList.map(function(m){{ return m.lead_task_slowest; }})),
        lead_story_task:      lead_story,
        lead_story_task_n:    story_n,
        lead_story_task_slowest: _mergeSlowests(mList.map(function(m){{ return m.lead_story_task_slowest; }})),
        wip_0_3:              _sumField(mList, 'wip_0_3'),
        wip_4_7:              _sumField(mList, 'wip_4_7'),
        wip_8_plus:           _sumField(mList, 'wip_8_plus'),
        wip_oldest:           Math.max.apply(null, mList.map(function(m){{ return m.wip_oldest || 0; }})),
        bug_project:          _mergeBugProject(mList),
        lead_breakdown:       _mergeLeadBreakdown(mList),
        carryover:            {{
            new: {{
                count: _sumField(mList.map(function(m){{ return m.carryover && m.carryover.new; }}), 'count'),
                sp: _round1(_sumField(mList.map(function(m){{ return m.carryover && m.carryover.new; }}), 'sp')),
                tickets: _dedup(mList.reduce(function(a,m){{ return a.concat((m.carryover && m.carryover.new && m.carryover.new.tickets) || []); }}, []))
            }},
            prev_1: {{
                count: _sumField(mList.map(function(m){{ return m.carryover && m.carryover.prev_1; }}), 'count'),
                sp: _round1(_sumField(mList.map(function(m){{ return m.carryover && m.carryover.prev_1; }}), 'sp')),
                tickets: _dedup(mList.reduce(function(a,m){{ return a.concat((m.carryover && m.carryover.prev_1 && m.carryover.prev_1.tickets) || []); }}, []))
            }},
            prev_2: {{
                count: _sumField(mList.map(function(m){{ return m.carryover && m.carryover.prev_2; }}), 'count'),
                sp: _round1(_sumField(mList.map(function(m){{ return m.carryover && m.carryover.prev_2; }}), 'sp')),
                tickets: _dedup(mList.reduce(function(a,m){{ return a.concat((m.carryover && m.carryover.prev_2 && m.carryover.prev_2.tickets) || []); }}, []))
            }},
            prev_3: {{
                count: _sumField(mList.map(function(m){{ return m.carryover && m.carryover.prev_3; }}), 'count'),
                sp: _round1(_sumField(mList.map(function(m){{ return m.carryover && m.carryover.prev_3; }}), 'sp')),
                tickets: _dedup(mList.reduce(function(a,m){{ return a.concat((m.carryover && m.carryover.prev_3 && m.carryover.prev_3.tickets) || []); }}, []))
            }},
            prev_4plus: {{
                count: _sumField(mList.map(function(m){{ return m.carryover && m.carryover.prev_4plus; }}), 'count'),
                sp: _round1(_sumField(mList.map(function(m){{ return m.carryover && m.carryover.prev_4plus; }}), 'sp')),
                tickets: _dedup(mList.reduce(function(a,m){{ return a.concat((m.carryover && m.carryover.prev_4plus && m.carryover.prev_4plus.tickets) || []); }}, []))
            }},
        }},
    }};

    return {{
        metrics:           merged,
        critical_links:    _mergeCriticalLinks(clList),
        capacity:          _mergeCapacity(capList),
        executive_summary: _recomputeExecSummary(merged),
    }};
}}

// ── Multi-select dropdown setup (Sprint Health tab) ───────────────────
// Note: leadNames is now defined earlier, right after data is loaded
var selectedSet = {{}};   // name -> true/false

var msTrigger   = document.getElementById('lead-ms-trigger');
var msPanel     = document.getElementById('lead-ms-panel');
var msLabel     = document.getElementById('lead-ms-label');
var msArrow     = msTrigger.querySelector('.lead-ms-arrow');
var msListEl    = document.getElementById('lead-ms-list');
var leadBadge   = document.getElementById('lead-filter-badge');

// Build checkbox rows
leadNames.forEach(function(name) {{
    var item  = document.createElement('label');
    item.className = 'lead-ms-item';
    var cb    = document.createElement('input');
    cb.type   = 'checkbox';
    cb.value  = name;
    cb.addEventListener('change', function() {{ onSelectionChange(); }});
    var lbl   = document.createElement('span');
    lbl.className   = 'lead-ms-item-label';
    lbl.textContent = name;
    item.appendChild(cb);
    item.appendChild(lbl);
    msListEl.appendChild(item);
}});

function _checkboxes() {{
    return Array.from(msListEl.querySelectorAll('input[type="checkbox"]'));
}}
function _checkedNames() {{
    return _checkboxes().filter(function(cb){{ return cb.checked; }}).map(function(cb){{ return cb.value; }});
}}

// Open / close
msTrigger.addEventListener('click', function(e) {{
    e.stopPropagation();
    var open = msPanel.classList.toggle('open');
    msArrow.classList.toggle('open', open);
}});
document.addEventListener('click', function(e) {{
    if (!e.target.closest('#lead-multiselect')) {{
        msPanel.classList.remove('open');
        msArrow.classList.remove('open');
    }}
}});

// All / None
document.getElementById('lead-ms-all').addEventListener('click', function() {{
    _checkboxes().forEach(function(cb){{ cb.checked = true; }});
    onSelectionChange();
}});
document.getElementById('lead-ms-none').addEventListener('click', function() {{
    _checkboxes().forEach(function(cb){{ cb.checked = false; }});
    onSelectionChange();
}});

// ── Update trigger label and badge ────────────────────────────────────
function _updateTriggerLabel(names) {{
    if (names.length === 0 || names.length === leadNames.length) {{
        msLabel.textContent    = 'All Sprint';
        leadBadge.textContent  = 'Full Sprint';
        leadBadge.className    = 'lead-filter-badge all';
    }} else if (names.length === 1) {{
        msLabel.textContent   = names[0];
        leadBadge.textContent = names[0];
        leadBadge.className   = 'lead-filter-badge lead';
    }} else {{
        msLabel.textContent   = names.length + ' leads selected';
        leadBadge.textContent = names.length + ' leads';
        leadBadge.className   = 'lead-filter-badge lead';
    }}
}}

// ── Central handler — re-render on every checkbox change ─────────────
function onSelectionChange() {{
    var names = _checkedNames();
    _updateTriggerLabel(names);
    _updatePageSubtitle(names);  // Update subtitle
    sessionStorage.setItem('sprint_lead_filter', JSON.stringify(names));

    if (names.length === 0 || names.length === leadNames.length) {{
        renderAll(data.metrics, data.capacity, data.executive_summary, data.critical_links, null);
    }} else {{
        var merged     = mergeLeadData(names);
        var leadLabel  = names.length === 1 ? names[0] : names.length + ' leads selected';
        renderAll(merged.metrics, merged.capacity, merged.executive_summary, merged.critical_links, leadLabel);
    }}
}}

function _updatePageSubtitle(selectedNames) {{
    var subtitle = document.getElementById('page-subtitle');
    if (!subtitle) return;
    
    var sprintName = data.sprint_name || 'Sprint';
    var teamInfo;
    
    if (!selectedNames || selectedNames.length === 0 || selectedNames.length === leadNames.length) {{
        teamInfo = 'All Teams';
    }} else if (selectedNames.length === 1) {{
        teamInfo = selectedNames[0] + "'s Team";
    }} else {{
        teamInfo = selectedNames.join(', ');
    }}
    
    var today = new Date();
    var dateStr = today.toLocaleDateString('en-US', {{ year: 'numeric', month: 'short', day: 'numeric' }});
    
    subtitle.innerHTML = '<strong>' + sprintName + '</strong> • ' + teamInfo + ' • ' + dateStr;
}}

// ── Initial render — restore lead selection if saved from pre-reload ──
console.log('[DEBUG] Starting initial render...');
console.log('[DEBUG] Data loaded:', !!data);
console.log('[DEBUG] Planning data exists:', !!data.planning_data);

document.getElementById('refresh-stamp').textContent =
    'Data as of ' + data.refreshed_at;

try {{
    (function() {{
        console.log('[DEBUG] Inside initial render function');
        var saved = sessionStorage.getItem('sprint_lead_filter');
        var names = [];
        if (saved) {{
            try {{
                var parsed = JSON.parse(saved);
                // Filter out any names that no longer exist in this refresh
                names = (Array.isArray(parsed) ? parsed : [parsed])
                            .filter(function(n){{ return !!data.per_lead[n]; }});
            }} catch(ex) {{ names = []; }}
        }}

        console.log('[DEBUG] About to call renderAll...');
        if (names.length > 0 && names.length < leadNames.length) {{
            // Restore checkboxes
            _checkboxes().forEach(function(cb) {{
                cb.checked = names.indexOf(cb.value) !== -1;
            }});
            _updateTriggerLabel(names);
            _updatePageSubtitle(names);  // Update subtitle
            var merged    = mergeLeadData(names);
            var leadLabel = names.length === 1 ? names[0] : names.length + ' leads selected';
            renderAll(merged.metrics, merged.capacity, merged.executive_summary, merged.critical_links, leadLabel);
        }} else {{
            sessionStorage.removeItem('sprint_lead_filter');
            _updatePageSubtitle(null);  // Update subtitle for "All Teams"
            renderAll(data.metrics, data.capacity, data.executive_summary, data.critical_links, null);
        }}
        console.log('[DEBUG] renderAll completed successfully');
    }})();
}} catch(error) {{
    console.error('[DEBUG] ERROR in initial render:', error);
    console.error('[DEBUG] Stack trace:', error.stack);
    document.getElementById('app').innerHTML = 
        '<div style="padding:40px;background:#fde8e8;border:2px solid #cf222e;border-radius:8px;margin:20px;">'
      + '<h3 style="color:#cf222e;margin:0 0 10px;">JavaScript Error</h3>'
      + '<p style="margin:0;font-family:monospace;font-size:12px;color:#333;">' + error.message + '</p>'
      + '<p style="margin:10px 0 0;font-size:11px;color:#666;">Check browser console (F12) for details</p>'
      + '</div>';
}}

// ── Jira ticket hover card ─────────────────────────────────────────────
var hoverCard = document.createElement('div');
hoverCard.id  = 'jira-hover-card';
document.body.appendChild(hoverCard);

function _hcField(labelCls, labelTxt, val) {{
    if (!val) return '';
    return '<span class="hc-label ' + labelCls + '">' + labelTxt + '</span>'
         + '<span class="hc-val">' + val + '</span>';
}}

function _escapeHtml(text) {{
    var div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}}

var _hoverTimeout;
var _clickedCard = false;  // Track if card was opened via click (sticky mode)

function _showCard(html, triggerEl) {{
    clearTimeout(_hoverTimeout);
    hoverCard.innerHTML = html;

    // Make it visible off-screen first so we can measure its rendered height
    hoverCard.style.visibility = 'hidden';
    hoverCard.style.display    = 'block';
    var cardH = hoverCard.offsetHeight;
    var cardW = hoverCard.offsetWidth || 280;
    hoverCard.style.visibility = '';
    hoverCard.style.display    = '';

    var rect   = triggerEl.getBoundingClientRect();
    var vpW    = window.innerWidth;
    var vpH    = window.innerHeight;

    // Smart positioning based on donut segment angle (if available)
    var angle = triggerEl.getAttribute('data-angle');
    var primaryDir = 'right';  // default
    
    if (angle !== null) {{
        var angleNum = parseFloat(angle);
        
        // Normalize to 0-360 range
        while (angleNum < 0) angleNum += 360;
        while (angleNum >= 360) angleNum -= 360;
        
        // Determine primary direction based on quadrant
        if (angleNum >= 45 && angleNum < 135) {{
            primaryDir = 'below';  // Bottom quadrant
        }} else if (angleNum >= 135 && angleNum < 225) {{
            primaryDir = 'left';   // Left quadrant
        }} else if (angleNum >= 225 && angleNum < 315) {{
            primaryDir = 'above';  // Top quadrant
        }} else {{
            primaryDir = 'right';  // Right quadrant
        }}
    }}
    
    var left, top;
    
    // Position based on primary direction
    if (primaryDir === 'below' || primaryDir === 'above') {{
        // Vertical primary: center horizontally
        left = rect.left + (rect.width / 2) - (cardW / 2);
        if (left < 10) left = 10;
        if (left + cardW > vpW - 10) left = vpW - cardW - 10;
        
        if (primaryDir === 'below') {{
            top = rect.bottom + 12;
            if (top + cardH > vpH - 10) top = rect.top - cardH - 12;
        }} else {{
            top = rect.top - cardH - 12;
            if (top < 10) top = rect.bottom + 12;
        }}
    }} else {{
        // Horizontal primary: center vertically
        top = rect.top + (rect.height / 2) - (cardH / 2);
        if (top < 10) top = 10;
        if (top + cardH > vpH - 10) top = vpH - cardH - 10;
        
        if (primaryDir === 'left') {{
            left = rect.left - cardW - 12;
            if (left < 10) left = rect.right + 12;
        }} else {{
            left = rect.right + 12;
            if (left + cardW > vpW - 10) left = rect.left - cardW - 12;
        }}
    }}
    
    // Final bounds check
    left = Math.max(8, Math.min(left, vpW - cardW - 8));
    top = Math.max(8, Math.min(top, vpH - cardH - 8));

    hoverCard.style.left = left + 'px';
    hoverCard.style.top  = top  + 'px';
    hoverCard.classList.add('visible');
}}

function _updateCardContent(html) {{
    // Update card content and reposition if needed to stay in viewport
    clearTimeout(_hoverTimeout);
    
    // Check if content has ticket links (multiple <a> tags with ENG- pattern)
    var tempDiv = document.createElement('div');
    tempDiv.innerHTML = html;
    var ticketLinks = tempDiv.querySelectorAll('a[href*="browse/ENG-"]');
    
    if (ticketLinks.length > 5) {{
        // Add search box for lists with 5+ tickets (semi-transparent background)
        var searchBoxHtml = 
            '<div style="position:sticky;top:0;background:rgba(249,250,251,0.95);padding:8px 0;border-bottom:1px solid #e5e7eb;margin-bottom:8px;z-index:10;backdrop-filter:blur(4px);">'
          + '<input type="text" id="hover-search" placeholder="Search tickets (e.g., ENG-1234)..." '
          + 'style="width:100%;padding:6px 10px;border:1px solid #d1d5db;border-radius:4px;font-size:12px;'
          + 'font-family:inherit;outline:none;background:white;" />'
          + '</div>';
        
        html = searchBoxHtml + '<div id="ticket-list-container">' + html + '</div>';
    }}
    
    hoverCard.innerHTML = html;
    
    // Add search functionality if search box exists
    var searchInput = document.getElementById('hover-search');
    if (searchInput) {{
        searchInput.addEventListener('input', function(e) {{
            var query = e.target.value.toLowerCase().trim();
            var container = document.getElementById('ticket-list-container');
            var links = container.querySelectorAll('a[href*="browse/ENG-"]');
            
            // Remove all previous highlights
            links.forEach(function(link) {{
                link.style.backgroundColor = '';
                link.style.fontWeight = '';
                link.style.padding = '';
            }});
            
            if (!query) return;
            
            var firstMatch = null;
            
            // Highlight matching tickets
            links.forEach(function(link) {{
                var ticketKey = link.textContent.toLowerCase();
                
                if (ticketKey.includes(query)) {{
                    link.style.backgroundColor = '#fef3c7';  // Light yellow highlight
                    link.style.fontWeight = 'bold';
                    link.style.padding = '2px 4px';
                    link.style.borderRadius = '3px';
                    if (!firstMatch) firstMatch = link;
                }}
            }});
            
            // Scroll to first match
            if (firstMatch) {{
                firstMatch.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
            }}
        }});
        
        // Focus search box for immediate typing
        setTimeout(function() {{ searchInput.focus(); }}, 50);
    }}
    
    // Reposition to ensure card stays visible after content change
    var cardH = hoverCard.offsetHeight;
    var vpH = window.innerHeight;
    
    // Get current position
    var currentTop = parseInt(hoverCard.style.top) || 0;
    
    // If card would overflow bottom, shift it up
    if (currentTop + cardH > vpH - 10) {{
        var newTop = vpH - cardH - 10;
        newTop = Math.max(8, newTop);  // Don't go above top edge
        hoverCard.style.top = newTop + 'px';
    }}
}}

function _scheduleHide() {{
    var delay = _clickedCard ? 400 : 120;  // Longer delay for clicked content
    _hoverTimeout = setTimeout(function() {{
        hoverCard.classList.remove('visible');
        _clickedCard = false;  // Reset sticky mode
    }}, delay);
}}

hoverCard.addEventListener('mouseenter', function() {{ 
    clearTimeout(_hoverTimeout); 
}});
hoverCard.addEventListener('mouseleave', function() {{
    // Don't auto-hide if opened via click - only close on click outside
    if (!_clickedCard) _scheduleHide();
}});

// Close clicked cards when clicking outside (but not on other clickable elements)
document.addEventListener('click', function(e) {{
    if (!_clickedCard) return;
    
    // Allow clicks on clickable chart elements to go through
    var isClickableElement = e.target.closest(
        '.lead-time-click-row, .bug-sev-click-row, .blocker-click-row, ' +
        '.team-bal-click-segment, .delivery-click-segment, .delivery-click-pill, ' +
        '.carryover-click-bar, .jira-hover-link, .eng-name-clickable, ' +
        '.bug-exp-click-row, .bug-origin-click-pill, #hover-card'
    );
    
    if (!isClickableElement) {{
        hoverCard.classList.remove('visible');
        _clickedCard = false;
    }}
}});

document.addEventListener('mouseover', function(e) {{
    var link = e.target.closest('.jira-hover-link');
    if (!link) return;
    
    // Don't show hover if we're in clicked mode
    if (_clickedCard) return;
    
    var key      = link.getAttribute('data-key')      || '';
    var summary  = link.getAttribute('data-summary')  || '';
    var status   = link.getAttribute('data-status')   || '';
    var type     = link.getAttribute('data-type')     || '';
    var assignee = link.getAttribute('data-assignee') || '';
    var severity = link.getAttribute('data-severity') || '';
    var sp_v     = link.getAttribute('data-sp')       || '';
    var age      = link.getAttribute('data-age')      || '';
    var html =
        '<span class="hc-key">'     + key     + '</span>'
      + '<span class="hc-summary">' + summary + '</span>'
      + '<div class="hc-fields">'
      +   _hcField('lbl-status',   'Status',   status)
      +   _hcField('lbl-type',     'Type',     type)
      +   _hcField('lbl-assignee', 'Assignee', assignee)
      +   _hcField('lbl-severity', 'Severity', severity)
      +   _hcField('lbl-sp',       'Points',   sp_v ? sp_v + ' SP' : '')
      +   _hcField('lbl-age',      'Age',      age)
      + '</div>'
      + '<span class="hc-footer">&#x2191; Click key to open in Jira</span>';
    _showCard(html, link);
}});
document.addEventListener('mouseout', function(e) {{
    if (e.target.closest('.jira-hover-link')) {{
        if (!_clickedCard) _scheduleHide();
    }}
}});

document.addEventListener('mouseover', function(e) {{
    var pill = e.target.closest('.origin-hover-pill');
    if (!pill) return;
    
    // Don't show hover if we're in clicked mode
    if (_clickedCard) return;
    
    var label   = pill.getAttribute('data-origin-label') || '';
    var tickets = [];
    try {{ tickets = JSON.parse(pill.getAttribute('data-origin-tickets') || '[]'); }} catch(ex) {{}}
    var rows = tickets.map(function(lnk) {{
        var full    = lnk.full || lnk.summary || '';
        var display = full.length > 42 ? full.slice(0,39)+'...' : full;
        return '<div style="display:flex;flex-direction:column;gap:1px;'
             + 'padding:4px 0;border-bottom:1px solid #2d3a52;">'
             + '<a href="' + lnk.url + '" target="_blank" '
             +    'style="font-size:11px;font-weight:700;color:#58a6ff;'
             +    'text-decoration:none;cursor:pointer;">'
             +    lnk.key + '</a>'
             + '<span style="font-size:11px;color:#e6edf3;line-height:1.4;">'
             +    display + '</span>'
             + '</div>';
    }}).join('');
    var hcHtml =
        '<span style="display:block;font-size:11px;font-weight:700;color:#ffa657;'
      +      'text-transform:uppercase;letter-spacing:0.06em;margin-bottom:8px;">'
      +      label + ' bugs (' + tickets.length + ')</span>'
      + '<div style="max-height:240px;overflow-y:auto;padding-right:4px;">'
      + (rows || '<span style="font-size:11px;color:#6e7681;">No open bugs</span>')
      + '</div>'
      + '<span style="display:block;font-size:10px;color:#6e7681;'
      +      'border-top:1px solid #2d3a52;padding-top:7px;margin-top:8px;">'
      +      '&#x2191; Click key to open in Jira</span>';
    _showCard(hcHtml, pill);
}});
document.addEventListener('mouseout', function(e) {{
    if (e.target.closest('.origin-hover-pill')) {{
        if (!_clickedCard) _scheduleHide();
    }}
}});

// ── Bug severity chart hover (for all severity levels) ────────────────
document.addEventListener('mouseover', function(e) {{
    var sevRow = e.target.closest('.bug-sev-hover-row');
    if (!sevRow) return;
    
    // Don't show hover if we're in clicked mode
    if (_clickedCard) return;
    
    var label   = sevRow.getAttribute('data-severity-label') || '';
    var tickets = [];
    try {{ tickets = JSON.parse(sevRow.getAttribute('data-severity-tickets') || '[]'); }} catch(ex) {{}}
    var rows = tickets.map(function(lnk) {{
        var full     = lnk.full || lnk.summary || '';
        var display  = full.length > 42 ? full.slice(0,39)+'...' : full;
        var assignee = lnk.assignee || 'Unassigned';
        var status   = lnk.status || '';
        return '<div style="display:flex;flex-direction:column;gap:2px;'
             + 'padding:4px 0;border-bottom:1px solid #2d3a52;">'
             + '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px;">'
             + '<a href="' + lnk.url + '" target="_blank" '
             +    'style="font-size:11px;font-weight:700;color:#58a6ff;'
             +    'text-decoration:none;cursor:pointer;">'
             +    lnk.key + '</a>'
             + '<span style="font-size:9px;color:#ffa657;white-space:nowrap;">'
             +    assignee + '</span>'
             + '</div>'
             + '<span style="font-size:11px;color:#e6edf3;line-height:1.4;">'
             +    display + '</span>'
             + (status ? '<span style="font-size:9px;color:#2da44e;font-weight:600;">Status: ' + status + '</span>' : '')
             + '</div>';
    }}).join('');
    var hcHtml =
        '<span style="display:block;font-size:11px;font-weight:700;color:#ffa657;'
      +      'text-transform:uppercase;letter-spacing:0.06em;margin-bottom:8px;">'
      +      label + ' bugs (' + tickets.length + ')</span>'
      + '<div style="max-height:240px;overflow-y:auto;padding-right:4px;">'
      + (rows || '<span style="font-size:11px;color:#6e7681;">No open bugs</span>')
      + '</div>'
      + '<span style="display:block;font-size:10px;color:#6e7681;'
      +      'border-top:1px solid #2d3a52;padding-top:7px;margin-top:8px;">'
      +      '&#x2191; Click key to open in Jira</span>';
    _showCard(hcHtml, sevRow);
}});
document.addEventListener('mouseout', function(e) {{
    if (e.target.closest('.bug-sev-hover-row')) {{
        if (!_clickedCard) _scheduleHide();
    }}
}});

// ── Blockers chart hover (for both blocker types) ──────────────────────
document.addEventListener('mouseover', function(e) {{
    var blkRow = e.target.closest('.blocker-hover-row');
    if (!blkRow) return;
    
    // Don't show hover if we're in clicked mode
    if (_clickedCard) return;
    
    var label   = blkRow.getAttribute('data-blocker-label') || '';
    var tickets = [];
    try {{ tickets = JSON.parse(blkRow.getAttribute('data-blocker-tickets') || '[]'); }} catch(ex) {{}}
    var rows = tickets.map(function(lnk) {{
        var full     = lnk.full || lnk.summary || '';
        var display  = full.length > 42 ? full.slice(0,39)+'...' : full;
        var assignee = lnk.assignee || 'Unassigned';
        return '<div style="display:flex;flex-direction:column;gap:1px;'
             + 'padding:4px 0;border-bottom:1px solid #2d3a52;">'
             + '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px;">'
             + '<a href="' + lnk.url + '" target="_blank" '
             +    'style="font-size:11px;font-weight:700;color:#58a6ff;'
             +    'text-decoration:none;cursor:pointer;">'
             +    lnk.key + '</a>'
             + '<span style="font-size:9px;color:#ffa657;white-space:nowrap;">'
             +    assignee + '</span>'
             + '</div>'
             + '<span style="font-size:11px;color:#e6edf3;line-height:1.4;">'
             +    display + '</span>'
             + '</div>';
    }}).join('');
    var hcHtml =
        '<span style="display:block;font-size:11px;font-weight:700;color:#ffa657;'
      +      'text-transform:uppercase;letter-spacing:0.06em;margin-bottom:8px;">'
      +      label + ' (' + tickets.length + ')</span>'
      + '<div style="max-height:240px;overflow-y:auto;padding-right:4px;">'
      + (rows || '<span style="font-size:11px;color:#6e7681;">No blockers</span>')
      + '</div>'
      + '<span style="display:block;font-size:10px;color:#6e7681;'
      +      'border-top:1px solid #2d3a52;padding-top:7px;margin-top:8px;">'
      +      '&#x2191; Click key to open in Jira</span>';
    _showCard(hcHtml, blkRow);
}});
document.addEventListener('mouseout', function(e) {{
    if (e.target.closest('.blocker-hover-row')) {{
        if (!_clickedCard) _scheduleHide();
    }}
}});

// ── Team balance chart hover (segments and pills) ──────────────────────
document.addEventListener('mouseover', function(e) {{
    var target = e.target.closest('.team-bal-hover-segment, .team-bal-hover-pill');
    if (!target) return;
    
    // Don't show hover if we're in clicked mode
    if (_clickedCard) return;
    
    var label     = target.getAttribute('data-tier-label') || '';
    var engineers = [];
    try {{ engineers = JSON.parse(target.getAttribute('data-tier-engineers') || '[]'); }} catch(ex) {{}}
    
    var rows = engineers.map(function(eng) {{
        var safeTickets = JSON.stringify(eng.tickets || []).replace(/"/g, '&quot;');
        return '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:12px;'
             + 'padding:5px 0;border-bottom:1px solid #2d3a52;">'
             + '<span class="eng-name-clickable" data-eng-name="' + eng.name + '" '
             +   'data-eng-sp="' + eng.committed_sp + '" data-eng-tickets="' + safeTickets + '" '
             +   'style="font-size:11px;color:#58a6ff;overflow:hidden;text-overflow:ellipsis;'
             +   'cursor:pointer;text-decoration:underline;">'
             +    eng.name + '</span>'
             + '<span style="font-size:11px;font-weight:700;color:#ffa657;white-space:nowrap;">'
             +    eng.committed_sp + ' SP</span>'
             + '</div>';
    }}).join('');
    
    var hcHtml =
        '<span style="display:block;font-size:11px;font-weight:700;color:#ffa657;'
      +      'text-transform:uppercase;letter-spacing:0.06em;margin-bottom:8px;">'
      +      label + ' (' + engineers.length + ')</span>'
      + '<div style="max-height:240px;overflow-y:auto;padding-right:4px;">'
      + (rows || '<span style="font-size:11px;color:#6e7681;">No engineers</span>')
      + '</div>'
      + '<span style="display:block;font-size:9px;color:#6e7681;font-style:italic;'
      +      'margin-top:6px;padding-top:6px;border-top:1px solid #2d3a52;">'
      +      '&#x2192; Click engineer name to see their tickets</span>';
    _showCard(hcHtml, target);
}});
document.addEventListener('mouseout', function(e) {{
    if (e.target.closest('.team-bal-hover-segment, .team-bal-hover-pill')) {{
        // CRITICAL FIX: Give user 300ms to move from segment to hover card
        // Otherwise card disappears before they can click it
        if (!_clickedCard) {{
            _hoverTimeout = setTimeout(function() {{
                // Only hide if mouse is NOT over the hover card
                if (!hoverCard.matches(':hover')) {{
                    hoverCard.classList.remove('visible');
                }}
            }}, 300);  // 300ms delay to reach card
        }}
    }}
}});

// ── Delivery chart hover (segments and pills) ──────────────────────────
document.addEventListener('mouseover', function(e) {{
    var target = e.target.closest('.delivery-hover-segment, .delivery-hover-pill');
    if (!target) return;
    
    // Don't show hover if we're in clicked mode
    if (_clickedCard) return;
    
    var label = target.getAttribute('data-delivery-label') || '';
    var pct   = parseFloat(target.getAttribute('data-delivery-pct') || '0');
    var sp    = parseFloat(target.getAttribute('data-delivery-sp') || '0');
    
    // Add context to Gap label
    var displayLabel = label === 'Gap' ? 'Gap (Behind Pace)' : label;
    
    var description = '';
    if (label === 'Done') {{
        description = 'Story points completed';
    }} else if (label === 'Gap') {{
        description = 'Gap from expected pace';
    }} else if (label === 'Remaining') {{
        description = 'Work not yet due';
    }}
    
    var hcHtml =
        '<span style="display:block;font-size:11px;font-weight:700;color:#ffa657;'
      +      'text-transform:uppercase;letter-spacing:0.06em;margin-bottom:8px;">'
      +      displayLabel + '</span>'
      + '<div style="padding:8px 0;">'
      + '<div style="display:flex;justify-content:space-between;align-items:baseline;margin-bottom:4px;">'
      + '<span style="font-size:11px;color:#e6edf3;">Percentage:</span>'
      + '<span style="font-size:12px;font-weight:700;color:#79c0ff;">' + pct.toFixed(1) + '%</span>'
      + '</div>'
      + '<div style="display:flex;justify-content:space-between;align-items:baseline;margin-bottom:4px;">'
      + '<span style="font-size:11px;color:#e6edf3;">Story Points:</span>'
      + '<span style="font-size:12px;font-weight:700;color:#79c0ff;">' + sp.toFixed(1) + ' SP</span>'
      + '</div>'
      + '</div>'
      + '<span style="display:block;font-size:10px;color:#6e7681;font-style:italic;'
      +      'border-top:1px solid #2d3a52;padding-top:6px;margin-top:4px;">'
      +      description + '</span>'
      + '<span style="display:block;font-size:9px;color:#6e7681;font-style:italic;'
      +      'margin-top:6px;">'
      +      '&#x2192; Click to see tickets</span>';
    _showCard(hcHtml, target);
}});
document.addEventListener('mouseout', function(e) {{
    if (e.target.closest('.delivery-hover-segment, .delivery-hover-pill')) {{
        if (!_clickedCard) _scheduleHide();
    }}
}});

// ── Delivery segment/pill click to show tickets ────────────────────────
document.addEventListener('click', function(e) {{
    var target = e.target.closest('.delivery-click-segment, .delivery-click-pill');
    if (!target) return;
    
    e.stopPropagation();
    clearTimeout(_hoverTimeout);
    _clickedCard = true;
    
    var label   = target.getAttribute('data-delivery-label') || '';
    var sp      = target.getAttribute('data-delivery-sp') || '0';
    var tickets = [];
    try {{ tickets = JSON.parse(target.getAttribute('data-delivery-tickets') || '[]'); }} catch(ex) {{}}
    
    // Add context to Gap label
    var displayLabel = label === 'Gap' ? 'Gap (Behind Pace)' : label;
    
    var ticketRows = tickets.map(function(tkt) {{
        var full    = tkt.full || tkt.summary || '';
        var display = full.length > 50 ? full.slice(0,47)+'...' : full;
        var spLabel = tkt.sp ? tkt.sp + ' SP' : '';
        var statusColor = '#7ee787';  // default green
        
        return '<div style="display:flex;flex-direction:column;gap:2px;'
             + 'padding:5px 0;border-bottom:1px solid #2d3a52;">'
             + '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px;">'
             + '<a href="' + tkt.url + '" target="_blank" '
             +    'style="font-size:11px;font-weight:700;color:#58a6ff;'
             +    'text-decoration:none;white-space:nowrap;">'
             +    tkt.key + '</a>'
             + '<span style="font-size:10px;color:#ffa657;white-space:nowrap;">' + spLabel + '</span>'
             + '</div>'
             + '<span style="font-size:10px;color:#e6edf3;line-height:1.4;">' + display + '</span>'
             + '<span style="font-size:9px;color:' + statusColor + ';">' + tkt.status + '</span>'
             + '</div>';
    }}).join('');
    
    var hcHtml =
        '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:12px;'
      +      'margin-bottom:8px;padding-bottom:8px;border-bottom:1px solid #2d3a52;">'
      + '<span style="font-size:12px;font-weight:700;color:#ffa657;">' + displayLabel + '</span>'
      + '<span style="font-size:11px;font-weight:700;color:#79c0ff;">' + sp + ' SP</span>'
      + '</div>'
      + '<div style="max-height:280px;overflow-y:auto;padding-right:4px;">'
      + (ticketRows || '<span style="font-size:11px;color:#6e7681;">No tickets</span>')
      + '</div>'
      + '<span style="display:block;font-size:9px;color:#6e7681;font-style:italic;'
      +      'margin-top:6px;padding-top:6px;border-top:1px solid #2d3a52;">'
      +      tickets.length + ' ticket' + (tickets.length !== 1 ? 's' : '') 
      +      ' \u2014 Click key to open in Jira</span>';
    
    _updateCardContent(hcHtml);
}});

// ── Sprint Carryover bar hover ──────────────────────────────────────────
document.addEventListener('mouseover', function(e) {{
    var bar = e.target.closest('.carryover-hover-bar');
    if (!bar) return;
    
    // Don't show hover if we're in clicked mode
    if (_clickedCard) return;
    
    var label  = bar.getAttribute('data-carryover-label') || '';
    var count  = parseInt(bar.getAttribute('data-carryover-count') || '0');
    var sp     = parseFloat(bar.getAttribute('data-carryover-sp') || '0');
    
    var description = '';
    if (label === 'New') {{
        description = 'Tickets new to this sprint';
    }} else if (label === '+1') {{
        description = 'Carried over from 1 sprint ago';
    }} else if (label === '+2') {{
        description = 'Carried over from 2 sprints ago';
    }} else if (label === '+3') {{
        description = 'Carried over from 3 sprints ago';
    }} else if (label === '+4 or more') {{
        description = 'Carried over from 4+ sprints ago';
    }}
    
    var hcHtml =
        '<span style="display:block;font-size:11px;font-weight:700;color:#ffa657;'
      +      'text-transform:uppercase;letter-spacing:0.06em;margin-bottom:8px;">'
      +      label + '</span>'
      + '<div style="padding:8px 0;">'
      + '<div style="display:flex;justify-content:space-between;align-items:baseline;margin-bottom:4px;">'
      + '<span style="font-size:11px;color:#e6edf3;">Ticket Count:</span>'
      + '<span style="font-size:12px;font-weight:700;color:#79c0ff;">' + count + '</span>'
      + '</div>'
      + '<div style="display:flex;justify-content:space-between;align-items:baseline;margin-bottom:4px;">'
      + '<span style="font-size:11px;color:#e6edf3;">Story Points:</span>'
      + '<span style="font-size:12px;font-weight:700;color:#79c0ff;">' + sp.toFixed(1) + ' SP</span>'
      + '</div>'
      + '</div>'
      + '<span style="display:block;font-size:10px;color:#6e7681;font-style:italic;'
      +      'border-top:1px solid #2d3a52;padding-top:6px;margin-top:4px;">'
      +      description + '</span>'
      + '<span style="display:block;font-size:9px;color:#6e7681;font-style:italic;'
      +      'margin-top:6px;">'
      +      '&#x2192; Click to see tickets</span>';
    _showCard(hcHtml, bar);
}});
document.addEventListener('mouseout', function(e) {{
    if (e.target.closest('.carryover-hover-bar')) {{
        if (!_clickedCard) _scheduleHide();
    }}
}});

// ── Sprint Carryover bar click to show tickets ──────────────────────────
document.addEventListener('click', function(e) {{
    var bar = e.target.closest('.carryover-click-bar');
    if (!bar) return;
    
    e.stopPropagation();
    clearTimeout(_hoverTimeout);
    _clickedCard = true;
    
    var label   = bar.getAttribute('data-carryover-label') || '';
    var count   = parseInt(bar.getAttribute('data-carryover-count') || '0');
    var sp      = parseFloat(bar.getAttribute('data-carryover-sp') || '0');
    var tickets = [];
    try {{ tickets = JSON.parse(bar.getAttribute('data-carryover-tickets') || '[]'); }} catch(ex) {{}}
    
    var ticketRows = tickets.map(function(tkt) {{
        var full    = tkt.full || tkt.summary || '';
        var display = full.length > 50 ? full.slice(0,47)+'...' : full;
        var spLabel = tkt.sp ? tkt.sp + ' SP' : '';
        var statusColor = '#7ee787';  // default green
        
        return '<div style="display:flex;flex-direction:column;gap:2px;'
             + 'padding:5px 0;border-bottom:1px solid #2d3a52;">'
             + '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px;">'
             + '<a href="' + tkt.url + '" target="_blank" '
             +    'style="font-size:11px;font-weight:700;color:#58a6ff;'
             +    'text-decoration:none;white-space:nowrap;">'
             +    tkt.key + '</a>'
             + '<span style="font-size:10px;color:#ffa657;white-space:nowrap;">' + spLabel + '</span>'
             + '</div>'
             + '<span style="font-size:10px;color:#e6edf3;line-height:1.4;">' + display + '</span>'
             + '<span style="font-size:9px;color:' + statusColor + ';">' + tkt.status + '</span>'
             + '</div>';
    }}).join('');
    
    var description = '';
    if (label === 'New') {{
        description = 'New to this sprint';
    }} else if (label === '+1') {{
        description = 'Carried over from 1 sprint ago';
    }} else if (label === '+2') {{
        description = 'Carried over from 2 sprints ago';
    }} else if (label === '+3') {{
        description = 'Carried over from 3 sprints ago';
    }} else if (label === '+4 or more') {{
        description = 'Carried over from 4+ sprints ago';
    }}
    
    var hcHtml =
        '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:12px;'
      +      'margin-bottom:8px;padding-bottom:8px;border-bottom:1px solid #2d3a52;">'
      + '<span style="font-size:12px;font-weight:700;color:#ffa657;">' + label + ' (' + count + ' tickets)</span>'
      + '<span style="font-size:11px;font-weight:700;color:#79c0ff;">' + sp.toFixed(1) + ' SP</span>'
      + '</div>'
      + '<div style="max-height:280px;overflow-y:auto;padding-right:4px;">'
      + (ticketRows || '<span style="font-size:11px;color:#6e7681;">No tickets</span>')
      + '</div>'
      + '<span style="display:block;font-size:9px;color:#6e7681;font-style:italic;'
      +      'margin-top:6px;padding-top:6px;border-top:1px solid #2d3a52;">'
      +      description + ' \u2014 Click key to open in Jira</span>';
    
    _updateCardContent(hcHtml);
}});

// ── Bug Exposure severity row HOVER to show pop-out ─────────────────────
document.addEventListener('mouseover', function(e) {{
    var rowEl = e.target.closest('.bug-exp-hover-row');
    if (!rowEl) return;
    if (_clickedCard) return;  // Don't override sticky mode
    
    var severity = rowEl.getAttribute('data-severity') || '';
    var proj     = rowEl.getAttribute('data-proj') || '';
    var tickets  = [];
    try {{ tickets = JSON.parse(rowEl.getAttribute('data-tickets') || '[]'); }} catch(ex) {{}}
    
    // Show ALL tickets with scroll
    var ticketRows = tickets.map(function(tkt) {{
        var full    = tkt.full || tkt.summary || '';
        var display = full.length > 42 ? full.slice(0,39)+'...' : full;
        display = _escapeHtml(display);  // Escape HTML entities
        
        return '<div style="display:flex;flex-direction:column;gap:2px;'
             + 'padding:4px 0;border-bottom:1px solid #2d3a52;">'
             + '<a href="' + tkt.url + '" target="_blank" '
             +    'class="jira-hover-link"'
             +    ' data-key="' + (tkt.key || '') + '"'
             +    ' data-summary="' + _escapeHtml(tkt.full || '') + '"'
             +    ' data-status="' + (tkt.status || '') + '"'
             +    ' data-type="' + (tkt.type || '') + '"'
             +    ' data-assignee="' + (tkt.assignee || '') + '"'
             +    ' data-severity="' + (tkt.severity || '') + '"'
             +    ' data-sp="' + (tkt.sp || '') + '"'
             +    ' style="font-size:11px;font-weight:700;color:#58a6ff;'
             +    'text-decoration:none;cursor:pointer;">'
             +    tkt.key + '</a>'
             + '<span style="font-size:11px;color:#e6edf3;line-height:1.4;">' + display + '</span>'
             + '</div>';
    }}).join('');
    
    var hcHtml =
        '<span style="display:block;font-size:11px;font-weight:700;color:#ffa657;'
      +      'text-transform:uppercase;letter-spacing:0.06em;margin-bottom:8px;">'
      +      proj + ' \u2014 ' + severity + ' (' + tickets.length + ')</span>'
      + '<div style="max-height:400px;overflow-y:auto;padding-right:4px;">'
      + (ticketRows || '<span style="font-size:11px;color:#6e7681;">No tickets</span>')
      + '</div>'
      + '<span style="display:block;font-size:10px;color:#6e7681;'
      +      'border-top:1px solid #2d3a52;padding-top:7px;margin-top:8px;">'
      +      '&#x2191; Click key to open in Jira</span>';
    
    _showCard(hcHtml, rowEl);
}});
document.addEventListener('mouseout', function(e) {{
    if (e.target.closest('.bug-exp-hover-row')) {{
        if (!_clickedCard) _scheduleHide();
    }}
}});

// ── Bug Exposure severity row click to show top tickets ──────────────────
document.addEventListener('click', function(e) {{
    var rowEl = e.target.closest('.bug-exp-click-row');
    if (!rowEl) return;
    
    e.stopPropagation();
    clearTimeout(_hoverTimeout);
    _clickedCard = true;
    
    var severity = rowEl.getAttribute('data-severity') || '';
    var proj     = rowEl.getAttribute('data-proj') || '';
    var tickets  = [];
    try {{ tickets = JSON.parse(rowEl.getAttribute('data-tickets') || '[]'); }} catch(ex) {{}}
    
    // Show ALL tickets with scroll
    var ticketRows = tickets.map(function(tkt) {{
        var full    = tkt.full || tkt.summary || '';
        var display = full.length > 50 ? full.slice(0,47)+'...' : full;
        display = _escapeHtml(display);  // Escape HTML entities
        var spLabel = tkt.sp ? tkt.sp + ' SP' : '0';
        var statusColor = '#7ee787';
        
        return '<div style="display:flex;flex-direction:column;gap:2px;'
             + 'padding:5px 0;border-bottom:1px solid #2d3a52;">'
             + '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px;">'
             + '<a href="' + tkt.url + '" target="_blank" '
             +    'class="jira-hover-link"'
             +    ' data-key="' + (tkt.key || '') + '"'
             +    ' data-summary="' + _escapeHtml(tkt.full || '') + '"'
             +    ' data-status="' + (tkt.status || '') + '"'
             +    ' data-type="' + (tkt.type || '') + '"'
             +    ' data-assignee="' + (tkt.assignee || '') + '"'
             +    ' data-severity="' + (tkt.severity || '') + '"'
             +    ' data-sp="' + (tkt.sp || '') + '"'
             +    ' style="font-size:11px;font-weight:700;color:#58a6ff;'
             +    'text-decoration:none;white-space:nowrap;cursor:pointer;">'
             +    tkt.key + '</a>'
             + '<span style="font-size:10px;color:#ffa657;white-space:nowrap;">' + spLabel + '</span>'
             + '</div>'
             + '<span style="font-size:10px;color:#e6edf3;line-height:1.4;">' + display + '</span>'
             + '<div style="display:flex;gap:8px;align-items:center;">'
             + '<span style="font-size:9px;color:#ffa657;">' + (tkt.assignee || 'Unassigned') + '</span>'
             + '<span style="font-size:9px;color:' + statusColor + ';">' + (tkt.status || '') + '</span>'
             + '</div>'
             + '</div>';
    }}).join('');
    
    var hcHtml =
        '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:12px;'
      +      'margin-bottom:8px;padding-bottom:8px;border-top:1px solid #2d3a52;">'
      + '<span style="font-size:12px;font-weight:700;color:#ffa657;">' + proj + ' \u2014 ' + severity + '</span>'
      + '<span style="font-size:11px;font-weight:700;color:#79c0ff;">' + tickets.length + ' open</span>'
      + '</div>'
      + '<div style="max-height:400px;overflow-y:auto;padding-right:4px;">'
      + (ticketRows || '<span style="font-size:11px;color:#6e7681;">No tickets</span>')
      + '</div>'
      + '<span style="display:block;font-size:9px;color:#6e7681;font-style:italic;'
      +      'margin-top:6px;padding-top:6px;border-top:1px solid #2d3a52;">'
      +      tickets.length + ' total \u2014 Click key to open in Jira</span>';
    
    _updateCardContent(hcHtml);
}});

// ── Bug Exposure origin pill HOVER to show pop-out ───────────────────────
document.addEventListener('mouseover', function(e) {{
    var pill = e.target.closest('.bug-origin-hover-pill');
    if (!pill) return;
    if (_clickedCard) return;  // Don't override sticky mode
    
    var label   = pill.getAttribute('data-origin-label') || '';
    var proj    = pill.getAttribute('data-origin-proj') || '';
    var tickets = [];
    try {{ tickets = JSON.parse(pill.getAttribute('data-origin-tickets') || '[]'); }} catch(ex) {{}}
    
    var ticketRows = tickets.map(function(tkt) {{
        var full    = tkt.full || tkt.summary || '';
        var display = full.length > 42 ? full.slice(0,39)+'...' : full;
        display = _escapeHtml(display);  // Escape HTML entities
        
        return '<div style="display:flex;flex-direction:column;gap:2px;'
             + 'padding:4px 0;border-bottom:1px solid #2d3a52;">'
             + '<a href="' + tkt.url + '" target="_blank" '
             +    'class="jira-hover-link"'
             +    ' data-key="' + (tkt.key || '') + '"'
             +    ' data-summary="' + _escapeHtml(tkt.full || '') + '"'
             +    ' style="font-size:11px;font-weight:700;color:#58a6ff;'
             +    'text-decoration:none;cursor:pointer;">'
             +    tkt.key + '</a>'
             + '<span style="font-size:11px;color:#e6edf3;line-height:1.4;">' + display + '</span>'
             + '</div>';
    }}).join('');
    
    var hcHtml =
        '<span style="display:block;font-size:11px;font-weight:700;color:#ffa657;'
      +      'text-transform:uppercase;letter-spacing:0.06em;margin-bottom:8px;">'
      +      proj + ' \u2014 ' + label + ' bugs (' + tickets.length + ')</span>'
      + '<div style="max-height:400px;overflow-y:auto;padding-right:4px;">'
      + (ticketRows || '<span style="font-size:11px;color:#6e7681;">No bugs</span>')
      + '</div>'
      + '<span style="display:block;font-size:10px;color:#6e7681;'
      +      'border-top:1px solid #2d3a52;padding-top:7px;margin-top:8px;">'
      +      '&#x2191; Click key to open in Jira</span>';
    
    _showCard(hcHtml, pill);
}});
document.addEventListener('mouseout', function(e) {{
    if (e.target.closest('.bug-origin-hover-pill')) {{
        if (!_clickedCard) _scheduleHide();
    }}
}});

// ── Bug Exposure origin pill click to show tickets ───────────────────────
document.addEventListener('click', function(e) {{
    var pill = e.target.closest('.bug-origin-click-pill');
    if (!pill) return;
    
    e.stopPropagation();
    clearTimeout(_hoverTimeout);
    _clickedCard = true;
    
    var label   = pill.getAttribute('data-origin-label') || '';
    var proj    = pill.getAttribute('data-origin-proj') || '';
    var tickets = [];
    try {{ tickets = JSON.parse(pill.getAttribute('data-origin-tickets') || '[]'); }} catch(ex) {{}}
    
    var ticketRows = tickets.map(function(tkt) {{
        var full    = tkt.full || tkt.summary || '';
        var display = full.length > 50 ? full.slice(0,47)+'...' : full;
        display = _escapeHtml(display);  // Escape HTML entities
        
        return '<div style="display:flex;flex-direction:column;gap:2px;'
             + 'padding:5px 0;border-bottom:1px solid #2d3a52;">'
             + '<a href="' + tkt.url + '" target="_blank" '
             +    'class="jira-hover-link"'
             +    ' data-key="' + (tkt.key || '') + '"'
             +    ' data-summary="' + _escapeHtml(tkt.full || '') + '"'
             +    ' data-status="' + (tkt.status || '') + '"'
             +    ' data-type="' + (tkt.type || '') + '"'
             +    ' data-assignee="' + (tkt.assignee || '') + '"'
             +    ' data-severity="' + (tkt.severity || '') + '"'
             +    ' data-sp="' + (tkt.sp || '') + '"'
             +    ' style="font-size:11px;font-weight:700;color:#58a6ff;'
             +    'text-decoration:none;cursor:pointer;">'
             +    tkt.key + '</a>'
             + '<span style="font-size:10px;color:#e6edf3;line-height:1.4;">' + display + '</span>'
             + '</div>';
    }}).join('');
    
    var hcHtml =
        '<span style="display:block;font-size:11px;font-weight:700;color:#ffa657;'
      +      'text-transform:uppercase;letter-spacing:0.06em;margin-bottom:8px;">'
      +      proj + ' \u2014 ' + label + ' bugs (' + tickets.length + ')</span>'
      + '<div style="max-height:400px;overflow-y:auto;padding-right:4px;">'
      + (ticketRows || '<span style="font-size:11px;color:#6e7681;">No open bugs</span>')
      + '</div>'
      + '<span style="display:block;font-size:9px;color:#6e7681;font-style:italic;'
      +      'margin-top:6px;padding-top:6px;border-top:1px solid #2d3a52;">'
      +      'Click key to open in Jira</span>';
    
    _updateCardContent(hcHtml);
}});

// ── Lead Time chart hover ───────────────────────────────────────────────
document.addEventListener('mouseover', function(e) {{
    var leadRow = e.target.closest('.lead-time-hover-row');
    if (!leadRow) return;
    
    // Don't show hover if we're in clicked mode
    if (_clickedCard) return;
    
    var leadInfo = {{}};
    try {{ leadInfo = JSON.parse(leadRow.getAttribute('data-lead-info') || '{{}}'); }} catch(ex) {{}}
    
    var label = leadInfo.label || '';
    var avgDays = (leadInfo.avgDays || 0).toFixed(1);
    var count = leadInfo.count || 0;
    var slowest = leadInfo.slowest || [];
    
    var slowestRow = '';
    if (slowest.length > 0 && slowest[0].key) {{
        var topSlowest = slowest[0];
        var slowFull = topSlowest.full || topSlowest.summary || '';
        var slowDisplay = slowFull.length > 45 ? slowFull.slice(0,42)+'...' : slowFull;
        var slowDays = topSlowest.age_days || 0;
        var slowAssignee = topSlowest.assignee || 'Unassigned';
        var slowStatus = topSlowest.status || '';
        slowestRow = '<div style="margin-top:8px;padding-top:8px;border-top:1px solid #2d3a52;">'
                   + '<div style="font-size:10px;color:#8b949e;margin-bottom:4px;">#1 Slowest:</div>'
                   + '<div style="display:flex;flex-direction:column;gap:2px;">'
                   + '<a href="' + topSlowest.url + '" target="_blank" '
                   +    'style="font-size:11px;font-weight:700;color:#58a6ff;'
                   +    'text-decoration:none;cursor:pointer;">'
                   +    topSlowest.key + '</a>'
                   + '<span style="font-size:10px;color:#e6edf3;line-height:1.4;">'
                   +    slowDisplay + '</span>'
                   + '<div style="display:flex;gap:10px;font-size:9px;margin-top:2px;">'
                   + '<span style="color:#ffa657;font-weight:600;">' + slowDays + ' days</span>'
                   + '<span style="color:#8b949e;">•</span>'
                   + '<span style="color:#ffa657;">' + slowAssignee + '</span>'
                   + (slowStatus ? '<span style="color:#8b949e;">•</span><span style="color:#2da44e;font-weight:600;">' + slowStatus + '</span>' : '')
                   + '</div>'
                   + '</div>'
                   + '</div>';
    }}
    
    var hcHtml =
        '<span style="display:block;font-size:11px;font-weight:700;color:#ffa657;'
      +      'text-transform:uppercase;letter-spacing:0.06em;margin-bottom:8px;">'
      +      label + ' Lead Time</span>'
      + '<div style="display:flex;justify-content:space-between;gap:16px;'
      +      'font-size:11px;line-height:1.6;">'
      + '<div><span style="color:#8b949e;">Average:</span> <strong style="color:#e6edf3;">' + avgDays + ' days</strong></div>'
      + '<div><span style="color:#8b949e;">Count:</span> <strong style="color:#e6edf3;">' + count + '</strong></div>'
      + '</div>'
      + slowestRow
      + '<span style="display:block;font-size:9px;color:#6e7681;'
      +      'border-top:1px solid #2d3a52;padding-top:6px;margin-top:8px;font-style:italic;">'
      +      'Click bar to see top ' + Math.min(slowest.length, 5) + ' slowest tickets</span>';
    _showCard(hcHtml, leadRow);
}});
document.addEventListener('mouseout', function(e) {{
    if (e.target.closest('.lead-time-hover-row')) {{
        // Don't auto-hide if card was opened via click (sticky mode)
        if (!_clickedCard) _scheduleHide();
    }}
}});

// ── Lead Time chart click to show slowest tickets ───────────────────────
document.addEventListener('click', function(e) {{
    var leadRow = e.target.closest('.lead-time-click-row');
    if (!leadRow) return;
    
    e.stopPropagation();
    clearTimeout(_hoverTimeout);
    _clickedCard = true;
    
    var leadInfo = {{}};
    try {{ leadInfo = JSON.parse(leadRow.getAttribute('data-lead-info') || '{{}}'); }} catch(ex) {{}}
    
    var label = leadInfo.label || '';
    var avgDays = (leadInfo.avgDays || 0).toFixed(1);
    var count = leadInfo.count || 0;
    var slowest = leadInfo.slowest || [];
    
    // Show top 5 slowest tickets with full details
    var ticketRows = slowest.slice(0, 5).map(function(tkt) {{
        var full = tkt.full || tkt.summary || '';
        var display = full.length > 50 ? full.slice(0,47)+'...' : full;
        var assignee = tkt.assignee || 'Unassigned';
        var status = tkt.status || '';
        var type = tkt.type || '';
        var sp = tkt.sp || '0';  // Show 0 instead of empty
        var days = (tkt.age_days || 0);
        var daysStr = typeof days === 'number' ? days.toFixed(1) : days;
        
        return '<div style="display:flex;flex-direction:column;gap:3px;'
             + 'padding:6px 0;border-bottom:1px solid #2d3a52;">'
             // Row 1: Key + Days
             + '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px;">'
             + '<a href="' + tkt.url + '" target="_blank" '
             +    'style="font-size:11px;font-weight:700;color:#58a6ff;'
             +    'text-decoration:none;cursor:pointer;">'
             +    tkt.key + '</a>'
             + '<span style="font-size:10px;color:#f85149;font-weight:600;">' + daysStr + ' days</span>'
             + '</div>'
             // Row 2: Summary
             + '<span style="font-size:10px;color:#e6edf3;line-height:1.4;">'
             +    display + '</span>'
             // Row 3: Metadata - First line (Assignee, Status, SP)
             + '<div style="display:flex;gap:12px;font-size:9px;">'
             + '<span style="color:#ffa657;"><strong>Assignee:</strong> ' + assignee + '</span>'
             + '<span style="color:#2da44e;font-weight:600;"><strong>Status:</strong> ' + status + '</span>'
             + '<span style="color:#79c0ff;"><strong>SP:</strong> ' + sp + '</span>'
             + '</div>'
             // Row 4: Type on its own line
             + '<div style="font-size:9px;">'
             + '<span style="color:#8b949e;"><strong>Type:</strong> ' + type + '</span>'
             + '</div>'
             + '</div>';
    }}).join('');
    
    var hcHtml =
        '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:12px;'
      +      'margin-bottom:8px;padding-bottom:8px;border-top:1px solid #2d3a52;">'
      + '<span style="font-size:12px;font-weight:700;color:#ffa657;text-transform:uppercase;">' 
      +   label + ' \u2014 Top ' + Math.min(slowest.length, 5) + ' Slowest</span>'
      + '<span style="font-size:11px;color:#e6edf3;">Avg: <strong style="color:#ffa657;">' + avgDays + ' days</strong></span>'
      + '</div>'
      + '<div style="max-height:320px;overflow-y:auto;padding-right:4px;">'
      + (ticketRows || '<span style="font-size:11px;color:#6e7681;">No tickets</span>')
      + '</div>'
      + '<span style="display:block;font-size:9px;color:#6e7681;font-style:italic;'
      +      'margin-top:8px;padding-top:6px;border-top:1px solid #2d3a52;">'
      +      'Showing top ' + Math.min(slowest.length, 5) + ' slowest of ' + count + ' in progress \u2014 Click key to open in Jira</span>';
    
    _updateCardContent(hcHtml);
}});

// ── Engineer name click to show tickets ────────────────────────────────
document.addEventListener('click', function(e) {{
    var engName = e.target.closest('.eng-name-clickable');
    if (!engName) return;
    
    e.stopPropagation();  // Prevent other click handlers
    clearTimeout(_hoverTimeout);  // Clear any pending hide
    _clickedCard = true;  // Enable sticky mode (longer hide delay)
    
    var name    = engName.getAttribute('data-eng-name') || '';
    var sp      = engName.getAttribute('data-eng-sp') || '0';
    var tickets = [];
    try {{ tickets = JSON.parse(engName.getAttribute('data-eng-tickets') || '[]'); }} catch(ex) {{}}
    
    var ticketRows = tickets.map(function(tkt) {{
        var full    = tkt.full || tkt.summary || '';
        var display = full.length > 50 ? full.slice(0,47)+'...' : full;
        var spLabel = tkt.sp ? tkt.sp + ' SP' : '';
        var statusColor = '#7ee787';  // default green
        
        return '<div style="display:flex;flex-direction:column;gap:2px;'
             + 'padding:5px 0;border-bottom:1px solid #2d3a52;">'
             + '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px;">'
             + '<a href="' + tkt.url + '" target="_blank" '
             +    'style="font-size:11px;font-weight:700;color:#58a6ff;'
             +    'text-decoration:none;white-space:nowrap;">'
             +    tkt.key + '</a>'
             + '<span style="font-size:10px;color:#ffa657;white-space:nowrap;">' + spLabel + '</span>'
             + '</div>'
             + '<span style="font-size:10px;color:#e6edf3;line-height:1.4;">' + display + '</span>'
             + '<span style="font-size:9px;color:' + statusColor + ';">' + tkt.status + '</span>'
             + '</div>';
    }}).join('');
    
    var hcHtml =
        '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:12px;'
      +      'margin-bottom:8px;padding-bottom:8px;border-bottom:1px solid #2d3a52;">'
      + '<span style="font-size:12px;font-weight:700;color:#ffa657;">' + name + '</span>'
      + '<span style="font-size:11px;font-weight:700;color:#79c0ff;">' + sp + ' SP</span>'
      + '</div>'
      + '<div style="max-height:280px;overflow-y:auto;padding-right:4px;">'
      + (ticketRows || '<span style="font-size:11px;color:#6e7681;">No tickets assigned</span>')
      + '</div>'
      + '<span style="display:block;font-size:9px;color:#6e7681;font-style:italic;'
      +      'margin-top:6px;padding-top:6px;border-top:1px solid #2d3a52;">'
      +      tickets.length + ' ticket' + (tickets.length !== 1 ? 's' : '') + ' assigned'
      +      ' \u2014 Click key to open in Jira</span>';
    
    // Update content in-place without repositioning
    _updateCardContent(hcHtml);
}});

// ── RnD Lead name click to show tickets (in Delivery card) ─────────────
document.addEventListener('click', function(e) {{
    var leadName = e.target.closest('.rnd-lead-hover');
    if (!leadName) return;
    
    e.stopPropagation();
    clearTimeout(_hoverTimeout);
    _clickedCard = true;
    
    var name    = leadName.getAttribute('data-lead-name') || '';
    var sp      = leadName.getAttribute('data-lead-sp') || '0';
    var tickets = [];
    try {{ tickets = JSON.parse(leadName.getAttribute('data-lead-tickets') || '[]'); }} catch(ex) {{}}
    
    var ticketRows = tickets.map(function(tkt) {{
        var full    = tkt.full || tkt.summary || '';
        var display = full.length > 50 ? full.slice(0,47)+'...' : full;
        var spLabel = tkt.sp ? tkt.sp + ' SP' : '';
        var statusColor = '#7ee787';  // default green
        
        return '<div style="display:flex;flex-direction:column;gap:2px;'
             + 'padding:5px 0;border-bottom:1px solid #2d3a52;">'
             + '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px;">'
             + '<a href="' + tkt.url + '" target="_blank" '
             +    'style="font-size:11px;font-weight:700;color:#58a6ff;'
             +    'text-decoration:none;white-space:nowrap;">'
             +    tkt.key + '</a>'
             + '<span style="font-size:10px;color:#ffa657;white-space:nowrap;">' + spLabel + '</span>'
             + '</div>'
             + '<span style="font-size:10px;color:#e6edf3;line-height:1.4;">' + display + '</span>'
             + '<span style="font-size:9px;color:' + statusColor + ';">' + tkt.status + '</span>'
             + '</div>';
    }}).join('');
    
    var hcHtml =
        '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:12px;'
      +      'margin-bottom:8px;padding-bottom:8px;border-top:2px solid #2d3a52;padding-top:8px;">'
      + '<span style="font-size:12px;font-weight:700;color:#ffa657;">RnD Lead: ' + name + '</span>'
      + '<span style="font-size:11px;font-weight:700;color:#79c0ff;">' + sp + ' SP</span>'
      + '</div>'
      + '<div style="max-height:280px;overflow-y:auto;padding-right:4px;">'
      + (ticketRows || '<span style="font-size:11px;color:#6e7681;">No tickets assigned</span>')
      + '</div>'
      + '<span style="display:block;font-size:9px;color:#6e7681;font-style:italic;'
      +      'margin-top:6px;padding-top:6px;border-top:1px solid #2d3a52;">'
      +      tickets.length + ' ticket' + (tickets.length !== 1 ? 's' : '') + ' assigned to this lead'
      +      ' \u2014 Click key to open in Jira</span>';
    
    _showCard(hcHtml, leadName);
}});

document.getElementById('app').addEventListener('click', function(e) {{
    var tog = e.target.closest('.expand-toggle');
    if (!tog) return;
    var panelId = tog.getAttribute('data-panel');
    var lbl     = tog.getAttribute('data-label');
    if (!panelId) return;
    var panel = document.getElementById(panelId);
    if (!panel) return;
    var open = panel.classList.toggle('open');
    tog.textContent = (open ? '\u25BE ' : '\u25B8 ') + lbl;
}});

// ── Chart Picker ──────────────────────────────────────────────────────────
(function() {{
    // Store chart visibility state globally so it persists across renderAll calls
    if (!window.chartPickerState) {{
        window.chartPickerState = {{
            initialized: false,
            selections: {{}}
        }};
    }}
    
    const pickerBtn = document.getElementById('chart-picker-btn');
    const dropdown = document.getElementById('chart-picker-dropdown');
    const allCheckbox = document.getElementById('chart-all');
    const chartToggles = document.querySelectorAll('.chart-toggle');
    
    // Initialize state from checkboxes on first load
    if (!window.chartPickerState.initialized) {{
        chartToggles.forEach(toggle => {{
            const chartIds = toggle.dataset.chartGroup 
                ? toggle.dataset.chartGroup.split(',')
                : [toggle.dataset.chart];
            chartIds.forEach(id => {{
                window.chartPickerState.selections[id] = toggle.checked;
            }});
        }});
        window.chartPickerState.initialized = true;
    }} else {{
        // Restore state from previous selection
        chartToggles.forEach(toggle => {{
            const chartIds = toggle.dataset.chartGroup 
                ? toggle.dataset.chartGroup.split(',')
                : [toggle.dataset.chart];
            // Check if all charts in this group are selected
            const allSelected = chartIds.every(id => window.chartPickerState.selections[id]);
            toggle.checked = allSelected;
        }});
        // Update "All Charts" checkbox
        const allSelected = Array.from(chartToggles).every(t => t.checked);
        allCheckbox.checked = allSelected;
    }}
    
    // Apply current state immediately
    updateChartVisibility();
    updateButtonText();
    
    // Toggle dropdown
    pickerBtn.addEventListener('click', function(e) {{
        e.stopPropagation();
        dropdown.classList.toggle('show');
        pickerBtn.classList.toggle('open');
    }});
    
    // Close dropdown when clicking outside
    document.addEventListener('click', function(e) {{
        if (!dropdown.contains(e.target) && e.target !== pickerBtn) {{
            dropdown.classList.remove('show');
            pickerBtn.classList.remove('open');
        }}
    }});
    
    // Prevent dropdown from closing when clicking inside
    dropdown.addEventListener('click', function(e) {{
        e.stopPropagation();
    }});
    
    // Handle "All Charts" checkbox
    allCheckbox.addEventListener('change', function() {{
        const checked = this.checked;
        chartToggles.forEach(toggle => {{
            toggle.checked = checked;
            // Update state for all charts controlled by this toggle
            const chartIds = toggle.dataset.chartGroup 
                ? toggle.dataset.chartGroup.split(',')
                : [toggle.dataset.chart];
            chartIds.forEach(id => {{
                window.chartPickerState.selections[id] = checked;
            }});
        }});
        updateChartVisibility();
        updateButtonText();
    }});
    
    // Handle individual chart checkboxes
    chartToggles.forEach(toggle => {{
        toggle.addEventListener('change', function() {{
            // Update state for all charts controlled by this toggle
            const chartIds = this.dataset.chartGroup 
                ? this.dataset.chartGroup.split(',')
                : [this.dataset.chart];
            chartIds.forEach(id => {{
                window.chartPickerState.selections[id] = this.checked;
            }});
            
            // Update "All Charts" checkbox state
            const allChecked = Array.from(chartToggles).every(t => t.checked);
            allCheckbox.checked = allChecked;
            
            updateChartVisibility();
            updateButtonText();
        }});
    }});
    
    function updateChartVisibility() {{
        // Apply visibility based on stored state
        Object.keys(window.chartPickerState.selections).forEach(chartId => {{
            const chartElement = document.querySelector(`[data-chart-id="${{chartId}}"]`);
            if (chartElement) {{
                chartElement.style.display = window.chartPickerState.selections[chartId] ? '' : 'none';
            }}
        }});
    }}
    
    // Expose globally so renderAll can restore visibility after DOM update
    window.restoreChartVisibility = updateChartVisibility;
    
    function updateButtonText() {{
        const checkedCount = Array.from(chartToggles).filter(t => t.checked).length;
        const totalCount = chartToggles.length;
        const btnText = pickerBtn.childNodes[2]; // Text node between SVGs
        
        if (checkedCount === 0) {{
            btnText.textContent = ' No Charts ';
        }} else if (checkedCount === totalCount) {{
            btnText.textContent = ' Charts ';
        }} else {{
            btnText.textContent = ` ${{checkedCount}} of ${{totalCount}} `;
        }}
    }}
}})();

// ── Export Report Button ─────────────────────────────────────────────────
document.getElementById('export-report-btn').addEventListener('click', function() {{
    // Hide hover card if visible
    var hoverCard = document.getElementById('jira-hover-card');
    if (hoverCard) {{
        hoverCard.classList.remove('visible');
    }}
    
    // Change button text
    var btn = this;
    var originalText = btn.innerHTML;
    btn.innerHTML = '<svg style="animation: spin 1s linear infinite;" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10" opacity="0.25"/><path d="M12 2a10 10 0 0 1 10 10" stroke-linecap="round"/></svg> Generating...';
    btn.disabled = true;
    
    // Get current filter state for filename
    var filterLabel = document.getElementById('lead-ms-label').textContent.trim();
    var sprintName = data.sprint_name || 'Sprint';
    var filename = 'Sprint_Health_' + sprintName.replace(/[^a-zA-Z0-9]/g, '_') + '_' + filterLabel.replace(/[^a-zA-Z0-9]/g, '_') + '.png';
    
    // Capture the page
    setTimeout(function() {{
        html2canvas(document.body, {{
            scale: 2,  // Higher quality
            backgroundColor: '#f0f2f5',
            logging: false,
            windowWidth: document.body.scrollWidth,
            windowHeight: document.body.scrollHeight,
            onclone: function(clonedDoc) {{
                // Hide the export button in the screenshot
                var clonedBtn = clonedDoc.getElementById('export-report-btn');
                if (clonedBtn) clonedBtn.style.display = 'none';
                
                // Ensure hover card is hidden
                var clonedHoverCard = clonedDoc.getElementById('jira-hover-card');
                if (clonedHoverCard) clonedHoverCard.style.display = 'none';
            }}
        }}).then(function(canvas) {{
            // Convert to blob and download
            canvas.toBlob(function(blob) {{
                var link = document.createElement('a');
                link.href = URL.createObjectURL(blob);
                link.download = filename;
                link.click();
                
                // Restore button
                btn.innerHTML = originalText;
                btn.disabled = false;
            }}, 'image/png', 0.95);
        }}).catch(function(error) {{
            console.error('Export failed:', error);
            alert('Failed to generate report. Please try again.');
            btn.innerHTML = originalText;
            btn.disabled = false;
        }});
    }}, 100);  // Small delay to ensure DOM is settled
}});

// ══════════════════════════════════════════════════════════════════════════
// SPRINT PLANNING TAB - NEW FEATURE
// ══════════════════════════════════════════════════════════════════════════

var planningSelectedTickets = {{}};  // Track selected tickets: key -> {{assignee, sp}}
var planningLeadFilter = null;  // Current lead filter for planning
var planningEngineerFilter = null;  // Current engineer filter for planning
var planningFiltersInitialized = false;  // Guard against re-initialization

function initializePlanningTab() {{
    console.log('[Planning] ═══════════════════════════════════════');
    console.log('[Planning] initializePlanningTab CALLED');
    console.log('[Planning] Call stack:', new Error().stack);
    console.log('[Planning] Current filter at start:', planningLeadFilter);
    console.log('[Planning] ═══════════════════════════════════════');
    
    // CRITICAL FIX: DO NOT reset filter to null!
    // The old approach (planningLeadFilter = null) caused constant filter loss
    // Instead: only restore from sessionStorage, preserve existing filter if no saved state
    
    // Restore lead filter from sessionStorage (takes priority over existing state)
    try {{
        var savedFilter = sessionStorage.getItem('planning_lead_filter_autoreload');
        if (savedFilter) {{
            var restored = JSON.parse(savedFilter);
            if (restored && restored.length > 0) {{
                planningLeadFilter = restored;
                console.log('[Planning] 🔄 Restored filter from sessionStorage:', planningLeadFilter);
            }} else {{
                console.log('[Planning] Saved filter was empty, keeping existing filter');
            }}
        }} else {{
            console.log('[Planning] No saved filter - keeping existing filter:', planningLeadFilter);
        }}
    }} catch(ex) {{
        console.error('[Planning] Error restoring lead filter:', ex);
        console.log('[Planning] Keeping existing filter due to error:', planningLeadFilter);
    }}
    
    // Engineer filter not used in planning
    planningEngineerFilter = null;
    
    // Initialize planning RnD Lead filter (only once)
    if (!planningFiltersInitialized) {{
        initPlanningLeadFilter();
        // Initialize engineer filter
        initPlanningEngineerFilter();
        planningFiltersInitialized = true;
    }}
    
    // CRITICAL: If filter was restored, update UI checkboxes to match
    if (planningLeadFilter && planningLeadFilter.length > 0) {{
        console.log('[Planning] 🔄 Updating UI checkboxes to match restored filter:', planningLeadFilter);
        var checkboxes = document.querySelectorAll('#planning-lead-ms-list input[type="checkbox"]');
        checkboxes.forEach(function(cb) {{
            cb.checked = planningLeadFilter.indexOf(cb.value) !== -1;
        }});
        
        // Update label/badge
        var label = document.getElementById('planning-lead-ms-label');
        var badge = document.getElementById('planning-lead-filter-badge');
        if (label && badge) {{
            if (planningLeadFilter.length === 1) {{
                label.textContent = planningLeadFilter[0];
                badge.textContent = planningLeadFilter[0];
                badge.className = 'lead-filter-badge single';
            }} else {{
                label.textContent = planningLeadFilter.length + ' leads';
                badge.textContent = planningLeadFilter.length + ' leads';
                badge.className = 'lead-filter-badge multiple';
            }}
        }}
        console.log('[Planning] ✅ UI updated to match restored filter');
    }}
    
    // Restore selected tickets from before reload
    try {{
        var saved = sessionStorage.getItem('planning_selected_tickets');
        if (saved) {{
            planningSelectedTickets = JSON.parse(saved);
        }}
    }} catch(ex) {{
        console.error('Error restoring planning tickets:', ex);
        planningSelectedTickets = {{}};
    }}
    
    // Auto-select Current Sprint tickets by default (user can uncheck if not rolling over)
    var rawData = data.planning_data || createMockPlanningData();
    if (rawData && rawData.current_sprint_open) {{
        rawData.current_sprint_open.forEach(function(ticket) {{
            // Only auto-select if not already in saved selections (don't override user's unchecks)
            if (planningSelectedTickets[ticket.key] === undefined && ticket.assignee) {{
                planningSelectedTickets[ticket.key] = {{ assignee: ticket.assignee, sp: ticket.sp }};
            }}
        }});
        console.log('[Planning] Auto-selected', Object.keys(planningSelectedTickets).length, 'Current Sprint tickets by default');
    }}
    
    // Check if planning data exists in payload
    var planningData = data.planning_data || null;
    
    if (!planningData) {{
        // Use mock data for demonstration
        planningData = createMockPlanningData();
    }}
    
    renderPlanningView(planningData);
}}

function initPlanningLeadFilter() {{
    try {{
        console.log('[Planning] ========== initPlanningLeadFilter CALLED ==========');
        console.log('[Planning] Call stack:', new Error().stack);
        
        var planningMsTrigger = document.getElementById('planning-lead-ms-trigger');
        var planningMsPanel = document.getElementById('planning-lead-ms-panel');
        var planningMsLabel = document.getElementById('planning-lead-ms-label');
        var planningMsListEl = document.getElementById('planning-lead-ms-list');
        var planningLeadBadge = document.getElementById('planning-lead-filter-badge');
        
        if (!planningMsTrigger || !planningMsPanel || !planningMsListEl) {{
            console.error('[Planning] Lead filter elements not found!');
            console.error('[Planning] Trigger:', !!planningMsTrigger, 'Panel:', !!planningMsPanel, 'List:', !!planningMsListEl);
            return;
        }}
        
        // Safety check: ensure leadNames exists and has data
        if (typeof leadNames === 'undefined' || !leadNames || leadNames.length === 0) {{
            console.error('[Planning] ❌ CRITICAL: leadNames not available!');
            console.error('[Planning] typeof leadNames:', typeof leadNames);
            console.error('[Planning] leadNames value:', leadNames);
            console.error('[Planning] data.per_lead:', data && data.per_lead ? Object.keys(data.per_lead) : 'N/A');
            return;
        }}
        
        console.log('[Planning] ✅ Found ' + leadNames.length + ' leads:', leadNames);
        
        // PRESERVE existing checkbox states before rebuilding
        var existingStates = {{}};
        var existingCheckboxes = planningMsListEl.querySelectorAll('input[type="checkbox"]');
        existingCheckboxes.forEach(function(cb) {{
            existingStates[cb.value] = cb.checked;
        }});
        
        console.log('[Planning] Preserved states:', existingStates);
        
        // Clear and rebuild checkbox list
        planningMsListEl.innerHTML = '';
        
        leadNames.forEach(function(name) {{
            var item = document.createElement('label');
            item.className = 'lead-ms-item';
            var cb = document.createElement('input');
            cb.type = 'checkbox';
            cb.value = name;
            // Restore previous state, or default to true if first time
            cb.checked = existingStates.hasOwnProperty(name) ? existingStates[name] : true;
            cb.addEventListener('change', onPlanningLeadChange);
            var lbl = document.createElement('span');
            lbl.className = 'lead-ms-item-label';
            lbl.textContent = name;
            item.appendChild(cb);
            item.appendChild(lbl);
            planningMsListEl.appendChild(item);
        }});
        
        console.log('[Planning] ✅ Checkboxes rebuilt with preserved states');
        
        // RESTORE filter from autoreload if present
        var savedAutoreloadFilter = sessionStorage.getItem('planning_lead_filter_autoreload');
        if (savedAutoreloadFilter) {{
            try {{
                var filterLeads = JSON.parse(savedAutoreloadFilter);
                console.log('[Planning] 🔄 Restoring filter from autoreload:', filterLeads);
                
                // Uncheck all first
                planningMsListEl.querySelectorAll('input[type="checkbox"]').forEach(function(cb) {{
                    cb.checked = false;
                }});
                
                // Check only the saved leads
                filterLeads.forEach(function(leadName) {{
                    var cb = planningMsListEl.querySelector('input[value="' + leadName + '"]');
                    if (cb) cb.checked = true;
                }});
                
                // Clear the saved filter after restoration
                sessionStorage.removeItem('planning_lead_filter_autoreload');
                
                console.log('[Planning] ✅ Filter restored from autoreload');
                
                // Apply the restored filter
                onPlanningLeadChange();
            }} catch(e) {{
                console.error('[Planning] Failed to restore autoreload filter:', e);
            }}
        }}
        
        // Store handlers to avoid duplicates
        if (!window.planningTriggerHandler) {{
            window.planningTriggerHandler = function(e) {{
                console.log('[Planning] Trigger clicked');
                e.stopPropagation();
                var panel = document.getElementById('planning-lead-ms-panel');
                var trigger = document.getElementById('planning-lead-ms-trigger');
                if (!panel || !trigger) return;
                
                var isOpen = panel.classList.toggle('open');
                var arrow = trigger.querySelector('.lead-ms-arrow');
                if (arrow) arrow.classList.toggle('open', isOpen);
                console.log('[Planning] Panel is now: ' + (isOpen ? 'OPEN' : 'CLOSED'));
            }};
            
            // Attach trigger click handler once
            planningMsTrigger.removeEventListener('click', window.planningTriggerHandler);
            planningMsTrigger.addEventListener('click', window.planningTriggerHandler);
            
            // Close on outside click (once)
            if (!window.planningOutsideClickHandler) {{
                window.planningOutsideClickHandler = function(e) {{
                    if (!e.target.closest('#planning-lead-multiselect')) {{
                        var panel = document.getElementById('planning-lead-ms-panel');
                        var trigger = document.getElementById('planning-lead-ms-trigger');
                        if (panel) panel.classList.remove('open');
                        if (trigger) {{
                            var arrow = trigger.querySelector('.lead-ms-arrow');
                            if (arrow) arrow.classList.remove('open');
                        }}
                    }}
                }};
                document.addEventListener('click', window.planningOutsideClickHandler);
            }}
        }}
        
        // All/None buttons - always fresh
        var allBtn = document.getElementById('planning-lead-ms-all');
        var noneBtn = document.getElementById('planning-lead-ms-none');
        
        if (allBtn && noneBtn) {{
            // Remove old handlers by cloning
            var newAllBtn = allBtn.cloneNode(true);
            var newNoneBtn = noneBtn.cloneNode(true);
            allBtn.parentNode.replaceChild(newAllBtn, allBtn);
            noneBtn.parentNode.replaceChild(newNoneBtn, noneBtn);
            
            newAllBtn.addEventListener('click', function() {{
                console.log('[Planning] ALL button clicked');
                var list = document.getElementById('planning-lead-ms-list');
                if (list) {{
                    list.querySelectorAll('input[type="checkbox"]').forEach(function(cb) {{
                        cb.checked = true;
                    }});
                    onPlanningLeadChange();
                }}
            }});
            
            newNoneBtn.addEventListener('click', function() {{
                console.log('[Planning] NONE button clicked');
                var list = document.getElementById('planning-lead-ms-list');
                if (list) {{
                    list.querySelectorAll('input[type="checkbox"]').forEach(function(cb) {{
                        cb.checked = false;
                    }});
                    onPlanningLeadChange();
                }}
            }});
        }}
        
        console.log('[Planning] ✅ Lead filter initialized successfully');
    }} catch(error) {{
        console.error('[Planning] ❌ ERROR in initPlanningLeadFilter:', error);
        console.error('[Planning] Stack:', error.stack);
    }}
}}

function onPlanningLeadChange() {{
    try {{
        console.log('[Planning] ═══ onPlanningLeadChange START ═══');
        console.log('[Planning] Lead filter changing...');
        console.log('[Planning] Call stack:', new Error().stack);
        var checkboxes = document.querySelectorAll('#planning-lead-ms-list input[type="checkbox"]');
        console.log('[Planning] Found', checkboxes.length, 'lead checkboxes');
        var selectedLeads = Array.from(checkboxes).filter(function(cb) {{ return cb.checked; }}).map(function(cb) {{ return cb.value; }});
        
        console.log('[Planning] Selected leads:', selectedLeads);
        console.log('[Planning] Total available leads:', leadNames.length);
        
        var oldFilter = planningLeadFilter;
        
        // CRITICAL FIX: If we had a filter and now suddenly have none, something went wrong - IGNORE this change
        if (oldFilter !== null && oldFilter !== undefined && selectedLeads.length === 0) {{
            console.error('[Planning] ❌ IGNORING suspicious filter reset! Had filter:', oldFilter, 'but now 0 selected');
            return;  // Don't process this change
        }}
        
        planningLeadFilter = selectedLeads.length === 0 || selectedLeads.length === leadNames.length ? null : selectedLeads;
        
        // DEFENSIVE: Ensure it's never undefined
        if (planningLeadFilter === undefined) {{
            console.error('[Planning] ❌ CRITICAL: planningLeadFilter became undefined! Forcing to null');
            planningLeadFilter = null;
        }}
        
        console.log('[Planning] planningLeadFilter changed from', oldFilter, 'to', planningLeadFilter);
        
        // CRITICAL: Persist to sessionStorage IMMEDIATELY on every change
        try {{
            if (planningLeadFilter && planningLeadFilter.length > 0) {{
                sessionStorage.setItem('planning_lead_filter_autoreload', JSON.stringify(planningLeadFilter));
                console.log('[Planning] ✅ Persisted filter to sessionStorage:', planningLeadFilter);
            }} else {{
                sessionStorage.removeItem('planning_lead_filter_autoreload');
                console.log('[Planning] ✅ Removed filter from sessionStorage (all teams selected)');
            }}
        }} catch(ex) {{
            console.error('[Planning] ❌ Failed to persist filter:', ex);
        }}
        
        // Update label
        var label = document.getElementById('planning-lead-ms-label');
        var badge = document.getElementById('planning-lead-filter-badge');
        
        if (!planningLeadFilter) {{
            label.textContent = 'All Sprint';
            badge.textContent = 'Full Sprint';
            badge.className = 'lead-filter-badge all';
        }} else if (selectedLeads.length === 1) {{
            label.textContent = selectedLeads[0];
            badge.textContent = selectedLeads[0];
            badge.className = 'lead-filter-badge single';
        }} else {{
            label.textContent = selectedLeads.length + ' leads';
            badge.textContent = selectedLeads.length + ' leads';
            badge.className = 'lead-filter-badge multiple';
        }}
        
        console.log('[Planning] Calling renderPlanningView for full re-render...');
        // Re-render planning view with filter
        var planningData = data.planning_data || createMockPlanningData();
        renderPlanningView(planningData);
        console.log('[Planning] ═══ onPlanningLeadChange END ═══');
    }} catch(error) {{
        console.error('[Planning] ❌ ERROR in onPlanningLeadChange:', error);
        console.error('[Planning] Stack:', error.stack);
    }}
}}

// ── Targeted Filter Update (avoids full re-render) ────────────────────────

function updatePlanningViewForFilter() {{
    try {{
        console.log('[Planning] ═══ updatePlanningViewForFilter START ═══');
        console.log('[Planning] Updating view for filter change (targeted update)...');
        console.log('[Planning] Current planningLeadFilter:', planningLeadFilter);
        
        // Save scroll positions before update
        var scrollPositions = {{}};
        document.querySelectorAll('[id^="pool-content-"]').forEach(function(pool) {{
            scrollPositions[pool.id] = pool.scrollTop;
        }});
        
        // Save pool expanded/collapsed state
        var poolStates = {{}};
        document.querySelectorAll('[id^="pool-content-"]').forEach(function(pool) {{
            poolStates[pool.id] = pool.style.display !== 'none';
        }});
        
        // 1. Update ticket pools based on new filter
        var planningData = data.planning_data || createMockPlanningData();
        console.log('[Planning] Got planning data, filtering...');
        var filteredData = filterPlanningDataByLeads(planningData, planningLeadFilter);
        console.log('[Planning] Filtered data has', filteredData.length, 'tickets');
        var pools = generateTicketPools(filteredData);
        console.log('[Planning] Generated', Object.keys(pools).length, 'pools');
        
        // 2. Re-render ticket pools container
        var poolsContainer = document.getElementById('planning-pools-container');
        if (poolsContainer) {{
            console.log('[Planning] Pools container found, rendering...');
            var poolsHtml = '';
            Object.keys(pools).forEach(function(poolKey) {{
                poolsHtml += renderTicketPool(poolKey.replace(/_/g, ' ').replace(/\\b\\w/g, function(l) {{ return l.toUpperCase(); }}), pools[poolKey], poolKey);
            }});
            poolsContainer.innerHTML = poolsHtml;
            
            // Restore pool states and scroll positions
            Object.keys(poolStates).forEach(function(poolId) {{
                var pool = document.getElementById(poolId);
                if (pool && poolStates[poolId]) {{
                    pool.style.display = 'block';
                    var arrow = document.getElementById(poolId.replace('pool-content-', 'pool-arrow-'));
                    if (arrow) arrow.style.transform = 'rotate(90deg)';
                }}
            }});
            
            Object.keys(scrollPositions).forEach(function(poolId) {{
                var pool = document.getElementById(poolId);
                if (pool) pool.scrollTop = scrollPositions[poolId];
            }});
            
            // Re-attach listeners for the new ticket pool content
            console.log('[Planning] Re-attaching listeners...');
            attachTicketCheckboxListeners();
            attachEngineerDropdownListeners();
            attachSpInputListeners();
        }} else {{
            console.error('[Planning] ❌ Pools container not found!');
        }}
        
        // 3. Update capacity chart
        console.log('[Planning] Updating capacity chart...');
        updatePlanningCapacityChart();
        
        // 4. Update engineer filter options (but don't reset the dropdown)
        console.log('[Planning] Updating engineer filter options...');
        updateEngineerFilterOptions();
        
        console.log('[Planning] ✅ Filter update complete (no full re-render)');
        console.log('[Planning] ═══ updatePlanningViewForFilter END ═══');
    }} catch(error) {{
        console.error('[Planning] ❌ ERROR in updatePlanningViewForFilter:', error);
        console.error('[Planning] Stack:', error.stack);
    }}
}}

function updateEngineerFilterOptions() {{
    try {{
        console.log('[Planning] ═══ updateEngineerFilterOptions START ═══');
        console.log('[Planning] Current lead filter:', planningLeadFilter);
        
        var engMsListEl = document.getElementById('planning-eng-ms-list');
        console.log('[Planning] Engineer list element found:', !!engMsListEl);
        if (!engMsListEl) {{
            console.error('[Planning] ❌ Engineer list element not found!');
            return;
        }}
        
        // Get current engineers based on lead filter
        var planningData = data.planning_data || createMockPlanningData();
        console.log('[Planning] Planning data has', planningData.planning_sprints ? planningData.planning_sprints[0].tickets.length : 0, 'tickets');
        
        var filteredData = filterPlanningDataByLeads(planningData, planningLeadFilter);
        console.log('[Planning] After filtering by lead, got', filteredData.length, 'tickets');
        
        var engineers = new Set();
        filteredData.forEach(function(ticket) {{
            var assignee = planningAssignmentOverrides[ticket.key] || ticket.assignee;
            if (assignee) {{
                engineers.add(assignee);
                console.log('[Planning]   - Found engineer:', assignee, 'from ticket', ticket.key);
            }}
        }});
        
        console.log('[Planning] Total unique engineers found:', engineers.size);
        console.log('[Planning] Engineers list:', Array.from(engineers).join(', '));
        
        // RESET engineer filter when lead changes - don't preserve selections from different context
        planningEngineerFilter = null;  // Reset to "All Engineers" for this team
        
        // Update the label to reflect reset
        var engLabel = document.getElementById('planning-eng-ms-label');
        var engBadge = document.getElementById('planning-eng-filter-badge');
        if (engLabel) engLabel.textContent = 'All Engineers';
        if (engBadge) {{
            engBadge.textContent = 'All Engineers';
            engBadge.className = 'lead-filter-badge all';
        }}
        
        // Rebuild engineer list with all checkboxes UNCHECKED (showing all)
        var sortedEngineers = Array.from(engineers).sort();
        var html = '';
        sortedEngineers.forEach(function(eng) {{
            html += '<label style="display: block; padding: 6px 12px; cursor: pointer; white-space: nowrap;">';
            html += '<input type="checkbox" value="' + eng + '" style="margin-right: 8px;"> ' + eng;
            html += '</label>';
        }});
        
        console.log('[Planning] Setting innerHTML with', sortedEngineers.length, 'engineers');
        engMsListEl.innerHTML = html;
        
        // Re-attach change listeners
        var checkboxCount = 0;
        engMsListEl.querySelectorAll('input[type="checkbox"]').forEach(function(cb) {{
            cb.addEventListener('change', onPlanningEngineerChange);
            checkboxCount++;
        }});
        
        console.log('[Planning] ✅ Engineer filter updated -', checkboxCount, 'checkboxes with listeners');
        console.log('[Planning] ═══ updateEngineerFilterOptions END ═══');
    }} catch(error) {{
        console.error('[Planning] ❌ ERROR updating engineer filter options:', error);
        console.error('[Planning] Stack:', error.stack);
    }}
}}

function initPlanningEngineerFilter() {{
    try {{
        var engMsTrigger = document.getElementById('planning-eng-ms-trigger');
        var engMsPanel = document.getElementById('planning-eng-ms-panel');
        var engMsListEl = document.getElementById('planning-eng-ms-list');
        
        // Get unique engineers from planning data
        var planningData = data.planning_data || createMockPlanningData();
        var engineers = new Set();
        
        // Collect all engineers from all sources
        [planningData.current_sprint_open || [],
         ...(planningData.planning_sprints || []).map(function(s) {{ return s.tickets; }}).flat(),
         planningData.ready_bucket || []
        ].flat().forEach(function(ticket) {{
            if (ticket.assignee) engineers.add(ticket.assignee);
        }});
        
        var engineerNames = Array.from(engineers).sort();
        
        if (engineerNames.length === 0) {{
            console.warn('[Planning] No engineers found in planning data');
            return;
        }}
        
        // Build checkbox rows
        engineerNames.forEach(function(name) {{
            var item = document.createElement('label');
            item.className = 'lead-ms-item';
            var cb = document.createElement('input');
            cb.type = 'checkbox';
            cb.value = name;
            cb.checked = true;  // All selected by default
            cb.addEventListener('change', function() {{ onPlanningEngineerChange(); }});
            var lbl = document.createElement('span');
            lbl.className = 'lead-ms-item-label';
            lbl.textContent = name;
            item.appendChild(cb);
            item.appendChild(lbl);
            engMsListEl.appendChild(item);
        }});
        
        // Open/close dropdown
        engMsTrigger.addEventListener('click', function(e) {{
            e.stopPropagation();
            var open = engMsPanel.classList.toggle('open');
            engMsTrigger.querySelector('.lead-ms-arrow').classList.toggle('open', open);
        }});
        
        // Close on outside click
        document.addEventListener('click', function(e) {{
            if (!e.target.closest('#planning-eng-multiselect')) {{
                engMsPanel.classList.remove('open');
                engMsTrigger.querySelector('.lead-ms-arrow').classList.remove('open');
            }}
        }});
        
        // All/None buttons
        document.getElementById('planning-eng-ms-all').addEventListener('click', function() {{
            engMsListEl.querySelectorAll('input[type="checkbox"]').forEach(function(cb) {{
                cb.checked = true;
            }});
            onPlanningEngineerChange();
        }});
        
        document.getElementById('planning-eng-ms-none').addEventListener('click', function() {{
            engMsListEl.querySelectorAll('input[type="checkbox"]').forEach(function(cb) {{
                cb.checked = false;
            }});
            onPlanningEngineerChange();
        }});
    }} catch(error) {{
        console.error('[Planning] ERROR in initPlanningEngineerFilter:', error);
    }}
}}

function onPlanningEngineerChange() {{
    try {{
        console.log('[Planning] Engineer filter changing...');
        var checkboxes = document.querySelectorAll('#planning-eng-ms-list input[type="checkbox"]');
        var selectedEngineers = Array.from(checkboxes).filter(function(cb) {{ return cb.checked; }}).map(function(cb) {{ return cb.value; }});
        var totalEngineers = checkboxes.length;
        
        planningEngineerFilter = selectedEngineers.length === 0 || selectedEngineers.length === totalEngineers ? null : selectedEngineers;
        
        // Update label
        var label = document.getElementById('planning-eng-ms-label');
        var badge = document.getElementById('planning-eng-filter-badge');
        
        if (!planningEngineerFilter) {{
            label.textContent = 'All Engineers';
            badge.textContent = 'All Engineers';
            badge.className = 'lead-filter-badge all';
        }} else if (selectedEngineers.length === 1) {{
            label.textContent = selectedEngineers[0];
            badge.textContent = selectedEngineers[0];
            badge.className = 'lead-filter-badge single';
        }} else {{
            label.textContent = selectedEngineers.length + ' engineers';
            badge.textContent = selectedEngineers.length + ' eng';
            badge.className = 'lead-filter-badge multiple';
        }}
        
        // Re-render capacity chart only (tickets stay the same)
        updatePlanningCapacityChart();
    }} catch(error) {{
        console.error('[Planning] ERROR in onPlanningEngineerChange:', error);
    }}
}}

function createMockPlanningData() {{
    // Mock data structure - replace with real backend data later
    // Use actual lead names if available, otherwise use defaults
    var lead1 = (typeof leadNames !== 'undefined' && leadNames.length > 0) ? leadNames[0] : 'Team A';
    var lead2 = (typeof leadNames !== 'undefined' && leadNames.length > 1) ? leadNames[1] : 'Team B';
    
    return {{
        current_sprint_open: [
            {{key: 'PROJ-101', summary: 'Fix critical login bug', assignee: 'Alice', lead: lead1, sp: 5, status: 'In Progress', project: 'Phoenix', severity: 'Critical', type: 'Bug', url: 'https://jira.example.com/browse/PROJ-101'}},
            {{key: 'PROJ-102', summary: 'Update API documentation', assignee: 'Bob', lead: lead2, sp: 3, status: 'Code Review', project: 'Core', severity: '', type: 'Task', url: 'https://jira.example.com/browse/PROJ-102'}},
            {{key: 'PROJ-103', summary: 'Performance optimization', assignee: 'Alice', lead: lead1, sp: 8, status: 'In Progress', project: 'Phoenix', severity: '', type: 'Story', url: 'https://jira.example.com/browse/PROJ-103'}},
        ],
        planning_sprints: [
            {{
                name: 'ENG2607 (14.05-27.05) Planning',
                tickets: [
                    {{key: 'PROJ-201', summary: 'Build payment integration', assignee: 'Charlie', lead: lead1, sp: 13, status: 'To Do', project: 'Phoenix', severity: '', type: 'Story', url: 'https://jira.example.com/browse/PROJ-201'}},
                    {{key: 'PROJ-202', summary: 'Add export feature', assignee: 'Bob', lead: lead2, sp: 5, status: 'To Do', project: 'Core', severity: '', type: 'Story', url: 'https://jira.example.com/browse/PROJ-202'}},
                ]
            }},
            {{
                name: 'ENG2608 (28.05-10.06) Planning',
                tickets: [
                    {{key: 'PROJ-203', summary: 'Security audit', assignee: 'Bob', lead: lead2, sp: 8, status: 'To Do', project: 'Phoenix', severity: 'Critical', type: 'Bug', url: 'https://jira.example.com/browse/PROJ-203'}},
                ]
            }}
        ],
        ready_bucket: [
            {{key: 'PROJ-301', summary: 'Mobile app redesign', assignee: 'Alice', lead: lead1, sp: 8, status: 'Backlog', project: 'Phoenix', severity: '', type: 'Story', url: 'https://jira.example.com/browse/PROJ-301'}},
            {{key: 'PROJ-302', summary: 'Database migration', assignee: 'Alice', lead: lead1, sp: 13, status: 'Backlog', project: 'Core', severity: 'Critical', type: 'Bug', url: 'https://jira.example.com/browse/PROJ-302'}},
        ]
    }};
}}

function renderPlanningView(planningData) {{
    console.log('[Planning] ═══ renderPlanningView CALLED ═══');
    console.log('[Planning] Call stack:', new Error().stack);
    console.log('[Planning] Current planningLeadFilter:', planningLeadFilter);
    
    var container = document.getElementById('planning-app');
    if (!container) {{
        console.error('[Planning] Container #planning-app not found!');
        return;
    }}
    
    try {{
        console.log('[Planning] Rendering view...');
        
        // Filter tickets by selected leads
        var filteredData = filterPlanningDataByLeads(planningData, planningLeadFilter);
        
        var html = '<div style="max-width: 1600px; margin: 0 auto;">';
        
        // Header
        html += '<div style="margin-bottom: 24px;">';
        html += '<h2 style="font-size: 20px; font-weight: 700; color: #333; margin: 0 0 8px 0;">Sprint Planning Tool</h2>';
        html += '<p style="font-size: 14px; color: #666; margin: 0;">Select tickets to plan capacity allocation for next sprint</p>';
        html += '<div style="display: flex; gap: 12px; margin-top: 12px;">';
        html += '<button type="button" onclick="resetAllAssignments()" style="background: white; border: 1px solid #DFE1E6; border-radius: 3px; padding: 8px 16px; font-size: 14px; font-weight: 500; color: #172B4D; cursor: pointer; transition: all 0.15s ease; box-shadow: 0 1px 2px rgba(0,0,0,0.05);" onmouseover="this.style.backgroundColor=&quot;#F4F5F7&quot;; this.style.boxShadow=&quot;0 2px 4px rgba(0,0,0,0.1)&quot;; this.style.transform=&quot;translateY(-1px)&quot;" onmouseout="this.style.backgroundColor=&quot;white&quot;; this.style.boxShadow=&quot;0 1px 2px rgba(0,0,0,0.05)&quot;; this.style.transform=&quot;translateY(0)&quot;">Reset All Assignments</button>';
        html += '<button type="button" onclick="openTimeOffModal()" style="background: white; border: 1px solid #DFE1E6; border-radius: 3px; padding: 8px 16px; font-size: 14px; font-weight: 500; color: #172B4D; cursor: pointer; transition: all 0.15s ease; box-shadow: 0 1px 2px rgba(0,0,0,0.05);" onmouseover="this.style.backgroundColor=&quot;#F4F5F7&quot;; this.style.boxShadow=&quot;0 2px 4px rgba(0,0,0,0.1)&quot;; this.style.transform=&quot;translateY(-1px)&quot;" onmouseout="this.style.backgroundColor=&quot;white&quot;; this.style.boxShadow=&quot;0 1px 2px rgba(0,0,0,0.05)&quot;; this.style.transform=&quot;translateY(0)&quot;">Manage Time Off</button>';
        html += '<button id="commitChangesBtn" type="button" onclick="openCommitReviewDialog()" disabled style="background: #f59e0b; border: 1px solid #d97706; border-radius: 3px; padding: 8px 16px; font-size: 14px; font-weight: 600; color: white; cursor: not-allowed; transition: all 0.15s ease; box-shadow: 0 1px 2px rgba(0,0,0,0.05); opacity: 0.5; position: relative;"><span>Commit to Jira</span><span id="commitBadge" style="display: none; position: absolute; top: -8px; right: -8px; background: #dc2626; color: white; border-radius: 10px; padding: 2px 6px; font-size: 11px; font-weight: 700; min-width: 20px; text-align: center; box-shadow: 0 2px 4px rgba(0,0,0,0.2);"></span></button>';
        html += '<button type="button" onclick="generatePlanningReport()" style="background: #0052CC; border: 1px solid #0052CC; border-radius: 3px; padding: 8px 16px; font-size: 14px; font-weight: 500; color: white; cursor: pointer; transition: all 0.15s ease; box-shadow: 0 1px 3px rgba(0,82,204,0.3);" onmouseover="this.style.backgroundColor=&quot;#0065FF&quot;; this.style.boxShadow=&quot;0 3px 6px rgba(0,82,204,0.4)&quot;; this.style.transform=&quot;translateY(-1px)&quot;" onmouseout="this.style.backgroundColor=&quot;#0052CC&quot;; this.style.boxShadow=&quot;0 1px 3px rgba(0,82,204,0.3)&quot;; this.style.transform=&quot;translateY(0)&quot;">Generate Report</button>';
        html += '</div>';
        html += '</div>';
        
        // NOTE: Using mock data message
        if (!data.planning_data) {{
            html += '<div style="background: #fff3cd; border: 1px solid #ffc107; border-radius: 8px; padding: 12px 16px; margin-bottom: 24px;">';
            html += '<strong style="color: #856404;">⚠️ Using Mock Data</strong> ';
            html += '<span style="color: #856404;">Backend integration pending. This demonstrates the interface.</span>';
            html += '</div>';
        }}
        
        // SIDE-BY-SIDE LAYOUT: Capacity on left (40%), Tickets on right (60%)
        html += '<div style="display: flex; gap: 24px; align-items: flex-start;">';
        
        // LEFT: Capacity Chart (40% width, sticky) - Donut stacked above bars
        html += '<div style="flex: 0 0 40%; position: sticky; top: 20px; max-height: calc(100vh - 100px); overflow-y: auto;">';
        html += '<div id="planning-capacity-container">';
        html += renderPlanningCapacityChart();
        html += '</div>';
        html += '</div>';
        
        // RIGHT: Ticket Pools (60% width, scrollable)
        html += '<div style="flex: 1; min-width: 0;">';
        html += renderTicketPool('Current Sprint (Carryover)', filteredData.current_sprint_open, 'current');
        
        // Render ALL planning sprints with their real names
        if (filteredData.planning_sprints && filteredData.planning_sprints.length > 0) {{
            filteredData.planning_sprints.forEach(function(sprint, index) {{
                html += renderTicketPool(sprint.name, sprint.tickets, 'planning_' + index);
            }});
        }}
        
        html += renderTicketPool('Ready for Sprint Bucket', filteredData.ready_bucket, 'ready');
        html += '</div>';
        
        html += '</div>'; // Close side-by-side container
        
        html += '</div>';
        
        container.innerHTML = html;
        
        // Attach checkbox listeners
        attachPlanningCheckboxListeners();
        
        console.log('[Planning] View rendered successfully');
        
        // Restore scroll position and expanded pools
        try {{
            var savedScroll = sessionStorage.getItem('planning_scroll_top');
            if (savedScroll) {{
                setTimeout(function() {{
                    var planningApp = document.getElementById('planning-app');
                    if (planningApp) {{
                        planningApp.scrollTop = parseInt(savedScroll);
                    }}
                }}, 100);
            }}
            
            var expandedPools = JSON.parse(sessionStorage.getItem('planning_expanded_pools') || '[]');
            expandedPools.forEach(function(poolId) {{
                var content = document.getElementById('pool-content-' + poolId);
                var arrow = document.getElementById('pool-arrow-' + poolId);
                if (content) {{
                    content.style.display = 'block';
                }}
                if (arrow) {{
                    arrow.style.transform = 'rotate(90deg)';
                }}
            }});
        }} catch(ex) {{
            console.error('[Planning] Error restoring UI state:', ex);
        }}
    }} catch(error) {{
        console.error('[Planning] ERROR rendering view:', error);
        console.error('[Planning] Stack:', error.stack);
        
        // Show error message instead of blank placeholder
        container.innerHTML = '<div style="padding: 40px; text-align: center;">'
            + '<div style="background: #fde8e8; border: 2px solid #cf222e; border-radius: 8px; padding: 24px; max-width: 600px; margin: 0 auto;">'
            + '<h3 style="color: #cf222e; margin: 0 0 12px;">Error Loading Planning Tool</h3>'
            + '<p style="margin: 0; color: #666;">Something went wrong. Please refresh the page.</p>'
            + '<p style="margin: 12px 0 0; font-size: 12px; color: #999;">Error: ' + error.message + '</p>'
            + '</div></div>';
    }}
}}

function filterPlanningDataByLeads(planningData, selectedLeads) {{
    // If no filter selected, show all tickets
    if (!selectedLeads) return planningData;
    
    var filterTickets = function(tickets) {{
        return tickets.filter(function(t) {{
            // CRITICAL: When filter is active, ONLY show tickets where lead matches selected leads
            // EXCLUDE tickets with empty/null lead
            return t.lead && selectedLeads.indexOf(t.lead) !== -1;
        }});
    }};
    
    // Filter planning sprints
    var filteredPlanningSprints = (planningData.planning_sprints || []).map(function(sprint) {{
        return {{
            name: sprint.name,
            tickets: filterTickets(sprint.tickets)
        }};
    }});
    
    return {{
        current_sprint_open: filterTickets(planningData.current_sprint_open),
        planning_sprints: filteredPlanningSprints,
        ready_bucket: filterTickets(planningData.ready_bucket)
    }};
}}

function renderTicketPool(title, tickets, poolId) {{
    var html = '<div style="margin-bottom: 20px; border: 1px solid #e2e6ea; border-radius: 8px; overflow: hidden; background: white;">';
    
    // Pool header - clickable to collapse/expand
    html += '<div id="pool-header-' + poolId + '" style="background: #f5f7fa; padding: 12px 16px; border-bottom: 1px solid #e2e6ea; cursor: pointer; user-select: none; display: flex; align-items: center; gap: 8px;" onclick="togglePool(' + "'" + poolId + "'" + ')">';
    // Better arrow: SVG chevron, starts pointing right (collapsed)
    html += '<svg id="pool-arrow-' + poolId + '" width="12" height="12" viewBox="0 0 12 12" style="transition: transform 0.2s ease; flex-shrink: 0;"><path d="M4 2 L8 6 L4 10" fill="none" stroke="#666" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>';
    html += '<strong style="font-size: 14px; color: #333;">' + title + '</strong>';
    html += ' <span style="color: #666; font-size: 13px;">(' + tickets.length + ' tickets)</span>';
    html += '</div>';
    
    // Tickets list - collapsed by default
    html += '<div id="pool-content-' + poolId + '" style="max-height: 400px; overflow-y: auto; display: none;">';
    
    if (tickets.length === 0) {{
        html += '<div style="padding: 24px; text-align: center; color: #999;">No tickets in this pool</div>';
    }} else {{
        // Sort tickets by priority (Highest → High → Medium → Low → Lowest → empty)
        var priorityOrder = {{ 'Highest': 0, 'High': 1, 'Medium': 2, 'Low': 3, 'Lowest': 4 }};
        var sortedTickets = tickets.slice().sort(function(a, b) {{
            var aPrio = priorityOrder[a.priority] !== undefined ? priorityOrder[a.priority] : 5;
            var bPrio = priorityOrder[b.priority] !== undefined ? priorityOrder[b.priority] : 5;
            return aPrio - bPrio;
        }});
        
        sortedTickets.forEach(function(ticket) {{
            var isChecked = planningSelectedTickets[ticket.key] ? ' checked' : '';
            var currentAssignee = planningAssignmentOverrides[ticket.key] || ticket.assignee || 'Unassigned';
            var originalSp = ticket.sp;
            var currentSp = planningSpOverrides[ticket.key] !== undefined ? planningSpOverrides[ticket.key] : originalSp;
            var spModified = planningSpOverrides[ticket.key] !== undefined;
            
            // Priority color mapping (Jira colors)
            var priority = ticket.priority || 'Medium';
            
            var priorityColors = {{
                'Highest': {{ bg: '#CD1316', text: '#fff', label: 'Highest' }},
                'High': {{ bg: '#DC2626', text: '#fff', label: 'High' }},  // RED for urgency
                'Medium': {{ bg: '#F8C300', text: '#000', label: 'Medium' }},  // Yellow for Medium
                'Low': {{ bg: '#2DA44E', text: '#fff', label: 'Low' }},
                'Lowest': {{ bg: '#6B778C', text: '#fff', label: 'Lowest' }}
            }};
            var priorityConfig = priorityColors[priority] || priorityColors['Medium'];
            
            // Row container with hover effect
            html += '<div style="padding: 10px 12px; border-bottom: 1px solid #e5e7eb; transition: background 0.15s ease; position: relative;" onmouseover="this.style.background=\\'#f8f9fa\\'" onmouseout="this.style.background=\\'white\\'" data-layout-version="GRID_V2">';
            
            // Grid layout: priority indicator + checkbox + content
            html += '<div style="display: grid; grid-template-columns: 70px 24px 1fr; gap: 12px; align-items: start;">';
            
            // Column 1: Priority indicator (badge with label)
            html += '<div style="display: flex; align-items: center; gap: 4px;" title="Priority: ' + priorityConfig.label + '">';
            html += '<div style="width: 4px; height: 32px; background: ' + priorityConfig.bg + '; border-radius: 2px;"></div>';
            html += '<span style="font-size: 9px; font-weight: 600; color: ' + priorityConfig.bg + ';">' + priority + '</span>';
            html += '</div>';
            
            // Column 2: Checkbox
            html += '<div style="padding-top: 2px;">';
            html += '<input type="checkbox"' + isChecked + ' class="planning-ticket-cb" data-pool="' + poolId + '" data-key="' + ticket.key + '" data-assignee="' + (ticket.assignee || '') + '" data-sp="' + ticket.sp + '" style="cursor: pointer; width: 16px; height: 16px;">';
            html += '</div>';
            
            // Content column
            html += '<div style="display: flex; flex-direction: column; gap: 8px; min-width: 0;">';
            
            // Row 1: Ticket key + Summary
            html += '<div style="display: flex; align-items: baseline; gap: 8px;">';
            html += '<a href="' + ticket.url + '" target="_blank" style="font-size: 13px; color: #0052cc; font-weight: 600; text-decoration: none; white-space: nowrap; flex-shrink: 0;">' + ticket.key + '</a>';
            html += '<span style="font-size: 12px; color: #444; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1;">' + ticket.summary + '</span>';
            html += '</div>';
            
            // Row 2: Metadata grid (FIXED column widths for consistent alignment)
            html += '<div style="display: grid; grid-template-columns: 220px 100px 110px 90px 90px; gap: 12px; align-items: center; font-size: 11px;">';
            
            // Column 1: Assignee dropdown (removed redundant display)
            html += '<div style="display: flex; align-items: center; gap: 6px; min-width: 0;">';
            html += '<select class="planning-assignee-dropdown" data-key="' + ticket.key + '" data-original-assignee="' + (ticket.assignee || 'Unassigned') + '" style="font-size: 10px; padding: 3px 6px; border: 1px solid #d0d7de; border-radius: 4px; background: white; cursor: pointer; color: #0969da;">';
            html += '<option value="">⟳ Reassign</option>';
            html += '</select>';
            html += '</div>';
            
            // Column 2: SP (compact)
            html += '<div style="display: flex; align-items: center; gap: 4px; white-space: nowrap;">';
            if (spModified) {{
                html += '<span style="color: #999; text-decoration: line-through; font-size: 10px;">' + originalSp + '</span>';
                html += '<span style="color: #0969da; font-weight: 700; font-size: 12px;">' + currentSp + ' SP</span>';
            }} else {{
                var spColor = currentSp === 0 ? '#dc3545' : '#ff8c00';
                html += '<span style="color: ' + spColor + '; font-weight: 600; font-size: 12px;">📊 ' + currentSp + ' SP</span>';
            }}
            html += '<input type="number" step="0.5" class="planning-sp-input" data-key="' + ticket.key + '" data-original-sp="' + originalSp + '" placeholder="New" style="width: 45px; font-size: 10px; padding: 2px 4px; border: 1px solid #d0d7de; border-radius: 3px; color: #0969da;">';
            html += '</div>';
            
            // Column 3: Status
            html += '<div style="white-space: nowrap;">';
            var statusColor = ticket.status === 'Done' ? '#00c853' : 
                             ticket.status === 'In Progress' ? '#0969da' : 
                             ticket.status === 'Blocked' ? '#dc3545' : '#666';
            html += '<span style="color: ' + statusColor + '; font-weight: 600; font-size: 11px;">📋 ' + (ticket.status || 'Unknown') + '</span>';
            html += '</div>';
            
            // Column 4: Type
            html += '<div style="white-space: nowrap;">';
            html += '<span style="color: #666; font-size: 11px;">📝 ' + ticket.type + '</span>';
            html += '</div>';
            
            // Column 5: Severity (if exists)
            if (ticket.severity) {{
                html += '<div style="white-space: nowrap;">';
                var sevColor = ticket.severity === 'Critical' ? '#dc3545' : 
                              ticket.severity === 'Blocker' ? '#a0153e' : 
                              ticket.severity === 'Major' ? '#ff8c00' : '#999';
                html += '<span style="color: ' + sevColor + '; font-weight: 600; font-size: 11px;">🏷️ ' + ticket.severity + '</span>';
                html += '</div>';
            }} else {{
                html += '<div></div>';  // Empty column for alignment
            }}
            
            html += '</div>';  // End metadata grid
            html += '</div>';  // End content column
            html += '</div>';  // End grid container
            html += '</div>';  // End row container
        }});
    }}
    
    html += '</div>';
    html += '</div>';
    
    return html;
}}

// Toggle pool collapse/expand
function togglePool(poolId) {{
    var content = document.getElementById('pool-content-' + poolId);
    var arrow = document.getElementById('pool-arrow-' + poolId);
    
    if (content.style.display === 'none') {{
        // Expanding: show content, rotate arrow down
        content.style.display = 'block';
        arrow.style.transform = 'rotate(90deg)';
    }} else {{
        // Collapsing: hide content, rotate arrow right
        content.style.display = 'none';
        arrow.style.transform = 'rotate(0deg)';
    }}
}}

function calculatePlanningCapacity() {{
    console.log('═══════════════════════════════════════════════');
    console.log('🔄 CALCULATING CAPACITY - START');
    console.log('═══════════════════════════════════════════════');
    
    var rawData = data.planning_data || createMockPlanningData();
    
    // CRITICAL: Apply lead filter before calculating capacity
    var planningData = filterPlanningDataByLeads(rawData, planningLeadFilter);
    
    // Engineer capacity map: {{ engineerName: {{ sp: X, tickets: [...], lead: Y }} }}
    var capacity = {{}};
    
    // Helper to add tickets to capacity
    function addTickets(tickets, autoInclude) {{
        tickets.forEach(function(ticket) {{
            // Use overridden assignee if exists, otherwise original
            var assignee = planningAssignmentOverrides[ticket.key] || ticket.assignee;
            
            // Skip if no assignee
            if (!assignee) return;
            
            // Include ONLY if: autoInclude OR ticket checkbox is selected
            // SP override changes the SP value but does NOT auto-select the ticket
            var isSelected = planningSelectedTickets[ticket.key];
            
            if (!autoInclude && !isSelected) return;
            
            // Initialize engineer if needed
            if (!capacity[assignee]) {{
                capacity[assignee] = {{ sp: 0, tickets: [], lead: ticket.rnd_lead || null }};
                console.log('[Lead Detection] Initializing', assignee, 'with lead:', ticket.rnd_lead || 'NONE');
            }}
            
            // Track the lead from this ticket (use first non-null lead found)
            if (ticket.rnd_lead && !capacity[assignee].lead) {{
                capacity[assignee].lead = ticket.rnd_lead;
                console.log('[Lead Detection] Setting', assignee, 'lead to:', ticket.rnd_lead);
            }} else if (!ticket.rnd_lead) {{
                console.log('[Lead Detection] WARNING:', ticket.key, 'has NO rnd_lead field for', assignee);
            }}
            
            // Use overridden SP if exists, otherwise original
            var ticketSp = planningSpOverrides[ticket.key] !== undefined ? planningSpOverrides[ticket.key] : (ticket.sp || 0);
            
            // Add SP and ticket
            capacity[assignee].sp += ticketSp;
            capacity[assignee].tickets.push(ticket);
        }});
    }}
    
    // 1. Current sprint open tickets - now respect checkbox selection (user decides if they rollover)
    addTickets(planningData.current_sprint_open, false);
    
    // 2. Add selected planning sprint tickets
    if (planningData.planning_sprints) {{
        planningData.planning_sprints.forEach(function(sprint) {{
            addTickets(sprint.tickets, false);
        }});
    }}
    
    // 3. Add selected ready bucket tickets
    addTickets(planningData.ready_bucket, false);
    
    // CRITICAL FIX: Ensure ALL engineers from the filtered data appear, even with 0 SP
    // This prevents engineers from disappearing when they have no selected tickets
    var allTickets = planningData.current_sprint_open
        .concat(planningData.planning_sprints ? planningData.planning_sprints.flatMap(function(s) {{ return s.tickets; }}) : [])
        .concat(planningData.ready_bucket || []);
    
    allTickets.forEach(function(ticket) {{
        var assignee = planningAssignmentOverrides[ticket.key] || ticket.assignee;
        if (assignee && !capacity[assignee]) {{
            // Initialize engineer with 0 SP if not already in capacity
            capacity[assignee] = {{ sp: 0, tickets: [], lead: ticket.rnd_lead || null }};
        }}
    }});
    
    // Convert to array and categorize by thresholds
    var engineers = Object.keys(capacity)
        .filter(function(name) {{
            // Apply engineer filter if active
            return !planningEngineerFilter || planningEngineerFilter.indexOf(name) !== -1;
        }})
        .map(function(name) {{
            var sp = capacity[name].sp;
            var tickets = capacity[name].tickets;
            
            // Apply thresholds (matching Sprint Health exactly)
            var category;
            if (sp >= 15) {{
                category = 'Critical';
            }} else if (sp >= 10) {{
                category = 'At Risk';
            }} else if (sp > 5) {{
                category = 'Healthy';
            }} else {{
                category = 'Under';
            }}
            
            return {{
                name: name,
                sp: sp,
                tickets: tickets,
                category: category,
                lead: capacity[name].lead  // Include lead from capacity map
            }};
        }});
    
    // Add vacation/holiday to each engineer's total SP
    console.warn('═══ TEAM HOLIDAYS DEBUG ═══');
    console.warn('Stored holidays:', JSON.stringify(planningTeamHolidayDays));
    console.warn('Engineer-to-lead mapping:', JSON.stringify(planningEngineerToLead));
    
    // CRITICAL WARNING: Check if filter was unexpectedly reset
    if (planningLeadFilter === null) {{
        console.error('⚠️⚠️⚠️ [Planning] Filter is NULL during capacity calculation!');
        console.error('⚠️⚠️⚠️ [Planning] This will show ALL 115 engineers instead of filtered team');
        console.error('⚠️⚠️⚠️ [Planning] Call stack:', new Error().stack);
    }} else {{
        console.log('[Planning] ✅ Filter active:', planningLeadFilter);
    }}
    
    console.warn('Current filter:', planningLeadFilter);
    console.warn('Total engineers:', engineers.length);
    
    engineers.forEach(function(eng) {{
        // Determine team holiday for this engineer
        var engineerTeamHoliday = 0;
        var leadSource = 'none';
        
        // Priority 1: Use stored engineer-to-lead mapping (persists across filter changes)
        if (planningEngineerToLead[eng.name]) {{
            engineerTeamHoliday = planningTeamHolidayDays[planningEngineerToLead[eng.name]] || 0;
            leadSource = 'stored mapping: ' + planningEngineerToLead[eng.name];
        }}
        // Priority 2: Try dynamic detection from ticket lead
        else if (eng.lead) {{
            engineerTeamHoliday = planningTeamHolidayDays[eng.lead] || 0;
            leadSource = 'ticket lead: ' + eng.lead;
        }}
        // Priority 3: Use current filter if in filtered view
        else if (planningLeadFilter && planningLeadFilter.length > 0) {{
            planningLeadFilter.forEach(function(lead) {{
                engineerTeamHoliday += planningTeamHolidayDays[lead] || 0;
            }});
            if (planningLeadFilter.length > 1) {{
                engineerTeamHoliday = engineerTeamHoliday / planningLeadFilter.length;
            }}
            leadSource = 'current filter: ' + planningLeadFilter.join(',');
        }}
        // Priority 4: Use "Full Sprint" holiday if exists
        else {{
            engineerTeamHoliday = planningTeamHolidayDays['Full Sprint'] || 0;
            leadSource = 'Full Sprint';
        }}
        
        if (engineerTeamHoliday > 0) {{
            console.warn(eng.name, 'holiday:', engineerTeamHoliday, 'from', leadSource);
        }}
        
        var vacationDays = (planningVacationDays[eng.name] || 0) + engineerTeamHoliday;
        eng.vacationSp = vacationDays;  // 1 day = 1 SP
        eng.workSp = eng.sp;  // Original work SP
        eng.sp += vacationDays;  // Total SP includes vacation
        
        // DEBUG
        if (engineerTeamHoliday > 0 || (planningVacationDays[eng.name] || 0) > 0) {{
            console.log('[Vacation]', eng.name, '(Lead:', eng.lead || 'unknown', ') - Work:', eng.workSp, 'Team Holiday:', engineerTeamHoliday, 'Personal:', (planningVacationDays[eng.name] || 0), 'Total Vacation:', eng.vacationSp, 'Total SP:', eng.sp);
        }}
        
        // Recalculate category with vacation included
        if (eng.sp >= 15) {{
            eng.category = 'Critical';
        }} else if (eng.sp >= 10) {{
            eng.category = 'At Risk';
        }} else if (eng.sp > 5) {{
            eng.category = 'Healthy';
        }} else {{
            eng.category = 'Under';
        }}
    }});
    
    // Sort alphabetically by first name
    engineers.sort(function(a, b) {{
        return a.name.localeCompare(b.name);
    }});
    
    // Group by category for chart
    var critical = engineers.filter(function(e) {{ return e.category === 'Critical'; }});
    var atRisk = engineers.filter(function(e) {{ return e.category === 'At Risk'; }});
    var healthy = engineers.filter(function(e) {{ return e.category === 'Healthy'; }});
    var under = engineers.filter(function(e) {{ return e.category === 'Under'; }});
    
    return {{
        engineers: engineers,
        critical: critical,
        atRisk: atRisk,
        healthy: healthy,
        under: under,
        total: engineers.length
    }};
}}

function renderPlanningCapacityChart() {{
    var html = '<div style="background: white; border-radius: 12px; padding: 20px; box-shadow: 0 2px 8px rgba(0,0,0,0.1);">';
    html += '<h3 style="font-size: 14px; font-weight: 600; color: #333; margin: 0 0 8px 0; text-transform: uppercase; letter-spacing: 0.07em; color: #999;">TEAM BALANCE AND CAPACITY</h3>';
    
    
    // Calculate capacity from current sprint + selected planning tickets
    var cap = calculatePlanningCapacity();
    
    if (cap.total === 0) {{
        html += '<p style="color: #999; font-size: 14px; text-align: center; padding: 20px;">No engineers in selected team(s)</p>';
    }} else {{
        // VERTICAL STACK with sticky donut: Donut stays at top, bars scroll below
        html += '<div style="position: sticky; top: 0; z-index: 10; background: white; padding-bottom: 12px; margin-bottom: 8px; border-bottom: 2px solid #e5e7eb;">';
        
        // Threshold ranges legend (inside sticky wrapper so it stays visible)
        html += '<div style="display: flex; gap: 12px; margin-bottom: 12px; padding: 8px; background: #f8f9fa; border-radius: 6px; font-size: 11px; flex-wrap: wrap;">';
        html += '<div style="display: flex; align-items: center; gap: 4px;"><span style="width: 8px; height: 8px; background: #cf222e; border-radius: 2px;"></span><span style="color: #666;">Critical: ≥15 SP</span></div>';
        html += '<div style="display: flex; align-items: center; gap: 4px;"><span style="width: 8px; height: 8px; background: #d29922; border-radius: 2px;"></span><span style="color: #666;">At Risk: 10-14 SP</span></div>';
        html += '<div style="display: flex; align-items: center; gap: 4px;"><span style="width: 8px; height: 8px; background: #2da44e; border-radius: 2px;"></span><span style="color: #666;">Healthy: 6-9 SP</span></div>';
        html += '<div style="display: flex; align-items: center; gap: 4px;"><span style="width: 8px; height: 8px; background: #0ea5e9; border-radius: 2px;"></span><span style="color: #666;">Under: ≤5 SP</span></div>';
        html += '</div>';
        
        html += renderPlanningDonutChart(cap);
        html += '</div>';
        html += '<div>' + renderEngineerList(cap) + '</div>';
    }}
    
    html += '</div>';
    return html;
}}

function renderEngineerList(cap) {{
    var html = '<div>';
    
    // Find max SP for scaling bars
    var maxSP = Math.max.apply(null, cap.engineers.map(function(e) {{ return e.sp; }}));
    if (maxSP < 20) maxSP = 20; // Minimum scale
    
    cap.engineers.forEach(function(eng, idx) {{
        var color = eng.category === 'Critical' ? '#cf222e' : 
                    eng.category === 'At Risk' ? '#d29922' :
                    eng.category === 'Under' ? '#0ea5e9' : '#2da44e';
        
        var bgColor = eng.category === 'Critical' ? '#fef2f2' : 
                      eng.category === 'At Risk' ? '#fffbeb' :
                      eng.category === 'Under' ? '#f0f9ff' : '#f0fdf4';
        
        // Calculate bar widths
        var totalBarWidth = eng.sp > 0 ? Math.max((eng.sp / maxSP) * 100, 5) : 0;
        var workBarWidth = eng.workSp > 0 ? (eng.workSp / eng.sp) * totalBarWidth : 0;
        var vacationBarWidth = eng.vacationSp > 0 ? (eng.vacationSp / eng.sp) * totalBarWidth : 0;
        
        // Row container
        html += '<div class="planning-eng-row" data-engineer="' + eng.name + '" style="';
        html += 'display: flex; ';
        html += 'align-items: center; ';
        html += 'padding: 4px 0; ';  // Reduced from 8px to 4px
        if (idx < cap.engineers.length - 1) {{
            html += 'border-bottom: 1px solid #f3f4f6; ';
        }}
        html += '">';
        
        // Engineer name on left (fixed width container with text-only hover)
        html += '<div style="';
        html += 'width: 140px; ';
        html += 'min-width: 140px; ';
        html += 'font-size: 12px; ';
        html += 'font-weight: 600; ';
        html += 'color: #111; ';
        html += 'padding-right: 12px; ';
        html += 'overflow: hidden; ';
        html += 'text-overflow: ellipsis; ';
        html += 'white-space: nowrap; ';
        html += '">';
        html += '<span class="planning-eng-name" style="cursor: pointer;">' + eng.name + '</span>';
        html += '</div>';
        
        // Bar container with work + vacation segments (no background to avoid 3rd color)
        html += '<div style="flex: 1; border-radius: 4px; height: 18px; position: relative; overflow: hidden; display: flex;">';  // Reduced from 24px to 18px
        
        // Work SP bar (solid color)
        if (workBarWidth > 0) {{
            html += '<div style="';
            html += 'width: ' + workBarWidth + '%; ';
            html += 'height: 100%; ';
            html += 'background: ' + color + '; ';
            html += 'transition: width 0.3s ease; ';
            html += '"></div>';
        }}
        
        // Vacation SP bar (gray with subtle label)
        if (vacationBarWidth > 0) {{
            html += '<div style="';
            html += 'width: ' + vacationBarWidth + '%; ';
            html += 'height: 100%; ';
            html += 'background: #9ca3af; ';
            html += 'transition: width 0.3s ease; ';
            html += 'display: flex; ';
            html += 'align-items: center; ';
            html += 'justify-content: center; ';
            html += 'position: relative; ';
            html += '">';
            
            // Show label if >= 2 days (always) OR >= 1 day AND bar wide enough
            var showLabel = eng.vacationSp >= 2 || (eng.vacationSp >= 1 && vacationBarWidth > 10);
            if (showLabel) {{
                html += '<span style="';
                html += 'font-size: 9px; ';
                html += 'color: #fff; ';
                html += 'font-weight: 600; ';
                html += 'letter-spacing: 0.02em; ';
                html += '">' + eng.vacationSp + 'd</span>';
            }}
            
            html += '</div>';
        }}
        
        html += '</div>';
        
        // SP number on right with breakdown if vacation exists
        html += '<div style="';
        html += 'width: 50px; ';
        html += 'min-width: 50px; ';
        html += 'text-align: right; ';
        html += 'font-size: 14px; ';
        html += 'font-weight: 700; ';
        html += 'color: ' + color + '; ';
        html += 'padding-left: 12px; ';
        html += '">';
        if (eng.vacationSp > 0) {{
            html += '<div style="font-size: 14px;">' + eng.sp + '</div>';
            html += '<div style="font-size: 9px; color: #999; font-weight: 500;">(' + eng.workSp + '+' + eng.vacationSp + ')</div>';
        }} else {{
            html += eng.sp;
        }}
        html += '</div>';
        
        html += '</div>';
    }});
    
    html += '</div>';
    return html;
}}

function categorizePlanningEngineers() {{
    // Get capacity from current sprint data OR mock if using mock planning
    var cap = data.capacity || {{}};
    
    // If using mock planning data, create mock capacity
    if (!data.planning_data) {{
        cap = {{
            'Alice': {{ lead: 'Alice', committed_sp: 15, capacity_sp: 20 }},
            'Bob': {{ lead: 'Bob', committed_sp: 8, capacity_sp: 20 }},
            'Charlie': {{ lead: 'Charlie', committed_sp: 12, capacity_sp: 20 }}
        }};
    }}
    
    var filtered = planningLeadFilter ? filterCapacityByLeads(cap, planningLeadFilter) : cap;
    
    var critical = [];
    var atRisk = [];
    var healthy = [];
    var underAllocated = [];
    
    for (var engName in filtered) {{
        if (filtered.hasOwnProperty(engName)) {{
            var engCap = filtered[engName];
            var currentSP = engCap.committed_sp || 0;
            var capacitySP = engCap.capacity_sp || 20;
            
            // Calculate selected SP for this engineer
            var selectedSP = 0;
            for (var key in planningSelectedTickets) {{
                if (planningSelectedTickets.hasOwnProperty(key)) {{
                    var ticket = planningSelectedTickets[key];
                    if (ticket.assignee === engName) {{
                        selectedSP += ticket.sp;
                    }}
                }}
            }}
            
            var totalSP = currentSP + selectedSP;
            
            // Categorize (matching Sprint Health logic)
            if (totalSP > capacitySP * 1.1) {{
                critical.push({{name: engName, sp: totalSP, capacity: capacitySP}});
            }} else if (totalSP > capacitySP * 0.95) {{
                atRisk.push({{name: engName, sp: totalSP, capacity: capacitySP}});
            }} else if (totalSP < capacitySP * 0.7) {{
                underAllocated.push({{name: engName, sp: totalSP, capacity: capacitySP}});
            }} else {{
                healthy.push({{name: engName, sp: totalSP, capacity: capacitySP}});
            }}
        }}
    }}
    
    return {{
        total: critical.length + atRisk.length + healthy.length + underAllocated.length,
        critical: critical,
        atRisk: atRisk,
        healthy: healthy,
        underAllocated: underAllocated
    }};
}}

function renderPlanningDonutChart(cap) {{
    var nCrit = cap.critical.length;
    var nRisk = cap.atRisk.length;
    var nOk = cap.healthy.length;
    var nUnder = cap.under.length;
    var total = cap.total;
    
    var segs = [
        {{ val: nCrit,  color: '#cf222e', label: 'Critical',   light: '#fde8e8', engineers: cap.critical }},
        {{ val: nRisk,  color: '#d29922', label: 'At Risk',    light: '#fef3cd', engineers: cap.atRisk }},
        {{ val: nOk,    color: '#2da44e', label: 'Healthy',    light: '#dcfce7', engineers: cap.healthy }},
        {{ val: nUnder, color: '#0ea5e9', label: 'Under',      light: '#e0f2fe', engineers: cap.under }},
    ].filter(function(s) {{ return s.val > 0; }});
    
    // Donut geometry
    var cx = 65, cy = 68, r = 44, sw = 14;
    var circ = 2 * Math.PI * r;
    var gap = 2.5;
    var arcs = '';
    
    // Add 3D effect filters and gradients
    arcs += '<defs>';
    
    // Drop shadow filter for 3D depth
    arcs += '<filter id="planning-donut-shadow" x="-50%" y="-50%" width="200%" height="200%">';
    arcs += '<feGaussianBlur in="SourceAlpha" stdDeviation="3"/>';
    arcs += '<feOffset dx="0" dy="2" result="offsetblur"/>';
    arcs += '<feComponentTransfer><feFuncA type="linear" slope="0.3"/></feComponentTransfer>';
    arcs += '<feMerge><feMergeNode/><feMergeNode in="SourceGraphic"/></feMerge>';
    arcs += '</filter>';
    
    // Inner glow for depth
    arcs += '<filter id="planning-inner-glow">';
    arcs += '<feGaussianBlur stdDeviation="2" result="coloredBlur"/>';
    arcs += '<feMerge><feMergeNode in="coloredBlur"/><feMergeNode in="SourceGraphic"/></feMerge>';
    arcs += '</filter>';
    
    // Gradient definitions for each color
    var gradients = [
        {{ id: 'grad-critical', color1: '#ff4444', color2: '#cf222e' }},
        {{ id: 'grad-atrisk',   color1: '#f5c542', color2: '#d29922' }},
        {{ id: 'grad-healthy',  color1: '#4ade80', color2: '#2da44e' }},
        {{ id: 'grad-under',    color1: '#38bdf8', color2: '#0ea5e9' }}
    ];
    
    gradients.forEach(function(g) {{
        arcs += '<linearGradient id="' + g.id + '" x1="0%" y1="0%" x2="0%" y2="100%">';
        arcs += '<stop offset="0%" style="stop-color:' + g.color1 + ';stop-opacity:1" />';
        arcs += '<stop offset="100%" style="stop-color:' + g.color2 + ';stop-opacity:1" />';
        arcs += '</linearGradient>';
    }});
    
    arcs += '</defs>';
    
    // Grey background ring with subtle shadow
    arcs += '<circle cx="' + cx + '" cy="' + cy + '" r="' + r + '"'
          + ' fill="none" stroke="#e5e5e5" stroke-width="' + sw + '" filter="url(#planning-donut-shadow)"/>';
    
    if (segs.length > 0) {{
        var cumDeg = -90;
        var gradientMap = {{
            'Critical': 'url(#grad-critical)',
            'At Risk': 'url(#grad-atrisk)',
            'Healthy': 'url(#grad-healthy)',
            'Under': 'url(#grad-under)'
        }};
        
        segs.forEach(function(s, idx) {{
            var frac = s.val / total;
            var dash = Math.max(frac * circ - gap, 1);
            var segId = 'planning-cap-seg-' + idx;
            
            // Calculate midpoint angle for smart hover positioning
            // Normalize to 0-360 range
            var midAngle = (cumDeg + (frac * 360) / 2 + 360) % 360;
            
            // Make segments clickable with hover data
            var engData = JSON.stringify(s.engineers).replace(/"/g, '&quot;');
            
            // Use gradient for 3D effect
            var strokeColor = gradientMap[s.label] || s.color;
            
            arcs += '<circle id="' + segId + '" class="planning-cap-segment" '
                  + 'data-label="' + s.label + '" data-engineers="' + engData + '" '
                  + 'data-angle="' + midAngle.toFixed(1) + '" '
                  + 'cx="' + cx + '" cy="' + cy + '" r="' + r + '"'
                  + ' fill="none" stroke="' + strokeColor + '" stroke-width="' + sw + '"'
                  + ' stroke-linecap="round" style="cursor: pointer;" filter="url(#planning-donut-shadow)"'
                  + ' stroke-dasharray="' + dash.toFixed(1) + ' ' + (circ - dash).toFixed(1) + '"'
                  + ' transform="rotate(' + cumDeg.toFixed(1) + ' ' + cx + ' ' + cy + ')"/>';
            cumDeg += frac * 360;
        }});
    }}
    
    // Centre: total engineers
    var centerTxt =
        '<text x="' + cx + '" y="' + (cy + 6) + '" text-anchor="middle"'
      +   ' font-size="22" font-weight="700" fill="#111"'
      +   ' font-family="Inter,system-ui,Arial,sans-serif">' + total + '</text>'
      + '<text x="' + cx + '" y="' + (cy + 19) + '" text-anchor="middle"'
      +   ' font-size="9" fill="#999" font-family="Inter,system-ui,Arial,sans-serif">engineers</text>';
    
    var svgW = 130;
    var svgH = cy + r + sw / 2 + 8;
    var svg =
        '<svg width="' + svgW + '" height="' + svgH + '"'
      +     ' viewBox="0 0 ' + svgW + ' ' + svgH + '"'
      +     ' xmlns="http://www.w3.org/2000/svg">'
      +   arcs + centerTxt
      + '</svg>';
    
    // Tier pill legend — 2×2 grid
    var ALL_SEGS = [
        {{ val: nCrit,  color: '#cf222e', light: '#fde8e8', label: 'Critical'  }},
        {{ val: nRisk,  color: '#d29922', light: '#fef3cd', label: 'At Risk'   }},
        {{ val: nOk,    color: '#2da44e', light: '#dcfce7', label: 'Healthy'   }},
        {{ val: nUnder, color: '#0ea5e9', light: '#e0f2fe', label: 'Under'     }},
    ];
    var pills = ALL_SEGS.map(function(s) {{
        var dimmed = s.val === 0;
        return '<div style="display:flex;align-items:center;gap:5px;'
             +             'background:' + (dimmed ? '#f8f8f8' : s.light) + ';'
             +             'border-radius:5px;padding:3px 7px;flex:1;">'
             + '<span style="font-size:13px;font-weight:700;color:' + (dimmed ? '#ccc' : s.color) + ';">'
             +   s.val + '</span>'
             + '<span style="font-size:9px;color:' + (dimmed ? '#ccc' : '#555') + ';font-weight:500;">'
             +   s.label + '</span>'
             + '</div>';
    }}).join('');
    
    var pillGrid =
        '<div style="display:grid;grid-template-columns:1fr 1fr;gap:4px;margin-top:8px;width:130px;">'
      + pills
      + '</div>';
    
    return '<div style="display:flex;flex-direction:column;align-items:center;">'
         + svg
         + pillGrid
         + '</div>';
}}

function filterCapacityByLeads(capacity, selectedLeads) {{
    var filtered = {{}};
    for (var engName in capacity) {{
        if (capacity.hasOwnProperty(engName)) {{
            var engData = capacity[engName];
            if (engData.lead && selectedLeads.indexOf(engData.lead) !== -1) {{
                filtered[engName] = engData;
            }}
        }}
    }}
    return filtered;
}}

function attachPlanningCheckboxListeners() {{
    var checkboxes = document.querySelectorAll('.planning-ticket-cb');
    
    checkboxes.forEach(function(cb) {{
        cb.addEventListener('change', function() {{
            var key = this.getAttribute('data-key');
            var assignee = this.getAttribute('data-assignee');
            var sp = parseInt(this.getAttribute('data-sp')) || 0;
            
            if (this.checked) {{
                planningSelectedTickets[key] = {{ assignee: assignee, sp: sp }};
            }} else {{
                delete planningSelectedTickets[key];
            }}
            
            // CRITICAL: Save to sessionStorage so selections persist
            sessionStorage.setItem('planning_selected_tickets', JSON.stringify(planningSelectedTickets));
            
            updatePlanningCapacityChart();
        }});
    }});
    
    // Attach engineer dropdown listeners
    attachEngineerDropdownListeners();
    
    // Attach SP input listeners
    attachSpInputListeners();
}}

function updatePlanningCapacityChart() {{
    try {{
        console.log('[Planning] Updating capacity chart...');
        var container = document.getElementById('planning-capacity-container');
        
        if (!container) {{
            console.warn('[Planning] Capacity container not found');
            return;
        }}
        
        // Save scroll position of engineer list before update
        var engineerList = container.querySelector('div[style*="max-height: 400px"]');
        var scrollTop = engineerList ? engineerList.scrollTop : 0;
        
        container.innerHTML = renderPlanningCapacityChart();
        
        // Restore scroll position after update
        engineerList = container.querySelector('div[style*="max-height: 400px"]');
        if (engineerList) {{
            engineerList.scrollTop = scrollTop;
        }}
        
        console.log('[Planning] Capacity chart updated');
    }} catch(error) {{
        console.error('[Planning] ERROR updating capacity chart:', error);
    }}
}}

// ── Engineer Assignment Functions ─────────────────────────────────────────

function getAllEngineers() {{
    // Get all unique engineers from planning data
    var engineers = new Set();
    var planningData = data.planning_data;
    
    if (!planningData) {{
        // Mock engineers
        return ['Alice', 'Bob', 'Charlie', 'Diana', 'Eve'];
    }}
    
    // Collect from all pools
    var allTickets = []
        .concat(planningData.current_sprint_open || [])
        .concat(planningData.ready_bucket || []);
    
    (planningData.planning_sprints || []).forEach(function(sprint) {{
        allTickets = allTickets.concat(sprint.tickets || []);
    }});
    
    allTickets.forEach(function(t) {{
        if (t.assignee && t.assignee !== 'Unassigned') {{
            engineers.add(t.assignee);
        }}
    }});
    
    return Array.from(engineers).sort();
}}

function attachEngineerDropdownListeners() {{
    var allEngineers = getAllEngineers();
    
    document.querySelectorAll('.planning-assignee-dropdown').forEach(function(dropdown) {{
        // Populate options
        var currentKey = dropdown.getAttribute('data-key');
        var currentAssignee = planningAssignmentOverrides[currentKey] || dropdown.getAttribute('data-original-assignee');
        
        // Clear and rebuild options
        dropdown.innerHTML = '<option value="">-- Reassign --</option>';
        allEngineers.forEach(function(eng) {{
            var opt = document.createElement('option');
            opt.value = eng;
            opt.textContent = eng;
            if (eng === currentAssignee) {{
                opt.selected = true;
            }}
            dropdown.appendChild(opt);
        }});
        
        // Add change listener
        dropdown.addEventListener('change', function(e) {{
            var ticketKey = this.getAttribute('data-key');
            var originalEngineer = this.getAttribute('data-original-assignee');
            var newEngineer = this.value;
            
            if (!newEngineer) return;  // User selected "-- Reassign --"
            
            console.log('[Planning] Reassigning', ticketKey, 'to', newEngineer);
            
            // Store override (EXISTING - DON'T BREAK)
            planningAssignmentOverrides[ticketKey] = newEngineer;
            
            // Save to sessionStorage (EXISTING - DON'T BREAK)
            sessionStorage.setItem('planning_assignment_overrides', JSON.stringify(planningAssignmentOverrides));
            
            // NEW: Track for Jira commit
            if (!window.pendingJiraChanges[ticketKey]) {{
                window.pendingJiraChanges[ticketKey] = {{}};
            }}
            
            if (newEngineer !== originalEngineer) {{
                // Changed from original - track it
                window.pendingJiraChanges[ticketKey].assignee = {{
                    old: originalEngineer,
                    new: newEngineer
                }};
            }} else {{
                // Changed back to original - remove tracking
                delete window.pendingJiraChanges[ticketKey].assignee;
                // If no other changes, remove ticket entirely
                if (Object.keys(window.pendingJiraChanges[ticketKey]).length === 0) {{
                    delete window.pendingJiraChanges[ticketKey];
                }}
            }}
            
            // Save pending changes
            sessionStorage.setItem('pending_jira_changes', JSON.stringify(window.pendingJiraChanges));
            
            // Update badge
            if (typeof updatePendingChangesBadge === 'function') {{
                updatePendingChangesBadge();
            }}
            
            // Update capacity chart INSTANTLY (EXISTING - DON'T BREAK)
            updatePlanningCapacityChart();
        }});
    }});
}}

function attachSpInputListeners() {{
    document.querySelectorAll('.planning-sp-input').forEach(function(input) {{
        var ticketKey = input.getAttribute('data-key');
        var originalSp = parseFloat(input.getAttribute('data-original-sp'));
        
        input.addEventListener('change', function(e) {{
            var newSp = parseFloat(this.value);
            
            // Validation: reject invalid values
            if (isNaN(newSp) || newSp < 0) {{
                alert('Invalid SP value. Please enter a valid non-negative number.');
                this.value = '';
                return;
            }}
            
            console.log('[Planning] Changing SP for', ticketKey, 'from', originalSp, 'to', newSp);
            
            // Store override (EXISTING - DON'T BREAK)
            planningSpOverrides[ticketKey] = newSp;
            
            // Save to sessionStorage (EXISTING - DON'T BREAK)
            sessionStorage.setItem('planning_sp_overrides', JSON.stringify(planningSpOverrides));
            
            // NEW: Track for Jira commit
            if (!window.pendingJiraChanges[ticketKey]) {{
                window.pendingJiraChanges[ticketKey] = {{}};
            }}
            
            if (newSp !== originalSp) {{
                // Changed from original - track it
                window.pendingJiraChanges[ticketKey].story_points = {{
                    old: originalSp,
                    new: newSp
                }};
            }} else {{
                // Changed back to original - remove tracking
                delete window.pendingJiraChanges[ticketKey].story_points;
                // If no other changes, remove ticket entirely
                if (Object.keys(window.pendingJiraChanges[ticketKey]).length === 0) {{
                    delete window.pendingJiraChanges[ticketKey];
                }}
            }}
            
            // Save pending changes
            sessionStorage.setItem('pending_jira_changes', JSON.stringify(window.pendingJiraChanges));
            
            // Update badge
            if (typeof updatePendingChangesBadge === 'function') {{
                updatePendingChangesBadge();
            }}
            
            // Update the SP display immediately in the current row
            var parentRow = this.closest('div[data-layout-version="GRID_V2"]');
            if (parentRow) {{
                // Find the SP display container (has white-space: nowrap to distinguish from priority column)
                var spDisplay = parentRow.querySelector('div[style*="display: flex"][style*="gap: 4px"][style*="white-space: nowrap"]');
                if (spDisplay) {{
                    // Rebuild the SP display with crossed-out original and new value
                    spDisplay.innerHTML = '<span style="color: #999; text-decoration: line-through; font-size: 10px;">' + originalSp + '</span>'
                        + ' <span style="color: #0969da; font-weight: 700; font-size: 12px;">' + newSp + ' SP</span>'
                        + '<input type="number" step="0.5" class="planning-sp-input" data-key="' + ticketKey + '" data-original-sp="' + originalSp + '" placeholder="New" value="" style="width: 45px; font-size: 10px; padding: 2px 4px; border: 1px solid #d0d7de; border-radius: 3px; color: #0969da; margin-left: 4px;">';
                    
                    // Re-attach listener to the new input
                    var newInput = spDisplay.querySelector('.planning-sp-input');
                    if (newInput) {{
                        attachSingleSpInputListener(newInput, ticketKey, originalSp);
                    }}
                }}
            }}
            
            // Update capacity chart INSTANTLY
            updatePlanningCapacityChart();
            
            // Clear the input
            this.value = '';
        }});
        
        // Clear input on focus
        input.addEventListener('focus', function() {{
            this.select();
        }});
    }});
}}

// Helper to attach listener to a single input (for re-attachment after update)
function attachSingleSpInputListener(input, ticketKey, originalSp) {{
    if (!input) return;
    
    input.addEventListener('change', function(e) {{
        var newSp = parseFloat(this.value);
        
        if (isNaN(newSp) || newSp < 0) {{
            alert('Invalid SP value. Please enter a valid non-negative number.');
            this.value = '';
            return;
        }}
        
        console.log('[Planning] Changing SP for', ticketKey, 'from', originalSp, 'to', newSp);
        
        planningSpOverrides[ticketKey] = newSp;
        sessionStorage.setItem('planning_sp_overrides', JSON.stringify(planningSpOverrides));
        
        // NEW: Track for Jira commit
        if (!window.pendingJiraChanges[ticketKey]) {{
            window.pendingJiraChanges[ticketKey] = {{}};
        }}
        
        if (newSp !== originalSp) {{
            window.pendingJiraChanges[ticketKey].story_points = {{
                old: originalSp,
                new: newSp
            }};
        }} else {{
            delete window.pendingJiraChanges[ticketKey].story_points;
            if (Object.keys(window.pendingJiraChanges[ticketKey]).length === 0) {{
                delete window.pendingJiraChanges[ticketKey];
            }}
        }}
        
        sessionStorage.setItem('pending_jira_changes', JSON.stringify(window.pendingJiraChanges));
        
        if (typeof updatePendingChangesBadge === 'function') {{
            updatePendingChangesBadge();
        }}
        
        var parentRow = this.closest('div[data-layout-version="GRID_V2"]');
        if (parentRow) {{
            var spDisplay = parentRow.querySelector('div[style*="display: flex"][style*="gap: 4px"][style*="white-space: nowrap"]');
            if (spDisplay) {{
                spDisplay.innerHTML = '<span style="color: #999; text-decoration: line-through; font-size: 10px;">' + originalSp + '</span>'
                    + ' <span style="color: #0969da; font-weight: 700; font-size: 12px;">' + newSp + ' SP</span>'
                    + '<input type="number" step="0.5" class="planning-sp-input" data-key="' + ticketKey + '" data-original-sp="' + originalSp + '" placeholder="New" style="width: 45px; font-size: 10px; padding: 2px 4px; border: 1px solid #d0d7de; border-radius: 3px; color: #0969da; margin-left: 4px;">';
                
                var newInput = spDisplay.querySelector('.planning-sp-input');
                attachSingleSpInputListener(newInput, ticketKey, originalSp);
            }}
        }}
        
        updatePlanningCapacityChart();
        this.value = '';
    }});
    
    input.addEventListener('focus', function() {{
        this.select();
    }});
}}

function resetAllAssignments() {{
    if (!confirm('Reset all experimental assignments AND SP changes to original values?')) return;
    
    planningAssignmentOverrides = {{}};
    planningSpOverrides = {{}};
    planningVacationDays = {{}};
    planningTeamHolidayDays = {{}};
    planningEngineerToLead = {{}};
    sessionStorage.removeItem('planning_assignment_overrides');
    sessionStorage.removeItem('planning_sp_overrides');
    sessionStorage.removeItem('planning_vacation_days');
    sessionStorage.removeItem('planning_team_holidays');
    sessionStorage.removeItem('planning_engineer_to_lead');
    
    console.log('[Planning] All assignments, SP changes, and time off reset');
    
    // Re-render the entire planning view
    var planningData = data.planning_data || null;
    if (!planningData) {{
        planningData = createMockPlanningData();
    }}
    renderPlanningView(planningData);
}}

// ── Time Off Management ────────────────────────────────────────────────

function openTimeOffModal() {{
    // CRITICAL: Defensive check - restore filter if unexpectedly null
    if (planningLeadFilter === null) {{
        console.error('[Planning] ⚠️⚠️⚠️ Filter is NULL in openTimeOffModal!');
        console.error('[Planning] Attempting to restore from sessionStorage...');
        try {{
            var savedFilter = sessionStorage.getItem('planning_lead_filter_autoreload');
            if (savedFilter) {{
                planningLeadFilter = JSON.parse(savedFilter);
                console.log('[Planning] ✅ Restored filter:', planningLeadFilter);
            }} else {{
                console.error('[Planning] ❌ No saved filter found! Using null (all engineers)');
            }}
        }} catch(ex) {{
            console.error('[Planning] ❌ Failed to restore filter:', ex);
        }}
    }}
    
    var cap = calculatePlanningCapacity();
    var engineers = cap.engineers.map(function(e) {{ return e.name; }}).sort();
    
    // Determine current team context
    var teamLabel = 'Full Sprint (All Engineers)';
    var teamKey = 'Full Sprint';
    if (planningLeadFilter && planningLeadFilter.length > 0) {{
        if (planningLeadFilter.length === 1) {{
            teamLabel = planningLeadFilter[0] + "'s Team";
            teamKey = planningLeadFilter[0];
            
            // CRITICAL: Save engineer-to-lead mapping for this team
            engineers.forEach(function(engName) {{
                planningEngineerToLead[engName] = teamKey;
            }});
            sessionStorage.setItem('planning_engineer_to_lead', JSON.stringify(planningEngineerToLead));
            console.log('[Planning] Saved', engineers.length, 'engineers to lead:', teamKey);
        }} else {{
            teamLabel = planningLeadFilter.join(', ') + ' Teams';
            teamKey = planningLeadFilter.join('|');
        }}
    }}
    
    var currentTeamHoliday = planningTeamHolidayDays[teamKey] || 0;
    
    var modalHtml = '<div id="timeoff-modal" style="position: fixed; top: 0; left: 0; right: 0; bottom: 0; background: rgba(0,0,0,0.5); display: flex; align-items: center; justify-content: center; z-index: 10000;">';
    modalHtml += '<div style="background: white; border-radius: 12px; padding: 24px; max-width: 500px; width: 90%; max-height: 80vh; overflow-y: auto; box-shadow: 0 20px 50px rgba(0,0,0,0.3); position: relative;">';
    
    // X close button at top right
    modalHtml += '<button type="button" onclick="closeTimeOffModal()" style="position: absolute; top: 16px; right: 16px; background: #f5f5f5; border: none; font-size: 20px; color: #666; cursor: pointer; line-height: 1; padding: 4px; width: 28px; height: 28px; display: flex; align-items: center; justify-content: center; border-radius: 6px;">×</button>';
    
    // Header
    modalHtml += '<h3 style="margin: 0 0 8px 0; font-size: 18px; font-weight: 700; color: #111; padding-right: 40px;">⏱️ Manage Time Off</h3>';
    modalHtml += '<p style="margin: 0 0 4px 0; font-size: 13px; color: #666;">1 day = 1 SP reduction in capacity</p>';
    modalHtml += '<p style="margin: 0 0 24px 0; font-size: 12px; color: #0284c7; font-weight: 600;">📋 Planning for: ' + teamLabel + '</p>';
    
    // Team-wide holidays
    modalHtml += '<div style="margin-bottom: 24px; padding: 16px; background: #f0f9ff; border-radius: 8px; border: 1px solid #bae6fd;">';
    modalHtml += '<div style="font-size: 14px; font-weight: 600; color: #0284c7; margin-bottom: 8px;">🏖️ Team Holidays (applies to this team)</div>';
    modalHtml += '<input type="number" id="team-holidays-input" data-team-key="' + teamKey + '" value="' + currentTeamHoliday + '" min="0" step="1" style="width: 100px; padding: 6px 8px; border: 1px solid #d0d7de; border-radius: 4px; font-size: 13px;" placeholder="Days">';
    modalHtml += '<span style="margin-left: 8px; font-size: 13px; color: #666;">days off (entire team)</span>';
    modalHtml += '</div>';
    
    // Per-engineer vacation
    modalHtml += '<div style="font-size: 14px; font-weight: 600; color: #333; margin-bottom: 12px;">👤 Individual Vacation</div>';
    modalHtml += '<div style="max-height: 300px; overflow-y: auto; border: 1px solid #e5e7eb; border-radius: 6px; padding: 8px;">';
    
    engineers.forEach(function(engName) {{
        var currentDays = planningVacationDays[engName] || 0;
        modalHtml += '<div style="display: flex; justify-content: space-between; align-items: center; padding: 8px; border-bottom: 1px solid #f0f2f5;">';
        modalHtml += '<span style="font-size: 13px; color: #333; font-weight: 500;">' + engName + '</span>';
        modalHtml += '<div style="display: flex; align-items: center; gap: 8px;">';
        modalHtml += '<input type="number" class="engineer-vacation-input" data-engineer="' + engName + '" value="' + currentDays + '" min="0" step="1" style="width: 80px; padding: 4px 6px; border: 1px solid #d0d7de; border-radius: 4px; font-size: 12px;" placeholder="0">';
        modalHtml += '<span style="font-size: 12px; color: #999;">days</span>';
        modalHtml += '</div>';
        modalHtml += '</div>';
    }});
    
    modalHtml += '</div>';
    
    // Buttons
    modalHtml += '<div style="display: flex; gap: 12px; margin-top: 24px; justify-content: flex-end;">';
    modalHtml += '<button type="button" onclick="closeTimeOffModal()" style="padding: 8px 16px; background: #f5f5f5; border: 1px solid #d0d7de; border-radius: 6px; font-size: 13px; font-weight: 600; color: #666; cursor: pointer;">Cancel</button>';
    modalHtml += '<button type="button" onclick="saveTimeOff()" style="padding: 8px 16px; background: #0ea5e9; border: none; border-radius: 6px; font-size: 13px; font-weight: 600; color: white; cursor: pointer;">Save</button>';
    modalHtml += '</div>';
    
    modalHtml += '</div>';
    modalHtml += '</div>';
    
    document.body.insertAdjacentHTML('beforeend', modalHtml);
}}

function closeTimeOffModal() {{
    var modal = document.getElementById('timeoff-modal');
    if (modal) modal.remove();
}}

function saveTimeOff() {{
    // Save team holidays for the current team context
    var teamInput = document.getElementById('team-holidays-input');
    if (teamInput) {{
        var teamKey = teamInput.getAttribute('data-team-key');
        var days = parseFloat(teamInput.value) || 0;
        if (days > 0) {{
            planningTeamHolidayDays[teamKey] = days;
        }} else {{
            delete planningTeamHolidayDays[teamKey];
        }}
        sessionStorage.setItem('planning_team_holidays', JSON.stringify(planningTeamHolidayDays));
    }}
    
    // Save per-engineer vacation
    document.querySelectorAll('.engineer-vacation-input').forEach(function(input) {{
        var engName = input.getAttribute('data-engineer');
        var days = parseFloat(input.value) || 0;
        if (days > 0) {{
            planningVacationDays[engName] = days;
        }} else {{
            delete planningVacationDays[engName];
        }}
    }});
    sessionStorage.setItem('planning_vacation_days', JSON.stringify(planningVacationDays));
    
    console.log('[Planning] Saved time off - Team holidays:', planningTeamHolidayDays, 'Individual vacation:', planningVacationDays);
    
    // Update capacity chart
    updatePlanningCapacityChart();
    
    closeTimeOffModal();
}}

// ── Planning Report Generation ─────────────────────────────────────────

function generatePlanningReport() {{
    var reportLines = [];
    var hasChanges = false;
    
    reportLines.push('═══════════════════════════════════════════════════');
    reportLines.push('📋 SPRINT PLANNING REPORT');
    reportLines.push('═══════════════════════════════════════════════════');
    reportLines.push('Generated: ' + new Date().toLocaleString());
    reportLines.push('');
    
    // Section 1: Engineer Reassignments
    var reassignCount = Object.keys(planningAssignmentOverrides).length;
    if (reassignCount > 0) {{
        hasChanges = true;
        reportLines.push('🔄 ENGINEER REASSIGNMENTS (' + reassignCount + ' tickets)');
        reportLines.push('───────────────────────────────────────────────────');
        Object.keys(planningAssignmentOverrides).sort().forEach(function(ticketKey) {{
            var newEngineer = planningAssignmentOverrides[ticketKey];
            reportLines.push('  ' + ticketKey + ' → ' + newEngineer);
        }});
        reportLines.push('');
    }}
    
    // Section 2: SP Changes
    var spChangeCount = Object.keys(planningSpOverrides).length;
    if (spChangeCount > 0) {{
        hasChanges = true;
        reportLines.push('📊 STORY POINT CHANGES (' + spChangeCount + ' tickets)');
        reportLines.push('───────────────────────────────────────────────────');
        Object.keys(planningSpOverrides).sort().forEach(function(ticketKey) {{
            var newSp = planningSpOverrides[ticketKey];
            reportLines.push('  ' + ticketKey + ' → ' + newSp + ' SP');
        }});
        reportLines.push('');
    }}
    
    // Section 3: Team Holidays
    var teamHolidayCount = Object.keys(planningTeamHolidayDays).length;
    if (teamHolidayCount > 0) {{
        hasChanges = true;
        reportLines.push('🏖️ TEAM HOLIDAYS (' + teamHolidayCount + ' teams)');
        reportLines.push('───────────────────────────────────────────────────');
        Object.keys(planningTeamHolidayDays).sort().forEach(function(leadName) {{
            var days = planningTeamHolidayDays[leadName];
            reportLines.push('  ' + leadName + "'s Team → " + days + ' days');
        }});
        reportLines.push('');
    }}
    
    // Section 4: Individual Vacation
    var vacationCount = Object.keys(planningVacationDays).length;
    if (vacationCount > 0) {{
        hasChanges = true;
        reportLines.push('👤 INDIVIDUAL VACATION (' + vacationCount + ' engineers)');
        reportLines.push('───────────────────────────────────────────────────');
        Object.keys(planningVacationDays).sort().forEach(function(engName) {{
            var days = planningVacationDays[engName];
            reportLines.push('  ' + engName + ' → ' + days + ' days');
        }});
        reportLines.push('');
    }}
    
    // Section 5: Capacity Summary (already filtered by calculatePlanningCapacity)
    var cap = calculatePlanningCapacity();
    
    // Use engineers directly - they're already filtered by selected lead(s) in calculatePlanningCapacity
    var reportEngineers = cap.engineers;
    var filterNote = '';
    
    if (planningLeadFilter && planningLeadFilter.length > 0) {{
        filterNote = ' (Filtered: ' + planningLeadFilter.join(', ') + ')';
    }}
    
    if (reportEngineers.length > 0) {{
        reportLines.push('📈 CAPACITY SUMMARY' + filterNote);
        reportLines.push('───────────────────────────────────────────────────');
        reportLines.push('  Total Engineers: ' + reportEngineers.length);
        
        // Count by category
        var criticalCount = reportEngineers.filter(function(e) {{ return e.category === 'Critical'; }}).length;
        var atRiskCount = reportEngineers.filter(function(e) {{ return e.category === 'At Risk'; }}).length;
        var healthyCount = reportEngineers.filter(function(e) {{ return e.category === 'Healthy'; }}).length;
        var underCount = reportEngineers.filter(function(e) {{ return e.category === 'Under'; }}).length;
        
        reportLines.push('  Critical (≥15 SP): ' + criticalCount + ' engineers');
        reportLines.push('  At Risk (10-14 SP): ' + atRiskCount + ' engineers');
        reportLines.push('  Healthy (6-9 SP): ' + healthyCount + ' engineers');
        reportLines.push('  Under (≤5 SP): ' + underCount + ' engineers');
        reportLines.push('');
    }}
    
    if (!hasChanges) {{
        reportLines.push('ℹ️  No changes made yet.');
        reportLines.push('   Make some planning adjustments first, then generate a report.');
        reportLines.push('');
    }}
    
    reportLines.push('═══════════════════════════════════════════════════');
    reportLines.push('💡 NEXT STEPS:');
    reportLines.push('   1. Review the changes above');
    reportLines.push('   2. Copy this report (button below)');
    reportLines.push('   3. Manually update tickets in Jira');
    reportLines.push('═══════════════════════════════════════════════════');
    
    var reportText = reportLines.join('\\n');
    
    // Display report in modal
    var modalHtml = '<div id="report-modal" style="position: fixed; top: 0; left: 0; right: 0; bottom: 0; background: rgba(0,0,0,0.5); display: flex; align-items: center; justify-content: center; z-index: 10000;">';
    modalHtml += '<div style="background: white; border-radius: 12px; padding: 24px; max-width: 800px; width: 90%; max-height: 80vh; overflow-y: auto; box-shadow: 0 20px 50px rgba(0,0,0,0.3); position: relative;">';
    
    // X close button
    modalHtml += '<button type="button" onclick="closeReportModal()" style="position: absolute; top: 16px; right: 16px; background: #f5f5f5; border: none; font-size: 20px; color: #666; cursor: pointer; line-height: 1; padding: 4px; width: 28px; height: 28px; display: flex; align-items: center; justify-content: center; border-radius: 6px;">×</button>';
    
    // Header
    modalHtml += '<h3 style="margin: 0 0 16px 0; font-size: 18px; font-weight: 700; color: #111; padding-right: 40px;">📋 Sprint Planning Report</h3>';
    
    // Report content
    modalHtml += '<pre style="background: #f6f8fa; padding: 16px; border-radius: 6px; font-family: monospace; font-size: 12px; line-height: 1.6; overflow-x: auto; white-space: pre-wrap; word-wrap: break-word;">' + reportText + '</pre>';
    
    // Buttons
    modalHtml += '<div style="display: flex; gap: 12px; margin-top: 16px; justify-content: flex-end;">';
    modalHtml += '<button type="button" onclick="closeReportModal()" style="padding: 8px 16px; background: #f5f5f5; border: 1px solid #d0d7de; border-radius: 6px; font-size: 13px; font-weight: 600; color: #666; cursor: pointer;">Close</button>';
    modalHtml += '<button type="button" onclick="downloadReport()" style="padding: 8px 16px; background: #22c55e; border: none; border-radius: 6px; font-size: 13px; font-weight: 600; color: white; cursor: pointer;">💾 Download Report</button>';
    modalHtml += '</div>';
    
    modalHtml += '</div>';
    modalHtml += '</div>';
    
    document.body.insertAdjacentHTML('beforeend', modalHtml);
    
    // Store report text for copying
    window.currentReportText = reportText;
}}

function closeReportModal() {{
    var modal = document.getElementById('report-modal');
    if (modal) modal.remove();
}}

function downloadReport() {{
    if (!window.currentReportText) return;
    
    // Create download link
    var timestamp = new Date().toISOString().split('T')[0];
    var filename = 'sprint-planning-report-' + timestamp + '.txt';
    var blob = new Blob([window.currentReportText], {{ type: 'text/plain' }});
    var url = URL.createObjectURL(blob);
    
    var a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
    
    // Show success feedback
    var btn = event.target;
    var originalText = btn.innerHTML;
    btn.innerHTML = '✅ Downloaded!';
    btn.style.background = '#16a34a';
    setTimeout(function() {{
        btn.innerHTML = originalText;
        btn.style.background = '#22c55e';
    }}, 2000);
}}


// ── Global hover handlers for planning capacity (attached once) ────────────
// These use event delegation so they work even after re-renders
(function() {{
    var hoverHandlersAttached = false;
    
    window.attachPlanningCapacityHoverListeners = function() {{
        if (hoverHandlersAttached) return;  // Only attach once
        hoverHandlersAttached = true;
        
        // Hover on donut segments
        document.addEventListener('mouseover', function(e) {{
            var seg = e.target.closest('.planning-cap-segment');
            if (!seg || _clickedCard) return;
            
            var label = seg.getAttribute('data-label') || '';
            var engineers = [];
            try {{ engineers = JSON.parse(seg.getAttribute('data-engineers') || '[]'); }} catch(ex) {{}}
            
            if (engineers.length === 0) return;
            
            var rows = engineers.map(function(eng) {{
                var tickets = eng.tickets.map(function(t) {{
                    return '<div style="padding:4px 0;border-bottom:1px solid #2d3a52;">'
                         + '<a href="' + t.url + '" target="_blank" style="font-size:11px;font-weight:600;color:#58a6ff;text-decoration:none;">' + t.key + '</a>'
                         + '<div style="font-size:10px;margin-top:2px;display:flex;gap:8px;">'
                         + '<span style="color:#ff8c00;font-weight:600;">📊 ' + (t.sp || 0) + ' SP</span>'
                         + '<span style="color:#00c853;font-weight:600;">📋 ' + (t.status || 'Unknown') + '</span>'
                         + '</div>'
                         + '</div>';
                }}).join('');
                
                return '<div style="margin-bottom:12px;"><div style="font-size:12px;font-weight:700;color:#e6edf3;margin-bottom:4px;">' + eng.name + ' (' + eng.sp + ' SP)</div><div style="max-height:120px;overflow-y:auto;">' + tickets + '</div></div>';
            }}).join('');
            
            var html = '<div style="font-size:11px;font-weight:700;color:#ffa657;text-transform:uppercase;margin-bottom:10px;">' + label + ' Engineers (' + engineers.length + ')</div><div style="max-height:300px;overflow-y:auto;">' + rows + '</div>';
            _showCard(html, seg);
        }});
        
        document.addEventListener('mouseout', function(e) {{
            if (e.target.closest('.planning-cap-segment') && !_clickedCard) {{
                // CRITICAL FIX: Give user 300ms to move from segment to hover card
                // Otherwise card disappears before they can click it
                _hoverTimeout = setTimeout(function() {{
                    // Only hide if mouse is NOT over the hover card
                    if (!hoverCard.matches(':hover')) {{
                        hoverCard.classList.remove('visible');
                    }}
                }}, 300);  // 300ms delay to reach card
            }}
        }});
        
        // Hover on engineer NAME only (not entire row)
        document.addEventListener('mouseover', function(e) {{
            var nameEl = e.target.closest('.planning-eng-name');
            if (!nameEl || _clickedCard) return;
            
            // Get the row from the name element
            var row = nameEl.closest('.planning-eng-row');
            if (!row) return;
            
            var engName = row.getAttribute('data-engineer');
            var cap = calculatePlanningCapacity();
            var eng = cap.engineers.find(function(e) {{ return e.name === engName; }});
            if (!eng) return;
            
            var tickets = eng.tickets.map(function(t) {{
                // Use overridden SP if exists, otherwise original
                var displaySp = planningSpOverrides[t.key] !== undefined ? planningSpOverrides[t.key] : (t.sp || 0);
                
                return '<div style="padding:4px 0;border-bottom:1px solid #2d3a52;">'
                     + '<a href="' + t.url + '" target="_blank" style="font-size:11px;font-weight:600;color:#58a6ff;text-decoration:none;">' + t.key + '</a>'
                     + '<div style="font-size:10px;color:#aaa;margin-top:2px;">' + t.summary.substring(0, 50) + (t.summary.length > 50 ? '...' : '') + '</div>'
                     + '<div style="font-size:10px;margin-top:2px;display:flex;gap:8px;">'
                     + '<span style="color:#ff8c00;font-weight:600;">📊 ' + displaySp + ' SP</span>'
                     + '<span style="color:#00c853;font-weight:600;">📋 ' + (t.status || 'Unknown') + '</span>'
                     + '<span style="color:#999;">📝 ' + (t.type || 'Task') + '</span>'
                     + '</div>'
                     + '</div>';
            }}).join('');
            
            var color = eng.category === 'Critical' ? '#cf222e' : 
                        eng.category === 'At Risk' ? '#d29922' :
                        eng.category === 'Under' ? '#0ea5e9' : '#2da44e';
            
            // Build hover card content
            var html = '<div style="font-size:13px;font-weight:700;color:' + color + ';margin-bottom:8px;">' + eng.name + ' - ' + eng.sp + ' SP (' + eng.category + ')</div>';
            
            // Add time off info if any vacation exists (with error handling)
            try {{
                if (eng.vacationSp > 0) {{
                    html += '<div style="font-size:11px;color:#666;margin-bottom:8px;padding:6px;background:#f8f9fa;border-radius:4px;">';
                    html += '⏱️ Time Off: ' + eng.vacationSp + ' days';
                    
                    // Show breakdown if both individual and team holidays exist
                    var individualDays = (typeof planningVacationDays !== 'undefined' && planningVacationDays[eng.name]) ? planningVacationDays[eng.name] : 0;
                    var teamHolidayDays = 0;
                    
                    // Find team holiday for this engineer
                    if (typeof planningEngineerToLead !== 'undefined' && typeof planningTeamHolidays !== 'undefined') {{
                        var engLead = planningEngineerToLead[eng.name];
                        if (engLead && planningTeamHolidays[engLead]) {{
                            teamHolidayDays = planningTeamHolidays[engLead];
                        }}
                    }}
                    
                    if (individualDays > 0 && teamHolidayDays > 0) {{
                        html += ' (' + individualDays + ' vacation + ' + teamHolidayDays + ' team holiday)';
                    }} else if (individualDays > 0) {{
                        html += ' (vacation)';
                    }} else if (teamHolidayDays > 0) {{
                        html += ' (team holiday)';
                    }}
                    
                    html += '</div>';
                }}
            }} catch(e) {{
                console.error('[Planning] Error adding vacation info to hover:', e);
                // Continue without vacation info if error
            }}
            
            html += '<div style="font-size:11px;color:#aaa;margin-bottom:8px;">' + eng.tickets.length + ' tickets</div><div style="max-height:300px;overflow-y:auto;">' + tickets + '</div>';
            _showCard(html, nameEl);
        }});
        
        document.addEventListener('mouseout', function(e) {{
            if (e.target.closest('.planning-eng-name') && !_clickedCard) {{
                _scheduleHide();
            }}
        }});
    }};
    
    // Call on page load
    if (document.readyState === 'loading') {{
        document.addEventListener('DOMContentLoaded', window.attachPlanningCapacityHoverListeners);
    }} else {{
        window.attachPlanningCapacityHoverListeners();
    }}
}})();

// ══════════════════════════════════════════════════════════════════════════
// JIRA COMMIT FUNCTIONS
// ══════════════════════════════════════════════════════════════════════════

// Restore pending changes from sessionStorage on page load
(function() {{
    try {{
        var saved = sessionStorage.getItem('pending_jira_changes');
        if (saved) {{
            window.pendingJiraChanges = JSON.parse(saved);
            console.log('[Jira Commit] Restored', Object.keys(window.pendingJiraChanges).length, 'pending changes');
            // Update badge after Planning tab renders
            setTimeout(updatePendingChangesBadge, 500);
        }}
    }} catch(ex) {{
        console.error('[Jira Commit] Error restoring pending changes:', ex);
    }}
}})();

// Update the pending changes badge counter
function updatePendingChangesBadge() {{
    var count = Object.keys(window.pendingJiraChanges || {{}}).length;
    var btn = document.getElementById('commitChangesBtn');
    var badge = document.getElementById('commitBadge');
    
    console.log('[Jira Commit] Updating badge - pending changes:', count, 'button found:', !!btn, 'badge found:', !!badge);
    
    if (!btn || !badge) {{
        console.log('[Jira Commit] Button or badge not found in DOM yet');
        return;
    }}
    
    if (count > 0) {{
        // Enable button
        btn.disabled = false;
        btn.style.cursor = 'pointer';
        btn.style.opacity = '1';
        btn.onmouseover = function() {{
            this.style.backgroundColor = '#d97706';
            this.style.boxShadow = '0 3px 6px rgba(245,158,11,0.4)';
            this.style.transform = 'translateY(-1px)';
        }};
        btn.onmouseout = function() {{
            this.style.backgroundColor = '#f59e0b';
            this.style.boxShadow = '0 1px 2px rgba(0,0,0,0.05)';
            this.style.transform = 'translateY(0)';
        }};
        
        // Show badge
        badge.style.display = 'block';
        badge.textContent = count;
    }} else {{
        // Disable button
        btn.disabled = true;
        btn.style.cursor = 'not-allowed';
        btn.style.opacity = '0.5';
        btn.onmouseover = null;
        btn.onmouseout = null;
        
        // Hide badge
        badge.style.display = 'none';
    }}
}}

// Open review dialog to show all pending changes before committing
function openCommitReviewDialog() {{
    var count = Object.keys(window.pendingJiraChanges || {{}}).length;
    
    if (count === 0) {{
        alert('No pending changes to commit.');
        return;
    }}
    
    // Build modal HTML
    var modalHtml = '<div id="commit-review-modal" style="position: fixed; top: 0; left: 0; right: 0; bottom: 0; background: rgba(0,0,0,0.5); display: flex; align-items: center; justify-content: center; z-index: 10000;">';
    modalHtml += '<div style="background: white; border-radius: 12px; padding: 24px; max-width: 700px; width: 90%; max-height: 80vh; overflow-y: auto; box-shadow: 0 20px 50px rgba(0,0,0,0.3); position: relative;">';
    
    // Close button
    modalHtml += '<button type="button" onclick="closeCommitReviewDialog()" style="position: absolute; top: 16px; right: 16px; background: #f5f5f5; border: none; font-size: 20px; color: #666; cursor: pointer; line-height: 1; padding: 4px; width: 28px; height: 28px; display: flex; align-items: center; justify-content: center; border-radius: 6px;">×</button>';
    
    // Header
    modalHtml += '<h3 style="margin: 0 0 8px 0; font-size: 18px; font-weight: 700; color: #111; padding-right: 40px;">📋 Review Changes Before Committing</h3>';
    modalHtml += '<p style="margin: 0 0 24px 0; font-size: 13px; color: #666;">Review all changes before committing to Jira</p>';
    
    // Warning banner
    modalHtml += '<div style="margin-bottom: 20px; padding: 12px 16px; background: #fffbeb; border: 1px solid #fbbf24; border-radius: 8px; display: flex; align-items: start; gap: 12px;">';
    modalHtml += '<span style="font-size: 20px; flex-shrink: 0;">⚠️</span>';
    modalHtml += '<div style="font-size: 13px; color: #92400e;">';
    modalHtml += '<div style="font-weight: 600; margin-bottom: 4px;">These changes will be committed to Jira</div>';
    modalHtml += '<div>Make sure all changes are correct before proceeding.</div>';
    modalHtml += '</div>';
    modalHtml += '</div>';
    
    // Changes list
    modalHtml += '<div style="border: 1px solid #e5e7eb; border-radius: 8px; overflow: hidden;">';
    
    var tickets = Object.keys(window.pendingJiraChanges).sort();
    tickets.forEach(function(ticketKey, idx) {{
        var changes = window.pendingJiraChanges[ticketKey];
        var isLast = idx === tickets.length - 1;
        
        modalHtml += '<div style="padding: 16px; ' + (isLast ? '' : 'border-bottom: 1px solid #e5e7eb;') + '">';
        
        // Ticket key header
        modalHtml += '<div style="font-size: 14px; font-weight: 700; color: #0969da; margin-bottom: 10px;">' + ticketKey + '</div>';
        
        // Assignee change
        if (changes.assignee) {{
            modalHtml += '<div style="display: flex; align-items: center; gap: 8px; font-size: 13px; margin-bottom: 8px;">';
            modalHtml += '<span style="color: #666; min-width: 100px;">👤 Assignee:</span>';
            modalHtml += '<span style="color: #999; text-decoration: line-through;">' + changes.assignee.old + '</span>';
            modalHtml += '<span style="color: #666;">→</span>';
            modalHtml += '<span style="color: #059669; font-weight: 600;">' + changes.assignee.new + '</span>';
            modalHtml += '</div>';
        }}
        
        // Story Points change
        if (changes.story_points) {{
            modalHtml += '<div style="display: flex; align-items: center; gap: 8px; font-size: 13px;">';
            modalHtml += '<span style="color: #666; min-width: 100px;">📊 Story Points:</span>';
            modalHtml += '<span style="color: #999; text-decoration: line-through;">' + changes.story_points.old + '</span>';
            modalHtml += '<span style="color: #666;">→</span>';
            modalHtml += '<span style="color: #059669; font-weight: 600;">' + changes.story_points.new + '</span>';
            modalHtml += '</div>';
        }}
        
        modalHtml += '</div>';
    }});
    
    modalHtml += '</div>';
    
    // Summary count
    modalHtml += '<div style="margin-top: 16px; padding: 12px; background: #f8f9fa; border-radius: 6px; font-size: 13px; color: #666; text-align: center;">';
    modalHtml += '<strong style="color: #111;">' + count + '</strong> ticket' + (count === 1 ? '' : 's') + ' with changes';
    modalHtml += '</div>';
    
    // Buttons
    modalHtml += '<div style="display: flex; gap: 12px; margin-top: 24px; justify-content: flex-end;">';
    modalHtml += '<button type="button" onclick="closeCommitReviewDialog()" style="padding: 8px 16px; background: #f5f5f5; border: 1px solid #d0d7de; border-radius: 6px; font-size: 13px; font-weight: 600; color: #666; cursor: pointer;">Cancel</button>';
    modalHtml += '<button type="button" onclick="commitToJira()" style="padding: 8px 16px; background: #f59e0b; border: none; border-radius: 6px; font-size: 13px; font-weight: 600; color: white; cursor: pointer;">Commit to Jira →</button>';
    modalHtml += '</div>';
    
    modalHtml += '</div>';
    modalHtml += '</div>';
    
    document.body.insertAdjacentHTML('beforeend', modalHtml);
}}

// Close the review dialog
function closeCommitReviewDialog() {{
    var modal = document.getElementById('commit-review-modal');
    if (modal) modal.remove();
}}

// Commit changes to Jira (placeholder for Phase 3)
function commitToJira() {{
    console.log('[Jira Commit] Commit button clicked - Phase 3 will implement actual API calls');
    alert('Phase 3: Jira API integration coming next!\\n\\nFor now, this is a safe placeholder.');
    closeCommitReviewDialog();
}}

</script>

</body>
</html>""", mimetype="text/html")


if __name__ == "__main__":
    app.run(debug=True, use_reloader=False)