# Platform acceptance, 2026-12-16

Base revision `112b46b`. See [macOS #94](https://github.com/cmacnichol/ModelHarbor/issues/94) and [Linux #95](https://github.com/cmacnichol/ModelHarbor/issues/95) for individual section results. This was a follow-up to the previous platform runs. It does not certify every item in [#92](https://github.com/cmacnichol/ModelHarbor/issues/92) or the production deployment.

## Automated evidence

| Environment | Backend | Browser |
| --- | --- | --- |
| Windows | 1,386 passed, 9 skipped. With the launcher fix, 1,387 passed, 9 skipped | Edge passed |
| macOS 27.2.1 arm64, Python 3.15.3 | 1,385 passed, 8 skipped, one warning finalizing the deliberately broken stream in the ready test | Chromium passed |
| Ubuntu 24.04.5 x86_64, Python 3.12.3 | SQLite 1,386 passed, 7 skipped. PostgreSQL 18 in Docker 1,385 passed, 8 skipped | Chromium passed |

Ruff, 22 frontend tests and the production build passed on each OS. The browser test used the built UI, a test source and a local worker to verify that Download again preserves the removed alias, variant and commit. The suites cover registry rollback and Hold revision, stale source selection at approval, claim and retry, portable filenames, overlapping worker and scan passes, unknown loads and single-use refresh approval. These cases used fixtures.

## Live evidence

- **Service and packaging.** Installed wheels on both hosts served the UI on loopback and logged the missing config location and default selection. A separate agent process reported an unwritable folder. The check exited 1 for a failed probe, 0 for an explicitly read-only tier and 2 for unreadable agent configuration. The Linux container served the UI and tiers API as a non-root user. The Linux migration from `b441c3b` preserved three verified copy records and three sentinel files, split absolute paths and respected an override and host-only tier.
- **Downloads.** Both hosts resolved mixed-case requests through Hugging Face, verified small GGUF and vision downloads and archive copies, and returned 409 for the same verified destination. A different destination was accepted. On macOS the agent also verified an MLX repository. The stepped GGUF reader returned hints and stopped before the end of the tensor descriptors on four files. Agents removed all downloaded scratch copies.
- **Linux storage.** The host agent reported the stopped loopback NFS server unreachable in 10.05 seconds and recovered after restart. In a separate test an unmount after claim returned the running job to queued in 0.33 seconds. Both the Agents and Tiers APIs reflected the outage. Remount and normal agent passes completed the job within 11.4 seconds of the start. A full tmpfs failed a copy with errno 28, left only the marker and succeeded on retry. A scan found both case-distinct folders. Registry import accepted case-distinct aliases while the download API required lowercase.
- **Mac privacy.** The [deployment guide](../../deploy/agent/macos/README.md) records the grant and upgrade result. The upgraded environment ran the actual agent write probe from a system LaunchDaemon on both shares. The production agent was not installed.
- **oMLX 0.8.6rc2.** A scratch instance discovered the MLX copy with its model directory at the serving folder’s `hf` child. Inference returned 200. The agent reported the folder, the Library refused removal, and an automatic refresh deferred while loaded. The immediate refresh path unloaded the model and cleared the refusal. An idle reload also passed. The approval API was exercised separately in tests.
- **llama-swap v283.** On both hosts an operator bearer key could read both status endpoints and received 403 on the inference model list. A separate inference key started a real wrapper with no model flag through `ready`. The Library linked the active alias and refused removal. Killing the scratch parent during a queued wait freed the port in under a second, returned 7 and kept the request. The Mac’s installed config validated with a temporary environment key. Its service was stopped, so live calls used an isolated instance.
- **Launcher fix (#97).** The original check skipped a macro that names the agent executable while the model was idle. After the local fix, the real file produced one unknown alias against the empty scratch catalog and the known test entry passed. The 51 targeted tests passed on each OS. The fix needs a merged-revision retest.

## Remaining checks

The small scratch assistant did not produce four usable replies. Invalid output was rejected with 502, and some calls returned 503. Repeat with a capable provider. The Linux NFS result does not establish recovery from a stalled Windows or macOS network share. No shared storage outage, host reboot, sleep cycle, production engine reload or gateway change was performed.

Other open coverage includes full interactive browser and move-request scenarios, service-account and systemd mode combinations, all upgrade sources, LM Studio, and the remaining llama-swap shutdown and revision cases. Keep the platform issues open until those checks are reconciled.
