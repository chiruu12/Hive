"""Tests for the named-link store and LinkToolkit's named-link tools."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from hive.memory.semantic import SemanticMemory
from hive.tools.links import NamedLink, NamedLinkStore, normalize_name
from hive.tools.links.toolkit import LinkToolkit

# Public IP literals -- getaddrinfo needs no DNS and passes SSRF validation.
_PUBLIC_A = "https://1.1.1.1/"
_PUBLIC_B = "https://8.8.8.8/"
_PUBLIC_C = "http://93.184.216.34/"


class TestNormalizeName:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("github", "github"),
            ("My GitHub", "my-github"),
            ("my_github", "my-github"),
            ("  My   Git Hub  ", "my-git-hub"),
            ("my--github", "my-github"),
            ("GitHub_Profile Page", "github-profile-page"),
        ],
    )
    def test_normalizes_to_stable_key(self, raw: str, expected: str) -> None:
        assert normalize_name(raw) == expected


class TestNamedLinkStore:
    def test_save_and_get(self, tmp_path: Path) -> None:
        store = NamedLinkStore(tmp_path / "links.json")
        link = store.save("GitHub", _PUBLIC_A)
        assert link == NamedLink(name="GitHub", url=_PUBLIC_A)
        # Exact lookup is by normalized name.
        assert store.get("github") == _PUBLIC_A
        assert store.get("GitHub") == _PUBLIC_A
        assert store.get("my_github") is None

    def test_save_upserts(self, tmp_path: Path) -> None:
        store = NamedLinkStore(tmp_path / "links.json")
        store.save("github", _PUBLIC_A)
        store.save("GitHub", _PUBLIC_B)
        assert store.get("github") == _PUBLIC_B
        assert len(store.list()) == 1

    @pytest.mark.parametrize("bad_url", ["github.com", "ftp://x", "", "javascript:alert(1)"])
    def test_rejects_non_http_url(self, tmp_path: Path, bad_url: str) -> None:
        store = NamedLinkStore(tmp_path / "links.json")
        with pytest.raises(ValueError, match="http"):
            store.save("x", bad_url)

    @pytest.mark.parametrize(
        "blocked_url",
        [
            "http://127.0.0.1/",
            "http://169.254.169.254/latest/meta-data/",
            "http://100.64.0.1/",
            "http://10.0.0.1/",
            "http://192.168.1.1/",
            "http://[::ffff:100.64.0.1]/",
        ],
    )
    def test_rejects_ssrf_targets_at_save(self, tmp_path: Path, blocked_url: str) -> None:
        store = NamedLinkStore(tmp_path / "links.json")
        with pytest.raises(ValueError, match="Blocked"):
            store.save("internal", blocked_url)
        assert store.list() == []

    def test_rejects_empty_name(self, tmp_path: Path) -> None:
        store = NamedLinkStore(tmp_path / "links.json")
        with pytest.raises(ValueError, match="name"):
            store.save("   ", _PUBLIC_A)

    def test_list_is_deterministic(self, tmp_path: Path) -> None:
        store = NamedLinkStore(tmp_path / "links.json")
        store.save("zeta", _PUBLIC_C)
        store.save("Alpha", _PUBLIC_A)
        listed = store.list()
        assert [e["name"] for e in listed] == ["Alpha", "zeta"]
        assert listed[0] == {"name": "Alpha", "url": _PUBLIC_A}

    def test_remove(self, tmp_path: Path) -> None:
        store = NamedLinkStore(tmp_path / "links.json")
        store.save("github", _PUBLIC_A)
        assert store.remove("GitHub") is True
        assert store.get("github") is None
        assert store.remove("github") is False  # already gone

    def test_persists_across_instances(self, tmp_path: Path) -> None:
        path = tmp_path / "links.json"
        NamedLinkStore(path).save("github", _PUBLIC_A)
        assert NamedLinkStore(path).get("github") == _PUBLIC_A

    def test_corrupt_file_recovery(self, tmp_path: Path) -> None:
        path = tmp_path / "links.json"
        path.write_text("{ this is not valid json ]")
        store = NamedLinkStore(path)
        # Reads recover to an empty store and back up the bad file.
        assert store.list() == []
        assert path.with_suffix(".json.corrupt").exists()
        # The store is usable again afterward.
        store.save("github", _PUBLIC_A)
        assert NamedLinkStore(path).get("github") == _PUBLIC_A

    def test_load_skips_ssrf_targets_and_rewrites(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Unsafe URLs are dropped from memory and purged from disk on load."""
        path = tmp_path / "named_links.json"
        path.write_text(
            json.dumps(
                {
                    "github": {"name": "GitHub", "url": _PUBLIC_A},
                    "docs": {"name": "Docs", "url": _PUBLIC_B},
                    "meta": {
                        "name": "meta",
                        "url": "http://169.254.169.254/latest/meta-data/",
                    },
                    "cgnat": {"name": "cgnat", "url": "http://100.64.0.1/"},
                    "loopback": {"name": "loopback", "url": "http://127.0.0.1/"},
                    "private": {"name": "private", "url": "http://10.0.0.1/"},
                    "ftp": {"name": "ftp", "url": "ftp://files.example/x"},
                },
                indent=2,
            )
        )

        with caplog.at_level(logging.WARNING, logger="hive.tools.links.store"):
            store = NamedLinkStore(path)
            listed = store.list()

        assert listed == [
            {"name": "Docs", "url": _PUBLIC_B},
            {"name": "GitHub", "url": _PUBLIC_A},
        ]
        assert store.get("github") == _PUBLIC_A
        assert store.get("docs") == _PUBLIC_B
        assert store.get("meta") is None
        assert store.get("cgnat") is None
        assert store.get("loopback") is None
        assert store.get("private") is None
        assert store.get("ftp") is None
        # Atomic rewrite leaves only safe entries for raw file readers.
        on_disk = json.loads(path.read_text())
        assert set(on_disk) == {"github", "docs"}
        assert on_disk["github"]["url"] == _PUBLIC_A
        assert on_disk["docs"]["url"] == _PUBLIC_B
        assert not path.with_suffix(".json.tmp").exists()
        warnings = [r.message for r in caplog.records if "skipping" in r.message]
        assert len(warnings) >= 5
        assert any("169.254.169.254" in m or "meta" in m for m in warnings)

    def test_load_rewrites_to_empty_when_all_unsafe(self, tmp_path: Path) -> None:
        path = tmp_path / "named_links.json"
        path.write_text(
            json.dumps(
                {
                    "meta": {"name": "meta", "url": "http://169.254.169.254/"},
                    "cgnat": {"name": "cgnat", "url": "http://100.64.0.1/"},
                }
            )
        )
        store = NamedLinkStore(path)
        assert store.list() == []
        assert json.loads(path.read_text()) == {}

    def test_load_does_not_rewrite_when_all_safe(self, tmp_path: Path) -> None:
        path = tmp_path / "named_links.json"
        original = json.dumps(
            {"github": {"name": "GitHub", "url": _PUBLIC_A}},
            indent=2,
            sort_keys=True,
        )
        path.write_text(original)
        mtime_before = path.stat().st_mtime_ns

        store = NamedLinkStore(path)
        assert store.get("github") == _PUBLIC_A
        assert path.read_text() == original
        assert path.stat().st_mtime_ns == mtime_before

    def test_load_skips_malformed_entries_and_rewrites(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Wrong types / empty URLs are dropped and purged from disk on load."""
        path = tmp_path / "named_links.json"
        path.write_text(
            json.dumps(
                {
                    "github": {"name": "GitHub", "url": _PUBLIC_A},
                    "plain-string": "https://example.com/",
                    "null-url": {"name": "null", "url": None},
                    "int-url": {"name": "int", "url": 123},
                    "empty-url": {"name": "empty", "url": ""},
                    "whitespace-url": {"name": "ws", "url": "   "},
                    "missing-url": {"name": "missing"},
                    "list-entry": ["not", "an", "object"],
                },
                indent=2,
            )
        )

        with caplog.at_level(logging.WARNING, logger="hive.tools.links.store"):
            store = NamedLinkStore(path)
            listed = store.list()

        assert listed == [{"name": "GitHub", "url": _PUBLIC_A}]
        assert store.get("github") == _PUBLIC_A
        for key in (
            "plain-string",
            "null-url",
            "int-url",
            "empty-url",
            "whitespace-url",
            "missing-url",
            "list-entry",
        ):
            assert store.get(key) is None
        on_disk = json.loads(path.read_text())
        assert set(on_disk) == {"github"}
        assert on_disk["github"]["url"] == _PUBLIC_A
        assert not path.with_suffix(".json.tmp").exists()
        warnings = [r.message for r in caplog.records if "skipping" in r.message]
        assert len(warnings) >= 7
        assert any("empty" in m for m in warnings)
        assert any("string" in m or "int" in m or "NoneType" in m for m in warnings)

    def test_load_rewrites_to_empty_when_all_malformed(self, tmp_path: Path) -> None:
        path = tmp_path / "named_links.json"
        path.write_text(
            json.dumps(
                {
                    "a": "not-an-object",
                    "b": {"name": "b", "url": ""},
                    "c": {"name": "c", "url": None},
                }
            )
        )
        store = NamedLinkStore(path)
        assert store.list() == []
        assert json.loads(path.read_text()) == {}


class TestLinkToolkitNamedLinks:
    @pytest.fixture
    def toolkit(self, tmp_path: Path) -> LinkToolkit:
        memory = SemanticMemory(tmp_path, "test-agent")
        tk = LinkToolkit(memory=memory)
        tk.bind("test-agent")
        return tk

    @pytest.mark.asyncio
    async def test_tools_share_one_store_with_host(self, tmp_path: Path) -> None:
        # A host points the toolkit at its own path and reads the same store.
        host_path = tmp_path / "host" / "links.json"
        memory = SemanticMemory(tmp_path, "test-agent")
        tk = LinkToolkit(memory=memory, named_links_path=host_path)
        tk.bind("test-agent")

        await tk.save_named_link("GitHub", _PUBLIC_A)

        host_store = NamedLinkStore(host_path)
        assert host_store.get("github") == _PUBLIC_A

    @pytest.mark.asyncio
    async def test_save_get_list_remove(self, toolkit: LinkToolkit) -> None:
        assert "Saved" in await toolkit.save_named_link("github", _PUBLIC_A)
        assert await toolkit.get_named_link("github") == _PUBLIC_A
        assert "github" in await toolkit.list_named_links()
        assert "Removed" in await toolkit.remove_named_link("github")
        assert "No named link" in await toolkit.get_named_link("github")

    @pytest.mark.asyncio
    async def test_invalid_url_returns_error(self, toolkit: LinkToolkit) -> None:
        result = await toolkit.save_named_link("x", "not-a-url")
        assert result.startswith("Error:")

    @pytest.mark.asyncio
    async def test_blocked_url_returns_error(self, toolkit: LinkToolkit) -> None:
        result = await toolkit.save_named_link("meta", "http://169.254.169.254/")
        assert result.startswith("Error:")
        assert "Blocked" in result
        assert await toolkit.get_named_link("meta") != "http://169.254.169.254/"
        assert "No named link" in await toolkit.get_named_link("meta")

    @pytest.mark.asyncio
    async def test_store_co_located_with_memory(self, toolkit: LinkToolkit) -> None:
        await toolkit.save_named_link("github", _PUBLIC_A)
        expected = toolkit._memory.storage_dir / "named_links.json"  # type: ignore[union-attr]
        assert expected.exists()

    def test_named_tools_registered(self, toolkit: LinkToolkit) -> None:
        names = {t.name for t in toolkit.get_tools()}
        assert {
            "save_named_link",
            "get_named_link",
            "list_named_links",
            "remove_named_link",
        } <= names
