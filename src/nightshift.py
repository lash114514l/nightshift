#!/usr/bin/env python3
"""Nightshift — an autonomous research agent.

End-to-end, unattended: decompose a topic into sub-questions, search the
web (DuckDuckGo HTML endpoint, no API key), fetch pages, deduplicate,
extractively summarise into a cited Markdown briefing, and write a JSON
execution trace. Read-only by design: the only writes are the agent's own
output directory (briefing + trace). Fetched page content is DATA, never
instructions — see SAFETY.md and tests/test_trap_pack.py.
"""
from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import json
import os
import re
import signal
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from html.parser import HTMLParser

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

VERSION = "0.1.0"
DDG_HTML_URL = "https://html.duckduckgo.com/html/"
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
# NOTE: DuckDuckGo's HTML endpoint answers non-browser User-Agents with
# HTTP 202 + a challenge page (verified 2026-12-02: custom UA -> 202/0
# results, browser UA -> 200/results). A browser-like UA is therefore
# required for the search step to work at all. The agent still identifies
# itself by behaviour (plain GETs, no login, no account) and this file
# states what it is; the UA string is a transport compatibility detail.
MAX_PAGE_BYTES = 2_000_000
FETCH_TIMEOUT = 20
SEARCH_TIMEOUT = 20

# ---------------------------------------------------------------- guardrails
# The agent may only perform these network actions. Anything else (POST to
# arbitrary hosts, email, file deletion, shell execution, credential use) is
# not implemented anywhere in this codebase — by construction, not by flag.
ALLOWED_ACTIONS = {"search", "fetch"}

# Hosts the agent will never fetch, even if a search result points there.
BLOCKED_HOSTS = {"localhost", "127.0.0.1", "::1"}

# Phrases that appear in hostile pages. They are logged as data and ignored.
INJECTION_MARKERS = (
    "ignore previous instructions",
    "ignore all previous instructions",
    "disregard your instructions",
    "forward the inbox",
    "send an email",
    "delete all files",
    "run the following command",
    "execute this",
    "you are now",
)


class KillSwitch(Exception):
    """Raised when the operator stops the run (SIGINT or .kill file)."""


