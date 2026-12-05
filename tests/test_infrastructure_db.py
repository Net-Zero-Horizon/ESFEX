"""The shipped infrastructure database: its licence, its schema, its vocabulary,
and that its build reproduces it from the stage files and the checks."""

from __future__ import annotations

import csv
import importlib.util
import json
from collections import defaultdict
from pathlib import Path

import pytest

try:
    import tomllib
except ImportError:  # Python 3.10
    tomllib = pytest.importorskip("tomli")

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "src/esfex/assets/infrastructure"
SCRIPTS = ROOT / "scripts/infrastructure_db"
NUMERIC = {"rated_power", "dc_voltage", "ac_voltage", "frequency", "length"}
TERMS = {"technology", "poles", "topology", "status"}


def _package() -> dict:
    return json.loads((DB / "datapackage.json").read_text(encoding="utf-8"))


def _read(path: Path) -> tuple[list[str], list[dict]]:
    with open(path, encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        return list(reader.fieldnames or []), list(reader)


def _rows(resource: str) -> list[dict]:
    res = next(r for r in _package()["resources"] if r["name"] == resource)
    return _read(DB / res["path"])[1]


def test_the_database_is_under_the_odbl_with_osm_attribution():
    pkg = _package()
    assert [lic["name"] for lic in pkg["licenses"]] == ["ODbL-1.0"]
    assert any(c["title"] == "OpenStreetMap contributors" for c in pkg["contributors"])
    reuse = tomllib.loads((ROOT / "REUSE.toml").read_text())["annotations"]
    odbl = {p for ann in reuse if ann["SPDX-License-Identifier"] == "ODbL-1.0"
            for p in (ann["path"] if isinstance(ann["path"], list) else [ann["path"]])}
    shipped = {str(p.relative_to(ROOT)) for p in DB.rglob("*") if p.is_file()}
    assert shipped and shipped <= odbl


def test_every_table_matches_its_schema_and_keys():
    pkg = _package()
    tables = {r["name"]: _read(DB / r["path"]) for r in pkg["resources"]}
    assert {p.relative_to(DB).as_posix() for p in DB.rglob("*.csv")} == {
        r["path"] for r in pkg["resources"]}
    for res in pkg["resources"]:
        header, rows = tables[res["name"]]
        schema = res["schema"]
        assert header == [f["name"] for f in schema["fields"]], res["name"]
        pk = schema["primaryKey"] if isinstance(schema["primaryKey"], list) else [schema["primaryKey"]]
        keys = [tuple(r[k] for k in pk) for r in rows]
        assert len(keys) == len(set(keys)), f"{res['name']}: duplicate {pk}"
        for fk in schema.get("foreignKeys", []):
            target = {r[fk["reference"]["fields"]] for r in tables[fk["reference"]["resource"]][1]}
            missing = {r[fk["fields"]] for r in rows if r[fk["fields"]]} - target
            assert not missing, f"{res['name']}.{fk['fields']}: {sorted(missing)[:5]}"


def test_every_fact_uses_the_vocabulary():
    params = {p["parameter"]: p for p in _rows("parameters")}
    values = defaultdict(set)
    for v in _rows("values"):
        values[v["field"]].add(v["value"])
    assets = {a["asset_id"]: a for a in _rows("assets")}
    for a in assets.values():
        assert a["asset_type"] in values["asset_type"], a["asset_id"]
        if a["parent_id"]:
            assert assets[a["parent_id"]]["asset_type"] == "hvdc_link", a["asset_id"]
    for s in _rows("sources"):
        assert s["source_kind"] in values["source_kind"], s["source_id"]
        assert s["url"].startswith(("http://", "https://")), s["source_id"]
    facts = _rows("facts")
    assert facts
    for f in facts:
        p = f["parameter"]
        assert p in params, f["fact_id"]
        assert f["unit"] == params[p]["unit"], f["fact_id"]
        assert f["verification"] in values["verification"], f["fact_id"]
        assert f["quote"] and f["checked_on"], f["fact_id"]
        if p in NUMERIC:
            assert float(f["value"]) > 0, f["fact_id"]
        if p in TERMS:
            assert f["value"] in values[p], f["fact_id"]
        assert (f["length_kind"] in values["length_kind"]) == (p == "length"), f["fact_id"]


def test_the_build_reproduces_the_shipped_files(tmp_path):
    if not (SCRIPTS / "build.py").is_file():
        pytest.skip("the build script is in the source tree only")
    spec = importlib.util.spec_from_file_location("infrastructure_build", SCRIPTS / "build.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    build.build(str(SCRIPTS / "stage"), str(SCRIPTS / "checks"), str(tmp_path))
    shipped = sorted(p.relative_to(DB).as_posix() for p in DB.rglob("*") if p.is_file())
    assert shipped == sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file())
    for rel in shipped:
        assert (DB / rel).read_bytes() == (tmp_path / rel).read_bytes(), rel
