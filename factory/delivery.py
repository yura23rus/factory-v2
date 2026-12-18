"""Deliver only a reviewed commit, using the project's pinned destination."""
import json
import re
import time
from urllib.parse import urlencode


MODES = ("verify", "local", "github-pr", "github-merge")


def policy(project):
    mode = project.get("delivery", "verify")
    if mode not in MODES:
        raise ValueError(f"Unknown delivery mode: {mode}")
    if mode == "verify":
        return mode, None
    base = project.get("base")
    if (not isinstance(base, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./-]*", base)
            or base == "HEAD" or base.startswith("refs/") or ".." in base
            or any(not part or part.startswith(".") or part.endswith((".", ".lock")) for part in base.split("/"))):
        raise ValueError("Delivery requires an explicit local branch name in base")
    if mode == "local":
        return mode, base
    name = project.get("github_repo")
    if (not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+", name)
            or name.split("/")[1] in (".", "..") or name.endswith(".git")):
        raise ValueError("Set github_repo to owner/repository")
    return mode, f"{name}#{base}"


class Delivery:
    def __init__(self, project, job, command):
        self.mode, target = policy(project)
        if (job["delivery"], job["target"]) != (self.mode, target):
            raise ValueError("Delivery settings changed since submission. Review before resubmitting.")
        self.repo = project["repo"]
        self.base = project.get("base", "HEAD")
        self.slug = project.get("github_repo")
        self.command = command
        self.branch = job["branch"]
        self.ticket = job["id"]

    def git(self, *args):
        return self.command(["git", *args], self.repo).stdout.strip()

    def require_clean_base(self, expected):
        if (self.git("symbolic-ref", "-q", "HEAD") != "refs/heads/" + self.base
                or self.git("rev-parse", "HEAD") != expected
                or self.git("status", "--porcelain", "--untracked-files=all")):
            raise ValueError("Expected a clean checkout of the unchanged base branch")

    def fast_forward(self, old, new):
        self.require_clean_base(old)
        self.git("merge-base", "--is-ancestor", old, new)
        self.git("merge", "--ff-only", "--no-overwrite-ignore", "--no-edit", new)
        self.require_clean_base(new)

    def origin(self):
        fetch = self.git("remote", "get-url", "--all", "origin")
        push = self.git("remote", "get-url", "--push", "--all", "origin")
        allowed = {prefix + self.slug.lower() + suffix
                   for prefix in ("https://github.com/", "git@github.com:", "ssh://git@github.com/")
                   for suffix in ("", ".git")}
        if fetch.lower() not in allowed or push.lower() not in allowed:
            raise ValueError("Git origin must match the configured GitHub repository for fetch and push")
        return fetch, push

    def remote_git(self, *args):
        return self.command(["git", "-c", "credential.helper=",
                             "-c", "credential.https://github.com.helper=!gh auth git-credential",
                             *args], self.repo, allowed_env=("GH_TOKEN", "GITHUB_TOKEN")).stdout.strip()

    def fetch(self):
        url, _ = self.origin()
        self.remote_git("fetch", "--no-tags", "--no-recurse-submodules", url, "refs/heads/" + self.base)
        return self.git("rev-parse", "FETCH_HEAD^{commit}")

    def prepare(self, local):
        if self.mode != "verify":
            self.require_clean_base(local)
        if self.mode.startswith("github-"):
            remote = self.fetch()
            if local != remote:
                # Never publish local-only changes as part of the task.
                self.fast_forward(local, remote)
            return remote
        return local

    def api(self, path, method="GET", body=None):
        argv = ["gh", "api", "--hostname", "github.com", "--method", method,
                f"repos/{self.slug}/pulls{path}"]
        if body is not None:
            argv += ["--input", "-"]
        result = self.command(argv, self.repo, json.dumps(body) if body is not None else "",
                              allowed_env=("GH_TOKEN", "GITHUB_TOKEN"), limit=1024 * 1024, check=False)
        if result.returncode:
            match = re.search(r"HTTP (\d{3})", result.stderr)
            code = match[1] if match else "unknown"
            if method == "PUT" and code == "405":
                return None
            raise RuntimeError(f"GitHub {method} failed (HTTP {code}). Inspect the branch and PR before retrying.")
        return json.loads(result.stdout)

    def validate_pr(self, pr, sha, base):
        for side, branch, revision in (("base", self.base, base), ("head", self.branch, sha)):
            ref = pr[side]
            if (ref["repo"]["full_name"].lower() != self.slug.lower()
                    or ref["ref"] != branch or ref["sha"] != revision):
                raise ValueError("GitHub PR branch, repository or revision changed")
        if pr["state"] != "open" or type(pr["number"]) is not int:
            raise ValueError("Expected one open GitHub PR")

    def publish(self, sha, target, save_pr):
        self.require_clean_base(target)
        self.git("merge-base", "--is-ancestor", target, sha)
        if self.mode == "local":
            self.fast_forward(target, sha)
            return "merged", sha, f"Fast-forwarded {self.base} to reviewed commit {sha}"

        if self.fetch() != target:
            raise ValueError("GitHub base moved. Check and review against the new base first.")
        _, url = self.origin()
        self.remote_git("push", "--no-follow-tags", "--recurse-submodules=no", url,
                        f"{sha}:refs/heads/{self.branch}")
        query = urlencode({"head": self.slug.split("/")[0] + ":" + self.branch,
                           "base": self.base, "state": "open"})
        matches = self.api("?" + query)
        if len(matches) > 1:
            raise ValueError("Ambiguous PR for task branch")
        pr = matches[0] if matches else self.api("", "POST", {
            "title": f"Factory task {self.ticket[:12]}",
            "body": f"Factory ticket: {self.ticket}\n\nChecks and independent review passed for {sha}.",
            "head": self.branch, "base": self.base, "draft": self.mode == "github-pr"})
        self.validate_pr(pr, sha, target)
        number = pr["number"]
        link = f"https://github.com/{self.slug}/pull/{number}"
        save_pr(link)
        if self.mode == "github-pr":
            return "pr_open", None, f"PR open: {link}"

        # Never push to the base or bypass branch protection. Give required CI time to finish.
        until = time.monotonic() + 120
        while True:
            current = self.api(f"/{number}")
            self.validate_pr(current, sha, target)
            if current["draft"]:
                raise ValueError("Refusing to merge a draft PR")
            result = self.api(f"/{number}/merge", "PUT", {"sha": sha, "merge_method": "merge"})
            if result is not None:
                break
            if time.monotonic() >= until or current.get("mergeable") is False:
                raise ValueError("GitHub did not allow the merge. Check CI, reviews and branch rules.")
            time.sleep(5)
        if result.get("merged") is not True or not re.fullmatch(r"[a-f0-9]{40,64}", result.get("sha", "")):
            raise RuntimeError("GitHub did not confirm the merge. Inspect the PR before retrying.")
        merged = result["sha"]
        detail = f"GitHub merged {link} as {merged}"
        try:
            self.fetch()
            self.git("merge-base", "--is-ancestor", sha, merged)
            self.fast_forward(target, merged)
        except Exception:
            # A confirmed remote merge must never be resubmitted due to a local sync failure.
            detail += ". Local sync incomplete, check the base checkout."
        return "merged", merged, detail
