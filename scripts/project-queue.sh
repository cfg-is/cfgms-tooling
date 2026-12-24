#!/bin/bash
# project-queue.sh — GitHub Projects V2 queue operations for CFGMS pipeline
# Reads field IDs from .claude/pipeline.yaml; uses gh api graphql exclusively.
# No gh issue calls; no label manipulation.
# Exit codes: 0=success, 1=GraphQL API error, 2=invalid arguments,
#             3=not found (item-for-issue: the issue is not on the project)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Count this helper's gh commands in the host usage log (host only; #172).
# shellcheck source=lib/gh-usage.sh
if [[ -f "${SCRIPT_DIR}/lib/gh-usage.sh" ]]; then source "${SCRIPT_DIR}/lib/gh-usage.sh" project-queue; fi
PIPELINE_YAML="${SCRIPT_DIR}/../../pipeline.yaml"
REPO_OWNER="cfg-is"
REPO_NAME="cfgms"

# The private key range (lib/private-range.sh): an argument that is a number
# of that range is never an issue or a PR. Fail closed if it cannot load.
# shellcheck source=lib/private-range.sh
source "${SCRIPT_DIR}/lib/private-range.sh" \
    || { echo "Error: lib/private-range.sh could not load (fail closed)" >&2; exit 2; }
private_range_args_refuse "${1:-}" "$@" >&2 || exit 2

# ── Utilities ─────────────────────────────────────────────────────────────────

_usage() {
    cat >&2 <<'EOF'
Usage: project-queue.sh <subcommand> [args]

Subcommands:
  create-draft <story_num> <title> <body_file>   Create a draft project item (Status=Draft)
  list-by-status <status>                         List items by status (JSON array)
  find-referencing <text>                         Items whose title or body contains <text> (JSON array); costs 1 GraphQL point per 100 items: use it instead of gh project item-list to search board text
  get-item <item_id>                              Get full item JSON
  item-for-issue <issue_num>                      Print the project item id of an issue (exit 3 when it has none)
  update-field <item_id> <field> <value>          Update a field value
  add-issue <issue_num>                            Add a GitHub issue to the project
  add-pr <pr_num>                                 Add a GitHub PR to the project
  set-pr <item_id> <pr_num>                       Record PR number against a project item
  delete-item <item_id>                           Remove an item from the project
  materialize <item_id>                           Convert a draft to a locked issue (in place); prints issue_num
  get-work-key <item_id>                          WORKKEY:<value> of the item's WorkKey text field (empty: none)
  set-work-key <item_id> <token>                  Write a public token to the item's WorkKey field
  list-work-keys                                  [{item_id, work_key}] of every item with a WorkKey (no titles)

WorkKey exit codes: 4 = the project has no WorkKey text field (nothing is
created; a person adds it once), 1 = GitHub error, 2 = bad arguments.
EOF
    exit 2
}

_require_yaml() {
    [[ -f "$PIPELINE_YAML" ]] || {
        printf 'Error: pipeline.yaml not found: %s\n' "$PIPELINE_YAML" >&2
        exit 1
    }
}

_yaml_get() {
    local key="$1"
    if command -v yq >/dev/null 2>&1; then
        yq e ".${key}" "$PIPELINE_YAML"
    else
        # Pure stdlib fallback: parse simple key: value YAML without PyYAML
        YAML_FILE="$PIPELINE_YAML" YAML_KEY="$key" python3 -c '
import re, os, sys
key = os.environ["YAML_KEY"]
pattern = re.compile(r"^" + re.escape(key) + r":\s*(.*)")
with open(os.environ["YAML_FILE"], encoding="utf-8") as _f:
    for _line in _f:
        _m = pattern.match(_line.rstrip())
        if _m:
            print(_m.group(1).strip())
            sys.exit(0)
sys.exit(1)
'
    fi
}

_status_option_id() {
    local name="$1"
    local key
    case "$name" in
        Draft)         key=status_option_Draft ;;
        Ready)         key=status_option_Ready ;;
        "In Progress") key=status_option_In_Progress ;;
        Reviewing)     key=status_option_Reviewing ;;
        Fix)           key=status_option_Fix ;;
        Failed)        key=status_option_Failed ;;
        Blocked)       key=status_option_Blocked ;;
        Done)          key=status_option_Done ;;
        *) printf 'Error: unknown status option: %s\n' "$name" >&2; exit 1 ;;
    esac
    _yaml_get "$key"
}

# ── Subcommands ───────────────────────────────────────────────────────────────

