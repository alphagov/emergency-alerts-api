import inspect
import json
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone

import boto3
from emergency_alerts_utils.clients.zendesk.zendesk_client import (
    EASSupportTicket,
)
from emergency_alerts_utils.template import BroadcastMessageTemplate
from emergency_alerts_utils.xml.common import SENDER
from flask import current_app
from jinja2 import Environment, FileSystemLoader

from app import zendesk_client
from app.clients.email_client import EmailClient
from app.dao.broadcast_message_dao import (
    dao_delete_records_for_broadcast,
    dao_get_public_messages_older_than,
    dao_purge_old_broadcast_messages,
)
from app.dao.dao_utils import dao_save_object
from app.email_map import map_jpeg
from app.errors import InvalidRequest
from app.models import (
    BroadcastEvent,
    BroadcastEventMessageType,
    BroadcastMessage,
    BroadcastStatusType,
)
from app.tasks.broadcast_message_tasks import send_broadcast_event


def update_broadcast_message_status(
    broadcast_message, new_status, updating_user=None, api_key_id=None, rejection_reason=None
):
    _validate_broadcast_update(broadcast_message, new_status, updating_user)

    if new_status == BroadcastStatusType.BROADCASTING:
        broadcast_message.approved_at = datetime.now(timezone.utc)
        broadcast_message.approved_by = updating_user

    if new_status == BroadcastStatusType.CANCELLED:
        broadcast_message.cancelled_at = datetime.now(timezone.utc)
        broadcast_message.cancelled_by = updating_user
        broadcast_message.cancelled_by_api_key_id = api_key_id

    if new_status == BroadcastStatusType.REJECTED:
        broadcast_message.rejected_at = datetime.now(timezone.utc)
        broadcast_message.rejected_by = updating_user
        broadcast_message.rejection_reason = rejection_reason
        broadcast_message.rejected_by_api_key_id = api_key_id

    if new_status == BroadcastStatusType.PENDING_APPROVAL:
        # Check here to see if same user was creator
        broadcast_message.submitted_at = datetime.now(timezone.utc)
        broadcast_message.submitted_by = updating_user

    current_app.logger.info(
        f"broadcast_message {broadcast_message.id} moving from {broadcast_message.status} to {new_status}"
    )
    broadcast_message.status = new_status

    dao_save_object(broadcast_message)

    if new_status in {BroadcastStatusType.BROADCASTING, BroadcastStatusType.CANCELLED}:
        _create_broadcast_event(broadcast_message)


def _validate_broadcast_update(broadcast_message, new_status, updating_user):
    if new_status not in BroadcastStatusType.ALLOWED_STATUS_TRANSITIONS[broadcast_message.status]:
        raise InvalidRequest(
            f"Cannot move broadcast_message {broadcast_message.id} from {broadcast_message.status} to {new_status}",
            status_code=400,
        )

    if new_status == BroadcastStatusType.BROADCASTING:
        # training mode services can approve their own broadcasts
        if updating_user == broadcast_message.submitted_by and not broadcast_message.service.restricted:
            raise InvalidRequest(
                "You cannot approve an alert that you submitted for approval.",
                status_code=400,
            )
        elif len(broadcast_message.areas["simple_polygons"]) == 0:
            raise InvalidRequest(
                f"broadcast_message {broadcast_message.id} has no selected areas and so cannot be broadcasted.",
                status_code=400,
            )


# TODO: Unused - do we want alerting at this level in addition to infrastructure?
def _create_p1_zendesk_alert(broadcast_message: BroadcastMessage):
    if not current_app.is_prod:
        current_app.logger.info("Skip sending Zendesk as this is not production")
        return

    if broadcast_message.status != BroadcastStatusType.BROADCASTING:
        return

    if broadcast_message.stubbed:
        return

    area_names = ", ".join(broadcast_message.areas.get("names", []))

    message = inspect.cleandoc(f"""
        Alert Sent: {str(broadcast_message.id)}

        Sent to {area_names}.

        Content starts "{broadcast_message.content[:100]}".
    """)

    ticket = EASSupportTicket(
        subject="Live alert sent",
        message=message,
        ticket_type=EASSupportTicket.TYPE_INCIDENT,
        technical_ticket=True,
        org_id=current_app.config["BROADCAST_ORGANISATION_ID"],
        org_type="central",
        service_id=str(broadcast_message.service_id),
        p1=True,
    )
    zendesk_client.send_ticket_to_zendesk(ticket)


