
import pytest

from context_engine import config
from context_engine.config import ConfigError
from context_engine.models import EngineConfig


def test_default_config_is_not_configured():
    cfg = EngineConfig()
    assert cfg.is_configured() is False
    assert cfg.missing_paths()  # non-empty


def test_from_dict_sets_paths_and_qmd():
    cfg = EngineConfig.from_dict({
        "org_root": "/c/x", "live_roots": ["/c/x/live"], "hot_root": "/c/x/_hot",
        "inbox_dir": "/c/x/_hot/_inbox", "index_db": "/c/x/_prov/i.sqlite",
        "manifests_dir": "/c/x/_prov",
        "qmd": {"bin": "/opt/qmd", "cold_index": "archive"},
        "unknown_key": "ignored",
    })
    assert cfg.is_configured() is True
    assert cfg.qmd.bin == "/opt/qmd"
    assert cfg.qmd.cold_index == "archive"


def test_to_dict_from_dict_roundtrip():
    cfg = EngineConfig.from_dict({
        "hot_root": "/c/x/_hot",
        "id_prefix": "ACME-",
        "qmd": {"collection_roots": {"hot": "/c/x/_hot", "cold": "/c/x/_cold"}},
    })
    again = EngineConfig.from_dict(cfg.to_dict())
    assert again.hot_root == "/c/x/_hot"
    assert again.id_prefix == "ACME-"
    assert again.qmd.hot_collection == cfg.qmd.hot_collection
    assert again.qmd.collection_roots == {"hot": "/c/x/_hot", "cold": "/c/x/_cold"}


def test_load_project_config_rejects_invalid_max_admissibility(tmp_path):
    # REQ-SEC-01: reject invalid defaults and per-role max_admissibility with ConfigError
    bad_default = tmp_path / "bad_default.yml"
    bad_default.write_text(
        "project: p\npacks:\n  defaults:\n    max_admissibility: publci\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        config.load_project_config(str(bad_default))

    bad_role = tmp_path / "bad_role.yml"
    bad_role.write_text(
        "project: p\npacks:\n  roles:\n    research:\n      max_admissibility: secret\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        config.load_project_config(str(bad_role))

    empty_role = tmp_path / "empty_role.yml"
    empty_role.write_text(
        'project: p\npacks:\n  roles:\n    research:\n      max_admissibility: ""\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        config.load_project_config(str(empty_role))

    null_default = tmp_path / "null_default.yml"
    null_default.write_text(
        "project: p\npacks:\n  defaults:\n    max_admissibility: null\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        config.load_project_config(str(null_default))

    bad_shape = tmp_path / "bad_shape.yml"
    bad_shape.write_text("project: p\npacks:\n  - not-a-map\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        config.load_project_config(str(bad_shape))


def test_load_config_reads_yaml(tmp_path):
    p = tmp_path / "context-engine.yml"
    p.write_text("hot_root: /c/x/_hot\nid_prefix: ACME-\nqmd:\n  bin: qmd2\n",
                 encoding="utf-8")
    cfg = config.load_config(str(p))
    assert cfg.hot_root == "/c/x/_hot"
    assert cfg.id_prefix == "ACME-"
    assert cfg.qmd.bin == "qmd2"


def test_load_project_config_builds_request_with_role_defaults_and_overrides(tmp_path):
    p = tmp_path / "project-config.yml"
    p.write_text(
        "\n".join([
            "project: research-kb",
            "objective: Build from governed research.",
            "packs:",
            "  defaults:",
            "    max_hot: 8",
            "    max_cold: 1",
            "    max_admissibility: internal",
            "  roles:",
            "    synthesis:",
            "      max_hot: 5",
            "      max_cold: 0",
            "      max_admissibility: private",
            "exclusions:",
            "  - Draft vendor claims are inadmissible.",
            "assumptions:",
            "  - Hot claims cite cold evidence.",
        ]),
        encoding="utf-8",
    )

    pcfg = config.load_project_config(str(p))
    req = pcfg.to_pack_request(
        role="synthesis", task="summarize", max_hot=3, objective="Override objective")

    assert req.project == "research-kb"
    assert req.objective == "Override objective"
    assert req.max_hot == 3
    assert req.max_cold == 0
    assert req.max_admissibility == "private"
    assert req.exclusions == ["Draft vendor claims are inadmissible."]
    assert req.assumptions == ["Hot claims cite cold evidence."]


def test_load_config_missing_raises(tmp_path):
    with pytest.raises(ConfigError):
        config.load_config(str(tmp_path / "nope.yml"))


def test_load_config_non_mapping_raises(tmp_path):
    p = tmp_path / "bad.yml"
    p.write_text("- just\n- a\n- list\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        config.load_config(str(p))


def test_find_config_walks_up(tmp_path):
    (tmp_path / "context-engine.yml").write_text("hot_root: /x\n", encoding="utf-8")
    deep = tmp_path / "a" / "b"
    deep.mkdir(parents=True)
    found = config.find_config(str(deep))
    assert found == str(tmp_path / "context-engine.yml")


def test_require_configured(tmp_path):
    with pytest.raises(ConfigError):
        config.require_configured(EngineConfig())
    cfg = EngineConfig(org_root="/c/x", live_roots=["/c/x/live"], hot_root="/c/x/_hot",
                       inbox_dir="/c/x/_hot/_inbox", index_db="/c/x/i.sqlite",
                       manifests_dir="/c/x/_prov")
    config.require_configured(cfg)  # does not raise


def test_resolve_manifest_path_explicit():
    cfg = EngineConfig(manifest_path="/c/x/m.jsonl", manifests_dir="/c/x")
    assert config.resolve_manifest_path(cfg, "cadence") == "/c/x/m.jsonl"


def test_resolve_manifest_path_derived(tmp_path):
    cfg = EngineConfig(manifests_dir=str(tmp_path))
    mp = config.resolve_manifest_path(cfg, "cadence")
    assert mp.startswith(str(tmp_path))
    assert "cadence" in mp and mp.endswith(".jsonl")


def test_resolve_manifest_path_needs_dir():
    with pytest.raises(ConfigError):
        config.resolve_manifest_path(EngineConfig(), "cadence")


def test_load_or_find_defaults_when_absent(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = config.load_or_find(None)
    assert isinstance(cfg, EngineConfig)
    assert cfg.is_configured() is False
