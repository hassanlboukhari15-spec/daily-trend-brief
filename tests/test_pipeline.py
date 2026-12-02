import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import pipeline as p  # noqa: E402

SOURCES = [{"title": "A", "url": "https://a.example/1"}, {"title": "B", "url": "https://b.example/2"}]


def good_body(n: int = 600) -> str:
    sec = "## Section\n" + " ".join(["word"] * (n // 4)) + "\n\n"
    return "Intro paragraph here.\n\n" + sec * 3 + "## What to watch next\nMore text.\n"


def good_draft(**over) -> dict:
    d = {"title": "A solid sourced explainer title", "meta_description": "x" * 80,
         "body_markdown": good_body()}
    d.update(over)
    return d


class TestPipeline(unittest.TestCase):
    def test_good_draft_passes(self):
        self.assertEqual(p.check_draft(good_draft()), [])

    def test_short_and_urls_rejected(self):
        probs = p.check_draft(good_draft(body_markdown="Short. See https://a.example/1"))
        self.assertTrue(any(x.startswith("word count") for x in probs))
        self.assertIn("URL inside body", probs)

    def test_placeholder_rejected(self):
        bad = good_draft(body_markdown=good_body().replace("More text.", "[INSERT stat]"))
        self.assertIn("placeholder or refusal text", p.check_draft(bad))

    def test_pick_topic_skips_duplicates(self):
        cands = [{"topic": "Election results", "sources": SOURCES},
                 {"topic": "Election results!", "sources": SOURCES},
                 {"topic": "Storm hits coast", "sources": SOURCES[:1]}]
        history = [{"topic": "election results"}]
        self.assertEqual(p.pick_topic(cands, history)["topic"], "Storm hits coast")

    def test_pick_topic_requires_sources(self):
        self.assertIsNone(p.pick_topic([{"topic": "No sources", "sources": []}], []))

    def test_render_escapes_html(self):
        self.assertIn("&lt;script&gt;", p.render_md("<script>x</script>"))
        self.assertIn("<h2>Hi</h2>", p.render_md("## Hi"))

    def test_slug_unique(self):
        s1 = p.make_slug("Hello World", "2026-01-01", set())
        self.assertEqual(p.make_slug("Hello World", "2026-01-01", {s1}), s1 + "-2")

    def test_write_site_outputs(self):
        post = {"slug": "2026-01-01-x", "title": "T", "meta": "m", "date": "2026-01-01",
                "body_markdown": good_body(), "sources": SOURCES}
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            p.write_site([post], "https://ex.example/site", out)
            for f in ["index.html", "feed.xml", "sitemap.xml", "robots.txt", "style.css",
                      "posts/2026-01-01-x.html"]:
                self.assertTrue((out / f).exists(), f)
            self.assertIn("https://ex.example/site/posts/2026-01-01-x.html",
                          (out / "sitemap.xml").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
