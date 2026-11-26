import asyncio
import logging

import pytest

from conftest import PostsViaSend
from surfsky.browser import browser as mod
from surfsky.browser import page as page_mod
from surfsky.browser.browser import Browser
from surfsky.browser.cdp import CDPError
from surfsky.browser.page import Page
from surfsky.errors import BrowserTimeoutError, PageClosedError
from surfsky.types import Session

MAIN = {"type": "page", "targetId": "T", "url": "about:blank"}
POPUP = {"type": "page", "targetId": "P", "url": ""}  # a fresh popup has no URL yet


class AttachingCDP(PostsViaSend):
    """Speaks the auto-attach handshake: ``Target.setAutoAttach`` reports every
    scripted target, ``attach()`` reports one that opened later, as a popup
    would, and ``detach()`` takes one away. Records every command with the
    session it went out on."""

    def __init__(self, targets: list[dict] | None = None) -> None:
        self.targets = targets if targets is not None else [MAIN]
        self.calls: list[tuple[str, dict, str | None]] = []
        self.handlers: dict = {}
        self.connected = True
        self.delay: dict[str, float] = {}  # method -> seconds before it answers
        self.rejected: dict[str, str] = {}  # method -> session it fails on
        self.replies: dict[str, dict | Exception] = {}  # method -> its answer
        self.loads = True  # whether a navigation reaches load on its own
        self.during_dispose: list[dict] = []  # pages another client opens meanwhile
        self.statuses: dict[str, int] = {}  # target -> its document's response status
        self.silent: set[str] = set()  # sessions that never answer: a busy or closing tab
        self._sessions = 0
        self._targets: dict[str, str] = {}  # session -> target, for events
        self._contexts: dict[str, str | None] = {}  # session -> browser context

    def on(self, event, handler) -> None:
        self.handlers[event] = handler

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        self.connected = False

    def attach(self, info: dict, *, waiting: bool = False) -> str:
        self._sessions += 1
        session = f"S{self._sessions}"
        self._targets[session] = info["targetId"]
        self._contexts[session] = info.get("browserContextId")
        self.handlers["Target.attachedToTarget"](
            {"sessionId": session, "targetInfo": info, "waitingForDebugger": waiting},
            None,
        )
        return session

    def detach(self, session: str, target: str) -> None:
        self.handlers["Target.detachedFromTarget"](
            {"sessionId": session, "targetId": target}, None
        )

    def sent(self, method: str) -> list[tuple[dict, str | None]]:
        return [(params, session) for m, params, session in self.calls if m == method]

    async def send(self, method, params=None, session_id=None):
        self.calls.append((method, params or {}, session_id))
        if session_id in self.silent:
            await asyncio.Event().wait()
        if seconds := self.delay.get(method):
            await asyncio.sleep(seconds)
        if method in self.rejected and self.rejected[method] == session_id:
            raise RuntimeError(f"{method} rejected")
        if (reply := self.replies.get(method)) is not None:
            if isinstance(reply, Exception):
                raise reply
            return reply
        match method:
            case "Target.setAutoAttach":
                for info in self.targets:
                    self.attach(info)
            case "Target.createBrowserContext":
                return {"browserContextId": "C1"}
            case "Target.disposeBrowserContext":
                for info in self.during_dispose:
                    self.attach(info, waiting=True)
                for session, context in list(self._contexts.items()):
                    if context == params["browserContextId"]:
                        self.detach(session, self._targets[session])
            case "Target.createTarget":
                target = f"T{self._sessions + 1}"
                page = {"type": "page", "targetId": target, "url": "about:blank"}
                page["browserContextId"] = params.get("browserContextId")
                self.attach(page, waiting=True)  # Chrome reports it before it replies
                return {"targetId": target}
            case "Target.getTargetInfo":
                target = params["targetId"]
                return {"targetInfo": {"url": f"https://{target}.test/", "title": target}}
            case "Page.createIsolatedWorld":
                return {"executionContextId": 1}
            case "Runtime.evaluate":  # about:blank reads 0
                return {"result": {"value": self.statuses.get(self._targets[session_id], 0)}}
            case "Page.navigate":
                if self.loads:
                    self.handlers["Page.lifecycleEvent"](
                        {"name": "load", "frameId": self._targets[session_id], "loaderId": "L"},
                        session_id,
                    )
                return {"loaderId": "L"}
        return {}


