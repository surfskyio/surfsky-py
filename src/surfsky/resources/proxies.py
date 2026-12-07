from typing import TYPE_CHECKING, Literal

from ..transport import Spec, list_of, ref
from ..types import ProxyCity, ProxyCountry, ProxyRegion, ProxyTraffic

if TYPE_CHECKING:
    from ..client import AsyncSurfsky, Surfsky

CountriesType = Literal["residential", "datacenter"]


def countries(
    type: CountriesType = "residential",
) -> Spec[list[ProxyCountry]]:
    return Spec(
        "GET", "/proxies/countries", params={"type": type}, parse=list_of(ProxyCountry)
    )


def regions(country: str) -> Spec[list[ProxyRegion]]:
    return Spec("GET", f"/proxies/regions/{ref(country)}", parse=list_of(ProxyRegion))


def cities(country: str, region: str) -> Spec[list[ProxyCity]]:
    return Spec(
        "GET", f"/proxies/cities/{ref(country)}/{ref(region)}", parse=list_of(ProxyCity)
    )


def traffic() -> Spec[ProxyTraffic]:
    return Spec("GET", "/proxies/traffic", parse=ProxyTraffic.model_validate)


class Proxies:
    def __init__(self, client: "Surfsky") -> None:
        self.client = client

    def countries(self, type: CountriesType = "residential") -> list[ProxyCountry]:
        return self.client.call(countries(type))

    def regions(self, country: str) -> list[ProxyRegion]:
        return self.client.call(regions(country))

    def cities(self, country: str, region: str) -> list[ProxyCity]:
        return self.client.call(cities(country, region))

    def traffic(self) -> ProxyTraffic:
        return self.client.call(traffic())


class AsyncProxies:
    def __init__(self, client: "AsyncSurfsky") -> None:
        self.client = client

    async def countries(self, type: CountriesType = "residential") -> list[ProxyCountry]:
        return await self.client.call(countries(type))

    async def regions(self, country: str) -> list[ProxyRegion]:
        return await self.client.call(regions(country))

    async def cities(self, country: str, region: str) -> list[ProxyCity]:
        return await self.client.call(cities(country, region))

    async def traffic(self) -> ProxyTraffic:
        return await self.client.call(traffic())
