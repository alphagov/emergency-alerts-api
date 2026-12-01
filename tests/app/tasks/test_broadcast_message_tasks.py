from datetime import datetime
from unittest.mock import ANY, Mock, call

import pytest
from dramatiq.middleware.time_limit import TimeLimitExceeded
from dramatiq.threading import Interrupt
from freezegun import freeze_time

from app.clients.cbc_proxy import CBCProxyRetryableException
from app.dao.broadcast_service_dao import set_service_broadcast_providers
from app.models import (
    BROADCAST_PROVIDER_STATUS_ACK,
    BROADCAST_PROVIDER_STATUS_ERR,
    BROADCAST_PROVIDER_STATUS_SENDING,
    BROADCAST_PROVIDER_STATUS_TECHNICAL_FAILURE,
    BROADCAST_TYPE,
    BroadcastEventMessageType,
    BroadcastStatusType,
    PublishTaskProgress,
)
from app.tasks.broadcast_message_tasks import (
    BroadcastIntegrityError,
    _check_event_makes_sense_in_sequence,
    send_broadcast_event,
    send_broadcast_provider_message,
    trigger_link_test,
)
from tests.app.db import (
    create_broadcast_event,
    create_broadcast_message,
    create_broadcast_provider_message,
    create_template,
)
from tests.conftest import set_config


def test_send_broadcast_event_queues_up_for_active_providers(mocker, notify_api, sample_broadcast_service):
    template = create_template(sample_broadcast_service, BROADCAST_TYPE)
    broadcast_message = create_broadcast_message(template, status=BroadcastStatusType.BROADCASTING)
    event = create_broadcast_event(broadcast_message)

    mocker.patch("app.tasks.broadcast_message_tasks.publish_govuk_build", return_value=(PublishTaskProgress(), Mock()))
    mocker.patch("app.tasks.broadcast_message_tasks.send_mno_log_upload_request_email_task.send")

    mock_send_broadcast_provider_message = mocker.patch(
        "app.tasks.broadcast_message_tasks.send_broadcast_provider_message.send",
    )

    set_service_broadcast_providers(sample_broadcast_service, ["ee", "vodafone"])
    with set_config(notify_api, "ENABLED_CBCS", {"ee", "vodafone"}):
        send_broadcast_event(event.id)

    args = mock_send_broadcast_provider_message.call_args_list
    assert call(broadcast_event_id=event.id, provider="ee") in args
    assert call(broadcast_event_id=event.id, provider="vodafone") in args


@pytest.mark.parametrize(
    "message_status",
    [
        BroadcastStatusType.BROADCASTING,
        BroadcastStatusType.CANCELLED,
    ],
)
def test_send_broadcast_event_calls_publish_govuk_alerts_task(
    mocker, notify_api, sample_broadcast_service, message_status
):
    template = create_template(sample_broadcast_service, BROADCAST_TYPE)
    broadcast_message = create_broadcast_message(template, status=message_status)
    event = create_broadcast_event(broadcast_message)
    mocker.patch(
        "app.tasks.broadcast_message_tasks.send_broadcast_provider_message",
    )
    mocker.patch("app.tasks.broadcast_message_tasks.send_mno_log_upload_request_email_task.send")

    mock = mocker.patch(
        "app.tasks.broadcast_message_tasks.publish_govuk_build", return_value=(PublishTaskProgress(), Mock())
    )

    with set_config(notify_api, "ENABLED_CBCS", {"ee", "vodafone"}):
        send_broadcast_event(event.id)

    mock.assert_called_once_with(broadcast_event_id=event.id)


def test_send_broadcast_event_only_sends_to_one_provider_if_set_on_service(
    mocker, notify_api, sample_broadcast_service
):
    set_service_broadcast_providers(sample_broadcast_service, ["vodafone"])
    template = create_template(sample_broadcast_service, BROADCAST_TYPE)
    broadcast_message = create_broadcast_message(template, status=BroadcastStatusType.BROADCASTING)
    event = create_broadcast_event(broadcast_message)

    mocker.patch("app.tasks.broadcast_message_tasks.publish_govuk_build", return_value=(PublishTaskProgress(), Mock()))
    mocker.patch("app.tasks.broadcast_message_tasks.send_mno_log_upload_request_email_task.send")

    mock_send_broadcast_provider_message = mocker.patch(
        "app.tasks.broadcast_message_tasks.send_broadcast_provider_message.send",
    )

    with set_config(notify_api, "ENABLED_CBCS", {"ee", "vodafone"}):
        send_broadcast_event(event.id)

    assert mock_send_broadcast_provider_message.call_args_list == [
        call(broadcast_event_id=event.id, provider="vodafone")
    ]


