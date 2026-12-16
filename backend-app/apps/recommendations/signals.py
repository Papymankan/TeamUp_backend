from django.db.models.signals import m2m_changed, post_delete, post_save, pre_delete, pre_save

from apps.applications.models import Application
from apps.opportunities.models import Opportunity
from apps.users.models import Interest, Major, Organization, PortfolioItem, Profile, Skill, User, UserInterest, UserSkill
from .services.change_tracking import mark_opportunity_dirty, mark_organization_recommendations_dirty, mark_user_dirty


TRACKED = {
    User: ({"first_name", "last_name"}, {"organization_id", "role", "email_verified", "approval_status", "moderation_status", "suspended_until", "is_active", "support_account_enabled"}),
    Profile: ({"headline", "bio", "major_id", "legacy_major", "study_year", "start_year", "graduation_year", "is_currently_studying"}, {"weekly_available_hours", "user_id"}),
    Opportunity: ({"title", "description", "category"}, {"weekly_time_commitment_hours", "status", "moderation_status", "organization_id", "owner_id"}),
    UserSkill: ({"user_id", "skill_id", "proficiency_level"}, set()),
    UserInterest: ({"user_id", "interest_id"}, set()),
    PortfolioItem: ({"profile_id", "title", "description", "item_type", "url"}, set()),
    Application: (set(), {"status", "applicant_id", "opportunity_id"}),
    Organization: (set(), {"is_active"}),
    Skill: ({"name"}, set()),
    Interest: ({"name"}, set()),
    Major: ({"name"}, set()),
}


def snapshot(sender, instance, using, raw=False, **kwargs):
    if raw:
        return
    semantic, eligibility = TRACKED[sender]
    fields = semantic | eligibility
    instance._recommendation_previous = (
        sender.objects.using(using).select_for_update().filter(pk=instance.pk).values(*fields).first()
        if instance.pk else None
    )


def _user(user_id, semantic, using):
    organization_id = User.objects.using(using).filter(pk=user_id).values_list("organization_id", flat=True).first()
    if User.objects.using(using).filter(pk=user_id).exists():
        mark_user_dirty(user_id, semantic, using)
        mark_organization_recommendations_dirty(organization_id, using)


def _opportunity(opportunity_id, semantic, using):
    organization_id = Opportunity.objects.using(using).filter(pk=opportunity_id).values_list("organization_id", flat=True).first()
    if Opportunity.objects.using(using).filter(pk=opportunity_id).exists():
        mark_opportunity_dirty(opportunity_id, semantic, using)
        mark_organization_recommendations_dirty(organization_id, using)


def _profile_user(profile_id, using):
    return Profile.objects.using(using).filter(pk=profile_id).values_list("user_id", flat=True).first()


def changed(sender, instance, using, created=False, raw=False, **kwargs):
    if raw:
        return
    semantic_fields, eligibility_fields = TRACKED[sender]
    old = getattr(instance, "_recommendation_previous", None)
    current = sender.objects.using(using).filter(pk=instance.pk).values(*(semantic_fields | eligibility_fields)).first()
    if current is None:
        return
    changed_fields = set(current) if old is None else {name for name in current if old[name] != current[name]}
    if not changed_fields:
        return
    semantic = bool(changed_fields & semantic_fields)
    if sender is User:
        _user(instance.pk, semantic or created, using)
        if old and old["organization_id"] != current["organization_id"]:
            mark_organization_recommendations_dirty(old["organization_id"], using)
    elif sender is Opportunity:
        _opportunity(instance.pk, semantic or created, using)
        if old and old["organization_id"] != current["organization_id"]:
            mark_organization_recommendations_dirty(old["organization_id"], using)
    elif sender is Profile:
        _user(current["user_id"], semantic or created, using)
        if old and old["user_id"] != current["user_id"]:
            _user(old["user_id"], True, using)
    elif sender in (UserSkill, UserInterest):
        _user(current["user_id"], True, using)
        if old and old["user_id"] != current["user_id"]:
            _user(old["user_id"], True, using)
    elif sender is PortfolioItem:
        _user(_profile_user(current["profile_id"], using), True, using)
        if old and old["profile_id"] != current["profile_id"]:
            _user(_profile_user(old["profile_id"], using), True, using)
    elif sender is Application:
        ids = {current["opportunity_id"]}
        if old:
            ids.add(old["opportunity_id"])
        for organization_id in Opportunity.objects.using(using).filter(pk__in=ids).values_list("organization_id", flat=True).distinct():
            mark_organization_recommendations_dirty(organization_id, using)
    elif sender is Organization:
        if old is not None:
            mark_organization_recommendations_dirty(instance.pk, using)
    else:
        if old is not None:
            _catalog_changed(sender, instance.pk, using)


