import asyncio
import base64
import json
import logging
import random
import re
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from ..errors import BrowserTimeoutError, PageClosedError
from ..types import ChallengeResult, Cookie, WaitUntil
from .actions import Actions
from .cdp import CDPClient, CDPError

if TYPE_CHECKING:
    from .browser import Browser

logger = logging.getLogger("surfsky")

POLL_INTERVAL = 0.1

LIFECYCLE_EVENT = {
    "commit": "commit",
    "domcontentloaded": "DOMContentLoaded",
    "load": "load",
    "networkidle": "networkIdle",
}

WORLD_NAME = "utility"

DIALOG_DELAY = (0.6, 1.4)

CHALLENGE_TIMEOUT = 45.0
# seconds the reply may take past that deadline
CHALLENGE_REPLY_MARGIN = 10.0

FUNCTION = re.compile(r"^\s*(async\s+)?(function\b|\([^()]*\)\s*=>|[\w$]+\s*=>)")

# what Chrome answers once the isolated world is gone
WORLD_GONE = ("Cannot find context", "does not belong to the document")

NAVIGATED = "the page navigated while the command ran."

SELECT_STATE = """function () {
  const box = e => {
    const r = e.getBoundingClientRect();
    return {x: r.x, y: r.y, width: r.width, height: r.height};
  };
  const listbox = this.multiple || this.size > 1;
  const options = Array.from(this.options, o => ({
    value: o.value, label: o.label, text: o.text, selected: o.selected,
    disabled: o.matches(":disabled"), hidden: getComputedStyle(o).display === "none",
    box: listbox ? box(o) : null,
  }));
  return {
    listbox, open: this.matches(":open"), box: box(this), viewport: innerHeight, options,
  };
}"""

INNER_TEXT = "function () { return this.innerText }"

MATCHES = "function (s) { return this.nodeType === 1 && (s == null || this.matches(s)) }"

IS_FOCUSED = "function () { return this.getRootNode().activeElement === this }"

IS_OPEN = "function () { return this.matches(':open') }"

IS_MAC = "navigator.platform.startsWith('Mac')"

RESPONSE_STATUS = 'performance.getEntriesByType("navigation")[0]?.responseStatus'

DialogHandler = Callable[[str, str], bool | str | None]


def cookie_param(cookie: Cookie | dict[str, Any]) -> dict[str, Any]:
    if isinstance(cookie, Cookie):
        cookie = cookie.model_dump(by_alias=True, exclude_none=True)
    if (expires := cookie.get("expirationDate")) is not None:
        cookie = {"expires": expires, **cookie}
    return cookie


def as_xpath(selector: str) -> str | None:
    stripped = selector.strip()
    if not stripped.startswith(("xpath=", "//", "..")):
        return None
    return stripped.removeprefix("xpath=")


def remote_result(result: dict[str, Any], what: str) -> dict[str, Any]:
    if details := result.get("exceptionDetails"):
        exception = details.get("exception") or {}
        raise CDPError(
            f"{what} failed: {exception.get('description') or details.get('text')}"
        )
    return result["result"]


def command_failed(method: str, params: dict[str, Any] | None, exc: CDPError) -> CDPError:
    where = method
    if selector := (params or {}).get("selector"):
        where = f"{method} {selector!r}"
    if "Could not find node with given id" in str(exc):
        return CDPError(f"{where}: {NAVIGATED}", code=exc.code)
    return CDPError(f"{where}: {exc}", code=exc.code)


@asynccontextmanager
async def deadline(timeout: float | None, message: str) -> AsyncIterator[None]:
    try:
        async with asyncio.timeout(timeout):
            yield
    except TimeoutError as exc:
        if isinstance(exc, BrowserTimeoutError):
            raise
        raise BrowserTimeoutError(f"{message} within {timeout}s") from exc


@dataclass
class CapturedResponse:
    url: str
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.body)


