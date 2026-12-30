# API reference

Every browser method is async. `Browser` is a `Page` plus the connection: page
methods on it act on the session's first tab. Waits take `timeout` in seconds,
default 30, and raise `BrowserTimeoutError`.

## Client

`AsyncSurfsky(api_token=None, base_url=None, timeout=30, max_retries=3, backoff_factor=0.5)`.
`Surfsky` is the sync client, REST only.

| Method                                                                                                                | Description                                                                                                                                                                                                                                                    |
| --------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `scrape(url, **options)`                                                                                              | One page through the Scraping API (`POST /scrape`): no session to start or stop. Returns `ScrapeResult`.                                                                                                                                                       |
| `session(profile_uuid=None, keep_alive=False, **options)`                                                             | Start a session, stop it on exit. Yields `Session` with `internal_uuid` and `connect_url`. `keep_alive=True` pings it so the idle timeout does not stop it while the block runs.                                                                               |
| `browser(profile_uuid=None, block_resources=None, block_urls=None, allow_urls=None, command_timeout=60.0, keep_alive=False, **options)` | Start a session and connect a `Browser`. Stops on exit. `allow_urls` are URL substrings never blocked by `block_resources` or `block_urls`, such as a captcha provider's host. `command_timeout` is the seconds one CDP command may take, `None` for no limit. |
| `browsers(concurrency="auto", block_resources=None, block_urls=None, allow_urls=None, **options)`                     | A `BrowserPool`. Exiting it stops every browser.                                                                                                                                                                                                               |
| `map(handler, items, **pool_options)`                                                                                 | `browsers()` and `pool.map()` in one call.                                                                                                                                                                                                                     |
| `with_options(timeout=None, max_retries=None, headers=None)`                                                          | Copy with overrides. Same connection pool.                                                                                                                                                                                                                     |
| `request(method, path, json=None, params=None, ...)`                                                                  | Raw call. Returns `httpx.Response`, never raises on status.                                                                                                                                                                                                    |

Session options: `fingerprint`, `proxy`, `browser_settings`
(`inactive_kill_timeout`, `cache_enabled`, `cache_key`, `flags`, `ca_certificates`),
`enable_chromedriver`, `extensions` (up to 5 uuids), `proxy_blacklist`, `domain_routes`,
`cookies`. `fingerprint` and `cookies` apply to one-time sessions only.
`flags` are Chromium flags, `ca_certificates` are PEM strings of CAs to trust.
`proxy` is your own proxy URL or a `Proxy`: `type` (`datacenter`, `residential` or `mobile`;
left out, the service chooses), the location (`country`, with optional `region`, `city` and
`asn`; or `pool`; or `lat` with `lon`) and how long the IP lasts (`session_minutes`,
`unique_ip`, `keep_asn`, `keep_ip`). A datacenter proxy takes `country` only.
The cloud's `Captcha` CDP domain solves through `send` with no setup.
`Captcha.solve` (`{"type": "datadome_click", "timeout": 60000}`) solves the captcha on
the page; `Captcha.autoSolve` before navigating solves the captchas its `types` names
as they show (`{"types": ["turnstile", "recaptcha"]}`), and `[]` watches every type
except `recaptcha`, `geetest` and `aws_waf`.
`options.selector` names the widget when the page has several; `image`
requires it (the picture's CSS selector) and takes `options.input`, the field to type
the answer into. The reply has `status`, `type`, `solution` (token or text) and
`usage`, the solve's cost; `Captcha.solveCompleted` and `Captcha.solveFailed` events
carry the same, `browser.cdp.on(event, handler)` subscribes to them with
`handler(params, session_id)`. On wallet-billed plans every paid solve is charged to
the wallet and `usage.cost_usd` is the amount. Reserved plans are not charged. Left
out, `types` is the cloud's default list (`recaptcha`, `hcaptcha`, `geetest`,
`turnstile`, `perimeterx`, `datadome`, `datadome_audio`).

Scrape options, the same for `client.scrape(url)` and `client.profiles.scrape(session, url)`:
`formats` (`html`, `raw_html`, `markdown`, `links`, `screenshot`, `cookies`; default `["html"]`),
`only_main_content` (default `True`, applies to `html` and `markdown`),
`screenshot_options` (`ScreenshotOptions(full_page=True, format="png", quality=None)`),
`wait` (seconds), `wait_until`, `wait_for`, `timeout`
(milliseconds, default 30000), `auto_captcha_solve` (default `True`, solves every captcha the
scrape meets, on a challenge page and on the target page, paid types included; a solve can add
10 to 60 seconds and costs a captcha charge. `False` solves nothing, and `challenge` is still
set), `actions` (up to 10 of `ClickAction`, `TypeAction`, `PressAction`, `ScrollAction`,
`WaitAction`, `SolveAction`, run with human emulation; `SolveAction` solves the captcha on the
page at that step, even with `auto_captcha_solve=False`) and `block_resources` (`None` blocks
images, media and fonts unless a screenshot is requested, and unblocks them before a captcha is
solved; `[]` blocks nothing). The server gives a scrape 120 seconds.

