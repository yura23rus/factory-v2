"""Publish a snapshot of this checkout to the separate DEV service over SSH."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1]


def snapshot():
    paths = [ROOT / "factory_main.py", ROOT / "ops/factory-dev.service"]
    for package in ("factory", "tests"):
        paths.extend(sorted((ROOT / package).glob("*.py")))
    files = {p.relative_to(ROOT).as_posix(): p.read_text(encoding="utf-8") for p in paths}
    payload = json.dumps(files, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:16], payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host", help="SSH host from your OpenSSH config")
    parser.add_argument("--install", action="store_true", help="First installation only")
    args = parser.parse_args()
    release, payload = snapshot()
    driver = (ROOT / "ops/install_dev.py").read_text(encoding="utf-8")
    code = f"release={release!r}\ninstall={args.install!r}\npayload={payload!r}\n" + driver
    print(f"DEV {release}", flush=True)
    subprocess.run(["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                    "-o", "UpdateHostKeys=no", "-o", "ConnectTimeout=12", "-o", "ControlMaster=no",
                    "-o", "ControlPath=none", "--", args.host, "/usr/bin/python3 -IB -"],
                   input=code.encode("utf-8"), check=True)


if __name__ == "__main__":
    main()
