import uuid

import pytest

from app.schemas import (
    template_schema,
)
from tests.app.db import (
    create_area,
    create_area_with_type_and_version,
    create_broadcast_message,
    create_country_area_data_for_coordinates_checks,
    create_geography_type,
    create_geography_version,
    create_template,
)


def test_get_area_by_id_returns_expected_area(admin_request, notify_db_session):
    test_area = create_area_with_type_and_version(notify_db_session)
    resp = admin_request.get("areas.get_area_by_id", area_id=test_area.id)
    assert resp["data"] == {
        **test_area.serialize(),
        # Serialize methods returns all values as strings so cast the existing uuid values to strings
        "id": str(test_area.id),
        "geography_version_id": str(test_area.geography_version_id),
        "geography_type_name": "test_route",
    }


def test_get_area_by_id_returns_error_response_if_nonexistent_area(admin_request, notify_db_session):
    nonexistent_area_id = uuid.uuid4()
    resp = admin_request.get("areas.get_area_by_id", area_id=nonexistent_area_id, _expected_status=404)
    assert resp["message"] == "Area not found"


def test_get_areas_by_ids_returns_expected_predefined_areas(admin_request, notify_db_session, sample_broadcast_service):
    bm = create_broadcast_message(service=sample_broadcast_service, content="test")
    test_area1 = create_area_with_type_and_version(notify_db_session)
    # Second test area can be part of same geography version as first
    test_area2 = create_area(notify_db_session, test_area1.geography_version_id, name="Test area 2")
    resp = admin_request.post(
        "areas.get_areas_by_ids",
        service_id=sample_broadcast_service.id,
        message_id=bm.id,
        message_type="broadcast",
        _data={
            "area_ids": [
                str(test_area1.id),
                str(test_area2.id),
            ]
        },
    )
    expected_areas = [
        {
            **test_area1.serialize(),
            "id": str(test_area1.id),
            "geography_version_id": str(test_area1.geography_version_id),
            "geography_type_name": "test_route",
        },
        {
            **test_area2.serialize(),
            "id": str(test_area2.id),
            "geography_version_id": str(test_area2.geography_version_id),
            "geography_type_name": "test_route",
        },
    ]

    areas_by_id = {area["id"]: area for area in resp["data"]}
    assert [areas_by_id[area["id"]] for area in expected_areas] == expected_areas


def test_get_areas_by_ids_returns_expected_postcode_areas(notify_db_session, admin_request, sample_broadcast_service):
    bm = create_broadcast_message(service=sample_broadcast_service, content="test")
    postcode = "AB10 1AL"
    postcode_area = create_area_with_type_and_version(notify_db_session, geographic_id=postcode, name=postcode)
    resp = admin_request.post(
        "areas.get_areas_by_ids",
        service_id=sample_broadcast_service.id,
        message_id=bm.id,
        message_type="broadcast",
        _data={"area_ids": [str(postcode_area.id)]},
    )

    assert {
        "id": resp["data"][0]["id"],
        "name": resp["data"][0]["name"],
        "geographic_id": resp["data"][0]["geographic_id"],
        "geography_type_name": resp["data"][0]["geography_type_name"],
    } == {
        "id": str(postcode_area.id),
        "name": postcode,
        "geographic_id": postcode,
        "geography_type_name": "test_route",
    }


def test_get_areas_by_ids_returns_error_on_bad_legacy_area(notify_db_session, admin_request, sample_broadcast_service):
    bm = create_broadcast_message(service=sample_broadcast_service, content="test")
    resp = admin_request.post(
        "areas.get_areas_by_ids",
        service_id=sample_broadcast_service.id,
        message_id=bm.id,
        message_type="broadcast",
        _data={"area_ids": ["badid"]},
        _expected_status=400,
    )
    assert resp["message"] == "Invalid legacy area ID: 'badid'"


