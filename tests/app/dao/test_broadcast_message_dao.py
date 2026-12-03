from datetime import datetime, timedelta

from freezegun import freeze_time

from app.dao.broadcast_message_dao import (
    add_broadcast_provider_message_status,
    create_broadcast_provider_message,
    dao_delete_records_for_broadcast,
    dao_get_all_broadcast_messages,
    dao_get_all_finished_broadcast_messages_with_outstanding_actions,
    dao_get_all_non_excluded_broadcast_messages,
    dao_get_all_pre_broadcast_messages,
    dao_get_broadcast_message_by_id_and_service_id_with_user,
    dao_get_broadcast_messages_for_service_with_user,
    dao_get_broadcast_provider_messages_by_broadcast_message_ids,
    dao_get_broadcast_provider_messages_for_event,
    dao_get_public_messages_older_than,
    dao_purge_old_broadcast_messages,
    get_earlier_events_for_broadcast_event,
)
from app.dao.broadcast_service_dao import (
    insert_or_update_service_broadcast_settings,
)
from app.models import (
    BROADCAST_PROVIDER_STATUS_ACK,
    BROADCAST_PROVIDER_STATUS_ERR,
    BROADCAST_PROVIDER_STATUS_SENDING,
    BROADCAST_TYPE,
    BroadcastEventMessageType,
    BroadcastMessage,
    BroadcastStatusType,
)
from tests.app.db import (
    create_broadcast_event,
    create_broadcast_message,
)
from tests.app.db import (
    create_broadcast_provider_message as create_broadcast_provider_message_test,
)
from tests.app.db import (
    create_service,
    create_template,
)


def test_get_earlier_events_for_broadcast_event(sample_service):
    t = create_template(sample_service, BROADCAST_TYPE)
    bm = create_broadcast_message(t)

    events = [
        create_broadcast_event(
            bm,
            sent_at=datetime(2020, 1, 1, 12, 0, 0),
            message_type=BroadcastEventMessageType.ALERT,
            transmitted_content={"body": "Initial content"},
        ),
        create_broadcast_event(
            bm,
            sent_at=datetime(2020, 1, 1, 13, 0, 0),
            message_type=BroadcastEventMessageType.UPDATE,
            transmitted_content={"body": "Updated content"},
        ),
        create_broadcast_event(
            bm,
            sent_at=datetime(2020, 1, 1, 14, 0, 0),
            message_type=BroadcastEventMessageType.UPDATE,
            transmitted_content={"body": "Updated content"},
            transmitted_areas=["wales"],
        ),
        create_broadcast_event(
            bm,
            sent_at=datetime(2020, 1, 1, 15, 0, 0),
            message_type=BroadcastEventMessageType.CANCEL,
            transmitted_finishes_at=datetime(2020, 1, 1, 15, 0, 0),
        ),
    ]

    # only fetches earlier events, and they're in time order
    earlier_events = get_earlier_events_for_broadcast_event(events[2].id)
    assert earlier_events == [events[0], events[1]]


def test_get_all_non_excluded_broadcast_messages(sample_template):
    message = create_broadcast_message(
        content="one",
        template=sample_template,
    )
    create_broadcast_message(
        content="two",
        template=sample_template,
        exclude=True,
    )

    messages = dao_get_all_non_excluded_broadcast_messages()

    assert len(messages) == 1
    assert messages[0].id == message.id


def test_create_broadcast_provider_message_creates_in_correct_state(sample_broadcast_service):
    t = create_template(sample_broadcast_service, BROADCAST_TYPE)
    broadcast_message = create_broadcast_message(t)
    broadcast_event = create_broadcast_event(
        broadcast_message,
        sent_at=datetime(2020, 1, 1, 12, 0, 0),
        message_type=BroadcastEventMessageType.ALERT,
        transmitted_content={"body": "Initial content"},
    )

    broadcast_provider_message = create_broadcast_provider_message(broadcast_event, "fake-provider")

    assert len(broadcast_provider_message.statuses) == 1
    assert broadcast_provider_message.get_latest_status_entry().status == "sending"
    assert broadcast_provider_message.broadcast_event_id == broadcast_event.id
    assert broadcast_provider_message.created_at is not None


