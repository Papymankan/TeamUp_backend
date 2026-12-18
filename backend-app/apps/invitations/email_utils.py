import logging
from urllib.parse import urlsplit

from django.conf import settings

from apps.users.email_utils import send_auth_email

from .models import Invitation


logger = logging.getLogger(__name__)


def _invitation_action_url(opportunity_id):
    base_url = getattr(settings, "FRONTEND_URL", None)
    if not base_url:
        return None

    try:
        path = settings.FRONTEND_OPPORTUNITY_DETAIL_PATH.format(id=opportunity_id)
        parsed_path = urlsplit(path)
    except (AttributeError, KeyError, ValueError):
        return None

    if (
        not path.startswith("/")
        or path.startswith("//")
        or parsed_path.scheme
        or parsed_path.netloc
    ):
        return None
    return f"{base_url.rstrip('/')}{path}"


def send_invitation_email(invitation_id):
    invitation = (
        Invitation.objects.select_related("inviter", "invitee", "opportunity")
        .filter(pk=invitation_id, status=Invitation.Status.PENDING)
        .first()
    )
    if invitation is None:
        return False

    action_url = _invitation_action_url(invitation.opportunity_id)
    if action_url is None:
        logger.error(
            "Invitation email skipped invitation_id=%s "
            "(frontend URL configuration is invalid or missing).",
            invitation.pk,
        )
        return False

    inviter_name = invitation.inviter.get_full_name().strip() or "یکی از اعضای TeamUp"
    sent = send_auth_email(
        user=invitation.invitee,
        subject="دعوت به همکاری در TeamUp",
        purpose="Opportunity invitation",
        template_context={
            "heading": "دعوت به همکاری",
            "introduction": (
                f"{inviter_name} شما را برای همکاری در فرصت "
                f'"{invitation.opportunity.title}" دعوت کرده است.'
            ),
            "button_label": "مشاهده فرصت",
            "action_url": action_url,
            "expiration_message": (
                "برای مشاهده و پاسخ به دعوت، وارد حساب TeamUp خود شوید."
            ),
            "note": "پاسخ به دعوت از داخل حساب کاربری شما انجام می‌شود.",
        },
    )
    return sent
