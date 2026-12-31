"""Manage a new Compose installation. Never reuse a host's default Compose project."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import time
import tomllib

BASE = Path(__file__).resolve().parents[1]
PRIVATE = BASE / ".runtime"
STATE = PRIVATE / "state.json"
ENV = PRIVATE / "tracker.env"


def command(*args, cwd=BASE, capture=False, env=None):
    result = subprocess.run(args, cwd=cwd, env=env, check=True, text=True,
                            stdout=subprocess.PIPE if capture else None)
    if capture:
        return result.stdout.strip()


def save(state):
    with tempfile.NamedTemporaryFile("w", dir=PRIVATE, delete=False) as file:
        json.dump(state, file)
        file.flush()
        os.fsync(file.fileno())
    os.replace(file.name, STATE)


def compose(state, image, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("COMPOSE_", "TRACKER_"))}
    env["TRACKER_IMAGE"] = image
    command("docker", "compose", "--project-name", state["project"], "--env-file", ENV,
            "-f", BASE / "compose.yaml", *args, env=env)


def start(state, release):
    compose(state, release["image"], "up", "-d", "--no-build", "--pull", "never",
            "--wait", "--wait-timeout", "90")


def restore(state):
    start(state, state["current"])
    state.pop("pending", None)
    save(state)


def switch(state, candidate):
    old = state.get("current")
    if old:
        destination = f"/data/before-{int(time.time())}-{secrets.token_hex(3)}.sqlite3"
        compose(state, old["image"], "exec", "-T", "tracker", "python", "-m",
                "ownmile.operations.tracker_backup", "/data/tracker.sqlite3", destination)
        print("Verified pre-update backup", destination, flush=True)
        state["pending"] = candidate
        save(state)
    try:
        start(state, candidate)
    except (OSError, subprocess.CalledProcessError, KeyboardInterrupt):
        if old:
            print("Restoring the previous image.", flush=True)
            restore(state)
        raise
    state.update(previous=old, current=candidate)
    state["highest"] = max(state.get("highest", "0.0.0"), candidate["version"], key=version)
    state.pop("pending", None)
    save(state)


def version(value):
    # A beta is a manual install. A stable release sorts above all betas of the same version.
    part = r"(0|[1-9][0-9]{0,7})"
    match = re.fullmatch(rf"{part}\.{part}\.{part}(?:-beta\.([1-9][0-9]{{0,7}}))?", value)
    if not match:
        raise SystemExit("Expected a version such as 1.0.1 or 1.0.1-beta.1.")
    major, minor, patch, beta = match.groups()
    return int(major), int(minor), int(patch), beta is None, int(beta or 0)


def build(state, source, expected=None):
    if (source / "deploy/data-version").read_text().strip() != "1":
        raise SystemExit("Incompatible storage format. Review the migration guide.")
    number = tomllib.loads((source / "pyproject.toml").read_text())["project"]["version"]
    version(number)
    if expected and number != expected:
        raise SystemExit("Release version mismatch.")
    if state.get("current") and version(number) <= version(state["current"]["version"]):
        raise SystemExit("Use a newer release or choose rollback.")
    image = state["project"] + ":" + secrets.token_hex(8)
    command("docker", "build", "--pull", "--tag", image, source)
    switch(state, dict(image=image, version=number))


def automatic(state):
    # The source URL and pinned SSH signers live outside all downloaded code.
    source = PRIVATE / "source"
    url = source.read_text().strip() if source.is_file() else ""
    keys = PRIVATE / "allowed_signers"
    if not url.startswith("https://") or not keys.is_file():
        raise SystemExit("Set a trusted HTTPS release source and pinned SSH signers.")
    refs = command("git", "ls-remote", "--refs", "--tags", url, "v*", capture=True)
    numbers = re.findall(r"refs/tags/v([0-9]{1,8}\.[0-9]{1,8}\.[0-9]{1,8})$", refs, re.M)
    highest = version(state["highest"])
    if not numbers or version(latest := max(numbers, key=version)) <= highest:
        print("No newer stable release.")
        return
    tag = "v" + latest
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp)
        command("git", "init", "-q", cwd=src)
        command("git", "fetch", "--depth=1", "--no-tags", url, "refs/tags/" + tag, cwd=src)
        data = command("git", "cat-file", "tag", "FETCH_HEAD", cwd=src, capture=True)
        if data.splitlines()[2] != "tag " + tag or "-----BEGIN SSH SIGNATURE-----" not in data:
            raise SystemExit("Require an SSH-signed annotated release tag.")
        command("git", "-c", "gpg.program=/bin/false", "-c", "gpg.x509.program=/bin/false",
                "-c", f"gpg.ssh.allowedSignersFile={keys}", "-c", "gpg.minTrustLevel=fully",
                "verify-tag", "FETCH_HEAD", cwd=src)
        command("git", "checkout", "--detach", "FETCH_HEAD", cwd=src)
        build(state, src, latest)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("install", "status", "restart", "pause", "resume", "update", "auto", "rollback"))
    parser.add_argument("release", nargs="?", type=Path, help="Trusted, unpacked newer source for update")
    args = parser.parse_args()
    if (args.action == "update") != bool(args.release):
        parser.error("Only update takes a path to a release.")
    os.umask(0o077)
    PRIVATE.mkdir(exist_ok=True, mode=0o700)
    with (PRIVATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not STATE.exists():
            if args.action != "install":
                parser.error("Run install in a new directory first.")
            save({"project": "parcel-" + secrets.token_hex(8)})
        state = json.loads(STATE.read_text())
        if state.get("pending"):
            restore(state)
            raise SystemExit("Recovered an interrupted switch. Review status before proceeding.")
        if args.action == "install":
            if state.get("current"):
                parser.error("Already installed.")
            if not ENV.exists():
                with ENV.open("x") as f:
                    f.write("TRACKER_OPERATOR_PASSWORD=" + secrets.token_urlsafe(36) + "\n")
            build(state, BASE)
            print("Open http://127.0.0.1:8080 as admin. The password is in", ENV)
        elif not state.get("current"):
            parser.error("Finish install first.")
        elif args.action == "status":
            compose(state, state["current"]["image"], "ps")
            print("Current version", state["current"]["version"])
        elif args.action in {"pause", "resume"}:
            toggle = ["touch"] if args.action == "pause" else ["rm", "-f"]
            compose(state, state["current"]["image"], "exec", "-T", "tracker", *toggle, "/data/paused")
        elif args.action == "restart":
            start(state, state["current"])
        elif args.action == "rollback":
            if not state.get("previous"):
                parser.error("No previous image.")
            switch(state, state["previous"])
        elif args.action == "auto":
            automatic(state)
        else:
            build(state, args.release.resolve(strict=True))


if __name__ == "__main__":
    try:
        main()
    except BlockingIOError:
        raise SystemExit("Another management command is running.") from None
    except FileNotFoundError as error:
        raise SystemExit(f"Could not find {error.filename}. Check the installation prerequisites and paths.") from None
    except subprocess.CalledProcessError as error:
        raise SystemExit(f"{error.cmd[0]} failed. Check the message above and run status before retrying.") from None