def test_send_broadcast_event_does_nothing_if_provider_set_on_service_isnt_enabled_globally(
    mocker, notify_api, sample_broadcast_service
):
    set_service_broadcast_providers(sample_broadcast_service, ["three"])
    template = create_template(sample_broadcast_service, BROADCAST_TYPE)
    broadcast_message = create_broadcast_message(template, status=BroadcastStatusType.BROADCASTING)
    event = create_broadcast_event(broadcast_message)

    mocker.patch("app.tasks.broadcast_message_tasks.publish_govuk_build", return_value=(PublishTaskProgress(), Mock()))
    mocker.patch("app.tasks.broadcast_message_tasks.send_mno_log_upload_request_email_task.send")

    mock_send_broadcast_provider_message = mocker.patch(
        "app.tasks.broadcast_message_tasks.send_broadcast_provider_message.send",
    )

    with set_config(notify_api, "ENABLED_CBCS", {"ee", "vodafone"}):
        send_broadcast_event(event.id)

    assert mock_send_broadcast_provider_message.called is False


@freeze_time("2020-08-01 12:00")
@pytest.mark.parametrize(
    "provider,provider_capitalised",
    [
        ["ee", "EE"],
        ["three", "Three"],
        ["o2", "O2"],
        ["vodafone", "Vodafone"],
    ],
)
def test_send_broadcast_provider_message_sends_data_correctly(
    mocker, sample_broadcast_service, provider, provider_capitalised
):
    template = create_template(sample_broadcast_service, BROADCAST_TYPE)
    broadcast_message = create_broadcast_message(
        template,
        areas={
            "areas": ["london", "glasgow"],
            "simple_polygons": [
                [[50.12, 1.2], [50.13, 1.2], [50.14, 1.21]],
                [[-4.53, 55.72], [-3.88, 55.72], [-3.88, 55.96], [-4.53, 55.96]],
            ],
        },
        status=BroadcastStatusType.BROADCASTING,
    )
    event = create_broadcast_event(broadcast_message)

    mock_create_broadcast = mocker.patch(
        f"app.clients.cbc_proxy.CBCProxy{provider_capitalised}.create_and_send_broadcast",
    )
    mocker.patch("app.tasks.broadcast_message_tasks.send_mno_log_upload_request_email_task.send")

    assert event.get_provider_message(provider) is None

    send_broadcast_provider_message(provider=provider, broadcast_event_id=str(event.id))

    broadcast_provider_message = event.get_provider_message(provider)
    assert len(broadcast_provider_message.statuses) == 2
    assert broadcast_provider_message.statuses[0].status == BROADCAST_PROVIDER_STATUS_SENDING
    assert broadcast_provider_message.statuses[1].status == BROADCAST_PROVIDER_STATUS_ACK
    assert broadcast_provider_message.get_latest_status_entry().status == BROADCAST_PROVIDER_STATUS_ACK

    mock_create_broadcast.assert_called_once_with(
        identifier=str(event.id),
        message_number=mocker.ANY,
        headline="GOV.UK Emergency Alert",
        description="this is an emergency broadcast message",
        areas=[
            {
                "polygon": [
                    [50.12, 1.2],
                    [50.13, 1.2],
                    [50.14, 1.21],
                ],
            },
            {
                "polygon": [
                    [-4.53, 55.72],
                    [-3.88, 55.72],
                    [-3.88, 55.96],
                    [-4.53, 55.96],
                ],
            },
        ],
        sent=event.sent_at_as_cap_datetime_string,
        expires=event.transmitted_finishes_at_as_cap_datetime_string,
        channel="severe",
    )


