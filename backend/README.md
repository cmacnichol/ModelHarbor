# ModelHarbor

Browse, catalog and tier local LLMs for a self-hosted inference server. ModelHarbor searches Hugging Face, keeps one catalog of every model and every copy of it, and moves the copies between storage tiers.

The package has these commands:

| Command | What it runs |
|---|---|
| `modelharbor` | The service, with the web UI when the package was built with it |
| `modelharbor-agent` | The host agent, which does the file work on the machine that holds the files |
| `modelharbor-mcp` | The MCP server |
| `modelharbor-to-postgres` | A one-time copy of an SQLite database into PostgreSQL. Needs the `postgres` extra |

How to install and use it: the [README of the repository](https://github.com/cmacnichol/ModelHarbor#readme) and the [guides](https://github.com/cmacnichol/ModelHarbor/blob/main/docs/guides/README.md). What each version contains: the [changelog](https://github.com/cmacnichol/ModelHarbor/blob/main/CHANGELOG.md).

MIT licence.
