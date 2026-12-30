# OwnersAsk

OwnersAsk delegates a complete task to a lower-cost model and returns one size-capped, draft-only result packet.

Tasks such as reading a long log, locating a file or preparing a reply consume the context of an expensive agent. OwnersAsk transfers such a task to a separate worker and
returns only the result: the answer, missing facts and a confidence level. Write operations are returned as drafts and are not executed.

## Features

- Result packet with a hard size limit and a fixed order of truncation
- Built-in worker without tools, based on a LiteLLM proxy, with a list of fallback models
- Interface for custom workers with their own job store and queue
- `Reader` command for logs, file search and drafts, with a mandatory cleaning function and path rules for content that must not leave the machine
- Ratings per job, and automatic deactivation of task types with poor ratings

## Install

```bash
pip install ownersask
```

Python 3.10 or newer. The built-in worker needs a [LiteLLM proxy](https://docs.litellm.ai/). `import ownersask` loads only the standard
library; the model client ([instructor](https://python.useinstructor.com/), openai, pydantic) is loaded with the first job.

## Quick start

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

### Reading with a low-cost model: `Reader`

A `Reader` is a command that an agent calls to read files through a low-cost model. Example `read.py`:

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

### Custom workers

```python
from ownersask import OwnersAsk, Settings, fit_packet

oa = OwnersAsk(
    Settings(packet_cap=3500, poll_s=3),
    store=MyJobs(),        # your table: add, get, finish, rate, since (see ownersask.JobStore)
    runner=my_queue.push,  # called with the job id; must return at once
    view=my_packet,        # optional: builds what submit() and status() return from the stored job
)
```

The worker sets the job to `ok`, `failed`, `timed_out` or `refused`. If `runner` raises, the job stays queued.

| Function | What it does |
|---|---|
| `fit_packet(packet, cap, shrink, drops)` | keeps a size cap on a packet of your own shape |
| `gap_reasons(job)` | why a job went badly: `failed`, `timed_out`, `budget_refused`, `refused`, `no_answer`, `low_confidence`, `missing_facts`, `draft_blocked`, `rated_poor` |
| `count_gaps(jobs, group_by=("task_type", "model"))` | counts these reasons, for example once a week |
| `unrated(jobs)` | the newest `ok` jobs without a rating, 8 by default |
| `switched_off(jobs)` | the kinds with too many poor ratings |

## Configuration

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

## Limitations

- **With a custom worker, draft-only behavior is the responsibility of the worker.** A worker with tools must record writes instead of executing them.
  OwnersAsk cannot verify this.
- Jobs owned by a custom runner are never timed out by OwnersAsk.
- **Delegated log reading saves little.** In one week of agent sessions on the maintainer's system, the test and deploy logs eligible for delegation
  accounted for 0.14 % of the agent's usage, which limits the saving to 0.06 %. The function is intended for large logs.
- **A rating submitted in a separate turn costs more than it saves**, because the agent processes its entire context again. The `rate` command should be
  part of the next command; every packet contains this instruction.
- The main saving comes from delegating whole tasks: a task of 20 tool calls costs the caller one packet.

## Production use

The package is used on the maintainer's production system in two configurations:

| Configuration | Use | Provided by the package | Provided by the system |
|---|---|---|---|
| custom worker | a chat assistant delegates a task to an agent with tools; the result is a packet of at most 3,500 characters; a few jobs on most days | waiting, rating, size limit, weekly count of poor answers | queue, job table, agent |
| `Reader` | text is sent to a free model, mainly release notes of deployed tools; `log` and `find` are used occasionally | `Reader` | cleaning function, path rules |

## Removed since 0.2

0.3 is reduced to the functions in production use. Removed: the `ownersask` command and the MCP server, the route table (name the model, or a list of them),
settings from `OWNERSASK_*` variables, Logfire tracing, creating and reading LiteLLM keys, the tool-call mode (replies are JSON), `report`
and `monday_line` (use `count_gaps`), and the separate queue worker. They remain available in 0.2.0 (`pip install "ownersask==0.2.0"`). A job table of 0.2
keeps working.

## Releases

Every version is first published as a release candidate, numbered `rc1` and upwards. pip installs a candidate only if the exact version or `--pre` is
specified. The candidate is deployed on the maintainer's production system. If no fault occurs, the same code is published as the final version; otherwise a
corrected candidate follows. This procedure has been in effect since 29 December 2026; 0.3.0 was released before it.

Changes per version are listed in the [CHANGELOG](https://github.com/natthasithp/OwnersAsk/blob/main/CHANGELOG.md).

## The Owners packages

Each one installs and works on its own.

- [OwnersAsk](https://github.com/natthasithp/OwnersAsk): delegates a task to a lower-cost model and returns one size-capped, draft-only packet
- [OwnersEdit](https://github.com/natthasithp/OwnersEdit): selects which past edits the next AI draft may use, separated by recipient
- [OwnersFix](https://github.com/natthasithp/OwnersFix): checks a fix generated by an AI agent for weakened tests and protected paths before it is merged
- [OwnersMask](https://github.com/natthasithp/OwnersMask): replaces personal data in PostgreSQL and MariaDB dumps with consistent synthetic values
- [OwnersNumbers](https://github.com/natthasithp/OwnersNumbers): verifies that every figure in a text occurs in its sources
- [OwnersRead](https://github.com/natthasithp/OwnersRead): converts books and documents into source-checked, searchable notes
- [OwnersSecret](https://github.com/natthasithp/OwnersSecret): masks secret values in the tool output of an AI coding agent
- [OwnersTrace](https://github.com/natthasithp/OwnersTrace): counts the library functions that a test run executes
- [OwnersUpdate](https://github.com/natthasithp/OwnersUpdate): updates a Docker Compose service and restores version and data when a check fails
- [OwnersWord](https://github.com/natthasithp/OwnersWord): permits agent actions only on an order typed by the owner

MIT licensed.

## Development

```bash
pip install -e ".[test]"
pytest
```

The tests run against a small stand-in for LiteLLM on localhost. They need no network and no key.