@freeze_time("2020-08-01 12:00")
@pytest.mark.parametrize(
    "provider,provider_capitalised",
    [
        ["ee", "EE"],
        ["three", "Three"],
        ["o2", "O2"],
        ["vodafone", "Vodafone"],
    ],
)
@pytest.mark.parametrize("channel", ["operator", "test", "severe", "government"])
def test_send_broadcast_provider_message_uses_channel_set_on_broadcast_service(
    mocker, sample_broadcast_service, provider, provider_capitalised, channel
):
    sample_broadcast_service.broadcast_channel = channel
    template = create_template(sample_broadcast_service, BROADCAST_TYPE)
    broadcast_message = create_broadcast_message(
        template,
        areas={
            "areas": ["london", "glasgow"],
            "simple_polygons": [
                [[50.12, 1.2], [50.13, 1.2], [50.14, 1.21]],
                [[-4.53, 55.72], [-3.88, 55.72], [-3.88, 55.96], [-4.53, 55.96]],
            ],
        },
        status=BroadcastStatusType.BROADCASTING,
    )
    event = create_broadcast_event(broadcast_message)

    mock_create_broadcast = mocker.patch(
        f"app.clients.cbc_proxy.CBCProxy{provider_capitalised}.create_and_send_broadcast",
    )
    mocker.patch("app.tasks.broadcast_message_tasks.send_mno_log_upload_request_email_task.send")

    send_broadcast_provider_message(provider=provider, broadcast_event_id=str(event.id))

    mock_create_broadcast.assert_called_once_with(
        identifier=mocker.ANY,
        message_number=mocker.ANY,
        headline="GOV.UK Emergency Alert",
        description="this is an emergency broadcast message",
        areas=mocker.ANY,
        sent=mocker.ANY,
        expires=mocker.ANY,
        channel=channel,
    )


def test_send_broadcast_provider_message_works_if_we_retried_previously(mocker, sample_broadcast_service):
    template = create_template(sample_broadcast_service, BROADCAST_TYPE)
    broadcast_message = create_broadcast_message(
        template,
        areas={
            "areas": [],
            "simple_polygons": [],
        },
        status=BroadcastStatusType.BROADCASTING,
    )
    event = create_broadcast_event(broadcast_message)

    # an existing provider message already exists, and previously failed
    create_broadcast_provider_message(broadcast_event=event, provider="ee", status=BROADCAST_PROVIDER_STATUS_SENDING)

    broadcast_provider_message = event.get_provider_message("ee")

    assert len(broadcast_provider_message.statuses) == 1
    assert broadcast_provider_message.statuses[0].status == BROADCAST_PROVIDER_STATUS_SENDING
    assert broadcast_provider_message.get_latest_status_entry() == broadcast_provider_message.statuses[0]

    mock_create_broadcast = mocker.patch(
        "app.clients.cbc_proxy.CBCProxyEE.create_and_send_broadcast",
    )
    mocker.patch("app.tasks.broadcast_message_tasks.send_mno_log_upload_request_email_task.send")

    send_broadcast_provider_message(provider="ee", broadcast_event_id=str(event.id))

    # make sure we haven't completed a duplicate event - we shouldn't record the failure
    assert len(event.provider_messages) == 1

    broadcast_provider_message = event.get_provider_message("ee")

    assert len(broadcast_provider_message.statuses) == 2
    assert broadcast_provider_message.statuses[0].status == BROADCAST_PROVIDER_STATUS_SENDING
    assert broadcast_provider_message.statuses[0].created_at is not None
    assert broadcast_provider_message.statuses[1].status == BROADCAST_PROVIDER_STATUS_ACK
    assert broadcast_provider_message.get_latest_status_entry() == broadcast_provider_message.statuses[1]

    mock_create_broadcast.assert_called_once_with(
        identifier=str(event.id),
        message_number=mocker.ANY,
        headline="GOV.UK Emergency Alert",
        description="this is an emergency broadcast message",
        areas=[],
        sent=event.sent_at_as_cap_datetime_string,
        expires=event.transmitted_finishes_at_as_cap_datetime_string,
        channel="severe",
    )