def test_dao_get_all_broadcast_messages(sample_broadcast_service):
    template_1 = create_template(sample_broadcast_service, BROADCAST_TYPE)
    # older message, should appear second in list
    broadcast_message_1 = create_broadcast_message(
        template_1, starts_at=datetime(2021, 6, 15, 12, 0, 0), status="cancelled"
    )
    # exluded message, should not appear in list
    _ = create_broadcast_message(
        template_1, starts_at=datetime(2021, 6, 15, 14, 0, 0), status="broadcasting", exclude=True
    )

    service_2 = create_service(service_name="broadcast service 2", service_permissions=[BROADCAST_TYPE])
    insert_or_update_service_broadcast_settings(service_2, channel="severe")

    template_2 = create_template(service_2, BROADCAST_TYPE)
    # newer message, should appear first in list
    broadcast_message_2 = create_broadcast_message(
        template_2,
        stubbed=False,
        status="broadcasting",
        starts_at=datetime(2021, 6, 20, 12, 0, 0),
        extra_content="Test Extra Content",
    )

    # broadcast_message_stubbed
    create_broadcast_message(
        template_2,
        stubbed=True,
        status="broadcasting",
        starts_at=datetime(2021, 6, 15, 12, 0, 0),
    )
    # broadcast_message_old
    create_broadcast_message(
        template_2,
        stubbed=False,
        status="completed",
        starts_at=datetime(2021, 5, 20, 12, 0, 0),
    )
    # broadcast_message_rejected
    create_broadcast_message(
        template_2,
        stubbed=False,
        status="rejected",
        starts_at=datetime(2021, 6, 15, 12, 0, 0),
    )

    broadcast_messages = dao_get_all_broadcast_messages()
    assert len(broadcast_messages) == 2
    assert broadcast_messages == [
        (
            broadcast_message_2.id,
            broadcast_message_2.reference,
            "severe",
            "Dear Sir/Madam, Hello. Yours Truly, The Government.",
            {"ids": [], "simple_polygons": []},
            "broadcasting",
            datetime(2021, 6, 20, 12, 0),
            None,
            None,
            None,
            "Test Extra Content",
        ),
        (
            broadcast_message_1.id,
            broadcast_message_1.reference,
            "severe",
            "Dear Sir/Madam, Hello. Yours Truly, The Government.",
            {"ids": [], "simple_polygons": []},
            "cancelled",
            datetime(2021, 6, 15, 12, 0),
            None,
            None,
            None,
            None,
        ),
    ]


