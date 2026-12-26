import asyncio
import base64

import pytest

from conftest import PostsViaSend, StoppingClient, both_ways, cancelled_after
from surfsky.browser import CapturedResponse
from surfsky.browser import browser as mod
from surfsky.browser import page as page_mod
from surfsky.browser.browser import Browser
from surfsky.browser.cdp import CDPError
from surfsky.client import stop_session
from surfsky.errors import BrowserTimeoutError, PageClosedError, SurfskyError
from surfsky.types import Cookie, Session

HEAVY = {"image", "media", "font", "stylesheet"}


def make_browser(**kwargs) -> Browser:
    return Browser(Session(internal_uuid="s1", ws_url="wss://fake/proxy/s1"), **kwargs)


class FakeNavigateCDP:
    """Just enough of the CDP client for goto(): a Page.navigate that can fire
    lifecycle events before its result is returned."""

    def __init__(self, navigate_result: dict, before_return=None) -> None:
        self._result = navigate_result
        self._before_return = before_return

    async def send(self, method, params=None, session_id=None):
        assert method == "Page.navigate"
        if self._before_return is not None:
            self._before_return()
        return self._result


def _goto_browser(navigate_result: dict, before_return=None) -> Browser:
    browser = make_browser()
    browser._client = FakeNavigateCDP(navigate_result, before_return)  # type: ignore[assignment]
    browser._session_id = "sid"
    browser._frame_id = "F"
    browser._pages = {"sid": browser}
    return browser


async def test_goto_ignores_stale_lifecycle_event():
    def fire_stale():
        browser._on_lifecycle({"name": "load", "frameId": "F", "loaderId": "OLD"})

    browser = _goto_browser({"loaderId": "NEW"}, before_return=fire_stale)
    fired: list[str] = []

    async def fire_new_later():
        await asyncio.sleep(0.01)
        fired.append("new")
        browser._on_lifecycle({"name": "load", "frameId": "F", "loaderId": "NEW"})

    task = asyncio.create_task(fire_new_later())
    await browser.goto("https://x", wait_until="load", timeout=2)
    assert fired == ["new"]
    await task


async def test_goto_accepts_event_seen_before_navigate_returns():
    def fire_new_early():
        browser._on_lifecycle({"name": "load", "frameId": "F", "loaderId": "NEW"})

    browser = _goto_browser({"loaderId": "NEW"}, before_return=fire_new_early)
    await browser.goto("https://x", wait_until="load", timeout=1)


async def test_goto_follows_a_navigation_that_replaced_the_document():
    # a head script redirect: document A never reaches load, B does
    browser = _goto_browser({"loaderId": "A"})

    async def redirect_later():
        await asyncio.sleep(0.01)
        browser._on_lifecycle({"name": "DOMContentLoaded", "frameId": "F", "loaderId": "A"})
        browser._on_lifecycle({"name": "init", "frameId": "F", "loaderId": "B"})
        browser._on_lifecycle({"name": "load", "frameId": "F", "loaderId": "B"})

    task = asyncio.create_task(redirect_later())
    await browser.goto("https://x", wait_until="load", timeout=1)
    await task


async def test_goto_follows_a_replacement_seen_before_navigate_returns():
    def replace_early():
        browser._on_lifecycle({"name": "init", "frameId": "F", "loaderId": "A"})
        browser._on_lifecycle({"name": "init", "frameId": "F", "loaderId": "B"})
        browser._on_lifecycle({"name": "load", "frameId": "F", "loaderId": "B"})

    browser = _goto_browser({"loaderId": "A"}, before_return=replace_early)
    await browser.goto("https://x", wait_until="load", timeout=1)


async def test_goto_fails_fast_when_the_connection_drops():
    browser = _goto_browser({"loaderId": "NEW"})

    async def drop_later():
        await asyncio.sleep(0.01)
        browser._on_disconnect()

    task = asyncio.create_task(drop_later())
    with pytest.raises(CDPError, match="connection closed"):
        await browser.goto("https://x", wait_until="load", timeout=5)
    await task


async def test_goto_same_document_navigation_returns_immediately():
    # fragment navigations return no loaderId and emit no lifecycle events
    browser = _goto_browser({})
    await browser.goto("https://x#anchor", wait_until="networkidle", timeout=1)


async def test_goto_timeout_covers_the_wait():
    browser = _goto_browser({"loaderId": "NEW"})
    with pytest.raises(TimeoutError, match="did not reach 'load'"):
        await browser.goto("https://x", wait_until="load", timeout=0.05)


async def test_goto_rejects_concurrent_navigation():
    browser = _goto_browser({"loaderId": "NEW"})
    first = asyncio.create_task(browser.goto("https://a", wait_until="load", timeout=1))
    await asyncio.sleep(0.01)  # let the first goto install its waiter
    with pytest.raises(RuntimeError, match="navigation already in progress"):
        await browser.goto("https://b")
    browser._on_lifecycle({"name": "load", "frameId": "F", "loaderId": "NEW"})
    await first


async def test_goto_navigation_error_is_a_cdp_error():
    browser = _goto_browser({"errorText": "net::ERR_NAME_NOT_RESOLVED"})
    with pytest.raises(CDPError, match="ERR_NAME_NOT_RESOLVED"):
        await browser.goto("https://nope.test", timeout=1)


def test_blocking_the_document_is_refused():
    # it would answer every navigation with ERR_BLOCKED_BY_CLIENT
    with pytest.raises(ValueError, match="blocks the page itself"):
        make_browser(block_resources={"document", "image"})


def test_unknown_blocked_resource_raises():
    with pytest.raises(ValueError, match="unknown resource types"):
        make_browser(block_resources={"imgae"})


class RecordingCDP:
    def __init__(self, results: dict) -> None:
        self.results = {
            "Page.createIsolatedWorld": {"executionContextId": 7},
            "DOM.querySelector": {"nodeId": 7},
            "DOM.resolveNode": {"object": {"objectId": "O7"}},
            "DOM.performSearch": {"searchId": "s", "resultCount": 0},
            "DOM.discardSearchResults": {},
            **results,
        }
        self.calls: list[tuple[str, dict]] = []
        self.root = 1000
        self.nodes: set[int] = set()

    async def send(self, method, params=None, session_id=None):
        params = params or {}
        self.calls.append((method, params))
        await asyncio.sleep(0)
        if method == "DOM.getDocument":
            self.root += 1
            self.nodes = {self.root}
            return {"root": {"nodeId": self.root}}
        if "nodeId" in params and params["nodeId"] not in self.nodes:
            raise CDPError("Could not find node with given id", code=-32000)
        result = self.results[method]
        if method == "DOM.getSearchResults" and not self.nodes:
            return {"nodeIds": [0] * len(result["nodeIds"])}
        self.nodes.update(filter(None, [result.get("nodeId"), *result.get("nodeIds", ())]))
        return result

    def sent(self, method: str) -> list[dict]:
        return [params for m, params in self.calls if m == method]


async def test_send_before_connect_is_a_clear_error():
    with pytest.raises(RuntimeError, match="not connected"):
        await make_browser().click("#x")


async def test_screenshot_passes_quality_for_webp():
    browser = make_browser()
    browser._client = RecordingCDP({  # type: ignore[assignment]
        "Page.captureScreenshot": {"data": base64.b64encode(b"img").decode()},
    })
    assert await browser.screenshot(format="webp", quality=30) == b"img"
    method, params = browser._client.calls[0]
    assert method == "Page.captureScreenshot"
    assert params["quality"] == 30


async def test_content_serializes_the_dom_without_running_script():
    browser = make_browser()
    browser._client = RecordingCDP({  # type: ignore[assignment]
        "DOM.getOuterHTML": {"outerHTML": "<!DOCTYPE html><html></html>"},
    })
    assert await browser.content() == "<!DOCTYPE html><html></html>"
    assert "Runtime.evaluate" not in [m for m, _ in browser._client.calls]


async def test_title_reads_the_target_without_running_script():
    browser = make_browser()
    browser._target_id = "T"
    browser._client = RecordingCDP(  # type: ignore[assignment]
        {"Target.getTargetInfo": {"targetInfo": {"title": "Hi"}}}
    )
    assert await browser.title() == "Hi"
    assert [m for m, _ in browser._client.calls] == ["Target.getTargetInfo"]


async def test_url_reads_the_target_without_running_script():
    browser = make_browser()
    browser._target_id = "T"
    browser._client = RecordingCDP(  # type: ignore[assignment]
        {"Target.getTargetInfo": {"targetInfo": {"url": "https://example.com/"}}}
    )
    assert await browser.url() == "https://example.com/"
    assert [m for m, _ in browser._client.calls] == ["Target.getTargetInfo"]


async def test_cookies_parse_into_the_import_format():
    browser = make_browser()
    browser._client = RecordingCDP(  # type: ignore[assignment]
        {
            "Network.getCookies": {
                "cookies": [
                    {
                        "name": "sess",
                        "value": "abc",
                        "domain": "example.com",
                        "path": "/",
                        "expires": 1800000000,
                        "httpOnly": True,
                        "sameSite": "Lax",
                    }
                ]
            }
        }
    )
    cookies = await browser.cookies()
    assert [c.name for c in cookies] == ["sess"]
    assert cookies[0].http_only is True
    # the wire name the import endpoint expects, not the one Network.getCookies sent
    assert cookies[0].model_dump(by_alias=True)["expirationDate"] == 1800000000


async def test_cookies_on_a_page_without_any():
    browser = make_browser()
    browser._client = RecordingCDP({"Network.getCookies": {}})  # type: ignore[assignment]
    assert await browser.cookies() == []


