import uuid

import pandas as pd
from geoalchemy2 import WKTElement
from sqlalchemy import Integer, bindparam, func, insert, text
from sqlalchemy.orm import aliased, selectinload

from app import db
from app.models import (
    GeographyPolygons,
    GeographyType,
    GeographyTypeLabel,
    GeographyVersion,
)


class AreasDAO:
    """Data access object for querying and manipulating geographic areas,
    using GeographyPolygons, GeographyType and GeographyVersion models"""

    # -------------------------------------
    # The following methods are for inserting data into database, with add-areas command

    @staticmethod
    def add_geography_type_if_not_already_stored(name, route, name_singular, display_order=None):
        # Check that type isn't already stored
        geography_type = GeographyType.query.filter_by(name=name).one_or_none()
        if not geography_type:
            geography_type = GeographyType(
                name=name, route=route, name_singular=name_singular, display_order=display_order
            )
            db.session.add(geography_type)
        db.session.flush()
        return geography_type

    @staticmethod
    def add_geography_version(geography_type_id, version, source_url, state="active"):
        # create if version doesn't exist already, otherwise return None
        geography_version = GeographyVersion.query.filter_by(
            geography_type_id=geography_type_id, version=version, source_url=source_url
        ).one_or_none()

        if geography_version:
            return None

        geography_version = GeographyVersion(
            geography_type_id=geography_type_id,
            version=version,
            source_url=source_url,
            state=state,
        )
        db.session.add(geography_version)
        db.session.flush()
        return geography_version

    @staticmethod
    def deactivate_geography_versions_for_routes(routes):
        geography_type_ids = db.session.query(GeographyType.id).filter(GeographyType.route.in_(routes))
        return GeographyVersion.query.filter(
            GeographyVersion.geography_type_id.in_(geography_type_ids),
            GeographyVersion.state == "active",
        ).update({"state": "inactive"}, synchronize_session=False)

    @staticmethod
    def add_geography_polygons(rows, geography_version_id, parent_areas, sub_area, is_selectable, area_type=None):
        """Bulk insert a dataframe chunk using SQLAlchemy's insert to GeographyPolygons"""
        parent_id = None
        if rows.empty:
            return

        geography_polygons_list = []
        for row in rows.to_dict(orient="records"):
            id = uuid.uuid4()
            parent_geography_id = row["parent_geography_id"]

            if pd.isna(parent_geography_id):
                # So that when inserted, it shall be null
                parent_geography_id = None

            # If the data to be added belongs to child area type (sub area),
            # retrieve parent ID from dictionary
            if sub_area and parent_geography_id:
                parent_id = parent_areas[parent_geography_id]
            parent_areas[row["geographic_id"]] = id

            geography_polygons_list.append(
                {
                    "id": id,
                    "geographic_id": row["geographic_id"],
                    "name": row["name"],
                    "geometry": WKTElement(row["geometry"], srid=4326),
                    "parent_geography_id": parent_id if sub_area else None,
                    "geography_version_id": geography_version_id,
                    "is_selectable": is_selectable,
                    "area_type": area_type,
                }
            )
        db.session.execute(insert(GeographyPolygons), geography_polygons_list)
        db.session.flush()
        return parent_areas

    # -------------------------------
    @staticmethod
    def get_area(area_id):
        """Return an area and its geography type route"""
        area_result = (
            db.session.query(
                GeographyPolygons,
                GeographyType.route.label("geography_type_name"),
            )
            .join(
                GeographyVersion,
                GeographyPolygons.geography_version_id == GeographyVersion.id,
            )
            .join(
                GeographyType,
                GeographyVersion.geography_type_id == GeographyType.id,
            )
            .filter(GeographyPolygons.id == area_id)
            .one_or_none()
        )

        if area_result is None:
            return None

        area, geography_type_name = area_result

        return {
            "area": area,
            "geography_type_name": geography_type_name,
        }

    @staticmethod
    def get_area_by_geographic_id_and_type_route(geographic_id, type_route):
        """Returns an area with the specified geographic id and geography type, or None"""
        geography_type = AreasDAO.get_geography_type(type_route)

        if geography_type:
            area_query = GeographyPolygons.query.filter_by(
                geography_version_id=geography_type[0], geographic_id=geographic_id
            )
            return area_query.one_or_none()
        else:
            return None

    @staticmethod
    def geography_version_ordering():
        """Returns expressions for ordering geography versions semantically"""
        major = func.split_part(GeographyVersion.version, ".", 1).cast(Integer)
        minor = func.split_part(GeographyVersion.version, ".", 2).cast(Integer)
        patch = func.split_part(GeographyVersion.version, ".", 3).cast(Integer)

        return major.desc(), minor.desc(), patch.desc()

    @staticmethod
    def get_geography_types():
        """
        Returns the active geography types and their latest versions,
        including their labels.
        """
        return (
            db.session.query(
                GeographyVersion.id.label("version_id"),
                GeographyType,
            )
            .join(
                GeographyType,
                GeographyVersion.geography_type_id == GeographyType.id,
            )
            .options(selectinload(GeographyType.labels))
            .filter(GeographyVersion.state == "active")
            .distinct(GeographyVersion.geography_type_id)
            .order_by(
                GeographyVersion.geography_type_id,
                *AreasDAO.geography_version_ordering(),
                GeographyVersion.id.desc(),
            )
            .all()
        )

    @staticmethod
    def get_geography_type(type_route):
        """
        Returns geography type for the specified route, with its latest version_id, or None
        """

        return (
            db.session.query(GeographyVersion.id.label("version_id"), GeographyType)
            .join(
                GeographyType,
                GeographyVersion.geography_type_id == GeographyType.id,
            )
            .filter(GeographyVersion.state == "active", GeographyType.route == type_route)
            .distinct(GeographyVersion.geography_type_id)
            .order_by(
                GeographyVersion.geography_type_id, *AreasDAO.geography_version_ordering(), GeographyVersion.id.desc()
            )
            .one_or_none()
        )

    @staticmethod
    def get_version_ids(library):
        """Return the version IDs for a library route or a version ID."""
        if not library:
            return []

        try:
            uuid.UUID(str(library))
        except (TypeError, ValueError, AttributeError):
            geography_type = AreasDAO.get_geography_type(library)
            return [geography_type[0]] if geography_type else []
        else:
            return [library]

    @staticmethod
    def _area_has_children():
        child_area = aliased(GeographyPolygons)
        return (
            db.session.query(child_area.id)
            .filter(
                child_area.parent_geography_id == GeographyPolygons.id,
                child_area.geography_version_id == GeographyPolygons.geography_version_id,
            )
            .exists()
        )

    @staticmethod
    def get_geography_type_examples(type_route):
        """Returns the area count and first four area names for a
        geography type with specified route"""
        version_ids = AreasDAO.get_version_ids(type_route)
        if not version_ids:
            return {
                "count": 0,
                "examples": [],
            }

        area_query = GeographyPolygons.query.filter(
            GeographyPolygons.geography_version_id.in_(version_ids),
        )

        count = area_query.count()
        examples = [
            name
            for (name,) in (
                area_query.with_entities(GeographyPolygons.name)
                .distinct()
                .order_by(GeographyPolygons.name)
                .limit(4)
                .all()
            )
        ]
        return {
            "count": count,
            "examples": examples,
        }

    @staticmethod
    def get_areas(version_id, parent_id=None):
        """Returns unique list of areas either with specified parent_id,
        or without parent, for specified geography type route"""
        version_ids = AreasDAO.get_version_ids(version_id)
        area_query = GeographyPolygons.query.filter(
            GeographyPolygons.geography_version_id.in_(version_ids),
        )

        if parent_id is not None:
            area_query = area_query.filter(
                GeographyPolygons.parent_geography_id == parent_id,
            )
        else:
            area_query = area_query.filter(
                GeographyPolygons.parent_geography_id.is_(None),
            )

        return area_query.order_by(
            GeographyPolygons.name,
            GeographyPolygons.id,
        ).all()

    @staticmethod
    def get_areas_with_children(version_id):
        version_ids = AreasDAO.get_version_ids(version_id)
        if not version_ids:
            return []

        areas = GeographyPolygons.query.filter(
            GeographyPolygons.geography_version_id.in_(version_ids),
            AreasDAO._area_has_children(),
        ).order_by(
            GeographyPolygons.name,
            GeographyPolygons.id,
        )

        unique_areas = {}
        for area in areas:
            unique_areas.setdefault(area.name, area)
        return list(unique_areas.values())

    @staticmethod
    def get_area_ids_with_children(version_id, area_ids):
        if not area_ids:
            return set()

        version_ids = AreasDAO.get_version_ids(version_id)
        if not version_ids:
            return set()

        child_parent_ids = (
            db.session.query(GeographyPolygons.parent_geography_id)
            .filter(
                GeographyPolygons.geography_version_id.in_(version_ids),
                GeographyPolygons.parent_geography_id.in_(area_ids),
            )
            .distinct()
        )
        return {parent_id for (parent_id,) in child_parent_ids}

    @staticmethod
    def get_latest_versions_for_local_authorities():
        """Returns the latest version for local authorities"""
        return AreasDAO.get_version_ids("local_authorities")

    @staticmethod
    def get_areas_by_ids(area_ids):
        """Returns areas for the specified IDs (UUIDs)."""

        area_query = (
            db.session.query(
                GeographyPolygons,
                func.coalesce(GeographyPolygons.area_type, GeographyType.route).label("geography_type_name"),
            )
            .join(
                GeographyVersion,
                GeographyPolygons.geography_version_id == GeographyVersion.id,
            )
            .join(
                GeographyType,
                GeographyVersion.geography_type_id == GeographyType.id,
            )
        )

        areas = area_query.filter(GeographyPolygons.id.in_(area_ids)).all()

        return [
            {
                "area": area,
                "geography_type_name": geography_type_name,
            }
            for area, geography_type_name in areas
        ]

    @staticmethod
    def get_areas_by_names(area_names, type_route=None, exclude_leaf_areas=False):
        area_query = GeographyPolygons.query

        if type_route:
            version_ids = AreasDAO.get_version_ids(type_route)
            if not version_ids:
                return []

            area_query = area_query.filter(
                GeographyPolygons.geography_version_id.in_(version_ids),
            )

        if exclude_leaf_areas:
            area_query = area_query.filter(AreasDAO._area_has_children())

        return area_query.filter(
            GeographyPolygons.name.in_(area_names),
        ).all()

    @staticmethod
    def get_areas_by_geographic_ids(geographic_ids, type_route=None):
        """Return areas matching geographic IDs and geography type."""
        if not geographic_ids:
            return []

        area_query = GeographyPolygons.query

        if type_route:
            version_ids = AreasDAO.get_version_ids(type_route)
            if not version_ids:
                return []

            area_query = area_query.filter(
                GeographyPolygons.geography_version_id.in_(version_ids),
            )

        return [
            {
                "area": area,
                "geography_type_name": type_route,
            }
            for area in area_query.filter(
                GeographyPolygons.geographic_id.in_(geographic_ids),
            ).all()
        ]

    @staticmethod
    def check_coordinates_valid(first_coordinate, second_coordinate, coordinate_type):
        if first_coordinate is None or second_coordinate is None:
            return False

        try:
            first_val = float(first_coordinate)
            second_val = float(second_coordinate)
        except (TypeError, ValueError):
            return False

        if coordinate_type == "latitude_longitude":
            lat = first_val
            lon = second_val
            point_wkt = f"POINT({lon} {lat})"
            # Spatial Reference Identifier (SRID) for latitude and longitude coordinates
            srid_in = 4326
        elif coordinate_type == "easting_northing":
            easting = first_val
            northing = second_val
            point_wkt = f"POINT({easting} {northing})"
            # Spatial Reference Identifier (SRID) for Cartesian - eastings and northings coordinates
            srid_in = 27700
        else:
            # Unsupported coordinate type
            return False

        # Retrieve the country area IDs as these will be the basis for
        # checking whether or not coordinates are within UK
        country_geography = AreasDAO.get_geography_type("countries")
        if country_geography:
            country_areas = AreasDAO.get_areas(country_geography[0])
        else:
            country_areas = []

        area_ids = [str(area.id) for area in country_areas]

        sql = text("""
            SELECT EXISTS (
                SELECT 1
                FROM geography_polygons gp
                WHERE gp.id IN :country_area_ids
                AND ST_Contains(
                    gp.geometry,
                    ST_Transform(
                        ST_GeomFromText(:point_wkt, :srid_in),
                        4326
                    )
                )
            );
            """)

        result = db.session.execute(
            sql,
            {"point_wkt": point_wkt, "srid_in": srid_in, "country_area_ids": tuple(area_ids)},
        ).scalar()

        return bool(result)

    @staticmethod
    def create_area(geometries):
        """Combines multiple geometries and returns the combined area as WKT string"""
        sql = text("""
            SELECT ST_ASText(
                ST_UnaryUnion(
                    ST_Collect(geom)
                )
            )
            FROM unnest(:geometries) AS geom
            """)
        return db.session.execute(sql, {"geometries": geometries}).scalar()

    @staticmethod
    def create_circle_area(centroid, radius):
        """Returns the area as WKT string for the 'circle' area generated using centroid and radius as buffer"""
        radius = radius * 1000
        query = """
            SELECT
                ST_AsText(
                    ST_Transform(
                        ST_Buffer(
                            ST_Transform(
                                ST_GeomFromText(:centroid, 4326),
                                27700
                            ),
                            :radius
                        ),
                        4326
                    )
                );
        """
        return db.session.execute(query, {"centroid": centroid, "radius": radius}).scalar()

    @staticmethod
    def get_dominant_parent_geography_id(area_wkt, type_route="local_authorities"):
        """Return the ID of the area intersecting the largest part of area_wkt."""

        parent_type_version_ids = AreasDAO.get_version_ids(type_route)
        if not parent_type_version_ids:
            return None

        # Find the lowest local-authority level that overlaps the geometry, excluding
        # counties whose children are themselves non-leaf areas and excluding wards.
        sql = text("""
            WITH child AS (
                SELECT ST_GeomFromText(:area_wkt, 4326) AS geometry
            )
            SELECT parent.id
            FROM geography_polygons AS parent
            CROSS JOIN child
            WHERE parent.geography_version_id IN :parent_type_version_ids
              AND ST_Intersects(child.geometry, parent.geometry)
              AND EXISTS (
                  SELECT 1
                  FROM geography_polygons AS child_area
                  WHERE child_area.parent_geography_id = parent.id
                    AND child_area.geography_version_id = parent.geography_version_id
              )
              AND NOT EXISTS (
                  SELECT 1
                  FROM geography_polygons AS child_area
                  JOIN geography_polygons AS grandchild_area
                    ON grandchild_area.parent_geography_id = child_area.id
                   AND grandchild_area.geography_version_id = child_area.geography_version_id
                  WHERE child_area.parent_geography_id = parent.id
                    AND child_area.geography_version_id = parent.geography_version_id
              )
            ORDER BY ST_Area(
                ST_Transform(
                    ST_Intersection(child.geometry, parent.geometry),
                    27700
                )
            ) DESC
            LIMIT 1
        """).bindparams(bindparam("parent_type_version_ids", expanding=True))

        result = db.session.execute(
            sql,
            {
                "area_wkt": area_wkt,
                "parent_type_version_ids": parent_type_version_ids,
            },
        ).first()

        return result[0] if result else None

    @staticmethod
    def get_parent_area_name(area_wkt):
        """
        Gets `parent_geography_id`, retrieves the area with this ID
        and then appends the parent area name to the name, if called
        """
        parent_id = AreasDAO.get_dominant_parent_geography_id(area_wkt)
        if not parent_id:
            return None
        parent = AreasDAO.get_area(parent_id)["area"]
        if not parent:
            return None
        name = parent.name
        if name.endswith(", City of"):
            return f"City of {name[:-9]}"
        if name.endswith(", County of"):
            return f"County of {name[:-11]}"
        return name

    @staticmethod
    def create_geography_type_label(
        geography_type_id,
        fieldname,
        fieldvalue,
        level,
    ):
        label = GeographyTypeLabel.query.filter_by(
            geography_type_id=geography_type_id,
            fieldname=fieldname,
            level=level,
        ).first()

        if label:
            label.fieldvalue = fieldvalue
        else:
            label = GeographyTypeLabel(
                geography_type_id=geography_type_id,
                fieldname=fieldname,
                fieldvalue=fieldvalue,
                level=level,
            )
            db.session.add(label)

        return label

    @staticmethod
    def get_geography_type_labels(geography_type_id):
        return (
            GeographyTypeLabel.query.filter_by(geography_type_id=geography_type_id)
            .order_by(
                GeographyTypeLabel.level,
                GeographyTypeLabel.fieldname,
            )
            .all()
        )

    @staticmethod
    def get_geography_type_labels_filtered(
        geography_type_id,
        level=None,
        fieldname=None,
    ):
        query = GeographyTypeLabel.query.filter_by(geography_type_id=geography_type_id)

        if level is not None:
            query = query.filter_by(level=level)

        if fieldname is not None:
            query = query.filter_by(fieldname=fieldname)

        return query.order_by(
            GeographyTypeLabel.level,
            GeographyTypeLabel.fieldname,
        ).all()
