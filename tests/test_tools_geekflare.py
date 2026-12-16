"""Unit tests with the HTTP layer mocked."""

import io
import json
from types import SimpleNamespace
from typing import Any, Dict

import pytest
from geekflare_api.api.api_tool_api import ApiToolApi
from llama_index.core.tools.tool_spec.base import BaseToolSpec

from llama_index.tools.geekflare import GeekflareAPIError, GeekflareToolSpec


class _FakeApi(list):
    """Recorded requests, plus the response the fake API returns next."""

    def __init__(self) -> None:
        super().__init__()
        self.state: Dict[str, Any] = {
            "status": 200,
            "body": {"apiStatus": "success", "apiCode": 200, "data": {"ok": True}},
        }


@pytest.fixture
def fake_api(monkeypatch: pytest.MonkeyPatch) -> _FakeApi:
    calls = _FakeApi()
    for attr in dir(ApiToolApi):
        if not attr.endswith("_without_preload_content"):
            continue

        def fake(self: Any, *args: Any, _attr: str = attr, **kwargs: Any) -> Any:
            request = next((v for k, v in kwargs.items() if k.endswith("_dto")), None)
            body = request.to_dict() if request else {
                k: v for k, v in kwargs.items() if not k.startswith("_")
            }
            calls.append({"method": _attr, "body": body, "kwargs": kwargs})
            return SimpleNamespace(
                status=calls.state["status"], data=json.dumps(calls.state["body"]).encode()
            )

        monkeypatch.setattr(ApiToolApi, attr, fake)
    return calls


def test_class() -> None:
    assert BaseToolSpec.__name__ in [b.__name__ for b in GeekflareToolSpec.__mro__]


def test_spec_functions_exist() -> None:
    for name in GeekflareToolSpec.spec_functions:
        assert callable(getattr(GeekflareToolSpec, name))


def test_to_tool_list() -> None:
    tools = GeekflareToolSpec(api_key="k").to_tool_list()
    assert len(tools) == 20
    names = {t.metadata.name for t in tools}
    assert {"search", "scrape", "screenshot", "tls_scan", "lighthouse"} <= names
    search = next(t for t in tools if t.metadata.name == "search")
    props = search.metadata.fn_schema.model_json_schema()["properties"]
    assert {"query", "serp", "city", "include_domains"} <= set(props)


def test_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEEKFLARE_API_KEY", raising=False)
    with pytest.raises(ValueError, match="API key"):
        GeekflareToolSpec()


def test_api_key_from_env(monkeypatch: pytest.MonkeyPatch, fake_api: _FakeApi) -> None:
    monkeypatch.setenv("GEEKFLARE_API_KEY", "env-key")
    GeekflareToolSpec().dnssec("https://example.com")
    assert fake_api[-1]["method"] == "dns_sec_without_preload_content"


def test_search_body(fake_api: _FakeApi) -> None:
    result = GeekflareToolSpec(api_key="k").search(
        "best crm", serp=True, city="London,England,United Kingdom", include_domains=["g2.com"]
    )
    assert result["data"] == {"ok": True}
    body = fake_api[-1]["body"]
    assert body["query"] == "best crm"
    assert body["serp"] is True
    assert body["city"] == "London,England,United Kingdom"
    assert body["includeDomains"] == ["g2.com"]
    assert "excludeDomains" not in body


def test_scrape_template_sets_extraction_mode(fake_api: _FakeApi) -> None:
    GeekflareToolSpec(api_key="k").scrape(
        "https://example.com", formats=["markdown-llm"], render_js=True, template="product"
    )
    body = fake_api[-1]["body"]
    assert body["format"] == ["markdown-llm"]
    assert body["renderJS"] is True
    assert body["extractionMode"] == "template"


def test_url_to_pdf_format(fake_api: _FakeApi) -> None:
    GeekflareToolSpec(api_key="k").url_to_pdf("https://example.com", paper_format="letter")
    assert fake_api[-1]["body"]["format"] == "letter"