async def test_a_failed_command_names_itself():
    class FailingCDP:
        async def send(self, method, params=None, session_id=None):
            raise CDPError("Element not found in the main document within 30s: #nope")

    browser = make_browser()
    browser._client = FailingCDP()  # type: ignore[assignment]
    with pytest.raises(CDPError, match=r"Human.click '#nope': Element not found"):
        await browser.click("#nope")


async def test_a_stale_node_is_reported_as_the_navigation_race_it_is():
    class RacingCDP:
        async def send(self, method, params=None, session_id=None):
            raise CDPError(
                "CDP Error: {'code': -32000, 'message': "
                "'Could not find node with given id'}",
                code=-32000,
            )

    browser = make_browser()
    browser._client = RacingCDP()  # type: ignore[assignment]
    with pytest.raises(
        CDPError, match="the page navigated while the command ran"
    ) as caught:
        await browser.hover("#flash")
    assert "Human.moveTo '#flash'" in str(caught.value)
    assert caught.value.code == -32000


async def test_wait_for_returns_once_the_element_has_a_box():
    browser = make_browser()
    browser._client = RecordingCDP(  # type: ignore[assignment]
        {
            "DOM.querySelectorAll": {"nodeIds": [2]},
            "DOM.getBoxModel": {"model": {"width": 80, "height": 20}},
        }
    )
    await browser.wait_for_selector("#ready", timeout=1)
    assert "Runtime.evaluate" not in [m for m, _ in browser._client.calls]


async def test_wait_for_ignores_a_box_of_no_size():
    browser = make_browser()
    browser._client = RecordingCDP(  # type: ignore[assignment]
        {
            "DOM.querySelectorAll": {"nodeIds": [2]},
            "DOM.getBoxModel": {"model": {"width": 0, "height": 0}},
        }
    )
    with pytest.raises(TimeoutError, match="was not visible"):
        await browser.wait_for_selector("#collapsed", timeout=0.2)


async def test_wait_for_attached_skips_the_box_lookup():
    browser = make_browser()
    browser._client = RecordingCDP(  # type: ignore[assignment]
        {"DOM.querySelectorAll": {"nodeIds": [2]}}
    )
    await browser.wait_for_selector("#hidden", visible=False, timeout=1)
    assert "DOM.getBoxModel" not in [m for m, _ in browser._client.calls]


async def test_wait_for_polls_through_a_document_replaced_under_it():
    class RacingCDP(RecordingCDP):
        def __init__(self, results, swaps):
            super().__init__(results)
            self.swaps = swaps

        async def send(self, method, params=None, session_id=None):
            if method == "DOM.querySelectorAll" and self.swaps > 0:
                self.swaps -= 1
                self.nodes.clear()
            return await super().send(method, params, session_id)

    browser = make_browser()
    browser._client = RacingCDP(  # type: ignore[assignment]
        {
            "DOM.querySelectorAll": {"nodeIds": [2]},
            "DOM.getBoxModel": {"model": {"width": 80, "height": 20}},
        },
        swaps=2,
    )
    await browser.wait_for_selector("#late", timeout=5)
    queries = [m for m, _ in browser._client.calls if m == "DOM.querySelectorAll"]
    assert len(queries) == 3


async def test_wait_for_names_what_never_showed_up():
    browser = make_browser()
    browser._client = RecordingCDP(  # type: ignore[assignment]
        {"DOM.querySelectorAll": {"nodeIds": []}}
    )
    with pytest.raises(TimeoutError, match=r"'#nope' was not visible within 0.2s"):
        await browser.wait_for_selector("#nope", timeout=0.2)


async def test_is_visible_answers_without_waiting():
    browser = make_browser()
    browser._client = RecordingCDP(  # type: ignore[assignment]
        {"DOM.querySelectorAll": {"nodeIds": []}}
    )
    assert await browser.is_visible("#nope") is False


class OneVisibleCDP(RecordingCDP):
    def __init__(self, light_dom: list[int]) -> None:
        super().__init__({
            "DOM.querySelectorAll": {"nodeIds": light_dom},
            "DOM.performSearch": {"searchId": "s", "resultCount": 3},
            "DOM.getSearchResults": {"nodeIds": [10, 20, 30]},
            "Runtime.callFunctionOn": {"result": {"value": True}},
            "DOM.getBoxModel": {"model": {"width": 80, "height": 20}},
        })

    async def send(self, method, params=None, session_id=None):
        if method == "DOM.getBoxModel" and params["nodeId"] != 30:
            raise CDPError("Could not compute box model.", code=-32000)
        return await super().send(method, params, session_id)


@pytest.mark.parametrize(
    ("selector", "light_dom"),
    [("li", [10, 20, 30]), ("//li", []), ("li", [])],
    ids=["css", "xpath", "shadow root"],
)
async def test_wait_for_passes_on_any_visible_match(selector, light_dom):
    browser = make_browser()
    browser._client = OneVisibleCDP(light_dom)  # type: ignore[assignment]
    await browser.wait_for_selector(selector, timeout=0.5)
    assert await browser.is_visible(selector)


async def test_html_returns_one_element_and_none_for_a_miss():
    browser = make_browser()
    browser._client = RecordingCDP(  # type: ignore[assignment]
        {
            "DOM.querySelector": {"nodeId": 2},
            "DOM.getOuterHTML": {"outerHTML": "<h1>Hi</h1>"},
        }
    )
    assert await browser.outer_html("h1") == "<h1>Hi</h1>"

    browser._client = RecordingCDP(  # type: ignore[assignment]
        {"DOM.querySelector": {"nodeId": 0}}
    )
    assert await browser.outer_html("h1") is None


async def test_an_xpath_goes_through_the_search_domain_not_query_selector():
    browser = make_browser()
    browser._client = SearchingCDP(  # type: ignore[assignment]
        {
            "DOM.performSearch": {"searchId": "s", "resultCount": 2},
            "DOM.getSearchResults": {"nodeIds": [5, 6]},
            "DOM.getOuterHTML": {"outerHTML": "<h1>Hi</h1>"},
        },
        keep=5,
    )
    await browser.wait_for_selector("//h1", timeout=1)
    assert await browser.outer_html("xpath=//h1") == "<h1>Hi</h1>"
    assert await browser.count("..//p") == 1  # one of the two results is a text node
    methods = [m for m, _ in browser._client.calls]
    assert "DOM.querySelector" not in methods and "DOM.querySelectorAll" not in methods
    queries = [p["query"] for p in browser._client.sent("DOM.performSearch")]
    assert queries == ["//h1", "//h1", "..//p"]  # the xpath= prefix is stripped
    assert all(
        not p["includeUserAgentShadowDOM"]
        for p in browser._client.sent("DOM.performSearch")
    )
    assert len(browser._client.sent("DOM.discardSearchResults")) == 3
    assert all(
        c["arguments"] == [{"value": None}]
        for c in browser._client.sent("Runtime.callFunctionOn")
    )


async def test_an_xpath_with_no_match_is_a_miss():
    browser = make_browser()
    browser._client = RecordingCDP(  # type: ignore[assignment]
        {
            "DOM.performSearch": {"searchId": "s", "resultCount": 0},
            "DOM.discardSearchResults": {},
        }
    )
    assert await browser.outer_html("//h2") is None
    assert "DOM.getSearchResults" not in [m for m, _ in browser._client.calls]


async def test_set_cookies_speaks_cdp_whatever_it_is_given():
    browser = make_browser()
    browser._client = RecordingCDP({"Network.setCookies": {}})  # type: ignore[assignment]
    await browser.set_cookies(
        [
            Cookie(
                domain="example.com", name="model", value="1", expiration_date=1800000000
            ),
            {
                "name": "read-back",
                "value": "2",
                "domain": "example.com",
                "expires": 42,
                "size": 9,
                "session": False,
            },
            {"name": "plain", "value": "3", "domain": "example.com"},
        ]
    )
    sent = browser._client.calls[0][1]["cookies"]
    # the export calls the expiry expirationDate, CDP calls it expires
    assert sent[0] == {
        "expires": 1800000000,
        "domain": "example.com",
        "name": "model",
        "value": "1",
        "expirationDate": 1800000000,
    }
    # size and session come back from a read; Chrome ignores what it does not know
    assert sent[1] == {
        "name": "read-back",
        "value": "2",
        "domain": "example.com",
        "expires": 42,
        "size": 9,
        "session": False,
    }
    assert sent[2] == {"name": "plain", "value": "3", "domain": "example.com"}


async def test_wait_for_url_polls_until_the_navigation_lands():
    class MovingCDP(RecordingCDP):
        def __init__(self):
            super().__init__({})
            self.urls = iter(
                ["https://a.test/", "https://a.test/", "https://a.test/done"]
            )

        async def send(self, method, params=None, session_id=None):
            self.calls.append((method, params or {}))
            return {"targetInfo": {"url": next(self.urls)}}

    browser = make_browser()
    browser._client = MovingCDP()  # type: ignore[assignment]
    assert await browser.wait_for_url("/done", timeout=5) == "https://a.test/done"


async def test_wait_for_url_names_where_it_never_got():
    browser = make_browser()
    browser._client = RecordingCDP(  # type: ignore[assignment]
        {"Target.getTargetInfo": {"targetInfo": {"url": "https://a.test/"}}}
    )
    with pytest.raises(TimeoutError, match=r"did not reach '/secure' within 0.2s"):
        await browser.wait_for_url("/secure", timeout=0.2)


