from typing import Annotated, Any, Literal, Self

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    model_validator,
)
from pydantic.alias_generators import to_camel

OS = Literal["win", "mac", "android"]
Arch = Literal["x86", "arm"]
DeviceType = Literal["phone", "tablet"]
WaitUntil = Literal["domcontentloaded", "load", "networkidle", "commit"]
ScrapeFormat = Literal["html", "raw_html", "markdown", "links", "screenshot", "cookies"]
ScrapeResource = Literal["image", "media", "font", "stylesheet"]
ProxyType = Literal["datacenter", "residential", "mobile"]
RegionalPool = Literal[
    "western",
    "europe",
    "westeurope",
    "northamerica",
    "southamerica",
    "asia",
    "centralasia",
    "southasia",
    "eastasia",
    "sea",
    "oceania",
    "mena",
]
ExportFormat = Literal["json", "netscape"]
ProfileOrdering = Literal["created", "-created", "active", "-active", "title", "-title"]
MouseButton = Literal["left", "right", "middle"]
KeyModifier = Literal["Alt", "Control", "Meta", "Shift"]
ScrollBehavior = Literal["smooth", "instant"]
CaptchaType = Literal[
    "recaptcha",
    "hcaptcha",
    "turnstile",
    "perimeterx",
    "geetest",
    "aws_waf",
    "bls",
    "datadome",
    "datadome_audio",
    "datadome_click",
    "click",
    "image",
    "funcaptcha",
]


class Model(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="allow")


class Request(Model):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")


class CamelModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="allow"
    )


class Noise(Model):
    webgl: bool | None = None
    canvas: bool | None = None
    audio: bool | None = None
    client_rects: bool | None = None


class MediaDevices(Model):
    video_in: int | None = None
    audio_out: int | None = None
    audio_in: int | None = None


class Geolocation(Model):
    latitude: float
    longitude: float
    accuracy: int


class Fingerprint(Model):
    os: OS | str | None = None
    os_arch: Arch | str | None = None
    os_version: str | None = None
    device_model: str | None = None
    device_type: DeviceType | str | None = None
    user_agent: str | None = None
    cpu: int | None = None
    ram: int | None = None
    renderer: str | None = None
    noise: Noise | None = None
    media_devices: MediaDevices | None = None
    screen: str | None = None
    languages: list[str] | None = None
    timezone: str | None = None
    geolocation: Geolocation | None = None
    dns: str | None = None


class BrowserSettings(Request):
    inactive_kill_timeout: int | None = None
    cache_enabled: bool | None = None
    cache_key: str | None = None
    flags: list[str] | None = None
    ca_certificates: list[str] | None = None


class AntiCaptcha(Request):
    enabled: bool | None = None
    auto_captcha_types: list[CaptchaType] | None = None
    gemini_api_key: str | None = None
    disable_external_providers: bool | None = None
    external_providers_initially_enabled: bool | None = None


class Proxy(Request):
    type: ProxyType | None = None  # left out: the service chooses
    country: str | None = None
    region: str | None = None
    city: str | None = None
    pool: RegionalPool | None = None
    asn: int | None = Field(default=None, ge=1, le=4294967295)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lon: float | None = Field(default=None, ge=-180, le=180)
    session_minutes: int | None = Field(default=None, ge=1, le=10080)
    unique_ip: bool | None = None
    keep_asn: bool | None = None
    keep_ip: bool | None = None

    @model_validator(mode="after")
    def check_targeting(self) -> Self:
        location = (self.region, self.city, self.pool, self.asn, self.lat, self.lon)
        session = (self.session_minutes, self.unique_ip, self.keep_asn, self.keep_ip)
        located = any(value is not None for value in location)
        if self.type == "datacenter" and (located or any(session)):
            raise ValueError("datacenter proxies take 'country' only")
        gps = self.lat is not None or self.lon is not None
        geo = bool(self.country or self.region or self.city or self.asn)
        if sum([bool(self.pool), gps, geo]) > 1:
            raise ValueError(
                "'pool', 'lat'/'lon' and 'country'/'region'/'city'/'asn' are 3 "
                "separate targeting modes - use one!"
            )
        if gps and (self.lat is None or self.lon is None):
            raise ValueError("'lat' and 'lon' must be sent together")
        if self.region and not self.country:
            raise ValueError("region targeting requires country")
        if self.city and not self.region:
            raise ValueError("city targeting requires region")
        if self.asn and not self.country:
            raise ValueError("asn targeting requires country")
        return self


