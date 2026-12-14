"""Offline tests for the IDC reference-data pipeline scripts.

These exercise the pure, network-free logic: request validation, build-workflow
generation (+ gxformat2 validation), bundle-URL resolution from an invocation,
and the CVMFS import command assembly / record idempotency. No Galaxy or
toolshed access is required.
"""
import gzip
import hashlib
import io
import json
import sys
import urllib.parse
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import check_data_exists as cde  # noqa: E402
import generate_build as gb  # noqa: E402
import generate_schema as gs  # noqa: E402
import get_bundle_urls as gburls  # noqa: E402
import import_bundles as imp  # noqa: E402
import request_models as rm  # noqa: E402
import tool_schemas as tsch  # noqa: E402

# Tool Shed parameter_request_schema responses, saved verbatim for every GUID the
# seed requests use (tests/fixtures/tool_schemas/<owner>~<repo>~<tool>~<version>.json).
FIXTURE_SCHEMAS = REPO_ROOT / "tests/fixtures/tool_schemas"


def fixture_schema(guid: str) -> dict:
    """A SchemaResolver over the saved Tool Shed responses - no network."""
    trs_id, version = tsch.trs_id_and_version(guid)
    path = FIXTURE_SCHEMAS / f"{trs_id}~{version}.json"
    if not path.is_file():
        raise tsch.SchemaUnavailable(f"no fixture for {guid}")
    return tsch.contributor_schema(json.loads(path.read_text()))


# The tool's ``outputs`` from the Tool Shed's parsed tool, saved for the same
# GUIDs (tests/fixtures/tool_outputs/<owner>~<repo>~<tool>~<version>.json).
FIXTURE_OUTPUTS = REPO_ROOT / "tests/fixtures/tool_outputs"


def fixture_bundle_output(guid: str) -> str:
    """The bundle output name from the saved tool outputs - no network."""
    trs_id, version = tsch.trs_id_and_version(guid)
    path = FIXTURE_OUTPUTS / f"{trs_id}~{version}.json"
    if not path.is_file():
        raise tsch.SchemaUnavailable(f"no outputs fixture for {guid}")
    return tsch.bundle_output_name(json.loads(path.read_text()), guid)


@pytest.fixture(autouse=True)
def offline_bundle_outputs(monkeypatch):
    """Builds read bundle output names from the fixtures, never the Tool Shed."""
    monkeypatch.setattr(gb, "bundle_output", fixture_bundle_output)


SEEDS = {
    "metaphlan": REPO_ROOT / "data-managers/metaphlan_database_versioned/mpa_vJan21_CHOCOPhlAnSGB_202103.yaml",
    "motus": REPO_ROOT / "data-managers/motus_db_versioned/3.1.0.yaml",
    "samestr": REPO_ROOT / "data-managers/samestr_db/marker_db_mpa_vJan21.yaml",
    "hg38canon": REPO_ROOT / "data-managers/all_fasta/hg38canon.yaml",
    "rnastar": REPO_ROOT / "data-managers/rnastar_index2x_versioned/hg38canon.yaml",
}


# --------------------------------------------------------------------------- #
# request_models
# --------------------------------------------------------------------------- #
def test_seed_requests_lint_clean():
    for path in SEEDS.values():
        assert rm.lint_file(path, fixture_schema) == [], path


def test_every_request_file_lints_clean_against_its_tool_schema():
    # Also covers request files added after the SEEDS dict was written.
    for path in rm.iter_request_files():
        assert rm.lint_file(path, fixture_schema) == [], path


def test_tool_id_must_be_version_pinned():
    with pytest.raises(Exception):
        rm.Request(tool_id="toolshed.g2.bx.psu.edu/repos/iuc/repo/tool", data_tables=["t"])
    with pytest.raises(Exception):
        rm.Request(tool_id="testtoolshed.g2.bx.psu.edu/repos/iuc/repo/tool/1.0", data_tables=["t"])
    # 6-part (version-pinned) is accepted
    rm.Request(tool_id="toolshed.g2.bx.psu.edu/repos/iuc/repo/tool/1.0", data_tables=["t"])


def test_request_rejects_unimplemented_checksum_field():
    with pytest.raises(Exception):
        rm.Request(
            tool_id="toolshed.g2.bx.psu.edu/repos/iuc/repo/tool/1.0",
            data_tables=["t"],
            checksum="sha256:abc",
        )


def test_lint_rejects_dir_table_mismatch(isolated_requests):
    p = isolated_requests / "motus_db_versioned" / "probe.yaml"
    p.parent.mkdir()
    p.write_text("tool_id: toolshed.g2.bx.psu.edu/repos/iuc/a/b/1\ndata_tables: [other]\n")
    errors = rm.lint_file(p)
    assert any("directory name" in e for e in errors)


# --------------------------------------------------------------------------- #
# tool_schemas / generate_schema: params are checked against the data manager
# --------------------------------------------------------------------------- #
MOTUS_GUID = "toolshed.g2.bx.psu.edu/repos/bgruening/data_manager_motus/motus_db_fetcher/3.1.0+galaxy2"
MOTUS_COMPACT_ID = "bgruening~data_manager_motus~motus_db_fetcher~3.1.0+galaxy2"
SAMESTR_GUID = "toolshed.g2.bx.psu.edu/repos/iuc/data_manager_samestr/samestr_db/1.2025.111+galaxy4"


@pytest.fixture
def isolated_requests(tmp_path, monkeypatch):
    """Point the linter at an empty data-managers/ tree so probe files never touch the real one."""
    root = tmp_path / "data-managers"
    root.mkdir()
    monkeypatch.setattr(rm, "DATA_MANAGERS_DIR", root)
    monkeypatch.setattr(rm, "REPO_ROOT", tmp_path)
    return root


def test_guid_maps_to_tool_shed_schema_url():
    assert tsch.schema_url(MOTUS_GUID) == (
        "https://toolshed.g2.bx.psu.edu/api/tools/bgruening~data_manager_motus~motus_db_fetcher"
        "/versions/3.1.0+galaxy2/parameter_request_schema"
    )
    with pytest.raises(ValueError):
        tsch.schema_url("toolshed.g2.bx.psu.edu/repos/iuc/repo/tool")
    # $defs names must not contain JSON Pointer escape characters (~1 reads as /).
    assert "~" not in tsch.def_name(MOTUS_GUID) and "/" not in tsch.def_name(MOTUS_GUID)


@pytest.mark.parametrize("tool_id", [MOTUS_GUID, MOTUS_COMPACT_ID])
def test_schema_cli_saves_raw_fixture_with_guid_filename(tool_id, tmp_path, monkeypatch, capsys):
    filename = "bgruening~data_manager_motus~motus_db_fetcher~3.1.0+galaxy2.json"
    raw = json.loads((FIXTURE_SCHEMAS / filename).read_text())
    monkeypatch.setattr(tsch, "REPO_ROOT", tmp_path)

    def fetch(guid):
        assert guid == MOTUS_GUID
        return raw

    outputs = json.loads((FIXTURE_OUTPUTS / filename).read_text())

    def fetch_tool(guid):
        assert guid == MOTUS_GUID
        return {"id": "motus_db_fetcher", "help": "...", **outputs}

    monkeypatch.setattr(tsch, "fetch_request_schema", fetch)
    monkeypatch.setattr(tsch, "fetch_tool", fetch_tool)
    assert tsch.main(["--save-fixture", tool_id]) == 0
    saved = tmp_path / "tests/fixtures/tool_schemas" / filename
    saved_outputs = tmp_path / "tests/fixtures/tool_outputs" / filename
    assert json.loads(saved.read_text()) == raw
    assert json.loads(saved_outputs.read_text()) == outputs  # only the outputs are kept
    assert capsys.readouterr().out.split() == [str(saved), str(saved_outputs)]
    monkeypatch.setattr(sys.modules[__name__], "FIXTURE_SCHEMAS", saved.parent)
    monkeypatch.setattr(sys.modules[__name__], "FIXTURE_OUTPUTS", saved_outputs.parent)
    assert fixture_schema(MOTUS_GUID) == tsch.contributor_schema(raw)
    assert fixture_bundle_output(MOTUS_GUID) == "out_file"


