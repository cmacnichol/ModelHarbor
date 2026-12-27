"""Write the migration for what the models declare and the migrations do not make yet
(docs/architecture.md, "Schema version"):

    uv run python scripts/new_migration.py "Add the column artifact.example"

The file is a draft to read and finish: what Alembic cannot see is listed in that section.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from alembic import command
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from modelharbor import schema
from modelharbor.catalog import models  # noqa: F401  (declares the tables)
from modelharbor.db import Base


def write(message: str) -> Path:
    """Compare the models with a new database at the last version, and write the next one."""
    number = f"{int(schema.versions()[-1]) + 1:04}"
    with tempfile.TemporaryDirectory() as folder:
        engine = create_engine(f"sqlite:///{Path(folder, 'last.db').as_posix()}",
                               poolclass=NullPool)
        schema.upgrade(engine)
        with engine.connect() as conn:
            script = command.revision(schema.config(conn, Base.metadata), message,
                                      autogenerate=True, rev_id=number,
                                      version_path=schema.VERSIONS[-1].as_posix())
    path = Path(script.path)
    path.write_text(path.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    return path


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1].startswith("-"):
        sys.exit(__doc__)
    print(write(sys.argv[1]))
