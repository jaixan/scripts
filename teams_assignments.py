#!/usr/bin/env python3
"""Download student submissions for Microsoft Teams assignments (Microsoft Graph).

Usage:
    python3 teams_assignments.py classes
    python3 teams_assignments.py assignments [CLASS]
    python3 teams_assignments.py download [CLASS] [ASSIGNMENT ...] [-o DIR] [--all-statuses]

CLASS and ASSIGNMENT match by id or by a case-insensitive part of the name.
When omitted, you pick from a numbered list ("download" also accepts "*" for
every assignment of the class).

Output layout:
    DIR/<Class>/<Assignment>/<Student>/<file>
    DIR/<Class>/<Assignment>/summary.csv   (status, submit date, late, file count)

By default only submissions handed in at least once (submitted / returned /
reassigned) are downloaded; --all-statuses also grabs files of students still
"working". Files already on disk are skipped, so re-running is cheap.

Sign-in uses the device-code flow (open a URL, type a code) as yourself, a
teacher of the class. The token is cached in ~/.cache/teams-assignments/.
By default the public "Microsoft Graph Command Line Tools" client id is used;
if your school blocks it, register your own app in Entra ID (public client,
delegated permissions below) and pass --client-id or set TEAMS_CLIENT_ID.

Delegated permissions: EduAssignments.Read, EduRoster.ReadBasic, Files.Read.All
Requires: pip install msal requests
"""
import argparse
import csv
import os
import re
import sys
from datetime import datetime
from pathlib import Path

import msal
import requests

GRAPH = "https://graph.microsoft.com/v1.0"
DEFAULT_CLIENT_ID = "14d82eec-204b-4c2f-b7e8-296a70dab67e"  # Microsoft Graph Command Line Tools
SCOPES = ["EduAssignments.Read", "EduRoster.ReadBasic", "Files.Read.All"]
CACHE_FILE = Path.home() / ".cache" / "teams-assignments" / "token.json"
HANDED_IN = {"submitted", "returned", "reassigned"}


# ---------- auth ----------

def get_token(client_id, tenant):
    cache = msal.SerializableTokenCache()
    if CACHE_FILE.exists():
        cache.deserialize(CACHE_FILE.read_text())
    app = msal.PublicClientApplication(
        client_id, authority=f"https://login.microsoftonline.com/{tenant}", token_cache=cache)

    result = None
    accounts = app.get_accounts()
    if accounts:
        result = app.acquire_token_silent(SCOPES, account=accounts[0])
    if not result:
        flow = app.initiate_device_flow(scopes=SCOPES)
        if "user_code" not in flow:
            sys.exit(f"Could not start sign-in: {flow.get('error_description', flow)}")
        print(flow["message"], file=sys.stderr)
        result = app.acquire_token_by_device_flow(flow)
    if "access_token" not in result:
        sys.exit(f"Sign-in failed: {result.get('error_description', result)}")

    if cache.has_state_changed:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(cache.serialize())
        CACHE_FILE.chmod(0o600)
    return result["access_token"]


# ---------- graph helpers ----------

class Graph:
    def __init__(self, token):
        self.s = requests.Session()
        self.s.headers["Authorization"] = f"Bearer {token}"

    def get(self, url, **params):
        r = self.s.get(url if url.startswith("http") else GRAPH + url, params=params or None)
        if not r.ok:
            try:
                msg = r.json()["error"]["message"]
            except Exception:
                msg = r.text[:300]
            raise RuntimeError(f"{r.status_code} on {r.url}: {msg}")
        return r.json()

    def get_all(self, url, **params):
        data = self.get(url, **params)
        items = data.get("value", [])
        while "@odata.nextLink" in data:
            data = self.get(data["@odata.nextLink"])
            items += data.get("value", [])
        return items

    def download(self, url, dest):
        # Graph answers /content with a 302 to a pre-authenticated URL; requests
        # drops the Authorization header on the cross-host redirect, as it should.
        with self.s.get(url, stream=True) as r:
            r.raise_for_status()
            tmp = dest.with_name(dest.name + ".part")
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(1 << 16):
                    f.write(chunk)
            tmp.replace(dest)


# ---------- selection ----------

def safe_name(s):
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", s or "").strip(" .")
    return s[:150] or "_"


def pick(items, label, query=None, allow_all=False):
    """Return a list of items matching query, or ask the user to choose."""
    if not items:
        sys.exit(f"No {label} found.")
    if query:
        exact = [i for i in items if i["id"] == query or i["displayName"].lower() == query.lower()]
        hits = exact or [i for i in items if query.lower() in i["displayName"].lower()]
        if len(hits) == 1:
            return hits
        if not hits:
            sys.exit(f"No {label} matches '{query}'.")
        print(f"'{query}' matches several {label}:", file=sys.stderr)
        items = hits
    for n, i in enumerate(items, 1):
        print(f"  {n:2}. {i['displayName']}", file=sys.stderr)
    prompt = f"Choose a {label} (number{', or * for all' if allow_all else ''}): "
    while True:
        ans = input(prompt).strip()
        if allow_all and ans == "*":
            return items
        if ans.isdigit() and 1 <= int(ans) <= len(items):
            return [items[int(ans) - 1]]


