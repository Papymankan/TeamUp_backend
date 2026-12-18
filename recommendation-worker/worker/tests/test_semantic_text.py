import re
import unittest
from types import SimpleNamespace

from worker.services.semantic_text import opportunity_text, source_hash


class EmptyRelation:
    def all(self):
        return []


def opportunity_with_description(description):
    return SimpleNamespace(
        title="Frontend Developer",
        description=description,
        get_category_display=lambda: "Project",
        skills=EmptyRelation(),
        interests=EmptyRelation(),
        _prefetched_objects_cache={"skills": [], "interests": []},
    )


class OpportunitySemanticTextTests(unittest.TestCase):
    def test_basic_and_nested_html_preserve_visible_english_text(self):
        opportunity = opportunity_with_description(
            '<h2 class="role-title">Frontend Developer</h2>'
            "<p>We need someone experienced with <strong>React</strong>.</p>"
        )

        text = opportunity_text(opportunity)

        self.assertIn(
            "Description: Frontend Developer We need someone experienced with React.",
            text,
        )
        for forbidden in ("<h2", "</h2>", "<p", "</p>", "<strong", "</strong>", "role-title", 'class="'):
            self.assertNotIn(forbidden, text)
        self.assertNotRegex(text, r"\b(?:h2|p|strong)\b")

    def test_html_entities_decode_and_persian_text_is_preserved(self):
        opportunity = opportunity_with_description(
            "A &amp; B&nbsp;C &#x641; &#160;سلام"
        )

        text = opportunity_text(opportunity)

        self.assertIn("Description: A & B C ف سلام", text)

    def test_script_and_style_contents_are_excluded(self):
        opportunity = opportunity_with_description(
            "<p>Visible text</p>"
            "<script>secretFunction()</script>"
            "<style>.hidden-rule { color: red; }</style>"
        )

        text = opportunity_text(opportunity)

        self.assertIn("Description: Visible text", text)
        description = text.split("Description: ", 1)[1].split("\n", 1)[0]
        for forbidden in (
            "secretFunction",
            "hidden-rule",
            "color: red",
            "script",
            "style",
        ):
            self.assertNotIn(forbidden, description)

    def test_malformed_html_is_handled_without_leaking_tags(self):
        opportunity = opportunity_with_description(
            "<p>Visible <strong>nested text"
        )

        text = opportunity_text(opportunity)

        self.assertIn("Description: Visible nested text", text)
        self.assertNotIn("<", text)

        opportunity.description = "<script>unclosed secret"
        self.assertNotIn("unclosed secret", opportunity_text(opportunity))

    def test_formatting_only_changes_preserve_canonical_text_and_hash(self):
        opportunity = opportunity_with_description(
            "<p>Same <b>visible</b> text</p>"
        )
        first = opportunity_text(opportunity)
        first_hash = source_hash(first)

        opportunity.description = "<div><span>Same visible text</span></div>"
        second = opportunity_text(opportunity)

        self.assertEqual(second, first)
        self.assertEqual(source_hash(second), first_hash)

        opportunity.description = "<div><span>Different visible text</span></div>"
        changed = opportunity_text(opportunity)
        self.assertNotEqual(source_hash(changed), first_hash)