class PausedCDP(AttachingCDP):
    """A target paused on start, as Chrome really behaves: commands on its
    session are received in order but answered only once
    ``Runtime.runIfWaitingForDebugger`` reaches it."""

    def __init__(self) -> None:
        super().__init__()
        self.paused_session: str | None = None
        self._held: list[tuple[asyncio.Future, object]] = []

    async def post(self, method, params=None, session_id=None):
        result = await super().send(method, params, session_id)  # records, in wire order
        reply = asyncio.get_running_loop().create_future()
        # None is the browser session, not "nothing is paused": guard it
        paused = self.paused_session is not None and session_id == self.paused_session
        if paused and method != "Runtime.runIfWaitingForDebugger":
            self._held.append((reply, result))
            return 0, reply
        reply.set_result(result)
        if paused:  # the resume lets everything it was holding answer, and after
            self.paused_session = None  # it the target behaves like any other
            for held, value in self._held:
                held.set_result(value)
            self._held.clear()
        return 0, reply

    async def send(self, method, params=None, session_id=None):
        # the pause has to bite here too, or a setup that awaits each command in
        # turn would sail through the fake and the deadlock would go unnoticed
        _, reply = await self.post(method, params, session_id)
        return await reply


async def test_a_paused_popup_does_not_deadlock_on_its_own_pause(monkeypatch):
    # a window the page opens attaches paused and answers nothing until it is
    # resumed; a setup that awaited Page.enable first would hang until the
    # command timeout and leave the popup unusable
    fake = PausedCDP()
    monkeypatch.setattr(mod, "CDPClient", lambda ws, **kw: fake)
    async with make_browser(command_timeout=1) as browser:
        fake.paused_session = "S2"
        fake.attach(POPUP, waiting=True)
        popup = browser.pages[-1]
        # the frame every event is keyed by is known before the setup answers
        assert popup._frame_id == "P"
        assert await popup.title() == "P"  # setup finished, so the page is usable
        # the arming commands reached Chrome before the resume let the page run
        on_popup = [m for m, _, s in fake.calls if s == "S2"]
        armed_at = on_popup.index("Page.setLifecycleEventsEnabled")
        assert armed_at < on_popup.index("Runtime.runIfWaitingForDebugger")


@pytest.fixture
def cdp(monkeypatch) -> AttachingCDP:
    fake = AttachingCDP()
    monkeypatch.setattr(mod, "CDPClient", lambda ws, **kw: fake)
    return fake


def make_browser(**kwargs) -> Browser:
    return Browser(Session(internal_uuid="s1", ws_url="wss://fake/proxy/s1"), **kwargs)


async def settle() -> None:
    await asyncio.sleep(0.01)  # let spawned handler tasks run


async def test_connect_takes_the_first_web_page_through_auto_attach(cdp):
    async with make_browser() as browser:
        [(attach, on_browser)] = cdp.sent("Target.setAutoAttach")
        assert on_browser is None
        assert attach["autoAttach"] and attach["waitForDebuggerOnStart"] and attach["flatten"]
        assert browser.target_id == "T"
        assert browser.pages == [browser]
        await settle()
        assert cdp.sent("Fetch.enable") == []  # nothing to block, nothing paused
        assert cdp.sent("Page.enable") == [({}, "S1")]
        assert browser._frame_id == "T"
        assert "Target.attachToTarget" not in [m for m, _, _ in cdp.calls]


async def test_connect_creates_a_page_when_the_session_has_none(cdp):
    cdp.targets = []
    async with make_browser() as browser:
        assert cdp.sent("Target.createTarget") == [({"url": "about:blank"}, None)]
        assert browser.target_id == "T1"
        assert browser.pages == [browser]


async def test_targets_that_are_not_web_pages_are_detached(cdp):
    cdp.targets = [
        {"type": "page", "targetId": "EXT", "url": "chrome-extension://abc/options.html"},
        {"type": "service_worker", "targetId": "SW", "url": "https://a.test/sw.js"},
        MAIN,
    ]
    async with make_browser() as browser:
        await settle()
        assert browser.target_id == "T"
        assert browser.pages == [browser]
        assert cdp.sent("Target.detachFromTarget") == [
            ({"sessionId": "S1"}, None),
            ({"sessionId": "S2"}, None),
        ]


