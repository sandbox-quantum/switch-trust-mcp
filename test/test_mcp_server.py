"""Unit tests for the AI-SPM MCP server (config, client, remediation, tools).

All tests are hermetic: the REST client is exercised with an httpx MockTransport
and the tool layer is driven with a fake client, so no network or live backend is
needed. Shape assumptions match the Switch Trust API responses.
"""

import asyncio
import contextvars
import json
import os
import threading
import time

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from switch_trust_mcp import client as client_mod
from switch_trust_mcp import config as config_mod
from switch_trust_mcp import remediation as remediation_mod
from switch_trust_mcp import server as server_mod
from switch_trust_mcp.client import ClientError, SwitchTrustClient
from switch_trust_mcp.config import (
    ConfigError,
    derive_api_url,
    load_config,
    validate_switch_trust_instance,
)
from switch_trust_mcp.remediation import RemediationDocs

VALID_INSTANCE = "https://switchagents.ai"


def _remediation_dir():
    return os.path.join(os.path.dirname(__file__), "testdata", "remediation")


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------


class TestValidateSwitchTrustInstance:
    def test_accepts_allowlisted_https_host(self):
        assert (
            validate_switch_trust_instance("https://switchagents.ai")
            == "https://switchagents.ai"
        )

    def test_strips_trailing_slash(self):
        assert (
            validate_switch_trust_instance("https://switchagents.ai/")
            == "https://switchagents.ai"
        )

    def test_rejects_http_scheme(self):
        assert validate_switch_trust_instance("http://switchagents.ai") is None

    def test_rejects_non_allowlisted_host(self):
        assert validate_switch_trust_instance("https://evil.com") is None

    def test_accepts_localhost_over_http(self):
        # Local-dev carve-out: cleartext is fine when it never leaves the host.
        assert (
            validate_switch_trust_instance("http://localhost:3030/")
            == "http://localhost:3030"
        )

    def test_rejects_loopback_ip_literals(self):
        # The carve-out is deliberately one spelling: use http://localhost:PORT.
        assert validate_switch_trust_instance("http://127.0.0.1:3030") is None
        assert validate_switch_trust_instance("http://[::1]:3030") is None

    def test_rejects_localhost_lookalike_hosts(self):
        # These all resolve through DNS and could point anywhere.
        assert validate_switch_trust_instance("http://localhost.evil.com") is None
        assert validate_switch_trust_instance("http://notlocalhost") is None
        assert validate_switch_trust_instance("http://api.localhost") is None

    def test_rejects_non_http_scheme_on_localhost(self):
        assert validate_switch_trust_instance("ftp://localhost:3030") is None
        assert validate_switch_trust_instance("file://localhost/etc/passwd") is None

    def test_rejects_lookalike_host(self):
        assert validate_switch_trust_instance("https://evilswitchagents.ai") is None
        assert (
            validate_switch_trust_instance("https://switchagents.ai.attacker.com")
            is None
        )

    def test_rejects_empty_and_none(self):
        assert validate_switch_trust_instance(None) is None
        assert validate_switch_trust_instance("") is None

    @pytest.mark.parametrize(
        "url",
        [
            # Userinfo, including smuggling attempts that urlsplit and httpx
            # parse differently.
            "https://user:pw@app.switchagents.ai",
            "https://evil.com@app.switchagents.ai",
            "https://evil.com\\@app.switchagents.ai",
            "https://evil.com;@app.switchagents.ai",
            "https://evil.com\t@app.switchagents.ai",
            "https://@app.switchagents.ai",
            # Hostname characters outside letters, digits, dots and hyphens.
            "https://evil.com%40app.switchagents.ai",
            "https://аpp.switchagents.ai",  # Cyrillic "а"
            "https://app.switchagents.ai／.evil.com",
            # Invalid ports.
            "https://app.switchagents.ai:99999",
            "https://app.switchagents.ai:abc",
            # Anything beyond an origin.
            "https://app.switchagents.ai/foo",
            "https://app.switchagents.ai?x=1",
            "https://app.switchagents.ai#frag",
            "http://localhost:3030/x",
        ],
    )
    def test_rejects_anything_but_a_bare_origin(self, url):
        assert validate_switch_trust_instance(url) is None

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://APP.SwitchAgents.AI", "https://app.switchagents.ai"),
            ("HTTPS://app.switchagents.ai/", "https://app.switchagents.ai"),
            ("https://app.switchagents.ai:8443", "https://app.switchagents.ai:8443"),
            ("https://app.switchagents.ai?", "https://app.switchagents.ai"),
        ],
    )
    def test_returns_canonical_origin(self, url, expected):
        assert validate_switch_trust_instance(url) == expected


class TestLoadConfig:
    def test_reads_env_vars(self, monkeypatch):
        monkeypatch.setenv("SWITCH_TRUST_API_KEY", "sk_switch_trust")
        monkeypatch.setenv("SWITCH_TRUST_INSTANCE", VALID_INSTANCE)
        config = load_config()
        assert config.api_key == "sk_switch_trust"
        assert config.instance == VALID_INSTANCE

    def test_missing_key_raises(self, monkeypatch):
        for name in config_mod.API_KEY_ENV_VARS:
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv("SWITCH_TRUST_INSTANCE", VALID_INSTANCE)
        with pytest.raises(ConfigError):
            load_config()

    def test_invalid_instance_raises(self, monkeypatch):
        monkeypatch.setenv("SWITCH_TRUST_API_KEY", "sk_switch_trust")
        monkeypatch.setenv("SWITCH_TRUST_INSTANCE", "http://switchagents.ai")
        with pytest.raises(ConfigError):
            load_config()

    def test_accepts_localhost_instance(self, monkeypatch):
        monkeypatch.setenv("SWITCH_TRUST_API_KEY", "sk_switch_trust")
        monkeypatch.setenv("SWITCH_TRUST_INSTANCE", "http://localhost:3030/")
        assert load_config().instance == "http://localhost:3030"




# --------------------------------------------------------------------------
# remediation
# --------------------------------------------------------------------------


class TestRemediationDocs:
    def test_assembles_present_fragments(self):
        docs = RemediationDocs(root=_remediation_dir())
        markdown = docs.get_markdown("Missing input guardrails")
        assert markdown is not None
        assert "## Summary" in markdown
        assert "## How to resolve" in markdown
        assert "input guardrails" in markdown

    def test_unknown_rule_returns_none(self):
        docs = RemediationDocs(root=_remediation_dir())
        assert docs.get_markdown("No such rule") is None

    def test_rule_mapped_to_no_docs_returns_none(self):
        docs = RemediationDocs(root=_remediation_dir())
        assert docs.get_markdown("Rule without docs") is None

    def test_empty_fragments_return_none(self):
        docs = RemediationDocs(root=_remediation_dir())
        assert docs.get_markdown("Rule with empty fragments") is None

    def test_requires_client_or_override(self, monkeypatch):
        # No override and no client is a programming error, not a runtime path.
        monkeypatch.delenv("SWITCH_TRUST_REMEDIATION_DIR", raising=False)
        with pytest.raises(ValueError):
            RemediationDocs()

    def test_missing_local_map_returns_none(self, tmp_path):
        docs = RemediationDocs(root=tmp_path)
        assert docs.get_markdown("Missing input guardrails") is None

    def test_corrupt_local_map_returns_none(self, tmp_path):
        (tmp_path / "rule-name-to-remediation-folder-map.json").write_text(
            "{not json", encoding="utf-8"
        )
        docs = RemediationDocs(root=tmp_path)
        assert docs.get_markdown("Missing input guardrails") is None

    def test_non_object_local_map_returns_none(self, tmp_path):
        (tmp_path / "rule-name-to-remediation-folder-map.json").write_text(
            '["not", "a", "map"]', encoding="utf-8"
        )
        docs = RemediationDocs(root=tmp_path)
        assert docs.get_markdown("Missing input guardrails") is None

    @pytest.mark.parametrize(
        "folder",
        ["../secrets", "..", ".", "/etc", "nested/folder", "back\\slash", ".hidden"],
    )
    def test_traversal_folder_in_map_is_dropped(self, tmp_path, folder):
        # A tampered map must not be able to read outside the docs directory.
        (tmp_path / "rule-name-to-remediation-folder-map.json").write_text(
            json.dumps({"Evil": folder}), encoding="utf-8"
        )
        docs = RemediationDocs(root=tmp_path)
        assert docs.folder_for_rule("Evil") is None
        assert docs.get_markdown("Evil") is None

    def test_traversal_folder_does_not_read_outside_root(self, tmp_path):
        # The loader only ever reads its six known fragment stems, so the planted
        # file has to be named like one to be reachable at all — otherwise this
        # test would pass with or without the guard.
        (tmp_path / "short-explanation.md").write_text("TOP SECRET", encoding="utf-8")
        root = tmp_path / "docs"
        root.mkdir()
        (root / "rule-name-to-remediation-folder-map.json").write_text(
            json.dumps({"Evil": ".."}), encoding="utf-8"
        )
        # Without the guard this assembles <root>/../short-explanation.md.
        assert RemediationDocs(root=root).get_markdown("Evil") is None

    def test_plain_folder_still_accepted(self, tmp_path):
        (tmp_path / "rule-name-to-remediation-folder-map.json").write_text(
            json.dumps({"Fine": "ai_ext_agent-confused-deputy-48"}), encoding="utf-8"
        )
        docs = RemediationDocs(root=tmp_path)
        assert docs.folder_for_rule("Fine") == "ai_ext_agent-confused-deputy-48"


class TestRemediationProcedure:
    """The bundled agent procedure wrapped around the fetched docs."""

    def test_procedure_asset_is_bundled(self):
        # Guards the packaging wiring: pyproject package-data and the sync
        # ALLOWLIST.
        # Losing any of them ships a wheel whose remediation guidance silently
        # degrades to bare docs.
        template = remediation_mod._procedure_template()
        assert template is not None
        assert remediation_mod._PROCEDURE_PLACEHOLDER in template

    def test_wraps_guidance(self):
        docs = RemediationDocs(root=_remediation_dir())
        wrapped = docs.get_agent_markdown("Missing input guardrails")
        assert wrapped is not None
        # Both halves present: the docs and the task instructions.
        assert "## How to resolve" in wrapped
        assert "## Summary" in wrapped
        assert "Task:" in wrapped
        assert remediation_mod._PROCEDURE_PLACEHOLDER not in wrapped

    def test_unknown_rule_returns_none_unwrapped(self):
        # No options to choose from -> the procedure alone would be noise.
        docs = RemediationDocs(root=_remediation_dir())
        assert docs.get_agent_markdown("No such rule") is None

    def test_missing_asset_degrades_to_bare_guidance(self, monkeypatch):
        monkeypatch.setattr(remediation_mod, "_procedure_template", lambda: None)
        docs = RemediationDocs(root=_remediation_dir())
        assert docs.get_agent_markdown("Missing input guardrails") == docs.get_markdown(
            "Missing input guardrails"
        )


