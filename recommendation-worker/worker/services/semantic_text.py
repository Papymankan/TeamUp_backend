import hashlib
import re
from html.parser import HTMLParser


MAX_TEXT_LENGTH = 12000
TEXT_VERSION = "text-v1"


class _TextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        elif not self.hidden:
            self.parts.append(" ")

    def handle_endtag(self, tag):
        if tag in {"script", "style"} and self.hidden:
            self.hidden -= 1
        elif not self.hidden:
            self.parts.append(" ")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def clean_text(value):
    parser = _TextParser()
    parser.feed(str(value or ""))
    text = " ".join("".join(parser.parts).split())
    return re.sub(r"\s+([,.;:!?،؛؟٪%…)\]}])", r"\1", text)


def _add(lines, label, values):
    cleaned = sorted({clean_text(value) for value in values} - {""}, key=lambda value: (value.casefold(), value))
    if cleaned:
        lines.append(f"{label}: {'; '.join(cleaned)}")


def _finish(lines):
    text = "\n".join(lines)
    if len(text) > MAX_TEXT_LENGTH:
        raise ValueError(f"Semantic text exceeds {MAX_TEXT_LENGTH} characters")
    return text


def user_text(user):
    lines = []
    profile = getattr(user, "profile", None)
    if profile is not None:
        _add(lines, "Headline", [profile.headline])
        _add(lines, "Bio", [profile.bio])
        _add(lines, "Major", [profile.major.name if profile.major_id else profile.legacy_major])
        _add(lines, "Portfolio", [" | ".join(filter(None, (clean_text(item.title), clean_text(item.description)))) for item in profile.portfolio_items.all()])
    cached = getattr(user, "_prefetched_objects_cache", {})
    skills = user.user_skills.all() if "user_skills" in cached else user.user_skills.select_related("skill")
    interests = user.user_interests.all() if "user_interests" in cached else user.user_interests.select_related("interest")
    _add(lines, "Skills", [f"{item.skill.name} ({item.proficiency_level})" if item.proficiency_level else item.skill.name for item in skills])
    _add(lines, "Interests", [item.interest.name for item in interests])
    return _finish(lines)


def opportunity_text(opportunity):
    lines = []
    _add(lines, "Title", [opportunity.title])
    _add(lines, "Description", [opportunity.description])
    _add(lines, "Category", [opportunity.get_category_display()])
    cached = getattr(opportunity, "_prefetched_objects_cache", {})
    skills = (item.name for item in opportunity.skills.all()) if "skills" in cached else opportunity.skills.values_list("name", flat=True)
    interests = (item.name for item in opportunity.interests.all()) if "interests" in cached else opportunity.interests.values_list("name", flat=True)
    _add(lines, "Required skills", skills)
    _add(lines, "Required interests", interests)
    return _finish(lines)


def source_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
