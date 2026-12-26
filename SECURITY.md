# Security

Please report a security problem privately through "Report a vulnerability" on the Security tab of the GitHub
repository, not in a public issue. A draft that gets executed, or a draft outside `allowed_draft_tools` that reaches
the packet as a ready-made call, counts as one.

What to know before you run it:

- The task and its context go to the LiteLLM proxy at `OWNERSASK_BASE_URL`, and from there to the model you route to.
- The job table keeps every task, context and packet as readable text. It is not encrypted, nothing is deleted from it,
  and the file gets the default rights of your user account, so other accounts on the machine may be able to read it.
- Traces go to Logfire only when it is configured with a token. They hold job facts and the reason given with a rating;
  with `instrument_openai=True` they also hold the raw model calls.
- `ownersask key` sends the LiteLLM master key only to the proxy, and prints the new worker key on the screen.
- A packet is written by a model that may have read text from strangers. Treat its answer and drafts as data, and check
  a draft before you run it.
