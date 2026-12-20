import pytest

from app import registry


def test_config_loads_all_agents():
    default, specs = registry.load_specs()
    ids = {s.id for s in specs}
    assert {"omb", "opencode", "deepseek-harness", "gemini", "echo"} <= ids
    assert default in ids


def test_alias_resolution():
    _, specs = registry.load_specs()
    assert registry.find(specs, "deepseek").id == "deepseek-harness"
    assert registry.find(specs, "mausbot").id == "omb"
    assert registry.find(specs, "tidak-ada") is None


def test_no_duplicate_aliases_across_agents():
    """Regresi: dua entri agent sempat berbagi alias "maus"/"mausbot".

    registry.find() mengembalikan match pertama, jadi routing suara bergantung pada
    urutan JSON — "pindah ke mausbot" masuk ke agent yang salah.
    """
    _, specs = registry.load_specs()
    seen: dict[str, str] = {}
    for spec in specs:
        for alias in [spec.id, spec.label.lower()] + spec.aliases:
            alias = alias.strip().lower()
            if not alias:
                continue
            owner = seen.get(alias)
            assert owner in (None, spec.id), f"alias '{alias}' dipakai {owner} dan {spec.id}"
            seen[alias] = spec.id


def test_missing_env_falls_back_to_echo(monkeypatch):
    monkeypatch.delenv("OPENCODE_URL", raising=False)
    a = registry.build("opencode")
    assert a.name == "echo"          # sesi tetap hidup, bukan crash


def test_gemini_without_key_falls_back_to_echo(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    a = registry.build("gemini")     # GeminiAdapter ada, tapi butuh API key
    assert a.name == "echo"


def test_unknown_agent_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("DEFAULT_AGENT", "echo")
    a = registry.build("tidak-ada")
    assert a.name == "echo"
