#!/usr/bin/env python3
"""One-way sync: docs/TASKS.md (+ docs/DONE.md) -> GitHub Projects (v2) draft items.

Each line `- [status] T-012 Title — note` becomes a draft item titled `T-012 Title`.
The item's Status comes from the marker, its Phase from the `## ...` heading above it.
Changes made on the board are overwritten on the next sync. Nothing is deleted.

Env: PROJECTS_TOKEN (classic PAT, scope `project`), PROJECT_OWNER, PROJECT_NUMBER.
Without PROJECTS_TOKEN it only prints what it parsed (dry run).
"""
import json
import os
import re
import sys
import urllib.request

TASK_FILES = ["docs/TASKS.md", "docs/DONE.md"]
API = "https://api.github.com/graphql"

# marker -> Status option names to try, in order (case-insensitive)
STATUS_NAMES = {
    "backlog": ["Backlog"],
    "todo": ["To do", "Todo", "Ready"],
    "doing": ["In progress", "In Progress"],
    "review": ["Review", "In review"],
    "blocked": ["Blocked"],
    "done": ["Done"],
}

LINE_RE = re.compile(r"^\s*[-*]\s*\[([^\]]+)\]\s*(T-\d+)\s+(.*)$")
HEAD_RE = re.compile(r"^##\s+(.+?)\s*$")
SEP_RE = re.compile(r"\s+[—–]\s+")  # title — note


def norm_status(marker):
    word = re.sub(r"[^a-z]", "", marker.lower())
    aliases = {"inprogress": "doing", "wip": "doing", "todo": "todo"}
    word = aliases.get(word, word)
    return word if word in STATUS_NAMES else None


def parse(path, force_done=False):
    tasks, phase, problems = [], None, []
    try:
        text = open(path, encoding="utf-8").read()
    except FileNotFoundError:
        return tasks, problems
    for n, line in enumerate(text.splitlines(), 1):
        h = HEAD_RE.match(line)
        if h:
            phase = h.group(1)
            continue
        m = LINE_RE.match(line)
        if not m:
            if re.match(r"^\s*[-*]\s*\[", line):
                problems.append(f"{path}:{n}: not a task line (needs T-000 id): {line.strip()}")
            continue
        marker, tid, rest = m.groups()
        status = "done" if force_done else norm_status(marker)
        if status is None:
            problems.append(f"{path}:{n}: unknown status [{marker}]")
            continue
        parts = SEP_RE.split(rest, maxsplit=1)
        title = parts[0].strip()
        note = parts[1].strip() if len(parts) > 1 else ""
        tasks.append({"id": tid, "title": f"{tid} {title}", "note": note,
                      "status": status, "phase": phase, "src": f"{path}:{n}"})
    return tasks, problems


