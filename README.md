# OwnersAsk

Hands a whole task to a cheaper model and gives back one small, capped, draft-only packet.

Reading a long log, finding the right file or preparing a reply uses up an expensive agent's context. OwnersAsk gives that work to
another worker. The packet that comes back holds the answer, the facts that are missing and how sure the worker is. Writes come back as
drafts. You rate the answers.

Our own system uses it in two ways:

- **A job for an agent on our server.** The assistant in our chat app hands over an order. An agent with tools does the work, records what
  it wants to send or book as drafts, and the assistant gets one packet of at most 3,500 characters. That is a few jobs on most days.
  The queue, the job table and the agent are ours; waiting, rating, the size cap and the weekly count of poor answers are this package.
- **A cheap model that reads first.** The `Reader` class sends text to a free model. Most of these calls read release notes of the tools
  we run. The `log` and `find` commands are used now and then.

## Install

```bash
pip install ownersask
```

Python 3.10 or newer. The built-in worker needs a [LiteLLM proxy](https://docs.litellm.ai/). `import ownersask` loads only the standard
library; the model client ([instructor](https://python.useinstructor.com/), openai, pydantic) is loaded with the first job.

## Example

```python
from ownersask import OwnersAsk, Settings

oa = OwnersAsk(Settings(base_url="http://localhost:4000", api_key="sk-..."))
packet = oa.submit(
    "Which of these three offers is the cheapest per kilo?",
    task_type="answer",
    context=offers_text,
    model=["cheap", "spare"],      # aliases on your proxy, tried in turn until one answers
)
oa.rate(packet["job_id"], "poor", reason="missed the freight")
```

The packet:

```json
{
  "job_id": "7f3c2a91d0e4", "status": "ok", "task_type": "answer", "model": "cheap", "route_reason": "first choice",
  "answer": "Offer B, 11.40 per kilo.",
  "missing_facts": ["whether offer C includes freight"], "confidence": "medium",
  "evidence": ["offer B, line 4"], "drafts": [], "risks": [], "drafts_blocked": 0,
  "cost_usd": 0.0012, "elapsed_s": 3.4, "error": "", "note": "", "truncated": false
}
```

- `status` is `queued`, `running`, `ok`, `failed`, `timed_out` or `refused`. `submit` waits at most `wait_max_s` seconds. After that, poll
  with `oa.status(job_id, wait_s=30)`.
- The packet never exceeds `packet_cap` characters of JSON. Text is shortened first, then draft arguments, drafts and evidence go, and the
  answer is cut last. Job facts are never dropped. `truncated` says that something was cut.
- The built-in worker has no tools. A write it wants comes back in `drafts` with `executed: false`, and you run it through your own checks.

### A cheap model reads first

A `Reader` is a small command for your agent. Save this as `read.py`:

```python
#!/usr/bin/env python3
import sys
from ownersask import OwnersAsk, Reader, Settings, serve

oa = OwnersAsk(Settings(base_url="http://localhost:4000", api_key="sk-...", context_cap=60000, ask_cap=6000, packet_cap=7000,
                        timeout_s=240, wait_max_s=250))
reader = Reader(
    call=lambda request: serve(oa, request),
    clean=my_mask,                                  # your function: text in, text that may leave out
    models=["cheap", "spare"],
    roots={"shop": "/srv/shop"},                    # git repositories `find` may search
    closed=lambda root, path: "money" if "payment" in path else "",
    command="./read.py",
)
sys.exit(reader.main(sys.argv[1:]))
```

```
./read.py log test-run.txt                       what broke and the likely cause; only the lines around a failure are sent
./read.py find "where is the late fee decided"   which files to open; a path the model made up is named as such
./read.py draft tests src/shop/colours.py        a first draft of tests, docs or release notes
./read.py rate 7f3c2a91d0e4 good                 rate an answer
./read.py report                                 calls and ratings per kind
```

- `clean` has no default, so you have to decide what may leave. Raise `Refused` in it when it cannot do its work; then nothing is sent.
- The content of a `closed` file is never sent. A failure in a log that names one is printed for the caller to read instead.
- Three poor ratings among the last ten switch that kind of reading off. Newer good ones bring it back.
- `call` may cross a process border: `Reader` runs where the files are, `serve` where the key is. Request and answer are plain JSON.
- Exit codes: 0 = packet, 2 = refused, 4 = no model answered.

### Your own agent does the work

```python
from ownersask import OwnersAsk, Settings, fit_packet

oa = OwnersAsk(
    Settings(packet_cap=3500, poll_s=3),
    store=MyJobs(),        # your table: add, get, finish, rate, since (see ownersask.JobStore)
    runner=my_queue.push,  # called with the job id; must return at once
    view=my_packet,        # optional: builds what submit() and status() return from the stored job
)
```

Your worker moves the job to `ok`, `failed`, `timed_out` or `refused`. If `runner` raises, the job stays queued.

| Function | What it does |
|---|---|
| `fit_packet(packet, cap, shrink, drops)` | keeps a size cap on a packet of your own shape |
| `gap_reasons(job)` | why a job went badly: `failed`, `timed_out`, `budget_refused`, `refused`, `no_answer`, `low_confidence`, `missing_facts`, `draft_blocked`, `rated_poor` |
| `count_gaps(jobs, group_by=("task_type", "model"))` | counts these reasons, for example once a week |
| `unrated(jobs)` | the newest `ok` jobs nobody rated, 8 by default |
| `switched_off(jobs)` | the kinds with too many poor ratings |

## Settings

| `Settings(...)` | Default | Meaning |
|---|---|---|
| `base_url`, `api_key` | `http://localhost:4000`, empty | the LiteLLM proxy and the worker's virtual key |
| `db_path` | `~/.ownersask/jobs.sqlite3` | the job table; it holds the full text of every question |
| `timeout_s` | 120 | one model call. A job still running after twice this plus a minute counts as `timed_out` |
| `max_retries` | 1 | new tries when a reply does not fit the packet, each with its own timeout |
| `wait_max_s`, `poll_s` | 50, 0.1 | longest wait of one call, pause between two looks |
| `ask_cap`, `context_cap` | 4000, 12000 | longer text is refused, not cut |
| `packet_cap` | 3500 | characters of the packet, at least 500 |
| `allowed_draft_tools` | any | tools a draft may name; an empty set = no drafts. A draft for another tool is dropped and named in `risks` |
| `system_prompt` | see [`settings.py`](https://github.com/natthasithp/OwnersAsk/blob/main/src/ownersask/settings.py) | the worker's rules |

A spending limit belongs in LiteLLM: give the worker a virtual key with `max_budget` and `budget_duration: "1d"`. Over budget, the proxy
refuses and the packet says `refused`.

## Limits

- **With your own agent, draft-only is your job.** If your worker has tools, it must record writes instead of running them. OwnersAsk
  cannot check that.
- OwnersAsk never times out a job that your own runner owns.
- **Reading logs cheaply saves little.** We measured a week of our own agent sessions. The test and deploy logs that may leave were 0.14 % of
  the agent's use, so the most it can save is 0.06 %. Use it for big logs.
- **A rating in a turn of its own costs more than it is worth**, because the agent reads its whole context again. Put the `rate` command
  inside your next command. The packet says so each time.
- What does save is the second way: a task of 20 tool calls costs the caller one packet.

## Removed since 0.2

0.3 holds only the code we run. Gone: the `ownersask` command and the MCP server, the route table (name the model, or a list of them),
settings from `OWNERSASK_*` variables, Logfire tracing, creating and reading LiteLLM keys, the tool-call mode (replies are JSON), `report`
and `monday_line` (use `count_gaps`), and the separate queue worker. `pip install "ownersask==0.2.0"` still has them. A job table of 0.2
keeps working.

## Releases

A new version is published as a trial first, with a number that ends in `rc1`. pip gives you a trial only when you ask for it, by that exact number or
with `--pre`. We run the trial on our own server. If nothing breaks, the same code is published as the real version. If something does, we fix it and
publish the next trial. We started this on 29 December 2026; 0.3.0 came out before that.

What changed in each version is in the [CHANGELOG](https://github.com/natthasithp/OwnersAsk/blob/main/CHANGELOG.md).

## The Owners packages

Each one installs and works on its own.

- [OwnersAsk](https://github.com/natthasithp/OwnersAsk): hands a whole task to a cheaper model and returns one small packet
- [OwnersEdit](https://github.com/natthasithp/OwnersEdit): picks which past edits the next AI draft may see
- [OwnersFix](https://github.com/natthasithp/OwnersFix): checks a fix an AI made by itself before it goes in
- [OwnersMask](https://github.com/natthasithp/OwnersMask): turns a database dump into a copy with made-up people in it
- [OwnersNumbers](https://github.com/natthasithp/OwnersNumbers): checks that every figure in a text stands in its sources
- [OwnersRead](https://github.com/natthasithp/OwnersRead): turns books and documents into checked, searchable notes
- [OwnersSecret](https://github.com/natthasithp/OwnersSecret): hides secret values in what an AI coding agent reads back
- [OwnersTrace](https://github.com/natthasithp/OwnersTrace): counts the library functions your tests really call
- [OwnersUpdate](https://github.com/natthasithp/OwnersUpdate): updates a Docker Compose service, and rolls it back with its data when the check fails
- [OwnersWord](https://github.com/natthasithp/OwnersWord): lets an AI agent act only on an order the owner typed

MIT licensed.

## Development

```bash
pip install -e ".[test]"
pytest
```

The tests run against a small stand-in for LiteLLM on localhost. They need no network and no key.