@pytest.mark.parametrize(
    "first_coordinate, second_coordinate, radius, coordinate_type, expected_name",
    [
        (
            "54.0",
            "-2.0",
            "30.0",
            "latitude_longitude",
            "30km around 54 latitude, -2 longitude, in Royston Vasey",
        ),
        (
            "400000.0",
            "300000.0",
            "30.0",
            "easting_northing",
            "30km around the easting of 400000 and the northing of 300000, in Royston Vasey",
        ),
    ],
)
def test_get_areas_by_ids_returns_expected_coordinate_areas(
    admin_request,
    mocker,
    first_coordinate,
    second_coordinate,
    radius,
    coordinate_type,
    expected_name,
    sample_broadcast_service,
):
    bm = create_broadcast_message(service=sample_broadcast_service, content="test", reference="test")
    mocker.patch(
        "app.dao.areas_dao.AreasDAO.get_parent_area_name",
        return_value="Royston Vasey",
    )
    mocker.patch(
        "app.areas.rest.uuid.uuid4",
        return_value="922f8be9-1afe-4b3c-ade9-03805b4235f6",
    )
    resp = admin_request.post(
        "areas.add_coordinates_area",
        _data={
            "first_coordinate": first_coordinate,
            "second_coordinate": second_coordinate,
            "coordinate_type": coordinate_type,
            "radius": radius,
        },
        service_id=sample_broadcast_service.id,
        message_id=bm.id,
        message_type="broadcast",
    )

    resp = admin_request.post(
        "areas.get_areas_by_ids",
        service_id=sample_broadcast_service.id,
        message_id=bm.id,
        message_type="broadcast",
        _data={"area_ids": ["coordinates_922f8be9-1afe-4b3c-ade9-03805b4235f6"]},
    )

    assert resp["data"] == [
        {
            "id": "coordinates_922f8be9-1afe-4b3c-ade9-03805b4235f6",
            "name": expected_name,
            "geographic_id": None,
            "geography_type_name": "coordinates",
        }
    ]


@pytest.mark.parametrize(
    "coordinate_area_id, expected_error",
    [
        (
            # ID doesnt contain a valid uuid
            "coordinates_bad-uuid",
            "Coordinate area not found: 'coordinates_bad-uuid'",
        ),
    ],
)
def test_get_areas_by_ids_returns_expected_error_for_invalid_coordinate_ids(
    admin_request, sample_broadcast_service, coordinate_area_id, expected_error
):
    bm = create_broadcast_message(service=sample_broadcast_service, content="test", reference="test")
    resp = admin_request.post(
        "areas.get_areas_by_ids",
        service_id=sample_broadcast_service.id,
        message_id=bm.id,
        message_type="broadcast",
        _data={"area_ids": [coordinate_area_id]},
        _expected_status=400,
    )
    assert resp["message"] == expected_error


def test_get_areas_by_ids_returns_error_if_nonexistent_area(admin_request, notify_db_session, sample_broadcast_service):
    bm = create_broadcast_message(service=sample_broadcast_service, content="test")
    nonexistent_area_id = uuid.uuid4()
    resp = admin_request.post(
        "areas.get_areas_by_ids",
        service_id=sample_broadcast_service.id,
        message_id=bm.id,
        message_type="broadcast",
        _data={"area_ids": [str(nonexistent_area_id)]},
        _expected_status=400,
    )
    assert resp["message"] == "No area could be found for one or more area IDs"


def test_get_areas_by_version_id_returns_expected_areas(admin_request, notify_db_session):
    test_area1 = create_area_with_type_and_version(notify_db_session)
    # Second test area can be part of same geography version as first
    test_area2 = create_area(
        notify_db_session,
        test_area1.geography_version_id,
        geographic_id="test456",
        name="Test area 2",
    )

    resp = admin_request.get("areas.get_areas_by_version_id", version_id=test_area1.geography_version_id)

    assert resp["data"] == [
        {
            **test_area1.serialize(),
            "id": str(test_area1.id),
            "geography_version_id": str(test_area1.geography_version_id),
            "has_children": False,
        },
        {
            **test_area2.serialize(),
            # Serialize methods returns all values as strings so cast the existing uuid values to strings
            "id": str(test_area2.id),
            "geography_version_id": str(test_area2.geography_version_id),
            "has_children": False,
        },
    ]


def test_get_areas_by_version_id_includes_whether_areas_have_children(admin_request, notify_db_session):
    test_area = create_area_with_type_and_version(notify_db_session)
    child_area = create_area(
        notify_db_session,
        test_area.geography_version_id,
        geographic_id="test456",
        name="Child area",
        parent_geography_id=test_area.id,
    )

    resp = admin_request.get("areas.get_areas_by_version_id", version_id=test_area.geography_version_id)
    areas_by_id = {area["id"]: area for area in resp["data"]}
    child_areas_resp = admin_request.get(
        "areas.get_areas_by_version_id",
        version_id=test_area.geography_version_id,
        parent_id=test_area.id,
    )

    assert areas_by_id[str(test_area.id)]["has_children"] is True
    assert child_areas_resp["data"][0]["id"] == str(child_area.id)
    assert child_areas_resp["data"][0]["has_children"] is False


