"""
qa_push.py - sends the open-bug totals (by component and severity) to Power Automate,
which writes them into the SharePoint "Bug Totals" list.

ADDITIVE and OFF BY DEFAULT: nothing here runs unless you turn it on.
  * It only READS Jira (one paginated query, like the QA page) and POSTs to your own Power Automate URL.
  * It never writes to Jira, and it never touches your Flask routes.

Settings (environment variables, put them next to your other Jira settings):
  MS_QA_WEBHOOK_URL   the Power Automate URL (a secret: never paste it in chat or commit it)
  MS_QA_PUSH          "1" to let the background loop send (set it on the SERVER only, not on your laptop)
  MS_QA_EVERY_MIN     minutes between sends, default 60 (every hour), minimum 30
  MS_QA_SLOTS         rows in the SharePoint list, default 40
  MS_QA_DEPRECATED    components shown as a separate "Deprecated" group, comma-separated,
                      default "Microservice- deprecated"

Try it without sending anything:   python qa_push.py --dry-run
Print the fixed part of the Jira link (for the SharePoint layout): python qa_push.py --prefix
Send once (needs MS_QA_WEBHOOK_URL): python qa_push.py --send
"""
import os
import sys
import json
import time
import threading
import datetime as _dt
from urllib.parse import quote

import requests

from config import JIRA_BASE_URL, SEVERITY_FIELD
try:
    from jira.client import paginate_jql_v3
except ImportError:
    from client import paginate_jql_v3
try:
    from jira.qa import QA_EXCLUDED_STATUSES
except ImportError:
    try:
        from qa import QA_EXCLUDED_STATUSES
    except ImportError:
        QA_EXCLUDED_STATUSES = '"Done","Cancelled","Canceled","Closed","Released","Completed","Rejected"'

SEVERITIES = ("Blocker", "Critical", "Major", "Minor", "Unclassified")
_LOCK_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".qa_push_last_run")


def _sev(f):
    sv = f.get(SEVERITY_FIELD)
    if isinstance(sv, dict):
        sv = sv.get("value") or sv.get("name", "")
    sv = str(sv).strip() if sv else ""
    return sv if sv in ("Blocker", "Critical", "Major", "Minor") else "Unclassified"


def _clean(s):
    return str(s).replace("\n", " ").strip()[:120]


def _jira_q(extra_jql=""):
    """The short, URL-encoded component part of a Jira search (" AND component = ..."). The fixed first part lives in the SharePoint layout, so each row stays well under 255 characters."""
    return quote(" AND " + extra_jql, safe="") if extra_jql else ""


def jira_prefix():
    """The fixed first part of every Jira link (open bugs in ENG). Used to build the SharePoint layout, so it always matches your QA page's definition of 'open'."""
    jql = f'project = ENG AND issuetype = Bug AND status NOT IN ({QA_EXCLUDED_STATUSES})'
    return JIRA_BASE_URL.rstrip("/") + "/issues/?jql=" + quote(jql, safe="")