def gql(token, query, variables=None):
    req = urllib.request.Request(
        API, data=json.dumps({"query": query, "variables": variables or {}}).encode(),
        headers={"Authorization": f"bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        out = json.load(r)
    if out.get("errors"):
        raise RuntimeError(json.dumps(out["errors"], ensure_ascii=False))
    return out["data"]


FIELDS = """
fields(first: 50) { nodes {
  ... on ProjectV2FieldCommon { id name dataType }
  ... on ProjectV2SingleSelectField { id name dataType options { id name } }
}}"""


def load_project(token, owner, number):
    q = "query($o:String!,$n:Int!){ %s(login:$o){ projectV2(number:$n){ id title " + FIELDS + " } } }"
    for kind in ("user", "organization"):
        try:
            p = gql(token, q % kind, {"o": owner, "n": number})[kind]["projectV2"]
            if p:
                return p
        except RuntimeError:
            continue
    sys.exit(f"Project {owner}#{number} not found or token has no access")


def load_items(token, project_id):
    items, cursor = {}, None
    q = """query($p:ID!,$c:String){ node(id:$p){ ... on ProjectV2 { items(first:100, after:$c){
      pageInfo { hasNextPage endCursor }
      nodes { id content { __typename ... on DraftIssue { id title body } } } } } } }"""
    while True:
        page = gql(token, q, {"p": project_id, "c": cursor})["node"]["items"]
        for it in page["nodes"]:
            c = it["content"] or {}
            if c.get("__typename") == "DraftIssue":
                m = re.match(r"(T-\d+)\b", c["title"])
                if m:
                    items[m.group(1)] = {"item": it["id"], "draft": c["id"],
                                         "title": c["title"], "body": c["body"] or ""}
        if not page["pageInfo"]["hasNextPage"]:
            return items
        cursor = page["pageInfo"]["endCursor"]


def ensure_phase_field(token, project, phases):
    field = next((f for f in project["fields"]["nodes"] if f.get("name") == "Phase"), None)
    if field:
        if field.get("dataType") in ("NUMBER", "TEXT"):
            return field
        if field.get("dataType") != "SINGLE_SELECT":
            print("WARN: field 'Phase' must be single select, number or text; phases skipped")
            return None
        missing = [p for p in phases if p not in {o["name"] for o in field["options"]}]
        if missing:
            print(f"WARN: add these options to the Phase field on the board: {missing}")
        return field
    opts = ", ".join('{name: %s, color: GRAY, description: ""}' % json.dumps(p) for p in phases)
    m = """mutation($p:ID!){ createProjectV2Field(input:{projectId:$p, dataType:SINGLE_SELECT,
      name:"Phase", singleSelectOptions:[%s]}) { projectV2Field {
      ... on ProjectV2SingleSelectField { id name dataType options { id name } } } } }""" % opts
    field = gql(token, m, {"p": project["id"]})["createProjectV2Field"]["projectV2Field"]
    print(f"Created field Phase with {len(phases)} options")
    return field


def option_id(field, names):
    if not field:
        return None
    by = {o["name"].lower(): o["id"] for o in field["options"]}
    for n in names:
        if n.lower() in by:
            return by[n.lower()]
    return None


def set_select(token, project_id, item_id, field, opt_id):
    gql(token, """mutation($p:ID!,$i:ID!,$f:ID!,$o:String!){ updateProjectV2ItemFieldValue(
      input:{projectId:$p, itemId:$i, fieldId:$f, value:{singleSelectOptionId:$o}}){ clientMutationId } }""",
        {"p": project_id, "i": item_id, "f": field["id"], "o": opt_id})


def set_phase(token, project_id, item_id, field, phase):
    if not field or not phase:
        return
    kind = field.get("dataType")
    if kind == "SINGLE_SELECT":
        pid = option_id(field, [phase])
        if pid:
            set_select(token, project_id, item_id, field, pid)
        return
    if kind == "NUMBER":
        m = re.search(r"\d+(?:\.\d+)?", phase)
        if not m:  # e.g. Backlog: no number
            return
        value, vtype = float(m.group()), "Float!"
        key = "number"
    else:
        value, vtype, key = phase, "String!", "text"
    gql(token, """mutation($p:ID!,$i:ID!,$f:ID!,$v:%s){ updateProjectV2ItemFieldValue(
      input:{projectId:$p, itemId:$i, fieldId:$f, value:{%s:$v}}){ clientMutationId } }""" % (vtype, key),
        {"p": project_id, "i": item_id, "f": field["id"], "v": value})


def main():
    tasks, problems = [], []
    for path in TASK_FILES:
        t, p = parse(path, force_done=path.endswith("DONE.md"))
        tasks += t
        problems += p
    seen, unique = {}, []
    for t in tasks:
        if t["id"] in seen:
            problems.append(f"{t['src']}: duplicate id {t['id']} skipped (first at {seen[t['id']]})")
            continue
        seen[t["id"]] = t["src"]
        unique.append(t)
    tasks = unique
    for p in problems:
        print("WARN:", p)

    token = os.environ.get("PROJECTS_TOKEN")
    if not token:
        print(f"DRY RUN: {len(tasks)} tasks")
        for t in tasks:
            print(f"  {t['status']:8} | {t['phase'] or '-':20} | {t['title']} | {t['note']}")
        return

    project = load_project(token, os.environ["PROJECT_OWNER"], int(os.environ["PROJECT_NUMBER"]))
    print(f"Project: {project['title']}")
    status_field = next((f for f in project["fields"]["nodes"] if f.get("name") == "Status"), None)
    phases = list(dict.fromkeys(t["phase"] for t in tasks if t["phase"]))
    phase_field = ensure_phase_field(token, project, phases)
    items = load_items(token, project["id"])
    warned = set()
    created = updated = 0

    for t in tasks:
        body = (t["note"] + "\n\n" if t["note"] else "") + f"Source: {t['src']}"
        cur = items.get(t["id"])
        if cur is None:
            r = gql(token, """mutation($p:ID!,$t:String!,$b:String){ addProjectV2DraftIssue(
              input:{projectId:$p, title:$t, body:$b}){ projectItem { id } } }""",
                    {"p": project["id"], "t": t["title"], "b": body})
            item_id = r["addProjectV2DraftIssue"]["projectItem"]["id"]
            created += 1
        else:
            item_id = cur["item"]
            if cur["title"] != t["title"] or cur["body"] != body:
                gql(token, """mutation($d:ID!,$t:String!,$b:String){ updateProjectV2DraftIssue(
                  input:{draftIssueId:$d, title:$t, body:$b}){ draftIssue { id } } }""",
                    {"d": cur["draft"], "t": t["title"], "b": body})
            updated += 1

        sid = option_id(status_field, STATUS_NAMES[t["status"]])
        if sid:
            set_select(token, project["id"], item_id, status_field, sid)
        elif t["status"] not in warned:
            warned.add(t["status"])
            print(f"WARN: Status has no option for '{t['status']}' (tried {STATUS_NAMES[t['status']]})")
        set_phase(token, project["id"], item_id, phase_field, t["phase"])

    extra = sorted(set(items) - set(seen))
    if extra:
        print(f"Not in TASKS.md/DONE.md, left untouched: {extra}")
    print(f"Done: {created} created, {updated} updated")


if __name__ == "__main__":
    main()
