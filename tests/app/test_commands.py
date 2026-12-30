import os
from datetime import datetime
from io import BytesIO
from unittest.mock import Mock, patch

from geoalchemy2.shape import to_shape

from app.commands import (
    add_areas,
    audit_broadcast_areas,
    local_dev_broadcast_permissions,
)
from app.dao.services_dao import dao_add_user_to_service
from app.models import (
    BROADCAST_TYPE,
    BroadcastMessage,
    BroadcastStatusType,
    GeographyPolygons,
    GeographyType,
    GeographyVersion,
)
from tests.app.db import (
    create_area,
    create_broadcast_message,
    create_template,
    create_user,
)


def test_local_dev_broadcast_permissions(
    sample_service,
    sample_broadcast_service,
    notify_api,
):
    user = create_user()
    dao_add_user_to_service(sample_service, user)
    dao_add_user_to_service(sample_broadcast_service, user)

    assert len(user.get_permissions(sample_service.id)) == 0
    assert len(user.get_permissions(sample_broadcast_service.id)) == 0

    notify_api.test_cli_runner().invoke(local_dev_broadcast_permissions, ["-u", user.id])

    assert len(user.get_permissions(sample_service.id)) == 6
    assert len(user.get_permissions(sample_broadcast_service.id)) > 0


def test_audit_broadcast_areas_reports_live_broadcasts_with_invalid_areas(sample_broadcast_service, notify_api):
    template = create_template(sample_broadcast_service, BROADCAST_TYPE)
    valid_areas = {
        "names": ["Manchester"],
        "simple_polygons": [[[53.48, -2.24], [53.49, -2.24], [53.49, -2.23], [53.48, -2.24]]],
    }
    starts_at = datetime(2021, 6, 15, 12, 0, 0)
    create_broadcast_message(template, areas=valid_areas, starts_at=starts_at, status=BroadcastStatusType.COMPLETED)
    missing_names = create_broadcast_message(
        template,
        areas={"simple_polygons": valid_areas["simple_polygons"]},
        starts_at=starts_at,
        status=BroadcastStatusType.CANCELLED,
    )
    no_polygons = create_broadcast_message(
        template,
        areas={"names": ["Manchester"], "simple_polygons": []},
        starts_at=starts_at,
        status=BroadcastStatusType.BROADCASTING,
    )
    stubbed = create_broadcast_message(
        template, starts_at=starts_at, stubbed=True, status=BroadcastStatusType.COMPLETED
    )
    # gov.uk/alerts only gets alerts that started on or after 25 May 2021
    before_cutoff = create_broadcast_message(
        template, starts_at=datetime(2021, 5, 24, 12, 0, 0), status=BroadcastStatusType.COMPLETED
    )
    # drafts are never published, so aren't checked
    draft = create_broadcast_message(template, status=BroadcastStatusType.DRAFT)

    result = notify_api.test_cli_runner().invoke(audit_broadcast_areas)

    assert result.exit_code == 0
    assert f"{missing_names.id} status=cancelled stubbed=False exclude=False" in result.output
    assert "    (root): 'names' is a required property" in result.output
    assert f"{no_polygons.id} status=broadcasting stubbed=False exclude=False" in result.output
    assert "    simple_polygons: [] should be non-empty" in result.output
    assert f"{stubbed.id} status=completed stubbed=True exclude=False" in result.output
    assert f"{before_cutoff.id} status=completed stubbed=False exclude=False" in result.output
    assert str(draft.id) not in result.output

    lines_for = {line.split()[0]: line for line in result.output.splitlines() if not line.startswith(" ")}
    assert lines_for[str(missing_names.id)].endswith("published=True")
    assert lines_for[str(no_polygons.id)].endswith("published=True")
    assert lines_for[str(stubbed.id)].endswith("published=False")
    assert lines_for[str(before_cutoff.id)].endswith("published=False")
    assert result.output.endswith("Checked 5 live alerts: 4 failed, 2 of them published to gov.uk/alerts\n")
    assert BroadcastMessage.query.get(missing_names.id).areas == {"simple_polygons": valid_areas["simple_polygons"]}


