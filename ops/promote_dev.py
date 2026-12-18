"""Publish this checkout through the tested DEV -> main path. Never contacts a VPS."""
import json
from pathlib import Path
import subprocess
import time
from urllib.parse import urlencode


ROOT = Path(__file__).resolve().parents[1]
REPO = "yura23rus/factory-v2"
DEV = "codex/factory-dev"
WORKFLOW = ".github/workflows/factory-dev.yml"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def command(*args, body=None):
    return subprocess.run(args, cwd=ROOT, check=True, timeout=90, stdout=subprocess.PIPE,
                          input=json.dumps(body).encode() if body else b"").stdout.decode().strip()


def api(path, method="GET", **body):
    return json.loads(command("gh", "api", "--hostname", "github.com", "-X", method,
                              f"repos/{REPO}/{path}", *(["--input", "-"] if body else []), body=body))


def ref(name):
    return api("git/ref/heads/" + name)["object"]["sha"]


def checks(head):
    query = urlencode(dict(branch=DEV, event="push", head_sha=head))
    for _ in range(100):
        runs = api("actions/runs?" + query)["workflow_runs"]
        run = next((r for r in runs if r["path"] == WORKFLOW and r["head_sha"] == head
                    and r["event"] == "push" and r["head_branch"] == DEV
                    and r["head_repository"]["full_name"] == REPO), None)
        if run and run["status"] == "completed":
            require(run["conclusion"] == "success", "Synthetic checks failed: " + run["html_url"])
            jobs = api(f"actions/runs/{run['id']}/jobs")["jobs"]
            require(any(j["name"] == "synthetic" and j["conclusion"] == "success" for j in jobs),
                    "No successful synthetic job")
            return run["html_url"]
        time.sleep(8)
    raise TimeoutError("No completed synthetic run for " + head)


def promote(head, base, tree, evidence):
    require(ref(DEV) == head and ref("main") == base, "Branch changed during checks")
    query = urlencode(dict(state="open", head=REPO.split("/")[0] + ":" + DEV, base="main"))
    prs = api("pulls?" + query)
    require(len(prs) <= 1, "Ambiguous DEV PR")
    pr = prs[0] if prs else api("pulls", "POST", head=DEV, base="main", draft=False,
                              title=f"Factory DEV to main · {head[:8]}",
                              body=f"Synthetic checks: {evidence}\n\nSTABLE deployment stays manual.")
    number = pr["number"]
    print(f"https://github.com/{REPO}/pull/{number}", flush=True)
    for _ in range(20):
        current = api(f"pulls/{number}")
        require(current["state"] == "open" and not current["draft"], "PR closed or draft")
        for side, branch, revision in (("base", "main", base), ("head", DEV, head)):
            part = current[side]
            require(part["repo"]["full_name"] == REPO and part["ref"] == branch
                    and part["sha"] == revision, "PR destination or revision changed")
        if current["mergeable"] is not None:
            break
        time.sleep(2)
    require(current["mergeable"] and current["mergeable_state"] == "clean", "PR is not ready")
    require(ref("main") == base, "main changed before merge")
    result = api(f"pulls/{number}/merge", "PUT", sha=head, merge_method="merge")
    require(result["merged"] is True, "Merge not confirmed")
    sha = result["sha"]
    require(api("git/commits/" + sha)["tree"]["sha"] == tree, "Unexpected merged tree. Stop release.")
    print("Ready for manual STABLE deployment:", sha)


def main():
    def git(*args):
        return command("git", *args)
    require(git("branch", "--show-current") == DEV and not git("status", "--porcelain"),
            "Expected clean DEV checkout")
    for flags in ([], ["--push"]):
        require(git("remote", "get-url", *flags, "--all", "origin") == f"https://github.com/{REPO}.git",
                "Unexpected origin")
    head = git("rev-parse", "HEAD")
    git("fetch", "--no-tags", "origin", "refs/heads/main")
    base = git("rev-parse", "FETCH_HEAD")
    tree = git("rev-parse", head + "^{tree}")
    require(git("merge-tree", "--write-tree", base, head) == tree, "Sync main into DEV first")
    git("push", "--no-follow-tags", "origin", head + ":refs/heads/" + DEV)
    if git("rev-parse", base + "^{tree}") == tree:
        print("Already in main:", base)
        return
    print("Waiting for synthetic checks on", head, flush=True)
    evidence = checks(head)
    print(evidence, flush=True)
    promote(head, base, tree, evidence)


if __name__ == "__main__":
    main()
