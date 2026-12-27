# Security

Please report a security problem privately through "Report a vulnerability" on the Security tab of the GitHub repository, not in a public
issue. These count as one: text that leaves although `clean` raised or `closed` named the file, a draft that is executed or marked as
executed, a draft outside `allowed_draft_tools` that reaches the packet, and a packet over its cap.

What to know before you run it:

- `ownersask` opens one kind of connection: to the LiteLLM proxy at the `base_url` you set, and from there the text goes to the model you
  name. It starts one program: `git grep`, for `find`.
- What a model may see is your decision, in `clean`, `closed`, `may_log` and `may_draft`. `find` lists the names of closed files too.
- The job table keeps every task, context and packet as readable text. It is not encrypted, nothing is deleted from it, and the file gets
  the default rights of your user account, so other accounts on the machine may be able to read it.
- A packet is written by a model that may have read text from strangers. Treat its answer and drafts as data, and check a draft before you
  run it.
