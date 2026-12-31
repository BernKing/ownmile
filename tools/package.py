"""Export committed source and the offline gallery. Never include a local runtime directory."""
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

BASE = Path(__file__).resolve().parents[1]
OUT = BASE / "dist"


def check_source(archive):
    root = "ownmile/"
    required = {"LICENSE", "ownmile/assets/Montserrat-OFL.txt", "setup.html", "pyproject.toml"}
    if not {root + name for name in required}.issubset(archive.namelist()):
        raise RuntimeError("Missing license or installation files.")
    for item in archive.infolist():
        path = Path(item.filename)
        name = path.name.lower()
        is_example = item.filename == root + "examples/.env.example"
        if (not item.filename.startswith(root) or stat.S_ISLNK(item.external_attr >> 16)
                or {part.lower() for part in path.parts} & {"..", ".git", ".runtime", "state", "stores.json", "credentials.json",
                                      "jobs.json", "__pycache__", "dist", "demo", ".venv", "backups"}
                or (not is_example and (name.startswith(".env") or ".env." in name))
                or name.startswith((".token-cache-", ".writeback-state.", "pending-"))
                or name.endswith((".env", ".pem", ".key", ".sqlite", ".sqlite3", ".db", "-wal", "-shm",
                                       ".log", ".sql", ".bak", ".p12", ".pfx", ".sqlite3.gz", ".sql.gz"))
                or name.endswith(("-journal", ".db.gz", ".sqlite.gz"))):
            raise RuntimeError(f"Unexpected path in release archive: {item.filename}")


def package():
    OUT.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=OUT) as tmp:
        stage = Path(tmp)
        bundle = stage / "ownmile.zip"
        subprocess.run(["git", "archive", "--format=zip", "--prefix=ownmile/",
                        "-o", bundle, "HEAD"], cwd=BASE, env=os.environ | {"TZ": "UTC"}, check=True)
        with ZipFile(bundle, "a", compression=ZIP_DEFLATED) as archive:
            check_source(archive)
            archive.extractall(stage)
            source = stage / "ownmile"
            subprocess.run([sys.executable, "-I", "tools/build_demo.py"], cwd=source, check=True)
            for name in ("index.html", "setup.html"):
                # The build time and local umask must not affect the release checksum.
                info = ZipInfo("ownmile/demo/" + name, archive.getinfo("ownmile/setup.html").date_time)
                info.external_attr = 0o100644 << 16
                archive.writestr(info, (source / "dist/demo" / name).read_bytes(), compress_type=ZIP_DEFLATED)
            if archive.testzip() is not None:
                raise RuntimeError("Archive verification failed.")
        bundle.replace(OUT / bundle.name)
    print(OUT / bundle.name)


if __name__ == "__main__":
    package()
