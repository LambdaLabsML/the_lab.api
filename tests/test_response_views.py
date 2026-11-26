"""Contracts of the shared projection and conditional publication boundary."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from starlette.requests import Request as StarletteRequest
from starlette.responses import JSONResponse, Response, StreamingResponse

from the_lab.client_views import ClientViewRoute, client_data
from the_lab.response_views import conditional_json, field_names, json_bytes, key_catalog, project, select


def request(*, incoming: str = "", agent: str | None = None) -> Request:
    value = StarletteRequest({"type": "http", "headers": [(b"if-none-match", incoming.encode())]})
    value.state.agent_id = agent
    return value


def test_projection_preserves_structure_missing_null_lists_and_literal_precedence():
    source = {
        "metrics": {"literal.dot": {"score": 1, "other": 2}, "literal": {"dot": 9}},
        "rows": [{"score": 2, "other": 3}, {}, None, 4, [{"score": 5, "other": 6}]],
        "null": None,
    }
    assert project(source, ["metrics.literal.dot.score", "rows.score", "null.missing"]) == {
        "metrics": {"literal.dot": {"score": 1}},
        "rows": [{"score": 2}, {}, None, 4, [{"score": 5}]],
        "null": None,
    }
    assert project(source, ["metrics.missing"]) == {"metrics": {}}
    assert project(source, ["metrics", "metrics.literal"]) == {"metrics": source["metrics"]}
    assert source["rows"][0] == {"score": 2, "other": 3}


def test_selection_accepts_dotted_top_level_literals_and_one_shot_known_names():
    assert select({"literal.dot": {"score": 1}}, "literal.dot.score") == {"literal.dot": {"score": 1}}
    assert select({}, "optional.child,other.child", known=iter(["optional", "other"])) == {}
    with pytest.raises(HTTPException) as error:
        select({"present": None}, "missing.child,absent")
    assert error.value.status_code == 400
    assert error.value.detail["unknown_fields"] == ["missing.child", "absent"]


def test_selection_projects_tuple_rows_before_publication():
    assert select({"rows": ({"name": "one", "sibling": 1}, {"name": "two", "sibling": 2})}, "rows.name") == {
        "rows": [{"name": "one"}, {"name": "two"}]
    }


def test_private_literal_keys_cannot_shadow_public_nested_paths():
    source = {"meta": {"api.key": {"score": "private"}, "api": {"key": {"score": 1, "other": 2}}}}
    assert select(source, "meta.api.key.score") == {"meta": {"api": {"key": {"score": 1}}}}


@pytest.mark.parametrize("fields", ["", ",", ".x", "x.", "x..y", "list,x", "x" * 257, ",".join(map(str, range(65)))])
def test_invalid_field_lists(fields):
    with pytest.raises(HTTPException):
        field_names(fields)


def test_field_names_and_full_aliases():
    assert field_names(" x, x,y.z, ") == ["x", "y.z"]
    assert field_names("list") == ["list"]
    for value in (None, "all", " * "):
        assert field_names(value) is None


def test_select_redacts_only_selected_values_and_never_mutates_records():
    source = {"meta": {"apiKey": "credential", "safe": ["token=fixture", {"score": 2}]}, "unused": "large result"}
    with patch("the_lab.response_views.client_data", wraps=client_data) as sanitize:
        selected = select(source, "meta")
    assert sanitize.call_count == 1
    assert set(sanitize.call_args.args[0]) == {"meta"}
    assert selected == {"meta": {"safe": ["token=[REDACTED]", {"score": 2}]}}
    selected["meta"]["safe"].append(3)
    assert source["meta"]["apiKey"] == "credential"
    assert len(source["meta"]["safe"]) == 2
    with pytest.raises(HTTPException):
        select({"api_key": "fixture"}, "api_key")


def test_catalog_samples_arrays_and_tuples_and_never_traverses_credential_values():
    class Forbidden(dict):
        def items(self):
            raise AssertionError("unpublished data was traversed")

    rows = [{"meta": {"safe": ({"score": 1}, {"second": 2}, {"third": 3}, Forbidden()),
                      "api_key": Forbidden()}, "api_key": Forbidden()}]
    catalog = key_catalog(rows, known=("known", "private_key"), prefix="meta")
    assert catalog["keys"] == ["meta", "meta.safe", "meta.safe.score", "meta.safe.second", "meta.safe.third"]
    assert not catalog["truncated"]
    assert "private_key" not in key_catalog([], known=["private_key"])["keys"]


def test_catalog_global_bound_survives_recursive_unwinding_and_known_overflow():
    rows = [{"nested": {str(i): 1 for i in range(2100)}, "after": 1}]
    catalog = key_catalog(rows)
    assert len(catalog["keys"]) == 2000
    assert catalog["truncated"]
    assert "after" not in catalog["keys"]
    catalog = key_catalog([], known=map(str, range(2100)))
    assert len(catalog["keys"]) == 2000
    assert catalog["truncated"]


def test_catalog_depth_and_prefix_remain_bounded():
    catalog = key_catalog([{"a": {"b": {"c": {"d": {"e": {"f": 1}}}}}, "other": {"x": 1}}], prefix="a.b")
    assert catalog["keys"] == ["a.b", "a.b.c", "a.b.c.d", "a.b.c.d.e"]
    assert (catalog["max_depth"], catalog["array_sample_size"]) == (4, 3)


def test_catalog_checks_actual_keys_and_keeps_nested_usage_counts():
    source = {"metrics": {"token_count": 3}, "usage": {"token_budget": 5}, "auth": {"token_count": 1}}
    catalog = key_catalog([source], known=["metrics.token_count", "auth.hidden", "usage.token_budget"])
    assert catalog["keys"] == ["metrics", "metrics.token_count", "usage", "usage.token_budget"]


def test_json_bytes_keeps_legacy_types_and_replaces_all_nonfinite_values():
    raw = json_bytes({"unicode": "é", "values": (float("nan"), float("inf"), -float("inf")), "path": Path("token=fixture")})
    assert raw == '{"unicode":"é","values":[null,null,null],"path":"token=[REDACTED]"}'.encode()


def test_direct_conditional_call_returns_a_safe_independent_dictionary():
    source = {"api_key": "fixture", "nested": [{"score": 1, "auth_token": "fixture"}]}
    value = conditional_json(None, source)
    assert value == {"nested": [{"score": 1}]}
    value["nested"][0]["score"] = 2
    assert source["nested"][0]["score"] == 1


def test_http_etag_describes_exact_wire_bytes_and_matches_weak_or_strong_lists():
    response = conditional_json(request(), {"text": "é", "api_key": "fixture", "score": float("nan")})
    assert isinstance(response, Response)
    assert response.body == '{"text":"é","score":null}'.encode()
    expected = 'W/"' + hashlib.blake2b(response.body, digest_size=16).hexdigest() + '"'
    assert response.headers["etag"] == expected
    assert response.headers["content-length"] == str(len(response.body))
    assert response.headers["cache-control"] == "private, no-cache"
    assert response.headers["vary"] == "Authorization, X-Agent-Id"
    for incoming in (expected, expected.removeprefix("W/"), '"different", ' + expected, "*"):
        same = conditional_json(request(incoming=incoming), {"text": "é", "score": float("nan")})
        assert same.status_code == 304
        assert same.body == b""
        assert same.headers["etag"] == expected


def test_conditional_agent_keeps_a_json_body_for_notification_middleware():
    first = conditional_json(request(), {"score": 1})
    same = conditional_json(request(incoming=first.headers["etag"], agent="worker"), {"score": 1})
    assert same.status_code == 200
    assert json.loads(same.body) == {"unchanged": True, "version": first.headers["etag"]}
    assert "etag" not in same.headers
    assert same.headers["vary"] == "Authorization, X-Agent-Id"


def test_route_boundary_serializes_conditional_json_once_and_keeps_other_responses_safe():
    app = FastAPI()
    app.router.route_class = ClientViewRoute

    @app.get("/conditional")
    def conditional(req: Request):
        return conditional_json(req, {"api_key": "fixture", "path": Path("token=fixture"), "safe": "é"})

    @app.get("/buffered")
    def buffered():
        return JSONResponse({"api_key": "fixture", "safe": 1}, headers={
            "ETag": '"unsafe"', "Content-MD5": "original", "Digest": "original",
            "Content-Digest": "original", "Repr-Digest": "original", "Vary": "Authorization",
        })

    @app.get("/ordinary")
    def ordinary():
        return {"api_key": "fixture", "safe": 1}

    @app.get("/safe-buffered")
    def safe_buffered():
        return JSONResponse({"safe": 1}, headers={"ETag": '"safe"'})

    @app.get("/stream")
    def stream():
        return StreamingResponse(iter([b"first", b"second"]), media_type="application/octet-stream")

    client = TestClient(app)
    with patch("the_lab.client_views.json.loads", side_effect=AssertionError("conditional response parsed twice")):
        first = client.get("/conditional")
    assert first.content == '{"path":"token=[REDACTED]","safe":"é"}'.encode()
    assert first.headers["etag"] == 'W/"' + hashlib.blake2b(first.content, digest_size=16).hexdigest() + '"'
    assert first.headers["content-length"] == str(len(first.content))
    assert client.get("/conditional", headers={"If-None-Match": first.headers["etag"]}).status_code == 304
    buffered_response = client.get("/buffered")
    assert buffered_response.json() == {"safe": 1}
    for header in ("etag", "content-md5", "digest", "content-digest", "repr-digest"):
        assert header not in buffered_response.headers
    assert buffered_response.headers["vary"] == "Authorization"
    assert buffered_response.headers["content-length"] == str(len(buffered_response.content))
    assert client.get("/ordinary").json() == {"safe": 1}
    assert client.get("/safe-buffered").headers["etag"] == '"safe"'
    assert client.get("/stream").content == b"firstsecond"
