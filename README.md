# OwnersAsk

**Hand a whole task to a cheaper model and get a small, capped, draft-only packet back.**

Built for a one-person company run with AI agents. It is shaped by how one owner really uses it every day; if you work the same
way, it should fit you too.

An expensive agent spends its best tokens on work a cheaper model could do: reading a long log, finding the right file, preparing a
reply. OwnersAsk hands over the *whole* task and gives back one packet that says what the answer is, what is missing and how sure the
worker is. It never acts on anything by itself. Every result can be rated good or poor, and a kind of task that is rated poor too
often switches itself off.

`pip install ownersask` · Python 3.10+ · MIT licensed · alpha

It runs in two shapes, and both are in daily use:

| Shape | You bring | OwnersAsk brings |
|---|---|---|
| [A cheap model reads first](#a-cheap-model-reads-first) | a [LiteLLM proxy](https://docs.litellm.ai/), a function that masks what must not leave | the worker, the job table, the commands `log`, `find`, `draft`, `rate`, `report` |
| [Your own agent does the work](#your-own-agent-does-the-work) | a job table, an agent with tools | waiting, rating, the size cap, the reasons and counts of what went badly |

`import ownersask` needs the standard library only. The model client ([instructor](https://python.useinstructor.com/), openai,
pydantic) is loaded with the first job of the built-in worker.

## One task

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

```json
{
  "job_id": "7f3c2a91d0e4", "status": "ok", "task_type": "answer", "model": "cheap", "route_reason": "first choice",
  "answer": "Offer B, 11.40 per kilo.",
  "missing_facts": ["whether offer C includes freight"], "confidence": "medium",
  "evidence": ["offer B, line 4"], "drafts": [], "risks": [], "drafts_blocked": 0,
  "cost_usd": 0.0012, "elapsed_s": 3.4, "error": "", "note": "", "truncated": false
}
```

- `status` is `queued`, `running`, `ok`, `failed`, `timed_out` or `refused`. `submit` waits `wait_max_s` seconds at most; then poll with
  `oa.status(job_id, wait_s=30)`.
- The packet never exceeds `packet_cap` characters of JSON (3,500, at least 500). Text is shortened first, then draft arguments, drafts and
  evidence go, the answer is cut last. Job facts are never dropped; `truncated` says it happened.
- **Drafts only.** The built-in worker has no tools. A write it wants comes back with `executed: false`, for you to run through your own
  gates. With `allowed_draft_tools`, a draft for any other tool is dropped and named in `risks`.
- **The dollar cap is LiteLLM's.** Give the worker a virtual key with `max_budget` and `budget_duration: "1d"`. Over budget, the proxy
  refuses and the packet says `refused`.

## A cheap model reads first

A `Reader` is a small command for your agent. You write the settings, about ten lines:

```python
#!/usr/bin/env python3
import sys
from ownersask import OwnersAsk, Reader, Settings, serve

oa = OwnersAsk(Settings(base_url="http://localhost:4000", api_key="sk-...", context_cap=60000, ask_cap=6000, packet_cap=7000,
                        timeout_s=240, wait_max_s=250))
reader = Reader(
    call=lambda request: serve(oa, request),
    clean=my_mask,                                  # has no default on purpose: decide what may leave
    models=["cheap", "spare"],
    roots={"shop": "/srv/shop"},                    # git repositories `find` may search
    closed=lambda root, path: "money" if "payment" in path else "",
    command="./read.py",
)
sys.exit(reader.main(sys.argv[1:]))
```

```
./read.py log test-run.txt                       what broke and the likely cause: only the lines around a failure are sent
./read.py find "where is the late fee decided"   which files to open; a path the model made up is named as such
./read.py draft tests src/shop/colours.py        a first draft of tests, docs or release notes
./read.py rate 7f3c2a91d0e4 good                 inside your next command, see below
./read.py report
```

- The content of a `closed` file is never sent, and a failure that names one is printed for the caller to read instead.
- Raise `Refused` in `clean` when it cannot do its work (a list it cannot load, a file it cannot read): then nothing is sent.
- Three poor ratings among the last ten switch that kind of reading off. Newer good ones bring it back.
- `call` may cross a process border: `Reader` on the machine with the files, `serve` in the container with the key. The request and the
  answer are plain JSON.

**What it saves, honestly.** We measured a week of our own agent sessions. Test and deploy logs we allow to leave were 0.14 % of the
agent's use, so reading them cheaply can save 0.06 % at most. A rating in a turn of its own makes the agent read its whole context
again and eats all of that, so the command asks for the rating *inside the next command*. Use the reader for big logs. The large saving
is in the other shape: a task that takes 20 tool calls costs the caller one packet.

## Your own agent does the work

You have a job table and an agent with tools. Plug them in:

```python
from ownersask import OwnersAsk, Settings, fit_packet

oa = OwnersAsk(
    Settings(packet_cap=3500, poll_s=3),
    store=MyJobs(),        # your table: add, get, finish, rate (see ownersask.JobStore)
    runner=my_queue.push,  # called with the job id; must return at once
    view=my_packet,        # optional: builds what submit() and status() return from the stored job
)
```

- Your worker moves the job to `ok`, `failed`, `timed_out` or `refused`. If `runner` raises, the job stays queued. OwnersAsk never times
  out a job your runner owns.
- `fit_packet(packet, cap, shrink, drops)` keeps a hard size cap on a packet of your own shape.
- **The draft-only promise is then yours to keep.** If your worker has tools, it must record writes instead of running them; OwnersAsk
  cannot check that for you.
- `gap_reasons(job)` lists why a job went badly: `failed`, `timed_out`, `budget_refused`, `refused`, `no_answer`, `low_confidence`,
  `missing_facts`, `draft_blocked`, `rated_poor`. `count_gaps(jobs, group_by=("task_type", "model"))` counts them for a weekly line,
  `unrated(jobs)` names the newest `ok` jobs nobody rated (8 by default), `switched_off(jobs)` is the brake.

## Settings

| `Settings(...)` | Default | Meaning |
|---|---|---|
| `base_url`, `api_key` | `http://localhost:4000`, empty | the LiteLLM proxy and the worker's virtual key |
| `db_path` | `~/.ownersask/jobs.sqlite3` | the job table; it holds the full text of every question |
| `timeout_s` | 120 | one model call; a reply that does not fit is tried again with its own timeout. A job still running after twice this plus a minute counts as `timed_out` |
| `max_retries` | 1 | new tries when a reply does not fit the packet |
| `wait_max_s`, `poll_s` | 50, 0.1 | longest wait of one call, pause between two looks |
| `ask_cap`, `context_cap` | 4000, 12000 | longer is refused, not cut |
| `packet_cap` | 3500 | characters of the packet |
| `allowed_draft_tools` | any | tools a draft may name; an empty set = no drafts |
| `system_prompt` | see `settings.py` | the worker's rules |

## Removed since 0.2

0.3 is the code that runs here, and nothing else. Gone, because we never used them: the `ownersask` command and the MCP server, the
route table (name the model, or a list of them), settings from `OWNERSASK_*` variables, Logfire tracing, creating and reading LiteLLM
keys, the tool-call mode (replies are JSON), `report` and `monday_line` (use `count_gaps`), and the separate queue worker.
`pip install "ownersask==0.2.0"` still has them. A job table of 0.2 keeps working.

## Development

```bash
pip install -e ".[test]"
pytest
```

The tests run against a small stand-in for LiteLLM on localhost; they need no network and no key.
