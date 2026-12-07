import json

import pytest

from surfsky import (
    AsyncSurfsky,
    BadRequestError,
    ForbiddenError,
    MonthlySessionLimitError,
    Proxy,
    ProxyCountryUnavailableError,
    ProxyCycle,
    ProxyRandom,
    ProxySource,
    ProxyTemplate,
    ProxyTypeUnavailableError,
    RateLimitError,
    TrafficLimitError,
)
from surfsky.proxy import aresolve_proxy, resolve_proxy

_ONE_TIME = "https://api.test/profiles/one_time"


def _session_json() -> dict:
    return {"internal_uuid": "u1", "ws_url": "wss://x/proxy/u1", "success": True}


def _sent_proxy(httpx_mock) -> object:
    return json.loads(httpx_mock.get_requests()[0].content)["proxy"]


@pytest.mark.parametrize(
    ("proxy", "sent"),
    [
        (Proxy(type="datacenter", country="DE"), {"type": "datacenter", "country": "DE"}),
        (Proxy(type="datacenter"), {"type": "datacenter"}),
        (Proxy(type="datacenter", country="DE", keep_ip=False), {"type": "datacenter", "country": "DE"}),
        (
            Proxy(type="residential", country="us", region="il", city="chicago"),
            {"type": "residential", "country": "us", "region": "il",
             "city": "chicago"},
        ),
        (
            Proxy(type="mobile", country="us", asn=7018),
            {"type": "mobile", "country": "us", "asn": 7018},
        ),
        (
            Proxy(type="residential", pool="westeurope"),
            {"type": "residential", "pool": "westeurope"},
        ),
        (Proxy(country="de"), {"country": "de"}),
        (Proxy(lat=48.85, lon=2.35), {"lat": 48.85, "lon": 2.35}),
        (
            Proxy(type="residential", session_minutes=30),
            {"type": "residential", "session_minutes": 30},
        ),
        (
            Proxy(type="mobile", unique_ip=True),
            {"type": "mobile", "unique_ip": True},
        ),
        (
            Proxy(type="residential", keep_asn=True),
            {"type": "residential", "keep_asn": True},
        ),
        (
            Proxy(type="residential", keep_ip=False),
            {"type": "residential", "keep_ip": False},
        ),
        (Proxy(country="us", session_minutes=10), {"country": "us", "session_minutes": 10}),
        ("socks5://u:p@h:1080", "socks5://u:p@h:1080"),
    ],
)
def test_a_browser_start_sends_the_proxy_in_the_start_words(
    httpx_mock, client, proxy, sent
):
    httpx_mock.add_response(method="POST", url=_ONE_TIME, json=_session_json())
    client.profiles.start_one_time(proxy=proxy)
    assert _sent_proxy(httpx_mock) == sent


@pytest.mark.parametrize(
    "where",
    [
        {"region": "il"}, {"city": "chicago"}, {"asn": 7018}, {"pool": "europe"},
        {"lat": 1.0, "lon": 2.0}, {"session_minutes": 10}, {"unique_ip": True},
        {"keep_asn": True}, {"keep_ip": True},
    ],
)
def test_a_datacenter_proxy_takes_country_only(where):
    with pytest.raises(ValueError, match="datacenter proxies take 'country' only"):
        Proxy(type="datacenter", **where)


def test_cycle_round_robins():
    source = ProxyCycle(["http://a:1", "http://b:2"])
    assert [source.pick() for _ in range(3)] == ["http://a:1", "http://b:2", "http://a:1"]


def test_cycle_rejects_empty():
    with pytest.raises(ValueError, match="at least one"):
        ProxyCycle([])


def test_sources_reject_a_bare_url():
    # a str is iterable too; it must not be split into one-character "proxies"
    with pytest.raises(TypeError, match="single URL"):
        ProxyCycle("socks5://u:p@h:1080")
    with pytest.raises(TypeError, match="single URL"):
        ProxyRandom("socks5://u:p@h:1080")


def test_random_picks_members():
    source = ProxyRandom(["http://a:1", "http://b:2"])
    assert {source.pick() for _ in range(50)} == {"http://a:1", "http://b:2"}


def test_random_rejects_empty():
    with pytest.raises(ValueError, match="at least one"):
        ProxyRandom([])


def test_template_generates_fresh_session_ids():
    source = ProxyTemplate("http://u-{session}:pw@gate:7000/{n}")
    first, second = source.pick(), source.pick()
    assert first != second
    assert first.endswith("/0")
    assert second.endswith("/1")


def test_template_rejects_unknown_placeholder():
    with pytest.raises(ValueError, match="placeholder"):
        ProxyTemplate("http://u-{sesion}:pw@gate:7000")


def test_template_allows_escaped_braces():
    assert ProxyTemplate("http://u:p{{w}}@gate:7000").pick() == "http://u:p{w}@gate:7000"


def test_resolve_passes_values_through():
    assert resolve_proxy("http://x:1") == "http://x:1"
    assert resolve_proxy(None) is None
    proxy = Proxy(type="datacenter")
    assert resolve_proxy(proxy) is proxy