`client.scrape(url)` runs in a browser shared with your other scrapes or started for it, and also
takes `proxy` (the `Proxy` a session takes, without `session_minutes`, `unique_ip`, `keep_asn`
and `keep_ip`; `country` is two letters; a location beyond `country` is served on `residential`
or `mobile` only; left out, the service chooses), `retry` (default `True`;
`False` gives the scrape one try), `new_browser` (default `False`; `True` runs it in a
browser of its own) and `keep_browser` (default `False`; `True` runs it in a browser of its
own too and returns that browser as a session in `ScrapeResult.session`, the page open in it.
Connect with `Browser(result.session)` and stop it with `client.profiles.stop(result.session)`:
it bills as any session until then. `inactive_kill_timeout` is the seconds it may stay idle
(default 30). The page loads as any scrape's: pass `block_resources=[]` to work in a page
that has its images and fonts. A scrape that raises kept no session).
`client.profiles.scrape` takes `cookies` instead, set before navigation.

`ScrapeResult` has `url`, `final_url`, `status`, `status_text`, `title`, `content_type`,
`metadata` (`description`, `language`, `canonical_url`, `og_*`), and a field per requested format: `content` (cleaned
`html`), `raw_html`, `markdown`, `links` (absolute URLs), `screenshot` (base64), `cookies` (the
jar after the scrape, accepted as `cookies` of a session or of `client.profiles.scrape`).
After `client.scrape`, `proxy` (`ScrapeResultProxy`) is the proxy that served it, in the
fields of `Proxy`: `type` is its kind, and the location fields are the ones the request
named; with none named, `residential` and `mobile` have `pool`, the part of the world near the
region called, and `datacenter` has `type` alone. It is `None` after
`client.profiles.scrape`. `challenge` is `None` or the
last challenge page, block page or page captcha the scrape met: `kind` (`challenge_page`,
`block_page` or `page_captcha`), `captcha` (the captcha type, `None` without a widget),
`solved` (`True` once the page behind a challenge page loaded or the page captcha was solved;
`False` if it was still there at the end, which does not raise) and `cost` (all captcha charges
of the request as a decimal string, `"0"` for none). A scrape that fails raises
`BadRequestError` whose `code` names the cause (`page_load_timeout`, `selector_timeout`,
`site_unreachable`, `action_failed`, `scrape_timeout`, `scrape_error`;
`proxy_country_unavailable` before any try, when no proxy serves `country`) and whose
`body["data"]` can carry the `content` and `screenshot` of the page the browser was left on.

## Pool

| Member                     | Description                                                                                                                                                                |
| -------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `pool.lease()`             | Async context manager. Yields a live browser and hands it back on exit. Waits while all are busy.                                                                          |
| `pool.map(handler, items)` | `handler(browser, item)` per item, `capacity` at a time. Returns `PoolOutcome` list in input order: `item`, `index`, `value`, `error`, `ok`. Raise `StopRun` to end early. |
| `pool.capacity`            | Max live browsers. `"auto"` is the plan's limit, `SURFSKY_MAX_BROWSERS` overrides it.                                                                                      |
| `browser.data`             | Per-browser dict. Survives leases.                                                                                                                                         |
| `browser.use_count`        | Leases so far, current included.                                                                                                                                           |
| `browser.retire()`         | Replace this browser with a fresh identity after the lease.                                                                                                                |
| `browser.internal_uuid`    | Session id.                                                                                                                                                                |
| `browser.connected`        | Socket is up.                                                                                                                                                              |

The plan limit counts browsers started elsewhere with the same token. `lease()`
waits for one of its own and raises `RateLimitError` only if it has none.

## Navigation

| Method                                          | Description                                                                                       |
| ----------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| `goto(url, wait_until="load", timeout=30)`      | Navigate. `wait_until`: `commit`, `domcontentloaded`, `load`, `networkidle`. Follows redirects.   |
| `reload(wait_until="load", timeout=30)`         | Reload.                                                                                           |
| `go_back(timeout=30)`, `go_forward(timeout=30)` | Returns the new URL, `None` at the end of history.                                                |
| `wait_for_load_state(state="load", timeout=30)` | Wait for the current document to reach `state`.                                                   |
| `wait_for_url(fragment, timeout=30)`            | Wait until the URL contains `fragment`. Returns the URL.                                          |
| `status()`                                      | HTTP status of the current document after redirects. `None` for `about:blank` or a failed `goto`. |