@freeze_time("2020-08-01 12:00")
@pytest.mark.parametrize(
    "provider,provider_capitalised",
    [
        ["ee", "EE"],
        ["three", "Three"],
        ["o2", "O2"],
        ["vodafone", "Vodafone"],
    ],
)
def test_send_broadcast_provider_message_sends_data_correctly_when_broadcast_message_has_no_template(
    mocker, sample_broadcast_service, provider, provider_capitalised
):
    broadcast_message = create_broadcast_message(
        service=sample_broadcast_service,
        template=None,
        content="this is an emergency broadcast message",
        areas={
            "areas": ["london", "glasgow"],
            "simple_polygons": [
                [[50.12, 1.2], [50.13, 1.2], [50.14, 1.21]],
                [[-4.53, 55.72], [-3.88, 55.72], [-3.88, 55.96], [-4.53, 55.96]],
            ],
        },
        status=BroadcastStatusType.BROADCASTING,
    )
    event = create_broadcast_event(broadcast_message)

    mock_create_broadcast = mocker.patch(
        f"app.clients.cbc_proxy.CBCProxy{provider_capitalised}.create_and_send_broadcast",
    )
    mocker.patch("app.tasks.broadcast_message_tasks.send_mno_log_upload_request_email_task.send")

    send_broadcast_provider_message(provider=provider, broadcast_event_id=str(event.id))

    mock_create_broadcast.assert_called_once_with(
        identifier=str(event.id),
        message_number=mocker.ANY,
        headline="GOV.UK Emergency Alert",
        description="this is an emergency broadcast message",
        areas=mocker.ANY,
        sent=mocker.ANY,
        expires=mocker.ANY,
        channel="severe",
    )


@pytest.mark.parametrize(
    "provider,provider_capitalised",
    [
        ["ee", "EE"],
        ["three", "Three"],
        ["o2", "O2"],
        ["vodafone", "Vodafone"],
    ],
)
def test_send_broadcast_provider_message_sends_update_with_references(
    mocker, sample_broadcast_service, provider, provider_capitalised
):
    template = create_template(sample_broadcast_service, BROADCAST_TYPE, content="content")

    broadcast_message = create_broadcast_message(
        template,
        areas={
            "areas": ["london"],
            "simple_polygons": [
                [[50.12, 1.2], [50.13, 1.2], [50.14, 1.21]],
            ],
        },
        status=BroadcastStatusType.BROADCASTING,
    )

    alert_event = create_broadcast_event(broadcast_message, message_type=BroadcastEventMessageType.ALERT)
    create_broadcast_provider_message(alert_event, provider, status=BROADCAST_PROVIDER_STATUS_ACK)

    update_event = create_broadcast_event(broadcast_message, message_type=BroadcastEventMessageType.UPDATE)

    mock_update_broadcast = mocker.patch(
        f"app.clients.cbc_proxy.CBCProxy{provider_capitalised}.update_and_send_broadcast",
    )
    mocker.patch("app.tasks.broadcast_message_tasks.send_mno_log_upload_request_email_task.send")

    send_broadcast_provider_message(provider=provider, broadcast_event_id=str(update_event.id))

    broadcast_provider_message = update_event.get_provider_message(provider)

    assert len(broadcast_provider_message.statuses) == 2
    assert broadcast_provider_message.statuses[0].status == BROADCAST_PROVIDER_STATUS_SENDING
    assert broadcast_provider_message.statuses[1].status == BROADCAST_PROVIDER_STATUS_ACK
    assert broadcast_provider_message.get_latest_status_entry() == broadcast_provider_message.statuses[1]

    mock_update_broadcast.assert_called_once_with(
        identifier=str(update_event.id),
        message_number=mocker.ANY,
        headline="GOV.UK Emergency Alert",
        description="this is an emergency broadcast message",
        areas=[
            {
                "polygon": [[50.12, 1.2], [50.13, 1.2], [50.14, 1.21]],
            }
        ],
        previous_events=[alert_event],
        sent=update_event.sent_at_as_cap_datetime_string,
        expires=update_event.transmitted_finishes_at_as_cap_datetime_string,
        channel="severe",
    )