async def test_an_element_screenshot_clips_to_its_box_in_page_coordinates():
    # the box is viewport-relative and the clip page-relative: an element that
    # had to be scrolled into view came back blank without the offset
    browser = make_browser()
    browser._client = RecordingCDP(  # type: ignore[assignment]
        {
            "DOM.querySelector": {"nodeId": 2},
            "DOM.scrollIntoViewIfNeeded": {},
            "DOM.getBoxModel": {"model": {"content": [10, 20, 90, 20, 90, 60, 10, 60]}},
            "Page.getLayoutMetrics": {
                "cssVisualViewport": {"pageX": 0, "pageY": 3000},
                "cssLayoutViewport": {"clientWidth": 1425, "clientHeight": 825},
            },
            "Page.captureScreenshot": {"data": "aW1n"},
        }
    )
    assert await browser.screenshot(selector="#card") == b"img"
    params = dict(browser._client.calls)["Page.captureScreenshot"]
    assert params["captureBeyondViewport"] is False
    assert params["clip"] == {"x": 10, "y": 3020, "width": 80, "height": 40, "scale": 1}


async def test_an_element_higher_than_the_viewport_is_captured_beyond_it():
    browser = make_browser()
    browser._client = RecordingCDP(  # type: ignore[assignment]
        {
            "DOM.querySelector": {"nodeId": 2},
            "DOM.scrollIntoViewIfNeeded": {},
            "DOM.getBoxModel": {"model": {"content": [0, 0, 80, 0, 80, 900, 0, 900]}},
            "Page.getLayoutMetrics": {"cssLayoutViewport": {"clientWidth": 1425, "clientHeight": 825}},
            "Page.captureScreenshot": {"data": "aW1n"},
        }
    )
    await browser.screenshot(selector="#table")
    params = dict(browser._client.calls)["Page.captureScreenshot"]
    assert params["captureBeyondViewport"] is True and params["clip"]["height"] == 900


async def test_a_full_page_screenshot_takes_the_window_width_and_the_page_height():
    browser = make_browser()
    browser._client = RecordingCDP(  # type: ignore[assignment]
        {
            "Page.getLayoutMetrics": {
                "cssContentSize": {"x": 0, "y": 0, "width": 16001252, "height": 4559},
                "cssLayoutViewport": {"pageX": 0, "pageY": 0, "clientWidth": 1425, "clientHeight": 825},
            },
            "Page.captureScreenshot": {"data": "aW1n"},
        }
    )
    assert await browser.screenshot(full_page=True) == b"img"
    params = dict(browser._client.calls)["Page.captureScreenshot"]
    assert params["captureBeyondViewport"] is True
    assert params["clip"] == {"x": 0, "y": 0, "width": 1425, "height": 4559, "scale": 1}


async def test_type_and_fill_check_that_the_click_took_focus():
    browser = make_browser()
    focused = {"result": {"type": "boolean", "value": True}}
    browser._client = RecordingCDP({  # type: ignore[assignment]
        "Human.click": {}, "Human.type": {}, "Human.press": {},
        "Runtime.callFunctionOn": focused, "Runtime.evaluate": {"result": {"type": "undefined"}},
    })
    await browser.type("#q", "hi")
    await browser.fill("#q", "hello")
    await browser.fill("#q", "")
    human = [call for call in browser._client.calls if call[0].startswith("Human.")]
    assert human == [
        ("Human.click", {"selector": "#q"}),
        ("Human.press", {"key": "Control+End"}),
        ("Human.type", {"text": "hi"}),
        ("Human.click", {"selector": "#q"}),
        ("Human.press", {"key": "ControlOrMeta+a"}),
        ("Human.type", {"text": "hello"}),
        ("Human.click", {"selector": "#q"}),
        ("Human.press", {"key": "ControlOrMeta+a"}),
        ("Human.press", {"key": "Backspace"}),  # the selection, nothing typed over it
    ]
    checks = browser._client.sent("Runtime.callFunctionOn")
    assert len(checks) == 3
    assert all("getRootNode()" in c["functionDeclaration"] for c in checks)
    focused["result"]["value"] = False  # an overlay took the click
    with pytest.raises(ValueError, match="'#q' did not take focus"):
        await browser.fill("#q", "hello")
    assert browser._client.calls[-1][0] == "Runtime.callFunctionOn"


@pytest.mark.parametrize(("mac", "end"), [(True, "Meta+ArrowDown"), (False, "Control+End")])
async def test_type_moves_to_the_end_with_the_profiles_keys_and_no_script_selects(mac, end):
    browser = make_browser()
    browser._client = RecordingCDP({  # type: ignore[assignment]
        "Human.click": {}, "Human.type": {}, "Human.press": {},
        "Runtime.evaluate": {"result": {"type": "boolean", "value": mac}},
        "Runtime.callFunctionOn": {"result": {"type": "boolean", "value": True}},
    })
    await browser.type("#q", "hi")
    await browser.fill("#q", "hi")
    presses = [params["key"] for params in browser._client.sent("Human.press")]
    assert presses == [end, "ControlOrMeta+a"]
    assert "getSelection" not in str(browser._client.calls)


async def test_reload_uses_page_reload_and_waits_for_the_new_document():
    # not a navigation to the same URL: with a fragment that is a same-document no-op
    class ReloadingCDP(RecordingCDP):
        async def send(self, method, params=None, session_id=None):
            self.calls.append((method, params or {}))
            if method == "Page.reload":  # Chrome can report the document before it answers
                browser._on_lifecycle({"name": "init", "frameId": "F", "loaderId": "R"})
                browser._on_lifecycle({"name": "load", "frameId": "F", "loaderId": "R"})
            return {}

    browser = _goto_browser({})
    browser._client = ReloadingCDP({})  # type: ignore[assignment]
    await browser.reload(timeout=1)
    assert browser._client.sent("Page.reload") == [{}]
    assert browser._client.sent("Page.navigate") == []


async def test_reload_waits_for_a_document_that_inits_after_the_reply():
    browser = _goto_browser({})
    browser._client = RecordingCDP({"Page.reload": {}})  # type: ignore[assignment]

    async def load_later():
        await asyncio.sleep(0.01)
        browser._on_lifecycle({"name": "init", "frameId": "F", "loaderId": "R"})
        browser._on_lifecycle({"name": "load", "frameId": "F", "loaderId": "R"})

    task = asyncio.create_task(load_later())
    await browser.reload(timeout=1)
    await task


async def test_a_commands_own_timeout_keeps_its_message_inside_a_longer_wait():
    # BrowserTimeoutError is a TimeoutError: the navigation's deadline must not
    # relabel the command's, which fired first
    async def hang(method, params=None, session_id=None):
        await asyncio.sleep(10)

    browser = _goto_browser({})
    browser._client.send = hang  # type: ignore[method-assign]
    browser.command_timeout = 0.05
    with pytest.raises(BrowserTimeoutError, match=r"Page.navigate did not answer within 0.05s"):
        await browser.goto("https://x", timeout=5)


async def test_evaluate_does_not_call_a_function_it_was_only_asked_to_read():
    browser = make_browser()
    browser._client = RecordingCDP(  # type: ignore[assignment]
        {"Runtime.evaluate": {"result": {"type": "function", "className": "Function"}}}
    )
    assert await browser.evaluate("window.fetch") is None
    assert len(browser._client.sent("Runtime.evaluate")) == 1


class HistoryCDP(RecordingCDP):
    def __init__(self, urls: list[str], index: int, reads_before_commit: int = 3) -> None:
        super().__init__({})
        self.entries = [{"id": n, "url": url} for n, url in enumerate(urls)]
        self.index = index
        self.shows: dict[str, str] = {}  # entry URL -> what the tab shows for it
        self.url = urls[index]
        self.reads_before_commit = reads_before_commit
        self.reads_left = 0

    async def send(self, method, params=None, session_id=None):
        self.calls.append((method, params or {}))
        if method == "Page.getNavigationHistory":
            self.reads_left -= 1
            if self.reads_left == 1:
                self.url = ""
            if self.reads_left == 0:
                raise CDPError("Not attached to an active page")
            if self.reads_left < 0:
                url = self.entries[self.index]["url"]
                self.url = self.shows.get(url, url)
            return {"currentIndex": self.index, "entries": self.entries}
        if method == "Page.navigateToHistoryEntry":
            self.index, self.reads_left = params["entryId"], self.reads_before_commit
        if method == "Target.getTargetInfo":
            return {"targetInfo": {"url": self.url}}
        return {}


async def test_back_and_forward_walk_the_history():
    browser = make_browser()
    browser._client = HistoryCDP(["https://a.test/", "https://a.test/?p=2"], index=1)  # type: ignore[assignment]
    # the URL left behind contains the one we are going to, so only the index tells
    assert await browser.go_back() == "https://a.test/"
    assert await browser.go_forward() == "https://a.test/?p=2"


async def test_a_history_step_that_never_commits_times_out():
    browser = make_browser()
    browser._client = HistoryCDP(["https://a.test/", "https://b.test/"], 1, reads_before_commit=99)  # type: ignore[assignment]
    with pytest.raises(BrowserTimeoutError, match="history did not move within 0.35s"):
        await browser.go_back(timeout=0.35)


async def test_a_history_step_polls_through_a_url_read_that_fails():
    class NoUrlYet(HistoryCDP):
        async def send(self, method, params=None, session_id=None):
            if method == "Target.getTargetInfo" and self.reads_left > 0:
                raise CDPError("Not attached to an active page")
            return await super().send(method, params, session_id)

    browser = make_browser()
    browser._client = NoUrlYet(["https://a.test/", "https://b.test/"], index=1)  # type: ignore[assignment]
    assert await browser.go_back(timeout=1) == "https://a.test/"


async def test_back_onto_an_entry_chrome_rewrote_returns_the_url_the_tab_shows():
    # the start page commits as chrome://new-tab-page/ and the tab shows chrome://newtab/
    browser = make_browser()
    browser._client = HistoryCDP(["chrome://new-tab-page/", "https://a.test/"], index=1)  # type: ignore[assignment]
    browser._client.shows["chrome://new-tab-page/"] = "chrome://newtab/"
    assert await browser.go_back(timeout=1) == "chrome://newtab/"


