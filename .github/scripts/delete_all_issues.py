"""Delete every issue in the repository, one page at a time, until none remain.

The REST API has no delete-issue endpoint: only the GraphQL `deleteIssue` mutation can delete,
and its actor needs admin on the repository, so this runs with a dedicated token rather than
GITHUB_TOKEN. Driven by .github/workflows/issues-delete-all.yml, which gates deletion behind a
typed confirmation and defaults to a dry run.

Deleting is permanent. It also removes the closed request issues the sync uses as tombstones:
the next sync run mirrors a new issue for every board request it still lists as open.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time

LIST = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    issues(first: 100, after: $after, states: [OPEN, CLOSED]) {
      pageInfo { hasNextPage endCursor }
      nodes { id number title }
    }
  }
}
"""

DELETE = """
mutation($id: ID!) {
  deleteIssue(input: {issueId: $id}) { clientMutationId }
}
"""


def run(args: list[str], tries: int = 4) -> str:
    for attempt in range(tries):
        proc = subprocess.run(args, capture_output=True, text=True)
        if proc.returncode == 0:
            return proc.stdout
        message = (proc.stderr or proc.stdout).strip()
        if attempt == tries - 1:
            raise SystemExit(f"gh failed: {message[:400]}")
        wait = 30 * (attempt + 1)
        print(f"  retrying in {wait}s: {message[:160]}", flush=True)
        time.sleep(wait)
    return ""


def graphql(query: str, **fields: str) -> dict:
    args = ["gh", "api", "graphql", "-f", f"query={query}"]
    for key, value in fields.items():
        args += ["-F", f"{key}={value}"]
    return json.loads(run(args))


def batch(owner: str, name: str) -> list[dict]:
    # Re-fetching the first page each round is deliberate: deleting shifts the cursor, so
    # paging while deleting would skip issues. Each round removes what it just fetched.
    data = graphql(LIST, owner=owner, name=name)
    return data["data"]["repository"]["issues"]["nodes"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--apply", action="store_true", help="delete; without it, only report")
    args = parser.parse_args()

    if not shutil.which("gh"):
        raise SystemExit("gh is not installed; this runs on a GitHub runner, not locally")

    owner, name = args.repo.split("/", 1)
    total = 0
    while True:
        nodes = batch(owner, name)
        if not nodes:
            break
        if not args.apply:
            print(
                f"dry run: {len(nodes)} issue(s) in the first page, "
                f"first #{nodes[0]['number']}: {nodes[0]['title'][:60]}"
            )
            print("dry run: pass --apply to delete every issue")
            return 0
        for node in nodes:
            graphql(DELETE, id=node["id"])
            total += 1
            if total % 50 == 0:
                print(f"  deleted {total}", flush=True)
            time.sleep(0.15)
    print(f"deleted {total} issue(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
