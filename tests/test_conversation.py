import unittest

from novamind.ai import images
from novamind.ai.groq import SYSTEM_PROMPT
from novamind.chat_context import asks_date_or_time, label, script_note
from novamind.config import Config


class ContextTests(unittest.TestCase):
    def test_speaker_and_reply_are_attributed(self):
        self.assertEqual(label("haan", "Asha"), "Asha: haan")
        self.assertEqual(label("sach?", "Asha", "Ravi", "kal\nchutti"), 'Asha (replying to Ravi: "kal chutti"): sach?')
        self.assertEqual(label("hi", "Bad\nName"), "Bad Name: hi")

    def test_date_questions_do_not_need_search(self):
        for text in ("Okk to batao Aaj kya hai", "aaj ki date", "what is the time", "आज क्या दिन है"):
            self.assertTrue(asks_date_or_time(text), text)
        for text in ("aaj ka mausam", "ipl score", "aaj kya kar rahe ho"):
            self.assertFalse(asks_date_or_time(text), text)

    def test_reply_script_follows_latest_message(self):
        self.assertIn("never Devanagari", script_note("Abhi to bataya"))
        self.assertIn("in Devanagari", script_note("आज क्या है"))

    def test_prompt_forbids_invented_memory(self):
        self.assertIn("Never say you saved", SYSTEM_PROMPT)


class ImageFailureTests(unittest.TestCase):
    def test_reason_is_reported(self):
        image, error = images.create_image("cat", Config(), None, lambda p: (None, "ReadTimeout"))
        self.assertIsNone(image)
        self.assertIn("time out", images.failure_message(error))

    def test_messages_hide_details(self):
        for error, word in (("quota; HTTP 401", "quota"), ("HTTP 400; HTTP 500", "blocked"), ("HTTP 500", "service")):
            self.assertIn(word, images.failure_message(error))
            self.assertNotIn("HTTP", images.failure_message(error))