def test_dao_get_broadcast_provider_messages_by_broadcast_message_ids(
    sample_broadcast_service, sample_user, sample_broadcast_service_3, sample_user_2
):
    message_1 = create_broadcast_message(
        service=sample_broadcast_service_3,
        content="test",
        stubbed=False,
        status="broadcasting",
        starts_at=datetime(2021, 6, 20, 12, 0, 0),
    )
    message_2 = create_broadcast_message(
        service=sample_broadcast_service_3,
        content="test",
        stubbed=False,
        status="broadcasting",
        starts_at=datetime(2021, 6, 20, 12, 0, 0),
    )

    # Message 1 sent to two MNOs
    sending_event = create_broadcast_event(broadcast_message=message_1)
    bpm_send_test = create_broadcast_provider_message(broadcast_event=sending_event, provider="test")
    add_broadcast_provider_message_status(bpm_send_test, status=BROADCAST_PROVIDER_STATUS_SENDING)
    add_broadcast_provider_message_status(bpm_send_test, status=BROADCAST_PROVIDER_STATUS_ACK)
    bpm_send_test2 = create_broadcast_provider_message(broadcast_event=sending_event, provider="test2")
    add_broadcast_provider_message_status(bpm_send_test2, status=BROADCAST_PROVIDER_STATUS_SENDING)
    add_broadcast_provider_message_status(bpm_send_test2, status=BROADCAST_PROVIDER_STATUS_ACK)

    # Message 2 errored for one MNO when canceling
    sending_event2 = create_broadcast_event(broadcast_message=message_2)
    bpm2_send_test = create_broadcast_provider_message(broadcast_event=sending_event2, provider="test")
    add_broadcast_provider_message_status(bpm2_send_test, status=BROADCAST_PROVIDER_STATUS_SENDING)
    add_broadcast_provider_message_status(bpm2_send_test, status=BROADCAST_PROVIDER_STATUS_ACK)
    sending_event2_cancel = create_broadcast_event(broadcast_message=message_2, message_type="cancel")
    bpm2_send_cancel_error = create_broadcast_provider_message(broadcast_event=sending_event2_cancel, provider="test2")
    add_broadcast_provider_message_status(bpm2_send_cancel_error, status=BROADCAST_PROVIDER_STATUS_SENDING)
    add_broadcast_provider_message_status(bpm2_send_cancel_error, status=BROADCAST_PROVIDER_STATUS_ERR)

    broadcast_provider_messages = dao_get_broadcast_provider_messages_by_broadcast_message_ids(
        [message_1.id, message_2.id]
    )

    assert len(broadcast_provider_messages) == 4

    for broadcast_id, broadcast_provider_message, message_type in broadcast_provider_messages:
        if broadcast_id == message_1.id:
            # Sent test for two providers
            assert message_type == "alert"
            assert broadcast_provider_message.get_latest_status_entry().status == BROADCAST_PROVIDER_STATUS_ACK
            assert broadcast_provider_message.provider in {"test", "test2"}
        elif broadcast_id == message_2.id:
            # Sent and then failed cancel test
            if broadcast_provider_message.get_latest_status_entry().status == BROADCAST_PROVIDER_STATUS_ACK:
                assert message_type == "alert"
                assert broadcast_provider_message.provider == "test"
            elif broadcast_provider_message.get_latest_status_entry().status == BROADCAST_PROVIDER_STATUS_ERR:
                assert message_type == "cancel"
                assert broadcast_provider_message.provider == "test2"
            else:
                raise AssertionError("Unexpected status")
        else:
            # Um
            raise AssertionError(
                f"Broadcast ID doesn't apply to this test? {broadcast_id}: {str(broadcast_provider_message)}"
            )


@freeze_time("2024-12-12 12:12:12")
def test_dao_get_all_finished_broadcast_messages_with_outstanding_actions(sample_broadcast_service):
    t = create_template(sample_broadcast_service, BROADCAST_TYPE)

    # --- Not to be picked up (all in 2023) ---
    create_broadcast_message(
        # Not finished
        t,
        created_at=datetime(2023, 10, 10, 12, 0, 0),
        starts_at=datetime.now(),
        status=BroadcastStatusType.BROADCASTING,
    )
    create_broadcast_message(
        # Completed, but already actioned
        t,
        created_at=datetime(2023, 10, 12, 12, 0, 0),
        starts_at=datetime.now(),
        status=BroadcastStatusType.COMPLETED,
        finished_govuk_acknowledged=True,
    )
    create_broadcast_message(
        # Broadcasting and expired, but already actioned
        t,
        created_at=datetime(2023, 10, 11, 12, 0, 0),
        starts_at=datetime.now(),
        finishes_at=datetime(2023, 10, 11, 13, 0, 0),
        status=BroadcastStatusType.BROADCASTING,
        finished_govuk_acknowledged=True,
    )
    create_broadcast_message(
        # Cancelled: never picked up by this job, as cancelling already triggers its own
        # GOV.UK publish. Included here to prove it is excluded even when unacknowledged
        # and cancelled long ago.
        t,
        created_at=datetime(2023, 10, 12, 12, 0, 0),
        cancelled_at=datetime(2023, 10, 12, 12, 30, 0),
        starts_at=datetime.now(),
        status=BroadcastStatusType.CANCELLED,
    )

    # --- Should be picked up (all in 2024) ---

    create_broadcast_message(
        # Completed, should be picked up
        t,
        created_at=datetime(2024, 10, 12, 12, 0, 0),
        starts_at=datetime.now(),
        status=BroadcastStatusType.COMPLETED,
    )
    create_broadcast_message(
        # Broadcasting and expired, should be picked up
        t,
        created_at=datetime(2024, 10, 11, 12, 0, 0),
        starts_at=datetime.now(),
        finishes_at=datetime(2024, 10, 11, 13, 0, 0),
        status=BroadcastStatusType.BROADCASTING,
    )

    outstanding_action_broadcast_messages = dao_get_all_finished_broadcast_messages_with_outstanding_actions()

    assert len(outstanding_action_broadcast_messages) == 2

    # All ones to *not* pickup are in 2023
    assert not any([x.created_at < datetime(2024, 1, 1, 0, 0) for x in outstanding_action_broadcast_messages])
    assert not any([x.finished_govuk_acknowledged for x in outstanding_action_broadcast_messages])
    # Cancelled alerts are never picked up by this job
    assert not any([x.status == BroadcastStatusType.CANCELLED for x in outstanding_action_broadcast_messages])