def test_get_areas_with_children_returns_all_non_leaf_areas(admin_request, notify_db_session):
    parent_area = create_area_with_type_and_version(notify_db_session, name="County")
    child_area = create_area(
        notify_db_session,
        parent_area.geography_version_id,
        name="District",
        parent_geography_id=parent_area.id,
    )
    leaf_area = create_area(
        notify_db_session,
        parent_area.geography_version_id,
        name="Ward",
        parent_geography_id=child_area.id,
    )

    resp = admin_request.get(
        "areas.get_areas_with_children_by_version_id",
        version_id=parent_area.geography_version_id,
    )

    assert [area["name"] for area in resp["data"]] == ["County", "District"]
    assert all(area["has_children"] for area in resp["data"])
    assert all(area["id"] != str(leaf_area.id) for area in resp["data"])


def test_get_areas_by_version_id_returns_no_areas_if_version_has_no_areas(admin_request, notify_db_session):
    test_type = create_geography_type(notify_db_session)
    test_version = create_geography_version(notify_db_session, geography_type_id=test_type.id)
    resp = admin_request.get("areas.get_areas_by_version_id", version_id=str(test_version.id))
    assert resp["data"] == []


def test_get_local_authorities_areas_by_names_returns_expected_area_ids(admin_request, notify_db_session):
    local_authorities_type = create_geography_type(
        notify_db_session,
        route="local_authorities",
    )
    version = create_geography_version(
        notify_db_session,
        geography_type_id=local_authorities_type.id,
    )
    test_area1 = create_area(
        notify_db_session,
        geography_version_id=version.id,
        is_selectable=True,
    )
    create_area(
        notify_db_session,
        geography_version_id=version.id,
        name=test_area1.name,
        parent_geography_id=str(test_area1.id),
        is_selectable=True,
    )
    resp = admin_request.post(
        "areas.get_local_authorities_areas_by_names",
        _data={"area_names": [str(test_area1.name)]},
    )

    assert resp == {"data": [str(test_area1.id)]}


@pytest.mark.parametrize(
    "area_names, expected_error",
    [
        (["Test Area", "Test Area"], "duplicate_Test Area"),
        (
            [f"Test Area {number}" for number in range(26)],
            "exceeds_limit",
        ),
        ([], "missing_data"),
        (["Fake area"], "Local authority 'Fake area' not found"),
    ],
)
def test_get_local_authorities_areas_by_names_returns_error_response_for_invalid_area_names(
    admin_request, notify_db_session, area_names, expected_error
):
    local_authorities_type = create_geography_type(
        notify_db_session,
        route="local_authorities",
    )
    version = create_geography_version(
        notify_db_session,
        geography_type_id=local_authorities_type.id,
    )
    create_area(
        notify_db_session,
        geography_version_id=version.id,
    )
    resp = admin_request.post(
        "areas.get_local_authorities_areas_by_names",
        _data={"area_names": area_names},
        _expected_status=400,
    )
    assert resp["message"] == expected_error


def test_get_flood_warning_areas_by_geographic_ids_returns_expected_areas(admin_request, notify_db_session):
    flood_warnings_type = create_geography_type(
        notify_db_session,
        route="flood_warning_areas",
    )
    version = create_geography_version(
        notify_db_session,
        geography_type_id=flood_warnings_type.id,
    )
    test_area1 = create_area(
        notify_db_session,
        geography_version_id=version.id,
    )
    resp = admin_request.post(
        "areas.get_areas_by_geographic_ids_and_type",
        _data={"geographic_ids": [str(test_area1.geographic_id)], "library_type": "flood_warning_areas"},
    )

    assert resp["data"] == [str(test_area1.id)]


@pytest.mark.parametrize(
    "ta_codes, expected_error",
    [
        (["test123", "test123"], "duplicate_test123"),
        (
            [f"test{number}" for number in range(26)],
            "exceeds_limit",
        ),
        ([], "missing_data"),
        (["test12345"], "'test12345' not found"),
    ],
)
def test_get_flood_warning_areas_by_geographic_ids_returns_error_response_for_invalid_ids(
    admin_request, notify_db_session, ta_codes, expected_error
):
    flood_warnings_type = create_geography_type(
        notify_db_session,
        route="flood_warning_areas",
    )
    version = create_geography_version(
        notify_db_session,
        geography_type_id=flood_warnings_type.id,
    )
    create_area(
        notify_db_session,
        geography_version_id=version.id,
    )
    resp = admin_request.post(
        "areas.get_areas_by_geographic_ids_and_type",
        _data={"geographic_ids": ta_codes, "library_type": "flood_warning_areas"},
        _expected_status=400,
    )

    assert resp["message"] == expected_error


