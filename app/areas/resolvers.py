from abc import ABC, abstractmethod
from collections import defaultdict
from uuid import UUID

import shapely

from app.areas.area_utils import convert_to_long_lat_coordinates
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
    def resolve_all(cls, area_ids: list[str]) -> list[dict]:
        pass


class CoordinateAreaResolver(AreaResolver):
    @classmethod
    def can_resolve(cls, area_id):
        return area_id.startswith("coordinates_")

    @classmethod
    def resolve_all(cls, area_ids):
        areas = []

        for area_id in area_ids:
            try:
                (
                    _,
                    first_coordinate,
                    second_coordinate,
                    radius,
                    coordinate_type,
                ) = area_id.split("_", 4)

                radius = float(radius)
                first_coordinate = float(first_coordinate)
                second_coordinate = float(second_coordinate)

            except (TypeError, ValueError):
                raise AreaResolutionError(f"Invalid coordinate area ID: '{area_id}'")

            try:
                longitude, latitude = convert_to_long_lat_coordinates(
                    first_coordinate,
                    second_coordinate,
                    coordinate_type,
                )
            except Exception:
                raise AreaResolutionError("Invalid coordinate values or coordinate type")

            if coordinate_type == "latitude_longitude":
                name = f"{radius:g}km around " f"{first_coordinate:g} latitude, " f"{second_coordinate:g} longitude"
            elif coordinate_type == "easting_northing":
                name = (
                    f"{radius:g}km around the easting of "
                    f"{first_coordinate:g} and the northing of "
                    f"{second_coordinate:g}"
                )
            else:
                raise AreaResolutionError("Invalid coordinate values or coordinate type")

            centroid = shapely.Point(longitude, latitude).wkt

            parent_area = AreasDAO.get_parent_area_name(centroid)

            if parent_area:
                name = f"{name}, in {parent_area}"

            areas.append(
                {
                    "id": area_id,
                    "name": name,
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
    def resolve_all(cls, area_ids):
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
    def resolve_all(cls, area_ids):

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
    def resolve_all(cls, area_ids):
        groups = defaultdict(list)

        for area_id in area_ids:
            resolver = cls.get_resolver(area_id)
            groups[resolver].append(area_id)

        resolved = []

        for resolver, ids in groups.items():
            resolved.extend(resolver.resolve_all(ids))

        return resolved
