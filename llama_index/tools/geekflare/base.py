"""Geekflare tool spec."""

import json
import os
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Literal, Optional, Tuple

from llama_index.core.tools.tool_spec.base import BaseToolSpec

DEFAULT_BASE_URL = "https://api.geekflare.com"
DEFAULT_TIMEOUT = 180.0
MAX_CONTENT_RESULTS = 20

ScrapeFormat = Literal[
    "markdown", "markdown-llm", "html", "html-llm", "text", "text-llm", "json"
]
DnsType = Literal["A", "AAAA", "CNAME", "MX", "NS", "SOA", "TXT", "CAA", "SRV"]
Device = Literal["desktop", "mobile"]

# endpoint -> (SDK model class name, request kwarg name)
# Endpoints without a model take their arguments directly (job ids, paging).
_ENDPOINTS: Dict[str, Tuple[Optional[str], str]] = {
    "search": ("SearchRequestDto", "search_request_dto"),
    "web_scrape": ("WebScrapeDto", "web_scrape_dto"),
    "web_scrape_async_start_api": (
        "WebScrapeAsyncRequestDto",
        "web_scrape_async_request_dto",
    ),
    "web_scrape_async_status_api": (None, ""),
    "web_scrape_async_cancel_api": (None, ""),
    "crawl_sync_api": ("CrawlStartRequestDto", "crawl_start_request_dto"),
    "map_api": ("DiscoveryRequestDto", "discovery_request_dto"),
    "meta_scrape": ("MetaScrapeDto", "meta_scrape_dto"),
    "brand": ("BrandDto", "brand_dto"),
    "screenshot": ("ScreenshotDto", "screenshot_dto"),
    "url2_pdf": ("Url2PdfDto", "url2_pdf_dto"),
    "site_status": ("SiteStatusDto", "site_status_dto"),
    "dns_record": ("DnsRecordDto", "dns_record_dto"),
    "dns_sec": ("DnsSecDto", "dns_sec_dto"),
    "tls_scan": ("TlsScanDto", "tls_scan_dto"),
    "redirect_check": ("RedirectCheckDto", "redirect_check_dto"),
    "broken_link": ("BrokenLinkDto", "broken_link_dto"),
    "load_time": ("LoadTimeDto", "load_time_dto"),
    "mixed_content": ("MixedContentDto", "mixed_content_dto"),
    "lighthouse": ("LighthouseDto", "lighthouse_dto"),
}


class GeekflareAPIError(RuntimeError):
    """Raised when the Geekflare API returns an error or can't be reached."""


