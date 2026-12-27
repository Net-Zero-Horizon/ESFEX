"""Install metadata stays consistent across pip and conda, and shipped
third-party code and data carry their own licences and attributions."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

try:
    import tomllib
except ImportError:  # Python 3.10
    tomllib = pytest.importorskip("tomli")

ROOT = Path(__file__).resolve().parent.parent
_RESOURCES = "src/esfex/visualization/resources"
_MODELS = "src/esfex/assets/models"


def test_environment_yml_python_matches_requires_python():
    """conda users get the same Python range as pip users."""
    requires = re.search(r'^requires-python\s*=\s*"([^"]+)"',
                         (ROOT / "pyproject.toml").read_text(), re.M).group(1)
    env = yaml.safe_load((ROOT / "environment.yml").read_text())
    python = next(d for d in env["dependencies"]
                  if isinstance(d, str) and re.match(r"python\b", d))
    assert re.sub(r"\s", "", python.removeprefix("python")) == re.sub(r"\s", "", requires)


def test_ci_tests_every_python_version_the_package_declares():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    declared = [c.rsplit(" ", 1)[1] for c in data["classifiers"]
                if re.search(r"Python :: 3\.\d+$", c)]
    low, high = re.fullmatch(r">=3\.(\d+),<3\.(\d+)", data["requires-python"]).groups()
    assert declared == [f"3.{minor}" for minor in range(int(low), int(high))]
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    assert ci["jobs"]["test"]["strategy"]["matrix"]["python-version"] == declared


def test_one_version_number():
    """The Python package, the Julia package (whose `ESFEX.version()` reads
    it) and the citation data carry one version. The Julia module said 0.1.0
    until 0.4.5."""
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    julia = tomllib.loads((ROOT / "src/esfex/julia/Project.toml").read_text())
    assert julia["version"] == version
    assert str(yaml.safe_load((ROOT / "CITATION.cff").read_text())["version"]) == version
    for page in ("README.md", "docs/index.md"):
        text = (ROOT / page).read_text(encoding="utf-8")
        assert re.findall(r"^\s*version\s*=\s*\{([^}]+)\}", text, re.M) == [version], page
    assert f"| Current version | {version} " in (ROOT / "docs/index.md").read_text(encoding="utf-8")


def test_one_changelog():
    """The changelog is the page the documentation site and the Studio's
    viewer show; the file at the root points to it. As two copies they had
    come to differ in 98 entries."""
    root = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "](docs/reference/changelog.md)" in root
    assert not re.search(r"^##", root, re.M)
    page = (ROOT / "docs/reference/changelog.md").read_text(encoding="utf-8")
    releases = re.findall(r"^## \[([^\]]+)\]", page, re.M)
    assert releases[0] == "Unreleased" and len(set(releases)) == len(releases)
    # The released version has its section
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert version in releases
    # One entry, one title, in what is not released yet and in the release
    sections = dict(zip(releases, re.split(r"^## \[[^\]]+\].*$", page, flags=re.M)[1:]))
    for name in ("Unreleased", version):
        titles = [" ".join(title.split()) for title in
                  re.findall(r"^- \*\*(.+?)\*\*", sections[name], re.M | re.S)]
        assert len(titles) == len(re.findall(r"^- ", sections[name], re.M)), name
        assert len(set(titles)) == len(titles), name
    assert len(re.findall(r"^- \*\*", sections[version], re.M)) > 100


def test_juliacall_takes_a_julia_esfex_is_tested_with():
    """juliapkg reads the range from the package's folder. Without one it
    installed the newest Julia, whatever ESFEX ran on."""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert "juliapkg.json" in data["tool"]["setuptools"]["package-data"]["esfex"]
    julia = json.loads((ROOT / "src/esfex/juliapkg.json").read_text())["julia"]
    minors = re.findall(r"~(\d+\.\d+)", julia)
    assert julia == ", ".join(f"~{m}" for m in minors)
    project = tomllib.loads((ROOT / "src/esfex/julia/Project.toml").read_text())
    assert project["compat"]["julia"] == minors[0]
    # ... and the CI runs the Julia suite on each of them
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    assert ci["jobs"]["julia"]["strategy"]["matrix"]["julia-version"] == minors
    deps = pytest.importorskip("juliapkg.deps")
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(ROOT / "src"))
        assert any(Path(f).samefile(ROOT / "src/esfex/juliapkg.json")
                   for f in deps.deps_files())


# ── Licences and attribution of shipped third-party code and data ───────────

def _reuse_annotations() -> list[dict]:
    return tomllib.loads((ROOT / "REUSE.toml").read_text())["annotations"]


def _paths(ann: dict) -> list[str]:
    return ann["path"] if isinstance(ann["path"], list) else [ann["path"]]


def _licence_of(relpath: str) -> str:
    """SPDX expression REUSE.toml gives a file (the last matching table wins;
    the tables name files literally, apart from the catch-all ``**``)."""
    expr = None
    for ann in _reuse_annotations():
        if "**" in _paths(ann) or relpath in _paths(ann):
            expr = ann["SPDX-License-Identifier"]
    return expr


def _spdx_ids(expr: str) -> set[str]:
    return {t for t in re.split(r"[\s()]+", expr) if t and t not in ("AND", "OR", "WITH")}


def test_reuse_licences_have_texts_and_all_texts_are_used():
    used = set()
    for ann in _reuse_annotations():
        used |= _spdx_ids(ann["SPDX-License-Identifier"])
    assert used == {p.stem for p in (ROOT / "LICENSES").glob("*.txt")}


def test_reuse_annotated_paths_exist():
    for ann in _reuse_annotations():
        for p in _paths(ann):
            if p != "**":
                assert (ROOT / p).is_file(), p


@pytest.mark.parametrize("name, expected", [
    ("demand_density_v2.grids.npz",
     {"CC0-1.0", "CC-BY-4.0", "LicenseRef-NaturalEarth-PublicDomain", "LicenseRef-UNdata",
      "LicenseRef-StatCan-Open-Licence", "LicenseRef-US-Government-Public-Domain"}),
    ("demand_density_v2.countries.csv",
     {"LicenseRef-UNdata", "LicenseRef-StatCan-Open-Licence",
      "LicenseRef-US-Government-Public-Domain"}),
])
def test_demand_model_data_carry_their_sources_licences(name, expected):
    assert expected <= _spdx_ids(_licence_of(f"{_MODELS}/{name}"))


def test_bundled_third_party_files_are_not_declared_apache():
    """Every Studio resource that carries a third-party notice, or is one of the
    known libraries or their images, has its own licence in REUSE.toml."""
    known = {"d3.v7.min.js", "elk.bundled.js", "leaflet.js", "leaflet.css",
             "leaflet.draw.js", "leaflet.draw.css", "plotly.min.js", "xterm.js",
             "xterm.css", "xterm-addon-fit.js", "world_countries.geojson"}
    notice = re.compile(r"copyright|@license|SPDX-License-Identifier|\(c\) \d{4}", re.I)
    for f in sorted(p for p in (ROOT / _RESOURCES).rglob("*") if p.is_file()):
        rel = f.relative_to(ROOT).as_posix()
        head = f.read_bytes()[:4000].decode("utf-8", "ignore")
        if f.name in known or f.parent.name == "images" or notice.search(head):
            assert "Apache-2.0" not in _spdx_ids(_licence_of(rel)), rel


def test_data_sources_ship_with_the_package():
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text())
    license_files = set(meta["project"]["license-files"])
    assert {"LICENSE", "LICENSES/*.txt", "DATA_SOURCES.md"} <= license_files
    # The package licence is an SPDX expression naming every shipped licence.
    assert set(_spdx_ids(meta["project"]["license"])) == {
        f.stem for f in (ROOT / "LICENSES").glob("*.txt")}
    manifest = (ROOT / "MANIFEST.in").read_text()
    assert "DATA_SOURCES.md" in manifest and "graft LICENSES" in manifest
    recipe = (ROOT / "recipe" / "meta.yaml").read_text()
    assert "- DATA_SOURCES.md" in recipe and "- LICENSES/" in recipe


def test_data_sources_page_is_linked_and_in_sync():
    assert "reference/data-sources.md" in (ROOT / "mkdocs.yml").read_text()
    assert "DATA_SOURCES.md" in (ROOT / "README.md").read_text()
    assert "../reference/data-sources.md" in (
        ROOT / "docs" / "contributing" / "demand-density-model.md").read_text()
    doi = re.compile(r"doi\.org/(10\.[^\s)]+)")
    root_md = (ROOT / "DATA_SOURCES.md").read_text()
    page = (ROOT / "docs" / "reference" / "data-sources.md").read_text()
    assert set(doi.findall(root_md)) == set(doi.findall(page))
    assert set(doi.findall(root_md)) >= {
        "10.1038/s41597-022-01393-4",   # NEX-GDDP-CMIP6, Thrasher et al. 2022
        "10.5258/SOTON/WP00647",        # WorldPop
        "10.25318/2510002901-eng",      # Statistics Canada table 25-10-0029-01
    }
    assert root_md.count("TODO(licence):") == page.count("TODO(licence):")