def test_get_geography_types_returns_expected_geography_types(admin_request, notify_db_session):
    test_type = create_geography_type(notify_db_session)
    test_version = create_geography_version(notify_db_session, geography_type_id=test_type.id)
    local_authorities_type = create_geography_type(
        notify_db_session,
        route="local_authorities",
        name="Local Authorities",
        display_order=2,
    )
    local_authorities_version = create_geography_version(
        notify_db_session,
        geography_type_id=local_authorities_type.id,
    )
    resp = admin_request.get("areas.get_geography_types")
    # 3 types: test_type, local_authorities, and coordinates
    assert len(resp["data"]) == 3
    assert {
        "id": str(test_type.id),
        "name": test_type.name,
        "name_singular": test_type.name_singular,
        "route": test_type.route,
        "version_id": str(test_version.id),
        "display_order": test_type.display_order,
        "labels": [],
    } in resp["data"]
    assert {
        "id": str(local_authorities_type.id),
        "name": local_authorities_type.name,
        "name_singular": local_authorities_type.name_singular,
        "route": "local_authorities",
        "version_id": str(local_authorities_version.id),
        "display_order": local_authorities_type.display_order,
        "labels": [],
    } in resp["data"]


def test_get_geography_type_examples_returns_expected_distinct_content(admin_request, notify_db_session):
    test_area = create_area_with_type_and_version(notify_db_session)
    create_area(notify_db_session, geography_version_id=test_area.geography_version_id)
    create_area(notify_db_session, geography_version_id=test_area.geography_version_id)
    create_area(notify_db_session, geography_version_id=test_area.geography_version_id)
    resp = admin_request.get("areas.get_geography_type_examples", type_route="test_route")
    assert resp["data"] == "Test Area"


def test_get_geography_type_examples_returns_expected_example_content(admin_request, notify_db_session):
    test_area = create_area_with_type_and_version(notify_db_session)
    create_area(notify_db_session, geography_version_id=test_area.geography_version_id, name="Test Area 1")
    create_area(notify_db_session, geography_version_id=test_area.geography_version_id, name="Test Area 2")
    create_area(notify_db_session, geography_version_id=test_area.geography_version_id, name="Test Area 3")
    resp = admin_request.get("areas.get_geography_type_examples", type_route="test_route")
    assert resp["data"] == "Test Area, Test Area 1, Test Area 2 and Test Area 3"


def test_get_geography_type_examples_returns_expected_example_content_with_count(admin_request, notify_db_session):
    test_area = create_area_with_type_and_version(notify_db_session)
    create_area(notify_db_session, geography_version_id=test_area.geography_version_id, name="Test Area 1")
    create_area(notify_db_session, geography_version_id=test_area.geography_version_id, name="Test Area 2")
    create_area(notify_db_session, geography_version_id=test_area.geography_version_id, name="Test Area 3")
    create_area(notify_db_session, geography_version_id=test_area.geography_version_id, name="Test Area 4")
    resp = admin_request.get("areas.get_geography_type_examples", type_route="test_route")
    assert resp["data"] == "Test Area, Test Area 1, Test Area 2 and 2 more..."


def test_get_geography_type_examples_returns_empty_response_if_no_geography_types(admin_request, notify_db_session):
    resp = admin_request.get("areas.get_geography_type_examples", type_route="test_route")
    assert resp["data"] is None


# ---------------------------


@pytest.mark.parametrize("message_type", ["broadcast", "templates"])
def test_add_areas_returns_expected_updated_message(
    admin_request,
    notify_db_session,
    sample_broadcast_service,
    message_type,
):
    test_area = create_area_with_type_and_version(notify_db_session)

    if message_type == "broadcast":
        message = create_broadcast_message(service=sample_broadcast_service, content="test", reference="test")
    else:
        message = create_template(sample_broadcast_service)

    resp = admin_request.post(
        "areas.add_areas",
        _data={"area_ids": [str(test_area.id)]},
        service_id=sample_broadcast_service.id,
        message_id=message.id,
        message_type=message_type,
    )

    assert str(test_area.id) in message.areas.get("ids")

    if message_type == "broadcast":
        assert resp == message.serialize()
    else:
        assert resp == template_schema.dump(message)


