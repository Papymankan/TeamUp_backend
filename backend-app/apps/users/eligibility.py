from apps.users.models import User


def is_eligible_member(user, organization_id):
    return bool(
        user is not None
        and user.organization_id == organization_id
        and user.role == User.Role.MEMBER
        and user.is_active
        and user.email_verified
        and user.approval_status == User.ApprovalStatus.APPROVED
        and user.moderation_status == User.ModerationStatus.ACTIVE
    )
