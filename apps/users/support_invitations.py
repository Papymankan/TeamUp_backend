import hashlib
import secrets
from datetime import timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.utils import timezone

from .email_utils import send_auth_email
from .models import SupportAccountInvitation, User


SUPPORT_INVITATION_TTL = timedelta(hours=24)


def hash_support_invitation_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_support_invitation(support_user):
    token = secrets.token_urlsafe(32)
    now = timezone.now()
    SupportAccountInvitation.objects.update_or_create(
        support_user=support_user,
        defaults={
            "token_hash": hash_support_invitation_token(token),
            "expires_at": now + SUPPORT_INVITATION_TTL,
            "used_at": None,
        },
    )
    return token


def support_user_can_complete_invitation(support_user):
    return bool(
        support_user.role == User.Role.ORGANIZATION_SUPPORT
        and not support_user.email_verified
        and not support_user.is_active
        and support_user.approval_status == User.ApprovalStatus.APPROVED
        and support_user.moderation_status == User.ModerationStatus.ACTIVE
        and support_user.support_account_enabled
        and support_user.organization.is_active
    )


def send_support_invitation_email(support_user, token):
    action_url = (
        f"{settings.FRONTEND_URL.rstrip('/')}/set-password?"
        f"{urlencode({'token': token})}"
    )
    return send_auth_email(
        user=support_user,
        subject="دعوت به پشتیبانی TeamUp",
        purpose="Support account invitation",
        template_context={
            "heading": "دعوت به تیم پشتیبانی TeamUp",
            "introduction": (
                f"شما برای پشتیبانی سازمان «{support_user.organization.name}» "
                "به TeamUp دعوت شده‌اید. برای راه‌اندازی حساب خود، پیوند زیر "
                "را باز کنید و گذرواژه‌تان را بسازید."
            ),
            "button_label": "ساخت گذرواژه",
            "action_url": action_url,
            "expiration_message": (
                "این دعوت تا ۲۴ ساعت پس از ارسال معتبر است."
            ),
            "note": (
                "برای امنیت حساب، گذرواژه خود را فقط در صفحه TeamUp تنظیم "
                "کنید. اگر منتظر این دعوت نبودید، این پیام را نادیده بگیرید."
            ),
        },
    )
