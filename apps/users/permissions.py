from rest_framework.permissions import BasePermission


class IsGlobalAdmin(BasePermission):
    message = "فقط مدیر کل پلتفرم می‌تواند به این بخش دسترسی داشته باشد."

    def has_permission(self, request, view):
        user = request.user
        return (
            bool(user and user.is_authenticated)
            and getattr(user, "role", None) == "global_admin"
        )


class IsOrganizationSupport(BasePermission):
    message = "فقط پشتیبان سازمان می‌تواند به این بخش دسترسی داشته باشد."

    def has_permission(self, request, view):
        user = request.user
        return (
            bool(user and user.is_authenticated)
            and getattr(user, "role", None) == "organization_support"
        )


class IsMember(BasePermission):
    message = "فقط کاربران عادی می‌توانند به این بخش دسترسی داشته باشند."

    def has_permission(self, request, view):
        user = request.user
        return (
            bool(user and user.is_authenticated)
            and getattr(user, "role", None) == "member"
        )


class IsGlobalAdminOrOrganizationSupport(BasePermission):
    message = "فقط مدیر کل یا پشتیبان سازمان مجاز است."

    def has_permission(self, request, view):
        user = request.user
        return (
            bool(user and user.is_authenticated)
            and getattr(user, "role", None)
            in ("global_admin", "organization_support")
        )


class IsAuthenticatedMember(IsMember):
    pass