def test_resolve_picks_from_source():
    assert resolve_proxy(ProxyCycle(["http://a:1"])) == "http://a:1"


def test_resolve_calls_sync_factory():
    assert resolve_proxy(lambda: "http://f:1") == "http://f:1"


def test_resolve_rejects_unsupported_values():
    with pytest.raises(TypeError, match="proxy must be"):
        resolve_proxy({"country": "us"})  # type: ignore[arg-type]


def test_resolve_rejects_async_factory_on_sync_client():
    async def factory():
        return "http://f:1"

    with pytest.raises(TypeError, match="AsyncSurfsky"):
        resolve_proxy(factory)


async def test_aresolve_awaits_async_factory():
    async def factory():
        return Proxy(type="datacenter", country="de")

    picked = await aresolve_proxy(factory)
    assert picked == Proxy(type="datacenter", country="de")


def test_custom_source_subclass():
    class Fixed(ProxySource):
        def pick(self):
            return Proxy(type="residential", country="us")

    assert resolve_proxy(Fixed()) == Proxy(type="residential", country="us")


def test_start_one_time_accepts_source(httpx_mock, client):
    httpx_mock.add_response(method="POST", url=_ONE_TIME, json=_session_json())
    client.profiles.start_one_time(proxy=ProxyCycle(["socks5://u:p@h:1080"]))
    assert _sent_proxy(httpx_mock) == "socks5://u:p@h:1080"


@pytest.mark.parametrize("source", [ProxyCycle, ProxyRandom])
def test_sources_hand_proxy_objects_to_the_start(httpx_mock, client, source):
    httpx_mock.add_response(method="POST", url=_ONE_TIME, json=_session_json())
    client.profiles.start_one_time(proxy=source([Proxy(type="mobile", country="fr")]))
    assert _sent_proxy(httpx_mock) == {"type": "mobile", "country": "fr"}


def test_profile_start_accepts_proxy(httpx_mock, client):
    uuid = "a" * 32
    httpx_mock.add_response(
        method="POST", url=f"https://api.test/profiles/{uuid}/start", json=_session_json()
    )
    client.profiles.start(uuid, proxy=Proxy(type="datacenter", country="us"))
    assert _sent_proxy(httpx_mock) == {"type": "datacenter", "country": "us"}


async def test_async_start_accepts_async_factory(httpx_mock):
    async def factory():
        return Proxy(type="datacenter")

    httpx_mock.add_response(method="POST", url=_ONE_TIME, json=_session_json())
    async with AsyncSurfsky(api_token="t", base_url="https://api.test") as aclient:
        await aclient.profiles.start_one_time(proxy=factory)
    assert _sent_proxy(httpx_mock) == {"type": "datacenter"}


def test_datacenter_countries_come_in_the_residential_shape(httpx_mock, client):
    httpx_mock.add_response(
        method="GET",
        url="https://api.test/proxies/countries?type=datacenter",
        json={"success": True, "data": [{"code": "de", "name": "Germany"}]},
    )
    [country] = client.proxies.countries("datacenter")
    assert (country.code, country.name) == ("de", "Germany")


def test_traffic_reads_both_kinds(httpx_mock, client):
    httpx_mock.add_response(
        method="GET",
        url="https://api.test/proxies/traffic",
        json={
            "success": True,
            "data": {
                "datacenter": {
                    "limit_gb": 5,
                    "limit_bytes": 5_000_000_000,
                    "used_bytes": 1_200_000,
                    "remaining_bytes": 4_998_800_000,
                    "remaining_gb": 4.9988,
                    "reset_time": 1796700000,
                    "24h": {"bytes": 1_200_000, "gb": 0.0012},
                    "7d": {"bytes": 1_200_000, "gb": 0.0012},
                    "30d": {"bytes": 1_200_000, "gb": 0.0012},
                },
                "residential": {
                    "24h": {"bytes": 0, "gb": 0.0},
                    "7d": {"bytes": 52_000_000, "gb": 0.052},
                    "30d": {"bytes": 910_000_000, "gb": 0.91},
                },
            },
        },
    )
    traffic = client.proxies.traffic()
    assert traffic.datacenter is not None and traffic.residential is not None
    assert traffic.datacenter.remaining_bytes == 4_998_800_000
    assert traffic.datacenter.reset_time == 1796700000
    assert traffic.datacenter.last_24h is not None
    assert traffic.datacenter.last_24h.size_bytes == 1_200_000
    assert traffic.residential.last_30d is not None
    assert traffic.residential.last_30d.gb == 0.91


def test_traffic_of_a_kind_the_plan_lacks_is_none(httpx_mock, client):
    httpx_mock.add_response(
        method="GET",
        url="https://api.test/proxies/traffic",
        json={"success": True, "data": {
            "datacenter": None,
            "residential": {"24h": {"bytes": 1024, "gb": 0.0}},
        }},
    )
    traffic = client.proxies.traffic()
    assert traffic.datacenter is None
    assert traffic.residential is not None and traffic.residential.last_7d is None