async def test_history_steps_between_the_entries_of_one_document():
    # two pushState entries can share a URL
    urls = ["https://a.test/", "https://a.test/two", "https://a.test/two"]
    browser = make_browser()
    browser._client = HistoryCDP(urls, index=0)  # type: ignore[assignment]
    assert await browser.go_forward(timeout=1) == urls[1]
    assert await browser.go_forward(timeout=1) == urls[2]


async def test_history_ends_are_none_not_errors():
    browser = make_browser()
    browser._client = HistoryCDP(["https://a.test/"], index=0)  # type: ignore[assignment]
    assert await browser.go_back() is None
    assert await browser.go_forward() is None
    assert "Page.navigateToHistoryEntry" not in [m for m, _ in browser._client.calls]


async def test_local_storage_reads_and_writes_the_frame_origin():
    browser = make_browser()
    browser._client = RecordingCDP(  # type: ignore[assignment]
        {
            "DOMStorage.enable": {},
            "Page.getFrameTree": {"frameTree": {"frame": {"id": "F", "storageKey": "K"}}},
            "DOMStorage.getDOMStorageItems": {"entries": [["token", "abc"]]},
            "DOMStorage.setDOMStorageItem": {},
        }
    )
    await browser.set_local_storage({"token": "abc"})
    assert await browser.local_storage() == {"token": "abc"}
    written = dict(browser._client.calls)["DOMStorage.setDOMStorageItem"]
    assert written["storageId"] == {"isLocalStorage": True, "storageKey": "K"}
    assert [m for m, _ in browser._client.calls].count("DOMStorage.enable") == 1


async def test_capture_responses_needs_a_fragment(fake_cdp):
    browser = make_browser()
    await browser.connect()
    with pytest.raises(ValueError, match="at least one URL fragment"):
        await browser.capture_responses()

    await browser.capture_responses("/api/")
    await browser.capture_responses("/graphql")
    assert fake_cdp.calls.count("Network.enable") == 1


async def test_wait_for_response_says_when_nothing_was_armed():
    browser = make_browser()
    with pytest.raises(RuntimeError, match="capture_responses"):
        await browser.wait_for_response("/api/")


async def test_a_captured_response_carries_its_body(monkeypatch):
    class BodyCDP(FakeConnectCDP):
        async def send(self, method, params=None, session_id=None):
            if method == "Network.getResponseBody":
                return {"body": '{"ok": true}', "base64Encoded": False}
            return await super().send(method, params, session_id)

    fake = BodyCDP()
    monkeypatch.setattr(mod, "CDPClient", lambda ws, **kw: fake)
    browser = make_browser()
    await browser.connect()
    await browser.capture_responses("/api/")

    on_response = fake.handlers["Network.responseReceived"]
    on_finished = fake.handlers["Network.loadingFinished"]
    on_response(
        {
            "requestId": "R1",
            "response": {
                "url": "https://a.test/api/search",
                "status": 200,
                "headers": {"content-type": "application/json"},
            },
        },
        "S",
    )
    on_response({"requestId": "R2", "response": {"url": "https://a.test/logo.png"}}, "S")
    running = set(browser._pending)  # the keepalive loop, which never finishes
    on_finished({"requestId": "R2"}, "S")  # never matched, so nothing to fetch
    on_finished({"requestId": "R1"}, "S")
    await asyncio.gather(*(set(browser._pending) - running))

    captured = await browser.wait_for_response("/api/", timeout=1)
    assert (captured.url, captured.status) == ("https://a.test/api/search", 200)
    assert captured.json() == {"ok": True}
    assert [r.url for r in browser.responses] == ["https://a.test/api/search"]


async def test_a_body_still_being_fetched_at_stop_capturing_is_dropped(monkeypatch):
    # the lease ended while the body was in flight: it must not surface in the next one
    release = asyncio.Event()

    class SlowBodyCDP(FakeConnectCDP):
        async def send(self, method, params=None, session_id=None):
            if method == "Network.getResponseBody":
                await release.wait()
                return {"body": "late", "base64Encoded": False}
            return await super().send(method, params, session_id)

    fake = SlowBodyCDP()
    monkeypatch.setattr(mod, "CDPClient", lambda ws, **kw: fake)
    async with make_browser() as browser:
        await browser.capture_responses("/api/")
        fake.handlers["Network.responseReceived"](
            {"requestId": "R1", "response": {"url": "https://a.test/api/x", "status": 200}}, "S"
        )
        running = set(browser._pending)
        fake.handlers["Network.loadingFinished"]({"requestId": "R1"}, "S")
        await browser.stop_capturing()
        release.set()
        await asyncio.gather(*(set(browser._pending) - running))
        assert browser.responses == []


async def test_send_applies_the_command_timeout():
    class WedgedCDP:
        async def send(self, method, params=None, session_id=None):
            await asyncio.sleep(10)

    browser = make_browser(command_timeout=0.05)
    browser._client = WedgedCDP()  # type: ignore[assignment]
    with pytest.raises(BrowserTimeoutError, match="Human.click"):
        await browser.send("Human.click", {})


async def test_typing_a_long_text_outlasts_the_command_timeout():
    class SlowCDP:
        async def send(self, method, params=None, session_id=None):
            await asyncio.sleep(0.2)

    browser = make_browser(command_timeout=0.05)
    browser._client = SlowCDP()  # type: ignore[assignment]
    await browser.keyboard.type("x" * 150)


async def test_stop_session_survives_cancellation():
    client = StoppingClient(0.01)

    async def work() -> None:
        try:
            await asyncio.sleep(5)
        finally:
            await stop_session(client, "sess-1")  # type: ignore[arg-type]

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.01):
            await work()
    assert client.stopped == ["sess-1"]


@both_ways
async def test_stop_session_cancelled_halfway_still_stops(the_anyio_way):
    client = StoppingClient(0.05)
    async with cancelled_after(0.01, the_anyio_way):
        await stop_session(client, "sess-1")  # type: ignore[arg-type]
    assert client.stopped == ["sess-1"]


async def test_a_deadline_does_not_wait_for_the_search_cleanup():
    class Wedged(RecordingCDP):
        async def send(self, method, params=None, session_id=None):
            if method in ("DOM.getSearchResults", "DOM.discardSearchResults"):
                await asyncio.sleep(10)
            return await super().send(method, params, session_id)

    browser = make_browser(command_timeout=5)
    browser._client = Wedged(  # type: ignore[assignment]
        {"DOM.performSearch": {"searchId": "s", "resultCount": 1}}
    )
    started = asyncio.get_running_loop().time()
    with pytest.raises(BrowserTimeoutError, match="was not visible within 0.05s"):
        await browser.wait_for_selector("//h1", timeout=0.05)
    assert asyncio.get_running_loop().time() - started < 1


class FakeConnectCDP(PostsViaSend):
    """Fakes the full connect() handshake and records what was sent."""

    def __init__(self, start_delay: float = 0.0, targets: list[dict] | None = None) -> None:
        self.targets = targets or [{"type": "page", "targetId": "T"}]
        self.fetch_enable_params: dict | None = None
        self.calls: list[str] = []
        self.handlers: dict = {}
        self.connected = True
        self._start_delay = start_delay

    def on(self, event, handler) -> None:
        self.handlers[event] = handler

    async def start(self):
        if self._start_delay:
            await asyncio.sleep(self._start_delay)

    async def stop(self):
        self.connected = False

    async def send(self, method, params=None, session_id=None):
        self.calls.append(method)
        match method:
            case "Target.setAutoAttach":
                for index, info in enumerate(self.targets):
                    self.handlers["Target.attachedToTarget"]({
                        "sessionId": "S" + (str(index) if index else ""),
                        "targetInfo": {"url": "about:blank", **info},
                        "waitingForDebugger": False,
                    }, None)
            case "Fetch.enable":
                self.fetch_enable_params = params
        return {}


@pytest.fixture
def fake_cdp(monkeypatch) -> FakeConnectCDP:
    fake = FakeConnectCDP()
    monkeypatch.setattr(mod, "CDPClient", lambda ws, **kw: fake)
    return fake


async def test_connect_enables_fetch_with_resource_type_patterns(fake_cdp):
    browser = make_browser(block_resources=HEAVY)
    await browser.connect()
    await asyncio.sleep(0.01)
    assert fake_cdp.fetch_enable_params == {
        "patterns": [
            {"urlPattern": "*", "resourceType": "Font"},
            {"urlPattern": "*", "resourceType": "Image"},
            {"urlPattern": "*", "resourceType": "Media"},
            {"urlPattern": "*", "resourceType": "Stylesheet"},
        ]
    }


class ReplayingCDP(FakeConnectCDP):
    async def send(self, method, params=None, session_id=None):
        if method == "Page.setLifecycleEventsEnabled":
            for name in ("commit", "DOMContentLoaded", "load"):
                self.handlers["Page.lifecycleEvent"](
                    {"name": name, "frameId": "T", "loaderId": "L0"}, session_id
                )
        return await super().send(method, params, session_id)


async def test_wait_for_load_before_any_goto_sees_the_replayed_state(monkeypatch):
    fake = ReplayingCDP()
    monkeypatch.setattr(mod, "CDPClient", lambda ws, **kw: fake)
    async with make_browser() as browser:
        await browser.wait_for_load_state(timeout=0.2)


async def test_connect_timeout(monkeypatch):
    fake = FakeConnectCDP(start_delay=10)
    monkeypatch.setattr(mod, "CDPClient", lambda ws, **kw: fake)
    browser = make_browser(connect_timeout=0.05)
    with pytest.raises(BrowserTimeoutError):
        await browser.connect()
    assert browser._client is None


class FailingFetchCDP(FakeConnectCDP):
    async def send(self, method, params=None, session_id=None):
        if method == "Fetch.enable":
            raise RuntimeError("Fetch.enable rejected")
        return await super().send(method, params, session_id)


