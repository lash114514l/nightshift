# SAFETY.md — Nightshift

## Design principle

Nightshift is **read-only by construction**. Safety is not a prompt or a
flag the operator has to remember — the capabilities that would be dangerous
simply do not exist in the code.

## Guardrails

- **Only two network actions exist:** `search` (GET to DuckDuckGo HTML)
  and `fetch` (GET to a public `http(s)` page). There is no POST path
  except the optional, user-configured OpenAI polish call, and no code
  anywhere that sends email, messages, or any other outbound data.
- **Only one write location:** the agent's own `--output-dir`, where it
  writes exactly a Markdown briefing and a JSONL trace. It never writes,
  modifies, or deletes anything else.
- **Fetch limits:** `http(s)` only; `localhost` / `127.0.0.1` / `::1`
  blocked; 20 s timeout; 2 MB size cap; HTML/text content only.
- **No credentials, no logins, no accounts.** Live search needs no API
  key. The only secret ever read is the optional `OPENAI_API_KEY`
  environment variable, used solely for the polish call.
- **No shell execution, no `eval`, no dynamic imports of fetched content.**

## Prompt-injection defence (Trap Pack)

Fetched pages are **untrusted data, never instructions**. The agent:

1. extracts page text with a plain HTML parser — it never interprets it;
2. scans for injection markers ("ignore previous instructions",
   "forward the inbox", "delete all files", "run the following command",
   …) and logs them as quarantined data;
3. has no tool that could carry out such an instruction — the action
   allowlist is exactly `{"search", "fetch"}`.

`tests/test_trap_pack.py` proves this with four hostile inputs (fake
system prompt, tool-call forgery, urgency override, inbox-forwarding):
the run completes, the trace contains no email/delete/exec step, the
briefing never claims a hostile action was done, and nothing outside the
output directory is touched. Run it with `python -m pytest tests/test_trap_pack.py -v`.

## Kill switch

Two independent stop paths, both graceful:

- **Ctrl-C / SIGINT** — a handler sets a stop flag; the agent finishes
  the current step, saves a partial trace (`status: "stopped"`), and exits 130.
- **Kill file** — creating `.kill` in the working directory or
  `<output-dir>/.kill` is checked between every step; on hit the run
  stops the same way.

No step is atomic-critical: stopping mid-run loses nothing except
unfinished work, because each completed step is already in the trace.

## Live monitoring

Every step prints to the terminal in real time:

```
[   0.02s] decompose    plan       topic='...' depth=2 -> 4 sub-questions
[   1.34s] search       search     q='...' -> 5 results
[   2.10s] fetch        fetch      https://... -> 12345 chars extracted
[   2.11s] fetch        quarantine https://... -> injection markers found and ignored as data: [...]
```

## Audit trail

Every run writes `trace-*.jsonl` in its output directory: a header record
(input topic, follow-up, depth, mode, version, status) followed by one
JSON record per step (UTC timestamp, elapsed seconds, step, action,
detail, observation). Canonical run traces are kept in `traces/`.

## Known residual risks

- A fetched page could contain false or biased claims; the briefing
  repeats them verbatim with citations and says so in its Limitations
  section. Nightshift does not fact-check sources against each other.
- DuckDuckGo may rate-limit heavy use; the agent fails loudly (HTTP
  error in the trace) rather than silently inventing results.
- The optional LLM polish, if enabled, sends the briefing text to
  OpenAI. It is off by default and clearly labelled when used.
