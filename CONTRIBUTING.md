# Contributing

Issues and PRs are welcome. The project is small on purpose.

- **Run the tests before every PR:** `scripts/test.sh` (offline: no Feishu credentials, agent CLIs, API keys or network).
- **Adding a backend** (a new CLI or API): subclass `agent_bridge.backends.base.Backend` (or `CliBackend` for a
  subprocess), implement `run(req) -> RunResult`, register it in `agent_bridge/backends/__init__.py`, and add a case to
  `tests/test_backends.py` using a fake executable or local stub server. A backend must respect `req.timeout` as a
  *wall-clock* deadline; use `procs.run_process` for subprocesses.
- **Never commit** `apps.json`, `config.json`, `.env`, `bridge.db` or logs (they are in `.gitignore`). Do not paste real
  chat ids (`oc_…`), open ids (`ou_…`), app ids (`cli_…`) or tokens into issues, tests or fixtures; `fake.py` has the
  placeholders to use.
- Keep the core dependency list at `lark-oapi` + `requests`. Python 3.10+.
- Style: plain Python, short functions, comments that explain *why* (especially for anything timing- or
  network-related; those bugs were expensive).