async def test_the_first_command_raises_a_failed_setup_command(monkeypatch):
    fake = FailingFetchCDP()
    monkeypatch.setattr(mod, "CDPClient", lambda ws, **kw: fake)
    async with make_browser(block_resources=HEAVY) as browser:
        with pytest.raises(RuntimeError, match="Fetch.enable rejected"):
            await browser.title()


async def test_async_context_manager_connects_and_closes(fake_cdp):
    async with make_browser() as browser:
        assert browser._client is fake_cdp
        assert browser.cdp is fake_cdp
    assert browser._client is None


async def test_a_reconnect_asks_for_the_document_again(monkeypatch):
    class WithDocument(FakeConnectCDP):
        async def send(self, method, params=None, session_id=None):
            await super().send(method, params, session_id)
            return {"root": {"nodeId": 1}, "outerHTML": "<p>"}

    fake = WithDocument()
    monkeypatch.setattr(mod, "CDPClient", lambda ws, **kw: fake)
    browser = make_browser()
    for _ in range(2):
        async with browser:
            assert await browser.content() == await browser.content() == "<p>"
    assert fake.calls.count("DOM.getDocument") == 2


def test_public_exports_resolve():
    import surfsky

    for name in surfsky.__all__:
        assert hasattr(surfsky, name), name


async def test_connect_twice_raises(fake_cdp):
    async with make_browser() as browser:
        with pytest.raises(RuntimeError, match="already connected"):
            await browser.connect()  # would orphan the first socket


def test_disconnected_browser_should_recycle():
    browser = make_browser()
    assert not browser.connected
    assert browser.should_recycle  # the pool must not retry items on a dead socket


async def test_start_session_stops_after_close(fake_cdp):
    from contextlib import asynccontextmanager

    from surfsky.browser.browser import start_session

    events: list[str] = []

    class FakeClient:
        @asynccontextmanager
        async def session(self, **kwargs):
            events.append("start")
            try:
                yield Session(internal_uuid="s1", ws_url="wss://fake")
            finally:
                events.append("stop")

    async with start_session(FakeClient(), command_timeout=200) as browser:  # type: ignore[arg-type]
        events.append("body")
        assert browser.connected
        assert browser.command_timeout == 200
    assert events == ["start", "body", "stop"]
    assert not fake_cdp.connected


async def test_a_crashed_renderer_marks_the_browser_for_recycling(fake_cdp):
    async with make_browser() as browser:
        # Inspector.targetCrashed comes on the page's session; Target.targetCrashed
        # only comes with setDiscoverTargets, which nothing here turns on
        fake_cdp.handlers["Inspector.targetCrashed"]({}, "S")
        assert browser.should_recycle and browser.closed


class WedgedSendCDP(FakeConnectCDP):
    """Connects fine, then never answers a blocked request's failRequest."""

    async def send(self, method, params=None, session_id=None):
        if method in ("Fetch.failRequest", "Browser.getVersion"):
            self.calls.append(method)
            await asyncio.sleep(60)
        return await super().send(method, params, session_id)


async def test_blocking_a_request_does_not_park_a_task_forever(monkeypatch):
    fake = WedgedSendCDP()
    monkeypatch.setattr(mod, "CDPClient", lambda ws, **kw: fake)
    browser = make_browser(block_resources=HEAVY, command_timeout=0.05)
    await browser.connect()
    try:
        before = set(browser._pending)  # the keepalive is in here and never ends
        browser._on_request_paused({"requestId": "r1"})
        blocked = (set(browser._pending) - before).pop()
        async with asyncio.timeout(2):
            while not blocked.done():
                await asyncio.sleep(0.01)  # command_timeout reaps it
    finally:
        await browser.close()


async def test_close_does_not_abandon_spawned_tasks(monkeypatch):
    fake = WedgedSendCDP()
    monkeypatch.setattr(mod, "CDPClient", lambda ws, **kw: fake)
    browser = make_browser(block_resources=HEAVY)
    await browser.connect()
    browser._on_request_paused({"requestId": "r1"})
    spawned = list(browser._pending)
    await browser.close()
    assert spawned and all(task.done() for task in spawned)


def test_browser_errors_are_surfsky_errors():
    # `except SurfskyError` must catch a failed command and a wait that ran out
    assert issubclass(CDPError, SurfskyError)
    assert issubclass(BrowserTimeoutError, SurfskyError)
    assert issubclass(BrowserTimeoutError, TimeoutError)  # and the old catch still works


async def test_evaluate_calls_a_function_with_json_safe_arguments():
    browser = make_browser()
    browser._client = RecordingCDP({"Runtime.evaluate": {"result": {"value": 3}}})  # type: ignore[assignment]
    assert await browser.evaluate("(a, b) => a + b", 1, {"x": 'q"uote'}) == 3
    [params] = browser._client.sent("Runtime.evaluate")
    assert params["expression"] == '((a, b) => a + b)(...[1, {"x": "q\\"uote"}])'
    assert params["awaitPromise"] is True


async def test_evaluate_calls_a_bare_function_and_leaves_an_expression_alone():
    browser = make_browser()
    browser._client = RecordingCDP({"Runtime.evaluate": {"result": {"value": None}}})  # type: ignore[assignment]
    for expression in [
        "() => document.title",
        "async x => x",
        "function () { return 1 }",
        "(1 + 2) * 3",
        "document.title",
    ]:
        await browser.evaluate(expression)
    assert [p["expression"] for p in browser._client.sent("Runtime.evaluate")] == [
        "(() => document.title)()",
        "(async x => x)()",
        "(function () { return 1 })()",
        "(1 + 2) * 3",
        "document.title",
    ]


async def test_evaluate_calls_a_function_the_regex_did_not_spot():
    class FunctionCDP(RecordingCDP):
        async def send(self, method, params=None, session_id=None):
            self.calls.append((method, params or {}))
            if method != "Runtime.evaluate":
                return self.results[method]
            if params["expression"].endswith(")()"):
                return {"result": {"type": "number", "value": 2}}
            return {"result": {"type": "function", "value": {}}}  # by value, Chrome gives {}

    browser = make_browser()
    browser._client = FunctionCDP({})  # type: ignore[assignment]
    assert await browser.evaluate("(a = Math.max(1, 2)) => a") == 2
    assert [p["expression"] for p in browser._client.sent("Runtime.evaluate")] == [
        "(a = Math.max(1, 2)) => a",
        "((a = Math.max(1, 2)) => a)()",
    ]


async def test_all_inner_texts_read_through_one_evaluate():
    browser = make_browser()
    browser._client = RecordingCDP({"Runtime.evaluate": {"result": {"value": ["a", "b"]}}})  # type: ignore[assignment]
    assert await browser.all_inner_texts("li") == ["a", "b"]
    [params] = browser._client.sent("Runtime.evaluate")
    assert '"li"' in params["expression"] and "innerText" in params["expression"]


async def test_text_reads_the_node_the_lookup_found():
    browser = make_browser()
    browser._client = RecordingCDP({  # type: ignore[assignment]
        "Runtime.callFunctionOn": {"result": {"value": "Hello"}},
    })
    assert await browser.inner_text("h1") == "Hello"
    assert [m for m, _ in browser._client.calls] == [
        "DOM.getDocument",
        "DOM.querySelector",
        "Page.createIsolatedWorld",
        "DOM.resolveNode",
        "Runtime.callFunctionOn",
    ]
    assert browser._client.sent("DOM.resolveNode") == [
        {"nodeId": 7, "executionContextId": 7}
    ]
    assert browser._client.sent("Runtime.callFunctionOn")[0]["functionDeclaration"] == (
        page_mod.INNER_TEXT
    )


async def test_text_is_none_for_a_miss():
    browser = make_browser()
    browser._client = RecordingCDP({"DOM.querySelector": {}})  # type: ignore[assignment]
    assert await browser.inner_text("h1") is None
    assert not browser._client.sent("Runtime.callFunctionOn")


class SearchingCDP(RecordingCDP):
    def __init__(self, results: dict | None = None, *, keep: int = 30) -> None:
        super().__init__({
            "DOM.querySelector": {},
            "DOM.querySelectorAll": {"nodeIds": []},
            "DOM.performSearch": {"searchId": "s", "resultCount": 3},
            "DOM.getSearchResults": {"nodeIds": [10, 20, 30]},
            "DOM.getBoxModel": {
                "model": {
                    "width": 999,
                    "height": 999,
                    "content": [4, 8, 84, 8, 84, 28, 4, 28],
                },
            },
            "DOM.getOuterHTML": {"outerHTML": "<div id=login></div>"},
            **(results or {}),
        })
        self.keep = keep

    async def send(self, method, params=None, session_id=None):
        if method == "DOM.resolveNode":
            self.calls.append((method, params or {}))
            return {"object": {"objectId": f"O{params['nodeId']}"}}
        if method == "Runtime.callFunctionOn":
            self.calls.append((method, params or {}))
            return {"result": {"value": int(params["objectId"][1:]) == self.keep}}
        return await super().send(method, params, session_id)


async def test_a_light_dom_miss_falls_back_into_the_shadow_roots():
    browser = make_browser()
    browser._client = SearchingCDP()  # type: ignore[assignment]
    assert await browser.outer_html("#login") == "<div id=login></div>"
    assert [m for m, _ in browser._client.calls][:4] == [
        "DOM.getDocument",
        "DOM.querySelector",
        "DOM.performSearch",
        "DOM.getSearchResults",
    ]
    search = browser._client.sent("DOM.performSearch")[0]
    assert search == {"query": "#login", "includeUserAgentShadowDOM": False}
    checks = browser._client.sent("Runtime.callFunctionOn")
    assert len(checks) == 3
    assert all(c["functionDeclaration"] == page_mod.MATCHES for c in checks)
    assert all(c["arguments"] == [{"value": "#login"}] for c in checks)
    assert browser._client.sent("DOM.discardSearchResults") == [{"searchId": "s"}]
    assert browser._client.sent("DOM.getOuterHTML") == [{"nodeId": 30}]
    assert len(browser._client.sent("Page.createIsolatedWorld")) == 1