@pytest.mark.parametrize("tool_id", [MOTUS_GUID, MOTUS_COMPACT_ID])
def test_schema_cli_still_prints_contributor_schema(tool_id, monkeypatch, capsys):
    raw = json.loads((FIXTURE_SCHEMAS / "bgruening~data_manager_motus~motus_db_fetcher~3.1.0+galaxy2.json").read_text())

    def fetch(guid):
        assert guid == MOTUS_GUID
        return raw

    monkeypatch.setattr(tsch, "fetch_request_schema", fetch)
    assert tsch.main([tool_id]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert "test_data_manager" not in printed["properties"]
    assert printed == tsch.contributor_schema(raw)


@pytest.mark.parametrize("tool_id", [
    "toolshed.g2.bx.psu.edu/repos/bgruening/data_manager_motus/motus_db_fetcher",
    "bgruening~data_manager_motus~motus_db_fetcher",
    "bgruening~data_manager_motus~motus_db_fetcher~",
    "bgruening~data_manager_motus~motus_db_fetcher~3.1.0+galaxy2~extra",
])
def test_schema_cli_rejects_invalid_ids_before_fetching(tool_id, monkeypatch, capsys):
    def unexpected_fetch(guid):
        pytest.fail("invalid IDs must not reach the Tool Shed")

    monkeypatch.setattr(tsch, "fetch_request_schema", unexpected_fetch)
    assert tsch.main(["--save-fixture", tool_id]) == 1
    assert "expected a version-pinned" in capsys.readouterr().err


def test_schema_cli_fetch_failure_preserves_fixture(tmp_path, monkeypatch, capsys):
    saved = tmp_path / "tests/fixtures/tool_schemas/bgruening~data_manager_motus~motus_db_fetcher~3.1.0+galaxy2.json"
    saved.parent.mkdir(parents=True)
    saved.write_text('{"existing": true}\n')
    monkeypatch.setattr(tsch, "REPO_ROOT", tmp_path)

    def unavailable(guid):
        raise tsch.SchemaUnavailable("Tool Shed unavailable")

    monkeypatch.setattr(tsch, "fetch_request_schema", unavailable)
    assert tsch.main(["--save-fixture", MOTUS_GUID]) == 1
    assert saved.read_text() == '{"existing": true}\n'
    assert "Tool Shed unavailable" in capsys.readouterr().err


def test_contributor_schema_drops_unsettable_params_at_every_level():
    raw = json.loads((FIXTURE_SCHEMAS / "bgruening~data_manager_motus~motus_db_fetcher~3.1.0+galaxy2.json").read_text())
    assert raw["properties"]["test_data_manager"]["gx_type"] == "gx_hidden"
    assert raw["required"] == ["test_data_manager"]  # unsatisfiable from a request file
    schema = tsch.contributor_schema(raw)
    assert set(schema["properties"]) == {"version", "db_value"}
    assert "required" not in schema
    assert schema["additionalProperties"] is False
    # Nested (a hidden param inside a conditional branch) and $id/$schema are handled too.
    nested = {
        "$schema": "x",
        "$id": "y",
        "properties": {"c": {"$ref": "#/$defs/W"}},
        "$defs": {"W": {"properties": {"h": {"gx_type": "gx_hidden"}, "k": {"type": "string"}}, "required": ["h", "k"]}},
    }
    out = tsch.contributor_schema(nested)
    assert out["$defs"]["W"] == {"properties": {"k": {"type": "string"}}, "required": ["k"]}
    assert "$id" not in out and "$schema" not in out
    # Dataset/collection inputs come from workflow connections, never from params.
    data = {"properties": {"fasta": {"gx_type": "gx_data"}, "reads": {"gx_type": "gx_data_collection"}, "k": {}}}
    assert list(tsch.contributor_schema(data)["properties"]) == ["k"]


def test_embedding_a_conditional_schema_keeps_its_refs_resolvable():
    name = tsch.def_name(SAMESTR_GUID)
    standalone = fixture_schema(SAMESTR_GUID)
    embedded = tsch.embed(standalone, name)
    assert embedded["properties"]["db_source"]["$ref"] == f"#/$defs/{name}/$defs/ConditionalType"
    mapping = embedded["$defs"]["ConditionalType"]["discriminator"]["mapping"]
    assert mapping["motus"] == f"#/$defs/{name}/$defs/When_db_type_motus"
    assert tsch.unembed(embedded, name) == standalone
    # Validation through the parent document reaches the conditional's branches.
    import jsonschema

    parent = {"$defs": {name: embedded}, "properties": {"params": {"$ref": f"#/$defs/{name}"}}}
    v = jsonschema.Draft202012Validator(parent)
    assert list(v.iter_errors({"params": {"db_source": {"db_type": "motus"}}})) == []
    assert list(v.iter_errors({"params": {"db_source": {"db_type": "kraken"}}})) != []
    # Every local pointer in the committed schema resolves.
    committed = json.loads(tsch.COMMITTED_SCHEMA.read_text())
    assert tsch.unresolvable_refs(committed) == []
    resolver = jsonschema.Draft202012Validator(committed)._resolver
    for ref in tsch.local_refs(committed):
        resolver.lookup(ref)
    # And the detector sees what the server sometimes leaves behind.
    assert tsch.unresolvable_refs({"properties": {"a": {"$ref": "#/components/schemas/X"}}}) == ["#/components/schemas/X"]


def test_embed_refuses_refs_it_cannot_relocate():
    for ref in ("#", "#ConditionalType", "ConditionalType", "other.json#/$defs/X"):
        with pytest.raises(ValueError, match="unsupported"):
            tsch.embed({"properties": {"a": {"$ref": ref}}}, "n")


def test_flatten_params_produces_galaxy_paths():
    assert tsch.flatten_params({"a": {"b": 1, "c": {"d": 2}}, "e": 3}) == {"a|b": 1, "a|c|d": 2, "e": 3}
    assert tsch.flatten_params({}) == {}


def test_params_validation_accepts_real_requests_and_rejects_mistakes():
    motus = fixture_schema(MOTUS_GUID)
    assert tsch.validate_params(motus, {"version": "3.1.0", "db_value": "db_from_2026-04-27T094930Z"}) == []
    assert tsch.validate_params(motus, {}) == []
    [err] = tsch.validate_params(motus, {"version": "9.9.9"})
    assert err == "version: '9.9.9' is not one of ['3.1.0', '3.0.1', '3.0.0']"
    [err] = tsch.validate_params(motus, {"verison": "3.1.0"})
    assert err.startswith("Additional properties are not allowed ('verison' was unexpected)")
    assert err.endswith("this tool's parameters here are ['db_value', 'version']")
    [err] = tsch.validate_params(motus, {"db_value": 5})
    assert err.startswith("db_value: 5 is not")

    samestr = fixture_schema(SAMESTR_GUID)
    assert tsch.validate_params(samestr, {"db_source": {"db_type": "motus"}}) == []
    assert tsch.validate_params(samestr, {"db_source": {"db_type": "metaphlan", "database": "x"}}) == []
    [err] = tsch.validate_params(samestr, {"db_source": {"db_type": "kraken"}})
    assert err == "db_source: db_type: 'kraken' is not one of ['metaphlan', 'motus']"
    [err] = tsch.validate_params(samestr, {"db_source": {"db_type": "motus", "database": "x"}})
    assert "'database' was unexpected" in err and "['db_type', 'motus_db']" in err
    # The flat spelling is rejected with a hint, not silently accepted.
    [err] = tsch.validate_params(samestr, {"db_source|db_type": "motus"})
    assert err == "key 'db_source|db_type': write nested parameters as mappings (db_source: {db_type: ...}), not with '|'"


def test_lint_reports_bad_params_and_unavailable_schema(isolated_requests):
    p = isolated_requests / "motus_db_versioned" / "probe.yaml"
    p.parent.mkdir()
    p.write_text(f"tool_id: {MOTUS_GUID}\ndata_tables: [motus_db_versioned]\nparams:\n  verison: '3.1.0'\n")
    errors = rm.lint_file(p, fixture_schema)
    assert len(errors) == 1 and "params: Additional properties are not allowed ('verison'" in errors[0], errors
    # Same file, no schema check requested: only structural lint.
    assert rm.lint_file(p) == []

    def unavailable(guid):
        raise tsch.SchemaUnavailable("the Tool Shed answered HTTP 503")

    [err] = rm.lint_file(p, unavailable)
    assert "cannot check params" in err and "HTTP 503" in err


def test_sha256_pins_must_be_hex_digests():
    rm.Request(tool_id=MOTUS_GUID, data_tables=["t"], sha256={"a.fa": "0" * 64})
    with pytest.raises(Exception):
        rm.Request(tool_id=MOTUS_GUID, data_tables=["t"], sha256={"a.fa": "md5:abc"})


def test_model_rejects_empty_data_tables():
    with pytest.raises(Exception):
        rm.Request(tool_id=MOTUS_GUID, data_tables=[])


def test_schema_source_prefers_committed_defs_and_can_refuse_to_fetch(tmp_path):
    committed = tmp_path / "request.schema.json"
    name = tsch.def_name(MOTUS_GUID)
    committed.write_text(json.dumps({"$defs": {name: tsch.embed(fixture_schema(MOTUS_GUID), name)}}))
    src = tsch.SchemaSource(committed=committed, fetch=False)
    assert src(MOTUS_GUID) == fixture_schema(MOTUS_GUID)  # un-embedded back to standalone form
    with pytest.raises(tsch.SchemaUnavailable, match="generate_schema.py"):
        src(SAMESTR_GUID)


def test_committed_request_schema_is_current():
    """schemas/request.schema.json == model + tool schemas: fixtures for the GUIDs in use, committed for the rest.

    The installed-data-manager GUIDs (schemas/data_managers.yml) have no fixtures,
    so their $defs are taken from the committed file itself; CI's
    ``generate_schema.py --check --refresh`` is what verifies those against the
    Tool Shed. Here the model part and every request file's tool are covered.
    """
    committed = tsch.SchemaSource(fetch=False)

    def resolve(guid):
        try:
            return fixture_schema(guid)
        except tsch.SchemaUnavailable:
            return committed(guid)

    expected = gs.render(gs.build_schema(gs.all_tool_ids(), resolve, required=set(gs.tool_ids_in_use())))
    assert tsch.COMMITTED_SCHEMA.read_text() == expected, "run: python scripts/generate_schema.py"
    assert set(gs.tool_ids_in_use()) <= set(gs.all_tool_ids())


def test_bundle_output_name_is_the_one_data_manager_json_output():
    tool = {"outputs": [{"name": "log", "format": "txt"}, {"name": "output_file", "format": "data_manager_json"}]}
    assert tsch.bundle_output_name(tool, MOTUS_GUID) == "output_file"
    for outputs in ([], [{"name": "a", "format": "data_manager_json"}, {"name": "b", "format": "data_manager_json"}]):
        with pytest.raises(tsch.SchemaUnavailable, match="exactly one"):
            tsch.bundle_output_name({"outputs": outputs}, MOTUS_GUID)


def test_every_request_tool_has_an_outputs_fixture():
    for guid in gs.tool_ids_in_use():
        fixture_bundle_output(guid)


def test_committed_request_schema_validates_the_request_files_as_editors_would():
    import jsonschema

    schema = json.loads(tsch.COMMITTED_SCHEMA.read_text())
    validator = jsonschema.Draft202012Validator(schema)
    for path in rm.iter_request_files():
        doc = rm.yaml.safe_load(path.read_text())  # exactly as written, no transformation
        assert list(validator.iter_errors(doc)) == [], path
    # The if/then splice is live: a wrong param for this tool_id fails at the document level.
    bad = {"tool_id": MOTUS_GUID, "data_tables": ["motus_db_versioned"], "params": {"version": "9.9.9"}}
    assert list(validator.iter_errors(bad)) != []
    chained = {"tool_id": SAMESTR_GUID, "data_tables": ["samestr_db"], "params": {"db_source": {"db_type": "motus"}}}
    assert list(validator.iter_errors(chained)) == []
    unpinned = {"tool_id": "toolshed.g2.bx.psu.edu/repos/iuc/repo/tool", "data_tables": ["t"]}
    assert any(e.validator == "pattern" for e in validator.iter_errors(unpinned))
    assert any(e.validator == "minItems" for e in validator.iter_errors({"tool_id": MOTUS_GUID, "data_tables": []}))


# --------------------------------------------------------------------------- #
# generate_build
# --------------------------------------------------------------------------- #
def test_standalone_build_single_bundle_step():
    request, dm, version = gb.load_request(SEEDS["motus"])
    workflow, job = gb.build(request, dm, version)
    assert list(workflow["steps"]) == ["motus_db_versioned"]
    step = workflow["steps"]["motus_db_versioned"]
    assert step["tool_state"]["__data_manager_mode"] == "bundle"
    assert workflow["outputs"] == {"motus_db_versioned_bundle": {"outputSource": "motus_db_versioned/out_file"}}
    assert job == {"version": "3.1.0", "db_value": "db_from_2026-04-27T094930Z"}
    gb.validate_workflow(workflow)  # gxformat2 strict + native + lint


def test_bundle_output_is_the_tools_own_output_name():
    # Bakta's data manager names its data_manager_json output ``output_file``;
    # a workflow output pointing at ``out_file`` binds to nothing and the
    # invocation then has no bundle to publish.
    path = REPO_ROOT / "data-managers/bakta_database/V6.0_2025-02-24.yaml"
    request, dm, version = gb.load_request(path)
    workflow, _ = gb.build(request, dm, version)
    assert workflow["outputs"] == {"bakta_database_bundle": {"outputSource": "bakta_database/output_file"}}
    gb.validate_workflow(workflow)


def test_build_bakes_multiple_select_param_into_tool_state():
    path = REPO_ROOT / "data-managers/repeatmasker_famdb/dfam_4.0_curated_consensus.yaml"
    request, dm, version = gb.load_request(path)
    workflow, job = gb.build(request, dm, version, tool_schemas=fixture_schema)
    # planemo stages a job-file list as a dataset collection, which Galaxy
    # rejects for a parameter input, so the multiple select goes in tool_state
    step = workflow["steps"]["repeatmasker_famdb"]
    assert step["tool_state"]["components"] == ["curated_consensus"]
    assert "components" not in step["in"]
    assert workflow["inputs"] == {"release": {"type": "string"}}
    assert job == {"release": "4.0"}
    gb.validate_workflow(workflow)


def test_chained_build_wires_upstream_bundle():
    request, dm, version = gb.load_request(SEEDS["samestr"])
    workflow, _ = gb.build(request, dm, version)
    assert list(workflow["steps"]) == ["metaphlan_database_versioned", "samestr_db"]
    samestr = workflow["steps"]["samestr_db"]
    # structural selector baked, database wired from the metaphlan step's bundle
    assert samestr["tool_state"]["db_source"]["db_type"] == "metaphlan"
    assert samestr["in"]["db_source|database"]["source"] == "metaphlan_database_versioned/out_file"
    # both bundles exposed as workflow outputs
    assert set(workflow["outputs"]) == {"metaphlan_database_versioned_bundle", "samestr_db_bundle"}
    gb.validate_workflow(workflow)


def test_chained_build_references_existing_upstream(monkeypatch):
    # When the upstream metaphlan already exists, reference it instead of rebuilding.
    monkeypatch.setattr(cde, "resolve_existing_value", lambda url, table, version, **kw: "mpa_vJan21_CHOCOPhlAnSGB_202103-04042023")
    request, dm, version = gb.load_request(SEEDS["samestr"])
    workflow, job = gb.build(request, dm, version, reference_galaxy="https://test.galaxyproject.org")
    # single step (samestr only) - no metaphlan build step
    assert list(workflow["steps"]) == ["samestr_db"]
    samestr = workflow["steps"]["samestr_db"]
    assert samestr["tool_state"]["db_source"]["db_type"] == "metaphlan"
    # database wired from a workflow input carrying the existing table value
    assert samestr["in"]["db_source|database"]["source"] == "db_source_database"
    assert job["db_source_database"] == "mpa_vJan21_CHOCOPhlAnSGB_202103-04042023"
    assert set(workflow["outputs"]) == {"samestr_db_bundle"}
    gb.validate_workflow(workflow)


def test_genome_index_chain_fetches_the_genome_first():
    request, dm, version = gb.load_request(SEEDS["rnastar"])
    workflow, job = gb.build(request, dm, version, tool_schemas=fixture_schema)
    assert list(workflow["steps"]) == ["all_fasta", "rnastar_index2x_versioned"]

    # Conditional cases and repeats can't be connected: they are the step's state.
    fetch = workflow["steps"]["all_fasta"]
    chromosomes = [f"chr{c}" for c in [*range(1, 23), "X", "Y", "M"]]
    assert fetch["tool_state"] == {
        "dbkey_source": {"dbkey_source_selector": "existing"},
        "reference_source": {"reference_source_selector": "ucsc"},
        "sorting": {"sort_selector": "custom", "sequence_identifiers": [{"identifier": c} for c in chromosomes]},
        "__data_manager_mode": "bundle",
    }
    assert sorted(fetch["in"]) == [
        "dbkey_source|dbkey",
        "reference_source|requested_dbkey",
        "sequence_id",
        "sequence_name",
        "sorting|handle_not_listed_selector",
    ]
    assert job["all_fasta_sequence_id"] == "hg38canon"

    # STAR's request sets no params, so its conditionals take the tool's defaults.
    star = workflow["steps"]["rnastar_index2x_versioned"]
    assert star["tool_state"] == {
        "GTFconditional": {"GTFselect": "withoutGTF"},
        "advanced_options": {"advanced_options_selector": "default"},
        "__data_manager_mode": "bundle",
    }
    assert star["in"]["all_fasta_source"]["source"] == "all_fasta/out_file"
    gb.validate_workflow(workflow)


def test_chained_build_wires_the_upstream_tools_own_bundle_output():
    request, dm, version = gb.load_request(SEEDS["samestr"])
    upstream = gb.load_request(SEEDS["metaphlan"])[0].tool_id
    names = {upstream: "upstream_bundle_json", request.tool_id: "output_file"}
    workflow, _ = gb.build(request, dm, version, tool_schemas=fixture_schema, bundle_outputs=names.__getitem__)
    source = "metaphlan_database_versioned/upstream_bundle_json"
    assert workflow["steps"]["samestr_db"]["in"]["db_source|database"]["source"] == source
    assert workflow["outputs"] == {
        "metaphlan_database_versioned_bundle": {"outputSource": source},
        "samestr_db_bundle": {"outputSource": "samestr_db/output_file"},
    }
    gb.validate_workflow(workflow)


def test_chain_wiring_picks_the_branch_the_upstream_feeds():
    request, dm, version = gb.load_request(SEEDS["samestr"])
    workflow, _ = gb.build(request, dm, version, tool_schemas=fixture_schema)
    samestr = workflow["steps"]["samestr_db"]
    assert samestr["tool_state"]["db_source"] == {"db_type": "metaphlan"}
    assert samestr["in"]["db_source|database"]["source"] == "metaphlan_database_versioned/out_file"


def test_served_upstream_is_referenced_only_if_its_files_match_the_pin(monkeypatch):
    monkeypatch.setattr(cde, "fetch_table", lambda url, table: _ALL_FASTA_TABLE)
    monkeypatch.setenv("GALAXY_API_KEY", "k")
    request, dm, version = gb.load_request(SEEDS["rnastar"])

    monkeypatch.setattr(cde, "entry_digests", _served_hg38canon())
    workflow, job = gb.build(request, dm, version, reference_galaxy="http://g")
    assert list(workflow["steps"]) == ["rnastar_index2x_versioned"]
    assert job == {"all_fasta_source": "hg38canon"}

    monkeypatch.setattr(cde, "entry_digests", _served_hg38canon(seqcol="A" * 32))
    with pytest.raises(cde.ChecksumMismatch, match="hg38canon.fa seqcol is A{32}"):
        gb.build(request, dm, version, reference_galaxy="http://g")


def test_validate_rejects_broken_connection():
    workflow = {
        "class": "GalaxyWorkflow",
        "inputs": {},
        "outputs": {"b": {"outputSource": "s/out_file"}},
        "steps": {
            "s": {
                "tool_id": "toolshed.g2.bx.psu.edu/repos/iuc/r/t/1",
                "tool_version": "1",
                "tool_state": {"__data_manager_mode": "bundle"},
                "in": {"x": {"source": "nonexistent"}},
            }
        },
    }
    with pytest.raises(ValueError):
        gb.validate_workflow(workflow)


# --------------------------------------------------------------------------- #
# get_bundle_urls
# --------------------------------------------------------------------------- #
STANDALONE_INV = {"outputs": {"motus_db_versioned_bundle": {"id": "ds1", "src": "hda"}}}
CHAIN_INV = {
    "outputs": {
        "metaphlan_database_versioned_bundle": {"id": "dsMETA", "src": "hda"},
        "samestr_db_bundle": {"id": "dsSAM", "src": "hda"},
        "some_report": {"id": "dsREP", "src": "hda"},
    }
}


def test_resolve_standalone_bundle():
    assert gburls.bundle_dataset_ids_from_invocation(STANDALONE_INV) == {"motus_db_versioned_bundle": "ds1"}


def test_resolve_chain_returns_both_bundles_excluding_non_bundle():
    result = gburls.bundle_dataset_ids_from_invocation(CHAIN_INV)
    assert result == {"metaphlan_database_versioned_bundle": "dsMETA", "samestr_db_bundle": "dsSAM"}


def test_resolve_empty_suffix_takes_all_hda_outputs():
    assert set(gburls.bundle_dataset_ids_from_invocation(CHAIN_INV, suffix="")) == {
        "metaphlan_database_versioned_bundle",
        "samestr_db_bundle",
        "some_report",
    }


def test_bundle_url_format_and_trailing_slash():
    assert (
        gburls.bundle_url("https://test.galaxyproject.org/", "dsX")
        == "https://test.galaxyproject.org/api/datasets/dsX/display?to_ext=data_manager_json"
    )


# --------------------------------------------------------------------------- #
# import_bundles
# --------------------------------------------------------------------------- #
def test_import_command_assembly():
    cmd = imp.import_command("galaxy-import-data-bundle", "/cvmfs/idc.galaxyproject.org", "http://u/bundle")
    assert cmd == [
        "galaxy-import-data-bundle",
        "--tool-data-path",
        "/cvmfs/idc.galaxyproject.org/data",
        "--data-table-config-path",
        "/cvmfs/idc.galaxyproject.org/config/tool_data_table_conf.xml",
        "http://u/bundle",
    ]


# --------------------------------------------------------------------------- #
# check_data_exists
# --------------------------------------------------------------------------- #
_META_TABLE = {
    "columns": ["value", "name", "dbkey", "path", "db_version"],
    "fields": [["mpa_vJan21_CHOCOPhlAnSGB_202103-04042023", "n", "mpa_vJan21_CHOCOPhlAnSGB_202103", "/p", "SGB"]],
}
_MOTUS_TABLE = {"columns": ["value", "version", "name", "path"], "fields": [["3.1.0", "3.1.0", "n", "/p"]]}
_ALL_FASTA_TABLE = {
    "columns": ["value", "dbkey", "name", "path"],
    "fields": [["hg38canon", "hg38", "Human (Homo sapiens) (b38): hg38 Canonical", "hg38canon.fa"]],
}


def _served_hg38canon(sha256=None, seqcol=None):
    """An entry_digests stand-in: hg38canon.fa with the pinned digests unless told otherwise."""
    request = gb.load_request(SEEDS["hg38canon"])[0]
    digests = {
        "sha256": sha256 or request.sha256["hg38canon.fa"],
        "seqcol": seqcol or request.seqcol["hg38canon.fa"],
    }

    def entry_digests(url, table, value, key, seqcol_files=frozenset()):
        assert seqcol_files == {"hg38canon.fa"}
        return {"hg38canon.fa": digests}

    return entry_digests


TOY_FASTA = ">chr1\nACGTACGTAC\n>chr2\nGGGGCCCC\n"
TOY_FASTA_WRAPPED = ">chr1\nACGT\nACGT\nAC\n\n>chr2\nGGGG\nCCCC\n"


def _toy_seqcol(tmp_path) -> str:
    fasta = tmp_path / "toy-reference.fa"
    fasta.write_text(TOY_FASTA)
    return cde.digest_fasta(str(fasta)).digest


def _serve_files(monkeypatch, files: dict[str, bytes]):
    """Stand in for Galaxy's admin data table file endpoints, serving ``files``."""

    def get(url, api_key):
        name = urllib.parse.unquote(url.rsplit("/", 1)[-1])
        if url.rsplit("/", 2)[-2] == "files":
            return io.BytesIO(files[name])
        return io.BytesIO(json.dumps({"files": dict.fromkeys(files, {})}).encode())

    monkeypatch.setattr(cde, "_get", get)


def test_seqcol_pin_matches_a_served_fasta_wrapped_and_compressed_differently(tmp_path, monkeypatch):
    pinned = _toy_seqcol(tmp_path)
    _serve_files(monkeypatch, {"toy.fa.gz": gzip.compress(TOY_FASTA_WRAPPED.encode())})
    cde.verify_entry("http://g", "all_fasta", "toy", "k", seqcol={"toy.fa.gz": pinned})

    # The bytes differ, so a sha256 pin of the original file does not match.
    with pytest.raises(cde.ChecksumMismatch, match="toy.fa.gz sha256 is"):
        cde.verify_entry(
            "http://g", "all_fasta", "toy", "k", sha256={"toy.fa.gz": hashlib.sha256(TOY_FASTA.encode()).hexdigest()}
        )


def test_seqcol_pin_rejects_other_sequences_under_the_same_name(tmp_path, monkeypatch):
    pinned = _toy_seqcol(tmp_path)
    _serve_files(monkeypatch, {"toy.fa": TOY_FASTA.replace("GGGG", "GGGA").encode()})
    with pytest.raises(cde.ChecksumMismatch, match=f"toy.fa seqcol is .*, expected {pinned}"):
        cde.verify_entry("http://g", "all_fasta", "toy", "k", seqcol={"toy.fa": pinned})


def test_a_served_fasta_gtars_cannot_read_is_unknown_not_a_mismatch(tmp_path, monkeypatch):
    _serve_files(monkeypatch, {"toy.fa.gz": gzip.compress(TOY_FASTA.encode())[:-12]})
    with pytest.raises(cde.CheckUnavailable, match="cannot compute the seqcol digest of toy.fa.gz"):
        cde.verify_entry("http://g", "all_fasta", "toy", "k", seqcol={"toy.fa.gz": _toy_seqcol(tmp_path)})


def test_seqcol_pins_must_be_seqcol_digests():
    rm.Request(tool_id=MOTUS_GUID, data_tables=["t"], seqcol={"a.fa": "nDnCavW_mjqY22G9AfLUaY0diIFApk_O"})
    with pytest.raises(ValueError, match="seqcol"):
        rm.Request(tool_id=MOTUS_GUID, data_tables=["t"], seqcol={"a.fa": "0" * 64})


def test_entry_exists_matches_exact_field_and_value_prefix():
    assert cde.entry_exists(_META_TABLE, {"mpa_vJan21_CHOCOPhlAnSGB_202103"})  # dbkey exact + value prefix
    assert not cde.entry_exists(_META_TABLE, {"mpa_vOct22_CHOCOPhlAnSGB_202212"})
    assert cde.entry_exists(_MOTUS_TABLE, {"3.1.0"})  # value exact
    assert not cde.entry_exists(_MOTUS_TABLE, {"3.0.0"})
    assert not cde.entry_exists({"fields": []}, {"anything"})


def test_entry_exists_matches_an_underscore_suffixed_digest():
    # BUSCO 6.1.0+galaxy2 writes <scope>_odb<X>_<released>_<digest>, so a request
    # can only name the prefix: the digest needs the downloaded data.
    busco = {
        "columns": ["value", "name", "version", "path"],
        "fields": [
            [
                "all_odb12.2_2026-05-13_2026-05-22_3613a65e",
                "All, OrthoDB 12.2 (released 2026-05-13 to 2026-05-22) [3613a65e]",
                "6.1.0+galaxy2",
                "/d/busco/all_odb12.2_2026-05-13_2026-05-22_3613a65e",
            ]
        ],
    }
    assert cde.matching_value(busco, {"all_odb12.2"}) == "all_odb12.2_2026-05-13_2026-05-22_3613a65e"
    # Only the prefix is matched, not an arbitrary infix or a neighbour group.
    # (Any prefix of the value matches, as with the "-" rule: a shorter stem such
    # as "all_odb12.2_2026" would too.)
    assert not cde.entry_exists(busco, {"odb12.2"})
    assert not cde.entry_exists(busco, {"all_odb12"})


def test_entry_exists_matches_the_source_in_a_foreign_key_column():
    # BUSCO's options data manager writes one row per lineage: the ``value``
    # column is the lineage (acari_odb12.2), only ``db_value`` names the
    # busco_database entry the rows were derived from, digest and all.
    options = {
        "columns": ["value", "name", "db_value"],
        "fields": [
            ["acari_odb12.2", "Acari", "all_odb12.2_2026-05-13_2026-05-22_3613a65e"],
            ["diptera_odb12.2", "Diptera", "all_odb12.2_2026-05-13_2026-05-22_3613a65e"],
        ],
    }
    assert cde.matching_value(options, {"all_odb12.2"}) == "acari_odb12.2"
    assert not cde.entry_exists(options, {"all_odb12.1"})  # other release group
    assert not cde.entry_exists(options, {"odi12.2"})  # infix, not a prefix


def test_identity_strings_include_params_and_depends_on():
    req = rm.Request(
        tool_id="toolshed.g2.bx.psu.edu/repos/iuc/data_manager_samestr/samestr_db/1",
        data_tables=["samestr_db"],
        params={},
        depends_on={"metaphlan_database_versioned": "mpa_vJan21_CHOCOPhlAnSGB_202103"},
    )
    ids = cde.identity_strings(req, "marker_db_mpa_vJan21")
    assert "marker_db_mpa_vJan21" in ids and "mpa_vJan21_CHOCOPhlAnSGB_202103" in ids


def test_request_exists_uses_table_lookup(monkeypatch):
    req = gb.load_request(SEEDS["metaphlan"])[0]
    monkeypatch.setattr(cde, "fetch_table", lambda url, table: _META_TABLE)
    assert cde.request_exists(req, "mpa_vJan21_CHOCOPhlAnSGB_202103", "http://g")
    monkeypatch.setattr(cde, "fetch_table", lambda url, table: {"fields": []})
    assert not cde.request_exists(req, "mpa_vJan21_CHOCOPhlAnSGB_202103", "http://g")


def test_unconfigured_table_is_absent_but_unreachable_galaxy_is_unknown(monkeypatch, capsys):
    """A 404 means "this Galaxy has no such table" (a definitive no); anything
    else means we could not ask, which must not pass for "not there"."""
    req = gb.load_request(SEEDS["metaphlan"])[0]

    monkeypatch.setattr(cde, "fetch_table", lambda url, table: None)  # 404
    assert not cde.request_exists(req, "mpa_vJan21_CHOCOPhlAnSGB_202103", "http://g")
    assert "is not configured on" in capsys.readouterr().err

    def _boom(url, table):
        raise cde.CheckUnavailable(f"{url}/api/tool_data/{table}: timed out")

    monkeypatch.setattr(cde, "fetch_table", _boom)
    with pytest.raises(cde.CheckUnavailable, match="timed out"):
        cde.request_exists(req, "mpa_vJan21_CHOCOPhlAnSGB_202103", "http://g")


def _candidates(tmp_path, *paths) -> str:
    f = tmp_path / "candidates.txt"
    f.write_text("".join(f"{p}\n" for p in paths) + "\n")  # trailing blank line too
    return str(f)


def test_print_new_selects_the_requests_still_needing_a_build(tmp_path, monkeypatch, capsys):
    """The build stage's only gate: print requests whose data is absent, drop
    (and report) the ones already present, ignore paths that are not files."""
    monkeypatch.setattr(
        cde, "fetch_table", lambda url, table: _MOTUS_TABLE if table == "motus_db_versioned" else {"fields": []}
    )
    listing = _candidates(tmp_path, SEEDS["motus"], SEEDS["metaphlan"], tmp_path / "gone.yaml")

    assert cde.main(["--from-file", listing, "--print-new", "--reference-galaxy", "http://g"]) == 0
    out, err = capsys.readouterr()
    assert out.splitlines() == [str(SEEDS["metaphlan"])]  # motus exists, gone.yaml dropped
    assert "skip motus_db_versioned/3.1.0" in err


def test_print_new_on_empty_input_builds_nothing(tmp_path, capsys):
    assert cde.main(["--from-file", _candidates(tmp_path), "--print-new"]) == 0
    assert capsys.readouterr().out == ""


def test_missing_request_file_is_an_error_not_absent_data(tmp_path, capsys):
    missing = str(tmp_path / "data-managers/motus_db_versioned/9.9.9.yaml")
    for mode in ([], ["--expect-exists"], ["--print-new"]):
        assert cde.main([missing, *mode]) == 2
        assert "no such request file" in capsys.readouterr().err


def test_print_new_fails_rather_than_rebuilding_when_galaxy_cannot_answer(tmp_path, monkeypatch, capsys):
    """Fail the build step loudly: treating "don't know" as "absent" would
    rebuild data that already exists (hours of Galaxy compute)."""
    def _boom(url, table):
        raise cde.CheckUnavailable(f"{url}/api/tool_data/{table}: [Errno 60] timed out")

    monkeypatch.setattr(cde, "fetch_table", _boom)
    listing = _candidates(tmp_path, SEEDS["motus"])

    assert cde.main(["--from-file", listing, "--print-new", "--reference-galaxy", "http://g"]) == 1
    out, err = capsys.readouterr()
    assert out == ""  # nothing is offered for building
    assert "cannot tell whether this already exists" in err


def test_expect_exists_verifies_the_identity_we_key_on(tmp_path, monkeypatch, capsys):
    """Post-import check: the version identity in the request path must be
    findable in the row the data manager actually wrote."""
    monkeypatch.setattr(cde, "fetch_table", lambda url, table: _MOTUS_TABLE)
    assert cde.main([str(SEEDS["motus"]), "--expect-exists", "--reference-galaxy", "http://g"]) == 0
    assert "ok: motus_db_versioned/3.1.0 is present" in capsys.readouterr().out

    monkeypatch.setattr(cde, "fetch_table", lambda url, table: {"fields": []})
    assert cde.main([str(SEEDS["motus"]), "--expect-exists", "--reference-galaxy", "http://g"]) == 1
    assert "does not match the entry that was written" in capsys.readouterr().err


def test_lint_mode_warns_without_failing(tmp_path, monkeypatch, capsys):
    """The PR lint is informational: it annotates and still exits 0."""
    monkeypatch.setattr(cde, "fetch_table", lambda url, table: _MOTUS_TABLE)
    assert cde.main([str(SEEDS["motus"]), "--warn", "--reference-galaxy", "http://g"]) == 0
    assert "::warning:: motus_db_versioned/3.1.0 already exists" in capsys.readouterr().err
    # ... and fails without --warn
    assert cde.main([str(SEEDS["motus"]), "--reference-galaxy", "http://g"]) == 1


class _FakeGi:
    """Minimal stand-in for a bioblend GalaxyInstance for history resolution."""

    def __init__(self, invocations, invocation_detail, datasets=None, histories=None):
        self._invocations = invocations
        self._invocation_detail = invocation_detail
        self._datasets = datasets or []
        # show_history dicts; each may carry its own "invocations" list of full
        # show_invocation dicts
        self._histories = histories or [{"id": "hist1", "create_time": "2026-01-01T00:00:00"}]
        # dataset id -> state for show_dataset (default "ok")
        self.dataset_states: dict[str, str] = {}
        # dataset ids that show_dataset reports as deleted
        self.deleted_datasets: set[str] = set()

        outer = self

        class _Histories:
            def get_histories(self, name, deleted=False, **kwargs):
                return [
                    {"id": h["id"], "name": name}
                    for h in outer._histories
                    if h.get("deleted", False) == deleted
                ]

            def show_history(self, history_id):
                return next(h for h in outer._histories if h["id"] == history_id)

        class _Invocations:
            def get_invocations(self, history_id):
                history = next(h for h in outer._histories if h["id"] == history_id)
                return history.get("invocations", outer._invocations)

            def show_invocation(self, invocation_id):
                for history in outer._histories:
                    for invocation in history.get("invocations", []):
                        if invocation["id"] == invocation_id:
                            return invocation
                return outer._invocation_detail

        class _Datasets:
            def get_datasets(self, history_id, extension, order):
                return outer._datasets

            def show_dataset(self, dataset_id):
                return {
                    "id": dataset_id,
                    "state": outer.dataset_states.get(dataset_id, "ok"),
                    "deleted": dataset_id in outer.deleted_datasets,
                }

        self.histories = _Histories()
        self.invocations = _Invocations()
        self.datasets = _Datasets()


def test_history_resolution_prefers_latest_invocation():
    gi = _FakeGi(
        invocations=[
            {"id": "old", "create_time": "2026-01-01T00:00:00"},
            {"id": "new", "create_time": "2026-02-01T00:00:00"},
        ],
        invocation_detail=CHAIN_INV,  # named *_bundle outputs
    )
    result = gburls.bundles_from_history(gi, "idc-samestr_db-v1")
    # precise: exactly the two bundle outputs, not a dataset scan
    assert result == {"metaphlan_database_versioned_bundle": "dsMETA", "samestr_db_bundle": "dsSAM"}


def _build(history_id, create_time, state="scheduled", bundle=True):
    """A build history whose single invocation has one bundle output ds-<id>."""
    outputs = {"motus_db_versioned_bundle": {"id": f"ds-{history_id}", "src": "hda"}} if bundle else {}
    invocation = {"id": f"inv-{history_id}", "create_time": create_time, "state": state, "outputs": outputs}
    return {"id": history_id, "create_time": create_time, "invocations": [invocation]}


def _picked(gi):
    invocation = gburls.build_invocation(gi, "idc-motus_db_versioned-3.1.0")
    return invocation and invocation["id"].removeprefix("inv-")


def test_build_prefers_newest_history():
    gi = _FakeGi([], {}, histories=[_build("old", "2026-01-01T00:00:00"), _build("new", "2026-02-01T00:00:00")])
    assert _picked(gi) == "new"


def test_build_skips_newer_failed_builds():
    gi = _FakeGi([], {}, histories=[
        _build("good", "2026-01-01T00:00:00"),
        _build("errored", "2026-02-01T00:00:00"),
        _build("paused", "2026-03-01T00:00:00"),
        _build("deleted", "2026-04-01T00:00:00"),
        _build("cancelled", "2026-05-01T00:00:00", state="cancelled"),
        _build("cancelling", "2026-06-01T00:00:00", state="cancelling"),
        _build("failed", "2026-07-01T00:00:00", state="failed"),
    ])
    gi.dataset_states.update({"ds-errored": "error", "ds-paused": "paused"})
    gi.deleted_datasets.add("ds-deleted")
    assert _picked(gi) == "good"


def test_build_judges_the_latest_invocation_not_older_ones_or_other_datasets():
    # an older failed invocation in the same history (re-invoked after a failure)
    # does not count against the build
    history = _build("rerun", "2026-02-01T00:00:00")
    history["invocations"].insert(0, {
        "id": "inv-first-try", "create_time": "2026-01-15T00:00:00", "state": "failed", "outputs": {},
    })
    gi = _FakeGi([], {}, histories=[_build("older", "2026-01-01T00:00:00"), history])
    assert _picked(gi) == "rerun"


def test_build_takes_a_newer_running_build_over_an_older_good_one():
    gi = _FakeGi([], {}, histories=[_build("good", "2026-01-01T00:00:00"), _build("running", "2026-02-01T00:00:00")])
    gi.dataset_states["ds-running"] = "running"
    assert _picked(gi) == "running"


def test_history_without_invocation_is_not_a_build():
    never_invoked = {"id": "empty", "create_time": "2026-02-01T00:00:00", "invocations": []}
    gi = _FakeGi([], {}, histories=[_build("good", "2026-01-01T00:00:00"), never_invoked])
    assert _picked(gi) == "good"
    with pytest.raises(gburls.BuildUnavailable):
        gburls.build_invocation(_FakeGi([], {}, histories=[never_invoked]), "idc-motus_db_versioned-3.1.0")


def test_build_raises_when_every_build_failed():
    gi = _FakeGi([], {}, histories=[
        _build("a", "2026-01-01T00:00:00"),
        _build("b", "2026-02-01T00:00:00", state="failed"),
    ])
    gi.dataset_states["ds-a"] = "failed_metadata"
    with pytest.raises(gburls.BuildUnavailable):
        gburls.build_invocation(gi, "idc-motus_db_versioned-3.1.0")


def test_bundles_from_history_refuses_a_build_without_bundle_outputs_yet():
    gi = _FakeGi([], {}, histories=[_build("starting", "2026-02-01T00:00:00", state="new", bundle=False)])
    with pytest.raises(gburls.BuildUnavailable, match="no bundle outputs yet"):
        gburls.bundles_from_history(gi, "idc-motus_db_versioned-3.1.0")


def test_import_fails_when_no_build_can_be_imported(tmp_path, monkeypatch, capsys):
    gi = _FakeGi([], {}, histories=[_build("a", "2026-01-01T00:00:00", state="failed")])
    monkeypatch.setattr(imp, "_galaxy_connection", lambda args: gi)
    rc = imp.main([
        "--history-name", "idc-motus_db_versioned-3.1.0",
        "--dm", "motus_db_versioned", "--version", "3.1.0",
        "--cvmfs-root", str(tmp_path), "--dry-run",
    ])
    assert rc == 1
    assert "holds a build that has not failed" in capsys.readouterr().err


def test_import_uses_the_older_build_when_the_newer_one_failed(tmp_path, monkeypatch, capsys):
    gi = _FakeGi([], {}, histories=[_build("good", "2026-01-01T00:00:00"), _build("bad", "2026-02-01T00:00:00")])
    gi.dataset_states["ds-bad"] = "error"
    monkeypatch.setattr(imp, "_galaxy_connection", lambda args: gi)
    rc = imp.main([
        "--galaxy-url", "https://test.galaxyproject.org",
        "--history-name", "idc-motus_db_versioned-3.1.0",
        "--dm", "motus_db_versioned", "--version", "3.1.0",
        "--cvmfs-root", str(tmp_path), "--dry-run",
    ])
    assert rc == 0
    out = capsys.readouterr().out
    assert "ds-good" in out and "ds-bad" not in out


def test_import_refuses_deleted_bundles(tmp_path):
    gi = _FakeGi([], {}, histories=[_build("a", "2026-01-01T00:00:00")])
    gi.deleted_datasets.add("ds-a")
    with pytest.raises(SystemExit, match="deleted"):
        imp.check_bundles_ready(gi, {"motus_db_versioned_bundle": "ds-a"})


def test_history_resolution_returns_empty_when_history_missing():
    class _NoHistory:
        class histories:
            @staticmethod
            def get_histories(name, deleted=False, **kwargs):
                return []

    assert gburls.bundles_from_history(_NoHistory(), "idc-missing-1") == {}


def test_import_fails_when_the_build_history_was_deleted(tmp_path, monkeypatch, capsys):
    """A build cleaned up before it was published must fail the publish, not
    pass as "nothing to import"."""
    deleted = _build("gone", "2026-01-01T00:00:00")
    deleted["deleted"] = True
    gi = _FakeGi([], {}, histories=[deleted])
    monkeypatch.setattr(imp, "_galaxy_connection", lambda args: gi)
    rc = imp.main([
        "--history-name", "idc-motus_db_versioned-3.1.0",
        "--dm", "motus_db_versioned", "--version", "3.1.0",
        "--cvmfs-root", str(tmp_path), "--dry-run",
    ])
    assert rc == 1
    assert "has been deleted" in capsys.readouterr().err


def test_import_skips_gracefully_when_no_bundles(tmp_path, capsys):
    inv = tmp_path / "inv.json"
    inv.write_text('{"outputs": {}}')  # invocation with no bundle outputs
    rc = imp.main([
        "--invocation-json", str(inv),
        "--dm", "motus_db_versioned", "--version", "3.1.0",
        "--cvmfs-root", str(tmp_path),
    ])
    assert rc == 0
    assert "skipping" in capsys.readouterr().out


def test_import_dry_run_and_idempotency(tmp_path, capsys):
    inv = tmp_path / "inv.json"
    inv.write_text('{"outputs":{"samestr_db_bundle":{"id":"dsSAM","src":"hda"}}}')
    args = [
        "--galaxy-url", "https://test.galaxyproject.org",
        "--invocation-json", str(inv),
        "--dm", "samestr_db", "--version", "v1",
        "--cvmfs-root", str(tmp_path),
    ]
    # dry-run imports nothing and writes no marker
    assert imp.main(args + ["--dry-run"]) == 0
    assert not imp.record_marker(str(tmp_path), "samestr_db", "v1").exists()

    # write the marker directly, then a real run must skip (idempotent)
    marker = imp.record_marker(str(tmp_path), "samestr_db", "v1")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("done\n")
    assert imp.main(args) == 0
    assert "skipping" in capsys.readouterr().out


def test_chain_import_skips_published_upstream_and_records_it(tmp_path, capsys):
    """A chained build also carries its upstream bundle. With --request, that
    bundle is skipped when the upstream request already published the database,
    and otherwise imported once with the upstream's own record marker written."""
    inv = tmp_path / "inv.json"
    inv.write_text(
        '{"outputs":{"motus_db_versioned_bundle":{"id":"dsMOTUS","src":"hda"},'
        '"samestr_db_bundle":{"id":"dsSAM","src":"hda"}}}'
    )
    req = tmp_path / "marker_db_motus_3.1.0.yaml"
    req.write_text(
        "tool_id: toolshed.g2.bx.psu.edu/repos/iuc/data_manager_samestr/samestr_db/1.2025.111+galaxy4\n"
        "data_tables: [samestr_db]\n"
        'depends_on: {motus_db_versioned: "3.1.0"}\n'
    )
    args = [
        "--galaxy-url", "https://test.galaxyproject.org",
        "--invocation-json", str(inv),
        "--dm", "samestr_db", "--version", "marker_db_motus_3.1.0",
        "--request", str(req),
        "--cvmfs-root", str(tmp_path),
        "--dry-run",
    ]
    up_marker = imp.record_marker(str(tmp_path), "motus_db_versioned", "3.1.0")

    # upstream not yet published: both bundles import, both markers would be written
    assert imp.main(args) == 0
    out = capsys.readouterr().out
    assert "# import motus_db_versioned_bundle" in out
    assert "# import samestr_db_bundle" in out
    assert f"would record: {up_marker}" in out

    # upstream already published by its own request: only samestr imports
    up_marker.parent.mkdir(parents=True, exist_ok=True)
    up_marker.write_text("done\n")
    assert imp.main(args) == 0
    out = capsys.readouterr().out
    assert "# import motus_db_versioned_bundle" not in out
    assert "# skip motus_db_versioned_bundle" in out
    assert "# import samestr_db_bundle" in out


def test_import_without_request_imports_every_bundle(tmp_path, capsys):
    """Without --request nothing is known about upstreams: behaviour unchanged."""
    inv = tmp_path / "inv.json"
    inv.write_text(
        '{"outputs":{"motus_db_versioned_bundle":{"id":"dsMOTUS","src":"hda"},'
        '"samestr_db_bundle":{"id":"dsSAM","src":"hda"}}}'
    )
    up_marker = imp.record_marker(str(tmp_path), "motus_db_versioned", "3.1.0")
    up_marker.parent.mkdir(parents=True, exist_ok=True)
    up_marker.write_text("done\n")
    assert imp.main([
        "--invocation-json", str(inv),
        "--dm", "samestr_db", "--version", "marker_db_motus_3.1.0",
        "--cvmfs-root", str(tmp_path), "--dry-run",
    ]) == 0
    out = capsys.readouterr().out
    assert "# import motus_db_versioned_bundle" in out
    assert "# import samestr_db_bundle" in out


def test_import_refuses_bundles_that_are_not_ok(tmp_path, capsys):
    """Resolving from a live Galaxy checks dataset states: a still-running or
    failed build must fail the import rather than publish a partial bundle."""
    gi = _FakeGi(
        invocations=[{"id": "inv1", "create_time": "2026-09-20T17:50:00"}],
        invocation_detail={"outputs": {"motus_db_versioned_bundle": {"id": "dsMOTUS", "src": "hda"}}},
    )
    gi.dataset_states["dsMOTUS"] = "running"
    with pytest.raises(SystemExit, match="motus_db_versioned_bundle is 'running'"):
        imp.check_bundles_ready(gi, gburls.bundles_from_history(gi, "idc-motus_db_versioned-3.1.0"))

    gi.dataset_states["dsMOTUS"] = "ok"
    imp.check_bundles_ready(gi, {"motus_db_versioned_bundle": "dsMOTUS"})  # no raise


def test_pinned_request_exists_only_if_the_served_files_match(tmp_path, monkeypatch, capsys):
    """A served entry under the request's name is "already built" only if its
    files have the pinned checksums; other content under that name fails the
    build selection instead of being skipped or rebuilt."""
    monkeypatch.setattr(cde, "fetch_table", lambda url, table: _ALL_FASTA_TABLE)
    listing = _candidates(tmp_path, SEEDS["hg38canon"])
    argv = ["--from-file", listing, "--print-new", "--reference-galaxy", "http://g"]

    # No key: the files can't be read, so we can't tell.
    monkeypatch.delenv("GALAXY_API_KEY", raising=False)
    assert cde.main(argv) == 1
    assert "needs an admin API key" in capsys.readouterr().err

    monkeypatch.setenv("GALAXY_API_KEY", "k")
    monkeypatch.setattr(cde, "entry_digests", _served_hg38canon())
    assert cde.main(argv) == 0
    out, err = capsys.readouterr()
    assert out == "" and "skip all_fasta/hg38canon" in err

    monkeypatch.setattr(cde, "entry_digests", _served_hg38canon(sha256="0" * 64))
    assert cde.main(argv) == 1
    out, err = capsys.readouterr()
    assert out == "" and "::error:: all_fasta/hg38canon" in err and "different files" in err
