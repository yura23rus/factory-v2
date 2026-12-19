import json
import logging
import time
import tomllib
from pathlib import PurePosixPath

from .board import SUCCESS
from .delivery import Delivery, policy
from .design import design_handoff
from .process import RunnerStopped, run
from .review import review_revision

logger = logging.getLogger(__name__)


def load_projects(path):
    with path.open("rb") as stream:
        projects = tomllib.load(stream).get("projects", {})
    for name, project in projects.items():
        policy(project)
        repo = (path.parent / project["repo"]).resolve(strict=True)
        project["repo"] = repo
        if not (repo / ".git").exists():
            raise ValueError(f"{name}: repo must be a Git working directory")
        roles = ["coder", "reviewer"]
        if "designer" in project:
            roles.append("designer")
        for key in [*roles, "checks"]:
            commands = project[key] if key == "checks" else [project[key]]
            if not commands or not all(isinstance(cmd, list) and cmd and
                                       all(isinstance(v, str) and v for v in cmd) for cmd in commands):
                raise ValueError(f"{name}: expected argument arrays in {key}")
        if len({tuple(project[role]) for role in roles}) != len(roles):
            raise ValueError(f"{name}: configure distinct commands for each agent")
        if not isinstance(project.get("agent_env", []), list) or not all(
                isinstance(key, str) and key.upper() not in {"FACTORY_TOKEN", "GITHUB_TOKEN", "GH_TOKEN"}
                for key in project.get("agent_env", [])):
            raise ValueError(f"{name}: invalid agent environment allowlist")
        files = project.get("review_files", [])
        if not isinstance(files, list) or not all(isinstance(p, str) and p and
                not PurePosixPath(p).is_absolute() and ".." not in PurePosixPath(p).parts for p in files):
            raise ValueError(f"{name}: review_files must contain repository-relative file paths")
        if any(type(project.get(k, 1)) is not int or project.get(k, 1) < 1
               for k in ("rounds", "minutes")):
            raise ValueError(f"{name}: budgets must be positive integers")
    return projects


