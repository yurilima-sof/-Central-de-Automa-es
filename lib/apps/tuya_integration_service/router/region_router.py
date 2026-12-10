import os

from packages.tuya_common.exceptions import UnsupportedRegionException
from packages.tuya_types.common import TuyaRegion


class RegionRouter:
    """Resolves Tuya Cloud base endpoints by region code."""

    REGION_ENDPOINTS: dict[str, str] = {
        TuyaRegion.US.value: "https://openapi.tuyaus.com",
        TuyaRegion.EU.value: "https://openapi.tuyaeu.com",
        TuyaRegion.CN.value: "https://openapi.tuyacn.com",
        TuyaRegion.IN.value: "https://openapi.tuyain.com",
    }

    def __init__(self, default_region: str = "us", mock_base_url: str | None = None) -> None:
        self.default_region = default_region.lower()
        self.mock_base_url = mock_base_url or os.getenv("TUYA_MOCK_BASE_URL")

    def get_base_url(self, region: str | None = None) -> str:
        """Returns the base API URL for the specified region."""
        if self.mock_base_url:
            return self.mock_base_url.rstrip("/")

        reg = (region or self.default_region).lower()
        if reg not in self.REGION_ENDPOINTS:
            raise UnsupportedRegionException(
                f"Unsupported Tuya region: '{reg}'. Supported regions are {list(self.REGION_ENDPOINTS.keys())}"
            )

        return self.REGION_ENDPOINTS[reg]
