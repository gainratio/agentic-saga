"""Keep the README short, plain, and true.

String and regex checks only: this guards structure, facts, and wording, not style. The terminal
output it shows is compared with a real run in tests/integration/examples/test_documented_output.py.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
GUIDE = (ROOT / "docs/integration.md").read_text(encoding="utf-8")
ARCHITECTURE = (ROOT / "docs/ARCHITECTURE.md").read_text(encoding="utf-8")
QUICKSTART_EXAMPLE = (ROOT / "examples/quickstart/trip.py").read_text(encoding="utf-8")
DEMO_IMAGE = "docs/assets/live-demo.gif"
MAX_TAGLINE = 120
MAX_BADGES = 3
MAX_PROSE_WORDS = 600
# More links than this and a reader can't tell which one to open first.
MAX_LEARN_MORE_LINKS = 6
SECTIONS = (
    "## Try it",
    "## Use it in your own code",
    "## When to use it",
    "## What it does not do",
    "## Learn more",
)
# Everything a reader may look for that is not under docs/.
OTHER_DOCS = (
    "docs/architecture/index.html",
    "docs/architecture/runtime.architecture.json",
    "examples/quickstart/trip.py",
    "examples/order_concern/README.md",
    "examples/ecommerce/README.md",
    "CHANGELOG.md",
    "CITATION.cff",
    "CODE_OF_CONDUCT.md",
    "CONTRIBUTING.md",
    "LICENSE",
    "PROVENANCE.md",
    "SECURITY.md",
    "THIRD_PARTY_NOTICES.md",
)
# Jargon and hype a newcomer would trip over. Checked outside code.
BANNED = (
    "seam",
    "receipt",
    "fail-closed",
    "fail closed",
    "gate",
    "verifiable",
    "governed",
    "deterministic",
    "first-class",
    "production-ready",
    "robust",
    "blazing",
    "enterprise-grade",
    "seamless",
    "at a glance",
    "try it in 60 seconds",
)


def _intro() -> str:
    return README.split("\n## ", 1)[0]


def _section(heading: str, document: str = README) -> str:
    return document.split(f"\n{heading}\n", 1)[1].split("\n## ", 1)[0]


def _link_targets(markdown: str) -> list[str]:
    return re.findall(r"\]\(([^)\s]+)\)", markdown)


def _python_blocks(markdown: str) -> list[str]:
    return re.findall(r"^```python\n(.*?)^```$", markdown, flags=re.DOTALL | re.MULTILINE)


def _prose() -> str:
    return re.sub(r"^```.*?^```$", "", README, flags=re.DOTALL | re.MULTILINE)


def test_title_and_first_line_match_the_package_description() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    title, tagline = [line for line in README.splitlines() if line.strip()][:2]
    assert title == "# Agentic Saga"
    assert len(tagline) <= MAX_TAGLINE
    assert tagline == project["description"]


def test_readme_is_short_enough_to_read_in_one_go() -> None:
    words = len(_prose().split())
    assert words <= MAX_PROSE_WORDS, f"{words} words of prose: move detail into docs/"


def test_readme_has_only_the_standard_sections_in_order() -> None:
    assert tuple(re.findall(r"^## .+$", README, flags=re.MULTILINE)) == SECTIONS


def test_intro_shows_the_demo_and_has_few_badges() -> None:
    assert f"]({DEMO_IMAGE})" in _intro()
    assert (ROOT / DEMO_IMAGE).is_file()
    assert _intro().count("[![") <= MAX_BADGES


def test_reader_can_start_the_demo_and_find_the_guide() -> None:
    try_it = _section("## Try it")
    assert "git clone https://github.com/gainratio/agentic-saga.git" in try_it
    assert "uv run poe demo" in try_it
    assert "docs/integration.md" in _link_targets(_section("## Use it in your own code"))


def test_code_in_the_readme_and_the_guide_is_cut_from_the_tested_example() -> None:
    guide_blocks = _python_blocks(_section("## 2. The smallest complete program", GUIDE))
    blocks = [*_python_blocks(README), *guide_blocks]
    assert len(_python_blocks(README)) == 1
    assert len(guide_blocks) == 3
    assert not [block for block in blocks if block not in QUICKSTART_EXAMPLE]


@pytest.mark.parametrize("word", BANNED)
def test_prose_avoids_jargon_and_hype(word: str) -> None:
    prose = re.sub(r"\]\([^)]*\)", "]", re.sub(r"`[^`]*`", "", _prose())).lower()
    assert re.search(rf"\b{re.escape(word)}\b", prose) is None


def test_learn_more_is_a_short_list_that_ends_with_all_the_docs() -> None:
    bullets = [line for line in _section("## Learn more").splitlines() if line.startswith("- ")]
    assert len(_link_targets("\n".join(bullets))) <= MAX_LEARN_MORE_LINKS
    assert _link_targets(bullets[-1]) == ["docs/ARCHITECTURE.md#all-the-docs"]


def test_all_the_docs_lists_every_doc() -> None:
    listed = {
        (ROOT / "docs" / target).resolve()
        for target in _link_targets(_section("## All the docs", ARCHITECTURE))
    }
    pages = {path.relative_to(ROOT).as_posix() for path in (ROOT / "docs").rglob("*.md")}
    wanted = pages - {"docs/ARCHITECTURE.md"} | set(OTHER_DOCS)
    missing = sorted(doc for doc in wanted if (ROOT / doc).resolve() not in listed)
    assert not missing, f"All the docs is missing: {missing}"


def test_every_relative_link_resolves() -> None:
    relative = [
        target.split("#", 1)[0]
        for target in _link_targets(README)
        if not target.startswith(("http://", "https://", "mailto:", "#"))
    ]
    assert not [link for link in relative if not (ROOT / link).exists()]


def test_readme_ends_with_the_mit_license() -> None:
    assert README.rstrip().endswith("MIT licensed. See [LICENSE](LICENSE).")