def test_add_areas(notify_api, notify_db_session):
    csv_data = (
        "geographic_id,name,geometry,parent_geography_id\n"
        'countries,Countries,"POLYGON ((0 0, 10 0, 10 10, 0 0))",\n'
        'test-area,Test area,"POLYGON ((0 0, 1 0, 1 1, 0 0))",\n'
    )
    local_authority_data = (
        "geographic_id,name,geometry,parent_geography_id\n"
        'county,County One,"POLYGON ((0 0, 10 0, 10 10, 0 0))",\n'
        'unitary,Unitary One,"POLYGON ((0 0, 10 0, 10 10, 0 0))",\n'
    )
    district_data = (
        "geographic_id,name,geometry,parent_geography_id\n"
        'district,District One,"POLYGON ((0 0, 10 0, 10 10, 0 0))",county\n'
    )
    ward_data = (
        "geographic_id,name,geometry,parent_geography_id\n"
        'county-ward,Ward One,"POLYGON ((0 0, 10 0, 10 10, 0 0))",county\n'
        'district-ward,Ward Two,"POLYGON ((0 0, 10 0, 10 10, 0 0))",district\n'
    )
    source_data = {
        "1.0.0/counties_and_unitary_authorities.csv": local_authority_data,
        "1.0.0/local_authority_districts.csv": district_data,
        "1.0.0/wards.csv": ward_data,
    }

    legacy_versions = []
    legacy_areas = []
    for route in ("counties_and_unitary_authorities", "local_authority_districts"):
        geography_type = GeographyType(name=f"Legacy {route}", route=route, name_singular=route)
        notify_db_session.add(geography_type)
        notify_db_session.flush()
        geography_version = GeographyVersion(
            geography_type_id=geography_type.id,
            version="1.0.0",
            source_url=f"{route}.csv",
            state="active",
        )
        notify_db_session.add(geography_version)
        notify_db_session.flush()
        legacy_versions.append(geography_version)
        legacy_areas.append(
            create_area(
                notify_db_session,
                geography_version_id=geography_version.id,
                geographic_id=f"historic-{route}",
                is_selectable=True,
            )
        )

    s3 = Mock()
    s3.get_object.side_effect = lambda **kwargs: {
        "Body": BytesIO(source_data.get(kwargs["Key"], csv_data).encode("utf-8")),
    }
    with (
        patch.dict(
            os.environ,
            {"AREAS_SOURCE_BUCKET_NAME": "test-bucket"},
        ),
        patch("app.commands.boto3.client", return_value=s3),
    ):
        result = notify_api.test_cli_runner().invoke(add_areas)

    assert result.exit_code == 0, result.output

    countries_type = GeographyType.query.filter_by(route="countries").one()
    assert countries_type.name == "Countries"

    local_authorities_type = GeographyType.query.filter_by(route="local_authorities").one()
    local_authority_labels = {label.fieldname: label.fieldvalue for label in local_authorities_type.labels}
    assert {
        "bulk_add_page_title": "Enter local authorities as a list",
        "bulk_add_button_text": "Add local authorities",
        "bulk_add_hint_emphasis": "Enter your list of local authorities as a list into the text box.",
        "bulk_add_hint_1": "You can have up to 25 local authorities as a list in one emergency alert.",
        "bulk_add_hint_2": "Your list of local authorities can be entered as one per new line.",
        "bulk_add_duplicate_summary": "All local authorities must be unique",
        "bulk_add_duplicate_area": "{area} appears in the list more than once",
        "bulk_add_missing_summary": "Enter at least 1 local authority",
        "bulk_add_required_field": "This field is required",
        "bulk_add_limit": "Maximum of 25 local authorities allowed as a list in one emergency alert",
        "bulk_add_not_found_summary": "Local authority not found",
        "bulk_add_not_found_area": "Local authority '{area}' not found",
    }.items() <= local_authority_labels.items()

    flood_warning_type = GeographyType.query.filter_by(route="flood_warning_areas").one()
    flood_warning_labels = {label.fieldname: label.fieldvalue for label in flood_warning_type.labels}
    assert {
        "bulk_add_page_title": "Enter Flood Warning Target Areas (TA) as a list",
        "bulk_add_button_text": "Add areas",
        "bulk_add_hint_1": "Emergency alerts can be sent to up to 25 target areas.",
        "bulk_add_hint_2": "Separate each TA code with a comma or write them on separate lines.",
        "bulk_add_duplicate_summary": "All Flood Warning TA codes must be unique",
        "bulk_add_duplicate_area": ("Flood Warning TA code '{area}' currently appears in the list more than once"),
        "bulk_add_missing_summary": "Enter at least 1 Flood Warning TA code",
        "bulk_add_required_field": "This field is required",
        "bulk_add_limit": "Maximum of 25 TA codes in an emergency alert",
        "bulk_add_not_found_summary": "Flood Warning TA code not found",
        "bulk_add_not_found_area": "Flood Warning TA code '{area}' not found",
    }.items() <= flood_warning_labels.items()

    geography_version = GeographyVersion.query.filter_by(
        geography_type_id=countries_type.id,
        version="1.0.0",
    ).one()

    assert geography_version.geography_type_id == countries_type.id
    assert geography_version.state == "active"

    polygons = GeographyPolygons.query.filter_by(
        geography_version_id=geography_version.id,
    ).all()

    assert len(polygons) == 2

    polygons_by_name = {p.name: p for p in polygons}

    assert set(polygons_by_name.keys()) == {
        "Countries",
        "Test area",
    }
    assert to_shape(polygons_by_name["Countries"].geometry).wkt == "POLYGON ((0 0, 10 0, 10 10, 0 0))"
    assert to_shape(polygons_by_name["Test area"].geometry).wkt == "POLYGON ((0 0, 1 0, 1 1, 0 0))"

    local_authorities_version = GeographyVersion.query.filter_by(
        geography_type_id=local_authorities_type.id,
        version="1.0.0",
    ).one()
    local_authority_areas = {
        area.geographic_id: area
        for area in GeographyPolygons.query.filter_by(geography_version_id=local_authorities_version.id).all()
    }
    assert set(local_authority_areas) == {"county", "unitary", "district", "county-ward", "district-ward"}
    assert local_authority_areas["district"].parent_geography_id == local_authority_areas["county"].id
    assert local_authority_areas["county-ward"].parent_geography_id == local_authority_areas["county"].id
    assert local_authority_areas["district-ward"].parent_geography_id == local_authority_areas["district"].id
    assert all(area.is_selectable for area in local_authority_areas.values())
    assert local_authority_areas["county"].area_type == "counties_and_unitary_authorities"
    assert local_authority_areas["unitary"].area_type == "counties_and_unitary_authorities"
    assert local_authority_areas["district"].area_type == "local_authority_districts"
    assert local_authority_areas["county-ward"].area_type == "wards"
    assert local_authority_areas["district-ward"].area_type == "wards"
    assert all(version.state == "inactive" for version in legacy_versions)
    assert all(GeographyPolygons.query.get(area.id) for area in legacy_areas)