@freeze_time("2024-12-12 12:12:12")
def test_dao_never_picks_up_cancelled_broadcast_messages(sample_broadcast_service):
    t = create_template(sample_broadcast_service, BROADCAST_TYPE)

    now = datetime(2024, 12, 12, 12, 12, 12)

    create_broadcast_message(
        # Cancelled just now
        t,
        created_at=now - timedelta(hours=1),
        cancelled_at=now - timedelta(minutes=2),
        starts_at=now - timedelta(hours=1),
        status=BroadcastStatusType.CANCELLED,
    )
    create_broadcast_message(
        # Cancelled a long time ago, still unacknowledged
        t,
        created_at=now - timedelta(hours=1),
        cancelled_at=now - timedelta(hours=1),
        starts_at=now - timedelta(hours=1),
        status=BroadcastStatusType.CANCELLED,
    )

    outstanding_action_broadcast_messages = dao_get_all_finished_broadcast_messages_with_outstanding_actions()

    assert len(outstanding_action_broadcast_messages) == 0


@freeze_time("2024-12-12 12:12:12")
def test_dao_get_only_relevant_broadcast_messages_with_outstanding_actions(sample_broadcast_service):
    # Asserts that not all broadcast messages are picked up and acknowledged. For example, broadcast
    # messages that have been rejected do not need to be acknowledged as they have not been & will not be
    # published on gov.uk/alerts.

    t = create_template(sample_broadcast_service, BROADCAST_TYPE)

    # --- Not to be picked up (would not be published as have pre-broadcast status) ---
    create_broadcast_message(
        # Pending approval
        t,
        created_at=datetime(2023, 10, 10, 12, 0, 0),
        starts_at=datetime.now(),
        status=BroadcastStatusType.PENDING_APPROVAL,
    )
    create_broadcast_message(
        # Rejected
        t,
        created_at=datetime(2023, 10, 10, 12, 0, 5),
        starts_at=datetime.now(),
        status=BroadcastStatusType.REJECTED,
    )

    # --- Should be picked up (naturally finished, no other publish trigger) ---
    create_broadcast_message(
        # Completed, should be picked up
        t,
        created_at=datetime(2024, 10, 12, 12, 0, 0),
        starts_at=datetime.now(),
        status=BroadcastStatusType.COMPLETED,
    )
    create_broadcast_message(
        # Broadcasting and expired, should be picked up
        t,
        created_at=datetime(2024, 10, 11, 12, 0, 0),
        starts_at=datetime.now(),
        finishes_at=datetime(2024, 10, 11, 13, 0, 0),
        status=BroadcastStatusType.BROADCASTING,
    )

    outstanding_action_broadcast_messages = dao_get_all_finished_broadcast_messages_with_outstanding_actions()

    assert len(outstanding_action_broadcast_messages) == 2

    # All ones to *not* pickup have pre-broadcast status
    assert not any(
        [x.status in BroadcastStatusType.PRE_BROADCAST_STATUSES for x in outstanding_action_broadcast_messages]
    )
    assert not any([x.finished_govuk_acknowledged for x in outstanding_action_broadcast_messages])