def _create_broadcast_event(broadcast_message):
    """
    If the service is live and the broadcast message is not stubbed, creates a broadcast event, stores it in the
    database, and triggers the task to send the CAP XML off.
    """
    service = broadcast_message.service
    # `content` is stored in the DB as raw text, so it needs to be sanitised before being used in a BroadcastEvent
    # Previously done during alert creation; that logic has now been moved here
    content = str(BroadcastMessageTemplate.from_content(broadcast_message.content))

    if not broadcast_message.stubbed and not service.restricted:
        msg_types = {
            BroadcastStatusType.BROADCASTING: BroadcastEventMessageType.ALERT,
            BroadcastStatusType.CANCELLED: BroadcastEventMessageType.CANCEL,
        }
        event = BroadcastEvent(
            service=service,
            broadcast_message=broadcast_message,
            message_type=msg_types[broadcast_message.status],
            transmitted_content={"body": content},
            transmitted_areas=broadcast_message.areas,
            transmitted_sender=SENDER,
            # TODO: Should this be set to now? Or the original starts_at?
            transmitted_starts_at=broadcast_message.starts_at,
            transmitted_finishes_at=broadcast_message.finishes_at,
        )
        dao_save_object(event)
        broadcast_task = send_broadcast_event.send(broadcast_event_id=str(event.id))
        current_app.logger.info("Enqueued broadcast task: %s", broadcast_task.asdict())
    elif broadcast_message.stubbed != service.restricted:
        # It's possible for a service to create a broadcast in trial mode, and then approve it after the
        # service is live (or vice versa). We don't think it's safe to send such broadcasts, as the service
        # has changed since they were created. Log an error instead.
        current_app.logger.error(
            f"Broadcast event not created. Stubbed status of broadcast message was {broadcast_message.stubbed}"
            f' but service was {"in trial mode" if service.restricted else "live"}'
        )


def purge_broadcast_messages(service_id=None, older_than=365):
    result_message = (
        "Purged {0} ({1}) BroadcastMessage items, {2} BroadcastEvent items "
        "and {3} S3 objects, created more than {4} days ago"
    )

    try:
        bucket = current_app.config["GOVUK_ALERTS_S3_BUCKET_NAME"]
        s3 = boto3.client("s3")
        counter = Counter()
        messages = _generate_s3_keys(dao_get_public_messages_older_than(service_id, older_than))

        current_app.logger.info(
            "purge_broadcast_messages",
            extra={
                "python_module": __name__,
                "service_id": service_id if service_id else "all services",
                "bucket": bucket,
                "older_than": older_than,
                "messages": messages,
            },
        )

        if messages:
            for message in messages:
                # delete S3 objects associated with the key
                objects_response = s3.list_objects_v2(Bucket=bucket, Prefix=f"alerts/{message[1]}")
                capxml_response = s3.list_objects_v2(Bucket=bucket, Prefix=f"alerts/cap-xml/{message[1]}")
                all_objects = objects_response.get("Contents", []) + capxml_response.get("Contents", [])
                objects = [{"Key": v["Key"]} for v in all_objects]

                if objects:
                    # The pattern 1-apr-2026 matches:
                    # - 1-apr-2026 (exact key)
                    # - 1-apr-2026.cy (the Welsh version)
                    # - alerts/cap-xml/1-apr-2026-20260401140329.cap.xml (its cap file)
                    # - But not 1-apr-2026-2 or alerts/cap-xml/1-apr-2026-2-20260401140454.cap.xml
                    # And for key 1-apr-2026-2:
                    # - 1-apr-2026-2 (exact key)
                    # - 1-apr-2026-2.cy (the Welsh version)
                    # - alerts/cap-xml/1-apr-2026-2-20260401140454.cap.xml (its cap file)
                    # - But not alerts/cap-xml/1-apr-2026-20260401140329.cap.xml
                    base = re.escape("alerts/" + message[1])
                    capxml_base = re.escape("alerts/cap-xml/" + message[1])
                    pattern = re.compile(rf"^(?:{base}(\.cy)?|{capxml_base}-\d{{14}}\.cap\.xml)$")
                    matches = [obj for obj in objects if pattern.match(obj["Key"])]

                    current_app.logger.info("objects to be deleted on this iteration", extra={"matches": matches})

                    if len(matches) > 0:
                        s3_result = s3.delete_objects(Bucket=bucket, Delete={"Objects": matches})
                        counter["s3_objects"] += len(s3_result.get("Deleted", []))

                        errors = s3_result.get("Errors", [])
                        if errors:
                            current_app.logger.info(
                                "s3 deletion errors",
                                extra={
                                    "errors": errors,
                                    "bucket": bucket,
                                    "prefix": f"alerts/{message[1]}",
                                },
                            )
                            counter["s3_deletion_errors"] += len(s3_result.get("Errors", []))
                    else:
                        current_app.logger.info("Iteration had no matches, skipping")

                # delete database records associated with this message
                counter += dao_delete_records_for_broadcast(message[0])

            current_app.logger.info(
                result_message.format(
                    counter["msgs"],
                    service_id if service_id else "all services",
                    counter["events"],
                    counter["s3_objects"],
                    older_than,
                )
            )

    except Exception:
        current_app.logger.exception("Could not purge broadcast messages")

    # Also remove alerts not broadcast (rejected, draft, etc)
    non_public_messages_purged = dao_purge_old_broadcast_messages(service_id, older_than)
    current_app.logger.info("Additional purged items: %s", non_public_messages_purged)


