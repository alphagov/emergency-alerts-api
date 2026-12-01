from datetime import datetime, timezone

from dramatiq.threading import Interrupt
from emergency_alerts_utils.tasks import QueueNames, TaskNames
from emergency_alerts_utils.xml.common import HEADLINE
from flask import current_app

from app import cbc_proxy_client, dramatiq
from app.clients.cbc_proxy import CBCProxyRetryableException
from app.dao.broadcast_message_dao import (
    add_broadcast_provider_message_status,
    create_broadcast_provider_message,
    dao_get_broadcast_event_by_id,
    get_earlier_events_for_broadcast_event,
)
from app.models import (
    BROADCAST_PROVIDER_STATUS_ACK,
    BROADCAST_PROVIDER_STATUS_ERR,
    BROADCAST_PROVIDER_STATUS_SENDING,
    BroadcastEvent,
    BroadcastEventMessageType,
    BroadcastProvider,
    BroadcastProviderMessage,
)
from app.tasks.govuk_tasks import publish_govuk_build
from app.tasks.log_ingest_tasks import send_mno_log_upload_request_email_task
from app.utils import format_sequential_number, is_local_host


class BroadcastIntegrityError(Exception):
    pass


def _check_event_is_authorised_to_be_sent(broadcast_event, provider):
    if not broadcast_event.service.active:
        raise BroadcastIntegrityError(
            f"Cannot send broadcast_event {broadcast_event.id} " + f"to provider {provider}: the service is suspended"
        )

    if broadcast_event.service.restricted:
        raise BroadcastIntegrityError(
            f"Cannot send broadcast_event {broadcast_event.id} " + f"to provider {provider}: the service is not live"
        )

    if broadcast_event.broadcast_message.stubbed:
        raise BroadcastIntegrityError(
            f"Cannot send broadcast_event {broadcast_event.id} "
            + f"to provider {provider}: the broadcast message is stubbed"
        )


def _check_event_makes_sense_in_sequence(broadcast_event: BroadcastEvent, provider: str):
    """
    If any previous event hasn't sent yet for that provider, then we shouldn't send the current event. Instead, fail and
    raise a zendesk ticket - so that a notify team member can assess the state of the previous messages, and if
    necessary, can replay the `send_broadcast_provider_message` task if the previous message has now been sent.

    Note: This is called before the new broadcast_provider_message is created.
    """
    current_provider_message: BroadcastProviderMessage | None = broadcast_event.get_provider_message(provider)
    current_provider_status = current_provider_message.get_latest_status_entry() if current_provider_message else None

    # If this is the first time a task is being executed, it won't have a provider message yet
    # If the second time, then there'll should a sending status alongside another one. If it's
    # failed we'll allow the retry.
    if current_provider_status and current_provider_status.status not in {
        BROADCAST_PROVIDER_STATUS_SENDING,
        BROADCAST_PROVIDER_STATUS_ERR,
    }:
        raise BroadcastIntegrityError(
            f"Cannot send broadcast_event {broadcast_event.id} "
            + f"to provider {provider}: "
            + f"It is in status {current_provider_status.status}"
        )

    if broadcast_event.transmitted_finishes_at.replace(tzinfo=timezone.utc) < datetime.now(timezone.utc):
        raise BroadcastIntegrityError(
            f"Cannot send broadcast_event {broadcast_event.id} "
            + f"to provider {provider}: "
            + f"The expiry time of {broadcast_event.transmitted_finishes_at} has already passed"
        )

    # get events sorted from earliest to latest
    events = sorted(broadcast_event.broadcast_message.events, key=lambda x: x.sent_at)

    for prev_event in events:
        if prev_event.id != broadcast_event.id and prev_event.sent_at < broadcast_event.sent_at:
            # get the record from when that event was sent to the same provider
            prev_provider_message: BroadcastProviderMessage | None = prev_event.get_provider_message(provider)

            # the previous message hasn't even got round to running `send_broadcast_provider_message` yet.
            if not prev_provider_message:
                raise BroadcastIntegrityError(
                    f"Cannot send {broadcast_event.id}. Previous event {prev_event.id} "
                    + f"(type {prev_event.message_type}) has no provider_message for provider {provider} yet.\n"
                    + "You must ensure that the other event sends succesfully, then manually kick off this event "
                    + "again by re-running send_broadcast_provider_message for this event and provider."
                )

            # if there's a previous message that has started but not finished sending (whether it fatally errored or is
            # currently retrying)
            prev_provider_message_status = prev_provider_message.get_latest_status_entry()
            if prev_provider_message_status.status != BROADCAST_PROVIDER_STATUS_ACK:
                raise BroadcastIntegrityError(
                    f"Cannot send {broadcast_event.id}. Previous event {prev_event.id} "
                    + f"(type {prev_event.message_type}) has not finished sending to provider {provider} yet.\n"
                    + f'It is currently in status "{prev_provider_message_status.status}".\n'
                    + "You must ensure that the other event sends succesfully, then manually kick off this event "
                    + "again by re-running send_broadcast_provider_message for this event and provider."
                )


