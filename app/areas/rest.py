import copy
import uuid

import shapely
from emergency_alerts_utils.formatters import formatted_list
from emergency_alerts_utils.polygons import Polygons
from flask import Blueprint, jsonify, request
from geoalchemy2.shape import to_shape

from app.areas.area_utils import (
    convert_to_long_lat_coordinates,
    reorder_polygons_to_long_lat,
    wkt_geometry_to_alert_polygons,
)
from app.areas.resolvers import AreaResolutionError, AreaResolverRegistry
from app.areas.validation import validate_bulk_area_input
from app.dao.areas_dao import AreasDAO
from app.dao.broadcast_message_dao import (
    dao_get_broadcast_message_by_id_and_service_id,
)
from app.dao.broadcast_message_history_dao import (
    dao_create_broadcast_message_version,
)
from app.dao.dao_utils import dao_save_object
from app.dao.templates_dao import (
    dao_get_template_by_id_and_service_id,
    dao_update_template,
)
from app.schemas import (
    template_schema,
)

areas_blueprint = Blueprint(
    "areas",
    __name__,
    url_prefix="/areas",
)


def _get_area_by_id(area_id):
    try:
        area_uuid = uuid.UUID(str(area_id))
    except (TypeError, ValueError):
        return None

    areas = AreasDAO.get_areas_by_ids({area_uuid})
    return areas[0]["area"] if areas else None


@areas_blueprint.route("/<area_id>", methods=["GET"])
def get_area_by_id(area_id):
    area_data = AreasDAO.get_area(area_id)

    if area_data is None:
        return jsonify({"message": "Area not found"}), 404

    area = area_data["area"]

    return jsonify(
        {
            "data": {
                **area.serialize(),
                "geography_type_name": area_data["geography_type_name"],
            }
        }
    )


@areas_blueprint.route("/<service_id>/<message_id>/<message_type>/get-areas", methods=["POST"])
def get_areas_by_ids(service_id, message_id, message_type):
    data = request.get_json() or {}
    area_ids = data.get("area_ids") or []

    # Preserve order while removing duplicates
    unique_ids = list(dict.fromkeys(area_ids))

    try:
        message = _get_message(
            service_id,
            message_id,
            message_type,
        )
    except ValueError:
        return jsonify({"message": "Unsupported message type"}), 400

    try:
        areas = AreaResolverRegistry.resolve_all(unique_ids, message.areas)
        return jsonify({"data": areas})

    except AreaResolutionError as exc:
        return jsonify({"message": str(exc)}), 400


@areas_blueprint.route("/geography-types/<version_id>/areas", methods=["GET"])
@areas_blueprint.route("/geography-types/<version_id>/<parent_id>/areas", methods=["GET"])
def get_areas_by_version_id(version_id, parent_id=None):
    """Returns all areas for a specified geography version ID, and filtered by parent_id if provided"""
    data = AreasDAO.get_areas(version_id, parent_id)
    return jsonify({"data": _serialize_areas(data, version_id)})


@areas_blueprint.route("/geography-types/<version_id>/areas-with-children", methods=["GET"])
def get_areas_with_children_by_version_id(version_id):
    """Returns the non-leaf areas for a specified geography version ID"""
    data = AreasDAO.get_areas_with_children(version_id)
    return jsonify({"data": _serialize_areas(data, version_id)})


def _serialize_areas(data, version_id):
    area_ids_with_children = AreasDAO.get_area_ids_with_children(version_id, [area.id for area in data])
    areas = []
    for area in data:
        areas.append(
            {
                **area.serialize(),
                "has_children": area.id in area_ids_with_children,
            }
        )
    return areas