class GeekflareToolSpec(BaseToolSpec):
    """
    Geekflare tool spec: web search (incl. Google SERP), scraping, crawling, metadata,
    brand data, screenshots, URL-to-PDF, and website diagnostics.

    Every tool returns the API's JSON response as a dict.
    """

    spec_functions = [
        "search",
        "scrape",
        "scrape_async",
        "scrape_async_status",
        "scrape_async_cancel",
        "crawl",
        "map_site",
        "meta_scrape",
        "brand",
        "screenshot",
        "url_to_pdf",
        "site_status",
        "dns_records",
        "dnssec",
        "tls_scan",
        "redirect_check",
        "broken_links",
        "load_time",
        "mixed_content",
        "lighthouse",
    ]

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        """
        Initialize with parameters.

        Args:
            api_key: Geekflare API key. Defaults to the GEEKFLARE_API_KEY
                environment variable. Get one at https://dash.geekflare.com.
            base_url: API base URL.
            timeout: Request timeout in seconds.

        """
        api_key = api_key or os.environ.get("GEEKFLARE_API_KEY")
        if not api_key:
            raise ValueError(
                "A Geekflare API key is required: pass api_key or set GEEKFLARE_API_KEY."
            )
        self._api_key = api_key
        self._base_url = base_url
        self._timeout = timeout

    def _call(self, endpoint: str, body: Dict[str, Any]) -> Dict[str, Any]:
        import geekflare_api
        from geekflare_api import models
        from geekflare_api.api.api_tool_api import ApiToolApi

        model_name, kwarg = _ENDPOINTS[endpoint]
        body = {k: v for k, v in body.items() if v is not None}
        try:
            arguments = (
                {kwarg: getattr(models, model_name).from_dict(body)}
                if model_name
                else body
            )
        except Exception as e:
            raise ValueError(f"Invalid arguments for Geekflare {endpoint}: {e}") from e

        configuration = geekflare_api.Configuration(host=self._base_url)
        configuration.api_key["x-api-key"] = self._api_key
        client = geekflare_api.ApiClient(configuration)
        try:
            method = getattr(ApiToolApi(client), f"{endpoint}_without_preload_content")
            response = method(**arguments, _request_timeout=self._timeout)
            status, raw = response.status, response.data
        except Exception as e:
            raise GeekflareAPIError(f"Geekflare {endpoint} request failed: {e}") from e
        finally:
            client.rest_client.pool_manager.clear()

        try:
            data = json.loads(raw)
        except ValueError:
            data = {"message": raw.decode("utf-8", errors="replace")}

        if status >= 400 or (
            isinstance(data, dict) and data.get("apiStatus") == "failure"
        ):
            message = data.get("message") if isinstance(data, dict) else None
            raise GeekflareAPIError(
                f"Geekflare {endpoint} returned HTTP {status}: {message or data}"
            )
        return data

    def _load_job_content(self, results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """
        Replace each result's temporary contentUrl with the scraped content.
        The links are signed, so the API key is not sent to them.
        """

        def load(result: Dict[str, Any]) -> Dict[str, Any]:
            url = result.get("contentUrl")
            if not url:
                return result
            try:
                with urllib.request.urlopen(url, timeout=self._timeout) as response:
                    page = json.loads(response.read())
            except (OSError, ValueError):
                return {
                    **result,
                    "contentError": "Could not load the content. Use contentUrl.",
                }
            rest = {k: v for k, v in result.items() if k != "contentUrl"}
            return {**rest, "data": page.get("data"), "aiResult": page.get("aiResult")}

        with ThreadPoolExecutor(max_workers=5) as pool:
            return list(pool.map(load, results))

    # ── Search and content ────────────────────────────────────────────────

    def search(
        self,
        query: str,
        limit: int = 10,
        source: Literal["web", "news", "images"] = "web",
        time: Optional[str] = None,
        location: Optional[str] = None,
        city: Optional[str] = None,
        include_domains: Optional[List[str]] = None,
        exclude_domains: Optional[List[str]] = None,
        serp: bool = False,
        scrape: bool = False,
        grounded_answer: bool = False,
    ) -> Dict[str, Any]:
        """
        Search the live web, news, or images and return titles, URLs, and snippets.
        Set serp=True to get the full Google results page (rankings, AI Overview,
        People Also Ask) for a country or city. Cite the returned URLs.

        Args:
            query: Search query.
            limit: Number of results, 1-100.
            source: web, news, or images.
            time: Recency filter: any, h, d, w, m, y, or with a count such as d7.
            location: Country code (ISO alpha-2) for results, e.g. us.
            city: City for localized results, e.g. 'London,England,United Kingdom'.
            include_domains: Only return results from these domains.
            exclude_domains: Exclude results from these domains.
            serp: Return the full Google results page.
            scrape: Also fetch page content of the top results (ignored with serp).
            grounded_answer: Add an AI answer grounded in the results (ignored with serp).

        """
        return self._call(
            "search",
            {
                "query": query,
                "limit": limit,
                "source": source,
                "time": time,
                "location": location,
                "city": city,
                "includeDomains": include_domains,
                "excludeDomains": exclude_domains,
                "serp": serp,
                "scrape": scrape,
                "groundedAnswer": grounded_answer,
            },
        )

    def scrape(
        self,
        url: str,
        formats: Optional[List[ScrapeFormat]] = None,
        render_js: Optional[bool] = None,
        wait_time: Optional[float] = None,
        device: Device = "desktop",
        template: Optional[Literal["product", "contact"]] = None,
    ) -> Dict[str, Any]:
        """
        Fetch a public web page and return its content as clean Markdown (default),
        text, HTML, or JSON. Only for publicly accessible pages.

        Args:
            url: Full URL of the page.
            formats: Output format(s), up to 3. Defaults to markdown.
                The *-llm variants strip boilerplate.
            render_js: Force JavaScript rendering on or off. Omit to decide automatically.
            wait_time: Seconds to wait after load before capturing.
            device: Device to emulate.
            template: Structured JSON template: product (title, price, availability,
                images, ratings) or contact (emails, phones, social profiles).

        """
        return self._call(
            "web_scrape",
            {
                "url": url,
                "format": formats or (None if template else ["markdown"]),
                "renderJS": render_js,
                "waitTime": wait_time,
                "device": device,
                "template": template,
                "extractionMode": "template" if template else None,
            },
        )

    def scrape_async(
        self,
        urls: List[str],
        formats: Optional[List[ScrapeFormat]] = None,
        render_js: Optional[bool] = None,
        template: Optional[Literal["product", "contact"]] = None,
    ) -> Dict[str, Any]:
        """
        Scrape a list of up to 10,000 URLs as one background job and return the job id
        right away. Follow it with scrape_async_status. Credits are charged for every
        page. Use scrape for one page, and crawl when you don't have the URLs.

        Args:
            urls: Full URLs of the public pages to scrape. Duplicates are removed.
            formats: Output format(s) for every page, up to 3. Defaults to markdown.
            render_js: Force JavaScript rendering on or off. Omit to decide per page.
            template: Structured JSON template for every page: product or contact.

        """
        return self._call(
            "web_scrape_async_start_api",
            {
                "urls": urls,
                "format": formats or (None if template else ["markdown"]),
                "renderJS": render_js,
                "template": template,
                "extractionMode": "template" if template else None,
            },
        )

    def scrape_async_status(
        self,
        id: str,
        offset: int = 0,
        limit: Optional[int] = None,
        include_content: bool = False,
    ) -> Dict[str, Any]:
        """
        Get the status, page counts, credits, and results of a scrape_async job. Free.
        If the job is queued or running, wait a few seconds before checking again.
        Set include_content=True to read the pages, and page through them with offset.

        Args:
            id: Job id returned by scrape_async.
            offset: Number of results to skip.
            limit: Number of results to return. Defaults to 50, or 20 (the maximum)
                with include_content.
            include_content: Return the scraped content instead of a temporary
                contentUrl link.

        """
        if include_content:
            limit = min(limit or MAX_CONTENT_RESULTS, MAX_CONTENT_RESULTS)
        job = self._call(
            "web_scrape_async_status_api", {"id": id, "offset": offset, "limit": limit}
        )
        if include_content and job.get("results"):
            job["results"] = self._load_job_content(job["results"])
        return job

    def scrape_async_cancel(self, id: str) -> Dict[str, Any]:
        """
        Cancel a scrape_async job that has not finished. Pages already scraped stay
        available and are charged.

        Args:
            id: Job id returned by scrape_async.

        """
        return self._call("web_scrape_async_cancel_api", {"id": id})

    def crawl(
        self,
        url: str,
        max_pages: int = 20,
        max_depth: int = 3,
        allow_patterns: Optional[List[str]] = None,
        deny_patterns: Optional[List[str]] = None,
        output_format: Literal["markdown", "html"] = "markdown",
        render_js: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Crawl a website from a start URL and return the content of its pages. Use it to
        read a site or section when you don't have the URLs. Credits are charged for
        every page, so keep max_pages and allow_patterns tight, and run map_site first
        to see what a crawl would visit.

        Args:
            url: Full URL to start from, or a sitemap URL.
            max_pages: Most pages to fetch, 1-500.
            max_depth: Links away from the start URL to go.
            allow_patterns: Only crawl URLs matching these patterns, e.g. /docs/*.
            deny_patterns: Skip URLs matching these patterns, e.g. /tag/*.
            output_format: Output format for each page.
            render_js: Set False for static sites to keep every page at the lower
                credit rate.

        """
        if not 1 <= max_pages <= 500:
            raise ValueError("max_pages must be between 1 and 500")
        return self._call(
            "crawl_sync_api",
            {
                "url": url,
                "maxPages": max_pages,
                "maxDepth": max_depth,
                "allowPatterns": allow_patterns,
                "denyPatterns": deny_patterns,
                "format": output_format,
                "renderJS": render_js,
            },
        )

    def map_site(
        self,
        url: str,
        max_pages: int = 500,
        max_depth: int = 3,
        allow_patterns: Optional[List[str]] = None,
        deny_patterns: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """
        List the URLs of a website with their HTTP status codes and link depth, without
        page content. Use it to see a site before crawling, find broken pages, or build
        a URL list. estimatedCredits is the minimum cost of crawling the pages found.

        Args:
            url: Full URL to start from, or a sitemap URL.
            max_pages: Most URLs to return, 1-10000.
            max_depth: Links away from the start URL to go.
            allow_patterns: Only list URLs matching these patterns, e.g. /blog/*.
            deny_patterns: Skip URLs matching these patterns, e.g. /tag/*.

        """
        return self._call(
            "map_api",
            {
                "url": url,
                "maxPages": max_pages,
                "maxDepth": max_depth,
                "allowPatterns": allow_patterns,
                "denyPatterns": deny_patterns,
            },
        )

    def meta_scrape(self, url: str) -> Dict[str, Any]:
        """
        Get a page's metadata only: title, description, canonical URL, Open Graph
        and Twitter Card tags. Cheaper than a full scrape.

        Args:
            url: Full URL of the page.

        """
        return self._call("meta_scrape", {"url": url})

    def brand(
        self, url: str, mode: Literal["standard", "enriched"] = "standard"
    ) -> Dict[str, Any]:
        """
        Get a company's brand identity from its website: name, logos, brand colors,
        fonts, and social profiles. Fields the site doesn't publish are omitted.

        Args:
            url: Website URL or domain, e.g. https://stripe.com.
            mode: enriched adds company intelligence.

        """
        return self._call("brand", {"url": url, "mode": mode})

    def screenshot(
        self,
        url: str,
        full_page: bool = False,
        device: Device = "desktop",
        image_type: Literal["png", "jpeg", "webp"] = "png",
        selector: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Take a screenshot of a web page (viewport, full page, or one element) and
        return a hosted image URL.

        Args:
            url: Full URL of the page.
            full_page: Capture the whole page instead of the viewport.
            device: Device to emulate.
            image_type: Image format.
            selector: CSS selector of a single element to capture.

        """
        return self._call(
            "screenshot",
            {
                "url": url,
                "fullPage": full_page,
                "device": device,
                "type": image_type,
                "selector": selector,
            },
        )

    def url_to_pdf(
        self,
        url: str,
        paper_format: Literal[
            "a4", "letter", "legal", "a0", "a1", "a2", "a3", "a5", "a6"
        ] = "a4",
        orientation: Literal["portrait", "landscape"] = "portrait",
    ) -> Dict[str, Any]:
        """
        Convert a web page to a PDF and return a hosted download URL.

        Args:
            url: Full URL of the page.
            paper_format: Paper size.
            orientation: Page orientation.

        """
        return self._call(
            "url2_pdf", {"url": url, "format": paper_format, "orientation": orientation}
        )

    # ── Website diagnostics ───────────────────────────────────────────────

    def site_status(self, url: str, follow_redirect: bool = False) -> Dict[str, Any]:
        """
        Check whether a website is up or down and return its HTTP status.

        Args:
            url: Website URL or domain.
            follow_redirect: Follow redirects before checking.

        """
        return self._call("site_status", {"url": url, "followRedirect": follow_redirect})

    def dns_records(
        self, url: str, types: Optional[List[DnsType]] = None
    ) -> Dict[str, Any]:
        """
        Look up DNS records (A, AAAA, CNAME, MX, NS, SOA, TXT, CAA, SRV) for a domain.

        Args:
            url: Website URL or domain.
            types: Record types to return. Defaults to all.

        """
        return self._call("dns_record", {"url": url, "types": types})

    def dnssec(self, url: str) -> Dict[str, Any]:
        """
        Check whether DNSSEC is enabled and validating for a domain.

        Args:
            url: Website URL or domain.

        """
        return self._call("dns_sec", {"url": url})

    def tls_scan(self, url: str) -> Dict[str, Any]:
        """
        Inspect a domain's TLS/SSL setup: certificate details and expiry, and which
        protocol versions (SSLv2 to TLS 1.3) are supported.

        Args:
            url: Website URL or domain.

        """
        return self._call("tls_scan", {"url": url})

    def redirect_check(self, url: str) -> Dict[str, Any]:
        """
        Trace every redirect hop of a URL with status codes.

        Args:
            url: Full URL.

        """
        return self._call("redirect_check", {"url": url})

    def broken_links(self, url: str, follow_redirect: bool = False) -> Dict[str, Any]:
        """
        Find broken links on a web page.

        Args:
            url: Full URL of the page.
            follow_redirect: Follow redirects before checking.

        """
        return self._call("broken_link", {"url": url, "followRedirect": follow_redirect})

    def load_time(self, url: str, follow_redirect: bool = False) -> Dict[str, Any]:
        """
        Measure a page's load time, including DNS, connect, TLS, and first byte.

        Args:
            url: Full URL of the page.
            follow_redirect: Follow redirects before measuring.

        """
        return self._call("load_time", {"url": url, "followRedirect": follow_redirect})

    def mixed_content(self, url: str, follow_redirect: bool = False) -> Dict[str, Any]:
        """
        Find insecure HTTP resources loaded on an HTTPS page.

        Args:
            url: Full URL of the page.
            follow_redirect: Follow redirects before checking.

        """
        return self._call(
            "mixed_content", {"url": url, "followRedirect": follow_redirect}
        )

    def lighthouse(self, url: str, device: Device = "desktop") -> Dict[str, Any]:
        """
        Run a Google Lighthouse audit and return performance, SEO, accessibility,
        and best-practices scores. Slow: can take a minute or more.

        Args:
            url: Full URL of the page.
            device: Audit as desktop or mobile.

        """
        return self._call("lighthouse", {"url": url, "device": device})