def test_add_areas_returns_error_when_area_ids_are_empty(
    admin_request,
    notify_db_session,
    sample_broadcast_service,
):
    message = create_broadcast_message(service=sample_broadcast_service, content="test", reference="test")
    resp = admin_request.post(
        "areas.add_areas",
        _data={"area_ids": []},
        service_id=sample_broadcast_service.id,
        message_id=message.id,
        message_type="broadcast",
        _expected_status=400,
    )

    assert resp["message"] == "area_ids is required"


@pytest.mark.parametrize(
    "first_coordinate, second_coordinate, coordinate_type, expected_result",
    [
        # Valid coordinates
        (530111, 170000, "easting_northing", True),
        (54.0, -2.0, "latitude_longitude", True),
        # Invalid coordinates types
        ("invalid", 300000, "easting_northing", False),
        (54.0, "invalid", "latitude_longitude", False),
        # Missing coordinates
        (None, 300000, "easting_northing", False),
        # Unsupported coordinate type
        (400000, 300000, "unsupported", False),
    ],
)
def test_check_coordinates_valid_returns_whether_coordinates_valid_or_not(
    admin_request,
    notify_db_session,
    first_coordinate,
    second_coordinate,
    coordinate_type,
    expected_result,
):
    create_country_area_data_for_coordinates_checks(notify_db_session)
    resp = admin_request.post(
        "areas.check_coordinates_valid",
        _data={
            "first_coordinate": first_coordinate,
            "second_coordinate": second_coordinate,
            "coordinate_type": coordinate_type,
        },
    )

    assert resp["data"] is expected_result


@pytest.mark.parametrize(
    "first_coordinate, second_coordinate, radius, coordinate_type",
    [
        (530111, 170000, 5.0, "easting_northing"),
        (54.0, -2.0, 5.0, "latitude_longitude"),
    ],
)
def test_create_coordinate_area_returns_expected_area_wkt(
    admin_request, notify_db_session, first_coordinate, second_coordinate, radius, coordinate_type
):
    create_country_area_data_for_coordinates_checks(notify_db_session)
    resp = admin_request.post(
        "areas.create_coordinate_area",
        _data={
            "first_coordinate": first_coordinate,
            "second_coordinate": second_coordinate,
            "coordinate_type": coordinate_type,
            "radius": radius,
        },
    )
    assert resp["data"].startswith("POLYGON")


@pytest.mark.parametrize(
    "first_coordinate, second_coordinate, radius, coordinate_type, expected_error",
    [
        (100, 100, 5.0, "easting_northing", "Enter coordinates within the UK"),
        (100, 100, 5.0, "latitude_longitude", "Enter coordinates within the UK"),
        (None, -2.0, 5.0, "latitude_longitude", "Coordinates and radius must be valid values"),
        (54.0, -2.0, None, "latitude_longitude", "Coordinates and radius must be valid values"),
    ],
)
def test_create_coordinate_area_returns_error_response_for_invalid_data(
    admin_request, notify_db_session, first_coordinate, second_coordinate, radius, coordinate_type, expected_error
):
    create_country_area_data_for_coordinates_checks(notify_db_session)
    resp = admin_request.post(
        "areas.create_coordinate_area",
        _data={
            "first_coordinate": first_coordinate,
            "second_coordinate": second_coordinate,
            "coordinate_type": coordinate_type,
            "radius": radius,
        },
        _expected_status=400,
    )

    assert resp["message"] == expected_error


@pytest.mark.parametrize(
    "first_coordinate, second_coordinate, coordinate_type",
    [
        (530111, 170000, "easting_northing"),
        (54.0, -2.0, "latitude_longitude"),
    ],
)
def test_get_coordinates_centroid_returns_expected_centroid_wkt(
    admin_request,
    notify_db_session,
    first_coordinate,
    second_coordinate,
    coordinate_type,
):
    create_country_area_data_for_coordinates_checks(notify_db_session)
    resp = admin_request.post(
        "areas.get_coordinates_centroid",
        _data={
            "first_coordinate": first_coordinate,
            "second_coordinate": second_coordinate,
            "coordinate_type": coordinate_type,
        },
    )

    assert resp["data"].startswith("POINT")


