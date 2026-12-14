from django.db.models import Exists, OuterRef, Q

from apps.users.models import User


def _support_ticket_specialization_for_user(user):
    from apps.support.models import SupportSpecialization

    return SupportSpecialization.objects.filter(
        support_user_id=user.pk,
        ticket_type_id=OuterRef("ticket_type_id"),
    )


def get_organization_id(user):
    return getattr(user, "organization_id", None)


def filter_users_for_user(queryset, user):
    if not getattr(user, "is_authenticated", False):
        return queryset.none()
    if getattr(user, "role", None) == User.Role.GLOBAL_ADMIN:
        return queryset
    organization_id = get_organization_id(user)
    if organization_id is None:
        return queryset.none()
    return queryset.filter(organization_id=organization_id)


def filter_opportunities_for_user(queryset, user):
    if not getattr(user, "is_authenticated", False):
        return queryset.none()
    if getattr(user, "role", None) == User.Role.GLOBAL_ADMIN:
        return queryset
    organization_id = get_organization_id(user)
    if organization_id is None:
        return queryset.none()
    return queryset.filter(organization_id=organization_id)


def filter_applications_for_user(queryset, user):
    if not getattr(user, "is_authenticated", False):
        return queryset.none()

    role = getattr(user, "role", None)
    if role == User.Role.GLOBAL_ADMIN:
        return queryset
    if role == User.Role.ORGANIZATION_SUPPORT:
        organization_id = get_organization_id(user)
        if organization_id is None:
            return queryset.none()
        return queryset.filter(
            opportunity__organization_id=organization_id
        )

    return queryset.filter(
        Q(applicant=user) | Q(opportunity__owner=user)
    )


def filter_applications_for_recent(user):
    from apps.applications.models import Application

    if not getattr(user, "is_authenticated", False):
        return Application.objects.none()
    if getattr(user, "role", None) == User.Role.GLOBAL_ADMIN:
        return Application.objects.all()
    organization_id = get_organization_id(user)
    if organization_id is None:
        return Application.objects.none()
    return Application.objects.filter(
        opportunity__organization_id=organization_id
    )


def filter_support_tickets_for_user(queryset, user):
    if not getattr(user, "is_authenticated", False):
        return queryset.none()

    role = getattr(user, "role", None)
    if role == User.Role.GLOBAL_ADMIN:
        return queryset

    organization_id = get_organization_id(user)
    if organization_id is None:
        return queryset.none()

    scoped_queryset = queryset.filter(organization_id=organization_id)
    if role == User.Role.ORGANIZATION_SUPPORT:
        return scoped_queryset.filter(
            Exists(_support_ticket_specialization_for_user(user))
        )
    if role == User.Role.MEMBER:
        return scoped_queryset.filter(created_by_id=user.pk)
    return queryset.none()