@freeze_time("2024-12-12 12:12:12")
def test_dao_get_only_broadcast_messages_with_outstanding_actions_from_live_services(
    sample_broadcast_service, sample_training_service
):
    # Asserts that only broadcast messages created within services that aren't live
    # are not picked up, because they do not need to be acknowledged as they are not published on gov.uk/alerts.

    # Creates template within live service
    t = create_template(sample_broadcast_service, BROADCAST_TYPE)

    # Creates template within training service
    t_2 = create_template(sample_training_service, BROADCAST_TYPE)

    # --- Not to be picked up (not in a live service) ---
    create_broadcast_message(
        # Not finished
        t_2,
        created_at=datetime(2023, 10, 10, 12, 0, 0),
        starts_at=datetime.now(),
        status=BroadcastStatusType.BROADCASTING,
    )
    create_broadcast_message(
        # Not finished
        t_2,
        created_at=datetime(2023, 10, 10, 12, 0, 0),
        starts_at=datetime.now(),
        status=BroadcastStatusType.BROADCASTING,
    )
    create_broadcast_message(
        # Not finished
        t_2,
        created_at=datetime(2023, 10, 10, 12, 0, 0),
        starts_at=datetime.now(),
        status=BroadcastStatusType.BROADCASTING,
    )

    # --- Should be picked up ---
    create_broadcast_message(
        # Broadcasting and expired, should be picked up
        t,
        created_at=datetime(2024, 10, 11, 12, 0, 0),
        starts_at=datetime.now(),
        finishes_at=datetime(2024, 10, 11, 13, 0, 0),
        status=BroadcastStatusType.BROADCASTING,
    )
    create_broadcast_message(
        # Completed, should be picked up
        t,
        created_at=datetime(2024, 10, 12, 12, 0, 0),
        starts_at=datetime.now(),
        status=BroadcastStatusType.COMPLETED,
    )

    outstanding_action_broadcast_messages = dao_get_all_finished_broadcast_messages_with_outstanding_actions()

    assert len(outstanding_action_broadcast_messages) == 2

    # All ones to *not* pickup are not in live services
    assert not any([x.service.restricted for x in outstanding_action_broadcast_messages])
    assert not any([x.finished_govuk_acknowledged for x in outstanding_action_broadcast_messages])


def test_dao_purge_old_broadcast_messages(sample_broadcast_service):
    t = create_template(sample_broadcast_service, BROADCAST_TYPE)

    baseline_message_count = len(dao_get_all_pre_broadcast_messages())

    broadcast_messages = [
        create_broadcast_message(
            t,
            created_at=datetime(2023, 10, 8, 12, 0, 0),
            starts_at=datetime.now(),
            status=BroadcastStatusType.PENDING_APPROVAL,
        ),
        create_broadcast_message(
            t,
            created_at=datetime(2023, 12, 9, 12, 0, 0),
            starts_at=datetime.now(),
            status=BroadcastStatusType.PENDING_APPROVAL,
        ),
        create_broadcast_message(
            t,
            created_at=datetime(2024, 1, 10, 12, 0, 0),
            starts_at=datetime.now(),
            status=BroadcastStatusType.PENDING_APPROVAL,
        ),
        create_broadcast_message(
            t,
            created_at=datetime(2024, 1, 12, 15, 0, 0),
            starts_at=datetime.now(),
            status=BroadcastStatusType.PENDING_APPROVAL,
        ),
        create_broadcast_message(
            t,
            created_at=datetime(2024, 1, 13, 9, 0, 0),
            starts_at=datetime.now(),
            status=BroadcastStatusType.PENDING_APPROVAL,
        ),
    ]

    test_message_count = len(dao_get_all_pre_broadcast_messages())
    assert test_message_count == baseline_message_count + 5

    # purge all messages older than the two most recent
    older_than = (datetime.now() - datetime(2024, 1, 11)).days

    messages_purged_count = dao_purge_old_broadcast_messages(str(sample_broadcast_service.id), older_than)
    remaining_messages = dao_get_all_pre_broadcast_messages()

    assert messages_purged_count["msgs"] == test_message_count - len(remaining_messages)
    assert messages_purged_count["events"] == 0  # no events yet for pre-broadcast messages

    # expect that the first 3 of our test messages have been purged
    expected_remaining_messages_ids = [str(broadcast_messages[3].id), str(broadcast_messages[4].id)]

    # To get ID, we need to cast the first element of the row tuple to a string
    # [
    #     (UUID('d8946a4e-f7a2-4c39-9187-e15f328590d3'), datetime.datetime(2024, 1, 12, 9, 0), ... ),
    #     (UUID('03cf5d86-7da2-4300-b3cc-ed92612e8cfd'), datetime.datetime(2024, 1, 11, 15, 0), ...)
    # ]
    assert str(remaining_messages[0][0]) in expected_remaining_messages_ids
    assert str(remaining_messages[1][0]) in expected_remaining_messages_ids


