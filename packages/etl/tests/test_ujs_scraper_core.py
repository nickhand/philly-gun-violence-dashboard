"""Tests for scraper outcome semantics around parser drift."""

from pathlib import Path
from unittest.mock import MagicMock, call

import pytest

from etl.courts.scraper import classifier, core
from etl.courts.scraper.classifier import Classification, ClassificationResult
from etl.courts.scraper.core import RetryableScrapeError, UJSPortalScraper
from etl.courts.scraper.net_observer import NetworkObserver
from etl.courts.scraper.origin_policy import PortalOriginPolicyError


class FakePage:
    """Minimal Playwright page fake for scraper core tests."""

    url = "https://ujsportal.pacourts.us/CaseSearch/Results"

    def fill(self, selector: str, value: str) -> None:
        pass

    def click(self, selector: str) -> None:
        pass

    def content(self) -> str:
        return "<html></html>"


def test_visible_results_parse_failure_is_retryable_ui_drift(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A results page that cannot be parsed should not become SUCCESS with no rows."""
    scraper = UJSPortalScraper(errors="ignore")
    scraper._net_observer = NetworkObserver()
    monkeypatch.setattr(scraper, "_ensure_page", lambda: FakePage())
    monkeypatch.setattr(scraper, "assert_portal_origin", lambda: None)
    monkeypatch.setattr(core, "_parse_results", MagicMock(side_effect=ValueError("drift")))
    monkeypatch.setattr(
        classifier,
        "classify_case_search",
        MagicMock(
            return_value=ClassificationResult(
                classification=Classification.HAS_RESULTS,
                row_count=1,
                final_url=FakePage.url,
            )
        ),
    )

    with pytest.raises(RetryableScrapeError) as exc_info:
        scraper._scrape_once("1234567890", 1)

    assert exc_info.value.result.classification == Classification.UI_DRIFT_OR_UNKNOWN


def test_process_timeout_propagates_to_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SIGALRM timeout should reach the worker timeout handler directly."""
    scraper = UJSPortalScraper(errors="ignore")
    scraper._net_observer = NetworkObserver()
    monkeypatch.setattr(scraper, "_ensure_page", MagicMock(side_effect=TimeoutError("alarm")))

    with pytest.raises(TimeoutError, match="alarm"):
        scraper._scrape_once("1234567890", 1)


def test_browser_launch_uses_system_chrome_with_fargate_sandbox_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The courts worker disables only Chrome's Fargate-incompatible sandbox."""
    playwright = MagicMock()
    browser = playwright.chromium.launch.return_value
    context = browser.new_context.return_value
    page = context.new_page.return_value
    page.url = core.PORTAL_URL
    manager = MagicMock()
    manager.start.return_value = playwright
    monkeypatch.setattr(core, "sync_playwright", MagicMock(return_value=manager))

    scraper = UJSPortalScraper()
    scraper._net_observer = MagicMock()
    try:
        assert scraper._ensure_page() is page
    finally:
        scraper.close()

    playwright.chromium.launch.assert_called_once_with(
        headless=True,
        channel="chrome",
        chromium_sandbox=False,
    )
    browser.new_context.assert_called_once_with(service_workers="block")
    context.route.assert_called_once()
    assert context.route.call_args.args[0] == "**/*"
    context.route_web_socket.assert_called_once()
    assert context.route_web_socket.call_args.args[0] == "**/*"


@pytest.fixture
def landing_page(monkeypatch: pytest.MonkeyPatch) -> tuple[MagicMock, MagicMock]:
    manager = MagicMock()
    page = manager.start().chromium.launch().new_context().new_page()
    page.url = core.PORTAL_URL
    page.title.return_value = "Case Search"
    page.content.return_value = "<html>Case Search</html>"
    page.goto.return_value.status = 200
    page.goto.return_value.headers = {}
    page.wait_for_selector.side_effect = [core.PlaywrightTimeoutError("form"), object()]
    monkeypatch.setattr(core, "sync_playwright", MagicMock(return_value=manager))
    sleep = MagicMock()
    monkeypatch.setattr(core.time, "sleep", sleep)
    return page, sleep


@pytest.mark.parametrize("status", [200, 502, 503, 504])
def test_probe_reloads_only_the_landing_page_after_a_selector_timeout(
    landing_page: tuple[MagicMock, MagicMock], status: int
) -> None:
    page, sleep = landing_page
    page.goto.return_value.status = status
    with UJSPortalScraper(max_attempts=1, retry_landing_timeout=True) as scraper:
        assert scraper.page is page
        assert (
            page.goto.call_args_list
            == [call(core.PORTAL_URL, wait_until="domcontentloaded", timeout=30_000)] * 2
        )
        sleep.assert_called_once_with(15)
        page.select_option.assert_called_once_with(core.SEARCH_BY_DROPDOWN, label="Incident Number")
        page.click.assert_not_called()


@pytest.mark.parametrize(
    "condition",
    [
        "worker",
        "denied",
        "limited",
        "retry_after",
        "interstitial",
        "redirect",
        "login",
        "blocked_js",
    ],
)
def test_form_timeout_does_not_retry_an_ordinary_worker_or_restricted_page(
    landing_page: tuple[MagicMock, MagicMock], condition: str
) -> None:
    page, sleep = landing_page
    scraper = UJSPortalScraper(retry_landing_timeout=condition != "worker")
    if condition == "denied":
        page.goto.return_value.status = 403
    elif condition == "limited":
        page.goto.return_value.status = 429
    elif condition == "retry_after":
        page.goto.return_value.status = 503
        page.goto.return_value.headers = {"retry-after": "120"}
    elif condition == "interstitial":
        page.content.return_value = "Access Denied"
    elif condition == "redirect":
        page.url = core.PORTAL_BASE_URL + "/Maintenance"
    elif condition == "login":
        page.title.return_value = "Log in"
    elif condition == "blocked_js":
        scraper._net_observer.status_histogram[403] = 1
    with pytest.raises(core.PlaywrightTimeoutError, match="form"):
        scraper._ensure_page()
    assert scraper.page is None
    page.goto.assert_called_once()
    page.select_option.assert_not_called()
    sleep.assert_not_called()


def test_repeated_form_timeout_still_fails_the_probe(
    landing_page: tuple[MagicMock, MagicMock],
) -> None:
    page, sleep = landing_page
    page.wait_for_selector.side_effect = core.PlaywrightTimeoutError("form")
    with pytest.raises(core.PlaywrightTimeoutError, match="form"):
        UJSPortalScraper(retry_landing_timeout=True)._ensure_page()
    assert page.goto.call_count == 2
    sleep.assert_called_once_with(15)
    page.select_option.assert_not_called()
    page.close.assert_called_once()


def test_probe_never_retries_a_portal_origin_violation(
    landing_page: tuple[MagicMock, MagicMock],
) -> None:
    page, sleep = landing_page
    page.url = "https://example.org/CaseSearch"
    with pytest.raises(PortalOriginPolicyError):
        UJSPortalScraper(retry_landing_timeout=True)._ensure_page()
    page.goto.assert_called_once()
    sleep.assert_not_called()


def test_parse_results_accepts_fixture_rows() -> None:
    """Visible portal rows should parse even when the row exposes only one link."""
    html = (Path(__file__).parent / "fixtures/ujs/results_with_rows.html").read_text()

    results = core._parse_results(html)

    assert results is not None
    assert len(results) == 2
    assert results[0].docket_number == "CP-51-CR-0001234-2024"
    assert results[0].court_summary_url.endswith(
        "/Report/CpCourtSummary?docketNumber=CP-51-CR-0001234-2024"
    )


def test_parse_results_accepts_partial_rows() -> None:
    """A vendor grid column change should not erase an otherwise visible hit."""
    html = """
    <div id="caseSearchResultGrid">
      <table>
        <tbody>
          <tr>
            <td><a href="/Report/CpCourtSummary?docketNumber=CP-51-CR-0001234-2024">
              CP-51-CR-0001234-2024
            </a></td>
            <td>Criminal</td>
            <td>Comm. v. Smith, John</td>
          </tr>
        </tbody>
      </table>
    </div>
    """

    results = core._parse_results(html)

    assert results is not None
    assert results[0].docket_number == "CP-51-CR-0001234-2024"
    assert results[0].court_type == "Criminal"
    assert results[0].case_status == ""
