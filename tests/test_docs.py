"""Documentation exists, links resolve, and the README carries the required warning."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCS = [
    "README.md",
    "CHANGELOG.md",
    "docs/INSTALLATION.md",
    "docs/QUICKSTART.md",
    "docs/CONFIGURATION.md",
    "docs/API_REFERENCE.md",
    "docs/BOT_DEVELOPMENT.md",
    "docs/PLUGIN_DEVELOPMENT.md",
    "docs/SCHEDULER.md",
    "docs/ALGORITHMS.md",
    "docs/TROUBLESHOOTING.md",
    "docs/DEVELOPMENT_STATUS.md",
]
LINK = re.compile(r"\]\(([^)#\s]+)(?:#[^)]*)?\)")


@pytest.mark.parametrize("name", DOCS)
def test_doc_exists_and_local_links_resolve(name):
    path = ROOT / name
    text = path.read_text(encoding="utf-8")
    assert len(text) > 500
    for target in LINK.findall(text):
        if target.startswith(("http://", "https://", "mailto:")):
            continue
        assert (path.parent / target).exists(), f"{name}: broken link {target}"


def test_readme_warns_about_unofficial_api():
    text = (ROOT / "README.md").read_text(encoding="utf-8").lower()
    assert "unofficial, potentially unstable interfaces" in text
    assert "account restrictions" in text


def test_configuration_doc_example_is_valid(tmp_path):
    import yaml

    from instax.config import config_from_dict

    text = (ROOT / "docs/CONFIGURATION.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```yaml\n(.*?)```", text, re.S)
    validated = 0
    for block in blocks:
        data = yaml.safe_load(block)
        if isinstance(data, dict) and "bot" in data:  # the minimal example and the full reference
            config_from_dict(data)
            validated += 1
    assert validated >= 2