ProxyLike = str | Proxy


def start_proxy(proxy: ProxyLike) -> str | dict[str, Any]:
    if isinstance(proxy, str):
        return proxy
    if proxy.type == "datacenter":
        return proxy.model_dump(exclude_none=True, include={"type", "country"})
    return proxy.model_dump(exclude_none=True)


StartProxy = Annotated[ProxyLike, PlainSerializer(start_proxy)]


class DomainRoute(Request):
    proxy: str
    domain: list[str] | None = None
    domain_suffix: list[str] | None = None
    domain_keyword: list[str] | None = None
    domain_regex: list[str] | None = None


class StorageOptions(Model):
    cookies: bool | None = None
    passwords: bool | None = None
    extensions: bool | None = None
    localstorage: bool | None = None
    history: bool | None = None
    bookmarks: bool | None = None
    serviceworkers: bool | None = None


class OneTimeStartRequest(Request):
    fingerprint: Fingerprint | None = None
    proxy: StartProxy | None = None
    browser_settings: BrowserSettings | None = None
    anti_captcha: AntiCaptcha | None = None
    enable_chromedriver: bool | None = None
    extensions: list[str] | None = Field(default=None, max_length=5)
    proxy_blacklist: list[str] | None = None
    domain_routes: list[DomainRoute] | None = None
    cookies: str | list[dict[str, Any]] | None = None


class ProfileCreateRequest(Request):
    title: str
    fingerprint: Fingerprint
    description: str | None = None
    proxy: StartProxy | None = None
    cookies: str | list[dict[str, Any]] | None = None
    storage_options: StorageOptions | None = None


class ProfileStartRequest(Request):
    proxy: StartProxy | None = None
    browser_settings: BrowserSettings | None = None
    anti_captcha: AntiCaptcha | None = None
    enable_chromedriver: bool | None = None
    extensions: list[str] | None = Field(default=None, max_length=5)
    proxy_blacklist: list[str] | None = None
    domain_routes: list[DomainRoute] | None = None


class ProfileUpdateRequest(Request):
    title: str | None = None
    description: str | None = None
    proxy: StartProxy | None = None
    fingerprint: Fingerprint | None = None
    storage_options: StorageOptions | None = None


class ScreenshotOptions(Request):
    full_page: bool | None = None
    format: Literal["png", "jpeg"] | None = None
    quality: int | None = Field(default=None, ge=1, le=100)  # jpeg only


class ClickAction(Request):
    type: Literal["click"] = "click"
    selector: str


class TypeAction(Request):
    type: Literal["type"] = "type"
    selector: str
    text: str


class PressAction(Request):
    type: Literal["press"] = "press"
    key: str


class ScrollAction(Request):
    type: Literal["scroll"] = "scroll"
    selector: str | None = None
    direction: Literal["up", "down"] | None = None


class WaitAction(Request):
    type: Literal["wait"] = "wait"
    ms: int | None = Field(default=None, ge=0, le=60_000)
    selector: str | None = None


class SolveAction(Request):
    type: Literal["solve"] = "solve"


ScrapeAction = Annotated[
    ClickAction | TypeAction | PressAction | ScrollAction | WaitAction | SolveAction,
    Field(discriminator="type"),
]


class ScrapeBase(Request):
    url: str
    formats: list[ScrapeFormat] | None = None
    only_main_content: bool | None = None
    screenshot: bool | None = None
    screenshot_options: ScreenshotOptions | None = None
    wait: float | None = Field(default=None, ge=0, le=60)  # seconds
    wait_until: WaitUntil | None = None
    wait_for: str | None = None
    timeout: int | None = Field(default=None, gt=0)  # milliseconds, as the API takes it
    auto_captcha_solve: bool | None = None
    actions: list[ScrapeAction] | None = Field(default=None, max_length=10)
    block_resources: list[ScrapeResource] | None = None