def test_add_areas_requires_bucket_name(notify_api):
    with patch.dict(os.environ, {}, clear=True):
        result = notify_api.test_cli_runner().invoke(add_areas)

    assert result.exit_code != 0
    assert "AREAS_SOURCE_BUCKET_NAME is not set" in result.output


def test_add_areas_rolls_back_on_error(
    notify_api,
):
    with (
        patch.dict(
            os.environ,
            {"AREAS_SOURCE_BUCKET_NAME": "test-bucket"},
        ),
        patch("app.commands.boto3.client"),
        patch(
            "app.commands.AreasDAO.add_geography_type_if_not_already_stored",
            side_effect=Exception("boom"),
        ),
        patch("app.commands.db.session.rollback") as mock_rollback,
    ):
        result = notify_api.test_cli_runner().invoke(add_areas)

    assert result.exit_code != 0

    mock_rollback.assert_called_once()

    assert "Unable to add countries areas data: boom" in result.output


def test_add_areas_skips_polygon_import_when_version_exists(
    notify_api,
    notify_db_session,
):
    geography_type = GeographyType(
        name="Countries",
        route="countries",
        name_singular="country",
    )
    notify_db_session.add(geography_type)
    notify_db_session.commit()

    s3 = Mock()

    with (
        patch.dict(
            os.environ,
            {"AREAS_SOURCE_BUCKET_NAME": "test-bucket"},
        ),
        patch("app.commands.boto3.client", return_value=s3),
        patch(
            "app.commands.AreasDAO.add_geography_version",
            return_value=None,
        ),
        patch(
            "app.commands.get_source_data",
        ) as mock_get_source_data,
    ):
        result = notify_api.test_cli_runner().invoke(add_areas)

    assert result.exit_code == 0
    mock_get_source_data.assert_not_called()
    assert "countries geography version (1.0.0) already exists, skipping polygon import" in result.output