@pytest.mark.parametrize(
    "first_coordinate, second_coordinate, coordinate_type",
    [
        (54.0, "invalid", "latitude_longitude"),
        (None, 300000, "easting_northing"),
    ],
)
def test_get_coordinates_centroid_returns_expected_error_for_invalid_data(
    admin_request,
    notify_db_session,
    first_coordinate,
    second_coordinate,
    coordinate_type,
):
    resp = admin_request.post(
        "areas.get_coordinates_centroid",
        _data={
            "first_coordinate": first_coordinate,
            "second_coordinate": second_coordinate,
            "coordinate_type": coordinate_type,
        },
        _expected_status=400,
    )

    assert resp["message"] == "Enter coordinates within the UK"


def test_get_postcode_centroid_returns_expected_centroid_wkt(admin_request, notify_db_session):
    postcode = "AB10 1AL"
    postcode_type = create_geography_type(
        notify_db_session,
        name="Postcodes",
        route="postcodes",
        name_singular="postcode",
    )
    postcode_version = create_geography_version(
        notify_db_session,
        geography_type_id=postcode_type.id,
    )
    area = create_area(
        notify_db_session,
        geography_version_id=postcode_version.id,
        geographic_id=postcode,
    )

    resp = admin_request.post(
        "areas.get_custom_area_centroid",
        _data={"area_id": str(area.id)},
    )
    assert resp["data"] == "POINT (-0.125 51.50499999999999)"


@pytest.mark.parametrize(
    "area_id, expected_error",
    [
        (None, "area_id not specified"),
        ("", "area_id not specified"),
        ("not-a-guid", "Area not found"),
    ],
)
def test_get_postcode_centroid_returns_expected_error_for_invalid_data(
    admin_request, notify_db_session, area_id, expected_error
):
    resp = admin_request.post(
        "areas.get_custom_area_centroid",
        _data={"area_id": area_id},
        _expected_status=400,
    )
    assert resp["message"] == expected_error


def test_create_postcode_area_returns_expected_area_wkt(admin_request, notify_db_session):
    postcode = "AB10 1AL"
    postcode_type = create_geography_type(
        notify_db_session,
        name="Postcodes",
        route="postcodes",
        name_singular="postcode",
    )
    postcode_version = create_geography_version(
        notify_db_session,
        geography_type_id=postcode_type.id,
    )
    area = create_area(
        notify_db_session,
        geography_version_id=postcode_version.id,
        geographic_id=postcode,
    )

    resp = admin_request.post(
        "areas.create_custom_area",
        _data={"area_id": str(area.id), "radius": 5},
    )
    assert resp["circle"].startswith("POLYGON")
    assert resp["id"] == str(area.id)


@pytest.mark.parametrize(
    "area_id, radius, expected_error",
    [
        (None, 1, "Enter area_id and radius to create custom area"),
        ("", 1, "Enter area_id and radius to create custom area"),
        ("not-a-guid", 1, "Area not found"),
        ("not-a-guid", None, "Enter area_id and radius to create custom area"),
    ],
)
def test_create_postcode_area_returns_error_response_for_invalid_data(
    admin_request, notify_db_session, area_id, radius, expected_error
):
    # Assert that when invalid data posted i.e. missing or will raise TypeError - error response returned
    resp = admin_request.post(
        "areas.create_custom_area",
        _data={"area_id": area_id, "radius": radius},
        _expected_status=400,
    )
    assert resp["message"] == expected_error


@pytest.mark.parametrize("message_type", ["broadcast", "templates"])
def test_add_postcodes_area_returns_expected_updated_message(
    admin_request,
    notify_db_session,
    sample_broadcast_service,
    message_type,
):
    postcode = "AB10 1AL"
    radius = 5

    postcode_type = create_geography_type(
        notify_db_session,
        name="Postcodes",
        route="postcodes",
        name_singular="postcode",
    )
    postcode_version = create_geography_version(
        notify_db_session,
        geography_type_id=postcode_type.id,
    )
    area = create_area(
        notify_db_session,
        geography_version_id=postcode_version.id,
        geographic_id=postcode,
    )

    if message_type == "broadcast":
        message = create_broadcast_message(
            service=sample_broadcast_service,
            content="test",
            reference="test",
        )
    else:
        message = create_template(sample_broadcast_service)

    resp = admin_request.post(
        "areas.add_custom_area",
        _data={"area_id": str(area.id), "radius": radius},
        service_id=sample_broadcast_service.id,
        message_id=message.id,
        message_type=message_type,
    )

    assert message.areas["ids"] == [str(area.id)]

    if message_type == "broadcast":
        assert resp == message.serialize()
    else:
        assert resp == template_schema.dump(message)