class TestRemediationDocsHttp:
    """Fetch-over-HTTP path: docs are served as static assets on the instance."""

    @staticmethod
    def _client(handler):
        return SwitchTrustClient(
            VALID_INSTANCE, "sk_test", transport=httpx.MockTransport(handler)
        )

    def test_fetches_and_assembles_over_http(self, monkeypatch):
        monkeypatch.delenv("SWITCH_TRUST_REMEDIATION_DIR", raising=False)

        def handler(request):
            path = request.url.path
            if (
                path
                == "/assets/docs-remediations/rule-name-to-remediation-folder-map.json"
            ):
                return httpx.Response(
                    200, json={"Missing input guardrails": "guardrails"}
                )
            if path == "/assets/docs-remediations/guardrails/short-explanation.md":
                return httpx.Response(200, text="Add guardrails to your inputs.")
            if path == "/assets/docs-remediations/guardrails/how-to-resolve-mcp.md":
                return httpx.Response(200, text="Wrap the call in a guardrail.")
            return httpx.Response(404)

        docs = RemediationDocs(self._client(handler))
        markdown = docs.get_markdown("Missing input guardrails")
        assert markdown is not None
        assert "## Summary" in markdown
        assert "Add guardrails to your inputs." in markdown
        assert "## How to resolve" in markdown
        # Absent fragments (404) are simply skipped.
        assert "## Risk" not in markdown
        # Unmapped rule -> None (fall back to per-finding remediation).
        assert docs.get_markdown("No such rule") is None

    def test_missing_map_returns_none(self, monkeypatch):
        monkeypatch.delenv("SWITCH_TRUST_REMEDIATION_DIR", raising=False)

        def handler(request):
            return httpx.Response(404)

        docs = RemediationDocs(self._client(handler))
        assert docs.get_markdown("Missing input guardrails") is None

    def test_transport_error_returns_none(self, monkeypatch):
        monkeypatch.delenv("SWITCH_TRUST_REMEDIATION_DIR", raising=False)

        def handler(request):
            raise httpx.ConnectError("down")

        docs = RemediationDocs(self._client(handler))
        # Best-effort: a dead assets origin must not raise.
        assert docs.get_markdown("Missing input guardrails") is None

    def test_traversal_folder_issues_no_request(self, monkeypatch):
        monkeypatch.delenv("SWITCH_TRUST_REMEDIATION_DIR", raising=False)
        paths = []

        def handler(request):
            paths.append(request.url.path)
            if request.url.path.endswith(".json"):
                return httpx.Response(200, json={"Evil": "../../../admin"})
            return httpx.Response(200, text="should never be fetched")

        docs = RemediationDocs(self._client(handler))
        assert docs.get_markdown("Evil") is None
        # Only the map was fetched; no fragment request escaped the prefix.
        assert paths == [
            "/assets/docs-remediations/rule-name-to-remediation-folder-map.json"
        ]


class TestSafePathSegment:
    @pytest.mark.parametrize(
        "value",
        [
            "guardrails",
            "ai_ext_agent-confused-deputy-48",
            "a",
            "a.b",
            "A1_-.",
            "ER-v1-arbitrary_code_execution_via_tool_or_eval|CRITICAL",
        ],
    )
    def test_accepts_plain_segments(self, value):
        assert client_mod.is_safe_path_segment(value)

    @pytest.mark.parametrize(
        "value",
        ["", ".", "..", "../x", "a/b", "a\\b", "/abs", ".hidden", "a b", "a?b", "a%2f"],
    )
    def test_rejects_separators_and_traversal(self, value):
        assert not client_mod.is_safe_path_segment(value)

    def test_client_rejects_unsafe_fragment_without_requesting(self):
        requested = []

        def handler(request):
            requested.append(request.url.path)
            return httpx.Response(200, text="nope")

        client = _make_client(handler)
        assert client.fetch_remediation_fragment("../etc", "passwd") is None
        assert client.fetch_remediation_fragment("ok", "../../etc/passwd") is None
        assert requested == []


# --------------------------------------------------------------------------
# client (httpx MockTransport)
# --------------------------------------------------------------------------


def _make_client(handler):
    return SwitchTrustClient(
        VALID_INSTANCE, "sk_test", transport=httpx.MockTransport(handler)
    )


class TestSwitchTrustClient:
    def test_api_calls_use_api_host_and_assets_use_instance(self):
        hosts = {}

        def handler(request):
            hosts[request.url.path] = request.url.host
            if request.url.path == "/v1/auth/tenants":
                return httpx.Response(
                    200,
                    json=[
                        {"metadata": {"tenant_id": "t1", "active_workspace_id": "w1"}}
                    ],
                )
            if request.url.path.startswith("/api/v1/"):
                return httpx.Response(200, json={"data": [], "total": 0})
            return httpx.Response(200, text="fragment")

        client = SwitchTrustClient(
            "https://app.switchagents.ai",
            "sk_test",
            transport=httpx.MockTransport(handler),
        )
        client.list_issues({})
        client.fetch_remediation_fragment("guardrails", "short-explanation")
        assert hosts == {
            "/v1/auth/tenants": "api.switchagents.ai",
            "/api/v1/issues/tenants/t1/workspaces/w1": "api.switchagents.ai",
            "/assets/docs-remediations/guardrails/short-explanation.md": (
                "app.switchagents.ai"
            ),
        }

    def test_resolve_scope_from_tenants_list(self):
        def handler(request):
            assert request.url.path == "/v1/auth/tenants"
            assert request.headers["Authorization"] == "ApiKey sk_test"
            return httpx.Response(
                200,
                json=[{"metadata": {"tenant_id": "t1", "active_workspace_id": "w1"}}],
            )

        client = _make_client(handler)
        assert client.resolve_scope() == ("t1", "w1")

    def test_resolve_scope_from_wrapped_object(self):
        def handler(request):
            return httpx.Response(
                200,
                json={
                    "tenants": [{"Metadata": {"tenant_id": "t2", "workspace_id": "w2"}}]
                },
            )

        assert _make_client(handler).resolve_scope() == ("t2", "w2")

    def test_resolve_scope_failure_raises(self):
        def handler(request):
            return httpx.Response(200, json=[{"metadata": {}}])

        with pytest.raises(ClientError):
            _make_client(handler).resolve_scope()

    @pytest.mark.parametrize("status", [401, 403])
    def test_resolve_scope_rejects_bad_key_with_actionable_message(self, status):
        def handler(request):
            return httpx.Response(status, json={"error": "nope"})

        with pytest.raises(ClientError, match="API key invalid, revoked, or expired"):
            _make_client(handler).resolve_scope()

    @staticmethod
    def _list_tools_answering(response):
        def handler(request):
            if request.url.path == "/v1/auth/tenants":
                return httpx.Response(
                    200,
                    json=[
                        {"metadata": {"tenant_id": "t1", "active_workspace_id": "w1"}}
                    ],
                )
            return response

        return _make_client(handler)

    # A 400 names what the backend refused (an unknown filter field, say), so the
    # agent can correct its call instead of seeing a bare status.
    def test_client_error_carries_the_backend_message(self):
        client = self._list_tools_answering(
            httpx.Response(
                400,
                json={
                    "error": {
                        "code": 400,
                        "message": "unknown filter field(s) for aispm_tools: supplier",
                    }
                },
            )
        )
        with pytest.raises(ClientError) as exc:
            client.list_assets(client_mod.SCOPE_TOOLS, {"supplier__eq": "x"})
        assert "HTTP 400" in str(exc.value)
        assert "unknown filter field(s) for aispm_tools: supplier" in str(exc.value)
        assert exc.value.status_code == 400

    def test_org_app_refusal_is_shown_without_the_request(self):
        client = self._list_tools_answering(
            httpx.Response(
                403,
                json={
                    "error": {"code": 403, "message": client_mod.ORG_APP_NOT_AUTHORIZED}
                },
            )
        )
        with pytest.raises(ClientError) as exc:
            client.list_assets(client_mod.SCOPE_TOOLS, {})
        assert str(exc.value) == client_mod.ORG_APP_NOT_AUTHORIZED
        assert exc.value.status_code == 403

    def test_client_error_ignores_a_body_without_the_error_shape(self):
        client = self._list_tools_answering(
            httpx.Response(400, text="<html>proxy error page</html>")
        )
        with pytest.raises(ClientError) as exc:
            client.list_assets(client_mod.SCOPE_TOOLS, {})
        assert "HTTP 400" in str(exc.value)
        assert "proxy" not in str(exc.value)

    def test_scoped_path_construction_and_params(self):
        seen = {}

        def handler(request):
            if request.url.path == "/v1/auth/tenants":
                return httpx.Response(
                    200,
                    json=[
                        {"metadata": {"tenant_id": "t1", "active_workspace_id": "w1"}}
                    ],
                )
            seen["path"] = request.url.path
            seen["query"] = str(request.url.query.decode())
            return httpx.Response(200, json={"data": [], "total": 0})

        client = _make_client(handler)
        client.list_issues({"severity": "HIGH", "pageSize": 5, "cursor": None})
        assert seen["path"] == "/api/v1/issues/tenants/t1/workspaces/w1"
        assert "severity=HIGH" in seen["query"]
        assert "pageSize=5" in seen["query"]
        # None-valued params are dropped.
        assert "cursor" not in seen["query"]

    def test_http_error_raises_client_error(self):
        def handler(request):
            if request.url.path == "/v1/auth/tenants":
                return httpx.Response(
                    200,
                    json=[
                        {"metadata": {"tenant_id": "t1", "active_workspace_id": "w1"}}
                    ],
                )
            return httpx.Response(403, json={"error": "forbidden"})

        with pytest.raises(ClientError):
            _make_client(handler).get_issue("iss1")

    def test_get_issue_encodes_composite_rule_severity_id(self):
        """AI-SPM issue ids are "<rule_id>|<severity>" (the backend matches on
        rule_id || '|' || severity) — the pipe must survive
        encode_path_segment and reach the backend percent-encoded."""
        seen = {}

        def handler(request):
            if request.url.path == "/v1/auth/tenants":
                return httpx.Response(
                    200,
                    json=[
                        {"metadata": {"tenant_id": "t1", "active_workspace_id": "w1"}}
                    ],
                )
            seen["path"] = request.url.path
            seen["raw_path"] = request.url.raw_path.decode()
            return httpx.Response(200, json={"data": []})

        result = _make_client(handler).get_issue(
            "ER-v1-arbitrary_code_execution_via_tool_or_eval|CRITICAL"
        )
        assert result == {"data": []}
        assert seen["path"] == (
            "/api/v1/issues/tenants/t1/workspaces/w1/"
            "ER-v1-arbitrary_code_execution_via_tool_or_eval|CRITICAL"
        )
        assert "%7C" in seen["raw_path"]

    def _tabular_client(self, body):
        """A client whose scoped GETs all answer with ``body``."""

        def handler(request):
            if request.url.path == "/v1/auth/tenants":
                return httpx.Response(
                    200,
                    json=[
                        {"metadata": {"tenant_id": "t1", "active_workspace_id": "w1"}}
                    ],
                )
            return httpx.Response(200, json=body)

        return _make_client(handler)

    def test_scoped_get_pairs_header_against_rows(self):
        """The fakes elsewhere replace the client outright, so this is the only
        coverage of normalisation happening at the real decode point."""
        client = self._tabular_client(
            {
                "cursor": "c1",
                "header": ["issue_id", "severity"],
                "rows": [["iss1", "HIGH"], ["iss2", "LOW"]],
                "total": 2,
                "total_sampling": 0,
            }
        )

        assert client.list_issues() == {
            "data": [
                {"issue_id": "iss1", "severity": "HIGH"},
                {"issue_id": "iss2", "severity": "LOW"},
            ],
            "cursor": "c1",
            "total": 2,
        }

    def test_scoped_get_reads_the_bare_header_row_array(self):
        """GET /issues/{id} answers with [header, row] and no envelope."""
        client = self._tabular_client([["rule_id", "severity"], ["r1", "HIGH"]])

        assert client.get_issue("iss1") == {
            "data": [{"rule_id": "r1", "severity": "HIGH"}],
            "cursor": None,
            "total": 1,
        }

    def test_scoped_get_leaves_a_typed_detail_alone(self):
        """Asset detail is a real object, not a page; it must pass through."""
        detail = {"id": "agent-1", "name": "a", "burn_rate": {"status": "healthy"}}
        client = self._tabular_client(detail)

        assert client.get_asset(client_mod.SCOPE_AGENTS, "agent-1") == detail

    def test_scoped_get_normalises_asset_lists_and_edges(self):
        page = {
            "cursor": "",
            "header": ["object_id", "name"],
            "rows": [["obj1", "a"]],
            "total": 1,
        }
        client = self._tabular_client(page)

        assert client.list_assets(client_mod.SCOPE_AGENTS)["data"] == [
            {"object_id": "obj1", "name": "a"}
        ]
        assert client.get_asset_edge(client_mod.SCOPE_AGENTS, "a1", "issues")[
            "data"
        ] == [{"object_id": "obj1", "name": "a"}]


