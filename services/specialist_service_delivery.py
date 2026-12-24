from dataclasses import dataclass


SERVICE_FORMATS = ("at_client", "at_provider", "remote")
DELIVERY_KEY = "service_delivery"
SERVICE_COVERAGE_RADII_KM = (5, 10, 25, 50, 100)


@dataclass(frozen=True)
class ServiceDelivery:
    formats: tuple[str, ...]
    area: str | None = None
    coverage_radius_km: int | None = None

    def __post_init__(self):
        if not self.formats or any(code not in SERVICE_FORMATS for code in self.formats):
            raise ValueError("Choose a supported service format.")
        formats = tuple(code for code in SERVICE_FORMATS if code in self.formats)
        area = " ".join((self.area or "").split())
        if formats != ("remote",) and not 1 <= len(area) <= 120:
            raise ValueError("Enter a service area.")
        radius = self.coverage_radius_km
        if radius is not None and (
            "at_client" not in formats or type(radius) is not int or radius not in SERVICE_COVERAGE_RADII_KM
        ):
            raise ValueError("Choose a supported travel radius for a client visit.")
        object.__setattr__(self, "formats", formats)
        object.__setattr__(self, "area", None if formats == ("remote",) else area)

    def as_metadata(self) -> dict:
        data = {"formats": list(self.formats), "area": self.area}
        if self.coverage_radius_km is not None:
            data["coverage_radius_km"] = self.coverage_radius_km
        return data


def read_service_delivery(metadata) -> ServiceDelivery | None:
    raw = metadata.get(DELIVERY_KEY) if isinstance(metadata, dict) else None
    if not isinstance(raw, dict) or not isinstance(raw.get("formats"), list):
        return None
    area = raw.get("area")
    if area is not None and not isinstance(area, str):
        return None
    try:
        formats = tuple(raw["formats"])
        radius = raw.get("coverage_radius_km")
        if "at_client" not in formats or type(radius) is not int or radius not in SERVICE_COVERAGE_RADII_KM:
            radius = None
        return ServiceDelivery(formats, area, radius)
    except ValueError:
        return None
