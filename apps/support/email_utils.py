import logging
from smtplib import SMTPException

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string

from apps.users.models import User

from .models import SupportTicket, SupportTicketMessage


logger = logging.getLogger(__name__)

TICKET_CREATED = "created"
STAFF_REPLIED = "staff_replied"
MEMBER_REPLIED = "member_replied"
TICKET_RESOLVED = "resolved"


def _eligible_support_users(organization_id, ticket_type_id):
    return User.objects.filter(
        role=User.Role.ORGANIZATION_SUPPORT,
        organization_id=organization_id,
        is_active=True,
        email_verified=True,
        approval_status=User.ApprovalStatus.APPROVED,
        moderation_status=User.ModerationStatus.ACTIVE,
        support_specializations__ticket_type_id=ticket_type_id,
    ).order_by("pk")


def _eligible_member(ticket):
    user = ticket.created_by
    if (
        user.role == User.Role.MEMBER
        and user.organization_id == ticket.organization_id
        and user.is_active
        and user.email_verified
        and user.approval_status == User.ApprovalStatus.APPROVED
        and user.moderation_status == User.ModerationStatus.ACTIVE
    ):
        return user
    return None


def send_ticket_notification(ticket_id, notification_type, message_id=None):
    try:
        ticket = SupportTicket.objects.select_related(
            "organization",
            "created_by",
            "assigned_to",
        ).get(pk=ticket_id)
    except SupportTicket.DoesNotExist:
        logger.warning(
            "Support ticket email skipped ticket_id=%s (ticket no longer exists).",
            ticket_id,
        )
        return False

    message_text = ticket.description
    if message_id is not None:
        message = (
            SupportTicketMessage.objects.filter(
                pk=message_id,
                ticket_id=ticket.pk,
            )
            .values_list("message", flat=True)
            .first()
        )
        if message is None:
            logger.warning(
                "Support ticket email skipped ticket_id=%s "
                "(message no longer exists).",
                ticket.pk,
            )
            return False
        message_text = message

    if notification_type == TICKET_CREATED:
        recipients = list(
            _eligible_support_users(
                ticket.organization_id,
                ticket.ticket_type_id,
            ).distinct()
        )
        subject = f"درخواست پشتیبانی جدید در TeamUp (#{ticket.pk})"
        heading = "درخواست پشتیبانی جدید"
        introduction = "یک درخواست جدید برای سازمان شما ثبت شده است."
    elif notification_type == MEMBER_REPLIED:
        recipients = []
        if ticket.assigned_to_id:
            recipients = list(
                _eligible_support_users(
                    ticket.organization_id,
                    ticket.ticket_type_id,
                ).filter(pk=ticket.assigned_to_id)
            )
        if not recipients:
            recipients = list(
                _eligible_support_users(
                    ticket.organization_id,
                    ticket.ticket_type_id,
                ).distinct()
            )
        subject = f"پاسخ جدید در درخواست پشتیبانی (#{ticket.pk})"
        heading = "پیام جدید از عضو"
        introduction = "عضو درخواست پشتیبانی شما پیام جدیدی ارسال کرده است."
    elif notification_type in (STAFF_REPLIED, TICKET_RESOLVED):
        member = _eligible_member(ticket)
        recipients = [member] if member is not None else []
        if notification_type == STAFF_REPLIED:
            subject = f"پاسخ جدید به درخواست پشتیبانی شما (#{ticket.pk})"
            heading = "پاسخ جدید به درخواست شما"
            introduction = "تیم پشتیبانی به درخواست شما پاسخ داده است."
        else:
            subject = f"به‌روزرسانی درخواست پشتیبانی شما (#{ticket.pk})"
            heading = "درخواست شما حل شد"
            introduction = "وضعیت درخواست پشتیبانی شما به «حل‌شده» تغییر کرد."
    else:
        logger.error(
            "Support ticket email skipped ticket_id=%s (unknown notification type).",
            ticket.pk,
        )
        return False

    recipient_addresses = list(dict.fromkeys(user.email for user in recipients))
    if not recipient_addresses:
        logger.info(
            "Support ticket email skipped ticket_id=%s type=%s "
            "(no eligible recipients).",
            ticket.pk,
            notification_type,
        )
        return False

    context = {
        "heading": heading,
        "introduction": introduction,
        "ticket_id": ticket.pk,
        "ticket_subject": ticket.subject,
        "message_text": message_text,
    }
    email = EmailMultiAlternatives(
        subject=subject,
        body=render_to_string(
            "support/email/ticket_notification.txt",
            context,
        ),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=recipient_addresses,
    )
    email.attach_alternative(
        render_to_string(
            "support/email/ticket_notification.html",
            context,
        ),
        "text/html",
    )

    try:
        sent_count = email.send(fail_silently=False)
    except (OSError, SMTPException) as error:
        logger.error(
            "Support ticket email delivery failed ticket_id=%s type=%s "
            "(error_type=%s).",
            ticket.pk,
            notification_type,
            type(error).__name__,
            exc_info=(type(error), None, error.__traceback__),
        )
        return False

    if sent_count != 1:
        logger.error(
            "Support ticket email delivery failed ticket_id=%s type=%s "
            "(sent_count=%s).",
            ticket.pk,
            notification_type,
            sent_count,
        )
        return False

    logger.info(
        "Support ticket email sent ticket_id=%s type=%s recipient_count=%s",
        ticket.pk,
        notification_type,
        len(recipient_addresses),
    )
    return True