async def test_a_miss_that_stays_a_miss_still_discards_the_search():
    browser = make_browser()
    browser._client = SearchingCDP(keep=0)
    assert await browser.outer_html("#login") is None
    assert await browser.is_visible("#login") is False
    assert browser._client.sent("DOM.discardSearchResults") == [{"searchId": "s"}] * 2


async def test_a_candidate_that_went_away_is_no_match_not_a_failure():
    class Vanishing(SearchingCDP):
        async def send(self, method, params=None, session_id=None):
            if method == "DOM.resolveNode" and params["nodeId"] == 20:
                raise CDPError("Could not find node with given id")
            return await super().send(method, params, session_id)

    browser = make_browser()
    browser._client = Vanishing()  # type: ignore[assignment]
    assert await browser.outer_html("#login") == "<div id=login></div>"


async def test_a_check_that_fails_for_real_reaches_the_caller_unwrapped():
    class Closing(SearchingCDP):
        async def send(self, method, params=None, session_id=None):
            if method == "Runtime.callFunctionOn":
                raise PageClosedError("page is closed")
            return await super().send(method, params, session_id)

    browser = make_browser()
    browser._client = Closing()  # type: ignore[assignment]
    with pytest.raises(PageClosedError):
        await browser.outer_html("#login")


async def test_count_pierces_only_after_a_light_dom_miss():
    browser = make_browser()
    browser._client = RecordingCDP({"DOM.querySelectorAll": {"nodeIds": [1, 2]}})  # type: ignore[assignment]
    assert await browser.count("li") == 2
    assert not browser._client.sent("DOM.performSearch")  # a hit pays nothing

    browser._client = SearchingCDP()  # type: ignore[assignment]
    assert await browser.count("#login") == 1


async def test_bounding_box_is_the_content_box_not_the_border_box():
    browser = make_browser()
    browser._client = SearchingCDP()  # type: ignore[assignment]
    assert await browser.bounding_box("#login") == {
        "x": 4,
        "y": 8,
        "width": 80,
        "height": 20,
    }
    browser._client = SearchingCDP(keep=0)  # type: ignore[assignment]
    assert await browser.bounding_box("#login") is None


async def test_a_node_scoped_call_remakes_the_world_after_it_is_gone():
    class Gone(RecordingCDP):
        worlds = 0
        always = False

        def world_is_gone(self, params) -> bool:
            return self.always or params["executionContextId"] < self.worlds

        async def send(self, method, params=None, session_id=None):
            if method == "Page.createIsolatedWorld":
                self.worlds += 1
                return {"executionContextId": self.worlds}
            if method == "DOM.resolveNode" and self.world_is_gone(params):
                raise CDPError("Node with given id does not belong to the document")
            return await super().send(method, params, session_id)

    def fake() -> Gone:
        return Gone({
            "Runtime.callFunctionOn": {"result": {"value": "Hi"}},
            "Runtime.evaluate": {"result": {"value": 2}},
        })

    browser = make_browser()
    browser._frame_id = "F"
    browser._client = fake()  # type: ignore[assignment]
    await browser.evaluate("1 + 1")
    browser._client.worlds = 2
    assert await browser.inner_text("h1") == "Hi"
    assert browser._client.worlds == 3

    browser._client = fake()  # type: ignore[assignment]
    browser._client.always = True
    browser._world_id = None
    with pytest.raises(CDPError, match="does not belong to the document"):
        await browser.inner_text("h1")


async def test_text_takes_an_xpath_selector():
    browser = make_browser()
    browser._client = RecordingCDP({  # type: ignore[assignment]
        "DOM.performSearch": {"searchId": "S", "resultCount": 1},
        "DOM.getSearchResults": {"nodeIds": [9]},
        "DOM.discardSearchResults": {},
        "Runtime.callFunctionOn": {"result": {"value": "Hi"}},
    })
    assert await browser.inner_text("//h1") == "Hi"
    assert browser._client.sent("DOM.resolveNode") == [
        {"nodeId": 9, "executionContextId": 7},
        {"nodeId": 9, "executionContextId": 7},
    ]


async def test_attribute_reads_the_node_without_running_script():
    browser = make_browser()
    browser._client = RecordingCDP({  # type: ignore[assignment]
        "DOM.querySelector": {"nodeId": 7},
        "DOM.getAttributes": {"attributes": ["href", "/x", "class", "a b"]},
    })
    assert await browser.get_attribute("a", "href") == "/x"
    assert await browser.get_attribute("a", "id") is None  # there, but without one
    assert "Runtime.evaluate" not in [m for m, _ in browser._client.calls]


async def test_attribute_is_none_for_a_miss():
    browser = make_browser()
    browser._client = RecordingCDP({  # type: ignore[assignment]
        "DOM.querySelector": {"nodeId": 0},
    })
    assert await browser.get_attribute("a", "href") is None


async def test_count_counts_matches_without_running_script():
    browser = make_browser()
    browser._client = RecordingCDP({  # type: ignore[assignment]
        "DOM.querySelectorAll": {"nodeIds": [3, 4, 5]},
    })
    assert await browser.count("li") == 3


async def test_reads_gathered_on_one_page_all_answer():
    browser = make_browser()
    browser._client = RecordingCDP({  # type: ignore[assignment]
        "DOM.querySelectorAll": {"nodeIds": [3, 4, 5]},
        "DOM.getAttributes": {"attributes": ["href", "/x"]},
        "DOM.getOuterHTML": {"outerHTML": "<p>para</p>"},
        "Runtime.callFunctionOn": {"result": {"value": "Title"}},
    })
    assert await asyncio.gather(
        browser.inner_text("h1"),
        browser.get_attribute("a", "href"),
        browser.outer_html("p"),
        browser.count("li"),
    ) == ["Title", "/x", "<p>para</p>", 3]
    assert len(browser._client.sent("DOM.getDocument")) == 1


async def test_reads_gathered_on_a_page_that_does_not_answer_share_one_timeout():
    class Hung(RecordingCDP):
        async def send(self, method, params=None, session_id=None):
            await asyncio.Event().wait()

    browser = make_browser(command_timeout=0.05)
    browser._client = Hung({})  # type: ignore[assignment]
    async with asyncio.timeout(0.5):  # one timeout after another would take 1s
        failures = await asyncio.gather(
            *(browser.count("li") for _ in range(20)), return_exceptions=True
        )
    assert all(isinstance(failure, BrowserTimeoutError) for failure in failures)


async def test_the_document_is_asked_for_once_whatever_reads_it():
    browser = make_browser()
    browser._client = RecordingCDP({  # type: ignore[assignment]
        "DOM.getAttributes": {"attributes": ["href", "/x"]},
        "DOM.getOuterHTML": {"outerHTML": "<html></html>"},
    })
    assert await browser.get_attribute("a", "href") == "/x"
    assert await browser.content() == "<html></html>"
    assert await browser.count("//li") == 0
    assert await browser.get_attribute("a", "href") == "/x"
    assert len(browser._client.sent("DOM.getDocument")) == 1


async def test_a_new_document_is_asked_for_once_more():
    browser = make_browser()
    browser._frame_id = "F"
    browser._client = RecordingCDP({"DOM.querySelectorAll": {"nodeIds": [3]}})  # type: ignore[assignment]
    assert await browser.count("li") == 1
    browser._on_lifecycle({"name": "init", "frameId": "F", "loaderId": "L2"})
    assert await browser.count("li") == await browser.count("li") == 1
    assert [m for m, _ in browser._client.calls] == [
        "DOM.getDocument",
        "DOM.querySelectorAll",
        "DOM.getDocument",
        "DOM.querySelectorAll",
        "DOM.querySelectorAll",
    ]


async def test_a_read_after_a_navigation_it_was_not_told_of_asks_for_the_document_again():
    browser = make_browser()
    browser._client = RecordingCDP({  # type: ignore[assignment]
        "DOM.getAttributes": {"attributes": ["href", "/x"]},
    })
    assert await browser.get_attribute("a", "href") == "/x"
    browser._client.nodes.clear()  # a new document, and its event has not come yet
    assert await browser.get_attribute("a", "href") == "/x"
    assert len(browser._client.sent("DOM.getDocument")) == 2


async def test_an_xpath_read_after_a_navigation_it_was_not_told_of_searches_the_new_document():
    browser = make_browser()
    browser._client = RecordingCDP({  # type: ignore[assignment]
        "DOM.performSearch": {"searchId": "s", "resultCount": 1},
        "DOM.getSearchResults": {"nodeIds": [5]},
        "Runtime.callFunctionOn": {"result": {"value": True}},
        "DOM.getOuterHTML": {"outerHTML": "<h1>Hi</h1>"},
    })
    assert await browser.outer_html("//h1") == "<h1>Hi</h1>"
    browser._client.nodes.clear()
    assert await browser.outer_html("//h1") == "<h1>Hi</h1>"
    assert await browser.count("//h1") == 1
    assert len(browser._client.sent("DOM.getDocument")) == 2
    # a miss in a document that is still there costs no second request
    browser._client.results["DOM.performSearch"] = {"searchId": "s", "resultCount": 0}
    assert await browser.outer_html("//h2") is None
    assert len(browser._client.sent("DOM.getDocument")) == 2