@pytest.mark.parametrize(
    ("code", "exc", "proxy"),
    [
        ("traffic_limit_reached", TrafficLimitError, Proxy(type="datacenter")),
        ("shared_traffic_limit_reached", TrafficLimitError, Proxy(type="datacenter")),
        (
            "premium_traffic_limit_reached",
            TrafficLimitError,
            Proxy(type="residential", country="us"),
        ),
        ("monthly_session_limit_reached", MonthlySessionLimitError, None),
        ("parallel_browsers_limit_reached", RateLimitError, None),  # the pool's backpressure
    ],
)
def test_quota_429_is_typed_and_not_retried(httpx_mock, client, code, exc, proxy):
    httpx_mock.add_response(
        method="POST",
        url=_ONE_TIME,
        status_code=429,
        json={"success": False, "msg": "Quota reached.", "data": None, "code": code},
    )
    with pytest.raises(exc) as info:
        client.profiles.start_one_time(proxy=proxy)
    assert info.value.code == code
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.parametrize(
    ("status", "code", "exc", "parent"),
    [
        (403, "proxy_type_unavailable", ProxyTypeUnavailableError, ForbiddenError),
        (403, "shared_pool_unavailable", ProxyTypeUnavailableError, ForbiddenError),
        (403, "premium_pool_unavailable", ProxyTypeUnavailableError, ForbiddenError),
        (400, "proxy_country_unavailable", ProxyCountryUnavailableError, BadRequestError),
        (400, "shared_pool_country_unavailable", ProxyCountryUnavailableError, BadRequestError),
    ],
)
def test_a_proxy_the_plan_cannot_give_is_typed(
    httpx_mock, client, status, code, exc, parent
):
    httpx_mock.add_response(
        method="POST",
        url=_ONE_TIME,
        status_code=status,
        json={"success": False, "msg": "No proxy.", "data": None, "code": code},
    )
    with pytest.raises(exc) as info:
        client.profiles.start_one_time(proxy=Proxy(type="datacenter", country="zz"))
    assert info.value.code == code and isinstance(info.value, parent)


def test_city_without_region_is_rejected_client_side():
    # the server raises "'city' requires 'region'"; catch it before the round trip
    with pytest.raises(ValueError, match="region"):
        Proxy(country="us", city="chicago")
    assert Proxy(country="us", region="il", city="chicago").city == "chicago"


def test_more_than_five_extensions_is_rejected_client_side():
    from surfsky.types import OneTimeStartRequest

    with pytest.raises(ValueError):
        OneTimeStartRequest(extensions=[f"ext-{i}" for i in range(6)])


def test_regional_pool_and_gps_targeting():
    assert Proxy(pool="westeurope").pool == "westeurope"
    assert Proxy(lat=48.85, lon=2.35).lat == 48.85


def test_the_three_targeting_modes_are_exclusive():
    with pytest.raises(ValueError, match="targeting modes"):
        Proxy(pool="asia", country="jp")
    with pytest.raises(ValueError, match="targeting modes"):
        Proxy(lat=1.0, lon=2.0, country="jp")


def test_partial_targeting_is_rejected():
    with pytest.raises(ValueError, match="lat.*lon|lon.*lat"):
        Proxy(lat=48.85)
    with pytest.raises(ValueError, match="country"):
        Proxy(type="residential", region="il")
    with pytest.raises(ValueError, match="country"):
        Proxy(asn=7018)


def test_the_geo_catalogue_narrows_country_to_region_to_city(httpx_mock, client):
    httpx_mock.add_response(
        method="GET", url="https://api.test/proxies/countries?type=residential",
        json={"success": True, "data": [{"code": "us", "name": "United States"}]},
    )
    httpx_mock.add_response(
        method="GET", url="https://api.test/proxies/regions/us",
        json={"success": True, "data": [
            {"code": "il", "name": "Illinois", "country_code": "us"}
        ]},
    )
    httpx_mock.add_response(
        method="GET", url="https://api.test/proxies/cities/us/il",
        json={"success": True, "data": [
            {"code": "chicago", "name": "Chicago", "region_code": "il",
             "country_code": "us"}
        ]},
    )
    [country] = client.proxies.countries()
    [region] = client.proxies.regions(country.code)
    [city] = client.proxies.cities(country.code, region.code)
    assert (country.code, region.code, city.code) == ("us", "il", "chicago")
    assert city.region_code == "il"


def test_the_catalogue_ids_stay_one_path_segment_each(httpx_mock, client):
    # a region carrying a slash must not walk up into /proxies/countries
    httpx_mock.add_response(
        method="GET", url="https://api.test/proxies/cities/us/il%2F..",
        json={"success": True, "data": []},
    )
    assert client.proxies.cities("us", "il/..") == []
    with pytest.raises(ValueError, match="empty"):
        client.proxies.regions("")
