from django.test import SimpleTestCase

from accounts.models import User
from tickets.templatetags.helpdesk import message_body, tidy_email

JORDAN_EMAIL = """I can't access \\\\fs01<file://fs01>. Please help. wtf

[cid:image001.jpg@01DD6BCE.9348F510]
Jordan Smith
Example Health
555-0123 ext 1247
555-0145 Fax
www.ExampleHealth.com<http://www.examplehealth.com/>

Notice of Confidentiality
The information transmitted is intended only for the person or entity to which it is addressed and may
contain confidential, proprietary, and/or privileged material. If you received this in error, please
contact the sender and delete the material from all computers."""


class MessageBodyTests(SimpleTestCase):
    def setUp(self):
        self.jordan = User(username="jordan.smith", display_name="Jordan Smith", first_name="Jordan")

    def test_outlook_signature_is_folded_and_cleaned(self):
        html = message_body(JORDAN_EMAIL, self.jordan)
        main, signature = html.split('<details class="quoted signature">')
        self.assertIn("I can&#x27;t access \\\\fs01. Please help. wtf", main)
        self.assertNotIn("cid:", html)
        self.assertNotIn("file://", html)
        self.assertNotIn("Example Health", main)
        self.assertIn("555-0123", signature)
        self.assertIn("www.ExampleHealth.com", signature)
        self.assertNotIn("&lt;http", signature)

    def test_links_keep_the_url_when_the_text_differs(self):
        self.assertEqual(tidy_email("Click here<https://portal.example.com/x>"), "Click here (https://portal.example.com/x)")
        self.assertEqual(tidy_email("jordan@x.com<mailto:jordan@x.com>"), "jordan@x.com")

    def test_disclaimer_folds_even_without_a_known_author(self):
        html = message_body("Printer is jammed.\n\nNotice of Confidentiality\nThe information transmitted...")
        self.assertIn("Signature", html)
        self.assertTrue(html.startswith("<p>Printer is jammed.</p>"))

    def test_plain_messages_are_untouched(self):
        self.assertEqual(message_body("Rebooted, try now", self.jordan), "<p>Rebooted, try now</p>")

    def test_name_in_the_first_line_is_not_a_signature(self):
        self.assertNotIn("<details", message_body("Jordan Smith\nneeds a new mouse", self.jordan))
