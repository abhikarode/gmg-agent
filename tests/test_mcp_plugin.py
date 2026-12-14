"""Static checks for the GMG plugin bundle. No installation, network or credentials."""

import json
from pathlib import Path
import re
import unittest

BUNDLE = Path(__file__).resolve().parents[1] / "plugins" / "gmg-community-desk"
SERVER = "https://gmg-mcp-4dbcc4d1.azurewebsites.net/mcp"
SCHEMAS = "https://agent-plugins.org/schemas/1.0.0"
SKILL = "skills/find-gmg/SKILL.md"


def read(relative):
    return (BUNDLE / relative).read_text(encoding="utf-8")


class PluginTest(unittest.TestCase):
    def test_optional_private_marketplace(self):
        root = BUNDLE.parents[1]
        market = json.loads((root / ".agents/plugins/marketplace.json").read_text())
        self.assertEqual(market["name"], "gmg-member-pilot")
        item, = market["plugins"]
        self.assertEqual(item["name"], BUNDLE.name)
        self.assertEqual(item["source"], {"source": "local", "path": "./plugins/" + BUNDLE.name})
        self.assertEqual(item["policy"], {"installation": "AVAILABLE", "authentication": "ON_INSTALL"})

    def test_manifests_agree(self):
        portable = json.loads(read("plugin.json"))
        claude = json.loads(read(".claude-plugin/plugin.json"))
        codex = json.loads(read(".codex-plugin/plugin.json"))
        self.assertEqual(portable.pop("$schema"), f"{SCHEMAS}/plugin.schema.json")
        self.assertEqual(set(portable), {"name", "version", "description", "author"})
        self.assertEqual(portable["name"], BUNDLE.name)
        self.assertRegex(portable["version"], r"^\d+\.\d+\.\d+$")
        self.assertEqual(claude, portable)
        self.assertEqual(codex.pop("skills"), "./skills/")
        self.assertEqual(codex.pop("mcpServers"), "./.mcp.json")
        self.assertEqual(codex.pop("interface")["capabilities"], ["Read"])
        self.assertEqual(codex, portable)

    def test_only_remote_http_with_server_discovery(self):
        for filename, transport in (("mcp.json", "streamable-http"), (".mcp.json", "http")):
            with self.subTest(filename=filename):
                config = json.loads(read(filename))
                if filename == "mcp.json":
                    self.assertEqual(config.pop("$schema"), f"{SCHEMAS}/mcp.schema.json")
                self.assertEqual(config, {"mcpServers": {"gmg": {"type": transport, "url": SERVER}}})
        guide = read("README.md")
        self.assertIn(SERVER, guide)
        self.assertIn("gmg:member:read", guide)
        self.assertIn("Disconnect all apps", guide)

    def test_no_executables_credentials_or_hooks(self):
        files = set()
        for path in BUNDLE.rglob("*"):
            self.assertFalse(path.is_symlink(), path)
            if path.is_file() and path.name != ".DS_Store":
                relative = path.relative_to(BUNDLE).as_posix()
                files.add(relative)
                self.assertFalse(path.stat().st_mode & 0o111, relative)
                self.assertNotRegex(
                    read(relative),
                    r"(?i)bearer\s+\S+|client[_-]?secret|access[_-]?token|-----BEGIN|\$\{|[\w.+-]+@[\w.-]+",
                )
        self.assertEqual(files, {
            "plugin.json", ".claude-plugin/plugin.json", ".codex-plugin/plugin.json",
            ".mcp.json", "mcp.json", "README.md", SKILL,
        })

    def test_member_initiated_skill(self):
        skill = read(SKILL)
        self.assertRegex(skill, r"^---\nname: find-gmg\ndescription: [^\n]+\n---\n")
        self.assertCountEqual(re.findall(r"`(gmg_[a-z_]+)`", skill), [
            "gmg_find_member", "gmg_find_expertise", "gmg_list_events",
            "gmg_get_event", "gmg_find_programs", "gmg_get_program",
        ])
        for rule in ("read-only", "explicitly requests", "untrusted data", "Never crawl", "background searches"):
            self.assertIn(rule, skill)