def test_dao_purge_old_broadcast_messages_and_broadcast_events(sample_broadcast_service):
    t = create_template(sample_broadcast_service, BROADCAST_TYPE)

    baseline_message_count = len(dao_get_all_broadcast_messages())

    broadcast_messages = [
        create_broadcast_message(
            t,
            created_at=datetime(2023, 10, 8, 12, 0, 0),
            starts_at=datetime.now(),
            status=BroadcastStatusType.BROADCASTING,
        ),
        create_broadcast_message(
            t,
            created_at=datetime(2023, 12, 9, 12, 0, 0),
            starts_at=datetime.now(),
            status=BroadcastStatusType.CANCELLED,
        ),
        create_broadcast_message(
            t,
            created_at=datetime(2024, 1, 10, 12, 0, 0),
            starts_at=datetime.now(),
            status=BroadcastStatusType.BROADCASTING,
        ),
        create_broadcast_message(
            t,
            created_at=datetime(2024, 1, 12, 15, 0, 0),
            starts_at=datetime.now(),
            status=BroadcastStatusType.BROADCASTING,
        ),
        create_broadcast_message(
            t,
            created_at=datetime(2024, 1, 13, 9, 0, 0),
            starts_at=datetime.now(),
            status=BroadcastStatusType.BROADCASTING,
        ),
    ]

    for bm in broadcast_messages:
        create_broadcast_event(
            bm,
            sent_at=bm.starts_at + timedelta(minutes=1),
            message_type=BroadcastEventMessageType.ALERT,
            transmitted_content={"body": "Initial content"},
        )
        if bm.status == "cancelled":
            create_broadcast_event(
                bm,
                sent_at=bm.starts_at + timedelta(minutes=2),
                message_type=BroadcastEventMessageType.CANCEL,
                transmitted_finishes_at=bm.starts_at + timedelta(minutes=2),
            )

    test_message_count = len(dao_get_all_broadcast_messages())
    assert test_message_count == baseline_message_count + 5

    # purge all messages older than the two most recent
    older_than = (datetime.now() - datetime(2024, 1, 11)).days

    messages_purged_count = dao_purge_old_broadcast_messages(str(sample_broadcast_service.id), older_than)
    remaining_messages = dao_get_all_broadcast_messages()

    assert messages_purged_count["msgs"] == test_message_count - len(remaining_messages)
    assert messages_purged_count["events"] == 4

    # expect that the first 3 of our test messages have been purged
    expected_remaining_messages_ids = [str(broadcast_messages[3].id), str(broadcast_messages[4].id)]

    assert str(remaining_messages[0][0]) in expected_remaining_messages_ids
    assert str(remaining_messages[1][0]) in expected_remaining_messages_ids


