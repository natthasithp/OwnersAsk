# OwnersAsk

**Hand a whole task to a cheaper model and get a small, capped, draft-only packet back.**

An expensive agent (the "parent") often spends its best tokens on work a cheaper model could do: reading a
long thread, drafting a reply, summarising a report. OwnersAsk lets the parent hand off the *whole* task
and get back one structured packet that is short enough to read in a glance, says what is missing and how
sure the worker is, and never acts on anything by itself. Every result can be rated good or poor, and a
weekly gap report shows which task types and models need a better route.

Python 3.10+. MIT licensed. Built from off-the-shelf parts; the logic of its own is the routing
decision, the draft-only gates, the packet cap and the gap report.

| Part | Used for |
|---|---|
| [LiteLLM proxy](https://docs.litellm.ai/) | the model behind every call, and the dollar cap: a virtual key with `max_budget` + `budget_duration: "1d"` |
| [instructor](https://python.useinstructor.com/) | the packet schema: the worker's reply is validated (and retried) as a Pydantic model |
| [Logfire](https://logfire.pydantic.dev/) | one trace per job, and each good/poor rating logged into the same trace |
| SQLite (standard library) | the job table, so a packet can be read again later and jobs can run in a separate worker |
| [MCP](https://modelcontextprotocol.io/) (optional) | `ask` / `status` / `rate` / `report` as tools for any MCP client |

## The packet

```json
{
  "job_id": "7f3c2a91d0e4",
  "status": "ok",
  "task_type": "draft_reply",
  "model": "cheap",
  "route_reason": "route table: draft_reply",
  "answer": "The customer asks whether the March order can ship a week early...",
  "missing_facts": ["the confirmed ship date from the warehouse"],
  "confidence": "medium",
  "evidence": ["message of 3 March: 'can you ship by the 10th?'"],
  "drafts": [
    {"tool": "send_email", "args": {"to": "...", "body": "..."},
     "why": "the customer asked for an answer", "executed": false}
  ],
  "risks": [],
  "drafts_blocked": 0,
  "cost_usd": 0.0012,
  "elapsed_s": 3.4,
  "error": "",
  "note": "Drafts were recorded only, never executed. Re-issue any you want through your own tools and approval gates.",
  "truncated": false
}
```

- `status` is one of `queued`, `running`, `ok`, `failed`, `timed_out`, `refused`.
- The whole packet is capped (`packet_cap`, 3,500 characters of JSON by default). Over the cap, text fields
  are shortened step by step, then draft arguments, drafts and evidence are dropped, and the answer is cut
  last; `truncated` says it happened. Job facts (id, status, model, cost) are never dropped, so the cap has a
  floor: `packet_cap` must be at least 500, and `task_type` and `model` names longer than 64 characters are
  refused. The cap counts characters of `json.dumps(packet, ensure_ascii=False)`; escaped JSON is longer.
- `cost_usd` is what LiteLLM reports for the call (summed across schema retries).

### Draft-only, by construction

The built-in worker has no tools. Anything it wants done comes back as a draft with `executed: false`, and the packet's
`note` tells the parent to re-issue it through its own gated tools. With `allowed_draft_tools` set, a draft for
any other tool is dropped and named in `risks`, so a prompt-injected "call delete_everything" never even
reaches the parent as a ready-made call. OwnersAsk itself never sends, writes or pays for anything.

## Install

```bash
pip install ownersask          # library + CLI
pip install "ownersask[mcp]"   # plus the MCP server
```

You need a running [LiteLLM proxy](https://docs.litellm.ai/docs/simple_proxy) with your model aliases set up
(the defaults route every task type to an alias called `cheap`).

## Set up the worker key with a daily budget

The dollar cap is LiteLLM's own per-key budget, not a counter in this package. Create a virtual key for the
worker once, with your proxy's master key:

```bash
export OWNERSASK_BASE_URL=http://localhost:4000
export LITELLM_MASTER_KEY=sk-...           # only needed for this step
ownersask key --daily-usd 3 --models cheap,mid
```

This calls `POST /key/generate` with `max_budget=3`, `budget_duration="1d"` and the model list, and prints the
new key. Put that key in `OWNERSASK_API_KEY`. Once the key has spent its budget for the day, the proxy refuses
calls and jobs come back with `status: "refused"` until the budget resets. Check it any time:

```bash
ownersask budget     # spend, max budget, duration and reset time, from GET /key/info
```

## Use it

### Python

```python
from ownersask import OwnersAsk

oa = OwnersAsk()   # reads OWNERSASK_* from the environment
packet = oa.submit(
    "Draft a reply to this customer. Do not promise a date we do not have.",
    task_type="draft_reply",
    context=thread_text,
)
if packet["status"] in ("queued", "running"):
    packet = oa.status(packet["job_id"], wait_s=30)

oa.rate(packet["job_id"], "poor", reason="missed that the price changed")
print(oa.report(days=7))
print(oa.monday_line())
```

`submit` waits at most `wait_max_s` (50 s by default) and returns the packet as it stands; a longer job keeps
running and you poll it with `status`. By default the job runs in a thread of the same process. For a separate
worker, build `OwnersAsk(inline_worker=False)` on the caller side and run `ownersask worker` next to it.

### CLI

```bash
ownersask submit "Summarise this report in five lines" --type report --context-file report.txt
ownersask submit - --type research --queue < question.txt   # queue only
ownersask worker --once                                     # drain the queue
ownersask status 7f3c2a91d0e4 --wait 20
ownersask rate 7f3c2a91d0e4 good
ownersask report --days 7
ownersask report --line
```

The CLI runs the job in its own process. `submit` exits 1 when the packet's status is `failed`, `timed_out`
or `refused`.

### MCP

```json
{
  "mcpServers": {
    "ownersask": {
      "command": "ownersask",
      "args": ["mcp"],
      "env": {"OWNERSASK_BASE_URL": "http://localhost:4000", "OWNERSASK_API_KEY": "sk-..."}
    }
  }
}
```

Tools: `ask(task, task_type, context, model)`, `status(job_id, wait_s)`, `rate(job_id, verdict, reason)`,
`report(days)`.

## Routing

Each task type maps to a model alias on your proxy. The decision and its reason go into the packet, so you
can see why a model was used. The gap report counts by task type and by model, not by route reason.

1. an explicit `model=` override wins (`route_reason: "override"`);
2. else the route table (`"route table: research"`);
3. else the default model (`"default (no route for 'x')"`).

Task types: `answer`, `draft_reply`, `report`, `research`, `other`. Set the table with `OWNERSASK_ROUTES`, for
example `{"research": "mid", "draft_reply": "cheap"}`.

## Ratings and the gap report

Rate a result `good` or `poor` (with a reason). The report groups the last N days by task type, by model and by
gap reason: `failed`, `timed_out`, `budget_refused`, `refused`, `no_answer`, `low_confidence`,
`missing_facts`, `draft_blocked`, `rated_poor`. A job counts once, under its main reason, and up to five example
jobs are listed in all. `report --line` gives one line for a brief, and `monday_line()` returns that line on Mondays only (an empty string on other days), for example:

```
OwnersAsk, last 7 days: 42 jobs, 6 gaps (rated_poor 3, failed 2, low_confidence 1); weakest task type: research (4/9); spent $0.31
```

## Logging

The library never configures Logfire; your application does. With no configuration, spans go nowhere. The CLI
calls `logfire.configure(send_to_logfire="if-token-present", service_name="ownersask", console=False)`, so it
sends traces only when Logfire finds a token: `LOGFIRE_TOKEN`, a `.logfire` credentials folder in the working directory or, in
newer Logfire versions, `LOGFIRE_API_KEY`. Each job is one span (`ownersask job {task_type} on {model}`) with the job id,
route and outcome; a rating is logged later inside that same trace with `gen_ai.evaluation.*` attributes, so a poor
rating sits next to the call that earned it. Set `instrument_openai=True` to also trace the raw model calls.
Used as a library without `logfire.configure()`, Logfire prints a `LogfireNotConfiguredWarning` once; call
`logfire.configure(send_to_logfire=False)` to silence it.

`Settings(tracing=False)` turns all of this off and never imports Logfire. Logfire also installs a pydantic plugin
that loads it in every process using pydantic; set `PYDANTIC_DISABLE_PLUGINS=logfire-plugin` if you do not want that.

## Jobs that never finish

A job left `running` longer than `2 × timeout_s + 60` seconds (its worker process died) is marked
`timed_out` the next time anyone calls `status` or the worker picks up a job. A setting the worker cannot
use (for example a bad `OWNERSASK_MODE`) ends the job as `failed` with the reason in `error`.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `OWNERSASK_BASE_URL` | `http://localhost:4000` | LiteLLM proxy |
| `OWNERSASK_API_KEY` | | the worker's virtual key |
| `OWNERSASK_DB` | `~/.ownersask/jobs.sqlite3` | job table |
| `OWNERSASK_ROUTES` | every type → `cheap` | JSON route table |
| `OWNERSASK_DEFAULT_MODEL` | `cheap` | model for unlisted task types |
| `OWNERSASK_MODE` | `tools` | instructor mode: `tools` or `json` |
| `OWNERSASK_TIMEOUT_S` | `120` | timeout of one model call; a reply that does not fit the schema is retried once, with its own timeout |
| `OWNERSASK_WAIT_MAX_S` | `50` | longest a `submit` / `status` call waits |
| `OWNERSASK_ASK_CAP` | `4000` | longest accepted task text (longer = refused, split it) |
| `OWNERSASK_CONTEXT_CAP` | `12000` | longest accepted context (longer = refused) |
| `OWNERSASK_PACKET_CAP` | `3500` | packet size cap in characters (minimum 500) |
| `OWNERSASK_ALLOWED_DRAFT_TOOLS` | any | comma-separated tools a draft may name |

## Bring your own job system

By default jobs live in SQLite and run on a background thread. An application that already has a job table and
workers can plug them in; the waiting, rating, size cap and gap logic stay the package's.

```python
from ownersask import OwnersAsk, Settings, fit_packet

oa = OwnersAsk(
    Settings(tracing=False, poll_s=1),
    store=MyJobs(),        # your table: add, get, finish, rate, since (see ownersask.JobStore)
    runner=my_queue.push,  # called with the job id; must return at once
    view=my_packet,        # optional: builds what submit() and status() return from the stored job
)
```

- `runner` replaces the built-in worker. Your worker moves the job to `ok`, `failed`, `timed_out` or `refused` in
  your store. If `runner` raises, the job stays queued. OwnersAsk never times out a job your runner owns.
- `view` gets the stored job as a dict. Use `fit_packet(packet, cap, shrink, drops)` in it to keep a hard size cap
  on a packet of your own shape.
- **The draft-only promise is then yours to keep.** The built-in worker has no tools. If your worker has tools, it
  must record writes instead of running them; OwnersAsk cannot check that for you.
- `gap_reasons(job)` lists every reason a job counts as a gap (`gap_of` gives the main one),
  `count_gaps(jobs, group_by=("task_type", "model"))` counts them, and `unrated(jobs)` names the newest `ok` jobs
  nobody rated (8 by default).

## How this differs

No single tool we found does the whole pattern; several do one part of it well.

- **PAL MCP (`clink`, `consensus`)** delegates to other model CLIs and returns their report, across more
  providers than this. It has no packet cap, draft-only mode, job id, dollar cap, rating or gap report.
- **Claude Code subagents with a model override** do the same delegation inside one session, with no output
  cap, budget, rating or report across sessions.
- **Anthropic's advisor tool** works the other way round: a cheap executor consults an expensive advisor.
  **Amp's oracle** is an expensive second opinion.
- **Aider's architect/editor** is a fixed two-model pipeline for code edits.
- **OpenAI Agents SDK `needs_approval` and LangGraph `interrupt()`** pause before a tool runs. Here the worker
  has no tools at all; its drafts are re-issued by the parent through the parent's own gates.
- **LiteLLM budgets** are the standard dollar cap, and OwnersAsk uses them, but they report spend, not how
  good the results were per task type.
- **RouteLLM and FrugalGPT** route or cascade by predicted difficulty. OwnersAsk routes by a table you own
  and uses ratings to tell you when to change it.
- **MCP Tasks (SEP-1686)** standardise an async task id. OwnersAsk's job id plays that role today.

The parts that are rarest elsewhere: the capped packet with status, missing facts, confidence and route; drafts
that are never executed; and the good/poor ratings feeding a weekly gap report by task type and model.

## Development

```bash
pip install -e ".[test,mcp]"
pytest
```

The tests run against a small fake LiteLLM server on localhost; they need no network and no API key.

## License

MIT