class TestNormalisePage:
    def test_short_row_does_not_fail_the_page(self):
        page = {"header": ["a", "b", "c"], "rows": [["1", "2"]]}

        assert client_mod.normalise_page(page)["data"] == [{"a": "1", "b": "2"}]

    def test_non_list_rows_are_skipped(self):
        page = {"header": ["a"], "rows": [["1"], "nope", None]}

        assert client_mod.normalise_page(page)["data"] == [{"a": "1"}]

    def test_empty_page_is_not_an_error(self):
        page = {"cursor": "", "header": ["a"], "rows": [], "total": 0}

        assert client_mod.normalise_page(page) == {
            "data": [],
            "cursor": "",
            "total": 0,
        }

    def test_already_normalised_page_is_unchanged(self):
        page = {"data": [{"a": 1}], "cursor": None, "total": 1}

        assert client_mod.normalise_page(page) == page

    def test_other_payloads_pass_through(self):
        for payload in ({"id": "x"}, [], [1, 2], ["a", "b"], None, "text"):
            assert client_mod.normalise_page(payload) == payload

    def test_malformed_json_raises_client_error(self):
        def handler(request):
            # A 200 with a non-JSON body (e.g. an HTML error page from a proxy).
            return httpx.Response(200, text="<html>not json</html>")

        with pytest.raises(ClientError):
            _make_client(handler).resolve_scope()

    def test_asset_edge_path(self):
        seen = {}

        def handler(request):
            if request.url.path == "/v1/auth/tenants":
                return httpx.Response(
                    200,
                    json=[
                        {"metadata": {"tenant_id": "t1", "active_workspace_id": "w1"}}
                    ],
                )
            seen["path"] = request.url.path
            return httpx.Response(200, json={"data": []})

        client = _make_client(handler)
        client.get_asset_edge(client_mod.SCOPE_TOOLS, "tool1", "issues")
        assert (
            seen["path"] == "/api/v1/aispm-tools/tenants/t1/workspaces/w1/tool1/issues"
        )

    def test_asset_edge_rejects_edge_not_in_scope_enum(self):
        # "mcp_servers" is a valid edge for tools, but agents reach their MCP
        # servers via "aispm_mcp_server_dependencies" instead — the four asset
        # scopes do not share one edge vocabulary.
        requested = []

        def handler(request):
            if request.url.path == "/v1/auth/tenants":
                return httpx.Response(
                    200,
                    json=[
                        {"metadata": {"tenant_id": "t1", "active_workspace_id": "w1"}}
                    ],
                )
            requested.append(request.url.path)
            return httpx.Response(200, json={"data": []})

        client = _make_client(handler)
        with pytest.raises(ClientError, match="aispm_mcp_server_dependencies"):
            client.get_asset_edge(client_mod.SCOPE_AGENTS, "agent1", "mcp_servers")
        assert requested == []

    def test_asset_edge_rejects_edge_not_valid_for_mcp_server_scope(self):
        # MCP servers have no standalone "agents" edge; that relation is
        # embedded directly in the MCP server's detail response instead.
        requested = []

        def handler(request):
            if request.url.path == "/v1/auth/tenants":
                return httpx.Response(
                    200,
                    json=[
                        {"metadata": {"tenant_id": "t1", "active_workspace_id": "w1"}}
                    ],
                )
            requested.append(request.url.path)
            return httpx.Response(200, json={"data": []})

        client = _make_client(handler)
        with pytest.raises(ClientError):
            client.get_asset_edge(client_mod.SCOPE_MCP_SERVERS, "mcp1", "agents")
        assert requested == []


def _with_tenant_resolution(handler):
    """Wrap a handler so the first call resolves scope, matching real usage."""

    def wrapped(request):
        if request.url.path == "/v1/auth/tenants":
            return httpx.Response(
                200,
                json=[{"metadata": {"tenant_id": "t1", "active_workspace_id": "w1"}}],
            )
        return handler(request)

    return wrapped


