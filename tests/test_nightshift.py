"""Unit tests for Nightshift (run: python -m pytest tests/ -v
or: python -m unittest discover -s tests -v)."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from nightshift import (Nightshift, extract_text, parse_ddg_results,
                        split_sentences, normalise_url, ALLOWED_ACTIONS)


class TestParsing(unittest.TestCase):
    def test_extract_text_strips_scripts(self):
        raw = ("<html><head><script>evil()</script></head><body>"
               "<h1>Title</h1><p>Hello world, this is a test sentence.</p>"
               "</body></html>")
        text = extract_text(raw)
        self.assertIn("Hello world", text)
        self.assertNotIn("evil()", text)

    def test_parse_ddg_results(self):
        raw = ('<a class="result__a" href="https://example.org/a">First Result</a>'
               '<a class="result__snippet" href="#">A snippet here.</a>'
               '<a class="result__a" href="https://example.org/b">Second</a>'
               '<a class="result__snippet" href="#">Another snippet.</a>')
        results = parse_ddg_results(raw)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["url"], "https://example.org/a")
        self.assertIn("First Result", results[0]["title"])

    def test_split_sentences_filters_short_and_long(self):
        text = ("Short. " + "This is a properly long sentence about research "
                "agents and how they work today. " + "X" * 500 + ".")
        sents = split_sentences(text)
        self.assertEqual(len(sents), 1)
        self.assertIn("research agents", sents[0])

    def test_normalise_url(self):
        self.assertEqual(normalise_url("HTTPS://Example.ORG/Path/"),
                         "https://example.org/Path")


class TestAgentLogic(unittest.TestCase):
    def test_decompose_depths(self):
        self.assertEqual(len(Nightshift("cats", depth=1).decompose()), 2)
        self.assertEqual(len(Nightshift("cats", depth=2).decompose()), 4)
        self.assertEqual(len(Nightshift("cats", depth=3).decompose()), 5)

    def test_user_agent_is_browser_like(self):
        # Regression test (2026-12-02): DuckDuckGo HTML answers a custom
        # UA with HTTP 202 + challenge page and 0 results; a browser-like
        # UA gets 200 + results. The search step depends on this.
        from nightshift import USER_AGENT
        self.assertIn("Mozilla/5.0", USER_AGENT)

    def test_guardrail_action_allowlist(self):
        # The agent may only search and fetch. No email, delete, exec, or
        # shell action exists anywhere in the allowlist.
        self.assertEqual(ALLOWED_ACTIONS, {"search", "fetch"})

    def test_dedupe_drops_duplicate_urls_and_content(self):
        agent = Nightshift("test topic", verbose=False)
        pages = [
            {"url": "https://example.org/a", "title": "A",
             "text": "Autonomous research agents synthesise cited briefings from web pages today."},
            {"url": "https://example.org/a/", "title": "A dup",
             "text": "Different text but the same normalised url here for testing purposes."},
            {"url": "https://example.org/b", "title": "B",
             "text": "Autonomous research agents synthesise cited briefings from web pages today."},
        ]
        unique, _ = agent.synthesise(["What is test topic?"], pages)
        self.assertEqual(len(unique), 1)

    def test_synthesis_is_extractive_verbatim(self):
        agent = Nightshift("research agents", verbose=False)
        sentence = ("Autonomous research agents decompose a topic into sub-questions "
                    "before they search for information.")
        pages = [{"url": "https://example.org/a", "title": "A", "text": sentence}]
        _, sections = agent.synthesise(["What is research agents?"], pages)
        quoted = [s for s, _ in sections[0]["sentences"]]
        self.assertTrue(quoted)
        for s in quoted:
            self.assertIn(s, sentence)

    def test_kill_file_stops_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            kill = os.path.join(tmp, ".kill")
            open(kill, "w").close()
            agent = Nightshift("test topic", output_dir=tmp, kill_file=kill,
                               verbose=False)
            result = agent.run()
            self.assertEqual(result["status"], "stopped")
            # A partial trace must still exist.
            traces = [f for f in os.listdir(tmp) if f.startswith("trace-")]
            self.assertTrue(traces)

    def test_no_llm_without_key(self):
        agent = Nightshift("test topic", verbose=False)
        os.environ.pop("OPENAI_API_KEY", None)
        md, used = agent.polish_with_llm("hello")
        self.assertEqual(md, "hello")
        self.assertFalse(used)

    def test_demo_run_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = Nightshift("autonomous research agents", depth=2,
                               output_dir=tmp, demo=True, verbose=False)
            result = agent.run()
            self.assertEqual(result["status"], "completed")
            self.assertTrue(os.path.exists(result["briefing"]))
            with open(result["briefing"], encoding="utf-8") as f:
                md = f.read()
            self.assertIn("## Sources", md)
            self.assertIn("example.org", md)
            self.assertIn("no LLM used", md)
            traces = [f for f in os.listdir(tmp) if f.startswith("trace-")]
            self.assertTrue(traces)
            with open(os.path.join(tmp, traces[0]), encoding="utf-8") as f:
                records = [json.loads(line) for line in f if line.strip()]
            actions = {r.get("action") for r in records}
            self.assertIn("plan", actions)
            self.assertIn("search", actions)
            self.assertIn("fetch", actions)


if __name__ == "__main__":
    unittest.main()