def execute(board, job, project, root, stop=None):
    ticket, branch = job["id"], job["branch"]
    repo = project["repo"]
    tree = root / "worktrees" / branch.removeprefix("task/")
    deadline = time.monotonic() + 60 * project.get("minutes", 30)
    state = job["state"]
    history = []
    sha = None
    plan = ""
    rounds = project.get("rounds", 3)

    def move(to, detail, revision=None, merge_sha=None):
        nonlocal state
        board.transition(ticket, state, to, detail, sha=revision, merge_sha=merge_sha)
        state = to

    def command(argv, cwd, prompt="", allowed_env=(), **kwargs):
        return run(argv, cwd, deadline, prompt, allowed_env, stop=stop, **kwargs)

    def git_output(*args, limit=80000):
        return command(["git", *args], tree, limit=limit).stdout

    def git(*args):
        return git_output(*args).rstrip("\r\n")

    def current_base():
        return command(["git", "rev-parse", "--verify", "--end-of-options",
                        project.get("base", "HEAD") + "^{commit}"], repo).stdout.strip()

    def ensure_revision(revision):
        if (git("branch", "--show-current") != branch or git("rev-parse", branch) != revision or
                git("rev-parse", "HEAD") != revision or git("status", "--porcelain")):
            raise ValueError("Expected the assigned branch at the submitted SHA and a clean worktree")

    try:
        tree.parent.mkdir(parents=True, exist_ok=True)
        delivery = Delivery(project, job, command)
        base = delivery.prepare(current_base())
        command(["git", "worktree", "add", "-b", branch, str(tree), base], repo)
        request = {"goal": job["goal"], "criteria": job["criteria"]}
        brief = json.dumps(request, ensure_ascii=False)
        if state == "designing":
            if not project.get("designer"):
                raise ValueError("Designer is no longer configured for this project")
            handoff = design_handoff(command, project, brief)
            ensure_revision(base)
            request["ui_design"] = handoff
            brief = json.dumps(request, ensure_ascii=False)
            move("planning" if job["planning"] else "coding",
                 "UI design: " + json.dumps(handoff, ensure_ascii=False))
        if state == "planning":
            plan = command(project["coder"], tree,
                           f"FACTORY_V2_PLAN. Read the brief and outline files, steps and tests. "
                           f"Leave files and branch unchanged. Brief: {brief}",
                           project.get("agent_env", []), limit=8000).stdout.strip()
            ensure_revision(base)
            if not plan:
                raise ValueError("Planner returned an empty plan")
            move("coding", plan)

        for round_no in range(1, rounds + 1):
            previous = sha or base
            prompt = (f"FACTORY_V2_CODER. Implement the brief in the current Git worktree. Commit your changes on {branch}. "
                      f"Leave a clean tree. Brief: {brief}\nPlan: {plan}\nPrevious findings:\n" + "\n".join(history))
            command(project["coder"], tree, prompt, project.get("agent_env", []))
            candidate = git("rev-parse", "HEAD")
            ensure_revision(candidate)
            if candidate == previous:
                raise ValueError("Coder left no new commit on the assigned branch")
            git("merge-base", "--is-ancestor", base, candidate)
            sha = candidate
            comparison = git("merge-base", current_base(), sha)
            if not git("diff", "--name-only", comparison, sha):
                raise ValueError("Commit contains no changes relative to the project base")
            move("checking", f"Round {round_no}, commit {sha}", sha)
            for check in project["checks"]:
                result = command(check, tree, check=False)
                if result.returncode:
                    feedback = f"Check {check[0]} failed: {(result.stdout + result.stderr)[-2000:]}"
                    break
            else:
                ensure_revision(sha)
                move("reviewing", f"All {len(project['checks'])} project checks passed on {sha}", sha)
                items = review_revision(command, project, brief, plan, sha, comparison, len(job["criteria"]), git_output)
                feedback = json.dumps(items, ensure_ascii=False)
                ensure_revision(sha)
                if all(i["passed"] for i in items):
                    target = current_base()
                    merge = command(["git", "merge-tree", "--write-tree", target, sha], tree, check=False)
                    if merge.returncode == 0:
                        evidence = f"Clean merge with base {target}. Evidence: {feedback}"
                        if delivery.mode == "verify":
                            move("verified", evidence, sha)
                            return
                        if target != comparison:
                            raise ValueError("Base changed since the reviewed diff. Recheck before publishing.")
                        ensure_revision(sha)
                        move("publishing", evidence, sha)
                        outcome, merged, detail = delivery.publish(
                            sha, target, lambda url: board.record_pr(ticket, sha, url))
                        move(outcome, detail, sha, merged)
                        return
                    if merge.returncode != 1:
                        raise RuntimeError(f"Git merge check failed: {merge.stderr}")
                    feedback = f"Resolve merge conflicts with base {target}: {merge.stdout[-1500:]}"
            finding = f"Round {round_no} ({state}): {feedback}"
            if round_no == rounds:
                move("blocked", "Round limit reached. " + finding, sha)
                return
            history.append(finding)
            move("coding", finding)
    except (TimeoutError, RunnerStopped) as exc:
        move("stalled", str(exc), sha)
    except Exception as exc:
        move("blocked", str(exc)[:2000], sha)
    finally:
        if state in SUCCESS:
            try:
                run(["git", "worktree", "remove", str(tree)], repo, time.monotonic() + 10)
            except Exception:
                logger.warning("Verified branch retained; inspect worktree %s for cleanup", tree, exc_info=True)


def work(board, projects, root, stop, gate=None):
    needs_recovery = False
    while not stop.is_set():
        try:
            if needs_recovery:
                board.recover("Worker interrupted. Inspect the worktree before retrying.")
                needs_recovery = False
            if gate is not None and not gate()["ready"]:
                stop.wait(10)
                continue
            job = board.claim()
            if job is None:
                stop.wait(2 if gate is not None else .25)
            elif job["project"] not in projects:
                board.transition(job["id"], job["state"], "blocked", "Project is missing from runner config")
            else:
                execute(board, job, projects[job["project"]], root, stop)
        except Exception:
            logger.exception("Worker failed; reconciling active ticket before claiming more work")
            needs_recovery = True
            stop.wait(1)
