"""VPS fallback for trusted projects. Called only in the transient systemd unit."""
import ctypes
import os
from pathlib import Path
import struct
import sys
import tempfile


def restrict(directory):
    # Linux Landlock ABI 3. Allow Python's standard library and the temporary checkout.
    if os.uname().machine not in ("x86_64", "aarch64"):
        raise RuntimeError("Unsupported Landlock architecture")
    libc = ctypes.CDLL(None, use_errno=True)

    def call(number, *args):
        rc = libc.syscall(number, *args)
        if rc < 0:
            raise OSError(ctypes.get_errno(), "Landlock restriction failed")
        return rc

    if call(444, 0, 0, 1) < 3:
        raise RuntimeError("Need Landlock ABI 3")
    read = (1 << 2) | (1 << 3)
    writable = read | (1 << 1) | (1 << 4) | (1 << 5) | (1 << 7) | (1 << 8) | (1 << 13) | (1 << 14)
    ruleset = call(444, struct.pack("=Q", (1 << 15) - 1), 8, 0)
    try:
        for path, mask in ((directory, writable), ("/usr/lib", read), ("/dev/null", 6)):
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                call(445, ruleset, 1, struct.pack("=Qi", mask, fd), 0)
            finally:
                os.close(fd)
        if libc.prctl(38, 1, 0, 0, 0):
            raise OSError(ctypes.get_errno(), "no_new_privs failed")
        call(446, ruleset, 0)
    finally:
        os.close(ruleset)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from worker import BUILD
    sys.path.pop(0)
    with tempfile.TemporaryDirectory(prefix="factory-check-") as work:
        child = os.fork()
        if child == 0:
            try:
                os.chdir(work)
                os.environ["TMPDIR"] = work
                tempfile.tempdir = work
                restrict(work)
                sys.argv = ["factory-check", "verify"]
                exec(BUILD, {"__name__": "__main__"})
            except SystemExit as exc:
                if isinstance(exc.code, str):
                    print(exc.code, file=sys.stderr)
                sys.stdout.flush()
                sys.stderr.flush()
                os._exit(0 if exc.code == 0 else 1)
            except BaseException:
                import traceback
                traceback.print_exc()
                os._exit(1)
            os._exit(1)
        status = os.waitpid(child, 0)[1]
        sys.exit(0 if status == 0 else 1)