## Reading

`selector` is CSS, or XPath when it starts with `//`, `..` or `xpath=`. XPath
covers the DOM reads below, `screenshot(selector=)`, `inner_text` and
`select_option`; `all_inner_texts` and the input methods take CSS only.

A selector with no match in the document's light DOM is looked up again inside
every shadow root, open or closed, at any depth, so a widget built with
`attachShadow({mode: "closed"})` is readable. A selector cannot span a shadow
boundary: `.inner` finds the element, `#host .inner` does not. `all_inner_texts`
and the cloud's selector input (`click`, `dblclick`, `hover`,
`scroll_into_view`, `type`, `fill`) stay on the main document's light DOM, so
click a pierced element by its box:

```python
box = await page.bounding_box("#inside-a-shadow-root")
await page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
```

| Method                                                                   | Description                                                                                                             |
| ------------------------------------------------------------------------ | ----------------------------------------------------------------------------------------------------------------------- |
| `url()`, `title()`                                                       | Current URL and title.                                                                                                  |
| `content()`                                                              | Full HTML.                                                                                                              |
| `outer_html(selector)`                                                   | HTML of the first match, `None` if none.                                                                                |
| `inner_text(selector)`                                                   | Rendered text of the first match. Runs script on the node in the isolated world.                                        |
| `all_inner_texts(selector)`                                              | Rendered text of every match. Runs one `querySelectorAll` script in the isolated world, so it sees the light DOM only.  |
| `get_attribute(selector, name)`                                          | `None` if missing.                                                                                                      |
| `count(selector)`                                                        | Number of matches.                                                                                                      |
| `is_visible(selector)`                                                   | Any match has a bounding box.                                                                                           |
| `bounding_box(selector)`                                                 | `{x, y, width, height}` of the content box in page-viewport CSS pixels. `None` when nothing matches or it has no box.   |
| `wait_for_selector(selector, visible=True, timeout=30)`                  | Wait until any match is in the document, and visible by default.                                                        |
| `screenshot(selector=None, full_page=False, format="png", quality=None)` | Bytes. Viewport, one element or the full page, its whole height at the window's width. `format`: `png`, `jpeg`, `webp`. |

## Input

Server-side human emulation. The first CSS match is used. `click`, `dblclick`
and `hover` also take `wait_for_visible`, `scroll_into_view`, `pre_delay`,
`post_delay`, `timeout`.

| Method                                                                                                                                                           | Description                                                                                                                                         |
| ---------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| `click(selector, button=None, click_count=None, modifiers=None)`                                                                                                 | `button`: `left`, `right`, `middle`. `modifiers`: `Alt`, `Control`, `Meta`, `Shift`. Waits up to 30s for the element.                               |
| `dblclick(selector, ...)`                                                                                                                                        | Double-click.                                                                                                                                       |
| `hover(selector)`                                                                                                                                                | Move the mouse over it.                                                                                                                             |
| `type(selector, text)`                                                                                                                                           | Click, then type after the existing text.                                                                                                           |
| `fill(selector, text)`                                                                                                                                           | Select the existing text, then type over it.                                                                                                        |
| `select_option(selector, value=None, label=None)`                                                                                                                | Pick an `<option>` by value or label with real clicks and keys. Returns the value. Raises `ValueError` if the option or the select can't be picked. |
| `scroll(delta_x=None, delta_y=None, duration=None)`                                                                                                              | Animated scroll.                                                                                                                                    |
| `scroll_into_view(selector, behavior=None)`, `scroll_to(x=None, y=None, behavior=None)`                                                                          | `behavior`: `smooth`, `instant`.                                                                                                                    |
| `keyboard.type(text)`, `keyboard.press(key, modifiers=None, delay=None)`                                                                                         | Keys to the focused element. `press("Enter")` submits a form. `press("ControlOrMeta+a")` selects all on any profile. |
| `mouse.move(x, y)`, `mouse.click(x, y)`, `mouse.down(x, y)`, `mouse.up(x, y)`, `mouse.wheel(delta_x, delta_y)`, `mouse.drag(start_x=, start_y=, end_x=, end_y=)` | Viewport coordinates.                                                                                                                               |

## Script

