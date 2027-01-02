// What the cards ask the bridge. The bridge's own code decides what a yes may
// cover, checks it again after the answer and records it. The program is fixed
// text given to Python directly, so this add-on leaves no command behind that
// would approve something without asking.

// Use the Python that Agent Bridge recorded at setup, as its other launchers do.
export const launcher = '. "$1/bin/agent-bridge-python" && agent_bridge_resolve_python || exit 3; exec "$PY" -I -B - "$@"'

export const program = `
import datetime, hashlib, json, os, re, sys
bridge, action, *given = sys.argv[1:]
sys.path.insert(0, os.path.join(bridge, "src"))
def reply(**fields):
    print(json.dumps(fields)); raise SystemExit(0)
try:
    from pathlib import Path
    from agent_bridge import drift, one_yes, operator_settings, review_approval, send_binding
    from agent_bridge.orchestration import config as orchestration_config
except ImportError:
    reply(error="This Agent Bridge is too old for this card. Update it first.")
stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
try:
    path = drift.discover_config(None)
    if path is None:
        reply(error="Agent Bridge is not set up to hand off work on this computer.")
    config = orchestration_config.load(path)
except (OSError, ValueError):
    reply(error="The Agent Bridge settings could not be read. Run setup again.")
root, database, queue = str(config.state_root), str(config.capacity_db), Path(config.execution_queue_root)

def show_review(job):
    receipt = review_approval.refused_review(queue, job)
    parts = {"brief": "the review brief", "prompt": "the bridge's own instructions", "diff": "the list of changes"}
    places = [{"kind": p["class"], "file": p["side"] in ("head", "base"),
               "where": p["path"] if p["side"] in ("head", "base") else parts[p["side"]],
               "old": p["side"] == "base", "line": p["line"]} for p in receipt["identifier_locations"]]
    reply(seen=review_approval.seen(receipt), ref=job[:8], company=review_approval._COMPANY[receipt["reviewer_provider"]],
          project=send_binding.safe_review_path(receipt["repo"]).split("/")[-1],
          commits=receipt["base"][:8] + " to " + receipt["head"][:8], places=places)

def approve_review(job, seen):
    receipt = review_approval.refused_review(queue, job)
    ref = "operator-card:" + job + ":" + stamp
    review_approval.grant_shown(receipt, seen, approval_ref=ref,
                                record=lambda: one_yes.record_review(root, job[:8], approval_ref=ref))
    reply(approved=True)

# A folder's own name can hold an ID number. The card then can't show it, and says what to do instead.
def show_project(folder):
    if not os.path.isdir(folder):
        reply(error="That is not a folder on this computer.")
    shown = one_yes.project_request(root, folder)
    reply(**{**shown, "project": send_binding.safe_review_path(shown["project"])})

def approve_project(folder, seen, answer):
    one_yes.approve_project(root, folder, answer, seen=seen, approval_ref="operator-card:" + stamp)
    reply(approved=True)

def show_limit(service):
    shown = one_yes.limit_request(database, service)
    end = datetime.datetime.fromtimestamp(shown["until"]).astimezone()
    reply(when=end.strftime("%A, %B ") + str(end.day) + " at " + end.strftime("%I:%M %p %Z").lstrip("0"), **shown)

def approve_limit(service, seen):
    one_yes.approve_limit(root, database, service, seen=seen, approval_ref="operator-card:" + stamp)
    reply(approved=True)

# Given the mark of the lines already shown, name the ones added since. A log
# that was replaced no longer matches its mark, so all of it is shown again.
def recent(before):
    try:  # Only a log that nobody else could have written.
        text = operator_settings._read_trusted(os.path.join(root, one_yes.LOG_FILE))
    except operator_settings._Refused:
        reply(error="The record of your approvals is a link, or other accounts can change it.")
    lines = (text or "").encode("utf-8").splitlines(keepends=True)
    def mark(count):
        return str(count) + ":" + hashlib.sha256(b"".join(lines[:count])).hexdigest()
    def name(line):
        # One damaged line must not hide the rest, and is itself worth a look.
        try:
            row = json.loads(line)
            service = one_yes.SERVICES.get(row.get("service"))
            if row.get("kind") == "review" and re.fullmatch("[0-9a-f]{8}", row["review"]):
                return "sending review " + row["review"]
            if service:
                return service + " usage limit"
            project = str(row["project"])
            return project if send_binding.safe_review_path(project) == project else "a project with a number in its name"
        except (AttributeError, KeyError, TypeError, ValueError):
            return "an entry that cannot be read"
    count = before.split(":")[0]
    count = int(count) if count.isdigit() and mark(int(count)) == before else 0
    # A long log comes in parts, because a reply has a size limit.
    end = min(count + 200, len(lines))
    reply(yeses=[name(line) for line in lines[count:end]], mark=mark(end), more=end < len(lines))

actions = {"show-review": show_review, "approve-review": approve_review, "show-project": show_project,
           "approve-project": approve_project, "show-limit": show_limit, "approve-limit": approve_limit,
           "recent": recent}
try:
    actions[action](*given)
except (one_yes.ApprovalError, review_approval.ApprovalError) as exc:
    reply(error=str(exc))
except (OSError, ValueError) as exc:
    reply(error="The bridge could not read or save that. Reason: " + (getattr(exc, "strerror", None) or type(exc).__name__))
`
