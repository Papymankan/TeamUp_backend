from .models import User


def is_global_admin_staff(request):
    user = request.user
    return bool(
        user.is_authenticated
        and user.is_active
        and user.is_staff
        and user.role == User.Role.GLOBAL_ADMIN
    )


class GlobalAdminOnlyAdminMixin:
    def has_module_permission(self, request):
        return is_global_admin_staff(request)

    def has_view_permission(self, request, obj=None):
        return is_global_admin_staff(request)

    def has_add_permission(self, request):
        return is_global_admin_staff(request)

    def has_change_permission(self, request, obj=None):
        return is_global_admin_staff(request)

    def has_delete_permission(self, request, obj=None):
        return is_global_admin_staff(request)
