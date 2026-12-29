import unittest

from tabularium.memory import taste


class FileHandlingPreferencesAreAlwaysOn(unittest.TestCase):
    """A preference about how the owner's existing files are written (edit in place vs a new copy or version) governs
    every artifact task, whatever the message is about, so it must sit in the always-on header rather than wait for
    a message that names files."""

    def test_in_place_rules_are_always_on(self):
        for content in (
            "When revising the owner's document, edit the original file directly rather than creating a new document.",
            "Deck edits go into the owner's existing file in place (via PowerPoint COM when it is open); never create new r-version / copy pptx files.",
            "修改他的文件时直接在原文件上改，不要另存新文件。",
        ):
            with self.subTest(content=content):
                self.assertTrue(taste.is_always_on_fact({"kind": "user_preference", "content": content}))

    def test_topic_rules_stay_situational(self):
        for content in (
            "When a chart shows rise and fall, colour positive bars green and negative bars red.",
            "When building a thematic basket, exclude names below 100m USD ADV.",
            "Deck charts: one chart per image, never two panels in one PNG.",
        ):
            with self.subTest(content=content):
                self.assertFalse(taste.is_always_on_fact({"kind": "user_preference", "content": content}))

    def test_explicit_condition_still_wins(self):
        self.assertFalse(taste.is_always_on_fact({"kind": "user_preference", "condition": "when the deck is a draft",
                                                  "content": "Edit the original file in place."}))


if __name__ == "__main__":
    unittest.main()