@pytest.mark.parametrize(
    "provider,provider_capitalised",
    [
        ["ee", "EE"],
        ["three", "Three"],
        ["o2", "O2"],
        ["vodafone", "Vodafone"],
    ],
)
def test_send_broadcast_provider_message_sends_cancel_with_references(
    mocker, sample_broadcast_service, provider, provider_capitalised
):
    template = create_template(sample_broadcast_service, BROADCAST_TYPE, content="content")

    broadcast_message = create_broadcast_message(
        template,
        areas={
            "areas": ["london"],
            "simple_polygons": [
                [[50.12, 1.2], [50.13, 1.2], [50.14, 1.21]],
            ],
        },
        status=BroadcastStatusType.BROADCASTING,
    )

    alert_event = create_broadcast_event(broadcast_message, message_type=BroadcastEventMessageType.ALERT)
    update_event = create_broadcast_event(broadcast_message, message_type=BroadcastEventMessageType.UPDATE)
    cancel_event = create_broadcast_event(broadcast_message, message_type=BroadcastEventMessageType.CANCEL)

    create_broadcast_provider_message(alert_event, provider, status=BROADCAST_PROVIDER_STATUS_ACK)
    create_broadcast_provider_message(update_event, provider, status=BROADCAST_PROVIDER_STATUS_ACK)

    mock_cancel_broadcast = mocker.patch(
        f"app.clients.cbc_proxy.CBCProxy{provider_capitalised}.cancel_broadcast",
    )
    mocker.patch("app.tasks.broadcast_message_tasks.send_mno_log_upload_request_email_task.send")

    send_broadcast_provider_message(provider=provider, broadcast_event_id=str(cancel_event.id))

    broadcast_provider_message = cancel_event.get_provider_message(provider)
    assert len(broadcast_provider_message.statuses) == 2
    assert broadcast_provider_message.statuses[0].status == BROADCAST_PROVIDER_STATUS_SENDING
    assert broadcast_provider_message.statuses[1].status == BROADCAST_PROVIDER_STATUS_ACK
    assert broadcast_provider_message.get_latest_status_entry() == broadcast_provider_message.statuses[1]

    mock_cancel_broadcast.assert_called_once_with(
        identifier=str(cancel_event.id),
        message_number=mocker.ANY,
        previous_events=[
            alert_event,
            update_event,
        ],
        sent=cancel_event.sent_at_as_cap_datetime_string,
    )


@pytest.mark.parametrize(
    "provider,provider_capitalised",
    [
        ["ee", "EE"],
        ["three", "Three"],
        ["o2", "O2"],
        ["vodafone", "Vodafone"],
    ],
)
@pytest.mark.parametrize(
    "exception_type, exception_detail",
    [
        (CBCProxyRetryableException("test"), "CBCProxyRetryableException('test')"),
        (TimeLimitExceeded("test"), "TimeLimitExceeded('test')"),
    ],
)
def test_send_broadcast_provider_message_error_statuses_are_saved(
    mocker, sample_broadcast_service, provider, provider_capitalised, exception_type, exception_detail
):
    template = create_template(sample_broadcast_service, BROADCAST_TYPE)

    broadcast_message = create_broadcast_message(
        template,
        areas={
            "areas": ["london"],
            "simple_polygons": [
                [[50.12, 1.2], [50.13, 1.2], [50.14, 1.21]],
            ],
        },
        status=BroadcastStatusType.BROADCASTING,
    )

    event = create_broadcast_event(broadcast_message)

    mock_create_broadcast = mocker.patch(
        f"app.clients.cbc_proxy.CBCProxy{provider_capitalised}.create_and_send_broadcast",
        side_effect=exception_type,
    )

    # The retry logic here is based around the idea we should bubble exceptions where appropriate
    # and that the Dramatiq actor is registered for retry (for SqsRetryMiddleware to handle)
    assert send_broadcast_provider_message.kw.get("allow_retry")
    assert send_broadcast_provider_message.kw.get("retry_for") == {CBCProxyRetryableException, Interrupt}

    with pytest.raises(type(exception_type)):
        send_broadcast_provider_message(provider=provider, broadcast_event_id=str(event.id))

    mock_create_broadcast.assert_called_once_with(
        identifier=ANY,
        message_number=mocker.ANY,
        headline="GOV.UK Emergency Alert",
        description="this is an emergency broadcast message",
        areas=[
            {
                "polygon": [
                    [50.12, 1.2],
                    [50.13, 1.2],
                    [50.14, 1.21],
                ],
            }
        ],
        sent=event.sent_at_as_cap_datetime_string,
        expires=event.transmitted_finishes_at_as_cap_datetime_string,
        channel="severe",
    )
    broadcast_provider_message = event.get_provider_message(provider)

    assert len(broadcast_provider_message.statuses) == 2
    assert broadcast_provider_message.statuses[0].status == BROADCAST_PROVIDER_STATUS_SENDING
    assert broadcast_provider_message.statuses[1].status == BROADCAST_PROVIDER_STATUS_ERR
    assert broadcast_provider_message.statuses[1].error_detail == {"exception": exception_detail}
    assert broadcast_provider_message.get_latest_status_entry() == broadcast_provider_message.statuses[1]


