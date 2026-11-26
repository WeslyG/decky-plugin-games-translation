"""Package an already built Decky plugin for sideloading."""
import argparse
import sys
from pathlib import Path
from stat import S_IFREG
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.backend.archive_contract import atomic_file, validate_https_url  # noqa: E402

FILES = ("main.py", "src/__init__.py", "src/backend/__init__.py", "src/backend/voiceovers.py", "src/backend/voiceover_storage.py", "src/backend/downloads.py", "src/backend/archive_contract.py", "src/backend/catalog_store.py",
         "plugin.json", "package.json", "LICENSE")
PLUGIN = "decky-game-voiceovers/"


def add_file(archive, name, contents):
    entry = ZipInfo(PLUGIN + name)
    entry.create_system = 3  # Decky extracts the ZIP on Linux.
    entry.external_attr = (S_IFREG | 0o644) << 16
    archive.writestr(entry, contents, compress_type=ZIP_DEFLATED)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "out/decky-game-voiceovers.zip")
    parser.add_argument("--dist", type=Path, default=ROOT / "dist", help="Directory with the built Decky frontend")
    parser.add_argument("--catalog-url", help="Default HTTPS address of the published Decky catalog")
    args = parser.parse_args()
    if not (args.dist / "index.js").is_file():
        raise SystemExit("Run pnpm build before packaging.")
    try:
        if args.catalog_url:
            validate_https_url(args.catalog_url)
    except ValueError:
        parser.error("--catalog-url must be an HTTPS URL without credentials")
    output = args.output
    output.parent.mkdir(parents=True, exist_ok=True)
    with atomic_file(output) as temporary, ZipFile(temporary, "w") as archive:
        if args.catalog_url:
            add_file(archive, "catalog-url.txt", args.catalog_url + "\n")
        for name in FILES:
            add_file(archive, name, (ROOT / name).read_bytes())
        for path in sorted(args.dist.rglob("*")):
            if path.is_file():
                add_file(archive, "dist/" + path.relative_to(args.dist).as_posix(), path.read_bytes())
        # The outer ZIP is also readable by the deployment process on Linux.
        temporary.chmod(0o644)
    print(output)


if __name__ == "__main__":
    main()
