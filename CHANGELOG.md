# Changelog

## 0.3.0

One set of code: the package is now exactly what runs in one owner's company every day. **Several features are gone; read "Removed since
0.2" in the README before you update.** `ownersask==0.2.0` stays available.

- **New: `Reader`.** A cheap model reads failed logs, finds files and writes first drafts, and the caller gets a short packet. It sends only
  the lines around a failure, keeps closed files back, names a path the model made up, and switches a kind of reading off after three poor
  answers in ten. `serve` answers its requests in the process that has the model client.
- **New:** `model` may be a list, tried in turn; `route_reason` says why a spare was asked. `switched_off(jobs)` is the brake by itself.
- `import ownersask` needs the standard library only; Logfire is no longer a dependency. instructor 1.15.3 or newer is required, because older
  versions do not try again after a reply that does not fit.
- **Gone:** the command line tool, the MCP server, the route table, settings from the environment, tracing, creating and reading LiteLLM keys,
  the tool-call mode, `report`, `monday_line`, `gap_of`, the queue worker (`inline_worker`, `run_next`).
- `submit` needs a `model` unless you bring your own runner. Its default `task_type` is `other`. `rate` returns the job id and the rating.
- "ExceededBudget: User over budget" no longer counts as the key's own daily budget.
- A job table of 0.2 keeps working.

## 0.2.0

Bring your own job store, runner and packet view; tracing can be switched off.

## 0.1.0

First release.