@pytest.mark.parametrize(
    "area_id, radius, expected_error",
    [
        (
            "",
            5,
            "Enter area_id and radius to create custom area",
        ),
        (
            "not-a-guid",
            None,
            "Enter area_id and radius to create custom area",
        ),
        (
            "not-a-guid",
            1,
            "Area not found",
        ),
    ],
)
def test_add_postcodes_area_returns_expected_error_response_for_invalid_data(
    admin_request,
    notify_db_session,
    sample_broadcast_service,
    area_id,
    radius,
    expected_error,
):
    message = create_broadcast_message(
        service=sample_broadcast_service,
        content="test",
        reference="test",
    )

    resp = admin_request.post(
        "areas.add_custom_area",
        _data={"area_id": area_id, "radius": radius},
        service_id=sample_broadcast_service.id,
        message_id=message.id,
        message_type="broadcast",
        _expected_status=400,
    )

    assert resp["message"] == expected_error


@pytest.mark.parametrize("message_type", ["broadcast", "templates"])
def test_add_coordinates_area_returns_expected_updated_message(
    admin_request,
    notify_db_session,
    sample_broadcast_service,
    message_type,
):
    create_country_area_data_for_coordinates_checks(notify_db_session)
    if message_type == "broadcast":
        message = create_broadcast_message(
            service=sample_broadcast_service,
            content="test",
            reference="test",
        )
    else:
        message = create_template(sample_broadcast_service)

    first_coordinate = 54.0
    second_coordinate = -2.0
    radius = 5.0
    coordinate_type = "latitude_longitude"

    resp = admin_request.post(
        "areas.add_coordinates_area",
        _data={
            "first_coordinate": first_coordinate,
            "second_coordinate": second_coordinate,
            "coordinate_type": coordinate_type,
            "radius": radius,
        },
        service_id=sample_broadcast_service.id,
        message_id=message.id,
        message_type=message_type,
    )

    assert len(message.areas["ids"]) == 1
    assert message.areas["ids"][0].startswith("coordinates_")

    if message_type == "broadcast":
        assert resp == message.serialize()
    else:
        assert resp == template_schema.dump(message)


def test_add_coordinates_area_name_includes_overlapping_local_authority(
    admin_request,
    notify_db_session,
    sample_broadcast_service,
):
    create_country_area_data_for_coordinates_checks(notify_db_session)
    geography_type = create_geography_type(
        notify_db_session,
        name="Test Local Authorities",
        route="local_authorities",
    )
    version = create_geography_version(notify_db_session, geography_type_id=geography_type.id)
    county = create_area(
        notify_db_session,
        geography_version_id=version.id,
        name="Greater London",
    )
    westminster = create_area(
        notify_db_session,
        geography_version_id=version.id,
        name="Westminster",
        parent_geography_id=county.id,
    )
    create_area(
        notify_db_session,
        geography_version_id=version.id,
        name="Westminster Ward",
        parent_geography_id=westminster.id,
    )
    message = create_broadcast_message(
        service=sample_broadcast_service,
        content="test",
        reference="test",
    )

    admin_request.post(
        "areas.add_coordinates_area",
        _data={
            "first_coordinate": 51.5074,
            "second_coordinate": -0.1278,
            "coordinate_type": "latitude_longitude",
            "radius": 5,
        },
        service_id=sample_broadcast_service.id,
        message_id=message.id,
        message_type="broadcast",
    )

    assert message.areas["names"][0] == ("5km around 51.5074 latitude, -0.1278 longitude, in Westminster")


@pytest.mark.parametrize(
    "first_coordinate, second_coordinate, coordinate_type",
    [(None, -2.0, "latitude_longitude"), (54.0, None, "latitude_longitude")],
)
def test_add_coordinates_area_returns_expected_error_response_for_invalid_data(
    admin_request,
    sample_broadcast_service,
    first_coordinate,
    second_coordinate,
    coordinate_type,
):
    message = create_broadcast_message(
        service=sample_broadcast_service,
        content="test",
        reference="test",
    )

    resp = admin_request.post(
        "areas.add_coordinates_area",
        _data={
            "first_coordinate": first_coordinate,
            "second_coordinate": second_coordinate,
            "coordinate_type": coordinate_type,
            "radius": 5,
        },
        service_id=sample_broadcast_service.id,
        message_id=message.id,
        message_type="broadcast",
        _expected_status=400,
    )
    assert resp["message"] == "Enter radius, coordinate_type, first_coordinate and second_coordinate"