def _catalog_changed(sender, pk, using):
    if sender is Major:
        users = Profile.objects.using(using).filter(major_id=pk).values_list("user_id", flat=True)
        opportunities = []
    elif sender is Skill:
        users = UserSkill.objects.using(using).filter(skill_id=pk).values_list("user_id", flat=True)
        opportunities = Opportunity.objects.using(using).filter(skills__pk=pk).values_list("pk", flat=True)
    else:
        users = UserInterest.objects.using(using).filter(interest_id=pk).values_list("user_id", flat=True)
        opportunities = Opportunity.objects.using(using).filter(interests__pk=pk).values_list("pk", flat=True)
    for user_id in users:
        _user(user_id, True, using)
    for opportunity_id in opportunities:
        _opportunity(opportunity_id, True, using)


def before_delete(sender, instance, using, origin=None, **kwargs):
    if sender in (User, Opportunity):
        mark_organization_recommendations_dirty(instance.organization_id, using)
    elif sender in (Skill, Interest):
        _catalog_changed(sender, instance.pk, using)


def deleted(sender, instance, using, origin=None, **kwargs):
    if isinstance(origin, User) or getattr(origin, "model", None) is User:
        return
    if sender in (UserSkill, UserInterest):
        _user(instance.user_id, True, using)
    elif sender is PortfolioItem:
        _user(_profile_user(instance.profile_id, using), True, using)
    elif sender is Profile:
        _user(instance.user_id, True, using)
    elif sender is Application and not (isinstance(origin, Opportunity) or getattr(origin, "model", None) is Opportunity):
        organization_id = Opportunity.objects.using(using).filter(pk=instance.opportunity_id).values_list("organization_id", flat=True).first()
        mark_organization_recommendations_dirty(organization_id, using)


def opportunity_m2m(sender, instance, action, reverse, pk_set, using, **kwargs):
    if action == "pre_clear":
        if reverse:
            field = "skills" if sender is Opportunity.skills.through else "interests"
            instance._recommendation_clear_ids = list(Opportunity.objects.using(using).filter(**{field: instance.pk}).values_list("pk", flat=True))
        else:
            field = "skills" if sender is Opportunity.skills.through else "interests"
            instance._recommendation_clear_ids = [instance.pk] if getattr(instance, field).exists() else []
    elif action in ("post_add", "post_remove", "post_clear"):
        if action == "post_clear":
            ids = getattr(instance, "_recommendation_clear_ids", [])
        elif not pk_set:
            return
        else:
            ids = pk_set if reverse else [instance.pk]
        for opportunity_id in ids:
            _opportunity(opportunity_id, True, using)


for model in TRACKED:
    pre_save.connect(snapshot, sender=model, weak=False, dispatch_uid=f"recommendations.snapshot.{model._meta.label_lower}")
    post_save.connect(changed, sender=model, weak=False, dispatch_uid=f"recommendations.changed.{model._meta.label_lower}")
for model in (User, Opportunity, Skill, Interest):
    pre_delete.connect(before_delete, sender=model, weak=False, dispatch_uid=f"recommendations.before_delete.{model._meta.label_lower}")
for model in (UserSkill, UserInterest, PortfolioItem, Profile, Application):
    post_delete.connect(deleted, sender=model, weak=False, dispatch_uid=f"recommendations.deleted.{model._meta.label_lower}")
for through in (Opportunity.skills.through, Opportunity.interests.through):
    m2m_changed.connect(opportunity_m2m, sender=through, weak=False, dispatch_uid=f"recommendations.m2m.{through._meta.label_lower}")