class NavWaiter:
    """The lifecycle wait of one ``goto``"""

    def __init__(self, milestone: str) -> None:
        self.milestone = milestone
        self.done = asyncio.Event()
        self.error: str | None = None
        self.loader_id: str | None = None
        self.created: list[str] = []
        self.reached: set[str] = set()

    def follow(self, loader_id: str) -> bool:
        if loader_id in self.created:
            loader_id = self.created[-1]  # already replaced by a newer document
        self.loader_id = loader_id
        return loader_id in self.reached

    def follow_newest(self) -> bool:
        if self.created:
            return self.follow(self.created[-1])
        self.loader_id = ""  # any init from here on is ours
        return False

    def observe(self, name: Any, loader_id: Any) -> None:
        if self.done.is_set() or not loader_id:
            return
        if name == "init":
            if self.loader_id is None:
                self.created.append(loader_id)
            elif loader_id != self.loader_id:
                self.loader_id = loader_id  # a newer document replaced ours
        elif name == self.milestone:
            if self.loader_id is None:
                self.reached.add(loader_id)
            elif loader_id == self.loader_id:
                self.done.set()

    def fail(self, reason: str) -> None:
        self.error = reason
        self.done.set()


class Page(Actions):
    def __init__(self, browser: "Browser", target_id: str, session_id: str) -> None:
        self._browser = browser
        self._target_id = target_id
        self._session_id = session_id
        self._frame_id = ""
        self._closed = False
        self._crashed = False
        self.on_dialog: DialogHandler | None = None
        self._loader_id: str | None = None  # the main frame's newest document
        self._milestones: set[str] = set()  # the lifecycle events it reached
        self._world_id: int | None = None  # the isolated world's context
        self._root_id: int | None = None  # the document's root node
        self._root_lock = asyncio.Lock()
        self._ready = asyncio.Event()
        self._ready.set()
        self._setup_error: Exception | None = None
        self._waiter: NavWaiter | None = None
        self._storage_ready = False
        self._captures: list[str] = []
        self._responses: list[CapturedResponse] = []
        self._in_flight: dict[str, dict[str, Any]] = {}

    @property
    def cdp(self) -> CDPClient:
        return self._browser.cdp

    @property
    def target_id(self) -> str:
        return self._target_id

    @property
    def closed(self) -> bool:
        return self._closed

    async def send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        self._require_open()
        await self._wait_ready()
        return await self._send(method, params, timeout=timeout)

    def _require_open(self) -> None:
        if self._closed:
            raise PageClosedError(
                "the page crashed" if self._crashed else "page is closed"
            )

    async def _send(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> Any:
        limit = self._browser.command_timeout
        if limit is not None and timeout is not None:
            limit = max(limit, timeout)
        async with deadline(limit, f"{method} did not answer"):
            try:
                return await self.cdp.send(method, params, session_id=self._session_id)
            except CDPError as exc:
                raise command_failed(method, params, exc) from exc

    async def _wait_ready(self) -> None:
        await self._ready.wait()
        if self._setup_error is not None:
            raise self._setup_error

    async def _change(self) -> None:
        changed = self._browser._changed
        changed.clear()
        with suppress(TimeoutError):
            async with asyncio.timeout(POLL_INTERVAL):
                await changed.wait()

    async def _setup(self, waiting: bool) -> None:
        commands: list[tuple[str, dict[str, Any] | None]] = [
            ("Page.enable", None),
            ("Page.setLifecycleEventsEnabled", {"enabled": True}),
        ]
        if patterns := self._browser._fetch_patterns:
            commands.append(("Fetch.enable", {"patterns": patterns}))
        if waiting:
            commands.append(("Runtime.runIfWaitingForDebugger", None))
        posted: list[tuple[int, Any]] = []
        try:
            async with deadline(self._browser.command_timeout, "the page was not ready"):
                posted = [await self.cdp.post(*c, self._session_id) for c in commands]
                for (method, params), (_, reply) in zip(commands, posted, strict=True):
                    try:
                        await reply
                    except CDPError as exc:
                        raise command_failed(method, params, exc) from exc
        except Exception as exc:
            self._setup_error = exc
        finally:
            for _, reply in posted:
                reply.cancel()
            self._ready.set()

    async def close(self) -> None:
        if self._closed:
            return
        async with deadline(self._browser.command_timeout, "the page did not close"):
            await self.cdp.send("Target.closeTarget", {"targetId": self._target_id})
        self._browser._drop(self)

    async def bring_to_front(self) -> None:
        await self.send("Page.bringToFront")

    async def pass_challenge(
        self, *, timeout: float | None = None, solve: bool = True
    ) -> ChallengeResult:
        params: dict[str, Any] = {"challengeOnly": True, "solve": solve}
        if timeout is not None:
            params["timeout"] = round(timeout * 1000)
        self._require_open()
        await self._wait_ready()
        reply = await self._send(
            "Captcha.solve",
            params,
            timeout=(timeout or CHALLENGE_TIMEOUT) + CHALLENGE_REPLY_MARGIN,
        )
        return ChallengeResult(
            status=reply["challenge"],
            antibot=reply.get("antibot"),
            reason=reply.get("reason"),
            cost_usd=(reply.get("usage") or {}).get("cost_usd"),
        )

    async def wait_for_load_state(
        self, state: WaitUntil = "load", *, timeout: float = 30.0
    ) -> None:
        milestone = LIFECYCLE_EVENT[state]
        async with deadline(timeout, f"the page did not reach {state!r}"):
            while milestone not in self._milestones:
                self._require_open()
                await self._change()

    async def goto(
        self, url: str, *, wait_until: WaitUntil = "load", timeout: float = 30.0
    ) -> None:
        if self._waiter is not None:
            raise RuntimeError("navigation already in progress")
        self._waiter = waiter = NavWaiter(LIFECYCLE_EVENT[wait_until])
        try:
            async with deadline(
                timeout, f"navigation to {url} did not reach {wait_until!r}"
            ):
                result = await self.send("Page.navigate", {"url": url})
                if result.get("errorText"):
                    raise CDPError(f"navigation to {url} failed: {result['errorText']}")
                loader_id = result.get("loaderId")
                if wait_until == "commit" or loader_id is None:
                    return
                if not waiter.follow(loader_id):
                    await waiter.done.wait()
                if waiter.error is not None:
                    raise CDPError(waiter.error)
        finally:
            if self._waiter is waiter:
                self._waiter = None

    async def reload(
        self, *, wait_until: WaitUntil = "load", timeout: float = 30.0
    ) -> None:
        if self._waiter is not None:
            raise RuntimeError("navigation already in progress")
        self._waiter = waiter = NavWaiter(LIFECYCLE_EVENT[wait_until])
        try:
            async with deadline(timeout, f"reload did not reach {wait_until!r}"):
                await self.send("Page.reload")
                if not waiter.follow_newest():
                    await waiter.done.wait()
                if waiter.error is not None:
                    raise CDPError(waiter.error)
        finally:
            if self._waiter is waiter:
                self._waiter = None

    async def go_back(self, *, timeout: float = 30.0) -> str | None:
        return await self._history_step(-1, timeout)

    async def go_forward(self, *, timeout: float = 30.0) -> str | None:
        return await self._history_step(1, timeout)

    async def _history_step(self, delta: int, timeout: float) -> str | None:
        history = await self.send("Page.getNavigationHistory")
        entries = history["entries"]
        index = history["currentIndex"] + delta
        if not 0 <= index < len(entries):
            return None
        entry, previous = entries[index], await self.url()
        await self.send("Page.navigateToHistoryEntry", {"entryId": entry["id"]})
        async with deadline(timeout, "history did not move"):
            while True:
                with suppress(CDPError):
                    moved = await self.send("Page.getNavigationHistory")
                    if moved["currentIndex"] == index:
                        url = await self.url()
                        if url and (url == entry["url"] or url != previous):
                            return url
                await asyncio.sleep(POLL_INTERVAL)

    @property
    def responses(self) -> list[CapturedResponse]:
        return list(self._responses)

    async def capture_responses(self, *fragments: str) -> None:
        if not fragments:
            raise ValueError("capture_responses needs at least one URL fragment")
        self._require_open()
        enable = not self._captures
        self._captures.extend(fragments)
        if enable:
            await self.send("Network.enable")

    async def stop_capturing(self) -> None:
        if self._captures and not self._closed:
            await self.send("Network.disable")
        self._captures.clear()
        self._responses = []
        self._in_flight.clear()

    async def wait_for_response(
        self, fragment: str, *, timeout: float = 30.0
    ) -> CapturedResponse:
        if not self._captures:
            raise RuntimeError("call capture_responses() before the navigation")
        async with deadline(timeout, f"no response matching {fragment!r}"):
            while True:
                for response in self._responses:
                    if fragment in response.url:
                        return response
                self._require_open()
                await self._change()

    def _on_response(self, event: dict[str, Any]) -> None:
        response = event.get("response") or {}
        url = response.get("url", "")
        if any(fragment in url for fragment in self._captures):
            self._in_flight[event["requestId"]] = response

    def _on_body_ready(self, event: dict[str, Any]) -> None:
        response = self._in_flight.pop(event.get("requestId", ""), None)
        if response is not None:
            self._spawn(self._collect(event["requestId"], response, self._responses))

    async def _collect(
        self, request_id: str, response: dict[str, Any], into: list[CapturedResponse]
    ) -> None:
        body = b""
        try:
            result = await self.send("Network.getResponseBody", {"requestId": request_id})
            raw = result.get("body") or ""
            body = base64.b64decode(raw) if result.get("base64Encoded") else raw.encode()
        except Exception as exc:
            logger.debug("no body for %s: %s", response.get("url"), exc)
        into.append(
            CapturedResponse(
                url=response.get("url", ""),
                status=response.get("status", 0),
                headers=response.get("headers") or {},
                body=body,
            )
        )
        self._browser._changed.set()

    async def local_storage(self) -> dict[str, str]:
        return await self._storage(local=True)

    async def set_local_storage(self, values: Mapping[str, str]) -> None:
        await self._set_storage(values, local=True)

    async def session_storage(self) -> dict[str, str]:
        return await self._storage(local=False)

    async def set_session_storage(self, values: Mapping[str, str]) -> None:
        await self._set_storage(values, local=False)

    async def clear_cookies(self) -> None:
        await self.send("Network.clearBrowserCookies")

    async def _storage(self, *, local: bool) -> dict[str, str]:
        items = await self.send(
            "DOMStorage.getDOMStorageItems", {"storageId": await self._storage_id(local)}
        )
        return dict(items.get("entries") or [])

    async def _set_storage(self, values: Mapping[str, str], *, local: bool) -> None:
        storage_id = await self._storage_id(local)
        for key, value in values.items():
            await self.send(
                "DOMStorage.setDOMStorageItem",
                {"storageId": storage_id, "key": key, "value": value},
            )

    async def _storage_id(self, local: bool) -> dict[str, Any]:
        if not self._storage_ready:
            await self.send("DOMStorage.enable")
            self._storage_ready = True
        tree = await self.send("Page.getFrameTree")
        frame = tree["frameTree"]["frame"]
        storage_id: dict[str, Any] = {"isLocalStorage": local}
        if key := frame.get("storageKey"):
            storage_id["storageKey"] = key
        else:
            storage_id["securityOrigin"] = frame["securityOrigin"]
        return storage_id

    async def evaluate(
        self,
        expression: str,
        *args: Any,
        isolated: bool = True,
        await_promise: bool = True,
    ) -> Any:
        """Run script in the page.
        It runs in an isolated world: the page's DOM, but not its globals, so
        the page's own script cannot see the call or hook it. Page variables
        (``window.__data``) need ``isolated=False``, the main world, where a
        site that hooks the natives can notice.
        """
        if args:
            expression = f"({expression})(...{json.dumps(list(args))})"
        elif FUNCTION.match(expression):
            expression = f"({expression})()"
        remote = await self._evaluate(expression, isolated, await_promise)
        if remote.get("type") == "function" and "=>" in expression:
            remote = await self._evaluate(f"({expression})()", isolated, await_promise)
        return remote.get("value")

    async def _evaluate(
        self, expression: str, isolated: bool, await_promise: bool
    ) -> dict[str, Any]:
        params = {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": await_promise,
        }
        if isolated:
            params["contextId"] = await self._world()
        try:
            result = await self.send("Runtime.evaluate", params)
        except CDPError as exc:
            if not isolated or not any(text in str(exc) for text in WORLD_GONE):
                raise
            # the document was replaced before its event came: once more
            self._world_id = None
            params["contextId"] = await self._world()
            result = await self.send("Runtime.evaluate", params)
        return remote_result(result, "evaluate")

    async def _call(self, node_id: int, function: str, *args: Any) -> Any:
        params = {
            "functionDeclaration": function,
            "arguments": [{"value": arg} for arg in args],
            "returnByValue": True,
        }
        try:
            result = await self._call_in_world(node_id, params)
        except CDPError as exc:
            if not any(text in str(exc) for text in WORLD_GONE):
                raise
            # the document was replaced before its event came: once more
            self._world_id = None
            result = await self._call_in_world(node_id, params)
        return remote_result(result, "call").get("value")

    async def _call_in_world(
        self, node_id: int, params: dict[str, Any]
    ) -> dict[str, Any]:
        resolved = await self.send(
            "DOM.resolveNode",
            {"nodeId": node_id, "executionContextId": await self._world()},
        )
        return await self.send(
            "Runtime.callFunctionOn",
            {**params, "objectId": resolved["object"]["objectId"]},
        )

    async def _world(self) -> int:
        if self._world_id is None:
            created = await self.send(
                "Page.createIsolatedWorld",
                {"frameId": self._frame_id, "worldName": WORLD_NAME},
            )
            self._world_id = created["executionContextId"]
        return self._world_id

    async def wait_for_function(
        self, expression: str, *args: Any, isolated: bool = True, timeout: float = 30.0
    ) -> Any:
        async with deadline(timeout, f"{expression!r} was not truthy"):
            while not (
                value := await self.evaluate(expression, *args, isolated=isolated)
            ):
                await asyncio.sleep(POLL_INTERVAL)
        return value

    async def inner_text(self, selector: str) -> str | None:
        if (node_id := await self._node_id(selector)) is None:
            return None
        return await self._call(node_id, INNER_TEXT)

    async def all_inner_texts(self, selector: str) -> list[str]:
        return await self.evaluate(
            "s => Array.from(document.querySelectorAll(s), e => e.innerText)", selector
        )

    async def type(self, selector: str, text: str) -> Any:
        await self.click(selector)
        await self._validate_focus(selector)
        await self.keyboard.press(
            "Meta+ArrowDown" if await self.evaluate(IS_MAC) else "Control+End"
        )
        return await self.keyboard.type(text)

    async def fill(self, selector: str, text: str) -> Any:
        await self.click(selector)
        await self._validate_focus(selector)
        await self.keyboard.press("ControlOrMeta+a")
        if not text:  # nothing typed leaves the selection in place
            return await self.keyboard.press("Backspace")
        return await self.keyboard.type(text)

    async def _validate_focus(self, selector: str) -> None:
        # Human.type goes to the focused element, which is wherever the click landed
        node_id = await self._node_id(selector)
        if node_id is None or not await self._call(node_id, IS_FOCUSED):
            raise ValueError(f"{selector!r} did not take focus")

    async def get_attribute(self, selector: str, name: str) -> str | None:
        if (node_id := await self._node_id(selector)) is None:
            return None
        found = await self.send("DOM.getAttributes", {"nodeId": node_id})
        pairs = found.get("attributes") or []
        return dict(zip(pairs[::2], pairs[1::2], strict=True)).get(name)

    async def bounding_box(self, selector: str) -> dict[str, float] | None:
        if (node_id := await self._node_id(selector)) is None:
            return None
        try:
            box = await self.send("DOM.getBoxModel", {"nodeId": node_id})
        except CDPError:
            return None
        quad = box["model"]["content"]
        return {
            "x": quad[0],
            "y": quad[1],
            "width": quad[2] - quad[0],
            "height": quad[5] - quad[1],
        }

    async def count(self, selector: str) -> int:
        return len(await self._node_ids(selector))

    async def select_option(
        self, selector: str, value: str | None = None, *, label: str | None = None
    ) -> str:
        if (value is None) == (label is None):
            raise ValueError("select_option takes either a value or a label")
        if (node_id := await self._node_id(selector)) is None:
            raise ValueError(f"nothing matches {selector!r}")
        wanted = label or value
        state = await self._call(node_id, SELECT_STATE)
        options = state["options"]
        hits = [
            o["value"] == value if label is None else label in (o["label"], o["text"])
            for o in options
        ]
        if True not in hits:
            raise ValueError(f"{selector!r} has no option {wanted!r}")
        index = hits.index(True)
        option = options[index]
        if option["disabled"] or option["hidden"]:
            raise ValueError(f"{selector!r} option {wanted!r} is disabled or hidden")
        if [o["value"] for o in options if o["selected"]] == [option["value"]]:
            return option["value"]
        loader_id = self._loader_id
        for _ in range(3):
            box, row = state["box"], state["options"][index]["box"]
            top, bottom = box["y"], box["y"] + box["height"]
            middle = (top + bottom) / 2
            if top < 0 or bottom > state["viewport"]:
                await self.scroll(delta_y=middle - state["viewport"] / 2)
            elif row and (row["y"] < top or row["y"] + row["height"] > bottom):
                await self.mouse.move(
                    box["x"] + box["width"] * random.uniform(0.3, 0.7),
                    top + box["height"] * random.uniform(0.3, 0.7),
                )
                await self.scroll(delta_y=row["y"] + row["height"] / 2 - middle)
            else:
                break
            state = await self._call(node_id, SELECT_STATE)
        box = state["options"][index]["box"] or state["box"]
        if not box["width"] or not box["height"]:
            raise ValueError(f"{selector!r} is not visible")
        if not state["open"]:
            await self.mouse.click(
                box["x"] + box["width"] * random.uniform(0.3, 0.7),
                box["y"] + box["height"] * random.uniform(0.3, 0.7),
            )
        if not state["listbox"]:
            if not await self._call(node_id, IS_OPEN):
                raise ValueError(f"{selector!r} did not open")
            at = next((i for i, o in enumerate(options) if o["selected"]), -1)
            shown = [
                i for i, o in enumerate(options) if not (o["disabled"] or o["hidden"])
            ]
            down = sum(at < i <= index for i in shown)
            up = sum(index <= i < at for i in shown)
            typed = option["label"].lstrip().lower().split("+")[0][:20]
            if down + up > 3 and len(set(typed)) > 1:
                for char in typed:
                    await self.keyboard.press("Space" if char == " " else char)
            else:
                for _ in range(down + up):
                    await self.keyboard.press("ArrowDown" if down else "ArrowUp")
            await self.keyboard.press("Enter")
        try:
            state = await self._call(node_id, SELECT_STATE)
        except CDPError:
            if self._loader_id == loader_id:
                if (node_id := await self._node_id(selector)) is None:
                    raise
                state = await self._call(node_id, SELECT_STATE)
        if self._loader_id != loader_id:
            return option["value"]
        if [o["value"] for o in state["options"] if o["selected"]] != [option["value"]]:
            raise ValueError(f"{selector!r} did not select {wanted!r}")
        return option["value"]

    async def wait_for_selector(
        self, selector: str, *, visible: bool = True, timeout: float = 30.0
    ) -> None:
        state = "visible" if visible else "in the document"
        async with deadline(timeout, f"{selector!r} was not {state}"):
            while not await self._matches(selector, visible):
                await asyncio.sleep(POLL_INTERVAL)

    async def _matches(self, selector: str, visible: bool) -> bool:
        try:
            node_ids = await self._node_ids(selector)
        except CDPError:
            return False
        if not visible:
            return bool(node_ids)
        for node_id in node_ids:
            with suppress(CDPError):
                box = await self.send("DOM.getBoxModel", {"nodeId": node_id})
                model = box.get("model") or {}
                if model.get("width") and model.get("height"):
                    return True
        return False

    async def _root(self) -> int:
        limit = self._browser.command_timeout
        async with deadline(limit, "DOM.getDocument did not answer"), self._root_lock:
            if self._root_id is None:
                document = await self.send("DOM.getDocument", {"depth": 0})
                self._root_id = document["root"]["nodeId"]
            return self._root_id

    async def _send_to_root(self, method: str, **params: Any) -> Any:
        for retried in (False, True):
            try:
                return await self.send(method, {"nodeId": await self._root(), **params})
            except CDPError as exc:
                if NAVIGATED not in str(exc):
                    raise
                self._root_id = None
                if retried:
                    raise

    async def _node_ids(self, selector: str) -> list[int]:
        if as_xpath(selector) is not None:
            return await self._search(selector)
        found = await self._send_to_root("DOM.querySelectorAll", selector=selector)
        return list(found.get("nodeIds") or ()) or await self._search(selector)

    async def _node_id(self, selector: str) -> int | None:
        if as_xpath(selector) is not None:
            found = await self._search(selector)
            return found[0] if found else None
        found = await self._send_to_root("DOM.querySelector", selector=selector)
        if node_id := found.get("nodeId"):
            return node_id
        pierced = await self._search(selector)
        return pierced[0] if pierced else None

    async def _search(self, selector: str, retry: bool = True) -> list[int]:
        await self._root()
        xpath = as_xpath(selector)
        found = await self.send(
            "DOM.performSearch",
            {"query": xpath or selector, "includeUserAgentShadowDOM": False},
        )
        search_id, total = found["searchId"], found.get("resultCount") or 0
        cancelled = False
        try:
            if not total:
                return []
            got = await self.send(
                "DOM.getSearchResults",
                {"searchId": search_id, "fromIndex": 0, "toIndex": total},
            )
            node_ids = list(got.get("nodeIds") or ())
            if not any(node_ids):
                self._root_id = None
                return await self._search(selector, retry=False) if retry else []
            css = None if xpath is not None else selector
            keep = [False] * len(node_ids)

            async def check(index: int, node_id: int) -> None:
                with suppress(CDPError):
                    keep[index] = bool(await self._call(node_id, MATCHES, css))

            await self._world()
            try:
                async with asyncio.TaskGroup() as group:
                    for index, node_id in enumerate(node_ids):
                        group.create_task(check(index, node_id))
            except ExceptionGroup as failures:
                raise failures.exceptions[0] from None
            return [n for n, ok in zip(node_ids, keep, strict=True) if ok]
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if not cancelled:
                with suppress(Exception):
                    await self.send("DOM.discardSearchResults", {"searchId": search_id})

    async def wait_for_url(self, fragment: str, *, timeout: float = 30.0) -> str:
        async with deadline(timeout, f"the page did not reach {fragment!r}"):
            while fragment not in (url := await self.url()):
                await asyncio.sleep(POLL_INTERVAL)
        return url

    async def is_visible(self, selector: str) -> bool:
        return await self._matches(selector, True)

    async def outer_html(self, selector: str) -> str | None:
        if (node_id := await self._node_id(selector)) is None:
            return None
        html = await self.send("DOM.getOuterHTML", {"nodeId": node_id})
        return html["outerHTML"]

    async def set_cookies(self, cookies: Sequence[Cookie | dict[str, Any]]) -> None:
        params = [cookie_param(cookie) for cookie in cookies]
        await self.send("Network.setCookies", {"cookies": params})

    async def content(self) -> str:
        html = await self._send_to_root("DOM.getOuterHTML")
        return html["outerHTML"]

    async def title(self) -> str:
        info = await self.send("Target.getTargetInfo", {"targetId": self._target_id})
        return info["targetInfo"]["title"]

    async def status(self) -> int | None:
        return await self.evaluate(RESPONSE_STATUS) or None

    async def url(self) -> str:
        info = await self.send("Target.getTargetInfo", {"targetId": self._target_id})
        return info["targetInfo"]["url"]

    async def cookies(self) -> list[Cookie]:
        result = await self.send("Network.getCookies")
        return [Cookie.model_validate(c) for c in result.get("cookies") or ()]

    async def screenshot(
        self,
        *,
        selector: str | None = None,
        full_page: bool = False,
        format: Literal["png", "jpeg", "webp"] = "png",
        quality: int | None = None,
    ) -> bytes:
        params: dict[str, Any] = {"format": format, "captureBeyondViewport": full_page}
        if quality is not None and format != "png":
            params["quality"] = quality
        if selector is not None:
            clip = params["clip"] = await self._clip(selector)
            metrics = await self.send("Page.getLayoutMetrics")
            viewport = metrics.get("cssLayoutViewport") or metrics["layoutViewport"]
            params["captureBeyondViewport"] = (
                clip["width"] > viewport["clientWidth"]
                or clip["height"] > viewport["clientHeight"]
            )
        elif full_page:
            metrics = await self.send("Page.getLayoutMetrics")
            viewport = metrics.get("cssLayoutViewport") or metrics["layoutViewport"]
            size = metrics.get("cssContentSize") or metrics["contentSize"]
            width, height = viewport["clientWidth"], size["height"]
            params["clip"] = dict(x=0, y=0, width=width, height=height, scale=1)
        shot = await self.send("Page.captureScreenshot", params)
        return base64.b64decode(shot["data"])

    async def _clip(self, selector: str) -> dict[str, float]:
        if (node_id := await self._node_id(selector)) is None:
            raise ValueError(f"nothing matches {selector!r}")
        await self.send("DOM.scrollIntoViewIfNeeded", {"nodeId": node_id})
        box = await self.send("DOM.getBoxModel", {"nodeId": node_id})
        metrics = await self.send("Page.getLayoutMetrics")
        viewport = metrics.get("cssVisualViewport") or metrics.get("visualViewport") or {}
        quad = box["model"]["content"]
        return {
            "x": quad[0] + viewport.get("pageX", 0),
            "y": quad[1] + viewport.get("pageY", 0),
            "width": quad[2] - quad[0],
            "height": quad[5] - quad[1],
            "scale": 1,
        }

    def _on_lifecycle(self, event: dict[str, Any]) -> None:
        if event.get("frameId") != self._frame_id:
            return
        name, loader_id = event.get("name", ""), event.get("loaderId")
        if name == "init":
            self._loader_id, self._milestones = loader_id, set()
            self._world_id = self._root_id = None  # both belong to a document
        elif loader_id == self._loader_id:
            self._milestones.add(name)
        elif self._loader_id is None:  # replayed on attach: the document found there
            self._loader_id, self._milestones = loader_id, {name}
        self._browser._changed.set()
        if self._waiter is not None:
            self._waiter.observe(name, loader_id)

    def _on_dialog(self, event: dict[str, Any]) -> None:
        # an open dialog blocks the page, and nobody in the cloud will click it
        kind, message = event.get("type", ""), event.get("message", "")
        handler = self.on_dialog or self._browser.on_dialog
        try:
            verdict = handler(kind, message) if handler is not None else None
        except Exception:
            logger.exception("on_dialog failed, falling back to the default")
            verdict = None
        if verdict is None:
            verdict = kind == "beforeunload"  # leave the page; dismiss the rest
        params: dict[str, Any] = {"accept": verdict is not False}
        if isinstance(verdict, str):
            params["promptText"] = verdict
        logger.info(
            "%s dialog %r %s",
            kind,
            message,
            "accepted" if params["accept"] else "dismissed",
        )
        self._spawn(self._answer_dialog(params))

    async def _answer_dialog(self, params: dict[str, Any]) -> None:
        await asyncio.sleep(random.uniform(*DIALOG_DELAY))
        await self._send("Page.handleJavaScriptDialog", params)

    def _on_request_paused(self, event: dict[str, Any]) -> None:
        request_id = event.get("requestId")
        if request_id is None:
            logger.warning("Fetch.requestPaused without a requestId")
            return
        url = (event.get("request") or {}).get("url", "")
        if any(fragment in url for fragment in self._browser.allowed_urls):
            command, params = "Fetch.continueRequest", {"requestId": request_id}
        else:
            command = "Fetch.failRequest"
            params = {"requestId": request_id, "errorReason": "BlockedByClient"}
        self._spawn(self._send(command, params))

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> None:
        self._browser._spawn(coro)