def test_dao_purge_old_broadcastmessages_events_providermessages_and_providermessagenumbers(sample_broadcast_service):
    t = create_template(sample_broadcast_service, BROADCAST_TYPE)

    baseline_message_count = len(dao_get_all_broadcast_messages())

    broadcast_messages = [
        create_broadcast_message(
            t,
            created_at=datetime(2023, 10, 8, 12, 0, 0),
            starts_at=datetime.now(),
            status=BroadcastStatusType.BROADCASTING,
        ),
        create_broadcast_message(
            t,
            created_at=datetime(2023, 10, 15, 12, 0, 0),
            starts_at=datetime.now(),
            status=BroadcastStatusType.CANCELLED,
        ),
        create_broadcast_message(
            t,
            created_at=datetime(2023, 12, 9, 12, 0, 0),
            starts_at=datetime.now(),
            status=BroadcastStatusType.CANCELLED,
        ),
        create_broadcast_message(
            t,
            created_at=datetime(2024, 1, 10, 12, 0, 0),
            starts_at=datetime.now(),
            status=BroadcastStatusType.BROADCASTING,
        ),
        create_broadcast_message(
            t,
            created_at=datetime(2024, 1, 12, 15, 0, 0),
            starts_at=datetime.now(),
            status=BroadcastStatusType.BROADCASTING,
        ),
        create_broadcast_message(
            t,
            created_at=datetime(2024, 1, 13, 9, 0, 0),
            starts_at=datetime.now(),
            status=BroadcastStatusType.BROADCASTING,
        ),
    ]

    for bm in broadcast_messages:
        be1 = create_broadcast_event(
            bm,
            sent_at=bm.starts_at + timedelta(minutes=1),
            message_type=BroadcastEventMessageType.ALERT,
            transmitted_content={"body": "Initial content"},
        )
        create_broadcast_provider_message_test(be1, "ee", status="returned-ack")
        create_broadcast_provider_message_test(be1, "vodafone", status="returned-ack")
        if bm.status == "cancelled":
            be2 = create_broadcast_event(
                bm,
                sent_at=bm.starts_at + timedelta(minutes=2),
                message_type=BroadcastEventMessageType.CANCEL,
                transmitted_finishes_at=bm.starts_at + timedelta(minutes=2),
            )
            create_broadcast_provider_message_test(be2, "ee", status="returned-ack")
            create_broadcast_provider_message_test(be2, "vodafone", status="returned-ack")

    test_message_count = len(dao_get_all_broadcast_messages())
    assert test_message_count == baseline_message_count + 6

    # purge all messages older than the two most recent
    older_than = (datetime.now() - datetime(2024, 1, 11)).days

    purged_count = dao_purge_old_broadcast_messages(str(sample_broadcast_service.id), older_than)
    remaining_messages = dao_get_all_broadcast_messages()

    assert purged_count["msgs"] == test_message_count - len(remaining_messages)
    assert purged_count["events"] == 6
    assert purged_count["provider_msgs"] == 12
    assert purged_count["msg_numbers"] == 6

    # expect that the first 3 of our test messages have been purged
    expected_remaining_messages_ids = [str(broadcast_messages[4].id), str(broadcast_messages[5].id)]

    assert str(remaining_messages[0][0]) in expected_remaining_messages_ids
    assert str(remaining_messages[1][0]) in expected_remaining_messages_ids


def test_dao_get_broadcast_message_by_id_and_service_id_with_user(sample_broadcast_service, sample_user):
    template_1 = create_template(sample_broadcast_service, "broadcast")
    message = create_broadcast_message(
        template_1,
        stubbed=False,
        status="broadcasting",
        starts_at=datetime(2021, 6, 20, 12, 0, 0),
    )
    broadcast_message = dao_get_broadcast_message_by_id_and_service_id_with_user(
        message.id, sample_broadcast_service.id
    )
    assert isinstance(broadcast_message[0], BroadcastMessage)
    assert broadcast_message[1] == sample_user.name
    assert broadcast_message[2:5] == (None, None, None)


def test_dao_get_broadcast_messages_for_service_with_user(
    sample_broadcast_service, sample_user, sample_broadcast_service_3, sample_user_2
):
    template_1 = create_template(sample_broadcast_service, "broadcast")
    create_broadcast_message(
        template_1,
        stubbed=False,
        status="broadcasting",
        starts_at=datetime(2021, 6, 20, 12, 0, 0),
    )
    create_broadcast_message(
        service=sample_broadcast_service_3,
        content="test",
        stubbed=False,
        status="broadcasting",
        starts_at=datetime(2021, 6, 20, 12, 0, 0),
    )
    create_broadcast_message(
        service=sample_broadcast_service_3,
        content="test",
        stubbed=False,
        status="broadcasting",
        starts_at=datetime(2021, 6, 20, 12, 0, 0),
    )
    broadcast_messages_service_1 = dao_get_broadcast_messages_for_service_with_user(sample_broadcast_service.id)
    broadcast_messages_service_2 = dao_get_broadcast_messages_for_service_with_user(sample_broadcast_service_3.id)

    assert len(broadcast_messages_service_1) == 1
    assert len(broadcast_messages_service_2) == 2
    assert isinstance(broadcast_messages_service_1[0][0], BroadcastMessage)
    assert isinstance(broadcast_messages_service_2[0][0], BroadcastMessage)
    assert isinstance(broadcast_messages_service_2[1][0], BroadcastMessage)
    assert broadcast_messages_service_1[0][1] == sample_user.name
    assert broadcast_messages_service_2[1][1] == sample_user_2.name
    assert broadcast_messages_service_2[0][2:5] == (None, None, None)