@pytest.mark.parametrize(
    "provider,provider_capitalised",
    [
        ["ee", "EE"],
        ["three", "Three"],
        ["o2", "O2"],
        ["vodafone", "Vodafone"],
    ],
)
def test_trigger_link_tests_invokes_cbc_proxy_client(
    mocker,
    provider,
    provider_capitalised,
    client,
):
    mock_send_link_test = mocker.patch(
        f"app.clients.cbc_proxy.CBCProxy{provider_capitalised}.send_link_test",
    )

    trigger_link_test(provider)
    mock_send_link_test.assert_called_once()


@freeze_time("2021-01-01 12:00")
def test_check_event_makes_sense_in_sequence_doesnt_raise_if_event_hasnt_expired_yet(sample_template):
    broadcast_message = create_broadcast_message(sample_template)
    current_event = create_broadcast_event(
        broadcast_message,
        transmitted_starts_at=datetime(2021, 1, 1, 0, 0),
        transmitted_finishes_at=datetime(2021, 1, 1, 12, 1),
    )
    _check_event_makes_sense_in_sequence(current_event, "ee")


@freeze_time("2021-01-01 12:00")
def test_send_broadcast_provider_message_raises_if_event_has_expired(sample_template):
    broadcast_message = create_broadcast_message(sample_template)
    current_event = create_broadcast_event(
        broadcast_message,
        transmitted_starts_at=datetime(2021, 1, 1, 0, 0),
        transmitted_finishes_at=datetime(2021, 1, 1, 11, 59),
    )
    with pytest.raises(BroadcastIntegrityError) as exc:
        send_broadcast_provider_message(broadcast_event_id=current_event.id, provider="ee")
    assert "The expiry time of 2021-01-01 11:59:00 has already passed" in str(exc.value)


@freeze_time("2021-01-01 12:00")
def test_send_broadcast_provider_message_raises_if_older_event_still_sending(sample_template):
    broadcast_message = create_broadcast_message(sample_template)
    # event approved at midnight
    past_succesful_event = create_broadcast_event(
        broadcast_message,
        message_type="alert",
        sent_at=datetime(2021, 1, 1, 0, 0),
    )
    # event updated at 5am (this event is still sending)
    past_still_sending_event = create_broadcast_event(
        broadcast_message,
        message_type="update",
        sent_at=datetime(2021, 1, 1, 5, 0),
    )
    # event updated again at 7am
    current_event = create_broadcast_event(
        broadcast_message,
        message_type="update",
        sent_at=datetime(2021, 1, 1, 7, 0),
    )

    create_broadcast_provider_message(past_succesful_event, provider="ee", status=BROADCAST_PROVIDER_STATUS_ACK)
    create_broadcast_provider_message(
        past_still_sending_event, provider="ee", status=BROADCAST_PROVIDER_STATUS_SENDING
    )  # noqa

    # we havent sent the previous update yet - it's still in sending - so don't try and send this one.
    with pytest.raises(BroadcastIntegrityError) as exc:
        send_broadcast_provider_message(broadcast_event_id=current_event.id, provider="ee")

    assert f"Previous event {past_still_sending_event.id} (type update) has not finished sending to provider ee" in str(
        exc.value
    )  # noqa


@freeze_time("2021-01-01 12:00")
def test_send_broadcast_provider_message_raises_if_older_event_hasnt_started_sending_yet(sample_template):
    broadcast_message = create_broadcast_message(sample_template)
    # event approved at midnight
    past_succesful_event = create_broadcast_event(
        broadcast_message,
        message_type="alert",
        sent_at=datetime(2021, 1, 1, 0, 0),
    )
    # event updated at 5am
    past_still_sending_event = create_broadcast_event(
        broadcast_message,
        message_type="update",
        sent_at=datetime(2021, 1, 1, 5, 0),
    )
    # event updated at 7am
    current_event = create_broadcast_event(
        broadcast_message,
        message_type="update",
        sent_at=datetime(2021, 1, 1, 7, 0),
    )

    # no provider message for past_still_sending_event
    create_broadcast_provider_message(past_succesful_event, provider="ee", status=BROADCAST_PROVIDER_STATUS_ACK)

    # we shouldn't send the update now, because a previous event is still stuck in sending
    with pytest.raises(BroadcastIntegrityError) as exc:
        send_broadcast_provider_message(broadcast_event_id=current_event.id, provider="ee")

    assert f"Previous event {past_still_sending_event.id} (type update) has no provider_message for provider ee" in str(
        exc.value
    )  # noqa