@areas_blueprint.route("/get-local-authorities-by-names", methods=["POST"])
def get_local_authorities_areas_by_names():
    """Returns a list of "local authority" areas (those that have local authority type)
    that have the names provided for the provided type, or error response with custom
    error messages set for the type"""
    data = request.get_json() or {}
    area_names = data.get("area_names")

    if error_response := validate_bulk_area_input(area_names):
        return jsonify({"message": error_response}), 400

    areas = AreasDAO.get_areas_by_names(area_names, "local_authorities", exclude_leaf_areas=True)
    found_by_name = {area.name: area.id for area in areas}

    # Returns 400 error for a missing name - error to then be
    # rendered as is in Admin application
    for name in area_names:
        if name not in found_by_name:
            message = f"Local authority '{name}' not found"
            return jsonify({"message": message}), 400

    ids = [found_by_name[name] for name in area_names]
    return jsonify({"data": ids})


@areas_blueprint.route("/get-areas-by-geographic-ids-and-type", methods=["POST"])
def get_areas_by_geographic_ids_and_type():
    """Returns a list of areas that have the geographic IDs as for the provided type"""
    data = request.get_json() or {}
    geographic_ids = data.get("geographic_ids") or []
    library_type = data.get("library_type")

    if error_response := validate_bulk_area_input(geographic_ids):
        return jsonify({"message": error_response}), 400

    areas = AreasDAO.get_areas_by_geographic_ids(
        geographic_ids,
        library_type,
    )

    found_by_geographic_id = {area_data["area"].geographic_id: area_data["area"].id for area_data in areas}

    # Return 400 for a geographic ID that could not be found. This error is
    # rendered by the Admin application.
    for geographic_id in geographic_ids:
        if geographic_id not in found_by_geographic_id:
            message = f"'{geographic_id}' not found"
            return jsonify({"message": message}), 400

    area_ids = [found_by_geographic_id[geographic_id] for geographic_id in geographic_ids]
    return jsonify({"data": area_ids})


@areas_blueprint.route("/geography-types", methods=["GET"])
def get_geography_types():
    """Returns a list of geography types/libraries, with their latest version ID"""
    results = AreasDAO.get_geography_types()
    geography_types = []

    for version_id, geography_type in results:
        geography_types.append(
            {
                "id": str(geography_type.id),
                "name": geography_type.name,
                "name_singular": geography_type.name_singular,
                "route": geography_type.route,
                "version_id": version_id,
                "display_order": geography_type.display_order,
                "labels": [label.serialize() for label in geography_type.labels],
            }
        )
    # Adds coordinates type for display on libraries page in Admin application
    geography_types.append(
        {
            "id": "coordinates",
            "name": "Coordinates",
            "name_singular": "Coordinates",
            "examples": [],
            "route": "coordinates",
            "areas": [],
            "display_order": 4,
            "labels": [
                {
                    "fieldname": "example_text",
                    "fieldvalue": "Use coordinates to create an alert area.",
                    "level": 0,
                }
            ],
        }
    )
    return jsonify({"data": geography_types})


@areas_blueprint.route("/geography-types/<type_route>/examples", methods=["GET"])
def get_geography_type_examples(type_route):
    """Returns the example hint text for a geography type/library"""
    data = AreasDAO.get_geography_type_examples(type_route)
    if not data or data["count"] == 0:
        return jsonify({"data": None})

    count = data["count"]
    example_areas = data["examples"]

    # Generates examples string to be displayed on Admin
    # applications 'libraries' page
    if count <= 4:
        examples = formatted_list(example_areas, before_each="", after_each="")
    else:
        shown = example_areas[:3]
        remaining = count - 3
        examples = f"{', '.join(shown)} and {remaining} more..."

    return jsonify({"data": examples})


@areas_blueprint.route("/<service_id>/<message_id>/<template_id>/add-areas-from-template", methods=["POST"])
def add_areas_from_template(service_id, message_id, template_id):
    """
    Adds areas to a broadcast_message from a template
    """
    try:
        message = _get_message(
            service_id,
            message_id,
            "broadcast",
        )
        template = _get_message(
            service_id,
            template_id,
            "templates",
        )
    except ValueError:
        return jsonify({"message": "Message or template not found"}), 400

    message.areas = copy.deepcopy(template.areas)

    return _save_message(
        message,
        service_id,
        "broadcast",
    )


