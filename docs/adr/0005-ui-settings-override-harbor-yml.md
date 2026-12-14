# Settings saved in the UI override harbor.yml

Some values can be set both in `config/harbor.yml` and on the Settings page: the inference host's memory and budget, the automation defaults, the update interval and, since issue 138, the provider the assistant's LLM calls go to. We decided that a value saved in the UI is stored in the database and overrides the file's value, and that a reset control on the page removes the saved value so the file's value is in force again. The file supplies defaults and a fresh install's starting point; the user changes a running service without editing a file or restarting it. Decided in a grilling session on 2026-12-13.

- **Where.** The saved value is a row in the `setting` table, one key per section (`hardware`, `automation`, `llm_provider`). No row means the file is in force; there is never a copy of the file's value in the database. The automation section's file-backed fields (idle days, update interval) are reset one by one instead: left empty, they take the file's default.
- **Shown.** The page says where each value comes from (set here, or the config file) and, when a value is set here, what the file says, so the user can see what a reset goes back to.
- **Protected.** Saving and resetting are not reads, so with `MODELHARBOR_ADMIN_TOKEN` set each needs the admin token (`api/auth.py`).
- **Secrets are never settings.** A key or password stays in the environment ([AGENTS.md](../../AGENTS.md), "Secrets"). The page names the variable and says whether it is set; it never stores, accepts or shows its value.

## Considered options

- **The file wins; the UI shows it read-only.** Rejected: changing the gateway URL or the workload name would need file access and a restart, which a containerized deployment makes awkward.
- **The UI writes harbor.yml.** Rejected: the file may be read-only (a mounted config), comments and layout would be lost, and the service would need write access to its own configuration.
- **Per-field overrides for the provider and the memory budget.** Rejected for now: each is saved and reset as a whole, which keeps one rule and one reset control per section.

## Consequences

- Editing `harbor.yml` has no effect on a section that has a saved value until the user resets it in Settings; the page says so by showing the file's values next to the saved ones.
- Database backups carry the saved settings; a fresh database starts from the file again.
- Values read only at start (tiers seed an empty database; `local_roots`, `database_url`, `agents`) are not settings in this sense and stay file-only.