def list_classes(g):
    return sorted(g.get_all("/education/me/classes"), key=lambda c: c["displayName"].lower())


def list_assignments(g, class_id):
    items = g.get_all(f"/education/classes/{class_id}/assignments")
    return sorted(items, key=lambda a: a.get("dueDateTime") or a.get("createdDateTime") or "")


def parse_dt(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


# ---------- download ----------

def download_assignment(g, cls, asg, out_root, all_statuses):
    cid, aid = cls["id"], asg["id"]
    names = {m["id"]: m.get("displayName") or m["id"]
             for m in g.get_all(f"/education/classes/{cid}/members")}
    due = parse_dt(asg.get("dueDateTime"))
    folder = out_root / safe_name(cls["displayName"]) / safe_name(asg["displayName"])
    folder.mkdir(parents=True, exist_ok=True)
    print(f"\n== {cls['displayName']} / {asg['displayName']} -> {folder}")

    subs = g.get_all(f"/education/classes/{cid}/assignments/{aid}/submissions")
    rows, n_files = [], 0
    for sub in subs:
        uid = (sub.get("recipient") or {}).get("userId") or sub["id"]
        student = names.get(uid, uid)
        status = sub.get("status", "")
        submitted = parse_dt(sub.get("submittedDateTime"))
        late = bool(due and submitted and submitted > due)
        row = {"student": student, "status": status,
               "submitted": submitted.astimezone().strftime("%Y-%m-%d %H:%M") if submitted else "",
               "late": "yes" if late else "", "files": 0, "links": ""}
        rows.append(row)
        if status not in HANDED_IN and not all_statuses:
            continue

        resources = g.get_all(
            f"/education/classes/{cid}/assignments/{aid}/submissions/{sub['id']}/submittedResources")
        links = []
        sdir = folder / safe_name(student)
        for res in resources:
            r = res.get("resource") or {}
            if r.get("link"):  # link resource: nothing to download
                links.append(r["link"])
                continue
            url = r.get("fileUrl")
            if not url:
                continue
            sdir.mkdir(exist_ok=True)
            dest = sdir / safe_name(r.get("displayName") or url.rsplit("/", 1)[-1])
            row["files"] += 1
            if dest.exists():
                continue
            try:
                g.download(url.rstrip("/") + "/content", dest)
                n_files += 1
            except requests.HTTPError as e:
                print(f"   ! {student}: {dest.name}: {e}", file=sys.stderr)
        row["links"] = " ".join(links)
        if links:
            sdir.mkdir(exist_ok=True)
            (sdir / "links.txt").write_text("\n".join(links) + "\n")
        flag = " (late)" if late else ""
        print(f"   {student}: {status}, {row['files']} file(s){flag}")

    rows.sort(key=lambda r: r["student"].lower())
    with open(folder / "summary.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else ["student"])
        w.writeheader()
        w.writerows(rows)
    handed = sum(r["status"] in HANDED_IN for r in rows)
    print(f"   {handed}/{len(rows)} handed in, {n_files} new file(s) downloaded")


# ---------- main ----------

def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--client-id", default=os.environ.get("TEAMS_CLIENT_ID", DEFAULT_CLIENT_ID))
    p.add_argument("--tenant", default=os.environ.get("TEAMS_TENANT", "organizations"),
                   help="tenant id or domain (default: organizations)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("classes", help="list your classes")
    a = sub.add_parser("assignments", help="list the assignments of a class")
    a.add_argument("cls", nargs="?", metavar="CLASS")
    d = sub.add_parser("download", help="download submissions")
    d.add_argument("cls", nargs="?", metavar="CLASS")
    d.add_argument("assignments", nargs="*", metavar="ASSIGNMENT")
    d.add_argument("-o", "--out", type=Path, default=Path.cwd() / "teams-assignments")
    d.add_argument("--all-statuses", action="store_true",
                   help="also download files of students who have not handed in")
    args = p.parse_args()

    g = Graph(get_token(args.client_id, args.tenant))
    try:
        classes = list_classes(g)
        if args.cmd == "classes":
            for c in classes:
                print(f"{c['displayName']}\t{c['id']}")
            return

        cls = pick(classes, "class", args.cls)[0]
        assignments = list_assignments(g, cls["id"])
        if args.cmd == "assignments":
            for asg in assignments:
                due = parse_dt(asg.get("dueDateTime"))
                due_s = due.astimezone().strftime("%Y-%m-%d %H:%M") if due else "no due date"
                print(f"{asg['displayName']}\t{asg.get('status', '')}\t{due_s}\t{asg['id']}")
            return

        if args.assignments:
            chosen = [x for q in args.assignments for x in pick(assignments, "assignment", q)]
        else:
            chosen = pick(assignments, "assignment", allow_all=True)
        for asg in chosen:
            download_assignment(g, cls, asg, args.out, args.all_statuses)
    except RuntimeError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