@areas_blueprint.route("/<service_id>/<message_id>/<message_type>/add-areas", methods=["POST"])
def add_areas(service_id, message_id, message_type):
    """
    Adds predefined areas to either broadcast_message or template, determined by
    specified `message_type` and returns the message with area added
    """
    try:
        message = _get_message(
            service_id,
            message_id,
            message_type,
        )
    except ValueError:
        return jsonify({"message": "Unsupported message type"}), 400

    data = request.get_json() or {}
    area_ids = data.get("area_ids") or []

    if not area_ids:
        return jsonify({"message": "area_ids is required"}), 400

    areas = AreasDAO.get_areas_by_ids(set(area_ids))

    if len(areas) != len(set(area_ids)):
        return (
            jsonify(
                {
                    "message": "No area could be found for one or more area IDs",
                }
            ),
            400,
        )

    message_areas = message.areas or {}
    existing_ids = message_areas.get("ids", [])
    existing_names = message_areas.get("names", [])
    area_wkts = []

    #
    # Build an ID -> name lookup so we don't depend on the ordering
    # returned by get_areas_by_ids().
    #
    area_name_lookup = {}

    # The areas to be added to the message are sourced and converted to WKT strings,
    # combined into one WKT string and then this is converted into the simple_polygons
    # format (lists of paired coordinates for polygons) to be saved to message area

    for area in areas:
        area_wkts.append(to_shape(area["area"].geometry).wkt)
        area_name_lookup[str(area["area"].id)] = area["area"].name

    if message_areas:
        # simple_polygons (saved in message area already) use latitude/longitude order,
        # while WKT uses longitude/latitude order
        polygons = reorder_polygons_to_long_lat(message_areas["simple_polygons"])
        area_wkts.append(Polygons(polygons=polygons).as_wkt)

    combined_wkt = AreasDAO.create_area(area_wkts)

    # Adds area IDs and names only if they haven't been added to alert already
    existing_id_set = set(existing_ids)
    new_area_ids = [area_id for area_id in area_ids if area_id not in existing_id_set]
    new_area_names = [area_name_lookup[str(area_id)] for area_id in new_area_ids]

    message.areas = {
        "ids": new_area_ids + existing_ids,
        "names": new_area_names + existing_names,
        "aggregate_names": new_area_names + existing_names,
        "simple_polygons": wkt_geometry_to_alert_polygons(combined_wkt),
    }

    return _save_message(
        message,
        service_id,
        message_type,
    )


@areas_blueprint.route("/check-coordinates-valid", methods=["POST"])
def check_coordinates_valid():
    """Returns boolean result of whether or not the specified
    coordinates lie within UK polygon area"""
    data = request.get_json() or {}
    first = data.get("first_coordinate")
    second = data.get("second_coordinate")
    coordinate_type = data.get("coordinate_type")
    valid = AreasDAO.check_coordinates_valid(first, second, coordinate_type)
    return jsonify(
        {
            "data": valid,
        }
    )


@areas_blueprint.route("/coordinate-area", methods=["POST"])
def create_coordinate_area():
    """Returns WKT string of created coordinate area, created using radius and
    centroid, formed from specified coordinates"""
    data = request.get_json() or {}
    try:
        first_coordinate = float(data.get("first_coordinate"))
        second_coordinate = float(data.get("second_coordinate"))
        coordinate_type = data.get("coordinate_type")
        radius = float(data.get("radius"))
    except (TypeError, ValueError):
        return jsonify({"message": "Coordinates and radius must be valid values"}), 400

    if not AreasDAO.check_coordinates_valid(first_coordinate, second_coordinate, coordinate_type):
        return jsonify({"message": "Enter coordinates within the UK"}), 400

    try:
        longitude, latitude = convert_to_long_lat_coordinates(first_coordinate, second_coordinate, coordinate_type)
    except Exception:
        return jsonify({"message": "Invalid coordinate values or coordinate type"}), 400

    centroid = shapely.Point(longitude, latitude)
    if centroid.is_empty:
        return jsonify({"message": "Centroid has no geometry"}), 400

    circle = AreasDAO.create_circle_area(centroid.wkt, radius)
    return jsonify(
        {
            "data": circle,
        }
    )