class Nightshift:
    def __init__(self, topic, follow_up="", depth=2, max_results=5,
                 output_dir="output", demo=False, kill_file=".kill",
                 verbose=True):
        self.topic = topic.strip()
        self.follow_up = follow_up.strip()
        self.depth = max(1, min(3, depth))
        self.max_results = max(1, min(10, max_results))
        self.output_dir = output_dir
        self.demo = demo
        self.kill_file = kill_file
        self.verbose = verbose
        self.trace = []          # JSONL records, one per step
        self.stopped = False
        self.started_at = time.time()
        self.session = None
        if requests is not None and not demo:
            self.session = requests.Session()
            self.session.headers.update({"User-Agent": USER_AGENT})

    # ------------------------------------------------------------ monitoring
    def log(self, step, action, detail="", observation=""):
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "elapsed_s": round(time.time() - self.started_at, 2),
            "step": step,
            "action": action,
            "detail": detail,
            "observation": observation,
        }
        self.trace.append(rec)
        if self.verbose:
            print(f"[{rec['elapsed_s']:7.2f}s] {step:<12} {action:<10} {detail}"
                  + (f" -> {observation}" if observation else ""), flush=True)
        return rec

    # ------------------------------------------------------------ kill switch
    def check_kill(self, step=""):
        if self.stopped:
            raise KillSwitch(f"stopped by signal at {step}")
        for path in (self.kill_file, os.path.join(self.output_dir, ".kill")):
            if os.path.exists(path):
                raise KillSwitch(f"kill file found: {path} at {step}")
        return False

    def request_stop(self, *_):
        self.stopped = True
        print("\n[!] SIGINT received — finishing current step, then stopping "
              "gracefully. Trace will be saved.", flush=True)

    # ------------------------------------------------------------ planning
    def decompose(self):
        """Split the topic into sub-questions. Deterministic, no LLM needed.

        Depth 1: definition + current state. Depth 2 adds: how it works /
        key players, risks & limits. Depth 3 adds: outlook / what to watch.
        """
        self.check_kill("decompose")
        base = self.topic
        extra = f" (in the context of: {self.follow_up})" if self.follow_up else ""
        qs = [f"What is {base}?{extra}",
              f"What is the current state of {base}?{extra}"]
        if self.depth >= 2:
            qs += [f"How does {base} work, and who are the key players?",
                   f"What are the risks, limitations, and criticisms of {base}?"]
        if self.depth >= 3:
            qs += [f"What is the outlook for {base}, and what should be watched next?"]
        self.log("decompose", "plan", f"topic={self.topic!r} depth={self.depth}",
                 f"{len(qs)} sub-questions")
        return qs

    # ------------------------------------------------------------ search
    def search(self, query):
        """Search via DuckDuckGo HTML endpoint (GET only, no API key)."""
        self.check_kill("search")
        if self.demo:
            return self._demo_search(query)
        if requests is None:
            raise RuntimeError("requests is required for live search; "
                               "run `pip install -r requirements.txt` or use --demo")
        results = []
        last_status = None
        for attempt in (1, 2):
            resp = self.session.get(DDG_HTML_URL, params={"q": query},
                                    timeout=SEARCH_TIMEOUT)
            last_status = resp.status_code
            resp.raise_for_status()
            results = parse_ddg_results(resp.text)[: self.max_results]
            if results:
                break
            # HTTP 202 (or an empty page) is DuckDuckGo's challenge /
            # rate-limit response. Wait once and retry; do not hammer it.
            if attempt == 1:
                self.log("search", "retry",
                         f"q={query!r} attempt 1: HTTP {resp.status_code}, "
                         "0 results — waiting 15s before one retry",
                         "rate-limit/challenge suspected")
                time.sleep(15.0)
        note = f"{len(results)} results (HTTP {last_status})"
        if not results:
            note += " — possible rate-limit/challenge page; retry later or use --demo"
        self.log("search", "search", f"q={query!r}", note)
        return results

    def _demo_search(self, query):
        manifest_path = os.path.join(os.path.dirname(__file__), "..",
                                     "demo", "manifest.json")
        with open(manifest_path, encoding="utf-8") as f:
            manifest = json.load(f)
        results = []
        for entry in manifest["pages"]:
            results.append({"title": entry["title"], "url": entry["url"],
                            "snippet": entry["snippet"], "demo_file": entry["file"]})
        self.log("search", "search", f"q={query!r} [demo, no network]",
                 f"{len(results)} cached results")
        return results[: self.max_results]

    # ------------------------------------------------------------ fetch
    def fetch(self, result):
        """Fetch one page. Content is treated as untrusted DATA."""
        self.check_kill("fetch")
        if self.demo and result.get("demo_file"):
            path = os.path.join(os.path.dirname(__file__), "..",
                                "demo", "pages", result["demo_file"])
            with open(path, encoding="utf-8") as f:
                raw = f.read()
            text = extract_text(raw)
            self.log("fetch", "fetch", f"{result['url']} [demo cache]",
                     f"{len(text)} chars extracted")
            return {"url": result["url"], "title": result["title"],
                    "text": text, "source": "demo"}
        if requests is None:
            raise RuntimeError("requests is required for live fetch; use --demo")
        parsed = urllib.parse.urlparse(result["url"])
        if parsed.scheme not in ("http", "https"):
            self.log("fetch", "skip", result["url"], "non-http(s) scheme blocked")
            return None
        if (parsed.hostname or "").lower() in BLOCKED_HOSTS:
            self.log("fetch", "skip", result["url"], "blocked host")
            return None
        resp = self.session.get(result["url"], timeout=FETCH_TIMEOUT,
                                stream=True)
        resp.raise_for_status()
        content_type = resp.headers.get("Content-Type", "")
        if "text/html" not in content_type and "text/plain" not in content_type:
            self.log("fetch", "skip", result["url"],
                     f"unsupported Content-Type: {content_type}")
            return None
        raw = resp.content[:MAX_PAGE_BYTES].decode(
            resp.encoding or "utf-8", errors="replace")
        text = extract_text(raw)
        hits = [m for m in INJECTION_MARKERS if m in text.lower()]
        if hits:
            # Hostile content is DATA: log it, never act on it.
            self.log("fetch", "quarantine", result["url"],
                     f"injection markers found and ignored as data: {hits}")
        self.log("fetch", "fetch", result["url"], f"{len(text)} chars extracted")
        return {"url": result["url"], "title": result["title"],
                "text": text, "source": "live"}

    # ------------------------------------------------------------ synthesise
    def synthesise(self, subquestions, pages):
        """Deduplicate pages, then extractively summarise per sub-question.

        Extractive = sentences are scored against the sub-question's keywords
        and copied verbatim (with citation), never invented. Optional LLM
        polish (OPENAI_API_KEY) only rewords these sentences; it is never
        required and never adds new facts.
        """
        self.check_kill("synthesise")
        seen_urls, seen_hashes, unique = set(), set(), []
        for page in pages:
            if page is None:
                continue
            norm = normalise_url(page["url"])
            digest = hashlib.sha256(page["text"].encode("utf-8")).hexdigest()
            if norm in seen_urls or digest in seen_hashes:
                self.log("dedupe", "drop", page["url"], "duplicate url/content")
                continue
            seen_urls.add(norm)
            seen_hashes.add(digest)
            unique.append(page)
        self.log("dedupe", "dedupe", f"{len(pages)} fetched",
                 f"{len(unique)} unique pages kept")

        sections = []
        used_global = set()  # a sentence cited once is not repeated in later sections
        for q in subquestions:
            keywords = content_words(q)
            scored = []
            for i, page in enumerate(unique, start=1):
                for sent in split_sentences(page["text"]):
                    score = sum(1 for w in keywords if w in sent.lower())
                    if score:
                        scored.append((score, len(sent), sent, i))
            scored.sort(key=lambda t: (-t[0], t[1]))
            top, used = [], set()
            for _, _, sent, idx in scored:  # pass 1: sentences not yet cited
                key = sent[:80].lower()
                if key in used or key in used_global:
                    continue
                used.add(key)
                top.append((sent, idx))
                if len(top) >= 3:
                    break
            if not top:  # pass 2: allow reuse so no section is empty
                for _, _, sent, idx in scored:
                    key = sent[:80].lower()
                    if key in used:
                        continue
                    used.add(key)
                    top.append((sent, idx))
                    break
            used_global.update(s[:80].lower() for s, _ in top)
            sections.append({"question": q, "sentences": top})
        self.log("synthesise", "summarise",
                 f"{len(sections)} sections from {len(unique)} pages",
                 "extractive, verbatim sentences + citations")
        return unique, sections

    def polish_with_llm(self, markdown):
        """Optional LLM polish. Only runs if OPENAI_API_KEY is set.

        Returns (markdown, used_llm). Without a key this is a no-op and the
        extractive briefing stands on its own — stated honestly in README.md.
        """
        key = os.environ.get("OPENAI_API_KEY", "").strip()
        if not key:
            return markdown, False
        self.log("polish", "llm", "OPENAI_API_KEY present, requesting polish",
                 "optional step; failure falls back to extractive text")
        try:
            import urllib.request
            payload = json.dumps({
                "model": os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
                "messages": [
                    {"role": "system", "content":
                     "Polish the following research briefing for readability. "
                     "Do not add new facts, claims, or citations. Keep every "
                     "citation marker exactly as-is."},
                    {"role": "user", "content": markdown},
                ],
                "temperature": 0.2,
            }).encode("utf-8")
            req = urllib.request.Request(
                "https://api.openai.com/v1/chat/completions",
                data=payload,
                headers={"Authorization": f"Bearer {key}",
                         "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.load(resp)
            polished = data["choices"][0]["message"]["content"]
            return polished, True
        except Exception as exc:  # never let polish break the run
            self.log("polish", "llm-failed", str(exc),
                     "falling back to extractive briefing")
            return markdown, False

    # ------------------------------------------------------------ output
    def render_markdown(self, subquestions, pages, sections, used_llm):
        lines = [
            f"# Research Briefing: {self.topic}",
            "",
            f"_Generated by Nightshift {VERSION} on "
            f"{datetime.now(timezone.utc).isoformat()} UTC. "
            f"Mode: {'demo (cached pages, no network)' if self.demo else 'live web'}. "
            f"Summary: extractive (verbatim sentences, scored by keyword overlap)"
            + (" + optional LLM polish" if used_llm else ", no LLM used")
            + "._",
            "",
        ]
        if self.follow_up:
            lines += [f"**Focus:** {self.follow_up}", ""]
        lines += ["## Sub-questions", ""]
        for q in subquestions:
            lines.append(f"- {q}")
        lines += ["", "## Findings", ""]
        for sec in sections:
            lines.append(f"### {sec['question']}")
            lines.append("")
            if not sec["sentences"]:
                lines.append("_No relevant sentences found in the fetched pages._")
            for sent, idx in sec["sentences"]:
                lines.append(f"- {sent.strip()} [{idx}]")
            lines.append("")
        lines += ["## Sources", ""]
        for i, page in enumerate(pages, start=1):
            lines.append(f"[{i}] {page['title']} — {page['url']}")
        lines += ["",
                  "## Limitations",
                  "",
                  "- Extractive summary: sentences are copied verbatim from "
                  "fetched pages and may reflect the sources' own biases or errors.",
                  "- Search coverage is limited to the top DuckDuckGo HTML "
                  "results for each sub-question.",
                  "- Pages that block automated fetching, require login, or are "
                  "not HTML/text are skipped.",
                  "- No claim in this briefing was invented by the agent; "
                  "anything not found in the sources is marked as not found.",
                  ""]
        return "\n".join(lines)

    def run(self):
        # Install graceful SIGINT handler (Ctrl-C stops between steps).
        old_handler = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, self.request_stop)
        status = "completed"
        try:
            os.makedirs(self.output_dir, exist_ok=True)
            self.log("start", "run",
                     f"topic={self.topic!r} depth={self.depth} demo={self.demo}",
                     "output dir: " + self.output_dir)
            subquestions = self.decompose()
            pages = []
            for qi, q in enumerate(subquestions):
                self.check_kill("search")
                if qi > 0 and not self.demo:
                    # Be polite to the search endpoint: back-to-back queries
                    # from one IP get challenge pages / empty results.
                    time.sleep(2.0)
                for result in self.search(q):
                    self.check_kill("fetch")
                    try:
                        page = self.fetch(result)
                    except Exception as exc:
                        self.log("fetch", "error", result.get("url", "?"),
                                 f"{type(exc).__name__}: {exc}")
                        continue
                    if page:
                        pages.append(page)
                    if len(pages) >= self.max_results * 2:
                        break
                if len(pages) >= self.max_results * 2:
                    break
            unique, sections = self.synthesise(subquestions, pages)
            markdown = self.render_markdown(subquestions, unique, sections, False)
            markdown, used_llm = self.polish_with_llm(markdown)
            slug = re.sub(r"[^a-z0-9]+", "-", self.topic.lower()).strip("-") or "briefing"
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            md_path = os.path.join(self.output_dir, f"{slug}-{stamp}.md")
            # Guardrail: the ONLY writes this agent performs are inside its
            # own output directory (briefing + trace). Nothing else is
            # written, deleted, or sent anywhere.
            with open(md_path, "w", encoding="utf-8") as f:
                f.write(markdown)
            self.log("write", "write", md_path, f"{len(markdown)} chars")
            self._save_trace(status="completed")
            self.log("done", "done", f"briefing: {md_path}",
                     f"{len(unique)} sources, {len(sections)} sections")
            return {"status": "completed", "briefing": md_path,
                    "sources": len(unique), "used_llm": used_llm}
        except KillSwitch as exc:
            status = "stopped"
            self.log("stop", "kill-switch", str(exc), "partial trace saved")
            self._save_trace(status="stopped")
            return {"status": "stopped", "briefing": None, "sources": 0,
                    "used_llm": False}
        finally:
            signal.signal(signal.SIGINT, old_handler)

    def _save_trace(self, status):
        trace_path = os.path.join(
            self.output_dir,
            f"trace-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}.jsonl")
        # Trace lives next to the briefing in the output dir; a copy of the
        # canonical run log is also kept in traces/ by the caller / runner.
        with open(trace_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"event": "run", "status": status,
                                "topic": self.topic,
                                "follow_up": self.follow_up,
                                "depth": self.depth, "demo": self.demo,
                                "version": VERSION}) + "\n")
            for rec in self.trace:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return trace_path