def test_dns_records_types_and_timeout(fake_api: _FakeApi) -> None:
    GeekflareToolSpec(api_key="k", timeout=12).dns_records(
        "https://example.com", types=["A", "MX"]
    )
    assert fake_api[-1]["body"] == {"url": "https://example.com", "types": ["A", "MX"]}
    assert fake_api[-1]["kwargs"]["_request_timeout"] == 12


def test_every_tool_calls_the_api(fake_api: _FakeApi) -> None:
    for tool in GeekflareToolSpec(api_key="k").to_tool_list():
        args = {
            "search": {"query": "x"},
            "scrape_async": {"urls": ["https://example.com"]},
            "scrape_async_status": {"id": "job"},
            "scrape_async_cancel": {"id": "job"},
        }.get(tool.metadata.name, {"url": "https://example.com"})
        assert not tool(**args).is_error
    assert len(fake_api) == 20


def test_http_error(fake_api: _FakeApi) -> None:
    fake_api.state["status"] = 401
    fake_api.state["body"] = {"apiCode": 401, "message": "Invalid x-api-key"}
    with pytest.raises(GeekflareAPIError, match="Invalid x-api-key"):
        GeekflareToolSpec(api_key="bad").search("x")


def test_invalid_arguments() -> None:
    with pytest.raises(ValueError, match="Invalid arguments"):
        GeekflareToolSpec(api_key="k").search("x", limit=500)


def test_scrape_defaults_to_markdown(fake_api: _FakeApi) -> None:
    spec = GeekflareToolSpec(api_key="k")
    spec.scrape("https://example.com")
    assert fake_api[-1]["body"]["format"] == ["markdown"]
    spec.scrape("https://example.com", template="contact")
    assert "format" not in fake_api[-1]["body"]


def test_crawl_and_map_bodies(fake_api: _FakeApi) -> None:
    spec = GeekflareToolSpec(api_key="k")
    spec.crawl("https://example.com", allow_patterns=["/docs/*"], render_js=False)
    assert fake_api[-1]["method"] == "crawl_sync_api_without_preload_content"
    body = fake_api[-1]["body"]
    assert (body["maxPages"], body["renderJS"]) == (20, False)
    assert body["allowPatterns"] == ["/docs/*"]
    with pytest.raises(ValueError, match="max_pages"):
        spec.crawl("https://example.com", max_pages=501)

    spec.map_site("https://example.com", max_pages=1000)
    assert fake_api[-1]["method"] == "map_api_without_preload_content"
    assert fake_api[-1]["body"]["maxPages"] == 1000


def test_scrape_async_job(
    fake_api: _FakeApi, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = GeekflareToolSpec(api_key="k")
    spec.scrape_async(["https://example.com/a", "https://example.com/b"])
    body = fake_api[-1]["body"]
    assert body["urls"] == ["https://example.com/a", "https://example.com/b"]
    assert body["format"] == ["markdown"]

    def urlopen(url: str, timeout: float) -> Any:
        if url.endswith("broken"):
            raise OSError("no connection")
        return io.BytesIO(b'{"data": "# Page"}')

    monkeypatch.setattr("urllib.request.urlopen", urlopen)
    fake_api.state["body"] = {
        "id": "job",
        "status": "completed",
        "results": [
            {"url": "a", "contentUrl": "https://files.test/ok"},
            {"url": "b", "contentUrl": "https://files.test/broken"},
        ],
    }
    assert "contentUrl" in spec.scrape_async_status("job")["results"][0]
    ok, broken = spec.scrape_async_status("job", limit=100, include_content=True)["results"]
    assert fake_api[-1]["body"] == {"id": "job", "offset": 0, "limit": 20}
    assert ok["data"] == "# Page" and "contentUrl" not in ok
    assert broken["contentUrl"] and "contentError" in broken

    spec.scrape_async_cancel("job")
    assert fake_api[-1]["method"] == "web_scrape_async_cancel_api_without_preload_content"