class ScrapeRequest(ScrapeBase):
    proxy: Proxy | None = None
    retry: bool | None = None
    new_browser: bool | None = None
    keep_browser: bool | None = None
    inactive_kill_timeout: int | None = Field(default=None, ge=1, le=3600)

    @model_validator(mode="after")
    def check_proxy(self) -> Self:
        if self.proxy is None:
            return self
        session = ("session_minutes", "unique_ip", "keep_asn", "keep_ip")
        for name in session:
            if getattr(self.proxy, name):
                raise ValueError(f"{name} applies to a browser start only")
        # /scrape refuses these keys even when false
        self.proxy = self.proxy.model_copy(update=dict.fromkeys(session))
        return self


class ProfileScrapeRequest(ScrapeBase):
    cookies: str | list[dict[str, Any]] | None = None


class InspectorPage(Model):
    page_title: str | None = None
    page_url: str | None = None
    devtools_url: str | None = None


class Inspector(Model):
    list_url: str | None = Field(default=None, alias="list")
    pages: list[InspectorPage] = Field(default_factory=list)
    screencast: str | None = None


class Session(Model):
    internal_uuid: str
    ws_url: str
    inspector: Inspector | None = None

    @property
    def connect_url(self) -> str:
        return self.ws_url


class ProfileRef(Model):
    uuid: str


class ActiveProfile(Model):
    internal_uuid: str
    profile_uuid: str | None = None
    one_time: bool | None = None
    started_at: str | None = None
    active_seconds: int | None = None


class ProfileSummary(Model):
    uuid: str
    title: str | None = None
    description: str | None = None
    proxy: str | None = None
    status: str | None = None


class Profile(Model):
    uuid: str
    title: str | None = None
    description: str | None = None
    start_pages: list[Any] = Field(default_factory=list)
    pinned_tag: str | None = None
    proxy: str | None = None
    status: str | None = None
    storage_options: StorageOptions | None = None
    last_active: str | None = None
    fingerprint: Fingerprint | None = None
    has_user_password: bool | None = None
    password_set_at: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


class Cookie(CamelModel):
    domain: str | None = None
    name: str | None = None
    value: str | None = None
    path: str | None = None
    expiration_date: float | None = Field(
        default=None, validation_alias=AliasChoices("expirationDate", "expires")
    )
    host_only: bool | None = None
    http_only: bool | None = None
    same_site: str | None = None
    secure: bool | None = None


class ScrapeMetadata(Model):
    description: str | None = None
    language: str | None = None
    canonical_url: str | None = None
    og_title: str | None = None
    og_description: str | None = None
    og_image: str | None = None


class ScrapeChallenge(Model):
    kind: Literal["challenge_page", "block_page", "page_captcha"] | str
    captcha: CaptchaType | str | None = None
    solved: bool
    cost: str


class ChallengeResult(Model):
    status: Literal["none", "passed", "solved", "not_solved", "blocked"] | str
    antibot: str | None = None
    reason: (
        Literal["timeout", "no_solver", "solve_failed", "load_timeout"] | str | None
    ) = None
    cost_usd: float | None = None


class ScrapeResultProxy(Model):
    type: ProxyType | str
    country: str | None = None
    region: str | None = None
    city: str | None = None
    asn: int | None = None
    pool: RegionalPool | str | None = None
    lat: float | None = None
    lon: float | None = None


class ScrapeResult(Model):
    url: str | None = None
    final_url: str | None = None
    status: int | None = None
    status_text: str | None = None
    title: str | None = None
    content_type: str | None = None
    metadata: ScrapeMetadata | None = None
    challenge: ScrapeChallenge | None = None
    proxy: ScrapeResultProxy | None = None
    session: Session | None = None  # with keep_browser: the browser, the page open in it
    cookies: list[Cookie] | None = None  # the "cookies" format: the jar after the scrape
    content: str | None = None  # the "html" format: cleaned HTML
    raw_html: str | None = None
    markdown: str | None = None
    links: list[str] | None = None
    screenshot: str | None = None  # base64 PNG or JPEG


class BatchDeleteResult(Model):
    deleted_uuids: list[str] = Field(default_factory=list)
    active_uuids: list[str] = Field(default_factory=list)
    not_found_uuids: list[str] = Field(default_factory=list)