async def test_the_startup_tab_is_reused_not_replaced(cdp):
    cdp.targets = [{"type": "page", "targetId": "T", "url": "chrome://newtab/"}]
    async with make_browser() as browser:
        await settle()
        assert browser.target_id == "T"
        assert browser.pages == [browser]
        assert "Target.createTarget" not in [method for method, _, _ in cdp.calls]


async def test_a_decorated_startup_tab_is_still_the_startup_tab(cdp):
    cdp.targets = [{"type": "page", "targetId": "T", "url": "chrome://new-tab-page/?x=1"}]
    async with make_browser() as browser:
        await settle()
        assert browser.target_id == "T"
        assert "Target.createTarget" not in [method for method, _, _ in cdp.calls]


async def test_a_start_page_opened_after_connect_is_detached(cdp):
    async with make_browser() as browser:
        cdp.attach({"type": "page", "targetId": "N", "url": "chrome://newtab/"})
        await settle()
        assert browser.pages == [browser]
        assert cdp.sent("Target.detachFromTarget") == [({"sessionId": "S2"}, None)]


async def test_another_chrome_page_is_still_detached(cdp):
    cdp.targets = [{"type": "page", "targetId": "SET", "url": "chrome://settings/"}, MAIN]
    async with make_browser() as browser:
        await settle()
        assert browser.target_id == "T"
        assert cdp.sent("Target.detachFromTarget") == [({"sessionId": "S1"}, None)]


async def test_a_detach_that_never_answers_ends_its_task(cdp, caplog):
    caplog.set_level(logging.DEBUG, logger="surfsky")
    cdp.delay["Target.detachFromTarget"] = 5
    async with make_browser(command_timeout=0.05) as browser:
        running = set(browser._pending)  # the keepalive loop, which never finishes
        cdp.attach({"type": "service_worker", "targetId": "SW", "url": ""})
        [detach] = set(browser._pending) - running
        assert await asyncio.wait_for(detach, 1) is None
    assert "the target did not detach" in caplog.text


async def test_a_paused_target_that_is_not_ours_is_resumed_before_it_is_detached(cdp):
    async with make_browser():
        cdp.attach({"type": "service_worker", "targetId": "SW", "url": ""}, waiting=True)
        await settle()
        assert [m for m, _, s in cdp.calls if s == "S2"] == ["Runtime.runIfWaitingForDebugger"]
        assert cdp.sent("Target.detachFromTarget") == [({"sessionId": "S2"}, None)]


BUSY = {"type": "page", "targetId": "B", "url": "https://busy.test/", "browserContextId": "C0"}


async def test_a_browser_in_a_new_context_leaves_the_pages_of_other_contexts_alone(cdp):
    cdp.targets = [BUSY]
    async with make_browser(new_context=True) as browser:
        await settle()
        assert browser.browser_context_id == "C1"
        assert cdp.sent("Target.createTarget") == [
            ({"url": "about:blank", "browserContextId": "C1"}, None)
        ]
        assert browser.target_id == "T2"
        assert browser.pages == [browser]
        assert [m for m, _, s in cdp.calls if s == "S1"] == []  # not set up
        assert cdp.sent("Target.detachFromTarget") == [({"sessionId": "S1"}, None)]


async def test_a_browser_in_a_new_context_takes_only_the_pages_that_open_in_it(cdp):
    cdp.targets = []
    async with make_browser(new_context=True) as browser:
        cdp.attach({**BUSY, "url": ""}, waiting=True)
        cdp.attach({**POPUP, "browserContextId": "C1"}, waiting=True)  # S3
        page = await browser.new_page()
        await settle()
        assert [p.target_id for p in browser.pages] == ["T1", "P", page.target_id]
        assert cdp.sent("Target.createTarget")[-1] == (
            {"url": "about:blank", "newWindow": True, "browserContextId": "C1"},
            None,
        )
        assert [m for m, _, s in cdp.calls if s == "S2"] == ["Runtime.runIfWaitingForDebugger"]
        assert cdp.sent("Target.detachFromTarget") == [({"sessionId": "S2"}, None)]


async def test_a_page_another_client_opens_while_the_context_is_disposed_is_resumed(cdp):
    cdp.targets = []
    cdp.during_dispose = [{**BUSY, "url": ""}]
    async with make_browser(new_context=True):
        pass
    [session] = [s for s, target in cdp._targets.items() if target == "B"]
    assert ("Runtime.runIfWaitingForDebugger", {}, session) in cdp.calls