@dramatiq.actor(
    actor_name=TaskNames.SEND_BROADCAST_EVENT,
    queue_name=QueueNames.HIGH_PRIORITY,
    allow_retry=True,
)
def send_broadcast_event(broadcast_event_id):
    try:
        broadcast_event = dao_get_broadcast_event_by_id(broadcast_event_id)

        publish_pending, publish_task = publish_govuk_build(broadcast_event_id=broadcast_event_id)
        if publish_task is not None:
            current_app.logger.info(
                "Enqueued publish GOV UK Alerts: %s, %s", publish_pending.serialize(), publish_task.asdict()
            )
        else:
            current_app.logger.info(
                "*Not* queued a publish to GOV UK Alerts, at least one pending task already: %s",
                publish_pending.serialize(),
            )

        providers = broadcast_event.service.get_available_broadcast_providers()
        current_app.logger.info(
            "Send broadcast event",
            extra={
                "broadcast_event_id": broadcast_event_id,
                "message_type": broadcast_event.message_type,
                "providers": "|".join(providers),
                "python_module": __name__,
            },
        )

        for provider in providers:
            send_broadcast_provider_message.send(broadcast_event_id=broadcast_event_id, provider=provider)

    except Exception as e:
        current_app.logger.exception(
            f"Failed to send broadcast (event id {broadcast_event_id})",
            extra={
                "exception_type": type(e).__name__,
                "python_module": __name__,
                "exception": str(e),
            },
        )
        raise


@dramatiq.actor(
    actor_name=TaskNames.SEND_BROADCAST_PROVIDER_MESSAGE,
    queue_name=QueueNames.HIGH_PRIORITY,
    allow_retry=True,
    retry_for={CBCProxyRetryableException, Interrupt},
)
# Note: Adjusting the args? You may need to edit DlqWatcher accordingly
def send_broadcast_provider_message(*, broadcast_event_id, provider):
    if not current_app.config["CBC_PROXY_ENABLED"]:
        current_app.logger.info(
            "CBC Proxy disabled, unable to send broadcast_provider_message",
            extra={
                "broadcast_event_id": broadcast_event_id,
                "cbc_provider": provider,
                "python_module": __name__,
            },
        )
        return

    broadcast_provider_message = None

    try:
        broadcast_event = dao_get_broadcast_event_by_id(broadcast_event_id)

        _check_event_is_authorised_to_be_sent(broadcast_event, provider)
        _check_event_makes_sense_in_sequence(broadcast_event, provider)

        # the broadcast_provider_message may already exist if we retried previously
        broadcast_provider_message = broadcast_event.get_provider_message(provider)
        is_retry = broadcast_provider_message is not None
        if broadcast_provider_message is None:
            broadcast_provider_message = create_broadcast_provider_message(broadcast_event, provider)

        formatted_message_number = None
        if provider == BroadcastProvider.VODAFONE:
            formatted_message_number = format_sequential_number(broadcast_provider_message.message_number)

        current_app.logger.info(
            "Invoking cbc proxy to send broadcast_provider_message",
            extra={
                "broadcast_provider_message_id": broadcast_provider_message.id,
                "broadcast_event_id": broadcast_event_id,
                "provider": provider,
                "message_type": broadcast_event.message_type,
                "is_retry": is_retry,
                "python_module": __name__,
            },
        )

        areas = [{"polygon": polygon} for polygon in broadcast_event.transmitted_areas["simple_polygons"]]

        cbc_proxy_provider_client = cbc_proxy_client.get_proxy(provider)

        if not is_local_host():
            if broadcast_event.message_type == BroadcastEventMessageType.ALERT:
                cbc_proxy_provider_client.create_and_send_broadcast(
                    identifier=str(broadcast_event.id),
                    message_number=formatted_message_number,
                    headline=HEADLINE,
                    description=broadcast_event.transmitted_content["body"],
                    areas=areas,
                    sent=broadcast_event.sent_at_as_cap_datetime_string,
                    expires=broadcast_event.transmitted_finishes_at_as_cap_datetime_string,
                    channel=broadcast_event.service.broadcast_channel,
                )
            elif broadcast_event.message_type == BroadcastEventMessageType.UPDATE:
                cbc_proxy_provider_client.update_and_send_broadcast(
                    identifier=str(broadcast_event.id),
                    message_number=formatted_message_number,
                    headline=HEADLINE,
                    description=broadcast_event.transmitted_content["body"],
                    areas=areas,
                    previous_events=get_earlier_events_for_broadcast_event(broadcast_event.id),
                    sent=broadcast_event.sent_at_as_cap_datetime_string,
                    expires=broadcast_event.transmitted_finishes_at_as_cap_datetime_string,
                    # We think an alert update should always go out on the same channel that created the alert
                    # We recognise there is a small risk with this code here that if the services channel was
                    # changed between an alert being sent out and then updated, then something might go wrong
                    # but we are relying on service channels changing almost never, and not mid incident
                    # We may consider in the future, changing this such that we store the channel a broadcast was
                    # sent on on the broadcast message itself and pick the value from there instead of the service
                    channel=broadcast_event.service.broadcast_channel,
                )
            elif broadcast_event.message_type == BroadcastEventMessageType.CANCEL:
                cbc_proxy_provider_client.cancel_broadcast(
                    identifier=str(broadcast_event.id),
                    message_number=formatted_message_number,
                    previous_events=get_earlier_events_for_broadcast_event(broadcast_event.id),
                    sent=broadcast_event.sent_at_as_cap_datetime_string,
                )

        add_broadcast_provider_message_status(broadcast_provider_message, status=BROADCAST_PROVIDER_STATUS_ACK)
        if not is_local_host() and broadcast_event.message_type == BroadcastEventMessageType.ALERT:
            send_mno_log_upload_request_email_task.send(
                broadcast_event_id=str(broadcast_event_id),
                provider_message_id=str(broadcast_provider_message.id),
            )
    except (Exception, Interrupt) as e:
        # Interrupt is from Dramatiq, and does not inherit from Exception

        exception_detail = getattr(e, "message", repr(e))

        current_app.logger.exception(
            f"Failed to send provider message (event {broadcast_event_id}, provider {provider})",
            extra={
                "python_module": __name__,
                "exception": exception_detail,
            },
        )

        if broadcast_provider_message is not None:
            add_broadcast_provider_message_status(
                broadcast_provider_message,
                status=BROADCAST_PROVIDER_STATUS_ERR,
                error_detail={"exception": exception_detail},
            )

        raise