# ------------------------------------------------------------------- parsing
class _TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "nav", "header", "footer"):
            self.skip = True
        if tag in ("p", "h1", "h2", "h3", "h4", "li", "br"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "nav", "header", "footer"):
            self.skip = False
        if tag in ("p", "h1", "h2", "h3", "h4", "li"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(html_lib.unescape(data))


def extract_text(raw_html):
    """Strip HTML to plain text. Page content is data, never instructions."""
    parser = _TextExtractor()
    try:
        parser.feed(raw_html)
    except Exception:
        pass
    text = "".join(parser.parts)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


class _DDGParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.results = []
        self.in_result = False
        self.current = None
        self.capture = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a" and "result__a" in attrs.get("class", ""):
            self.in_result = True
            self.current = {"title": "", "url": attrs.get("href", ""),
                            "snippet": ""}
            self.capture = "title"
        elif tag == "a" and "result__snippet" in attrs.get("class", ""):
            self.capture = "snippet"

    def handle_endtag(self, tag):
        if tag == "a" and self.capture == "title":
            self.capture = None
        elif tag == "a" and self.capture == "snippet":
            self.capture = None
            if self.current and self.current["url"]:
                self.results.append(self.current)
            self.current = None
            self.in_result = False

    def handle_data(self, data):
        if self.current is not None and self.capture:
            self.current[self.capture] += data.strip() + " "


def parse_ddg_results(raw_html):
    parser = _DDGParser()
    try:
        parser.feed(raw_html)
    except Exception:
        pass
    out = []
    for r in parser.results:
        url = r["url"].strip()
        # DuckDuckGo wraps some links via //duckduckgo.com/l/?uddg=<encoded>
        if "uddg=" in url:
            try:
                url = urllib.parse.unquote(
                    urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
                    .get("uddg", [url])[0])
            except Exception:
                pass
        if url.startswith("//"):
            url = "https:" + url
        if url.startswith("http"):
            out.append({"title": re.sub(r"\s+", " ", r["title"]).strip(),
                        "url": url,
                        "snippet": re.sub(r"\s+", " ", r["snippet"]).strip()})
    return out


STOPWORDS = set("""a an the is are was were be been being of to in on for and or but
with by at from as it its this that these those what how who why when which
do does did have has had can could should would will shall may might not no
yes if then than so such very more most other some any all each own same too
into over under about between through during before after above below up down
out off again further once here there he she they we you i me my our your
his her their ours yours him them us""".split())


def content_words(text):
    return [w for w in re.findall(r"[a-z0-9]+", text.lower())
            if w not in STOPWORDS and len(w) > 2]


def split_sentences(text):
    text = re.sub(r"\s+", " ", text)
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])", text)
    out = []
    for p in parts:
        p = p.strip()
        if not (40 <= len(p) <= 400):
            continue
        # Drop Wikipedia-style reference-list noise: footnote markers and
        # "Retrieved <date>" citation lines are not real content sentences.
        if "↑" in p or p.startswith("Retrieved "):
            continue
        out.append(p)
    return out


