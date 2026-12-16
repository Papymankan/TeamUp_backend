import logging

from django.db import DatabaseError, IntegrityError, transaction

from .models import Notification


logger = logging.getLogger(__name__)


def create_notification(
    *,
    recipient,
    title,
    message,
    event_type,
    action,
    dedupe_key,
):
    try:
        with transaction.atomic():
            notification, created = Notification.objects.get_or_create(
                dedupe_key=dedupe_key,
                defaults={
                    "recipient": recipient,
                    "organization": getattr(recipient, "organization", None),
                    "title": title,
                    "message": message,
                    "event_type": event_type,
                    "action": action,
                },
            )
            return notification
    except IntegrityError:
        logger.warning(
            "Duplicate notification prevented dedupe_key=%s",
            dedupe_key,
        )
        return Notification.objects.filter(dedupe_key=dedupe_key).first()
    except DatabaseError as error:
        logger.error(
            "Notification creation failed dedupe_key=%s error_type=%s",
            dedupe_key,
            type(error).__name__,
            exc_info=True,
        )
        return None