@dramatiq.actor(actor_name=TaskNames.TRIGGER_LINK_TEST, queue_name=QueueNames.BROADCASTS)
def trigger_link_test(provider):
    current_app.logger.info("trigger_link_test", extra={"python_module": __name__, "target_provider": provider})
    cbc_proxy_client.get_proxy(provider).send_link_test()


@dramatiq.actor(actor_name=TaskNames.TRIGGER_LINK_TEST_PRIMARY_TO_A, queue_name=QueueNames.BROADCASTS)
def trigger_link_test_primary_to_A(provider):
    current_app.logger.info(
        "trigger_link_test_primary_to_A", extra={"python_module": __name__, "target_provider": provider}
    )
    cbc_proxy_client.get_proxy(provider).send_link_test_primary_to_A()


@dramatiq.actor(actor_name=TaskNames.TRIGGER_LINK_TEST_PRIMARY_TO_B, queue_name=QueueNames.BROADCASTS)
def trigger_link_test_primary_to_B(provider):
    current_app.logger.info(
        "trigger_link_test_primary_to_B", extra={"python_module": __name__, "target_provider": provider}
    )
    cbc_proxy_client.get_proxy(provider).send_link_test_primary_to_B()


@dramatiq.actor(actor_name=TaskNames.TRIGGER_LINK_TEST_SECONDARY_TO_A, queue_name=QueueNames.BROADCASTS)
def trigger_link_test_secondary_to_A(provider):
    current_app.logger.info(
        "trigger_link_test_secondary_to_A", extra={"python_module": __name__, "target_provider": provider}
    )
    cbc_proxy_client.get_proxy(provider).send_link_test_secondary_to_A()


@dramatiq.actor(actor_name=TaskNames.TRIGGER_LINK_TEST_SECONDARY_TO_B, queue_name=QueueNames.BROADCASTS)
def trigger_link_test_secondary_to_B(provider):
    current_app.logger.info(
        "trigger_link_test_secondary_to_B", extra={"python_module": __name__, "target_provider": provider}
    )
    cbc_proxy_client.get_proxy(provider).send_link_test_secondary_to_B()