| Method                                                            | Description                                                                                                  |
| ----------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------ |
| `evaluate(expression, *args, isolated=True, await_promise=True)`  | Run JS. A function is called with `args` as JSON, anything else is an expression. Isolated world by default. |
| `wait_for_function(expression, *args, isolated=True, timeout=30)` | Poll until truthy. Returns the value.                                                                        |
| `send(method, params=None, timeout=None)`                         | Raw page-level CDP command. `timeout` raises `command_timeout` for this command.                             |
| `browser.cdp`                                                     | Raw browser-level client: `send`, `post`, `on`.                                                              |

## Cookies and storage

| Method                                             | Description                                           |
| -------------------------------------------------- | ----------------------------------------------------- |
| `cookies()`                                        | All cookies, `httpOnly` included, as `Cookie` models. |
| `set_cookies(cookies)`                             | `Cookie` models or dicts.                             |
| `clear_cookies()`                                  | Remove every cookie.                                  |
| `local_storage()`, `set_local_storage(values)`     | Current origin, as a dict.                            |
| `session_storage()`, `set_session_storage(values)` | Same for sessionStorage.                              |

## Network

| Method                                    | Description                                                                                                                                     |
| ----------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| `capture_responses(*fragments)`           | Record responses whose URL contains a fragment. Call before navigating. Turns on the CDP Network domain for this page until `stop_capturing()`. |
| `wait_for_response(fragment, timeout=30)` | First captured match. `CapturedResponse`: `url`, `status`, `headers`, `body`, `text`, `json()`.                                                 |
| `responses`                               | Everything captured, oldest first.                                                                                                              |
| `stop_capturing()`                        | Drop captures, stop recording, turn the Network domain off.                                                                                     |

## Dialogs

`page.on_dialog = handler(kind, message)`. `kind`: `alert`, `confirm`, `prompt`,
`beforeunload`. Return `True` to accept, `False` to dismiss, a string to answer
a prompt, `None` for the default. Default: dismiss, except `beforeunload` is
accepted.

## Pages

| Member                                      | Description                                                 |
| ------------------------------------------- | ----------------------------------------------------------- |
| `browser.pages`                             | Every open page. The browser's own first, newest last.      |
| `browser.new_page()`                        | Blank page in a new window.                                 |
| `browser.wait_for_page(action, timeout=30)` | Await `action` (a click) and return the page it opened.     |
| `page.close()`                              | Close the tab. On the browser itself: close the connection. |
| `page.closed`                               | `True` once gone. Commands then raise `PageClosedError`.    |
| `page.bring_to_front()`                     | Make it the visible tab. Screenshots of hidden tabs hang.   |
| `page.target_id`                            | CDP target id.                                              |

## REST

Same on both clients.

| Namespace             | Methods                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `client.profiles`     | `start_one_time(**options)`, `start(uuid, **options)`, `stop(session)`, `stop_all()`, `list_active()`, `create(title=, fingerprint=, description=, proxy=, cookies=, storage_options=)`, `get(uuid)`, `update(uuid, **fields)`, `delete(uuid)`, `delete_many(uuids)`, `list_page(page=, page_len=, ordering=)`, `iter_all(page_len=100, ordering="created")`, `export_cookies(uuid, export_format="json")`, `import_cookies(uuid, cookies)`, `scrape(session, url, **options)` |
| `client.proxies`      | `countries(type="residential")`, `regions(country)`, `cities(country, region)`, `traffic()`. `countries("datacenter")` lists the datacenter countries in the same shape. `traffic()` is a `ProxyTraffic`: `datacenter` (limit, used, remaining, reset time and the 24h, 7d and 30d windows) and `residential` (the windows, mobile included), each `None` when the plan lacks that kind.                                                                                       |
| `client.fingerprints` | `renderers(os, os_arch)`, `screens(os, os_arch)`, `device_models(os=, os_arch=, os_version=, device_type=)`                                                                                                                                                                                                                                                                                                                                                                    |
| `client.extensions`   | `upload(file, name)` (path, bytes or stream, zip up to 100 MB), `list_all()`, `get(uuid)`, `update(uuid, name=)`, `delete(uuid)`                                                                                                                                                                                                                                                                                                                                               |
| `client.account`      | `browser_limits()`, `max_browsers()`, `region()`                                                                                                                                                                                                                                                                                                                                                                                                                               |

## Errors

All subclasses of `SurfskyError`. HTTP: `APIError` subclasses named after the
status (`NotFoundError`, `RateLimitError`, ...), and below them classes named
after the `code`: `TrafficLimitError` (429, not retried),
`ProxyTypeUnavailableError` (a `ForbiddenError`) and
`ProxyCountryUnavailableError` (a `BadRequestError`). Browser: `CDPError`,
`BrowserTimeoutError`, `PageClosedError`. Idempotent requests retry on 429, 5xx
and connection errors. POST and PATCH retry on 429 only, so a lost reply can't
start a second billed session.