@freeze_time("2021-01-01 12:00")
def test_check_event_makes_sense_in_sequence_doesnt_raise_if_newer_event_not_acked_yet(sample_template):
    broadcast_message = create_broadcast_message(sample_template)
    # event approved at midnight
    current_event = create_broadcast_event(
        broadcast_message,
        message_type="alert",
        sent_at=datetime(2021, 1, 1, 0, 0),
    )
    # create a future event
    create_broadcast_event(
        broadcast_message,
        message_type="cancel",
        sent_at=datetime(2021, 1, 1, 10, 0),
    )

    # this doesn't raise, because the alert event got an ack. The cancel doesn't have an event yet
    # but this task is only interested in the current task (the update) so doesn't worry about that
    _check_event_makes_sense_in_sequence(current_event, "ee")


@pytest.mark.parametrize(
    "existing_message_status",
    [
        BROADCAST_PROVIDER_STATUS_ACK,
        BROADCAST_PROVIDER_STATUS_TECHNICAL_FAILURE,
    ],
)
def test_send_broadcast_provider_message_raises_if_current_event_already_has_provider_message_final(
    sample_template, existing_message_status
):
    broadcast_message = create_broadcast_message(sample_template)
    current_event = create_broadcast_event(broadcast_message, message_type="alert")
    create_broadcast_provider_message(current_event, provider="ee", status=existing_message_status)

    with pytest.raises(BroadcastIntegrityError) as exc:
        send_broadcast_provider_message(broadcast_event_id=current_event.id, provider="ee")

    assert f"in status {existing_message_status}" in str(exc.value)


@pytest.mark.parametrize(
    "existing_message_status",
    [
        BROADCAST_PROVIDER_STATUS_SENDING,
        BROADCAST_PROVIDER_STATUS_ERR,
    ],
)
def test_send_broadcast_provider_message_doesnt_raise_for_sending_or_failed_statuses(
    mocker, sample_template, existing_message_status
):
    mocker.patch(
        "app.clients.cbc_proxy.CBCProxyEE.create_and_send_broadcast",
    )
    mocker.patch("app.tasks.broadcast_message_tasks.send_mno_log_upload_request_email_task.send")

    broadcast_message = create_broadcast_message(sample_template)
    current_event = create_broadcast_event(broadcast_message, message_type="alert")
    create_broadcast_provider_message(current_event, provider="ee", status=existing_message_status)

    send_broadcast_provider_message(broadcast_event_id=current_event.id, provider="ee")


def test_send_broadcast_provider_message_raises_if_service_is_suspended(
    sample_broadcast_service,
):
    sample_broadcast_service.active = False
    broadcast_message = create_broadcast_message(service=sample_broadcast_service, content="test")
    current_event = create_broadcast_event(broadcast_message, message_type="alert")

    with pytest.raises(BroadcastIntegrityError) as exc:
        send_broadcast_provider_message(broadcast_event_id=current_event.id, provider="ee")

    assert "service is suspended" in str(exc.value)


def test_send_broadcast_provider_message_raises_if_service_is_not_live(
    sample_broadcast_service,
):
    sample_broadcast_service.restricted = True
    broadcast_message = create_broadcast_message(service=sample_broadcast_service, content="test")
    current_event = create_broadcast_event(broadcast_message, message_type="alert")

    with pytest.raises(BroadcastIntegrityError) as exc:
        send_broadcast_provider_message(broadcast_event_id=current_event.id, provider="ee")

    assert "service is not live" in str(exc.value)


def test_send_broadcast_provider_message_raises_if_message_is_stubbed(
    sample_template,
):
    broadcast_message = create_broadcast_message(sample_template, stubbed=True)
    current_event = create_broadcast_event(broadcast_message, message_type="alert")

    with pytest.raises(BroadcastIntegrityError) as exc:
        send_broadcast_provider_message(broadcast_event_id=current_event.id, provider="ee")

    assert "message is stubbed" in str(exc.value)