@pytest.mark.parametrize("closing", [False, True], ids=["busy", "closing"])
async def test_another_clients_page_that_never_answers_does_not_hold_up_ours(cdp, closing):
    cdp.targets = [BUSY]
    cdp.silent.add("S1")
    async with asyncio.timeout(0.5), make_browser() as browser:
        if closing:
            cdp.detach("S1", "B")
        page = await browser.new_page()
        assert page.target_id == "T2" and await page.title() == "T2"


async def test_closing_a_browser_in_a_new_context_disposes_the_context(cdp, caplog):
    async with make_browser(new_context=True):
        pass
    assert cdp.sent("Target.disposeBrowserContext") == [({"browserContextId": "C1"}, None)]
    assert "page target gone" not in caplog.text


async def test_a_popup_is_listed_and_driven_on_its_own_session(cdp):
    async with make_browser() as browser:
        cdp.attach(POPUP, waiting=True)
        popup = browser.pages[-1]
        assert isinstance(popup, Page) and popup is not browser
        assert popup.target_id == "P" and not popup.closed
        assert await popup.url() == "https://P.test/"
        assert cdp.sent("Target.getTargetInfo")[-1] == ({"targetId": "P"}, "S2")
        await popup.click("#go")
        assert cdp.sent("Human.click") == [({"selector": "#go"}, "S2")]


async def test_a_paused_popup_is_set_up_before_it_runs_and_before_it_is_driven(cdp):
    async with make_browser() as browser:
        cdp.delay["Page.setLifecycleEventsEnabled"] = 0.02
        cdp.attach(POPUP, waiting=True)
        await browser.pages[-1].title()
        assert [m for m, _, s in cdp.calls if s == "S2"] == [
            "Page.enable",
            "Page.setLifecycleEventsEnabled",
            "Runtime.runIfWaitingForDebugger",  # last: it lets the document run
            "Target.getTargetInfo",
        ]


async def test_a_popup_whose_setup_failed_says_so_when_used(cdp):
    async with make_browser() as browser:
        cdp.rejected["Page.setLifecycleEventsEnabled"] = "S2"
        cdp.attach(POPUP, waiting=True)
        with pytest.raises(RuntimeError, match="Page.setLifecycleEventsEnabled rejected"):
            await browser.pages[-1].title()
        assert browser.connected  # the main page is unaffected


async def test_new_page_opens_a_window_and_returns_it_ready(cdp):
    async with make_browser() as browser:
        page = await browser.new_page()
        assert cdp.sent("Target.createTarget") == [
            ({"url": "about:blank", "newWindow": True}, None)
        ]
        assert browser.pages == [browser, page]
        assert page.target_id == "T2"
        assert ("Runtime.runIfWaitingForDebugger", {}, "S2") in cdp.calls


async def test_goto_on_a_popup_waits_for_its_own_document(cdp):
    async with make_browser() as browser:
        cdp.attach(POPUP)
        popup = browser.pages[-1]
        await popup.goto("https://x.test", timeout=1)
        assert cdp.sent("Page.navigate") == [({"url": "https://x.test"}, "S2")]
        assert browser._waiter is None and popup._waiter is None


async def test_a_blocked_request_in_a_popup_is_answered_on_the_popup_session(cdp):
    async with make_browser(block_resources={"image"}) as browser:
        cdp.attach(POPUP)
        popup = browser.pages[-1]
        await popup.url()  # set up
        cdp.handlers["Fetch.requestPaused"]({"requestId": "r1"}, "S2")
        await settle()
        assert cdp.sent("Fetch.failRequest") == [
            ({"requestId": "r1", "errorReason": "BlockedByClient"}, "S2")
        ]


@pytest.mark.parametrize(("response_status", "status"), [(404, 404), (0, None)])
async def test_status_is_the_documents_response_status(cdp, response_status, status):
    cdp.statuses["T"] = response_status
    async with make_browser() as browser:
        assert await browser.status() == status


async def test_a_popup_reports_its_own_status(cdp):
    cdp.statuses["P"] = 503
    async with make_browser() as browser:
        cdp.attach(POPUP)
        assert (await browser.pages[-1].status(), await browser.status()) == (503, None)