@pytest.mark.parametrize("message_type", ["broadcast", "templates"])
def test_remove_area_returns_expected_updated_message(
    admin_request,
    notify_db_session,
    sample_broadcast_service,
    message_type,
):
    test_area = create_area_with_type_and_version(notify_db_session)

    if message_type == "broadcast":
        message = create_broadcast_message(
            service=sample_broadcast_service,
            content="test",
            reference="test",
        )
    else:
        message = create_template(sample_broadcast_service)

    message.areas = {
        "ids": [str(test_area.id)],
        "names": [test_area.name],
        "aggregate_names": [test_area.name],
        "simple_polygons": [],
    }
    notify_db_session.commit()

    resp = admin_request.post(
        "areas.remove_area",
        _data={"area_id": str(test_area.id)},
        service_id=sample_broadcast_service.id,
        message_id=message.id,
        message_type=message_type,
    )

    assert message.areas == {"aggregate_names": [], "ids": [], "names": [], "simple_polygons": []}

    if message_type == "broadcast":
        assert resp == message.serialize()
    else:
        assert resp == template_schema.dump(message)


def test_remove_area_returns_expetced_error_response_for_invalid_data(
    admin_request,
    notify_db_session,
    sample_broadcast_service,
):
    message = create_broadcast_message(
        service=sample_broadcast_service,
        content="test",
        reference="test",
    )

    resp = admin_request.post(
        "areas.remove_area",
        _data={"area_id": None},
        service_id=sample_broadcast_service.id,
        message_id=message.id,
        message_type="broadcast",
        _expected_status=400,
    )

    assert resp["message"] == "area_id is required"


def test_add_areas_from_template_returns_updated_broadcast(
    admin_request,
    sample_broadcast_service,
):
    broadcast = create_broadcast_message(
        service=sample_broadcast_service,
        content="broadcast",
        reference="ref",
    )

    template = create_template(sample_broadcast_service)
    template.areas = {
        "ids": ["area-1", "area-2"],
        "areas": [
            {"id": "area-1", "name": "Area 1"},
            {"id": "area-2", "name": "Area 2"},
        ],
    }

    response = admin_request.post(
        "areas.add_areas_from_template",
        service_id=sample_broadcast_service.id,
        message_id=broadcast.id,
        template_id=template.id,
    )

    assert response["areas"] == template.areas


def test_add_areas_from_template_updates_message(
    admin_request,
    sample_broadcast_service,
):
    broadcast = create_broadcast_message(
        service=sample_broadcast_service,
        content="broadcast",
        reference="ref",
    )

    template = create_template(sample_broadcast_service)
    template.areas = {
        "ids": ["area-1"],
        "areas": [{"id": "area-1", "name": "Area 1"}],
    }

    admin_request.post(
        "areas.add_areas_from_template",
        service_id=sample_broadcast_service.id,
        message_id=broadcast.id,
        template_id=template.id,
    )

    assert broadcast.areas == template.areas


def test_add_areas_from_template_returns_400_when_broadcast_not_found(
    admin_request,
    mocker,
    sample_broadcast_service,
):
    mocker.patch(
        "app.areas.rest._get_message",
        side_effect=ValueError,
    )

    response = admin_request.post(
        "areas.add_areas_from_template",
        service_id=sample_broadcast_service.id,
        message_id="bad-id",
        template_id="template-id",
        _expected_status=400,
    )

    assert response == {"message": "Message or template not found"}


def test_add_areas_from_template_returns_400_when_template_not_found(
    admin_request,
    mocker,
    sample_broadcast_service,
):
    broadcast = create_broadcast_message(
        service=sample_broadcast_service,
        content="broadcast",
        reference="ref",
    )

    get_message = mocker.patch("app.areas.rest._get_message")

    get_message.side_effect = [
        broadcast,
        ValueError(),
    ]

    response = admin_request.post(
        "areas.add_areas_from_template",
        service_id=sample_broadcast_service.id,
        message_id=broadcast.id,
        template_id="bad-id",
        _expected_status=400,
    )

    assert response == {"message": "Message or template not found"}