def build_rows(issues, slots=40, deprecated=None, when=None):
    """Turn raw Jira issues into the fixed-size list of rows for SharePoint (ids 1..slots)."""
    dep = {d.strip().lower() for d in (deprecated if deprecated is not None
           else os.getenv("MS_QA_DEPRECATED", "Microservice- deprecated").split(",")) if d.strip()}
    per = {}                                   # component -> severity counts
    uniq = {s: 0 for s in SEVERITIES}          # each bug once, whatever its components
    for it in issues:
        f = it.get("fields", {})
        sev = _sev(f)
        uniq[sev] += 1
        names = [c.get("name", "").strip() for c in (f.get("components") or []) if isinstance(c, dict) and c.get("name")]
        for n in (names or ["(none)"]):
            per.setdefault(n, {s: 0 for s in SEVERITIES})[sev] += 1
    total = lambda d: sum(d.values())
    comps = sorted([(n, d) for n, d in per.items() if n != "(none)" and n.lower() not in dep], key=lambda x: (-total(x[1]), x[0].lower()))
    deps = sorted([(n, d) for n, d in per.items() if n.lower() in dep], key=lambda x: (-total(x[1]), x[0].lower()))
    nones = [("(none)", per["(none)"])] if "(none)" in per else []
    sizes = sorted((total(d) for _, d in comps), reverse=True)
    scale = max(20, int((sizes[1] if len(sizes) > 1 else (sizes[0] if sizes else 20)) * 1.1))   # the biggest component may overflow the bar, the rest stay readable
    stamp = (when or _dt.datetime.now(_dt.timezone.utc)).strftime("sent %b %d, %H:%M (UTC)")
    ordered = [("All open bugs (each once)", "Total", uniq)] \
        + [(n, "Component", d) for n, d in comps] + [(n, "Deprecated", d) for n, d in deps] + [("No component", "No component", d) for _, d in nones]
    if len(ordered) > slots:                                         # more components than rows: the tail is summed up, never dropped silently
        head, tail = ordered[:slots - 1], ordered[slots - 1:]
        merged = {s: sum(d[s] for _, _, d in tail) for s in SEVERITIES}
        head.append((f"Other ({len(tail)} components)", "Component", merged)); ordered = head
    rows = []
    for i in range(slots):
        if i < len(ordered):
            name, grp, d = ordered[i]
            clause = "" if grp == "Total" else ("component is EMPTY" if grp == "No component" else 'component = "%s"' % name.replace('"', '\\"'))
            q = "" if name.startswith("Other (") else _jira_q(clause)
            rows.append({"id": i + 1, "Title": _clean(name), "Group": grp, **{s: d[s] for s in SEVERITIES}, "Total": total(d),
                         "ScaleMax": scale, "SortOrder": i + 1, "JiraQ": q, "UpdatedAt": stamp})
        else:
            rows.append({"id": i + 1, "Title": "(empty)", "Group": "", **{s: 0 for s in SEVERITIES}, "Total": 0,
                         "ScaleMax": scale, "SortOrder": i + 1, "JiraQ": "", "UpdatedAt": ""})
    return rows


def fetch_issues():
    jql = f'project = ENG AND issuetype = Bug AND status NOT IN ({QA_EXCLUDED_STATUSES}) ORDER BY created ASC'
    return paginate_jql_v3(jql, ["components", SEVERITY_FIELD])


def push_once(send=True):
    """Read Jira, build the rows, and (if send) POST them. Returns a short text for the log. Sends nothing when Jira returned no bugs."""
    slots = int(os.getenv("MS_QA_SLOTS", "40"))
    issues = fetch_issues()
    if not issues:
        return "no bugs came back from Jira: nothing sent (the page keeps its last numbers)"
    rows = build_rows(issues, slots=slots)
    payload = {"qaBugs": {"version": 1, "sentAt": rows[0]["UpdatedAt"], "rows": rows}}
    used = sum(1 for r in rows if r["Title"] != "(empty)")
    if not send:
        return f"dry run: {len(issues)} open bugs, {used} rows would be sent (nothing was sent)"
    url = os.getenv("MS_QA_WEBHOOK_URL", "")
    if not url:
        return "MS_QA_WEBHOOK_URL is not set: nothing sent"
    r = requests.post(url, data=json.dumps(payload), headers={"Content-Type": "application/json"}, timeout=60)
    return f"sent {used} rows ({len(issues)} open bugs) to Power Automate: HTTP {r.status_code}"


def _recently_ran(every_min):
    try:
        return (time.time() - os.path.getmtime(_LOCK_FILE)) < every_min * 60 * 0.8     # several workers must not all send
    except OSError:
        return False


def _loop(every_min):
    time.sleep(90)
    while True:
        try:
            if not _recently_ran(every_min):
                open(_LOCK_FILE, "w").close()
                print("[qa_push]", push_once(True), flush=True)
        except Exception as e:                                       # never let this thread hurt the app
            print("[qa_push] failed:", e, flush=True)
        time.sleep(every_min * 60)


def start_background():
    """Call once at app start. Does nothing unless MS_QA_PUSH=1."""
    if os.getenv("MS_QA_PUSH", "").lower() not in ("1", "true", "yes", "on"):
        return False
    every = max(30, int(os.getenv("MS_QA_EVERY_MIN", "60")))
    threading.Thread(target=_loop, args=(every,), daemon=True, name="qa_push").start()
    return True


if __name__ == "__main__":
    if "--prefix" in sys.argv:
        print(jira_prefix())
    else:
        print(push_once(send="--send" in sys.argv))