@areas_blueprint.route("/coordinates/get-centroid", methods=["POST"])
def get_coordinates_centroid():
    """
    Returns a centroid WKT for the provided coordinates, in latitude longitude
    """
    data = request.get_json() or {}
    first_coordinate = data.get("first_coordinate")
    second_coordinate = data.get("second_coordinate")
    coordinate_type = data.get("coordinate_type")

    if not AreasDAO.check_coordinates_valid(first_coordinate, second_coordinate, coordinate_type):
        return jsonify({"message": "Enter coordinates within the UK"}), 400

    try:
        longitude, latitude = convert_to_long_lat_coordinates(first_coordinate, second_coordinate, coordinate_type)
    except Exception:
        return jsonify({"message": "Invalid coordinate values or coordinate type"}), 400

    centroid = shapely.Point(longitude, latitude)
    if centroid.is_empty:
        return jsonify({"message": "Centroid has no geometry"}), 400
    return jsonify({"data": centroid.wkt})


@areas_blueprint.route("/get-centroid", methods=["POST"])
def get_custom_area_centroid():
    """
    Returns the centroid WKT for a specified area
    """
    data = request.get_json() or {}
    area_id = data.get("area_id")
    if not area_id:
        return jsonify({"message": "area_id not specified"}), 400

    area = _get_area_by_id(area_id)
    if not area:
        return jsonify({"message": "Area not found"}), 400

    centroid = to_shape(area.geometry).centroid
    if centroid.is_empty:
        return jsonify({"message": "Centroid has no geometry"}), 400

    return jsonify({"data": centroid.wkt})


@areas_blueprint.route("/custom-area", methods=["POST"])
def create_custom_area():
    """Creates a custom area using the radius and centroid of the given area ID
    Returns WKT string of created area"""
    data = request.get_json() or {}
    radius = data.get("radius")
    area_id = data.get("area_id")
    if radius is None or not area_id:
        return jsonify({"message": "Enter area_id and radius to create custom area"}), 400

    area = _get_area_by_id(area_id)
    if not area:
        return jsonify({"message": "Area not found"}), 400

    centroid = to_shape(area.geometry).centroid
    centroid_wkt = centroid.wkt
    circle = AreasDAO.create_circle_area(centroid_wkt, radius)

    return jsonify({"circle": circle, "id": area.id})


@areas_blueprint.route("/<service_id>/<message_id>/<message_type>/add-custom-area", methods=["POST"])
def add_custom_area(service_id, message_id, message_type):
    """
    Adds a radius around the area identified by its GUID.
    """
    try:
        message = _get_message(
            service_id,
            message_id,
            message_type,
        )
    except ValueError:
        return jsonify({"message": "Unsupported message type"}), 400

    data = request.get_json() or {}
    area_id = data.get("area_id")
    radius = data.get("radius")

    if radius is None or not area_id:
        return jsonify({"message": "Enter area_id and radius to create custom area"}), 400

    area = _get_area_by_id(area_id)
    if not area:
        return jsonify({"message": "Area not found"}), 400

    centroid = to_shape(area.geometry).centroid
    circle = AreasDAO.create_circle_area(centroid.wkt, radius)

    message_areas = message.areas or {}
    existing_ids = message_areas.get("ids", [])
    existing_names = message_areas.get("names", [])

    alert_polygons = _build_message_polygons(
        message_areas,
        circle,
    )

    name_singular = area.geography_version.geography_type.name_singular

    name = f"{radius:g}km around the {name_singular} {area.geographic_id}"
    parent_area = AreasDAO.get_parent_area_name(centroid.wkt)
    if parent_area:
        name = f"{name}, in {parent_area}"

    message.areas = {
        "ids": [str(area.id)] + existing_ids,
        "names": [name] + existing_names,
        "aggregate_names": [name] + existing_names,
        "simple_polygons": alert_polygons,
    }

    return _save_message(
        message,
        service_id,
        message_type,
    )