class StopAllResult(Model):
    stopped: list[str] = Field(default_factory=list)
    failed: list[Any] = Field(default_factory=list)


class ProxyCountry(Model):
    code: str
    name: str | None = None


class ProxyRegion(Model):
    code: str
    name: str | None = None
    country: str | None = None
    country_code: str | None = None


class ProxyCity(Model):
    code: str
    name: str | None = None
    region: str | None = None
    region_code: str | None = None
    country: str | None = None
    country_code: str | None = None


class TrafficVolume(Model):
    size_bytes: int | None = Field(default=None, alias="bytes")
    gb: float | None = None


class TrafficStats(Model):
    last_24h: TrafficVolume | None = Field(default=None, alias="24h")
    last_7d: TrafficVolume | None = Field(default=None, alias="7d")
    last_30d: TrafficVolume | None = Field(default=None, alias="30d")


class DatacenterTraffic(TrafficStats):
    """``-1`` in the limit and remaining fields means unlimited."""

    limit_gb: float | None = None
    limit_bytes: int | None = None
    used_bytes: int | None = None
    remaining_bytes: int | None = None
    remaining_gb: float | None = None
    reset_time: int | None = None


class ProxyTraffic(Model):
    """A kind the plan lacks is ``None``; residential counts mobile traffic too."""

    datacenter: DatacenterTraffic | None = None
    residential: TrafficStats | None = None


class PlatformArch(Model):
    arch: Arch | str
    os_versions: list[str] = Field(default_factory=list)


class Platform(Model):
    os: OS | str
    archs: list[PlatformArch] = Field(default_factory=list)


class Renderer(Model):
    value: str
    platform: str | None = None
    archs: list[str] = Field(default_factory=list)


class Screen(Model):
    value: str
    platform: str | None = None
    archs: list[str] = Field(default_factory=list)


class DeviceModel(Model):
    value: str
    os: str | None = None
    os_versions: list[str] = Field(default_factory=list)
    archs: list[str] = Field(default_factory=list)
    device_type: str | None = None


class Extension(Model):
    uuid: str
    name: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


class Region(Model):
    cluster: str | None = None
    namespace: str | None = None
    managed: bool | None = None
    url: str | None = None  # a dedicated API host


class BrowserLimits(Model):
    has_browser_limits: bool | None = None
    parallel_browsers: int | None = None
    running: int | None = None
    available: int | None = None


__all__ = [
    "OS",
    "Arch",
    "DeviceType",
    "WaitUntil",
    "ScrapeFormat",
    "ScrapeResource",
    "ProxyType",
    "RegionalPool",
    "ExportFormat",
    "ProfileOrdering",
    "MouseButton",
    "KeyModifier",
    "ScrollBehavior",
    "CaptchaType",
    "Noise",
    "MediaDevices",
    "Geolocation",
    "Fingerprint",
    "BrowserSettings",
    "AntiCaptcha",
    "Proxy",
    "ProxyLike",
    "DomainRoute",
    "StorageOptions",
    "OneTimeStartRequest",
    "ProfileCreateRequest",
    "ProfileStartRequest",
    "ProfileUpdateRequest",
    "ScreenshotOptions",
    "ClickAction",
    "TypeAction",
    "PressAction",
    "ScrollAction",
    "WaitAction",
    "SolveAction",
    "ScrapeAction",
    "ScrapeRequest",
    "ProfileScrapeRequest",
    "InspectorPage",
    "Inspector",
    "Session",
    "ProfileRef",
    "ActiveProfile",
    "ProfileSummary",
    "Profile",
    "Cookie",
    "ScrapeMetadata",
    "ScrapeChallenge",
    "ChallengeResult",
    "ScrapeResultProxy",
    "ScrapeResult",
    "BatchDeleteResult",
    "StopAllResult",
    "ProxyCountry",
    "ProxyRegion",
    "ProxyCity",
    "TrafficVolume",
    "TrafficStats",
    "DatacenterTraffic",
    "ProxyTraffic",
    "PlatformArch",
    "Platform",
    "Renderer",
    "Screen",
    "DeviceModel",
    "Extension",
    "BrowserLimits",
    "Region",
]
