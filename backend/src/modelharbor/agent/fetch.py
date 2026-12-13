"""Fetch one file of a locked artifact from its source into a folder.

This is the only place weights cross the network. The token comes from the agent's
environment (through settings); it is never put on a job, a command line or a log line.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from modelharbor.agent.transfer import Cancelled, TransferError


class Fetch(Protocol):
    def __call__(self, repo: str, revision: str, path: str, directory: Path,
                 progress: Callable[[int], None]) -> None:
        """Write `path` of `repo` at `revision` to `directory / path`. May resume a partial
        file left in `directory` by an earlier attempt. `progress` receives byte counts and
        may raise to stop the fetch."""


def hf_fetcher(endpoint: str | None, token: str | None) -> Fetch:
    from huggingface_hub import hf_hub_download
    from huggingface_hub.errors import (
        EntryNotFoundError,
        GatedRepoError,
        HfHubHTTPError,
        RepositoryNotFoundError,
        RevisionNotFoundError,
    )
    from huggingface_hub.utils import tqdm as hub_tqdm

    try:  # IPv4 when the source's IPv6 addresses do not connect (issue 96)
        from modelharbor.agent import hubnet
    except ImportError:  # pragma: no cover - needs huggingface_hub's own HTTP client
        pass
    else:
        hubnet.install()

    def fetch(repo: str, revision: str, path: str, directory: Path,
              progress: Callable[[int], None]) -> None:
        class Bar(hub_tqdm):
            def __init__(self, *args, **kwargs):
                kwargs["disable"] = True  # no console output from a service
                super().__init__(*args, **kwargs)

            def update(self, n=1):
                if n and n > 0:
                    progress(int(n))
                return super().update(n)

            # Large files arrive through Xet, which reports bytes written to the file and
            # bytes transferred over the network. Having these two methods makes the
            # library send the transferred count here instead of to a second bar's
            # update(), so only written bytes are counted.
            def update_transfer(self, n=1):
                return None

            def set_transfer_postfix_str(self, *args, **kwargs):
                return None

        try:
            hf_hub_download(repo_id=repo, filename=path, revision=revision,
                            local_dir=directory, token=token, endpoint=endpoint,
                            tqdm_class=Bar)
        except (Cancelled, TransferError):
            raise
        except GatedRepoError as e:
            raise TransferError(
                f"{repo} is gated: the agent needs HF_TOKEN set to a token with access"
            ) from e
        except (RepositoryNotFoundError, RevisionNotFoundError, EntryNotFoundError) as e:
            raise TransferError(f"{path} was not found in {repo} at {revision[:10]}") from e
        except HfHubHTTPError as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            if status in (401, 403):
                raise TransferError(
                    f"the source refused access to {repo}: set HF_TOKEN to a token with access"
                ) from e
            raise TransferError(f"the source answered {status} for {path}") from e
        except OSError:
            raise
        except Exception as e:  # network errors differ by HTTP backend; never log the token
            raise TransferError(f"fetching {path} failed: {type(e).__name__}") from e

    return fetch
