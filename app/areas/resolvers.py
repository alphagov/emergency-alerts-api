from abc import ABC, abstractmethod
from collections import defaultdict
from uuid import UUID

from app.dao.areas_dao import AreasDAO


class AreaResolutionError(Exception):
    """Raised when an area ID cannot be resolved."""


class AreaResolver(ABC):
    @classmethod
    @abstractmethod
    def can_resolve(cls, area_id: str) -> bool:
        pass

    @classmethod
    @abstractmethod
    def resolve_all(cls, area_ids: list[str], message_areas: dict | None = None) -> list[dict]:
        pass


class CoordinateAreaResolver(AreaResolver):
    @classmethod
    def can_resolve(cls, area_id):
        return area_id.startswith("coordinates_")

    @classmethod
    def resolve_all(cls, area_ids, message_areas):
        message_areas = message_areas or {}
        area_lookup = dict(
            zip(
                message_areas.get("ids", []),
                message_areas.get("names", []),
            )
        )

        areas = []

        for area_id in area_ids:
            area_name = area_lookup.get(area_id)
            if not area_name:
                raise AreaResolutionError(f"Coordinate area not found: '{area_id}'")
            areas.append(
                {
                    "id": area_id,
                    "name": area_name,
                    "geographic_id": None,
                    "geography_type_name": "coordinates",
                }
            )

        return areas


class GeographyAreaResolver(AreaResolver):
    """
    Anything with a UUID is treated as an area in the geography_polygons table.
    """

    @classmethod
    def can_resolve(cls, area_id):
        try:
            UUID(area_id)
            return True
        except ValueError:
            return False

    @classmethod
    def resolve_all(cls, area_ids, message_areas=None):
        areas = AreasDAO.get_areas_by_ids(set(area_ids))

        if len(areas) != len(set(area_ids)):
            raise AreaResolutionError("No area could be found for one or more area IDs")

        return [
            {
                **area_data["area"].serialize(),
                "geography_type_name": area_data["geography_type_name"],
            }
            for area_data in areas
        ]


class LegacyAreaResolver(AreaResolver):
    """
    Default resolver.
    Anything not matching uuids or coordinate formats is treated as a legacy ID.
    """

    @classmethod
    def can_resolve(cls, area_id):
        return True

    @classmethod
    def resolve_all(cls, area_ids, message_areas=None):

        geographic_ids = []

        for area_id in area_ids:
            try:
                _, geographic_id = area_id.split("-", 1)
            except ValueError:
                raise AreaResolutionError(f"Invalid legacy area ID: '{area_id}'")

            geographic_ids.append(geographic_id)

        areas = AreasDAO.get_areas_by_geographic_ids(geographic_ids)

        if len(areas) != len(geographic_ids):
            raise AreaResolutionError("No area could be found for one or more geographic IDs.")

        return [
            {
                **area_data["area"].serialize(),
                "geography_type_name": area_data["geography_type_name"],
            }
            for area_data in areas
        ]


class AreaResolverRegistry:
    RESOLVERS = (
        CoordinateAreaResolver,
        GeographyAreaResolver,
        LegacyAreaResolver,
    )

    @classmethod
    def get_resolver(cls, area_id):
        for resolver in cls.RESOLVERS:
            if resolver.can_resolve(area_id):
                return resolver

    @classmethod
    def resolve_all(cls, area_ids, message_areas):
        groups = defaultdict(list)

        for area_id in area_ids:
            resolver = cls.get_resolver(area_id)
            groups[resolver].append(area_id)

        resolved = []

        for resolver, ids in groups.items():
            resolved.extend(resolver.resolve_all(ids, message_areas))

        return resolved
