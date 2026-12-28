"""Fetch one file of a locked artifact from its source into a folder.

This is the only place weights cross the network. The token comes from the agent's
environment (through settings); it is never put on a job, a command line or a log line.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from modelharbor.agent.transfer import Cancelled, TransferError, network_error


class Fetch(Protocol):
    def __call__(self, repo: str, revision: str, path: str, directory: Path,
                 progress: Callable[[int], None]) -> None:
        """Write `path` of `repo` at `revision` to `directory / path`. May resume a partial
        file left in `directory` by an earlier attempt. `progress` receives byte counts and
        may raise to stop the fetch."""


def client_errors() -> tuple[type[BaseException], ...]:
    """The network errors of every HTTP client installed here: which one `huggingface_hub`
    uses depends on its version (httpx2, httpx or requests)."""
    httpx = ("NetworkError", "TimeoutException", "RemoteProtocolError", "ProxyError")
    found: list[type[BaseException]] = []
    for client, names in (("httpx2", httpx), ("httpx", httpx),
                          ("requests", ("ConnectionError", "Timeout"))):
        try:
            module = importlib.import_module(client)
        except ImportError:
            continue
        found += [getattr(module, name) for name in names]
    return tuple(found)


def hf_fetcher(endpoint: str | None, token: str | None) -> Fetch:
    from huggingface_hub import hf_hub_download
    from huggingface_hub.errors import (
        EntryNotFoundError,
        GatedRepoError,
        HfHubHTTPError,
        LocalEntryNotFoundError,
        OfflineModeIsEnabled,
        RepositoryNotFoundError,
        RevisionNotFoundError,
    )
    from huggingface_hub.utils import tqdm as hub_tqdm

    network = client_errors()
    wait_asked = None
    try:  # IPv4 when the source's IPv6 addresses do not connect (issue 96)
        from modelharbor.agent import hubnet
    except ImportError:  # pragma: no cover - a huggingface_hub without httpx2
        pass
    else:
        hubnet.install()
        wait_asked = hubnet.retry_after

    def temporary(e: BaseException) -> bool:
        """The network, a timeout, or a server that broke off the exchange."""
        if isinstance(e, OfflineModeIsEnabled):
            return False   # a setting of this machine
        return network_error(e) or isinstance(e, network)

    def answered(e: Exception, repo: str, path: str) -> TransferError:
        """What an error status from the source means for the job."""
        response = getattr(e, "response", None)
        status = getattr(response, "status_code", None)
        if status in (401, 403):
            return TransferError(
                f"the source refused access to {repo}: set HF_TOKEN to a token with access")
        again = status is not None and (status in (408, 429) or status >= 500)
        return TransferError(
            f"the source answered {status} for {path}", temporary=again,
            retry_after=wait_asked(response.headers) if again and wait_asked else None)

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
        except LocalEntryNotFoundError as e:
            # What the library raises when its first request for a file failed, whatever
            # the failure was: the cause says which.
            cause = e.__cause__
            if isinstance(cause, HfHubHTTPError):
                raise answered(cause, repo, path) from e
            if cause is not None and temporary(cause):
                raise TransferError(
                    f"the source could not be reached for {path}: {type(cause).__name__}",
                    temporary=True) from e
            why = f": {type(cause).__name__}" if cause is not None else ""
            raise TransferError(f"{path} could not be looked up in {repo}{why}") from e
        except (RepositoryNotFoundError, RevisionNotFoundError, EntryNotFoundError) as e:
            raise TransferError(f"{path} was not found in {repo} at {revision[:10]}") from e
        except HfHubHTTPError as e:
            raise answered(e, repo, path) from e
        except OSError:
            raise
        except Exception as e:  # network errors differ by HTTP backend; never log the token
            raise TransferError(f"fetching {path} failed: {type(e).__name__}",
                                temporary=temporary(e)) from e

    return fetch
