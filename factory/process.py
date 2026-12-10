import os
import signal
import subprocess
import tempfile
import time


class RunnerStopped(Exception):
    pass


def stop_process(process):
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        finally:
            if process.poll() is None:
                process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
            time.sleep(.15)
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait(timeout=5)


def run(argv, cwd, deadline, prompt="", allowed_env=(), check=True, *, stop=None, limit=None):
    def remaining():
        if stop is not None and stop.is_set():
            raise RunnerStopped("Runner stopped. Inspect the worktree before retrying.")
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("Ticket time budget expired. Inspect the worktree before retrying.")
        return seconds

    remaining()
    keys = ("PATH", "SystemRoot", "COMSPEC", "PATHEXT", "TEMP", "TMP", "HOME",
            "USERPROFILE", "APPDATA", "LOCALAPPDATA", "LANG", *allowed_env)
    env = {k: os.environ[k] for k in keys if k in os.environ}
    env.update(PYTHONIOENCODING="utf-8", GIT_TERMINAL_PROMPT="0")
    args = [prompt if arg == "{prompt}" else arg for arg in argv]
    if "{prompt}" in argv and len(subprocess.list2cmdline(args).encode("utf-8")) > 24000:
        raise ValueError("Prompt exceeds the argv budget. Configure this agent to read stdin.")

    # File-backed streams keep large patches and verbose checks out of RAM and
    # let the supervisor interrupt a process even when it never reads stdin.
    with tempfile.TemporaryFile() as inp, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        if "{prompt}" not in argv:
            inp.write(prompt.encode("utf-8"))
            inp.seek(0)
        with subprocess.Popen(args, cwd=cwd, env=env, stdin=inp, stdout=out, stderr=err,
                              start_new_session=os.name != "nt") as process:
            try:
                while True:
                    try:
                        if limit is not None and os.fstat(out.fileno()).st_size > limit:
                            raise ValueError(f"{argv[0]} output exceeds the {limit}-byte budget; split the task")
                        process.wait(timeout=min(.2, remaining()))
                        break
                    except subprocess.TimeoutExpired:
                        continue
            except BaseException:
                stop_process(process)
                raise
        size = out.seek(0, os.SEEK_END)
        if limit is not None and size > limit:
            raise ValueError(f"{argv[0]} output exceeds the {limit}-byte budget; split the task or reduce review context")
        out.seek(0 if limit is not None else max(0, size - 8192))
        err.seek(max(0, err.seek(0, os.SEEK_END) - 2048))
        result = subprocess.CompletedProcess(args, process.returncode,
                                             out.read().decode("utf-8", "replace"),
                                             err.read().decode("utf-8", "replace"))
    if check and result.returncode:
        raise RuntimeError(f"{argv[0]} exited {result.returncode}: {result.stderr[-1500:]}")
    return result
