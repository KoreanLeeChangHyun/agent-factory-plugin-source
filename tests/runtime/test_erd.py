"""ERD semantics, inert output and real CLI delivery without an external renderer."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

from system import erd

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT.parent / "docs/artifact/diagram/user-order__v1.erd.json"


@pytest.fixture
def model():
    return {"schema_version": 1, "diagram_type": "erd", "meta": {"title": "사용자·주문"},
            "entities": [{"id": "user", "attributes": [{"name": "id", "type": "uuid", "keys": ["PK"], "nullable": False}]},
                         {"id": "order", "attributes": [{"name": "user_id", "type": "uuid", "keys": ["FK"]}]}],
            "relationships": [{"from": "user", "to": "order", "from_cardinality": "1", "to_cardinality": "0..*",
                               "from_attribute": "id", "to_attribute": "user_id", "label": "주문"}]}


def test_tables_fields_keys_and_relationships_are_preserved(model):
    before = copy.deepcopy(model)
    result = erd.preview(model)
    svg = ET.fromstring(result["svg"])
    assert len(svg.findall(".//*[@data-entity-index]")) == 2
    assert len(svg.findall(".//*[@data-relationship-index]")) == 1
    text = " ".join(svg.itertext())
    for value in ("user", "order", "user_id", "uuid", "PK", "FK", "NOT NULL", "user.id 1 — 0..* order.user_id", "주문"):
        assert value in text
    assert result["type"] == "erd" and model == before
    assert erd.preview(model) == result, "same source has deterministic geometry"


@pytest.mark.parametrize("left", erd.CARDINALITIES)
@pytest.mark.parametrize("right", erd.CARDINALITIES)
def test_all_cardinality_pairs_and_self_relationships(model, left, right):
    relation = model["relationships"][0]
    relation.update(from_cardinality=left, to_cardinality=right)
    second = {"from": "user", "to": "user", "from_cardinality": right, "to_cardinality": left, "identifying": False}
    model["relationships"].append(second)
    svg = ET.fromstring(erd.preview(model)["svg"])
    assert len(svg.findall(".//*[@data-relationship-index]")) == 2
    assert len(svg.findall(".//*[@class='erd-marker']")) == 4
    assert svg.find(".//*[@stroke-dasharray]") is not None
    assert f"user.id {left} — {right} order.user_id" in " ".join(svg.itertext())


@pytest.mark.parametrize("change", [
    lambda m: m.update(schema_version=True), lambda m: m.update(schema_version=2),
    lambda m: m.update(entities=[]), lambda m: m.update(entities="not an array"),
    lambda m: m.update(extra=True), lambda m: m["meta"].update(title=" "),
    lambda m: m["entities"].append(copy.deepcopy(m["entities"][0])),
    lambda m: m["entities"][0]["attributes"].append(copy.deepcopy(m["entities"][0]["attributes"][0])),
    lambda m: m["entities"][0]["attributes"][0].update(keys=["PK", "PK"]),
    lambda m: m["entities"][0]["attributes"][0].update(keys=[{}]),
    lambda m: m["entities"][0]["attributes"][0].update(nullable=True),
    lambda m: m["entities"][0]["attributes"][0].update(nullable="yes"),
    lambda m: m["relationships"][0].update(to="missing"),
    lambda m: m["relationships"][0].update(from_attribute="missing"),
    lambda m: m["relationships"][0].update(to_cardinality="many"),
    lambda m: m["relationships"][0].update(identifying="yes"),
    lambda m: m.update(layout={"columns": 0}), lambda m: m.update(layout={"columns": True}),
])
def test_invalid_schema_or_graph_is_rejected_without_mutation(model, change):
    change(model)
    before = copy.deepcopy(model)
    with pytest.raises(ValueError):
        erd.preview(model)
    assert model == before


def test_injection_unicode_long_fields_and_disconnected_entities(model):
    payload = '</text><script>alert("x")</script><image href="https://example.test/x"/>'
    model["meta"]["title"] = payload
    model["entities"][0]["label"] = payload
    model["entities"][0]["attributes"][0]["name"] = "아주긴속성" * 30
    model["relationships"][0]["from_attribute"] = model["entities"][0]["attributes"][0]["name"]
    model["entities"].extend({"id": f"isolated-{i}", "attributes": []} for i in range(10))
    result = erd.preview(model)
    svg = ET.fromstring(result["svg"])
    assert len(svg.findall(".//*[@data-entity-index]")) == 12
    assert not svg.findall(".//{http://www.w3.org/2000/svg}script")
    assert not svg.findall(".//{http://www.w3.org/2000/svg}image")
    assert payload in "".join(svg.itertext())
    assert all(float(number) > 0 for number in svg.get("viewBox").split()[2:])
    assert '<script>' not in erd.html(model).decode()


def test_real_cli_preview_validate_render_and_no_clobber(model, tmp_path):
    folder = tmp_path / "docs/artifact/diagram"
    folder.mkdir(parents=True)
    output = tmp_path / "docs/artifact/interactive/erd.html"
    output.parent.mkdir()
    source = folder / "example.erd.json"
    raw = json.dumps(model, ensure_ascii=False)
    source.write_text(raw)
    script = str(ROOT / "scripts/archify.py")
    def call(*args, input=None):
        result = subprocess.run([sys.executable, script, *args], input=input, capture_output=True, text=True)
        return result.returncode, json.loads(result.stdout)
    status, preview = call("preview", "--viewer", input=raw)
    assert status == 0 and preview["type"] == "erd"
    status, report = call("validate", "--project-root", str(tmp_path), str(source))
    assert status == 0 and report["renderer"] == "agent-factory-erd"
    status, report = call("render", "--project-root", str(tmp_path), str(source), "--output", str(output))
    assert status == 0 and report["delivery"]["ok"] and report["opened"] is False
    html = output.read_bytes()
    assert b'<svg' in html and b'<script' not in html and b'Content-Security-Policy' in html
    assert source.read_text() == raw
    status, report = call("render", "--project-root", str(tmp_path), str(source), "--output", str(output))
    assert status == 1 and "already exists" in report["error"]
    assert output.read_bytes() == html


def test_shipped_schema_and_example():
    schema = json.loads((ROOT / "runtime/system/erd.schema.json").read_text())
    assert schema["properties"]["diagram_type"]["const"] == "erd"
    if SAMPLE.is_file():
        assert erd.validate(json.loads(SAMPLE.read_text()))["entities"] == 3