cmd_create_draft() {
    [[ $# -ge 3 ]] || {
        printf 'Usage: %s create-draft <story_num> <title> <body_file>\n' "$0" >&2
        exit 2
    }
    local story_num="$1" title="$2" body_file="$3"
    [[ -f "$body_file" ]] || {
        printf 'Error: body_file not found: %s\n' "$body_file" >&2
        exit 2
    }
    _require_yaml

    local project_id status_field_id draft_option_id
    project_id=$(_yaml_get project_id)
    status_field_id=$(_yaml_get status_field_id)
    draft_option_id=$(_status_option_id Draft)

    GQ_PROJECT_ID="$project_id" GQ_TITLE="$title" GQ_BODY_FILE="$body_file" \
    GQ_FIELD_ID="$status_field_id" GQ_OPTION_ID="$draft_option_id" \
    GQ_STORY_NUM="$story_num" python3 - <<'PYEOF'
import json, os, subprocess, sys


def graphql(payload):
    r = subprocess.run(
        ['gh', 'api', 'graphql', '--input', '-'],
        input=json.dumps(payload).encode(),
        capture_output=True
    )
    if r.returncode != 0:
        print(r.stderr.decode().strip(), file=sys.stderr)
        sys.exit(1)
    resp = json.loads(r.stdout)
    if resp.get('errors'):
        for e in resp['errors']:
            print(e.get('message', str(e)), file=sys.stderr)
        sys.exit(1)
    return resp['data']


project_id = os.environ['GQ_PROJECT_ID']
title = os.environ['GQ_TITLE']
body_file = os.environ['GQ_BODY_FILE']
field_id = os.environ['GQ_FIELD_ID']
option_id = os.environ['GQ_OPTION_ID']
story_num = int(os.environ['GQ_STORY_NUM'])
body = open(body_file, encoding='utf-8').read()

data = graphql({
    'query': (
        'mutation($p:ID!,$t:String!,$b:String!){'
        'addProjectV2DraftIssue(input:{projectId:$p,title:$t,body:$b}){'
        'projectItem{id}}}'
    ),
    'variables': {'p': project_id, 't': title, 'b': body}
})
item_id = data['addProjectV2DraftIssue']['projectItem']['id']

# The draft exists now. If the status write fails, say so with the item id
# only (no title, no gh text): a retry must not make a second draft.
r = subprocess.run(
    ['gh', 'api', 'graphql', '--input', '-'],
    input=json.dumps({
        'query': (
            'mutation($p:ID!,$i:ID!,$f:ID!,$o:String!){'
            'updateProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f,'
            'value:{singleSelectOptionId:$o}}){projectV2Item{id}}}'
        ),
        'variables': {'p': project_id, 'i': item_id, 'f': field_id, 'o': option_id}
    }).encode(),
    capture_output=True
)
status_ok = r.returncode == 0
if status_ok:
    try:
        status_ok = not json.loads(r.stdout).get('errors')
    except ValueError:
        status_ok = False
if not status_ok:
    print('draft %s exists without a status' % item_id, file=sys.stderr)
    sys.exit(1)

print(json.dumps({
    'item_id': item_id,
    'story_num': story_num,
    'title': title,
    'status': 'Draft'
}))
PYEOF
}

cmd_list_by_status() {
    [[ $# -ge 1 ]] || {
        printf 'Usage: %s list-by-status <status>\n' "$0" >&2
        exit 2
    }
    local status="$1"
    _require_yaml

    local project_id
    project_id=$(_yaml_get project_id)

    GQ_PROJECT_ID="$project_id" GQ_STATUS="$status" python3 - <<'PYEOF'
import json, os, subprocess, sys


def graphql(payload):
    r = subprocess.run(
        ['gh', 'api', 'graphql', '--input', '-'],
        input=json.dumps(payload).encode(),
        capture_output=True
    )
    if r.returncode != 0:
        print(r.stderr.decode().strip(), file=sys.stderr)
        sys.exit(1)
    resp = json.loads(r.stdout)
    if resp.get('errors'):
        for e in resp['errors']:
            print(e.get('message', str(e)), file=sys.stderr)
        sys.exit(1)
    return resp['data']


project_id = os.environ['GQ_PROJECT_ID']
status_filter = os.environ['GQ_STATUS']

query = (
    'query($p:ID!,$cursor:String){'
    'node(id:$p){'
    '...on ProjectV2{'
    'items(first:100,after:$cursor){'
    'pageInfo{hasNextPage endCursor}'
    'nodes{'
    'id '
    'content{'
    '...on DraftIssue{title}'
    '...on Issue{number title}'
    '...on PullRequest{number title}'
    '}'
    'fieldValues(first:20){'
    'nodes{'
    '...on ProjectV2ItemFieldSingleSelectValue{'
    'name '
    'field{...on ProjectV2SingleSelectField{name}}'
    '}'
    '}'
    '}'
    '}'
    '}'
    '}'
    '}'
    '}'
)

results = []
cursor = None
while True:
    variables = {'p': project_id}
    if cursor:
        variables['cursor'] = cursor
    data = graphql({'query': query, 'variables': variables})
    items_data = data['node']['items']
    for item in items_data['nodes']:
        status_val = None
        for fv in (item.get('fieldValues') or {}).get('nodes', []):
            if not fv:
                continue
            field = (fv.get('field') or {})
            if field.get('name', '').lower() == 'status':
                status_val = fv.get('name', '')
                break
        if status_val != status_filter:
            continue
        content = item.get('content') or {}
        results.append({
            'item_id': item['id'],
            'issue_num': content.get('number', None),
            'title': content.get('title', '')
        })
    page_info = items_data['pageInfo']
    if not page_info['hasNextPage']:
        break
    cursor = page_info['endCursor']

print(json.dumps(results))
PYEOF
}

# find-referencing: one full board scan with the list-by-status query shape
# (items(first:100) whose only nested connection is fieldValues(first:20)), so
# each page costs 1 GraphQL point. `gh project item-list` nests labels, users,
# reviewers and pullRequests connections and costs about 101 points per page.
# The search text is matched in the client as a plain, case-sensitive
# substring; it never enters the query. Any unreadable page exits 1 with
# GitHub's error and prints no partial array.
cmd_find_referencing() {
    [[ $# -ge 1 && -n "$1" ]] || {
        printf 'Usage: %s find-referencing <text>\n' "$0" >&2
        exit 2
    }
    local text="$1"
    _require_yaml

    local project_id
    project_id=$(_yaml_get project_id)

    GQ_PROJECT_ID="$project_id" GQ_TEXT="$text" python3 - <<'PYEOF'
import json, os, subprocess, sys


def graphql(payload):
    r = subprocess.run(
        ['gh', 'api', 'graphql', '--input', '-'],
        input=json.dumps(payload).encode(),
        capture_output=True
    )
    if r.returncode != 0:
        print(r.stderr.decode().strip(), file=sys.stderr)
        sys.exit(1)
    resp = json.loads(r.stdout)
    if resp.get('errors'):
        for e in resp['errors']:
            print(e.get('message', str(e)), file=sys.stderr)
        sys.exit(1)
    return resp['data']


project_id = os.environ['GQ_PROJECT_ID']
text = os.environ['GQ_TEXT']

query = (
    'query($p:ID!,$cursor:String){'
    'node(id:$p){'
    '...on ProjectV2{'
    'items(first:100,after:$cursor){'
    'pageInfo{hasNextPage endCursor}'
    'nodes{'
    'id '
    'content{'
    '__typename '
    '...on DraftIssue{title body}'
    '...on Issue{number title body}'
    '...on PullRequest{number title body}'
    '}'
    'fieldValues(first:20){'
    'nodes{'
    '...on ProjectV2ItemFieldSingleSelectValue{'
    'name '
    'field{...on ProjectV2SingleSelectField{name}}'
    '}'
    '}'
    '}'
    '}'
    '}'
    '}'
    '}'
    '}'
)

results = []
cursor = None
while True:
    variables = {'p': project_id}
    if cursor:
        variables['cursor'] = cursor
    data = graphql({'query': query, 'variables': variables})
    items_data = data['node']['items']
    for item in items_data['nodes']:
        content = item.get('content') or {}
        title = content.get('title') or ''
        body = content.get('body') or ''
        if text not in title and text not in body:
            continue
        status_val = None
        for fv in (item.get('fieldValues') or {}).get('nodes', []):
            if not fv:
                continue
            field = (fv.get('field') or {})
            if field.get('name', '').lower() == 'status':
                status_val = fv.get('name')
                break
        results.append({
            'item_id': item['id'],
            'issue_num': content.get('number', None),
            'type': content.get('__typename'),
            'status': status_val,
            'title': title
        })
    page_info = items_data['pageInfo']
    if not page_info['hasNextPage']:
        break
    cursor = page_info['endCursor']

print(json.dumps(results))
PYEOF
}

cmd_get_item() {
    [[ $# -ge 1 ]] || {
        printf 'Usage: %s get-item <item_id>\n' "$0" >&2
        exit 2
    }
    local item_id="$1"

    GQ_ITEM_ID="$item_id" python3 - <<'PYEOF'
import json, os, subprocess, sys


def graphql(payload):
    r = subprocess.run(
        ['gh', 'api', 'graphql', '--input', '-'],
        input=json.dumps(payload).encode(),
        capture_output=True
    )
    if r.returncode != 0:
        print(r.stderr.decode().strip(), file=sys.stderr)
        sys.exit(1)
    resp = json.loads(r.stdout)
    if resp.get('errors'):
        for e in resp['errors']:
            print(e.get('message', str(e)), file=sys.stderr)
        sys.exit(1)
    return resp['data']


item_id = os.environ['GQ_ITEM_ID']

query = (
    'query($id:ID!){'
    'node(id:$id){'
    '...on ProjectV2Item{'
    'id '
    'content{'
    '...on DraftIssue{title body updatedAt}'
    '...on Issue{number title body updatedAt}'
    '...on PullRequest{number title body updatedAt}'
    '}'
    'fieldValues(first:20){'
    'nodes{'
    '...on ProjectV2ItemFieldSingleSelectValue{'
    'name '
    'field{...on ProjectV2SingleSelectField{name}}'
    '}'
    '...on ProjectV2ItemFieldTextValue{'
    'text '
    'field{...on ProjectV2Field{name}}'
    '}'
    '}'
    '}'
    '}'
    '}'
    '}'
)

data = graphql({'query': query, 'variables': {'id': item_id}})
node = data['node']
content = node.get('content') or {}

status = None
text_fields = {}
for fv in (node.get('fieldValues') or {}).get('nodes', []):
    if not fv:
        continue
    field = (fv.get('field') or {})
    field_name = field.get('name', '')
    if field_name.lower() == 'status':
        status = fv.get('name', '')
    elif 'text' in fv and field_name:
        text_fields[field_name] = fv.get('text', '')

print(json.dumps({
    'item_id': node['id'],
    'title': content.get('title', ''),
    'body': content.get('body', ''),
    'status': status,
    'issue_num': content.get('number', None),
    'fields': text_fields,
    # The content's last update time (Issue, PullRequest or DraftIssue);
    # null when the item has no readable content.
    'updated_at': content.get('updatedAt', None)
}))
PYEOF
}

# item-for-issue <issue_num> — the issue -> project item lookup. The fix-pr and
# resolve-conflict launch paths know a PR's story number (feature/story-<N>,
# `Fixes #N`) and need the item id, because the FSM supervisor reads the spec
# and Files In Scope from the project item, never from issue text. Prints the
# item id on this project; exit 3 when the issue has no item here.
cmd_item_for_issue() {
    [[ $# -ge 1 && "$1" =~ ^[0-9]+$ ]] || {
        printf 'Usage: %s item-for-issue <issue_num>\n' "$0" >&2
        exit 2
    }
    _require_yaml
    local project_id
    project_id=$(_yaml_get project_id)
    GQ_ISSUE="$1" GQ_PROJECT_ID="$project_id" GQ_OWNER="$REPO_OWNER" GQ_REPO="$REPO_NAME" \
        python3 - <<'PYEOF'
import json, os, subprocess, sys

query = ('query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){'
         'issue(number:$n){projectItems(first:50){nodes{id project{id}}}}}}')
payload = {'query': query, 'variables': {'o': os.environ['GQ_OWNER'], 'r': os.environ['GQ_REPO'],
                                         'n': int(os.environ['GQ_ISSUE'])}}
r = subprocess.run(['gh', 'api', 'graphql', '--input', '-'], input=json.dumps(payload).encode(),
                   capture_output=True)
if r.returncode != 0:
    print(r.stderr.decode().strip(), file=sys.stderr)
    sys.exit(1)
resp = json.loads(r.stdout)
if resp.get('errors'):
    for e in resp['errors']:
        print(e.get('message', str(e)), file=sys.stderr)
    sys.exit(1)
issue = ((resp.get('data') or {}).get('repository') or {}).get('issue')
if not issue:
    sys.exit(3)
for node in (issue.get('projectItems') or {}).get('nodes') or []:
    if node and (node.get('project') or {}).get('id') == os.environ['GQ_PROJECT_ID']:
        print(node['id'])
        sys.exit(0)
sys.exit(3)
PYEOF
}

cmd_update_field() {
    [[ $# -ge 3 ]] || {
        printf 'Usage: %s update-field <item_id> <field> <value>\n' "$0" >&2
        exit 2
    }
    local item_id="$1" field_name="$2" field_value="$3"
    _require_yaml

    local project_id
    project_id=$(_yaml_get project_id)

    GQ_PROJECT_ID="$project_id" GQ_ITEM_ID="$item_id" \
    GQ_FIELD_NAME="$field_name" GQ_FIELD_VALUE="$field_value" \
    GQ_PIPELINE_YAML="$PIPELINE_YAML" python3 - <<'PYEOF'
import json, os, subprocess, sys


def graphql(payload):
    r = subprocess.run(
        ['gh', 'api', 'graphql', '--input', '-'],
        input=json.dumps(payload).encode(),
        capture_output=True
    )
    if r.returncode != 0:
        print(r.stderr.decode().strip(), file=sys.stderr)
        sys.exit(1)
    resp = json.loads(r.stdout)
    if resp.get('errors'):
        for e in resp['errors']:
            print(e.get('message', str(e)), file=sys.stderr)
        sys.exit(1)
    return resp['data']


project_id = os.environ['GQ_PROJECT_ID']
item_id = os.environ['GQ_ITEM_ID']
field_name = os.environ['GQ_FIELD_NAME']
field_value = os.environ['GQ_FIELD_VALUE']
yaml_path = os.environ['GQ_PIPELINE_YAML']

# Parse simple key: value YAML using stdlib only (no PyYAML required)
import re as _re
cfg = {}
with open(yaml_path, encoding='utf-8') as _f:
    for _line in _f:
        _m = _re.match(r'^([A-Za-z0-9_]+):\s*(.*)', _line.rstrip())
        if _m:
            cfg[_m.group(1)] = _m.group(2).strip()

status_field_id = cfg.get('status_field_id', '')
status_options = {
    'Draft': cfg.get('status_option_Draft', ''),
    'Ready': cfg.get('status_option_Ready', ''),
    'In Progress': cfg.get('status_option_In_Progress', ''),
    'Reviewing': cfg.get('status_option_Reviewing', ''),
    'Fix': cfg.get('status_option_Fix', ''),
    'Failed': cfg.get('status_option_Failed', ''),
    'Blocked': cfg.get('status_option_Blocked', ''),
    'Done': cfg.get('status_option_Done', ''),
}

if field_name.lower() == 'status':
    option_id = status_options.get(field_value, '')
    if not option_id:
        print(f'Error: unknown status value: {field_value}', file=sys.stderr)
        sys.exit(1)
    graphql({
        'query': (
            'mutation($p:ID!,$i:ID!,$f:ID!,$o:String!){'
            'updateProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f,'
            'value:{singleSelectOptionId:$o}}){projectV2Item{id}}}'
        ),
        'variables': {'p': project_id, 'i': item_id, 'f': status_field_id, 'o': option_id}
    })
else:
    # Query project fields to find the field by name and determine its type
    fields_data = graphql({
        'query': (
            'query($p:ID!){'
            'node(id:$p){'
            '...on ProjectV2{'
            'fields(first:50){'
            'nodes{'
            '...on ProjectV2Field{id name dataType}'
            '...on ProjectV2SingleSelectField{id name dataType options{id name}}'
            '...on ProjectV2IterationField{id name dataType}'
            '}'
            '}'
            '}'
            '}'
            '}'
        ),
        'variables': {'p': project_id}
    })
    fields = (fields_data['node']['fields'] or {}).get('nodes', [])
    field_node = next(
        (f for f in fields if f and f.get('name', '').lower() == field_name.lower()),
        None
    )
    if not field_node:
        print(f'Error: field not found in project: {field_name}', file=sys.stderr)
        sys.exit(1)

    fid = field_node['id']
    data_type = field_node.get('dataType', 'TEXT')

    if data_type == 'SINGLE_SELECT':
        option = next(
            (o for o in field_node.get('options', []) if o['name'] == field_value),
            None
        )
        if not option:
            print(f'Error: unknown option {field_value!r} for field {field_name!r}', file=sys.stderr)
            sys.exit(1)
        graphql({
            'query': (
                'mutation($p:ID!,$i:ID!,$f:ID!,$o:String!){'
                'updateProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f,'
                'value:{singleSelectOptionId:$o}}){projectV2Item{id}}}'
            ),
            'variables': {'p': project_id, 'i': item_id, 'f': fid, 'o': option['id']}
        })
    else:
        graphql({
            'query': (
                'mutation($p:ID!,$i:ID!,$f:ID!,$v:String!){'
                'updateProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f,'
                'value:{text:$v}}){projectV2Item{id}}}'
            ),
            'variables': {'p': project_id, 'i': item_id, 'f': fid, 'v': field_value}
        })

print(json.dumps({
    'updated': True,
    'item_id': item_id,
    'field': field_name,
    'value': field_value
}))
PYEOF
}

cmd_add_issue() {
    [[ $# -ge 1 ]] || {
        printf 'Usage: %s add-issue <issue_num>\n' "$0" >&2
        exit 2
    }
    local issue_num="$1"
    _require_yaml

    local project_id
    project_id=$(_yaml_get project_id)

    GQ_PROJECT_ID="$project_id" GQ_ISSUE_NUM="$issue_num" \
    GQ_REPO_OWNER="$REPO_OWNER" GQ_REPO_NAME="$REPO_NAME" python3 - <<'PYEOF'
import json, os, subprocess, sys


def gh_api(path):
    r = subprocess.run(['gh', 'api', path], capture_output=True)
    if r.returncode != 0:
        print(r.stderr.decode().strip(), file=sys.stderr)
        sys.exit(1)
    return json.loads(r.stdout)


def graphql(payload):
    r = subprocess.run(
        ['gh', 'api', 'graphql', '--input', '-'],
        input=json.dumps(payload).encode(),
        capture_output=True
    )
    if r.returncode != 0:
        print(r.stderr.decode().strip(), file=sys.stderr)
        sys.exit(1)
    resp = json.loads(r.stdout)
    if resp.get('errors'):
        for e in resp['errors']:
            print(e.get('message', str(e)), file=sys.stderr)
        sys.exit(1)
    return resp['data']


project_id = os.environ['GQ_PROJECT_ID']
issue_num = int(os.environ['GQ_ISSUE_NUM'])
owner = os.environ['GQ_REPO_OWNER']
repo = os.environ['GQ_REPO_NAME']

issue_data = gh_api(f'repos/{owner}/{repo}/issues/{issue_num}')
node_id = issue_data['node_id']

data = graphql({
    'query': (
        'mutation($p:ID!,$c:ID!){'
        'addProjectV2ItemById(input:{projectId:$p,contentId:$c}){'
        'item{id}}}'
    ),
    'variables': {'p': project_id, 'c': node_id}
})
new_item_id = data['addProjectV2ItemById']['item']['id']

print(json.dumps({
    'item_id': new_item_id,
    'linked_issue': issue_num
}))
PYEOF
}

cmd_add_pr() {
    [[ $# -ge 1 ]] || {
        printf 'Usage: %s add-pr <pr_num>\n' "$0" >&2
        exit 2
    }
    local pr_num="$1"
    _require_yaml

    local project_id
    project_id=$(_yaml_get project_id)

    GQ_PROJECT_ID="$project_id" GQ_PR_NUM="$pr_num" \
    GQ_REPO_OWNER="$REPO_OWNER" GQ_REPO_NAME="$REPO_NAME" python3 - <<'PYEOF'
import json, os, subprocess, sys


def gh_api(path):
    r = subprocess.run(['gh', 'api', path], capture_output=True)
    if r.returncode != 0:
        print(r.stderr.decode().strip(), file=sys.stderr)
        sys.exit(1)
    return json.loads(r.stdout)


def graphql(payload):
    r = subprocess.run(
        ['gh', 'api', 'graphql', '--input', '-'],
        input=json.dumps(payload).encode(),
        capture_output=True
    )
    if r.returncode != 0:
        print(r.stderr.decode().strip(), file=sys.stderr)
        sys.exit(1)
    resp = json.loads(r.stdout)
    if resp.get('errors'):
        for e in resp['errors']:
            print(e.get('message', str(e)), file=sys.stderr)
        sys.exit(1)
    return resp['data']


project_id = os.environ['GQ_PROJECT_ID']
pr_num = int(os.environ['GQ_PR_NUM'])
owner = os.environ['GQ_REPO_OWNER']
repo = os.environ['GQ_REPO_NAME']

pr_data = gh_api(f'repos/{owner}/{repo}/pulls/{pr_num}')
node_id = pr_data['node_id']

data = graphql({
    'query': (
        'mutation($p:ID!,$c:ID!){'
        'addProjectV2ItemById(input:{projectId:$p,contentId:$c}){'
        'item{id}}}'
    ),
    'variables': {'p': project_id, 'c': node_id}
})
new_item_id = data['addProjectV2ItemById']['item']['id']

print(json.dumps({
    'item_id': new_item_id,
    'linked_pr': pr_num
}))
PYEOF
}

cmd_set_pr() {
    [[ $# -ge 2 ]] || {
        printf 'Usage: %s set-pr <item_id> <pr_num>\n' "$0" >&2
        exit 2
    }
    local item_id="$1" pr_num="$2"
    _require_yaml

    local project_id pr_field_id
    project_id=$(_yaml_get project_id)
    pr_field_id=$(_yaml_get pr_field_id)

    GQ_PROJECT_ID="$project_id" GQ_ITEM_ID="$item_id" \
    GQ_FIELD_ID="$pr_field_id" GQ_PR_NUM="$pr_num" python3 - <<'PYEOF'
import json, os, subprocess, sys


def graphql(payload):
    r = subprocess.run(
        ['gh', 'api', 'graphql', '--input', '-'],
        input=json.dumps(payload).encode(),
        capture_output=True
    )
    if r.returncode != 0:
        print(r.stderr.decode().strip(), file=sys.stderr)
        sys.exit(1)
    resp = json.loads(r.stdout)
    if resp.get('errors'):
        for e in resp['errors']:
            print(e.get('message', str(e)), file=sys.stderr)
        sys.exit(1)
    return resp['data']


project_id = os.environ['GQ_PROJECT_ID']
item_id = os.environ['GQ_ITEM_ID']
field_id = os.environ['GQ_FIELD_ID']
pr_num = os.environ['GQ_PR_NUM']

graphql({
    'query': (
        'mutation($p:ID!,$i:ID!,$f:ID!,$v:String!){'
        'updateProjectV2ItemFieldValue(input:{projectId:$p,itemId:$i,fieldId:$f,'
        'value:{text:$v}}){projectV2Item{id}}}'
    ),
    'variables': {'p': project_id, 'i': item_id, 'f': field_id, 'v': pr_num}
})

print(json.dumps({
    'updated': True,
    'item_id': item_id,
    'pr': pr_num
}))
PYEOF
}

cmd_delete_item() {
    [[ $# -ge 1 ]] || {
        printf 'Usage: %s delete-item <item_id>\n' "$0" >&2
        exit 2
    }
    local item_id="$1"
    _require_yaml

    local project_id
    project_id=$(_yaml_get project_id)

    GQ_PROJECT_ID="$project_id" GQ_ITEM_ID="$item_id" python3 - <<'PYEOF'
import json, os, subprocess, sys


def graphql(payload):
    r = subprocess.run(
        ['gh', 'api', 'graphql', '--input', '-'],
        input=json.dumps(payload).encode(),
        capture_output=True
    )
    if r.returncode != 0:
        print(r.stderr.decode().strip(), file=sys.stderr)
        sys.exit(1)
    resp = json.loads(r.stdout)
    if resp.get('errors'):
        for e in resp['errors']:
            print(e.get('message', str(e)), file=sys.stderr)
        sys.exit(1)
    return resp['data']


project_id = os.environ['GQ_PROJECT_ID']
item_id = os.environ['GQ_ITEM_ID']

data = graphql({
    'query': (
        'mutation($p:ID!,$i:ID!){'
        'deleteProjectV2Item(input:{projectId:$p,itemId:$i}){'
        'deletedItemId}}'
    ),
    'variables': {'p': project_id, 'i': item_id}
})
deleted_id = data['deleteProjectV2Item']['deletedItemId']

print(json.dumps({'deleted_item_id': deleted_id}))
PYEOF
}

# ── Dispatch ──────────────────────────────────────────────────────────────────

cmd_materialize() {
    # Convert a private draft item into a real (locked) GitHub issue, in place.
    # The same project item is retained — its content becomes an Issue. Labels
    # and epic sub-issue linking are applied by pipeline-helper.sh materialize-issue
    # (this command stays gh-api-graphql only, per the file contract).
    [[ $# -ge 1 ]] || {
        printf 'Usage: %s materialize <item_id>\n' "$0" >&2
        exit 2
    }
    local item_id="$1" repo_node_id
    repo_node_id=$(gh api "repos/${REPO_OWNER}/${REPO_NAME}" --jq '.node_id') || {
        printf 'Error: could not resolve repository node id\n' >&2
        exit 1
    }

    GQ_ITEM_ID="$item_id" GQ_REPO_ID="$repo_node_id" \
        GQ_MARKER_CHECK="$(cd "$(dirname "$0")" && pwd)/lib/private-marker.py" python3 - <<'PYEOF'
import json, os, subprocess, sys


def graphql(payload):
    r = subprocess.run(
        ['gh', 'api', 'graphql', '--input', '-'],
        input=json.dumps(payload).encode(),
        capture_output=True
    )
    if r.returncode != 0:
        print(r.stderr.decode().strip(), file=sys.stderr)
        sys.exit(1)
    resp = json.loads(r.stdout)
    if resp.get('errors'):
        for e in resp['errors']:
            print(e.get('message', str(e)), file=sys.stderr)
        sys.exit(1)
    return resp['data']


item_id = os.environ['GQ_ITEM_ID']
repo_id = os.environ['GQ_REPO_ID']

# 0. Read the draft body first and refuse a private security draft. This is
# the one place every draft-to-issue conversion goes through (materialize-issue,
# create-story, po-act.sh dispatch), so a marked body can never become a
# public issue by a conversion. Fail closed: a body that cannot be read, or
# an item that is not a draft, is refused too, and nothing is converted. The
# error never prints the body. The marker pattern is in lib/private-marker.py.
def read_draft_body(item_id):
    """The DraftIssue content of the item as a dict ({} when it is not a
    draft), or None when it cannot be read. Prints nothing."""
    r = subprocess.run(
        ['gh', 'api', 'graphql', '--input', '-'],
        input=json.dumps({
            'query': ('query($id:ID!){node(id:$id){...on ProjectV2Item{content{'
                      '...on DraftIssue{body}}}}}'),
            'variables': {'id': item_id}
        }).encode(),
        capture_output=True
    )
    if r.returncode != 0:
        return None
    try:
        resp = json.loads(r.stdout)
    except ValueError:
        return None
    if not isinstance(resp, dict) or resp.get('errors') or not isinstance(resp.get('data'), dict):
        return None
    node = resp['data'].get('node')
    if not isinstance(node, dict):
        return None
    content = node.get('content')
    return content if isinstance(content, dict) else {}


body_content = read_draft_body(item_id)
if body_content is None or 'body' not in body_content:
    print('Error: materialize refused: the draft body could not be read '
          '(is the item a draft?). Nothing was converted.', file=sys.stderr)
    sys.exit(1)
chk = subprocess.run(
    ['python3', '-I', os.environ['GQ_MARKER_CHECK'], 'check', '-'],
    input=(body_content.get('body') or '').encode('utf-8'),
    capture_output=True
)
if chk.returncode == 3:
    print('Error: materialize refused: the draft body has the private-security-draft '
          'marker, so it must not become a public issue. Nothing was converted. '
          'To name the marker in public text, write private-security-draft without the comment signs.',
          file=sys.stderr)
    sys.exit(1)
if chk.returncode != 0:
    print('Error: materialize refused: the draft body could not be checked for the '
          'private-security-draft marker. Nothing was converted.', file=sys.stderr)
    sys.exit(1)

# 1. Convert the draft to a real issue in this repo (item id is preserved).
data = graphql({
    'query': (
        'mutation($i:ID!,$r:ID!){'
        'convertProjectV2DraftIssueItemToIssue(input:{itemId:$i,repositoryId:$r}){'
        'item{content{... on Issue{id number}}}}}'
    ),
    'variables': {'i': item_id, 'r': repo_id}
})
content = (data['convertProjectV2DraftIssueItemToIssue']['item'] or {}).get('content') or {}
issue_node_id = content.get('id')
issue_num = content.get('number')
if not issue_node_id or not issue_num:
    print('Error: convert did not return an issue (was the item already an issue?)',
          file=sys.stderr)
    sys.exit(1)

# 2. Lock the new issue — internal pipeline issues take no external comments.
graphql({
    'query': 'mutation($l:ID!){lockLockable(input:{lockableId:$l}){clientMutationId}}',
    'variables': {'l': issue_node_id}
})

print(json.dumps({
    'item_id': item_id,
    'issue_num': issue_num,
    'issue_node_id': issue_node_id,
    'locked': True
}))
PYEOF
}

# ── WorkKey: the registry of private runs (EPIC-DESIGN.md §9a) ───────────────
# The text field `WorkKey` of a private item holds its public token T
# (fsm/workkey.py). These verbs never create the field: a project without it
# answers exit 4 with the one command that adds it. They print no title and
# no body.
_work_key_py() {
    # _work_key_py <mode> [item_id] [token] — one GraphQL helper for the verbs.
    _require_yaml
    local project_id
    project_id=$(_yaml_get project_id)
    GQ_PROJECT_ID="$project_id" GQ_MODE="$1" GQ_ITEM_ID="${2:-}" GQ_TOKEN="${3:-}" python3 - <<'PYEOF'
import json, os, re, subprocess, sys

FIELD = 'WorkKey'


NO_FIELD = ('Error: the project has no WorkKey text field, so no private run can be keyed. '
            'Nothing was created. A person adds it once: gh project field-create <project number> '
            '--owner cfg-is --name WorkKey --data-type TEXT')


def graphql(payload, field_lookup=False):
    r = subprocess.run(['gh', 'api', 'graphql', '--input', '-'],
                       input=json.dumps(payload).encode(), capture_output=True)
    try:
        resp = json.loads(r.stdout or b'{}')
    except ValueError:
        resp = {}
    errors = resp.get('errors') or []
    if field_lookup and errors and all(
            e.get('type') == 'NOT_FOUND' and (e.get('path') or [])[-1:] == ['field'] for e in errors):
        # GitHub answers a field name the project does not have with a
        # NOT_FOUND error on `field`, not with null.
        print(NO_FIELD, file=sys.stderr)
        sys.exit(4)
    if r.returncode != 0 or errors or 'data' not in resp:
        for e in errors:
            print(str(e.get('message', e))[:300], file=sys.stderr)
        if not errors:
            print(r.stderr.decode().strip()[:300], file=sys.stderr)
        sys.exit(1)
    return resp['data']


project_id, mode = os.environ['GQ_PROJECT_ID'], os.environ['GQ_MODE']
item_id, token = os.environ['GQ_ITEM_ID'], os.environ['GQ_TOKEN']

data = graphql({'query': 'query($p:ID!){node(id:$p){...on ProjectV2{field(name:"WorkKey"){'
                         '...on ProjectV2Field{id name dataType}}}}}', 'variables': {'p': project_id}},
               field_lookup=True)
field = ((data.get('node') or {}).get('field')) or {}
if field.get('name') != FIELD or field.get('dataType') != 'TEXT' or not field.get('id'):
    print(NO_FIELD, file=sys.stderr)
    sys.exit(4)

VALUE = '...on ProjectV2ItemFieldTextValue{text}'

if mode == 'get':
    d = graphql({'query': 'query($i:ID!){node(id:$i){...on ProjectV2Item{id project{id} '
                          'fieldValueByName(name:"WorkKey"){' + VALUE + '}}}}',
                 'variables': {'i': item_id}})
    node = d.get('node') or {}
    if node.get('id') != item_id or (node.get('project') or {}).get('id') != project_id:
        print('Error: the item is not on this project', file=sys.stderr)
        sys.exit(3)
    v = (node.get('fieldValueByName') or {}).get('text') or ''
    print('WORKKEY:' + v.strip())
elif mode == 'set':
    if not re.fullmatch(r'[a-z2-7]{8}', token):
        print('Error: not a public token', file=sys.stderr)
        sys.exit(2)
    graphql({'query': 'mutation($p:ID!,$i:ID!,$f:ID!,$v:String!){updateProjectV2ItemFieldValue('
                      'input:{projectId:$p,itemId:$i,fieldId:$f,value:{text:$v}}){projectV2Item{id}}}',
             'variables': {'p': project_id, 'i': item_id, 'f': field['id'], 'v': token}})
    print('WORKKEY_SET:' + token)
elif mode == 'list':
    out, cursor = [], None
    while True:
        v = {'p': project_id}
        if cursor:
            v['c'] = cursor
        d = graphql({'query': 'query($p:ID!,$c:String){node(id:$p){...on ProjectV2{'
                              'items(first:100,after:$c){pageInfo{hasNextPage endCursor}'
                              'nodes{id fieldValueByName(name:"WorkKey"){' + VALUE + '}}}}}}',
                     'variables': v})
        items = d['node']['items']
        for n in items['nodes']:
            text = ((n or {}).get('fieldValueByName') or {}).get('text') or ''
            if text.strip():
                out.append({'item_id': n['id'], 'work_key': text.strip()})
        if not items['pageInfo']['hasNextPage']:
            break
        cursor = items['pageInfo']['endCursor']
    print(json.dumps(out))
PYEOF
}

cmd_get_work_key() {
    [[ $# -eq 1 && "$1" =~ ^PVTI_[A-Za-z0-9_-]+$ ]] || { printf 'Usage: %s get-work-key <item_id>\n' "$0" >&2; exit 2; }
    _work_key_py get "$1"
}

cmd_set_work_key() {
    [[ $# -eq 2 && "$1" =~ ^PVTI_[A-Za-z0-9_-]+$ && "$2" =~ ^[a-z2-7]{8}$ ]] || {
        printf 'Usage: %s set-work-key <item_id> <token>\n' "$0" >&2; exit 2; }
    _work_key_py set "$1" "$2"
}

cmd_list_work_keys() {
    [[ $# -eq 0 ]] || { printf 'Usage: %s list-work-keys\n' "$0" >&2; exit 2; }
    _work_key_py list
}

subcommand="${1:-}"
[[ -n "$subcommand" ]] || _usage
shift

case "$subcommand" in
    create-draft)   cmd_create_draft "$@" ;;
    list-by-status) cmd_list_by_status "$@" ;;
    find-referencing) cmd_find_referencing "$@" ;;
    get-item)       cmd_get_item "$@" ;;
    item-for-issue) cmd_item_for_issue "$@" ;;
    update-field)   cmd_update_field "$@" ;;
    add-issue)      cmd_add_issue "$@" ;;
    add-pr)         cmd_add_pr "$@" ;;
    set-pr)         cmd_set_pr "$@" ;;
    delete-item)    cmd_delete_item "$@" ;;
    materialize)    cmd_materialize "$@" ;;
    get-work-key)   cmd_get_work_key "$@" ;;
    set-work-key)   cmd_set_work_key "$@" ;;
    list-work-keys) cmd_list_work_keys ;;
    *)
        printf 'Error: unknown subcommand: %s\n' "$subcommand" >&2
        _usage
        ;;
esac