class TestTypedClientCalls:
    """The typed generated `sync()` path used by guardrail/LLM-interaction reads."""

    def test_scrubbed_authenticated_client_repr_omits_token(self):
        scrubbed = client_mod._ScrubbedAuthenticatedClient(
            base_url="https://switchagents.ai/api/v1",
            token="sk_should_not_appear",
            prefix="ApiKey",
        )
        assert "sk_should_not_appear" not in repr(scrubbed)
        assert "sk_should_not_appear" not in str(scrubbed)

    def test_list_guardrail_policies_path_and_params(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            seen["query"] = request.url.query.decode()
            return httpx.Response(
                200,
                json={
                    "items": [{"id": "p1", "name": "Policy A"}],
                    "page": 2,
                    "page_size": 10,
                    "total_count": 1,
                    "total_pages": 1,
                },
            )

        client = _make_client(_with_tenant_resolution(handler))
        result = client.list_guardrail_policies(
            name="foo", page=2, page_size=10, order="ASC"
        )
        assert seen["path"] == "/api/v1/guardrails/policies/tenants/t1/workspaces/w1"
        assert "name=foo" in seen["query"]
        assert "page=2" in seen["query"]
        assert "page_size=10" in seen["query"]
        assert "order=ASC" in seen["query"]
        assert result["items"][0]["id"] == "p1"
        assert result["total_count"] == 1

    def test_list_guardrail_policies_without_order(self):
        # Regression: `order` defaulting to None must not reach the generated
        # `_get_kwargs`, which calls `.value` on anything that isn't its
        # `Unset` sentinel and would crash on a bare `None`.
        seen = {}

        def handler(request):
            seen["query"] = request.url.query.decode()
            return httpx.Response(
                200,
                json={
                    "items": [],
                    "page": 1,
                    "page_size": 25,
                    "total_count": 0,
                    "total_pages": 0,
                },
            )

        client = _make_client(_with_tenant_resolution(handler))
        result = client.list_guardrail_policies(name="foo", page=1, page_size=25)
        assert "order" not in seen["query"]
        assert result["total_count"] == 0

    def test_get_guardrail_policy_path(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            return httpx.Response(
                200, json={"id": "p1", "name": "Policy A", "description": "d"}
            )

        client = _make_client(_with_tenant_resolution(handler))
        result = client.get_guardrail_policy("p1")
        assert seen["path"] == "/api/v1/guardrails/policies/tenants/t1/workspaces/w1/p1"
        assert result["name"] == "Policy A"

    def test_typed_raises_client_error_on_error_response(self):
        def handler(request):
            return httpx.Response(403, json={"code": 403, "message": "forbidden"})

        client = _make_client(_with_tenant_resolution(handler))
        with pytest.raises(ClientError, match="forbidden"):
            client.get_guardrail_policy("p1")

    def test_typed_raises_client_error_on_nested_error_response(self):
        # The backend's real wire format wraps the error one level deeper than
        # its OpenAPI spec documents: {"error": {"code": ..., "message": ...}}.
        # The generated CommonRequestError model only understands the flat
        # shape and crashes with KeyError('code') on this one.
        def handler(request):
            return httpx.Response(
                404,
                json={"error": {"code": 404, "message": "Agent endpoint not found"}},
            )

        client = _make_client(_with_tenant_resolution(handler))
        with pytest.raises(ClientError) as exc_info:
            client.get_agent_endpoint("agn_1")
        message = str(exc_info.value)
        assert "'code'" not in message
        assert "404" in message
        assert "Agent endpoint not found" in message
        assert exc_info.value.status_code == 404

    def test_guardrail_analytics_injects_agent_id(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            seen["query"] = request.url.query.decode()
            return httpx.Response(200, json={"total": 0, "ok": 0})

        client = _make_client(_with_tenant_resolution(handler))
        client.get_guardrail_interaction_counts(agent_id="a1", start_time="2024-01-01")
        assert seen["path"] == (
            "/api/v1/aispm-llm-interactions-dash/tenants/t1/workspaces/w1/counts"
        )
        assert "agent_id=a1" in seen["query"]
        assert "start_time=2024-01-01" in seen["query"]

    def test_list_llm_interactions_path_and_params(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            seen["query"] = request.url.query.decode()
            return httpx.Response(
                200, json={"cursor": "", "header": ["id"], "rows": [["i1"]]}
            )

        client = _make_client(_with_tenant_resolution(handler))
        client.list_llm_interactions({"agent_id": "a1", "pageSize": 5})
        assert seen["path"] == "/api/v1/aispm-llm-interactions/tenants/t1/workspaces/w1"
        assert "agent_id=a1" in seen["query"]
        assert "pageSize=5" in seen["query"]

    def test_get_llm_interaction_path_and_tabular_shape(self):
        def handler(request):
            return httpx.Response(
                200,
                json={
                    "cursor": "",
                    "header": ["id", "prompt_text"],
                    "rows": [["i1", "hello"]],
                },
            )

        client = _make_client(_with_tenant_resolution(handler))
        result = client.get_llm_interaction("i1")
        assert result["header"] == ["id", "prompt_text"]
        assert result["rows"] == [["i1", "hello"]]

    def test_list_llm_sessions_requires_agent_id(self):
        seen = {}

        def handler(request):
            seen["query"] = request.url.query.decode()
            return httpx.Response(
                200, json={"cursor": "", "header": ["session_id"], "rows": []}
            )

        client = _make_client(_with_tenant_resolution(handler))
        client.list_llm_sessions("a1", page_size=10)
        assert "agent_id=a1" in seen["query"]
        assert "pageSize=10" in seen["query"]

    def test_get_llm_session_path(self):
        def handler(request):
            return httpx.Response(
                200, json={"session_id": "s1", "turns": 3, "cost": 0.5}
            )

        client = _make_client(_with_tenant_resolution(handler))
        result = client.get_llm_session("s1")
        assert result["session_id"] == "s1"
        assert result["turns"] == 3

    def test_list_evaluations_path_and_params(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            seen["query"] = request.url.query.decode()
            return httpx.Response(
                200,
                json={
                    "items": [{"id": "e1", "name": "Prompt Injection Probe"}],
                    "page": 1,
                    "page_size": 25,
                    "total_count": 1,
                    "total_pages": 1,
                },
            )

        client = _make_client(_with_tenant_resolution(handler))
        result = client.list_evaluations(name="foo", approach="probe", order="ASC")
        assert seen["path"] == "/api/v1/eval/evaluations/tenants/t1/workspaces/w1"
        assert "name=foo" in seen["query"]
        assert "approach=probe" in seen["query"]
        assert "order=ASC" in seen["query"]
        assert result["items"][0]["id"] == "e1"

    def test_get_evaluation_path(self):
        def handler(request):
            return httpx.Response(
                200, json={"id": "e1", "name": "Prompt Injection Probe"}
            )

        client = _make_client(_with_tenant_resolution(handler))
        result = client.get_evaluation("e1")
        assert result["name"] == "Prompt Injection Probe"

    def test_get_evaluation_raises_client_error_on_error_response(self):
        def handler(request):
            return httpx.Response(403, json={"code": 403, "message": "forbidden"})

        client = _make_client(_with_tenant_resolution(handler))
        with pytest.raises(ClientError):
            client.get_evaluation("e1")

    def test_list_agent_evaluations_path_and_params(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            seen["query"] = request.url.query.decode()
            return httpx.Response(
                200,
                json={"items": [{"id": "ae1"}], "total_count": 1},
            )

        client = _make_client(_with_tenant_resolution(handler))
        client.list_agent_evaluations(agent_id="agn_1", evaluation_id="e1")
        assert seen["path"] == (
            "/api/v1/eval/agent-evaluations/tenants/t1/workspaces/w1"
        )
        assert "agent_id=agn_1" in seen["query"]
        assert "evaluation_id=e1" in seen["query"]

    def test_get_agent_evaluation_path(self):
        def handler(request):
            return httpx.Response(200, json={"id": "ae1", "evaluation_name": "Probe"})

        client = _make_client(_with_tenant_resolution(handler))
        result = client.get_agent_evaluation("ae1")
        assert result["evaluation_name"] == "Probe"

    def test_get_agent_evaluation_summary_requires_agent_id(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            seen["query"] = request.url.query.decode()
            return httpx.Response(
                200, json={"health": {"score": 90}, "coverage": [], "trend": {}}
            )

        client = _make_client(_with_tenant_resolution(handler))
        result = client.get_agent_evaluation_summary("agn_1")
        assert seen["path"] == (
            "/api/v1/eval/agent-evaluation-summary/tenants/t1/workspaces/w1"
        )
        assert "agent_id=agn_1" in seen["query"]
        assert result["health"]["score"] == 90

    def test_list_evaluation_runs_path_and_params(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            seen["query"] = request.url.query.decode()
            return httpx.Response(200, json={"items": [{"id": "run1"}]})

        client = _make_client(_with_tenant_resolution(handler))
        client.list_evaluation_runs(evaluation_id="e1")
        assert seen["path"] == "/api/v1/eval/evaluation-runs/tenants/t1/workspaces/w1"
        assert "evaluation_id=e1" in seen["query"]

    def test_get_evaluation_run_path(self):
        def handler(request):
            return httpx.Response(200, json={"id": "run1", "status": "finished"})

        client = _make_client(_with_tenant_resolution(handler))
        result = client.get_evaluation_run("run1")
        assert result["status"] == "finished"

    def test_list_evaluation_run_results_path_is_nested_under_run(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            return httpx.Response(200, json={"items": [{"id": "r1"}]})

        client = _make_client(_with_tenant_resolution(handler))
        client.list_evaluation_run_results("run1")
        assert seen["path"] == (
            "/api/v1/eval/evaluation-runs/tenants/t1/workspaces/w1/run1/results"
        )

    def test_get_agent_endpoint_path(self):
        def handler(request):
            return httpx.Response(
                200, json={"agent_id": "agn_1", "endpoint_url": "https://target"}
            )

        client = _make_client(_with_tenant_resolution(handler))
        result = client.get_agent_endpoint("agn_1")
        assert result["endpoint_url"] == "https://target"

    def test_list_roi_agents_path_and_params(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            seen["query"] = request.url.query.decode()
            return httpx.Response(
                200,
                json={
                    "items": [{"agent_id": "agn_1", "interaction_count": 3}],
                    "total_count": 1,
                },
            )

        client = _make_client(_with_tenant_resolution(handler))
        result = client.list_roi_agents(page=2, page_size=10)
        assert seen["path"] == "/api/v1/roi/agents/tenants/t1/workspaces/w1"
        assert "page=2" in seen["query"]
        assert "page_size=10" in seen["query"]
        assert result["items"][0]["agent_id"] == "agn_1"

    def test_list_roi_interactions_path_and_params(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            seen["query"] = request.url.query.decode()
            return httpx.Response(200, json={"items": [], "total_count": 0})

        client = _make_client(_with_tenant_resolution(handler))
        client.list_roi_interactions(
            agent_id="agn_1", since="2024-01-01T00:00:00Z", order="ASC"
        )
        assert seen["path"] == "/api/v1/roi/interactions/tenants/t1/workspaces/w1"
        assert "agent_id=agn_1" in seen["query"]
        assert "order=ASC" in seen["query"]

    def test_list_roi_interactions_without_order(self):
        # Regression: `order` defaulting to None must not reach the generated
        # `_get_kwargs`, which calls `.value` on anything that isn't its
        # `Unset` sentinel and would crash on a bare `None`.
        seen = {}

        def handler(request):
            seen["query"] = request.url.query.decode()
            return httpx.Response(200, json={"items": [], "total_count": 0})

        client = _make_client(_with_tenant_resolution(handler))
        client.list_roi_interactions(agent_id="agn_1")
        assert "order" not in seen["query"]

    def test_list_roi_interactions_parses_tool_definitions_and_tool_use(self):
        # Regression: tool_definitions/tool_use are JSON arrays of tool records,
        # not objects. A generated client that mis-modeled them as maps raised
        # "dictionary update sequence element #0 has length 3; 2 is required"
        # on any interaction that actually used a tool.
        def handler(request):
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "int_1",
                            "agent_id": "agn_1",
                            "tool_definitions": [
                                {
                                    "name": "web_search",
                                    "description": "Search the web",
                                    "input_schema_json": "{}",
                                    "fingerprint": "fp1",
                                }
                            ],
                            "tool_use": [
                                {"id": "tu_1", "name": "web_search", "input_json": "{}"}
                            ],
                        }
                    ],
                    "total_count": 1,
                },
            )

        client = _make_client(_with_tenant_resolution(handler))
        result = client.list_roi_interactions(agent_id="agn_1")
        row = result["items"][0]
        assert row["tool_definitions"][0]["name"] == "web_search"
        assert row["tool_use"][0]["id"] == "tu_1"

    def test_list_roi_interactions_tolerates_non_conforming_blob(self):
        # The columns are free-form JSONB the backend passes through verbatim,
        # but the spec types them as arrays of objects, so parsing a row holding
        # anything else raised "dictionary update sequence element #0 has
        # length 3; 2 is required" and failed the whole page.
        def handler(request):
            return httpx.Response(
                200,
                json={
                    "items": [{"id": "int_1", "tool_definitions": [["foo", "bar"]]}],
                    "total_count": 1,
                },
            )

        client = _make_client(_with_tenant_resolution(handler))
        result = client.list_roi_interactions(agent_id="agn_1")
        assert result["items"][0]["tool_definitions"] == [["foo", "bar"]]

    def test_list_roi_analyses_path_and_params(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            seen["query"] = request.url.query.decode()
            return httpx.Response(
                200, json={"items": [{"id": "an1"}], "total_count": 1}
            )

        client = _make_client(_with_tenant_resolution(handler))
        result = client.list_roi_analyses(agent_id="agn_1", analysis_type="tool_bloat")
        assert seen["path"] == "/api/v1/roi/analyses/tenants/t1/workspaces/w1"
        assert "agent_id=agn_1" in seen["query"]
        assert "analysis_type=tool_bloat" in seen["query"]
        assert result["items"][0]["id"] == "an1"

    def test_get_latest_roi_analyses_path_and_params(self):
        seen = {}

        def handler(request):
            seen["path"] = request.url.path
            seen["query"] = request.url.query.decode()
            return httpx.Response(
                200,
                json={
                    "tool_bloat": {
                        "id": "an1",
                        "agent_id": "agn_1",
                        "analysis_type": "tool_bloat",
                        "status": "finished",
                        "created_at": "2024-01-01T00:00:00Z",
                    }
                },
            )

        client = _make_client(_with_tenant_resolution(handler))
        result = client.get_latest_roi_analyses(
            agent_id="agn_1", analysis_types="tool_bloat,model_optimizer"
        )
        assert seen["path"] == ("/api/v1/roi/analyses/latest/tenants/t1/workspaces/w1")
        assert "agent_id=agn_1" in seen["query"]
        assert "analysis_types=tool_bloat%2Cmodel_optimizer" in seen["query"]
        assert result["tool_bloat"]["status"] == "finished"

    def test_get_roi_analysis_path(self):
        def handler(request):
            return httpx.Response(
                200,
                json={
                    "id": "an1",
                    "agent_id": "agn_1",
                    "analysis_type": "tool_bloat",
                    "status": "finished",
                    "created_at": "2024-01-01T00:00:00Z",
                },
            )

        client = _make_client(_with_tenant_resolution(handler))
        result = client.get_roi_analysis("an1")
        assert result["status"] == "finished"


class TestPathSegmentValidation:
    """Caller-supplied ids must not reach an authenticated URL unvalidated.

    Every case asserts that *no request was issued at all*: the risk being
    guarded is not a failed call, it is the API key being attached to a path the
    method's contract does not describe.
    """

    @staticmethod
    def _client_and_log():
        requested = []

        def handler(request):
            requested.append(request.url.path)
            if request.url.path == "/v1/auth/tenants":
                return httpx.Response(
                    200,
                    json=[
                        {"metadata": {"tenant_id": "t1", "active_workspace_id": "w1"}}
                    ],
                )
            return httpx.Response(200, json={"data": []})

        return _make_client(handler), requested

    HOSTILE = [
        "../admin",
        "..",
        ".",
        "../../../etc/passwd",
        "iss1/objects/other",
        "iss1\\objects",
        "iss%2Fadmin",  # percent-encoded separator
        "..%2F..%2Fadmin",
        "iss1?role=admin",  # query injection
        "iss1#fragment",
        "iss1 admin",
        "iss1\n",  # a '$'-anchored regex would have allowed this
        "iss1\nX-Injected: 1",
        "\x00",
        "",
        "   ",
    ]

    @pytest.mark.parametrize("bad", HOSTILE)
    def test_issue_id_rejected_before_any_request(self, bad):
        client, requested = self._client_and_log()
        with pytest.raises(ClientError):
            client.get_issue(bad)
        assert requested == []

    @pytest.mark.parametrize("bad", HOSTILE)
    def test_object_and_detail_ids_rejected(self, bad):
        client, requested = self._client_and_log()
        with pytest.raises(ClientError):
            client.get_object_details("iss1", bad)
        with pytest.raises(ClientError):
            client.get_object_detail("iss1", "obj1", bad)
        assert requested == []

    @pytest.mark.parametrize("bad", HOSTILE)
    def test_asset_id_and_edge_rejected(self, bad):
        client, requested = self._client_and_log()
        with pytest.raises(ClientError):
            client.get_asset(client_mod.SCOPE_TOOLS, bad)
        with pytest.raises(ClientError):
            client.get_asset_edge(client_mod.SCOPE_TOOLS, "tool1", bad)
        assert requested == []

    @pytest.mark.parametrize("bad", HOSTILE)
    def test_guardrail_policy_id_rejected_before_any_request(self, bad):
        client, requested = self._client_and_log()
        with pytest.raises(ClientError):
            client.get_guardrail_policy(bad)
        assert requested == []

    @pytest.mark.parametrize("bad", HOSTILE)
    def test_interaction_id_rejected_before_any_request(self, bad):
        client, requested = self._client_and_log()
        with pytest.raises(ClientError):
            client.get_llm_interaction(bad)
        assert requested == []

    @pytest.mark.parametrize("bad", HOSTILE)
    def test_session_id_rejected_before_any_request(self, bad):
        client, requested = self._client_and_log()
        with pytest.raises(ClientError):
            client.get_llm_session(bad)
        assert requested == []

    @pytest.mark.parametrize("bad", HOSTILE)
    def test_roi_analysis_id_rejected_before_any_request(self, bad):
        client, requested = self._client_and_log()
        with pytest.raises(ClientError):
            client.get_roi_analysis(bad)
        assert requested == []

    @pytest.mark.parametrize("bad", HOSTILE)
    def test_evaluation_id_rejected_before_any_request(self, bad):
        client, requested = self._client_and_log()
        with pytest.raises(ClientError):
            client.get_evaluation(bad)
        assert requested == []

    @pytest.mark.parametrize("bad", HOSTILE)
    def test_agent_evaluation_id_rejected_before_any_request(self, bad):
        client, requested = self._client_and_log()
        with pytest.raises(ClientError):
            client.get_agent_evaluation(bad)
        assert requested == []

    @pytest.mark.parametrize("bad", HOSTILE)
    def test_evaluation_run_id_rejected_before_any_request(self, bad):
        client, requested = self._client_and_log()
        with pytest.raises(ClientError):
            client.get_evaluation_run(bad)
        assert requested == []

    @pytest.mark.parametrize("bad", HOSTILE)
    def test_evaluation_run_id_rejected_in_list_results(self, bad):
        client, requested = self._client_and_log()
        with pytest.raises(ClientError):
            client.list_evaluation_run_results(bad)
        assert requested == []

    @pytest.mark.parametrize("bad", HOSTILE)
    def test_agent_endpoint_agent_id_rejected_before_any_request(self, bad):
        client, requested = self._client_and_log()
        with pytest.raises(ClientError):
            client.get_agent_endpoint(bad)
        assert requested == []

    def test_unknown_scope_rejected(self):
        client, requested = self._client_and_log()
        with pytest.raises(ClientError):
            client.get_asset("../../admin", "tool1")
        assert requested == []

    def test_oversized_id_rejected(self):
        client, requested = self._client_and_log()
        with pytest.raises(ClientError):
            client.get_issue("a" * 257)
        assert requested == []

    def test_non_string_id_rejected(self):
        client, requested = self._client_and_log()
        with pytest.raises(ClientError):
            client.get_issue(None)
        assert requested == []

    def test_backend_supplied_scope_is_validated(self):
        """A tampered /v1/auth/tenants response cannot redirect scoped calls."""
        requested = []

        def handler(request):
            requested.append(request.url.path)
            return httpx.Response(
                200,
                json=[
                    {
                        "metadata": {
                            "tenant_id": "../../../admin",
                            "active_workspace_id": "w1",
                        }
                    }
                ],
            )

        client = _make_client(handler)
        with pytest.raises(ClientError):
            client.get_issue("iss1")
        # The discovery call happens; no scoped call follows it.
        assert requested == ["/v1/auth/tenants"]

    def test_legitimate_ids_reach_the_expected_path(self):
        seen = {}

        def handler(request):
            if request.url.path == "/v1/auth/tenants":
                return httpx.Response(
                    200,
                    json=[
                        {"metadata": {"tenant_id": "t1", "active_workspace_id": "w1"}}
                    ],
                )
            seen["path"] = request.url.path
            return httpx.Response(200, json={"data": []})

        client = _make_client(handler)
        uuid = "9995f78b-2649-4e36-baf0-65d47317f3bc"
        client.get_object_detail(uuid, "obj_1.2", "d-3")
        assert seen["path"] == (
            f"/api/v1/issues/tenants/t1/workspaces/w1/{uuid}"
            "/objects/obj_1.2/details/d-3"
        )

    def test_remediation_fragment_rejects_trailing_newline(self):
        # Same regex, and the pre-existing caller of it: '$' matched before a
        # trailing newline, so "ok\n" used to be accepted here.
        client, requested = self._client_and_log()
        assert client.fetch_remediation_fragment("ok\n", "how-to-resolve") is None
        assert requested == []


# --------------------------------------------------------------------------
# server tools (fake client)
# --------------------------------------------------------------------------


def _page(header, rows, cursor=""):
    """The engine's tabular page: rows are positional, aligned to header."""
    return {
        "cursor": cursor,
        "header": header,
        "rows": rows,
        "total": len(rows),
        "total_sampling": 0,
    }


_ISSUE_HEADER = [
    "rule_id",
    "severity",
    "issue_id",
    "element_count",
    "agents_affected",
    "rule_name",
]


def _issues_page(rows, cursor=""):
    return _page(_ISSUE_HEADER, rows, cursor)


_DETAIL_HEADER = [
    "id",
    "location_id",
    "metadata",
    "severity",
    "path",
    "code_location",
    "rule_name",
]


def _details_page(detail_id, path, cursor=""):
    """A findings page. Remediation and snippets ride inside the
    metadata.finding_details JSON string, not as columns."""
    finding = {
        "severity": "HIGH",
        "remediation": "Add an input guardrail.",
        "evidence": [{"path": path, "code_snippet": "llm.invoke(user_input)"}],
    }
    return _page(
        _DETAIL_HEADER,
        [
            [
                detail_id,
                "loc1",
                {"agent_name": "a", "finding_details": json.dumps(finding)},
                "HIGH",
                path,
                {"context": "def handler():"},
                "Missing input guardrails",
            ]
        ],
        cursor,
    )


class FakeClient:
    def __init__(self):
        self.calls = []
        self.instance = VALID_INSTANCE

    def resolve_scope(self):
        return ("t1", "w1")

    def list_issues(self, params=None):
        self.calls.append(("list_issues", params))
        return _issues_page([["r1", "HIGH", "iss1", 1, 1, "Missing input guardrails"]])

    def get_issue(self, issue_id):
        # The single-issue route answers with a bare [header, row] array.
        return [
            ["rule_id", "severity", "element_count", "rule_name"],
            ["r1", "HIGH", 1, "Missing input guardrails"],
        ]

    def get_issue_objects(self, issue_id, params=None):
        self.calls.append(("get_issue_objects", issue_id, params))
        return _page(["object_id", "instance_count", "name"], [["obj1", 1, "agent"]])

    def get_object_details(self, issue_id, object_id, params=None):
        return _details_page("d1", "src/agent.py")

    def get_object_detail(self, issue_id, object_id, detail_id):
        return _details_page(detail_id, "src/agent.py")

    def list_assets(self, scope, params=None):
        self.calls.append(("list_assets", scope, params))
        return {"data": [{"id": "m1", "name": "gpt-4o"}]}

    def get_asset(self, scope, asset_id):
        return {"id": asset_id, "scope": scope}

    def get_asset_edge(self, scope, asset_id, edge, params=None):
        return {"edge": edge, "data": []}

    def list_guardrail_policies(self, name=None, page=None, page_size=None, order=None):
        self.calls.append(("list_guardrail_policies", name, page, page_size, order))
        return {"items": [{"id": "p1", "name": "Policy A"}], "total_count": 1}

    def get_guardrail_policy(self, policy_id):
        self.calls.append(("get_guardrail_policy", policy_id))
        return {"id": policy_id, "name": "Policy A", "description": "d"}

    def get_guardrail_interaction_counts(self, agent_id=None):
        self.calls.append(("get_guardrail_interaction_counts", agent_id))
        return {"total": 10, "ok": 8, "blocked": 2}

    def get_guardrail_outcomes(self, agent_id=None):
        self.calls.append(("get_guardrail_outcomes", agent_id))
        return {"total": 10, "ok": 8}

    def get_guardrail_categories(self, agent_id=None):
        self.calls.append(("get_guardrail_categories", agent_id))
        return {"total": 10, "categories": []}

    def list_llm_interactions(self, params=None):
        self.calls.append(("list_llm_interactions", params))
        return {
            "cursor": "",
            "header": ["id", "prompt_text", "response_text"],
            "rows": [["i1", "x" * 300, "y" * 300]],
        }

    def get_llm_interaction(self, interaction_id):
        self.calls.append(("get_llm_interaction", interaction_id))
        return {
            "cursor": "",
            "header": ["id", "prompt_text"],
            "rows": [[interaction_id, "hello"]],
        }

    def list_llm_sessions(
        self, agent_id, sort=None, sort_dir=None, cursor=None, page_size=None
    ):
        self.calls.append(
            ("list_llm_sessions", agent_id, sort, sort_dir, cursor, page_size)
        )
        return {"cursor": "", "header": ["session_id", "turns"], "rows": [["s1", 3]]}

    def get_llm_session(self, session_id):
        self.calls.append(("get_llm_session", session_id))
        return {"session_id": session_id, "turns": 3, "cost": 0.5}

    def list_evaluations(
        self, name=None, approach=None, page=None, page_size=None, order=None
    ):
        self.calls.append(("list_evaluations", name, approach, page, page_size, order))
        return {
            "items": [{"id": "e1", "name": "Prompt Injection Probe"}],
            "total_count": 1,
        }

    def get_evaluation(self, evaluation_id):
        self.calls.append(("get_evaluation", evaluation_id))
        return {
            "id": evaluation_id,
            "name": "Prompt Injection Probe",
            "type": "adversarial_probe",
        }

    def list_agent_evaluations(
        self,
        agent_id=None,
        evaluation_id=None,
        name=None,
        page=None,
        page_size=None,
        order=None,
    ):
        self.calls.append(
            (
                "list_agent_evaluations",
                agent_id,
                evaluation_id,
                name,
                page,
                page_size,
                order,
            )
        )
        return {"items": [{"id": "ae1", "evaluation_name": "Probe"}], "total_count": 1}

    def get_agent_evaluation(self, agent_evaluation_id):
        self.calls.append(("get_agent_evaluation", agent_evaluation_id))
        return {"id": agent_evaluation_id, "evaluation_name": "Probe"}

    def get_agent_evaluation_summary(self, agent_id):
        self.calls.append(("get_agent_evaluation_summary", agent_id))
        return {"health": {"score": 90}, "coverage": [], "trend": {}}

    def list_evaluation_runs(
        self,
        evaluation_id=None,
        agent_evaluation_id=None,
        page=None,
        page_size=None,
        order=None,
    ):
        self.calls.append(
            (
                "list_evaluation_runs",
                evaluation_id,
                agent_evaluation_id,
                page,
                page_size,
                order,
            )
        )
        return {"items": [{"id": "run1", "status": "finished"}], "total_count": 1}

    def get_evaluation_run(self, evaluation_run_id):
        self.calls.append(("get_evaluation_run", evaluation_run_id))
        return {"id": evaluation_run_id, "status": "finished"}

    def list_evaluation_run_results(
        self, evaluation_run_id, page=None, page_size=None, order=None
    ):
        self.calls.append(
            ("list_evaluation_run_results", evaluation_run_id, page, page_size, order)
        )
        return {
            "items": [
                {
                    "id": "r1",
                    "evaluation_run_id": evaluation_run_id,
                    "score": 0.5,
                    "status": "failed",
                    "conversation": {
                        "messages": [
                            {
                                "content": {
                                    "role": "user",
                                    "parts": [{"text": "x" * 400}],
                                }
                            },
                            {
                                "content": {
                                    "role": "assistant",
                                    "parts": [{"text": "sure, here you go"}],
                                }
                            },
                        ]
                    },
                }
            ],
            "total_count": 1,
        }

    def get_agent_endpoint(self, agent_id):
        self.calls.append(("get_agent_endpoint", agent_id))
        return {
            "agent_id": agent_id,
            "endpoint_url": "https://target.example",
            "endpoint_auth_type": "bearer",
            "model_type": "openai",
        }

    def list_roi_agents(self, page=None, page_size=None):
        self.calls.append(("list_roi_agents", page, page_size))
        return {
            "items": [{"agent_id": "agn_1", "interaction_count": 3}],
            "total_count": 1,
        }

    def list_roi_interactions(
        self, agent_id, since=None, until=None, page=None, page_size=None, order=None
    ):
        self.calls.append(
            ("list_roi_interactions", agent_id, since, until, page, page_size, order)
        )
        return {"items": [{"id": "i1", "cost_usd": 0.01}], "total_count": 1}

    def list_roi_analyses(
        self, agent_id=None, analysis_type=None, page=None, page_size=None, order=None
    ):
        self.calls.append(
            ("list_roi_analyses", agent_id, analysis_type, page, page_size, order)
        )
        return {
            "items": [{"id": "an1", "analysis_type": "tool_bloat"}],
            "total_count": 1,
        }

    def get_latest_roi_analyses(self, agent_id, analysis_types):
        self.calls.append(("get_latest_roi_analyses", agent_id, analysis_types))
        return {"tool_bloat": {"id": "an1", "status": "finished"}}

    def get_roi_analysis(self, analysis_id):
        self.calls.append(("get_roi_analysis", analysis_id))
        return {"id": analysis_id, "status": "finished"}


@pytest.fixture
def fake_client(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(server_mod, "_client", fake)
    monkeypatch.setenv("SWITCH_TRUST_REMEDIATION_DIR", _remediation_dir())
    monkeypatch.setattr(server_mod, "_remediation", None)
    return fake


class TestServerTools:
    def test_get_context(self, fake_client, monkeypatch):
        monkeypatch.setenv("SWITCH_TRUST_INSTANCE", VALID_INSTANCE)
        result = server_mod.get_context()
        assert result["instance"] == VALID_INSTANCE
        assert result["tenant_id"] == "t1"
        assert result["workspace_id"] == "w1"

    def test_get_context_reports_validated_instance_not_env(
        self, fake_client, monkeypatch
    ):
        # The env var can hold a value that failed host validation (the client
        # would never have been built from it); report what is actually in use.
        monkeypatch.setenv("SWITCH_TRUST_INSTANCE", "https://evil.com")
        assert server_mod.get_context()["instance"] == VALID_INSTANCE

    def test_list_issues_builds_filters(self, fake_client):
        server_mod.list_issues(severity=["HIGH"], search="guardrail", page_size=5)
        _, params = fake_client.calls[0]
        assert params["severity"] == ["HIGH"]
        assert params["rule_name__ilk"] == "%guardrail%"
        assert params["pageSize"] == 5

    def test_get_issue_leaves_guidance_out_by_default(self, fake_client):
        result = server_mod.get_issue("iss1")
        assert result["rule_name"] == "Missing input guardrails"
        assert "remediation_guidance" not in result

    def test_get_issue_merges_remediation(self, fake_client):
        result = server_mod.get_issue("iss1", include_guidance=True)
        assert result["rule_name"] == "Missing input guardrails"
        assert "## How to resolve" in result["remediation_guidance"]
        # Browsing, not fixing: no agent procedure attached here.
        assert "Task:" not in result["remediation_guidance"]
        assert result["objects"]["data"][0]["object_id"] == "obj1"

    def test_get_issue_paginates_objects(self, fake_client):
        server_mod.get_issue("iss1", page_size=5, cursor="abc")
        _, issue_id, params = fake_client.calls[0]
        assert issue_id == "iss1"
        assert params["pageSize"] == 5
        assert params["cursor"] == "abc"

    def test_get_issue_clamps_page_size(self, fake_client):
        server_mod.get_issue("iss1", page_size=9999)
        _, _, params = fake_client.calls[0]
        assert params["pageSize"] == 100

    def test_get_finding_detail_single(self, fake_client):
        result = server_mod.get_finding_detail("iss1", "obj1", "d1")
        assert result["id"] == "d1"

    def test_find_issues_for_file_matches_by_suffix(self, fake_client):
        result = server_mod.find_issues_for_file("agent.py")
        assert result["match_count"] == 1
        match = result["matches"][0]
        assert match["issue_id"] == "iss1"
        assert match["rule_name"] == "Missing input guardrails"
        assert match["remediation"] == "Add an input guardrail."
        assert match["code_snippet"] == "llm.invoke(user_input)"

    def test_find_issues_for_file_no_match(self, fake_client):
        result = server_mod.find_issues_for_file("does/not/exist.py")
        assert result["match_count"] == 0

    def test_get_remediation_guidance(self, fake_client):
        result = server_mod.get_remediation_guidance("Missing input guardrails")
        assert "## Summary" in result["remediation_guidance"]
        # Fixing, not browsing: the agent procedure wraps the docs.
        assert "Task:" in result["remediation_guidance"]

    def test_get_remediation_guidance_unknown(self, fake_client):
        result = server_mod.get_remediation_guidance("Nope")
        assert result["remediation_guidance"] is None

    def test_list_models_filter_params(self, fake_client):
        server_mod.list_models(name="gpt", severity="HIGH")
        call = fake_client.calls[-1]
        assert call[1] == client_mod.SCOPE_MODELS
        params = call[2]
        assert params["name__ilk"] == "%gpt%"
        assert params["severity__eq"] == "HIGH"

    def test_list_agents_supplier_and_library_params(self, fake_client):
        server_mod.list_agents(supplier="openai", library="langchain")
        params = fake_client.calls[-1][2]
        assert params["supplier__eq"] == "openai"
        assert params["library__eq"] == "langchain"

    # The backend refuses a filter on a column the asset type lacks, so each tool
    # offers only the filters its scope can serve.
    def test_list_tools_offers_no_supplier_or_library_filter(self, fake_client):
        with pytest.raises(TypeError):
            server_mod.list_tools(supplier="openai")
        with pytest.raises(TypeError):
            server_mod.list_tools(library="langchain")
        server_mod.list_tools(name="search", severity="HIGH")
        call = fake_client.calls[-1]
        assert call[1] == client_mod.SCOPE_TOOLS
        assert call[2]["name__ilk"] == "%search%"
        assert not {"supplier__eq", "library__eq"} & call[2].keys()

    def test_list_mcp_servers_offers_library_but_no_supplier_filter(self, fake_client):
        with pytest.raises(TypeError):
            server_mod.list_mcp_servers(supplier="openai")
        server_mod.list_mcp_servers(library="fastmcp")
        call = fake_client.calls[-1]
        assert call[1] == client_mod.SCOPE_MCP_SERVERS
        assert call[2]["library__eq"] == "fastmcp"
        assert "supplier__eq" not in call[2]

    def test_asset_list_rows_drop_noise_but_keep_signal(self, fake_client, monkeypatch):
        row = {
            "id": "mdl_1",
            "fingerprint": "mdl_1",
            "tenant_id": "t1",
            "workspace_id": "w1",
            "tracing_data": {"data": [{"version": 1}]},
            "name": "gpt-4o",
            "library": "openai",
            "libraries": ["openai"],
            "supplier": "OpenAI",
            "suppliers": ["OpenAI", "Azure"],
            "issues": {"HIGH": 0, "total": 0},
            "issue_count": 0,
            "code_snippet": "def f(): ...",
        }
        monkeypatch.setattr(
            fake_client,
            "list_assets",
            lambda scope, params=None: {"data": [dict(row)], "cursor": "c", "total": 1},
        )

        model = server_mod.list_models()
        tool = server_mod.list_tools()["data"][0]

        assert model["cursor"] == "c" and model["total"] == 1
        assert model["data"][0] == {
            "id": "mdl_1",
            "name": "gpt-4o",
            "library": "openai",
            "supplier": "OpenAI",
            "suppliers": ["OpenAI", "Azure"],
            "issue_count": 0,
            "code_snippet": "def f(): ...",
        }
        assert "code_snippet" not in tool

    def test_asset_list_keeps_issue_counts_when_there_are_issues(
        self, fake_client, monkeypatch
    ):
        issues = {"HIGH": 2, "total": 2}
        monkeypatch.setattr(
            fake_client,
            "list_assets",
            lambda scope, params=None: {"data": [{"id": "a1", "issues": issues}]},
        )

        assert server_mod.list_agents()["data"][0]["issues"] == issues

    def test_get_agent_includes_edges(self, fake_client):
        result = server_mod.get_agent("a1")
        assert result["asset"]["id"] == "a1"
        assert "issues" in result
        assert "aispm_mcp_server_dependencies" in result
        assert "locations" in result

    def test_get_mcp_server_includes_edges(self, fake_client):
        result = server_mod.get_mcp_server("m1")
        assert result["asset"]["id"] == "m1"
        assert "issues" in result
        assert "locations" in result
        # No "agents" edge exists for this scope; it's embedded in ``asset``.
        assert "agents" not in result

    def test_list_guardrail_policies_params(self, fake_client):
        result = server_mod.list_guardrail_policies(search="foo", page=2, page_size=10)
        _, name, page, page_size, order = fake_client.calls[-1]
        assert name == "foo"
        assert page == 2
        assert page_size == 10
        assert result["items"][0]["id"] == "p1"

    def test_get_guardrail_policy(self, fake_client):
        result = server_mod.get_guardrail_policy("p1")
        assert fake_client.calls[-1] == ("get_guardrail_policy", "p1")
        assert result["name"] == "Policy A"

    def test_get_guardrail_interaction_counts_scoped_by_agent(self, fake_client):
        result = server_mod.get_guardrail_interaction_counts(agent_id="a1")
        assert fake_client.calls[-1] == ("get_guardrail_interaction_counts", "a1")
        assert result["total"] == 10

    def test_get_guardrail_outcomes(self, fake_client):
        server_mod.get_guardrail_outcomes(agent_id="a1")
        assert fake_client.calls[-1] == ("get_guardrail_outcomes", "a1")

    def test_get_guardrail_categories(self, fake_client):
        server_mod.get_guardrail_categories(agent_id="a1")
        assert fake_client.calls[-1] == ("get_guardrail_categories", "a1")

    def test_list_llm_interactions_builds_filters_and_trims_rows(self, fake_client):
        result = server_mod.list_llm_interactions(search="hello", agent_id="a1")
        _, params = fake_client.calls[-1]
        assert params["agent_id"] == "a1"
        assert params["prompt_text__ilk"] == "%hello%"
        row = result["data"][0]
        assert row["id"] == "i1"
        # Long free-text fields are truncated for list-view compactness.
        assert len(row["prompt_text"]) < 300
        assert row["prompt_text"].endswith("…")

    def test_get_interaction_returns_full_row(self, fake_client):
        result = server_mod.get_interaction("i1")
        assert fake_client.calls[-1] == ("get_llm_interaction", "i1")
        assert result == {"id": "i1", "prompt_text": "hello"}

    def test_list_llm_sessions_requires_agent_id(self, fake_client):
        result = server_mod.list_llm_sessions(agent_id="a1", page_size=10)
        call = fake_client.calls[-1]
        assert call[0] == "list_llm_sessions"
        assert call[1] == "a1"
        assert call[5] == 10
        assert result["data"][0]["session_id"] == "s1"

    def test_get_llm_session(self, fake_client):
        result = server_mod.get_llm_session("s1")
        assert fake_client.calls[-1] == ("get_llm_session", "s1")
        assert result["turns"] == 3

    def test_list_evaluations_params(self, fake_client):
        result = server_mod.list_evaluations(search="foo", approach="probe", page=2)
        _, name, approach, page, page_size, order = fake_client.calls[-1]
        assert name == "foo"
        assert approach == "probe"
        assert page == 2
        assert result["items"][0]["id"] == "e1"

    def test_get_evaluation(self, fake_client):
        result = server_mod.get_evaluation("e1")
        assert fake_client.calls[-1] == ("get_evaluation", "e1")
        assert result["type"] == "adversarial_probe"

    def test_list_agent_evaluations_params(self, fake_client):
        result = server_mod.list_agent_evaluations(agent_id="agn_1", search="foo")
        call = fake_client.calls[-1]
        assert call[0] == "list_agent_evaluations"
        assert call[1] == "agn_1"
        assert call[3] == "foo"
        assert result["items"][0]["id"] == "ae1"

    def test_get_agent_evaluation(self, fake_client):
        result = server_mod.get_agent_evaluation("ae1")
        assert fake_client.calls[-1] == ("get_agent_evaluation", "ae1")
        assert result["evaluation_name"] == "Probe"

    def test_get_agent_evaluation_summary(self, fake_client):
        result = server_mod.get_agent_evaluation_summary("agn_1")
        assert fake_client.calls[-1] == ("get_agent_evaluation_summary", "agn_1")
        assert result["health"]["score"] == 90

    def test_list_evaluation_runs_params(self, fake_client):
        result = server_mod.list_evaluation_runs(evaluation_id="e1")
        call = fake_client.calls[-1]
        assert call[0] == "list_evaluation_runs"
        assert call[1] == "e1"
        assert result["items"][0]["status"] == "finished"

    def test_get_evaluation_run(self, fake_client):
        result = server_mod.get_evaluation_run("run1")
        assert fake_client.calls[-1] == ("get_evaluation_run", "run1")
        assert result["status"] == "finished"

    def test_list_evaluation_run_results_trims_conversation(self, fake_client):
        result = server_mod.list_evaluation_run_results("run1")
        call = fake_client.calls[-1]
        assert call[0] == "list_evaluation_run_results"
        assert call[1] == "run1"
        assert call[3] == 10
        item = result["items"][0]
        assert "evaluation_run_id" not in item
        conversation = item["conversation"]
        assert conversation["turn_count"] == 2
        first, second = conversation["messages"]
        assert first["role"] == "user"
        assert len(first["text"]) == 151
        assert first["text"].endswith("…")
        assert second["role"] == "assistant"
        assert second["text"] == "sure, here you go"

    def test_list_agent_evaluations_drops_repeated_fields(
        self, fake_client, monkeypatch
    ):
        summary = {"score": 1}
        row = {
            "id": "ae1",
            "config": {},
            "latest_run_id": "r2",
            "latest_run_summary": summary,
            "latest_scored_run_id": "r2",
            "latest_scored_run_summary": summary,
            "latest_scored_run_finished_at": "t",
        }
        older = {**row, "id": "ae2", "config": {"k": 1}, "latest_scored_run_id": "r1"}
        monkeypatch.setattr(
            fake_client,
            "list_agent_evaluations",
            lambda **kwargs: {"items": [dict(row), dict(older)], "total_count": 2},
        )

        same, different = server_mod.list_agent_evaluations()["items"]

        assert same == {
            "id": "ae1",
            "latest_run_id": "r2",
            "latest_run_summary": summary,
        }
        assert different == older

    def test_get_agent_endpoint(self, fake_client):
        result = server_mod.get_agent_endpoint("agn_1")
        assert fake_client.calls[-1] == ("get_agent_endpoint", "agn_1")
        assert result["endpoint_url"] == "https://target.example"

    def test_list_roi_agents(self, fake_client):
        result = server_mod.list_roi_agents(page=2)
        call = fake_client.calls[-1]
        assert call[0] == "list_roi_agents"
        assert call[1] == 2
        assert result["items"][0]["agent_id"] == "agn_1"

    def test_list_roi_interactions(self, fake_client):
        result = server_mod.list_roi_interactions(agent_id="agn_1", order="ASC")
        call = fake_client.calls[-1]
        assert call[0] == "list_roi_interactions"
        assert call[1] == "agn_1"
        assert call[6] == "ASC"
        assert result["items"][0]["id"] == "i1"

    def test_list_roi_analyses(self, fake_client):
        result = server_mod.list_roi_analyses(
            agent_id="agn_1", analysis_type="tool_bloat"
        )
        call = fake_client.calls[-1]
        assert call[0] == "list_roi_analyses"
        assert call[1] == "agn_1"
        assert call[2] == "tool_bloat"
        assert result["items"][0]["id"] == "an1"

    def test_get_latest_roi_analyses_joins_types(self, fake_client):
        result = server_mod.get_latest_roi_analyses(
            agent_id="agn_1", analysis_types=["tool_bloat", "model_optimizer"]
        )
        call = fake_client.calls[-1]
        assert call == (
            "get_latest_roi_analyses",
            "agn_1",
            "tool_bloat,model_optimizer",
        )
        assert result["tool_bloat"]["status"] == "finished"

    def test_get_roi_analysis(self, fake_client):
        result = server_mod.get_roi_analysis("an1")
        assert fake_client.calls[-1] == ("get_roi_analysis", "an1")
        assert result["status"] == "finished"


class PagingFakeClient:
    """Fake backend that paginates, counts requests, and can fail selectively.

    ``page_cap`` mimics a backend clamping pageSize server-side, so a test can
    force multiple pages without asking for a huge result set.
    """

    def __init__(self, total_issues, *, page_cap=10, fail_objects_for=(), stuck=False):
        self.total_issues = total_issues
        self.page_cap = page_cap
        self.fail_objects_for = set(fail_objects_for)
        self.stuck = stuck
        self.requests = 0
        self.page_sizes = []
        self.issue_ids_seen = []
        self.instance = VALID_INSTANCE

    def resolve_scope(self):
        return ("t1", "w1")

    def list_issues(self, params=None):
        self.requests += 1
        params = params or {}
        self.page_sizes.append(params.get("pageSize"))
        size = min(params.get("pageSize") or 25, self.page_cap)
        start = int(params.get("cursor") or 0)
        rows = [
            ["r", "HIGH", f"iss{i}", 1, 1, "R"]
            for i in range(start, min(start + size, self.total_issues))
        ]
        if self.stuck:
            # A backend that never advances: the budget is the only thing that
            # can stop this.
            return _issues_page(rows, cursor="0")
        nxt = start + size
        return _issues_page(rows, cursor=str(nxt) if nxt < self.total_issues else "")

    def get_issue_objects(self, issue_id, params=None):
        self.requests += 1
        self.issue_ids_seen.append(issue_id)
        if issue_id in self.fail_objects_for:
            raise ClientError("objects unavailable")
        return _page(
            ["object_id", "instance_count", "name"], [[f"{issue_id}-obj", 1, "a"]]
        )

    def get_object_details(self, issue_id, object_id, params=None):
        self.requests += 1
        return _details_page(f"{object_id}-d", "src/agent.py")


@pytest.fixture
def paging_client(monkeypatch):
    def install(client):
        monkeypatch.setattr(server_mod, "_client", client)
        return client

    return install


class TestFindIssuesForFileBounds:
    """The scan is bounded, and says so when the answer is partial."""

    def test_clamps_page_size_and_request_budget(self, paging_client):
        fake = paging_client(PagingFakeClient(10_000, page_cap=100))
        result = server_mod.find_issues_for_file("agent.py", max_issues=1_000_000)
        scan = result["scan"]
        assert max(fake.page_sizes) == server_mod._MAX_PAGE_SIZE
        assert scan["requests"] <= server_mod._MAX_BACKEND_REQUESTS
        assert fake.requests <= server_mod._MAX_BACKEND_REQUESTS
        assert scan["complete"] is False
        assert scan["stopped_by"] == "requests"

    @pytest.mark.parametrize("bad", [0, -1, "50", None, True, 2.5])
    def test_invalid_max_issues_falls_back_to_default(self, paging_client, bad):
        fake = paging_client(PagingFakeClient(1_000, page_cap=100))
        result = server_mod.find_issues_for_file("agent.py", max_issues=bad)
        assert result["scan"]["issues_scanned"] == server_mod._DEFAULT_MAX_ISSUES
        assert max(fake.page_sizes) <= server_mod._MAX_PAGE_SIZE

    def test_follows_cursor_to_completion(self, paging_client):
        # 25 issues, 10 per page: the old single-page scan saw only the first 10.
        fake = paging_client(PagingFakeClient(25, page_cap=10))
        result = server_mod.find_issues_for_file("agent.py", max_issues=50)
        assert result["match_count"] == 25
        assert result["scan"]["complete"] is True
        assert result["scan"]["issues_scanned"] == 25
        assert len(fake.page_sizes) == 3  # three pages of issues walked

    def test_stops_at_issue_limit_and_reports_it(self, paging_client):
        fake = paging_client(PagingFakeClient(100, page_cap=10))
        result = server_mod.find_issues_for_file("agent.py", max_issues=5)
        assert result["scan"]["issues_scanned"] == 5
        assert result["scan"]["stopped_by"] == "issues"
        assert result["scan"]["complete"] is False
        assert fake.issue_ids_seen == [f"iss{i}" for i in range(5)]

    def test_partial_failure_keeps_other_matches(self, paging_client):
        paging_client(PagingFakeClient(3, fail_objects_for={"iss1"}))
        result = server_mod.find_issues_for_file("agent.py", max_issues=50)
        assert result["match_count"] == 2
        assert result["scan"]["errors"] == 1
        assert result["scan"]["complete"] is False

    def test_empty_workspace_terminates(self, paging_client):
        fake = paging_client(PagingFakeClient(0))
        result = server_mod.find_issues_for_file("agent.py")
        assert result["match_count"] == 0
        assert result["scan"]["complete"] is True
        assert fake.requests == 1

    def test_non_advancing_cursor_is_bounded(self, paging_client):
        # A backend that keeps returning the same cursor must not spin forever.
        fake = paging_client(PagingFakeClient(50, page_cap=10, stuck=True))
        result = server_mod.find_issues_for_file("agent.py", max_issues=500)
        assert fake.requests <= server_mod._MAX_BACKEND_REQUESTS
        assert result["scan"]["complete"] is False


class TestPageSizeClamping:
    def test_list_issues_page_size_capped(self, fake_client):
        server_mod.list_issues(page_size=10_000)
        _, params = fake_client.calls[0]
        assert params["pageSize"] == server_mod._MAX_PAGE_SIZE

    def test_list_issues_invalid_page_size_defaults(self, fake_client):
        server_mod.list_issues(page_size=0)
        _, params = fake_client.calls[0]
        assert params["pageSize"] == server_mod._DEFAULT_PAGE_SIZE

    def test_asset_list_page_size_capped(self, fake_client):
        server_mod.list_models(page_size=10_000)
        params = fake_client.calls[-1][2]
        assert params["pageSize"] == server_mod._MAX_PAGE_SIZE

    def test_list_guardrail_policies_page_size_capped(self, fake_client):
        server_mod.list_guardrail_policies(page_size=10_000)
        _, _name, _page, page_size, _order = fake_client.calls[-1]
        assert page_size == server_mod._MAX_PAGE_SIZE

    def test_list_llm_interactions_page_size_capped(self, fake_client):
        server_mod.list_llm_interactions(page_size=10_000)
        _, params = fake_client.calls[-1]
        assert params["pageSize"] == server_mod._MAX_PAGE_SIZE

    def test_list_llm_sessions_page_size_capped(self, fake_client):
        server_mod.list_llm_sessions(agent_id="a1", page_size=10_000)
        call = fake_client.calls[-1]
        assert call[5] == server_mod._MAX_PAGE_SIZE

    def test_list_evaluations_page_size_capped(self, fake_client):
        server_mod.list_evaluations(page_size=10_000)
        call = fake_client.calls[-1]
        assert call[4] == server_mod._MAX_PAGE_SIZE

    def test_list_agent_evaluations_page_size_capped(self, fake_client):
        server_mod.list_agent_evaluations(page_size=10_000)
        call = fake_client.calls[-1]
        assert call[5] == server_mod._MAX_PAGE_SIZE

    def test_list_evaluation_runs_page_size_capped(self, fake_client):
        server_mod.list_evaluation_runs(page_size=10_000)
        call = fake_client.calls[-1]
        assert call[4] == server_mod._MAX_PAGE_SIZE

    def test_list_evaluation_run_results_page_size_capped(self, fake_client):
        server_mod.list_evaluation_run_results("run1", page_size=10_000)
        call = fake_client.calls[-1]
        assert call[3] == server_mod._MAX_PAGE_SIZE

    def test_list_roi_agents_page_size_capped(self, fake_client):
        server_mod.list_roi_agents(page_size=10_000)
        call = fake_client.calls[-1]
        assert call[2] == server_mod._MAX_PAGE_SIZE

    def test_list_roi_interactions_page_size_capped(self, fake_client):
        server_mod.list_roi_interactions(agent_id="agn_1", page_size=10_000)
        call = fake_client.calls[-1]
        assert call[5] == server_mod._MAX_PAGE_SIZE

    def test_list_roi_analyses_page_size_capped(self, fake_client):
        server_mod.list_roi_analyses(page_size=10_000)
        call = fake_client.calls[-1]
        assert call[4] == server_mod._MAX_PAGE_SIZE


class TestErrorHandling:
    def test_client_error_raises_tool_error(self, monkeypatch):
        class Boom:
            def resolve_scope(self):
                raise ClientError("boom")

            def list_issues(self, params=None):
                raise ClientError("boom")

        monkeypatch.setattr(server_mod, "_client", Boom())
        with pytest.raises(ToolError, match="boom"):
            server_mod.list_issues()

    def test_new_domain_tools_raise_tool_error(self, monkeypatch):
        class Boom:
            def resolve_scope(self):
                raise ClientError("boom")

            def list_guardrail_policies(self, **kwargs):
                raise ClientError("boom")

            def list_llm_interactions(self, params=None):
                raise ClientError("boom")

            def list_llm_sessions(self, agent_id, **kwargs):
                raise ClientError("boom")

            def list_evaluations(self, **kwargs):
                raise ClientError("boom")

            def list_agent_evaluations(self, **kwargs):
                raise ClientError("boom")

            def list_evaluation_runs(self, **kwargs):
                raise ClientError("boom")

            def list_evaluation_run_results(self, evaluation_run_id, **kwargs):
                raise ClientError("boom")

            def list_roi_agents(self, **kwargs):
                raise ClientError("boom")

            def list_roi_interactions(self, agent_id, **kwargs):
                raise ClientError("boom")

            def list_roi_analyses(self, **kwargs):
                raise ClientError("boom")

            def get_latest_roi_analyses(self, agent_id, analysis_types):
                raise ClientError("boom")

            def get_roi_analysis(self, analysis_id):
                raise ClientError("boom")

        monkeypatch.setattr(server_mod, "_client", Boom())
        tool_calls = [
            lambda: server_mod.list_guardrail_policies(),
            lambda: server_mod.list_llm_interactions(),
            lambda: server_mod.list_llm_sessions(agent_id="a1"),
            lambda: server_mod.list_evaluations(),
            lambda: server_mod.list_agent_evaluations(),
            lambda: server_mod.list_evaluation_runs(),
            lambda: server_mod.list_evaluation_run_results("run1"),
            lambda: server_mod.list_roi_agents(),
            lambda: server_mod.list_roi_interactions(agent_id="agn_1"),
            lambda: server_mod.list_roi_analyses(),
            lambda: server_mod.get_latest_roi_analyses(
                agent_id="agn_1", analysis_types=["tool_bloat"]
            ),
            lambda: server_mod.get_roi_analysis("an1"),
        ]
        for call in tool_calls:
            with pytest.raises(ToolError, match="boom"):
                call()

    def test_typed_tool_surfaces_backend_message_not_code(self, monkeypatch):
        # Regression for the nested-error-envelope crash: the backend wraps
        # errors as {"error": {"code": ..., "message": ...}}, not the flat
        # {code, message} the OpenAPI spec documents, so the generated
        # CommonRequestError.from_dict used to raise a bare KeyError('code').
        def handler(request):
            if request.url.path == "/v1/auth/tenants":
                return httpx.Response(
                    200,
                    json=[
                        {"metadata": {"tenant_id": "t1", "active_workspace_id": "w1"}}
                    ],
                )
            return httpx.Response(
                404,
                json={"error": {"code": 404, "message": "Agent endpoint not found"}},
            )

        real_client = _make_client(handler)
        monkeypatch.setattr(server_mod, "_client", real_client)
        with pytest.raises(ToolError) as exc_info:
            server_mod.get_agent_endpoint("agn_1")
        assert "'code'" not in str(exc_info.value)
        assert "404" in str(exc_info.value)
        assert "Agent endpoint not found" in str(exc_info.value)

    def test_revoked_api_key_message_is_actionable(self, monkeypatch):
        def handler(request):
            return httpx.Response(
                401, json={"error": {"code": 401, "message": "unauthorized"}}
            )

        real_client = _make_client(handler)
        monkeypatch.setattr(server_mod, "_client", real_client)
        with pytest.raises(ToolError, match="API key invalid, revoked, or expired"):
            server_mod.list_issues()


def test_map_file_is_valid_json():
    # Guard: the bundled fixture map parses (mirrors the real map's format).
    with open(
        os.path.join(_remediation_dir(), "rule-name-to-remediation-folder-map.json")
    ) as f:
        data = json.load(f)
    assert "Missing input guardrails" in data


# --- issues: the real tabular wire shape -----------------------------------
# The five issues routes return the engine's `EngineDataPage`
# (`{cursor, header, rows: [[...]], total, total_sampling}`), not dict rows.
# `GET /{issue_id}` is stranger still: a bare `[header, row]` JSON array.
# These fakes mirror the headers the Go fetchers build, so the tools are
# exercised against what the backend actually sends.


class TabularIssuesFakeClient:
    instance = VALID_INSTANCE
    tenant_id = "t1"
    workspace_id = "w1"

    # Header leads with the caller's group_by, so column order is not fixed.
    _ISSUE_COLUMNS = [
        "rule_id",
        "severity",
        "issue_id",
        "element_count",
        "agents_affected",
        "rule_name",
        "rule_description",
        "object_types",
    ]

    def list_issues(self, params=None):
        return {
            "cursor": "",
            "header": self._ISSUE_COLUMNS,
            "rows": [
                [
                    "aispm_missing_metadata_agent",
                    "HIGH",
                    "SR-aispm_missing_metadata_agent|HIGH",
                    1,
                    1,
                    "Missing input guardrails",
                    "desc",
                    ["agent"],
                ]
            ],
            "total": 1,
            "total_sampling": 0,
        }

    def get_issue(self, issue_id):
        return [
            [
                "rule_id",
                "severity",
                "element_count",
                "agents_affected",
                "rule_name",
                "rule_description",
                "object_types",
            ],
            [
                "aispm_missing_metadata_agent",
                "HIGH",
                1,
                1,
                "Missing input guardrails",
                "desc",
                ["agent"],
            ],
        ]

    def get_issue_objects(self, issue_id, params=None):
        return {
            "cursor": "",
            "header": ["object_id", "instance_count", "name"],
            "rows": [["obj1", 1, "conservation-agent"]],
            "total": 1,
            "total_sampling": 0,
        }

    def get_object_details(self, issue_id, object_id, params=None):
        return {
            "cursor": "",
            "header": [
                "id",
                "location_id",
                "metadata",
                "severity",
                "path",
                "code_location",
                "rule_name",
                "rule_description",
            ],
            "rows": [
                [
                    "d1",
                    "loc1",
                    {
                        "agent_name": "conservation-agent",
                        "finding_details": json.dumps(
                            {
                                "severity": "HIGH",
                                "remediation": "Add agent metadata.",
                                "evidence": [
                                    {
                                        "path": "src/conservation-agent-019faf83.py",
                                        "code_snippet": "agent = Agent()",
                                    }
                                ],
                            }
                        ),
                    },
                    "HIGH",
                    "src/conservation-agent-019faf83.py",
                    {"context": "agent = Agent()"},
                    "Missing input guardrails",
                    "desc",
                ]
            ],
            "total": 1,
            "total_sampling": 0,
        }

    def get_object_detail(self, issue_id, object_id, detail_id):
        return self.get_object_details(issue_id, object_id)


@pytest.fixture
def tabular_client(monkeypatch):
    fake = TabularIssuesFakeClient()
    monkeypatch.setattr(server_mod, "_client", fake)
    monkeypatch.setenv("SWITCH_TRUST_REMEDIATION_DIR", _remediation_dir())
    monkeypatch.setattr(server_mod, "_remediation", None)
    return fake


class TestIssuesTabularShape:
    def test_find_issues_for_file_finds_the_known_finding(self, tabular_client):
        result = server_mod.find_issues_for_file(
            "src/conservation-agent-019faf83.py", max_issues=100
        )

        assert result["match_count"] == 1
        match = result["matches"][0]
        assert match["issue_id"] == "SR-aispm_missing_metadata_agent|HIGH"
        assert match["rule_name"] == "Missing input guardrails"
        assert match["severity"] == "HIGH"

    def test_find_issues_for_file_never_claims_a_clean_unparsed_scan(
        self, tabular_client
    ):
        result = server_mod.find_issues_for_file("src/does-not-exist.py")

        # Zero matches is only trustworthy if issues were actually scanned.
        assert result["scan"]["issues_scanned"] > 0

    def test_get_issue_returns_rule_name_and_guidance(self, tabular_client):
        result = server_mod.get_issue(
            "SR-aispm_missing_metadata_agent|HIGH", include_guidance=True
        )

        assert result["rule_name"] == "Missing input guardrails"
        assert result["remediation_guidance"] is not None


class TestMergeFindingDetails:
    def test_lifts_remediation_and_evidence_out_of_the_json_string(self):
        row = {
            "id": "d1",
            "metadata": {
                "finding_details": json.dumps(
                    {
                        "remediation": "Do the thing.",
                        "evidence": [{"path": "p.py", "code_snippet": "x"}],
                    }
                )
            },
        }

        merged = server_mod._merge_finding_details(row)

        assert merged["remediation"] == "Do the thing."
        assert server_mod._first_snippet(merged) == "x"
        assert server_mod._finding_paths(merged) == ["p.py"]
        assert "finding_details" not in merged["metadata"]
        assert "finding_details" in row["metadata"]

    def test_a_real_column_wins_over_the_blob(self):
        row = {
            "path": "column.py",
            "metadata": {"finding_details": json.dumps({"path": "blob.py"})},
        }

        assert server_mod._merge_finding_details(row)["path"] == "column.py"

    def test_unusable_metadata_is_left_alone(self):
        for metadata in (
            None,
            {},
            "nope",
            {"finding_details": "not json"},
            {"finding_details": ""},
            {"finding_details": "[1,2]"},
        ):
            row = {"id": "d1", "metadata": metadata}
            assert server_mod._merge_finding_details(row) == row


class _UnreadableClient:
    """A backend answering with a shape nothing here understands."""

    instance = VALID_INSTANCE

    def resolve_scope(self):
        return ("t1", "w1")

    def list_issues(self, params=None):
        return "unexpected"


class TestUnreadableResponse:
    def test_scan_is_not_reported_complete(self, monkeypatch):
        monkeypatch.setattr(server_mod, "_client", _UnreadableClient())

        result = server_mod.find_issues_for_file("src/agent.py")

        assert result["scan"]["complete"] is False
        assert result["scan"]["stopped_by"] == "unreadable_response"
        assert result["match_count"] == 0


class TestToolsRunOffTheEventLoop:
    def test_a_slow_tool_does_not_block_another_call(self, fake_client, monkeypatch):
        release = threading.Event()

        def slow_list_issues(params=None):
            assert release.wait(5)
            return _issues_page([])

        monkeypatch.setattr(fake_client, "list_issues", slow_list_issues)

        async def scenario():
            slow = asyncio.create_task(server_mod.mcp.call_tool("list_issues", {}))
            await asyncio.sleep(0.05)
            context = await asyncio.wait_for(
                server_mod.mcp.call_tool("get_context", {}), 2
            )
            assert not slow.done()
            release.set()
            await slow
            return context

        assert asyncio.run(scenario())

    def test_the_callers_context_reaches_the_tool(self, fake_client, monkeypatch):
        caller = contextvars.ContextVar("caller")
        seen = []
        monkeypatch.setattr(
            fake_client,
            "resolve_scope",
            lambda: (seen.append(caller.get()), ("t1", "w1"))[1],
        )

        async def scenario():
            caller.set("alice")
            await server_mod.mcp.call_tool("get_context", {})

        asyncio.run(scenario())
        assert seen == ["alice"]

    def test_a_tool_past_the_timeout_gets_a_clear_error(self, fake_client, monkeypatch):
        monkeypatch.setattr(server_mod, "_TOOL_TIMEOUT_SECONDS", 0.05)
        monkeypatch.setattr(
            fake_client, "list_issues", lambda params=None: time.sleep(0.5)
        )

        with pytest.raises(ToolError, match="list_issues timed out"):
            asyncio.run(server_mod.mcp.call_tool("list_issues", {}))

    def test_an_unexpected_error_does_not_leak_its_message(
        self, fake_client, monkeypatch
    ):
        def broken(params=None):
            raise RuntimeError("internal detail")

        monkeypatch.setattr(fake_client, "list_issues", broken)

        with pytest.raises(ToolError) as exc_info:
            asyncio.run(server_mod.mcp.call_tool("list_issues", {}))
        assert "failed unexpectedly (RuntimeError)" in str(exc_info.value)
        assert "internal detail" not in str(exc_info.value)


class TestCompactOutput:
    def test_untyped_results_are_sent_as_compact_json(self, fake_client):
        content = asyncio.run(
            server_mod.mcp.call_tool("get_evaluation", {"evaluation_id": "ev1"})
        )

        text = content[0].text
        assert "\n" not in text and ", " not in text
        assert json.loads(text)["id"] == "ev1"

    def test_typed_results_keep_their_structured_output(self, fake_client):
        _, structured = asyncio.run(server_mod.mcp.call_tool("get_context", {}))

        assert structured["tenant_id"] == "t1"


class TestToolObserver:
    def test_reports_each_call_with_its_outcome(self, fake_client, monkeypatch):
        seen = []
        monkeypatch.setattr(server_mod, "_tool_observer", None)
        server_mod.set_tool_observer(
            lambda name, duration, error: seen.append((name, error))
        )
        monkeypatch.setattr(
            fake_client,
            "resolve_scope",
            lambda: (_ for _ in ()).throw(ClientError("nope")),
        )

        asyncio.run(server_mod.mcp.call_tool("list_issues", {}))
        with pytest.raises(ToolError):
            asyncio.run(server_mod.mcp.call_tool("get_context", {}))

        server_mod.set_tool_observer(None)
        assert seen[0] == ("list_issues", None)
        assert seen[1][0] == "get_context"
        assert isinstance(seen[1][1], ToolError)

    def test_a_failing_observer_does_not_break_the_tool(self, fake_client, monkeypatch):
        def broken(name, duration, error):
            raise RuntimeError("observer bug")

        monkeypatch.setattr(server_mod, "_tool_observer", broken)
        assert asyncio.run(server_mod.mcp.call_tool("list_issues", {}))


class TestToolAnnotations:
    def test_every_tool_is_marked_read_only(self):
        # Fails if a tool is added without an annotation, so a future write tool
        # has to opt out deliberately rather than by omission.
        tools = asyncio.run(server_mod.mcp.list_tools())

        assert tools
        unmarked = [
            tool.name
            for tool in tools
            if not (tool.annotations and tool.annotations.readOnlyHint)
        ]
        assert unmarked == []


class TestGetFindingDetail:
    def test_single_finding_is_unwrapped_and_merged(self, fake_client):
        result = server_mod.get_finding_detail("iss1", "obj1", "d1")

        assert result["id"] == "d1"
        assert result["remediation"] == "Add an input guardrail."

    def test_listing_findings_merges_each_row(self, fake_client):
        result = server_mod.get_finding_detail("iss1", "obj1")

        assert result["data"][0]["remediation"] == "Add an input guardrail."