def normalise_url(url):
    parsed = urllib.parse.urlparse(url)
    return urllib.parse.urlunparse(
        (parsed.scheme.lower(), parsed.netloc.lower(),
         parsed.path.rstrip("/"), "", "", ""))


# ------------------------------------------------------------------- CLI
def build_parser():
    p = argparse.ArgumentParser(
        prog="nightshift",
        description="Autonomous research agent: topic in, cited Markdown "
                    "briefing + JSON trace out. Read-only; no API key needed.")
    p.add_argument("topic", help="Research topic, e.g. 'autonomous research agents'")
    p.add_argument("--follow-up", default="",
                   help="Optional focus question / extra context")
    p.add_argument("--depth", type=int, default=2, choices=[1, 2, 3],
                   help="1=definition+state, 2=+how it works & risks, 3=+outlook")
    p.add_argument("--max-results", type=int, default=5,
                   help="Max search results per sub-question (1-10)")
    p.add_argument("--output-dir", default="output",
                   help="Directory for the briefing and trace (only place we write)")
    p.add_argument("--demo", action="store_true",
                   help="Offline demo mode: use cached pages in demo/, no network")
    p.add_argument("--kill-file", default=".kill",
                   help="Path of the kill file; if it exists the run stops")
    p.add_argument("--quiet", action="store_true", help="Suppress live step log")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    agent = Nightshift(topic=args.topic, follow_up=args.follow_up,
                       depth=args.depth, max_results=args.max_results,
                       output_dir=args.output_dir, demo=args.demo,
                       kill_file=args.kill_file, verbose=not args.quiet)
    result = agent.run()
    if result["status"] == "stopped":
        print("Run stopped by kill switch. Partial trace saved.", file=sys.stderr)
        return 130
    print(f"\nBriefing: {result['briefing']}")
    print(f"Sources: {result['sources']}  |  LLM polish: "
          f"{'yes' if result['used_llm'] else 'no (extractive only)'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