async def test_an_xpath_read_the_page_navigates_under_twice_is_a_miss():
    class Navigating(RecordingCDP):
        async def send(self, method, params=None, session_id=None):
            if method == "DOM.getSearchResults":
                self.nodes.clear()
            return await super().send(method, params, session_id)

    browser = make_browser()
    browser._client = Navigating({  # type: ignore[assignment]
        "DOM.performSearch": {"searchId": "s", "resultCount": 1},
        "DOM.getSearchResults": {"nodeIds": [5]},
    })
    assert await browser.outer_html("//h1") is None
    assert len(browser._client.sent("DOM.getDocument")) == 2


async def test_a_read_the_page_navigates_under_twice_says_so():
    class Navigating(RecordingCDP):
        async def send(self, method, params=None, session_id=None):
            if method == "DOM.querySelector":
                self.nodes.clear()
            return await super().send(method, params, session_id)

    browser = make_browser()
    browser._client = Navigating({})  # type: ignore[assignment]
    with pytest.raises(
        CDPError, match="DOM.querySelector 'a': the page navigated while the command ran"
    ):
        await browser.get_attribute("a", "href")
    assert len(browser._client.sent("DOM.getDocument")) == 2


SELECT_BOX = {"x": 10, "y": 100, "width": 120, "height": 20}


def select_state(
    *labels, selected=(), disabled=(), hidden=(), boxes=None, box=SELECT_BOX, is_open=False
):
    options = [
        {
            "value": label.lower(), "label": label, "text": label,
            "selected": label in selected, "disabled": label in disabled,
            "hidden": label in hidden, "box": boxes[i] if boxes else None,
        }
        for i, label in enumerate(labels)
    ]
    return {
        "listbox": boxes is not None, "open": is_open, "box": box, "viewport": 800,
        "options": options,
    }


class SelectCDP(RecordingCDP):
    def __init__(self, *states, opens=True) -> None:
        super().__init__({
            "Human.click": {}, "Human.press": {}, "Human.type": {},
            "Human.moveTo": {}, "Human.scroll": {},
        })
        self.states, self.opens = list(states), opens

    async def send(self, method, params=None, session_id=None):
        if method != "Runtime.callFunctionOn":
            return await super().send(method, params, session_id)
        self.calls.append((method, params))
        if "activeElement" in params["functionDeclaration"]:
            return {"result": {"value": False}}
        if "listbox" not in params["functionDeclaration"]:
            return {"result": {"value": self.opens}}
        state = self.states.pop(0)
        return {"result": {"value": state() if callable(state) else state}}

    def human(self) -> list[tuple[str, dict]]:
        return [(m, p) for m, p in self.calls if m.startswith("Human.")]


def inside(click: tuple[str, dict], box: dict) -> bool:
    x, y = click[1]["x"], click[1]["y"]
    return box["x"] <= x <= box["x"] + box["width"] and box["y"] <= y <= box["y"] + box["height"]


FRUIT = ("Choose", "Apple", "Banana", "Cherry")


@pytest.mark.parametrize(
    ("current", "key"), [("Choose", "ArrowDown"), ("Cherry", "ArrowUp")]
)
async def test_select_opens_the_menu_and_arrows_to_a_near_option(current, key):
    goal = "Apple" if current == "Cherry" else "Banana"
    browser = make_browser()
    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*FRUIT, selected=(current,)), select_state(*FRUIT, selected=(goal,))
    )
    assert await browser.select_option("#fruit", goal.lower()) == goal.lower()
    click, *keys = browser._client.human()
    assert click[0] == "Human.click" and inside(click, SELECT_BOX)
    assert keys == [
        ("Human.press", {"key": key}),
        ("Human.press", {"key": key}),
        ("Human.press", {"key": "Enter"}),
    ]


async def test_select_does_not_click_an_open_list_shut():
    browser = make_browser()
    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*FRUIT, selected=("Choose",), is_open=True),
        select_state(*FRUIT, selected=("Apple",)),
    )
    assert await browser.select_option("#fruit", "apple") == "apple"
    assert browser._client.human() == [
        ("Human.press", {"key": "ArrowDown"}), ("Human.press", {"key": "Enter"}),
    ]


async def test_select_sends_no_keys_when_the_click_did_not_open_the_list():
    browser = make_browser()
    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*FRUIT, selected=("Choose",)), opens=False
    )
    with pytest.raises(ValueError, match="'#fruit' did not open"):
        await browser.select_option("#fruit", "apple")
    [click] = browser._client.human()
    assert click[0] == "Human.click"


async def test_select_returns_an_option_already_chosen():
    browser = make_browser()
    browser._client = SelectCDP(select_state(*FRUIT, selected=("Apple",)))  # type: ignore[assignment]
    assert await browser.select_option("#fruit", label="Apple") == "apple"


async def test_select_complains_when_the_page_did_not_take_the_choice():
    browser = make_browser()
    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*FRUIT, selected=("Choose",)), select_state(*FRUIT, selected=("Choose",))
    )
    with pytest.raises(ValueError, match="'#fruit' did not select 'apple'"):
        await browser.select_option("#fruit", "apple")


async def test_select_returns_when_the_change_loads_another_document():
    browser = make_browser()

    def navigated():
        browser._on_lifecycle({"name": "init", "frameId": "", "loaderId": "next"})
        raise CDPError("No node with given id found")

    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*FRUIT, selected=("Choose",)), navigated
    )
    assert await browser.select_option("#fruit", "apple") == "apple"


def lost():
    raise CDPError("No node with given id found")


async def test_select_returns_when_the_page_rebuilds_the_select():
    browser = make_browser()
    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*FRUIT, selected=("Choose",)), lost, select_state(*FRUIT, selected=("Apple",))
    )
    assert await browser.select_option("#fruit", "apple") == "apple"


async def test_select_complains_when_the_rebuilt_select_shows_another_option():
    browser = make_browser()
    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*FRUIT, selected=("Choose",)), lost, select_state(*FRUIT, selected=("Choose",))
    )
    with pytest.raises(ValueError, match="'#fruit' did not select 'apple'"):
        await browser.select_option("#fruit", "apple")


async def test_select_does_not_judge_the_choice_by_the_next_document():
    browser = make_browser()

    def next_document():
        browser._on_lifecycle({"name": "init", "frameId": "", "loaderId": "next"})
        return select_state(*FRUIT, selected=("Choose",))

    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*FRUIT, selected=("Choose",)), lost, next_document
    )
    assert await browser.select_option("#fruit", "apple") == "apple"


async def test_select_raises_a_lookup_error_when_the_page_removed_the_select():
    browser = make_browser()

    def removed():
        browser._client.results["DOM.querySelector"] = {}
        lost()

    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*FRUIT, selected=("Choose",)), removed
    )
    with pytest.raises(CDPError, match="No node with given id found"):
        await browser.select_option("#fruit", "apple")


async def test_select_refuses_an_option_a_person_cannot_choose():
    browser = make_browser()
    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*FRUIT, selected=("Choose",), disabled=("Apple",))
    )
    with pytest.raises(ValueError, match="'Apple' is disabled or hidden"):
        await browser.select_option("#fruit", label="Apple")


async def test_select_refuses_a_select_drawn_over_by_a_custom_widget():
    browser = make_browser()
    hidden = {"x": 0, "y": 0, "width": 0, "height": 0}
    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*FRUIT, selected=("Choose",), box=hidden)
    )
    with pytest.raises(ValueError, match="'#fruit' is not visible"):
        await browser.select_option("#fruit", label="Apple")


COUNTRIES = (
    "Choose", "Laos", "Latvia", "Lebanon", "Liberia", "Libya", "Llandudno", "Dominica",
    "Dominican Republic", "Denmark", "United Arab Emirates", "United Kingdom", "United States",
    "South Georgia and the Islands", "Norway (+47)", "+7",
)


@pytest.mark.parametrize(
    ("label", "typed", "disabled"),
    [
        ("United Kingdom", "united kingdom", ()),
        ("Llandudno", "llandudno", ()),
        ("Dominican Republic", "dominican republic", ("Dominica",)),
        ("South Georgia and the Islands", "south georgia and th", ()),
        ("Norway (+47)", "norway (", ()),
    ],
)
async def test_select_types_ahead_to_a_far_option(label, typed, disabled):
    browser = make_browser()
    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*COUNTRIES, selected=("Choose",), disabled=disabled),
        select_state(*COUNTRIES, selected=(label,)),
    )
    assert await browser.select_option("#country", label=label) == label.lower()
    keys = ["Space" if char == " " else char for char in typed]
    assert browser._client.human()[1:] == [
        *[("Human.press", {"key": key}) for key in keys], ("Human.press", {"key": "Enter"}),
    ]


async def test_select_types_ahead_to_a_label_listed_twice():
    makes = ("All makes", "Acura", "Audi", "BMW", "Tesla", "Toyota", "Acura", "Audi", "Toyota")
    chosen = select_state(*makes)
    chosen["options"][5]["selected"] = True
    browser = make_browser()
    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*makes, selected=("All makes",)), chosen
    )
    assert await browser.select_option("#make", "toyota") == "toyota"
    assert browser._client.human()[1:] == [
        *[("Human.press", {"key": key}) for key in "toyota"], ("Human.press", {"key": "Enter"}),
    ]


async def test_select_arrows_to_an_option_with_nothing_to_type():
    browser = make_browser()
    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*COUNTRIES, selected=("Choose",)), select_state(*COUNTRIES, selected=("+7",))
    )
    assert await browser.select_option("#country", label="+7") == "+7"
    assert browser._client.human()[1:] == [
        *[("Human.press", {"key": "ArrowDown"})] * 15, ("Human.press", {"key": "Enter"}),
    ]


async def test_select_arrows_past_options_a_person_cannot_choose():
    browser = make_browser()
    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*COUNTRIES, selected=("Choose",), disabled=("Latvia",), hidden=("Liberia",)),
        select_state(*COUNTRIES, selected=("Libya",)),
    )
    assert await browser.select_option("#country", label="Libya") == "libya"
    assert browser._client.human()[1:] == [
        *[("Human.press", {"key": "ArrowDown"})] * 3, ("Human.press", {"key": "Enter"}),
    ]