async def test_an_allowed_url_loads_although_its_type_is_blocked(cdp):
    allowed = ["challenges.cloudflare.com"]
    async with make_browser(block_resources={"image"}, allow_urls=allowed):
        paused = cdp.handlers["Fetch.requestPaused"]
        paused({"requestId": "r1", "request": {"url": "https://challenges.cloudflare.com/a.png"}}, "S1")
        paused({"requestId": "r2", "request": {"url": "https://x.test/a.png"}}, "S1")
        await settle()
        assert cdp.sent("Fetch.continueRequest") == [({"requestId": "r1"}, "S1")]
        assert cdp.sent("Fetch.failRequest") == [
            ({"requestId": "r2", "errorReason": "BlockedByClient"}, "S1")
        ]


async def test_a_popup_the_site_closes_drops_out_and_refuses_commands(cdp):
    async with make_browser() as browser:
        session = cdp.attach(POPUP)
        popup = browser.pages[-1]
        cdp.detach(session, "P")
        assert popup.closed
        assert browser.pages == [browser]
        assert not browser.should_recycle  # only the main page going away retires it
        with pytest.raises(RuntimeError, match="page is closed"):
            await popup.title()


async def test_a_closed_popup_stops_capturing_without_raising(cdp):
    async with make_browser() as browser:
        session = cdp.attach(POPUP)
        popup = browser.pages[-1]
        await popup.capture_responses("/api/")
        cdp.detach(session, "P")
        await popup.stop_capturing()
        with pytest.raises(RuntimeError, match="capture_responses"):
            await popup.wait_for_response("/api/")


async def test_a_crashed_popup_counts_as_closed(cdp):
    async with make_browser() as browser:
        cdp.attach(POPUP)
        popup = browser.pages[-1]
        cdp.handlers["Inspector.targetCrashed"]({}, "S2")
        assert popup.closed
        with pytest.raises(RuntimeError, match="the page crashed"):
            await popup.send("Page.reload")
        assert browser.pages == [browser]


async def test_the_main_page_going_away_still_retires_the_browser(cdp):
    async with make_browser() as browser:
        cdp.attach(POPUP)
        cdp.detach("S1", "T")
        assert browser.closed and browser.should_recycle
        assert browser.pages == [browser.pages[0]] and browser.pages[0].target_id == "P"


async def test_close_closes_the_target(cdp):
    async with make_browser() as browser:
        cdp.attach(POPUP)
        popup = browser.pages[-1]
        await popup.close()
        assert cdp.sent("Target.closeTarget") == [({"targetId": "P"}, None)]
        assert popup.closed
        assert browser.pages == [browser]
        await popup.close()
        assert len(cdp.sent("Target.closeTarget")) == 1


async def test_close_and_new_page_time_out_as_browser_timeouts(cdp):
    async with make_browser(command_timeout=0.05) as browser:
        cdp.attach(POPUP)
        cdp.delay["Target.closeTarget"] = 1
        with pytest.raises(BrowserTimeoutError):
            await browser.pages[-1].close()
        cdp.delay["Target.createTarget"] = 1
        with pytest.raises(BrowserTimeoutError):
            await browser.new_page()


async def test_wait_for_page_returns_what_the_action_opened(cdp):
    async with make_browser() as browser:
        cdp.attach(POPUP)  # already open: not the one wanted
        later = {"type": "page", "targetId": "P2", "url": ""}

        async def click_that_opens_after_an_async_step():
            asyncio.get_running_loop().call_later(0.02, cdp.attach, later)

        popup = await browser.wait_for_page(click_that_opens_after_an_async_step(), timeout=1)
        assert popup.target_id == "P2" and browser.pages[-1] is popup


async def test_wait_for_page_takes_a_page_that_attached_during_the_action(cdp):
    async with make_browser() as browser:

        async def click():
            cdp.attach(POPUP, waiting=True)  # Human.click returns after the window opened

        popup = await browser.wait_for_page(click(), timeout=1)
        assert popup.target_id == "P" and popup is not browser


async def test_wait_for_page_times_out_as_a_browser_timeout(cdp):
    async with make_browser() as browser:

        async def nothing():
            return None

        with pytest.raises(BrowserTimeoutError, match="no page opened"):
            await browser.wait_for_page(nothing(), timeout=0.05)


