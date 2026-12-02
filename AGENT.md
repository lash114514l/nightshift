# AGENT.md — Nightshift

## Track

**Research & Study** (`.agentware.toml`: `track = "research"`)

## One-line pitch

An autonomous research agent: topic in, cited Markdown briefing plus full
JSON audit trace out — read-only, kill-switchable, and safe against prompt
injection.

## Architecture

Single-file core (`src/nightshift.py`, Python 3.10+, stdlib + `requests`
only), five stages, all deterministic except the optional LLM polish:

1. **Decompose** — template-based planner. Depth 1: definition + current
   state. Depth 2 adds: how it works / key players, risks & limits.
   Depth 3 adds: outlook / what to watch. No LLM needed; reproducible.
2. **Search** — `GET https://html.duckduckgo.com/html/?q=...` with a
   plain `requests` session and a browser-like User-Agent (required:
   DuckDuckGo's HTML endpoint answers non-browser UAs with HTTP 202 +
   a challenge page — verified 2026-12-02). No API key, no
   account. Results parsed with `html.parser` (no BeautifulSoup dependency).
   `--demo` replaces this stage with `demo/manifest.json` + cached pages.
3. **Fetch** — `GET` only, `http(s)` only, localhost/private hosts blocked,
   20 s timeout, 2 MB cap, HTML/text only. Text extracted with
   `html.parser` (scripts/styles/nav stripped). Fetched content is
   **untrusted data**: injection markers are logged and ignored, never acted on.
4. **Synthesise** — dedupe by normalised URL + SHA-256 of text; then
   extractive summarisation: split into sentences (40–400 chars), score by
   keyword overlap with the sub-question, take the top 3 verbatim sentences
   per sub-question with `[n]` citations. Nothing is invented.
5. **Output** — Markdown briefing (findings, sources, honest limitations)
   + JSONL trace (one record per step: timestamp, elapsed time, step,
   action, detail, observation). Optional LLM polish (`OPENAI_API_KEY`)
   rewords only; failure falls back to the extractive text.

## Tools

| Tool | What it calls | Key needed |
|---|---|---|
| `search` | DuckDuckGo HTML endpoint, GET | none |
| `fetch` | Target page, GET, `http(s)` only | none |
| `polish` (optional) | OpenAI Chat Completions, stdlib `urllib` | `OPENAI_API_KEY` |
| `plan`, `dedupe`, `summarise`, `write` | local only | none |

## Permissions (what the agent may and may not do)

**May:** GET-search the public web; GET-fetch public HTML/text pages;
write exactly two file types (briefing `.md`, trace `.jsonl`) inside its
own `--output-dir`.

**May not (by construction — no code path exists for these):** write,
modify, or delete anything outside its output directory; POST anywhere
except the optional OpenAI polish call; send email or messages; log in
anywhere; run shell commands; use credentials; access the user's mailbox,
calendar, or files. See [SAFETY.md](SAFETY.md).

## State & observability

- Live monitoring: every step prints `[elapsed] step action detail -> observation`
  to the terminal in real time.
- Audit trail: `trace-*.jsonl` in the output dir records input, plan,
  every tool call and its result, decisions, and timestamps.
- Kill switch: SIGINT (Ctrl-C) handler + `.kill` file checked between
  every step; a stopped run still saves its partial trace with
  `status: "stopped"`.

## Reproducing

```bash
pip install -r requirements.txt
python -m nightshift "autonomous research agents" --demo --output-dir output/demo
python -m nightshift "small modular nuclear reactors" --output-dir output/live
python -m pytest tests/ -v
```