def rows(*labels, scrolled=0) -> list[dict]:
    """Option boxes of a listbox showing 3 rows of 20px from y=100"""
    return [
        {"x": 10, "y": 100 + 20 * i - scrolled, "width": 120, "height": 20}
        for i in range(len(labels))
    ]


LISTBOX = {"x": 10, "y": 100, "width": 120, "height": 60}


async def test_a_listbox_option_in_view_is_clicked():
    tags = ("Red", "Green", "Blue")
    browser = make_browser()
    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*tags, selected=("Red", "Blue"), boxes=rows(*tags), box=LISTBOX),
        select_state(*tags, selected=("Green",), boxes=rows(*tags), box=LISTBOX),
    )
    assert await browser.select_option("#tags", "green") == "green"
    [click] = browser._client.human()
    assert click[0] == "Human.click" and inside(click, rows(*tags)[1])


async def test_a_listbox_is_scrolled_to_an_option_out_of_view():
    tags = ("Red", "Green", "Blue", "Cyan", "Pink")
    browser = make_browser()
    hidden_rows, scrolled_rows = rows(*tags), rows(*tags, scrolled=40)
    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*tags, boxes=hidden_rows, box=LISTBOX),
        select_state(*tags, boxes=scrolled_rows, box=LISTBOX),
        select_state(*tags, selected=("Pink",), boxes=scrolled_rows, box=LISTBOX),
    )
    assert await browser.select_option("#tags", "pink") == "pink"
    move, scroll, click = browser._client.human()
    assert move[0] == "Human.moveTo" and inside(move, LISTBOX)
    assert scroll == ("Human.scroll", {"deltaY": 60})
    assert click[0] == "Human.click" and inside(click, scrolled_rows[4])


async def test_the_page_is_scrolled_to_a_select_below_the_fold():
    sizes = ("S", "M")
    below = {**SELECT_BOX, "y": 1700}
    browser = make_browser()
    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*sizes, selected=("S",), box=below),
        select_state(*sizes, selected=("S",)),
        select_state(*sizes, selected=("M",)),
    )
    assert await browser.select_option("#size", "m") == "m"
    scroll, click, *_ = browser._client.human()
    assert scroll == ("Human.scroll", {"deltaY": 1310})
    assert click[0] == "Human.click" and inside(click, SELECT_BOX)


async def test_select_takes_an_xpath_selector():
    regions = ("Asia", "Europe")
    browser = make_browser()
    browser._client = SelectCDP(  # type: ignore[assignment]
        select_state(*regions, selected=("Asia",)), select_state(*regions, selected=("Europe",))
    )
    browser._client.results.update({
        "DOM.performSearch": {"searchId": "s", "resultCount": 1},
        "DOM.getSearchResults": {"nodeIds": [9]},
    })
    assert await browser.select_option("//select[@id='region']", "europe") == "europe"
    assert browser._client.sent("DOM.resolveNode")[-1] == {
        "nodeId": 9,
        "executionContextId": 7,
    }
    assert browser._client.human()[1:] == [
        ("Human.press", {"key": "ArrowDown"}), ("Human.press", {"key": "Enter"}),
    ]


async def test_select_by_label_and_a_missing_option_complain():
    browser = make_browser()
    browser._client = SelectCDP(select_state("Asia"))  # type: ignore[assignment]
    with pytest.raises(ValueError, match="no option"):
        await browser.select_option("#region", label="Europe")
    with pytest.raises(ValueError, match="either"):
        await browser.select_option("#region")
    browser._client = RecordingCDP({"DOM.querySelector": {}})  # type: ignore[assignment]
    with pytest.raises(ValueError, match="nothing matches"):
        await browser.select_option("#region", "eu")


async def test_wait_for_function_polls_until_truthy_and_returns_the_value():
    class Later(RecordingCDP):
        polls = 0

        async def send(self, method, params=None, session_id=None):
            if method != "Runtime.evaluate":
                return await super().send(method, params, session_id)
            self.polls += 1
            return {"result": {"value": None if self.polls < 3 else "ready"}}

    browser = make_browser()
    browser._client = Later({})  # type: ignore[assignment]
    assert await browser.wait_for_function("() => window.ready", timeout=1) == "ready"
    assert browser._client.polls == 3


async def test_wait_for_function_names_what_stayed_false():
    browser = make_browser()
    browser._client = RecordingCDP({"Runtime.evaluate": {"result": {"value": 0}}})  # type: ignore[assignment]
    with pytest.raises(BrowserTimeoutError, match="window.ready.*within 0.05s"):
        await browser.wait_for_function("window.ready", timeout=0.05)


async def test_session_storage_uses_the_session_bucket():
    browser = make_browser()
    browser._client = RecordingCDP(  # type: ignore[assignment]
        {
            "DOMStorage.enable": {},
            "Page.getFrameTree": {"frameTree": {"frame": {"id": "F", "storageKey": "K"}}},
            "DOMStorage.getDOMStorageItems": {"entries": [["step", "2"]]},
            "DOMStorage.setDOMStorageItem": {},
        }
    )
    await browser.set_session_storage({"step": "2"})
    assert await browser.session_storage() == {"step": "2"}
    written = dict(browser._client.calls)["DOMStorage.setDOMStorageItem"]
    assert written["storageId"] == {"isLocalStorage": False, "storageKey": "K"}


async def test_clear_cookies_clears_the_browser():
    browser = make_browser()
    browser._client = RecordingCDP({"Network.clearBrowserCookies": {}})  # type: ignore[assignment]
    await browser.clear_cookies()
    assert [m for m, _ in browser._client.calls] == ["Network.clearBrowserCookies"]


async def test_stop_capturing_forgets_the_fragments_and_the_answers(fake_cdp):
    browser = make_browser()
    await browser.connect()
    await browser.capture_responses("/api/")
    browser._responses.append(CapturedResponse(url="https://a.test/api/x", status=200))
    await browser.stop_capturing()
    assert browser.responses == []
    assert "Network.disable" in fake_cdp.calls
    with pytest.raises(RuntimeError, match="capture_responses"):
        await browser.wait_for_response("/api/")


@both_ways
async def test_a_capture_cancelled_during_its_enable_is_still_stopped(monkeypatch, the_anyio_way):
    class SlowEnableCDP(FakeConnectCDP):
        async def send(self, method, params=None, session_id=None):
            result = await super().send(method, params, session_id)
            if method == "Network.enable":
                await asyncio.sleep(1)
            return result

    fake = SlowEnableCDP()
    monkeypatch.setattr(mod, "CDPClient", lambda ws, **kw: fake)
    async with make_browser() as browser:
        async with cancelled_after(0.02, the_anyio_way):
            await browser.capture_responses("/api/")
        await browser.stop_capturing()
        assert "Network.disable" in fake.calls


async def test_connect_blocks_url_patterns_too(fake_cdp):
    browser = make_browser(block_resources={"image"}, block_urls=["*analytics*", "*.woff2"])
    await browser.connect()
    await asyncio.sleep(0.01)
    assert fake_cdp.fetch_enable_params == {
        "patterns": [
            {"urlPattern": "*", "resourceType": "Image"},
            {"urlPattern": "*analytics*"},
            {"urlPattern": "*.woff2"},
        ]
    }


async def test_evaluate_runs_in_an_isolated_world_the_page_cannot_see():
    browser = make_browser()
    browser._frame_id = "F"
    browser._client = RecordingCDP({"Runtime.evaluate": {"result": {"value": 1}}})  # type: ignore[assignment]
    await browser.evaluate("1")
    await browser.evaluate("2")
    assert browser._client.sent("Page.createIsolatedWorld") == [{"frameId": "F", "worldName": page_mod.WORLD_NAME}]
    assert [p["contextId"] for p in browser._client.sent("Runtime.evaluate")] == [7, 7]


async def test_evaluate_in_the_main_world_only_on_request():
    browser = make_browser()
    browser._client = RecordingCDP({"Runtime.evaluate": {"result": {"value": 1}}})  # type: ignore[assignment]
    await browser.evaluate("window.__data", isolated=False)
    await browser.wait_for_function("window.__data", isolated=False, timeout=1)
    assert not browser._client.sent("Page.createIsolatedWorld")
    assert all("contextId" not in p for p in browser._client.sent("Runtime.evaluate"))


async def test_the_isolated_world_is_made_again_after_a_navigation():
    class Gone(RecordingCDP):
        worlds = 0

        async def send(self, method, params=None, session_id=None):
            if method == "Page.createIsolatedWorld":
                self.worlds += 1
                return {"executionContextId": self.worlds}
            if method == "Runtime.evaluate" and params["contextId"] < self.worlds:
                raise CDPError("Cannot find context with specified id")
            return await super().send(method, params, session_id)

    browser = make_browser()
    browser._frame_id = "F"
    browser._client = Gone({"Runtime.evaluate": {"result": {"value": 1}}})  # type: ignore[assignment]
    await browser.evaluate("1")
    browser._on_lifecycle({"name": "init", "frameId": "F", "loaderId": "L2"})  # a new document
    await browser.evaluate("1")
    assert browser._client.worlds == 2
    # or the document changed under us before the event arrived: once more, then
    browser._client.worlds = 3  # the world we hold, 2, is gone
    await browser.evaluate("1")
    assert browser._client.worlds == 4


def test_a_bare_string_of_url_patterns_is_refused():
    # a str is a Sequence too: "*.png" would become "*", ".", "p"... and "*" blocks everything
    with pytest.raises(TypeError, match="list of strings"):
        make_browser(block_urls="*.png")