async def test_local_waits_wake_on_the_event_not_on_the_next_tick(cdp, monkeypatch):
    monkeypatch.setattr(page_mod, "POLL_INTERVAL", 5)
    loop = asyncio.get_running_loop()
    async with make_browser() as browser:
        later = {"type": "page", "targetId": "P2", "url": ""}

        async def click() -> None:
            loop.call_later(0.02, cdp.attach, later)

        async with asyncio.timeout(1):
            popup = await browser.wait_for_page(click(), timeout=10)
            assert popup.target_id == "P2"

            loop.call_later(
                0.02,
                cdp.handlers["Page.lifecycleEvent"],
                {"name": "load", "frameId": "P2", "loaderId": "L"},
                popup._session_id,
            )
            await popup.wait_for_load_state(timeout=10)

            wait = asyncio.create_task(popup.wait_for_load_state("networkidle", timeout=10))
            loop.call_later(0.02, cdp.detach, popup._session_id, "P2")
            with pytest.raises(PageClosedError):
                await wait


async def test_a_local_wait_still_notices_what_no_handler_reported(cdp):
    async with make_browser() as browser:
        asyncio.get_running_loop().call_later(0.02, browser._milestones.add, "load")
        await browser.wait_for_load_state(timeout=1)


async def test_bring_to_front_activates_the_page(cdp):
    async with make_browser() as browser:
        cdp.attach(POPUP)
        await browser.pages[-1].bring_to_front()
        assert cdp.sent("Page.bringToFront") == [({}, "S2")]


async def test_a_dropped_connection_fails_every_page_navigation(cdp):
    async with make_browser() as browser:
        cdp.attach(POPUP)
        popup = browser.pages[-1]
        cdp.loads = False
        goto = asyncio.create_task(popup.goto("https://x.test", timeout=5))
        await settle()
        browser._on_disconnect()
        with pytest.raises(CDPError, match="connection closed"):
            await goto


@pytest.fixture
def no_dialog_pause(monkeypatch) -> None:
    monkeypatch.setattr(page_mod, "DIALOG_DELAY", (0.0, 0.0))


async def test_a_dialog_is_answered_after_a_human_pause(cdp, monkeypatch):
    # alert() returning the instant it opened is a tell
    monkeypatch.setattr(page_mod, "DIALOG_DELAY", (0.05, 0.05))
    async with make_browser():
        cdp.handlers["Page.javascriptDialogOpening"]({"type": "alert", "message": "hi"}, "S1")
        await settle()
        assert not cdp.sent("Page.handleJavaScriptDialog")
        await asyncio.sleep(0.1)
        assert cdp.sent("Page.handleJavaScriptDialog") == [({"accept": False}, "S1")]


async def test_dialogs_are_dismissed_and_beforeunload_accepted(cdp, no_dialog_pause):
    # an open dialog would otherwise hang every command until the timeout
    async with make_browser():
        cdp.attach(POPUP)
        dialog = cdp.handlers["Page.javascriptDialogOpening"]
        dialog({"type": "alert", "message": "hi"}, "S2")
        dialog({"type": "beforeunload", "message": ""}, "S1")
        await settle()
        assert cdp.sent("Page.handleJavaScriptDialog") == [
            ({"accept": False}, "S2"),
            ({"accept": True}, "S1"),
        ]


async def test_on_dialog_decides_and_can_answer_a_prompt(cdp, no_dialog_pause):
    async with make_browser() as browser:
        seen: list[tuple[str, str]] = []

        def decide(kind: str, message: str) -> bool | str:
            seen.append((kind, message))
            return "42" if kind == "prompt" else True

        browser.on_dialog = decide
        cdp.attach(POPUP)  # popups follow the browser's handler
        dialog = cdp.handlers["Page.javascriptDialogOpening"]
        dialog({"type": "confirm", "message": "sure?"}, "S1")
        dialog({"type": "prompt", "message": "age?"}, "S2")
        await settle()
        assert seen == [("confirm", "sure?"), ("prompt", "age?")]
        assert cdp.sent("Page.handleJavaScriptDialog") == [
            ({"accept": True}, "S1"),
            ({"accept": True, "promptText": "42"}, "S2"),
        ]


async def test_wait_for_load_knows_the_state_chrome_replays_on_attach(cdp):
    # enabling lifecycle events replays the current document's milestones
    async with make_browser() as browser:
        lifecycle = cdp.handlers["Page.lifecycleEvent"]
        lifecycle({"name": "load", "frameId": "T", "loaderId": "L0"}, "S1")
        await browser.wait_for_load_state(timeout=0.5)


