"""Build a standalone worker source ZIP for Azure Functions Flex remote build."""

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

WORKER = Path(__file__).resolve().parent
ROOT = WORKER.parents[2]
SHARED = ("almashines_extractor.py", "azure_storage.py", "directory_snapshot.py",
          "member_enrichment.py", "membership.py", "paired_directory.py", "seed_local_directory.py")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    with ZipFile(parser.parse_args().output, "x", compression=ZIP_DEFLATED) as archive:
        for name in ("function_app.py", "sync_worker.py", "host.json", "requirements.txt"):
            archive.write(WORKER / name, name)
        for name in SHARED:
            archive.write(ROOT / name, name)


if __name__ == "__main__":
    main()