def _generate_s3_keys(messages):
    # create a new list of tuples (id, prefix) where the prefix is generated
    # from the starts_at date, and takes the form
    # 2-jun-2025
    # 2-jun-2025-2
    # 2-jun-2025-3 etc for multiple messages with the same starts_at date
    date_counts = defaultdict(int)
    result = []
    for msg_id, timestamp in messages:
        base_prefix = timestamp.strftime("%d-%b-%Y").lower()
        count = date_counts[base_prefix]
        prefix = base_prefix if count == 0 else f"{base_prefix}-{count + 1}"
        date_counts[base_prefix] += 1
        result.append((msg_id, prefix))
    return result


def send_alert_summary_email(broadcast_message, data):
    service = broadcast_message.service
    alert_notification_addresses = service.alert_notification_addresses
    bcc_addresses = [se.email_address for se in alert_notification_addresses]
    subject = f"{service.name} advance notice of broadcast"
    text_body, html_body = _build_alert_summary_email_bodies(
        {
            "broadcast_message": broadcast_message,
            "data": data,
            "env": current_app.config["ENVIRONMENT"],
        }
    )
    attachments = _build_alert_summary_email_attachments(data)

    wkt = data.get("wkt")
    jpeg_bytes = _wkt_to_map_jpeg(wkt)

    client = EmailClient()
    response = client.send_email(
        subject=subject,
        bcc_addresses=bcc_addresses,
        text_body=text_body,
        html_body=html_body,
        attachments=attachments,
        image=jpeg_bytes,
    )
    return response


def _build_alert_summary_email_bodies(data):
    env = Environment(loader=FileSystemLoader("app/broadcast_message/email_template"))
    html_body = env.get_template("alert_summary.html").render(data)
    text_body = env.get_template("alert_summary.txt").render(data)

    # Normalize text_body to CRLF and ensure final CRLF
    text_body = text_body.replace("\n", "\r\n")
    if not text_body.endswith("\r\n"):
        text_body += "\r\n"

    return text_body, html_body


def _build_alert_summary_email_attachments(data):
    """
    Generate attachments for a broadcast message summary email.
    """
    geojson = data.get("geojson")
    cap_xml = data.get("cap_xml")
    ibag_xml = data.get("ibag_xml")

    attachments = []

    if geojson:
        attachments.append(("areas.geojson", json.dumps(geojson), "application/geo+json"))
    if cap_xml:
        attachments.append(("areas.cap.xml", cap_xml, "application/xml"))
    if ibag_xml:
        attachments.append(("areas.ibag.xml", ibag_xml, "application/xml"))

    return attachments


def _wkt_to_map_jpeg(wkt_text):
    """The alert summary email's map (areas.jpg), or None if there are no areas or the map
    can't be drawn: the email still goes, without it."""
    if not wkt_text:
        return None
    bucket = current_app.config.get("MINISCALE_MAP_S3_BUCKET_NAME")
    if not bucket:
        current_app.logger.error("MINISCALE_MAP_S3_BUCKET_NAME not set in config")
        return None
    started = time.perf_counter()
    try:
        jpeg, info = map_jpeg(wkt_text, bucket)
    except Exception:
        current_app.logger.exception("Couldn't draw the map for the alert summary email")
        return None
    info["seconds"] = round(time.perf_counter() - started, 3)
    current_app.logger.info(f"Drew the map for the alert summary email: {info}")
    return jpeg
