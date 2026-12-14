"""Build a deterministic allowlisted MCP-only deployment archive."""
import sys
from pathlib import Path
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
SOURCES = ("agent_grants.py", "azure_storage.py", "directory_snapshot.py", "membership.py",
           "expertise.py", "expertise_catalog.json",
           "member_enrichment.py", "people_match.py", "gmg_mcp/__init__.py", "gmg_mcp/responses.py",
           "gmg_mcp/hosted.py", "gmg_mcp/hosted_auth.py", "gmg_mcp/member_tools.py", "gmg_mcp/catalog.py")


def build(output):
    with ZipFile(output, "x") as package:
        for base, names in ((HERE, ("host.json", "requirements.txt", "function_app.py")), (ROOT, SOURCES)):
            for name in names:
                item = ZipInfo(name)
                item.external_attr = 0o100644 << 16
                package.writestr(item, (base / name).read_bytes(), compress_type=ZIP_DEFLATED)


if __name__ == "__main__":
    build(sys.argv[1])