@areas_blueprint.route("/<service_id>/<message_id>/<message_type>/add-coordinates-area", methods=["POST"])
def add_coordinates_area(service_id, message_id, message_type):
    """
    Adds coordinate area, created using the `first_coordinate, `second_coordinate`,
    `coordinate_type` and `radius` data from request
    """
    try:
        message = _get_message(
            service_id,
            message_id,
            message_type,
        )
    except ValueError:
        return jsonify({"message": "Unsupported message type"}), 400

    data = request.get_json() or {}

    radius = data.get("radius")
    coordinate_type = data.get("coordinate_type")
    first_coordinate = data.get("first_coordinate")
    second_coordinate = data.get("second_coordinate")

    if radius is None or first_coordinate is None or second_coordinate is None or not coordinate_type:
        return (
            jsonify({"message": ("Enter radius, coordinate_type, " "first_coordinate and second_coordinate")}),
            400,
        )

    try:
        radius = float(radius)
        first_coordinate = float(first_coordinate)
        second_coordinate = float(second_coordinate)

        longitude, latitude = convert_to_long_lat_coordinates(
            first_coordinate,
            second_coordinate,
            coordinate_type,
        )
    except (TypeError, ValueError):
        return jsonify({"message": "Invalid coordinate values or coordinate type"}), 400
    except Exception:
        return jsonify({"message": "Invalid coordinate values or coordinate type"}), 400

    centroid = shapely.Point(longitude, latitude)
    circle = AreasDAO.create_circle_area(
        centroid.wkt,
        radius,
    )

    if coordinate_type == "latitude_longitude":
        name = f"{radius:g}km around " f"{first_coordinate:g} latitude, " f"{second_coordinate:g} longitude"
    elif coordinate_type == "easting_northing":
        name = (
            f"{radius:g}km around the easting of " f"{first_coordinate:g} and the northing of " f"{second_coordinate:g}"
        )
    else:
        return jsonify({"message": "Invalid coordinate type"}), 400

    parent_area = AreasDAO.get_parent_area_name(
        centroid.wkt,
    )

    if parent_area:
        name = f"{name}, in {parent_area}"

    message_areas = message.areas or {}

    existing_ids = message_areas.get("ids", [])
    existing_names = message_areas.get("names", [])

    alert_polygons = _build_message_polygons(
        message_areas,
        circle,
    )

    new_id = f"coordinates_{str(uuid.uuid4())}"

    message.areas = {
        "ids": [new_id] + existing_ids,
        "names": [name] + existing_names,
        "aggregate_names": [name] + existing_names,
        "simple_polygons": alert_polygons,
    }

    return _save_message(
        message,
        service_id,
        message_type,
    )