@freeze_time("2025-06-20 12:00:00")
def test_dao_get_public_messages_older_than(
    sample_broadcast_service, sample_broadcast_service_2, sample_broadcast_service_3
):
    template_severe = create_template(sample_broadcast_service, BROADCAST_TYPE)
    template_government = create_template(sample_broadcast_service_2, BROADCAST_TYPE)
    template_operator = create_template(sample_broadcast_service_3, BROADCAST_TYPE)

    _ = create_broadcast_message(template_severe, starts_at=datetime(2025, 6, 15, 12, 0, 0), status="completed")
    _ = create_broadcast_message(template_government, starts_at=datetime(2025, 6, 15, 14, 0, 0), status="completed")
    _ = create_broadcast_message(
        template_operator, starts_at=datetime(2025, 6, 15, 16, 0, 0), status="completed"
    )  # excluded: operator channel not public
    _ = create_broadcast_message(template_severe, starts_at=datetime(2025, 6, 16, 10, 0, 0), status="completed")
    _ = create_broadcast_message(
        template_operator, starts_at=datetime(2025, 6, 16, 22, 0, 0), status="completed"
    )  # excluded: operator channel not public
    _ = create_broadcast_message(
        template_government, starts_at=datetime(2025, 6, 18, 12, 0, 0), status="completed"
    )  # excluded: not old enough
    _ = create_broadcast_message(
        template_severe, starts_at=datetime(2025, 6, 19, 12, 0, 0), status="completed"
    )  # excluded: not old enough

    broadcast_messages = dao_get_public_messages_older_than(None, 3)
    assert len(broadcast_messages) == 3


def test_dao_delete_records_for_broadcast(sample_broadcast_service, sample_broadcast_service_2):
    template_severe = create_template(sample_broadcast_service, BROADCAST_TYPE)
    bm1 = create_broadcast_message(template_severe, starts_at=datetime(2025, 6, 15, 12, 0, 0), status="completed")
    be1 = create_broadcast_event(
        bm1,
        sent_at=bm1.starts_at + timedelta(hours=1),
        message_type=BroadcastEventMessageType.ALERT,
        transmitted_content={"body": "Some content"},
    )
    _ = create_broadcast_provider_message(be1, "ee")
    _ = create_broadcast_provider_message(be1, "o2")

    template_government = create_template(sample_broadcast_service_2, BROADCAST_TYPE)
    bm2 = create_broadcast_message(template_government, starts_at=datetime(2025, 6, 16, 12, 0, 0), status="completed")
    be2 = create_broadcast_event(
        bm2,
        sent_at=bm2.starts_at + timedelta(hours=2),
        message_type=BroadcastEventMessageType.ALERT,
        transmitted_content={"body": "Some content"},
    )
    _ = create_broadcast_provider_message(be2, "ee")
    _ = create_broadcast_provider_message(be2, "o2")
    _ = create_broadcast_provider_message(be2, "three")
    _ = create_broadcast_provider_message(be2, "vodafone")

    counter = dao_delete_records_for_broadcast(bm1.id)

    assert counter["msgs"] == 1
    assert counter["events"] == 1
    assert counter["provider_msgs"] == 2

    counter = dao_delete_records_for_broadcast(bm2.id)

    assert counter["msgs"] == 1
    assert counter["events"] == 1
    assert counter["provider_msgs"] == 4
    assert counter["msg_numbers"] == 1


def test_dao_get_broadcast_provider_messages_for_event(sample_broadcast_service):
    template = create_template(sample_broadcast_service, BROADCAST_TYPE)
    broadcast_message = create_broadcast_message(template, status=BroadcastStatusType.BROADCASTING)

    event_1 = create_broadcast_event(broadcast_message)
    event_2 = create_broadcast_event(broadcast_message)

    pm_ee = create_broadcast_provider_message(event_1, "ee")
    pm_vodafone = create_broadcast_provider_message(event_1, "vodafone")
    create_broadcast_provider_message(event_2, "o2")

    results = dao_get_broadcast_provider_messages_for_event(event_1.id)

    result_ids = {r.id for r in results}
    assert result_ids == {pm_ee.id, pm_vodafone.id}