def test_send_broadcast_event_does_not_trigger_log_ingest_task(mocker, notify_api, sample_broadcast_service):

    template = create_template(sample_broadcast_service, BROADCAST_TYPE)
    broadcast_message = create_broadcast_message(template, status=BroadcastStatusType.BROADCASTING)
    event = create_broadcast_event(broadcast_message)

    mocker.patch("app.tasks.broadcast_message_tasks.publish_govuk_build", return_value=(PublishTaskProgress(), Mock()))
    mocker.patch("app.tasks.broadcast_message_tasks.send_broadcast_provider_message.send")
    mock_log_ingest = mocker.patch(
        "app.tasks.broadcast_message_tasks.send_mno_log_upload_request_email_task.send",
    )

    set_service_broadcast_providers(sample_broadcast_service, ["ee"])
    with set_config(notify_api, "ENABLED_CBCS", {"ee"}):
        send_broadcast_event(event.id)

    mock_log_ingest.assert_not_called()


def test_send_broadcast_provider_message_triggers_log_ingest_task_after_ack(
    mocker, notify_api, sample_broadcast_service
):
    # After a provider message is successfully sent, the log ingest task
    # should be enqueued for that specific provider message.
    template = create_template(sample_broadcast_service, BROADCAST_TYPE)
    broadcast_message = create_broadcast_message(template, status=BroadcastStatusType.BROADCASTING)
    event = create_broadcast_event(broadcast_message)

    mock_proxy_client_getter = mocker.patch("app.tasks.broadcast_message_tasks.cbc_proxy_client")
    mock_proxy_client_getter.get_proxy.return_value = Mock()
    mocker.patch("app.tasks.broadcast_message_tasks.is_local_host", return_value=False)
    mock_log_ingest = mocker.patch("app.tasks.broadcast_message_tasks.send_mno_log_upload_request_email_task.send")

    set_service_broadcast_providers(sample_broadcast_service, ["ee"])
    with set_config(notify_api, "ENABLED_CBCS", {"ee"}):
        send_broadcast_provider_message(broadcast_event_id=str(event.id), provider="ee")

    mock_log_ingest.assert_called_once()
    call_kwargs = mock_log_ingest.call_args[1]
    assert call_kwargs["broadcast_event_id"] == str(event.id)
    assert "provider_message_id" in call_kwargs


def test_send_broadcast_provider_message_does_not_trigger_log_ingest_task_on_local_host(
    mocker, notify_api, sample_broadcast_service
):
    template = create_template(sample_broadcast_service, BROADCAST_TYPE)
    broadcast_message = create_broadcast_message(template, status=BroadcastStatusType.BROADCASTING)
    event = create_broadcast_event(broadcast_message)

    mock_proxy_client_getter = mocker.patch("app.tasks.broadcast_message_tasks.cbc_proxy_client")
    mock_proxy_client_getter.get_proxy.return_value = Mock()
    mocker.patch("app.tasks.broadcast_message_tasks.is_local_host", return_value=True)
    mock_log_ingest = mocker.patch("app.tasks.broadcast_message_tasks.send_mno_log_upload_request_email_task.send")

    set_service_broadcast_providers(sample_broadcast_service, ["ee"])
    with set_config(notify_api, "ENABLED_CBCS", {"ee"}):
        send_broadcast_provider_message(broadcast_event_id=str(event.id), provider="ee")

    mock_log_ingest.assert_not_called()


def test_send_broadcast_provider_message_does_nothing_if_cbc_proxy_disabled(mocker, notify_api, sample_template):
    mock_proxy_client_getter = mocker.patch(
        "app.tasks.broadcast_message_tasks.cbc_proxy_client",
    )
    mock_client = Mock()
    mock_proxy_client_getter.get_proxy.return_value = mock_client

    broadcast_message = create_broadcast_message(sample_template)
    broadcast_event = create_broadcast_event(broadcast_message, message_type="alert")
    with set_config(notify_api, "ENABLED_CBCS", {"ee", "vodafone"}), set_config(notify_api, "CBC_PROXY_ENABLED", False):
        send_broadcast_provider_message(broadcast_event_id=broadcast_event.id, provider="ee")

    assert mock_client.create_and_send_broadcast.called is False