@areas_blueprint.route("/<service_id>/<message_id>/<message_type>/remove-area", methods=["POST"])
def remove_area(service_id, message_id, message_type):
    """Removes the area with specified area ID, `area_id_to_remove`, by recreating the message without the area"""
    try:
        message = _get_message(
            service_id,
            message_id,
            message_type,
        )
    except ValueError:
        return jsonify({"message": "Unsupported message type"}), 400

    data = request.get_json() or {}
    area_id_to_remove = data.get("area_id")
    if not area_id_to_remove:
        return jsonify({"message": "area_id is required"}), 400

    message_areas = message.areas or {}
    existing_ids = message_areas.get("ids") or []
    existing_names = message_areas.get("names") or []

    if area_id_to_remove not in existing_ids:
        # This may be a legacy area, look up geographic_id and see if that exists in the list
        area_lookup = AreasDAO.get_area(area_id_to_remove)
        if area_lookup:
            geographic_id_to_remove = area_lookup["area"].geographic_id
            for existing_id in existing_ids:
                if geographic_id_to_remove in existing_id:
                    area_id_to_remove = existing_id
                    break

        # Still not found, return a 404
        if area_id_to_remove not in existing_ids:
            return jsonify({"message": "Area not found"}), 404

    # Excludes the area to be removed from the message area IDs and the corresponding name from area names
    remaining_ids = [area_id for area_id in existing_ids if area_id != area_id_to_remove]
    names = [name for id, name in zip(existing_ids, existing_names) if id != area_id_to_remove]

    coordinate_ids = []
    predefined_area_ids = []

    # Sorts the area IDs that remain, into their respective lists so we can recreate area for alert
    for area_id in remaining_ids:
        if area_id.startswith("coordinates"):
            coordinate_ids.append(area_id)
        else:
            predefined_area_ids.append(area_id)

    # Sources the predefined (stored in DB) areas using their IDs and converts to WKT strings
    predefined_areas = AreasDAO.get_areas_by_ids(set(predefined_area_ids))
    if len(set(predefined_area_ids)) != len(predefined_areas):
        return (
            jsonify(
                {
                    "message": "No area could be found for one or more area IDs",
                }
            ),
            400,
        )

    area_wkts = [to_shape(area["area"].geometry).wkt for area in predefined_areas]

    # Creating WKTs for coordinate areas that remain part of alert area
    for coordinate_id in coordinate_ids:
        _, first_coordinate, second_coordinate, radius, coordinate_type = coordinate_id.split("_", 4)
        first_coordinate = float(first_coordinate)
        second_coordinate = float(second_coordinate)
        radius = float(radius)

        try:
            longitude, latitude = convert_to_long_lat_coordinates(first_coordinate, second_coordinate, coordinate_type)
        except Exception:
            return jsonify({"message": "Invalid coordinate values or coordinate type"}), 400

        centroid = shapely.Point(longitude, latitude).wkt
        area_wkts.append(AreasDAO.create_circle_area(centroid, radius))

    if area_wkts:
        # Combine all of the area WKTs and convert into `simple_polygons` format, ready to be added to message
        combined_wkt = AreasDAO.create_area(area_wkts)
        area_polygons = wkt_geometry_to_alert_polygons(combined_wkt)
    else:
        area_polygons = []

    message.areas = {
        **message_areas,
        "ids": remaining_ids,
        "names": names,
        "aggregate_names": names,
        "simple_polygons": area_polygons,
    }

    return _save_message(
        message,
        service_id,
        message_type,
    )


def _get_message(service_id, message_id, message_type):
    if message_type == "broadcast":
        return dao_get_broadcast_message_by_id_and_service_id(
            message_id,
            service_id,
        )

    if message_type == "templates":
        return dao_get_template_by_id_and_service_id(
            message_id,
            service_id,
        )

    raise ValueError("Unsupported message type")


def _save_message(message, service_id, message_type):
    dao_save_object(message)

    if message_type == "broadcast":
        dao_create_broadcast_message_version(
            message,
            service_id,
            message.updated_by_id,
        )
        return jsonify(message.serialize()), 200

    current_data = dict(template_schema.dump(message).items())
    current_data["areas"] = message.areas

    update_dict = template_schema.load(current_data)
    if update_dict.archived:
        update_dict.folder = None

    dao_update_template(update_dict)

    return jsonify(template_schema.dump(update_dict)), 200


def _build_message_polygons(message_areas, new_area_wkt):
    if not message_areas:
        return wkt_geometry_to_alert_polygons(new_area_wkt)

    polygons = reorder_polygons_to_long_lat(message_areas["simple_polygons"])
    existing_area_wkt = Polygons(polygons=polygons).as_wkt
    combined_wkt = AreasDAO.create_area([new_area_wkt, existing_area_wkt])

    return wkt_geometry_to_alert_polygons(combined_wkt)
