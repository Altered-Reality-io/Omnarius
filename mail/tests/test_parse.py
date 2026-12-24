from django.test import SimpleTestCase

from mail import parse




class HtmlToTextTests(SimpleTestCase):
    """Security review 2026-12-22: the old regexes backtracked on crafted HTML."""

    def test_the_usual(self):
        text = parse.html_to_text("<html><head><title>x</title><style>p{}</style></head><body><p>Hi&nbsp;there"
                                  "</p><div>Line<br>two &amp; <b>bold</b></div><script>alert(1)</script></body>")
        self.assertEqual(text.strip(), "Hi there\nLine\ntwo & bold")

    def test_crafted_input_is_quick(self):
        import time
        for bad in ("<script" * 20000, "<style>" + "<a" * 50000, "<head" + " x" * 100000):
            started = time.monotonic()
            parse.html_to_text(bad)
            self.assertLess(time.monotonic() - started, 2)

    def test_a_head_that_never_closes(self):
        self.assertIn("Body text", parse.html_to_text("<head><title>t</title><body>Body text</body>"))

    def test_capped(self):
        self.assertLessEqual(len(parse.html_to_text("a" * (parse.HTML_MAX + 1000))), parse.HTML_MAX)


class GraphAttachmentTests(SimpleTestCase):
    """Security review 2026-12-22: Graph attachments were uncapped and trusted "size"."""

    def fetch(self, items):
        from unittest import mock

        from mail import graph
        box = graph.Mailbox.__new__(graph.Mailbox)
        with mock.patch.object(graph.Mailbox, "request", return_value={"value": items}):
            return box.attachments("m1")

    def item(self, name, data, **extra):
        import base64
        return {"@odata.type": "#microsoft.graph.fileAttachment", "name": name, "contentType": "text/plain",
                "contentBytes": base64.b64encode(data).decode() if isinstance(data, bytes) else data, **extra}

    def test_size_is_read_from_the_content_not_the_label(self):
        from mail import graph
        big = b"x" * (graph.MAX_ATTACHMENT_BYTES + 10)
        files, skipped = self.fetch([self.item("big.bin", big, size=1)])
        self.assertEqual(files, [])
        self.assertEqual(skipped, ["big.bin (too big)"])

    def test_bad_base64_is_skipped(self):
        files, skipped = self.fetch([self.item("bad.txt", "not base64 !!"), self.item("ok.txt", b"hi")])
        self.assertEqual([f[0] for f in files], ["ok.txt"])
        self.assertEqual(skipped, ["bad.txt (can't be read)"])

    def test_count_cap(self):
        files, skipped = self.fetch([self.item(f"f{i}.txt", b"hi") for i in range(parse.MAX_ATTACHMENTS + 5)])
        self.assertEqual(len(files), parse.MAX_ATTACHMENTS)
        self.assertEqual(len(skipped), 5)
        self.assertIn("too many attachments", skipped[0])

    def test_total_cap(self):
        from unittest import mock
        with mock.patch.object(parse, "MAX_ATTACHMENTS_TOTAL", 5):
            files, skipped = self.fetch([self.item("a.txt", b"abc"), self.item("b.txt", b"abc")])
        self.assertEqual([f[0] for f in files], ["a.txt"])
        self.assertEqual(skipped, ["b.txt (attachments too big in all)"])


class WhitespaceTests(SimpleTestCase):
    def test_long_runs_of_spaces_are_quick(self):
        import time
        started = time.monotonic()
        parse.html_to_text(" " * 1_000_000)
        self.assertLess(time.monotonic() - started, 2)

    def test_trailing_spaces_trimmed(self):
        self.assertEqual(parse.html_to_text("a  <br>b \t<br>c  "), "a\nb\nc  ")