async def test_wait_for_load_waits_for_the_newest_document(cdp):
    async with make_browser() as browser:
        lifecycle = cdp.handlers["Page.lifecycleEvent"]
        lifecycle({"name": "load", "frameId": "T", "loaderId": "L0"}, "S1")
        lifecycle({"name": "init", "frameId": "T", "loaderId": "L1"}, "S1")  # a click navigated
        lifecycle({"name": "load", "frameId": "child", "loaderId": "L9"}, "S1")  # an iframe, not it
        with pytest.raises(BrowserTimeoutError, match="did not reach 'load'"):
            await browser.wait_for_load_state(timeout=0.05)
        lifecycle({"name": "DOMContentLoaded", "frameId": "T", "loaderId": "L1"}, "S1")
        await browser.wait_for_load_state(state="domcontentloaded", timeout=0.5)
        with pytest.raises(BrowserTimeoutError):
            await browser.wait_for_load_state(timeout=0.05)
        lifecycle({"name": "load", "frameId": "T", "loaderId": "L1"}, "S1")
        await browser.wait_for_load_state(timeout=0.5)


async def test_a_wait_on_a_page_the_site_closes_ends_at_once(cdp):
    # wait_for_load_state only watches local state: without the check it ran to
    # its deadline after the popup was gone
    async with make_browser() as browser:
        session = cdp.attach(POPUP)
        popup = browser.pages[-1]
        wait = asyncio.create_task(popup.wait_for_load_state(timeout=5))
        await settle()
        cdp.detach(session, "P")
        with pytest.raises(PageClosedError):
            await wait


async def test_pass_challenge_sends_one_command_and_maps_the_reply(cdp):
    async with make_browser() as browser:
        cdp.replies["Captcha.solve"] = {
            "status": "success", "type": "turnstile", "usage": {"cost_usd": 0.002},
            "challenge": "solved", "antibot": "cloudflare", "reason": None,
        }
        result = await browser.pass_challenge(timeout=20, solve=False)
        assert cdp.sent("Captcha.solve") == [
            ({"challengeOnly": True, "solve": False, "timeout": 20_000}, "S1")
        ]
        assert (result.status, result.antibot, result.reason, result.cost_usd) == (
            "solved", "cloudflare", None, 0.002,
        )


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"challenge": "none", "antibot": None, "reason": None}, ("none", None, None)),
        ({"challenge": "passed", "antibot": "datadome", "reason": None}, ("passed", "datadome", None)),
        (
            {"challenge": "not_solved", "antibot": "cloudflare", "reason": "no_solver"},
            ("not_solved", "cloudflare", "no_solver"),
        ),
        ({"challenge": "blocked", "antibot": "akamai", "reason": None}, ("blocked", "akamai", None)),
    ],
)
async def test_pass_challenge_maps_every_status(cdp, reply, expected):
    async with make_browser() as browser:
        cdp.replies["Captcha.solve"] = reply
        result = await browser.pass_challenge()
        assert cdp.sent("Captcha.solve") == [({"challengeOnly": True, "solve": True}, "S1")]
        assert (result.status, result.antibot, result.reason) == expected
        assert result.cost_usd is None


async def test_pass_challenge_keeps_any_other_command_error(cdp):
    async with make_browser() as browser:
        cdp.replies["Captcha.solve"] = CDPError("Captcha solving failed", code=-32000)
        with pytest.raises(CDPError, match="Captcha.solve: Captcha solving failed"):
            await browser.pass_challenge()


async def test_pass_challenge_outlasts_the_command_timeout(cdp):
    async with make_browser(command_timeout=0.05) as browser:
        cdp.replies["Captcha.solve"] = {"challenge": "passed", "antibot": None, "reason": None}
        cdp.delay["Captcha.solve"] = 0.2
        assert (await browser.pass_challenge(timeout=1)).status == "passed"


async def test_a_popup_captures_its_own_responses(cdp):
    async with make_browser() as browser:
        session = cdp.attach(POPUP)
        popup = browser.pages[-1]
        await popup.capture_responses("/api/")
        assert ({}, session) in cdp.sent("Network.enable")
        response = {"url": "https://P.test/api/x", "status": 201}
        cdp.handlers["Network.responseReceived"]({"requestId": "R1", "response": response}, session)
        cdp.handlers["Network.loadingFinished"]({"requestId": "R1"}, session)
        assert (await popup.wait_for_response("/api/", timeout=1)).status == 201
        assert browser.responses == []
