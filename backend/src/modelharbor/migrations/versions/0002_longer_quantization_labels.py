"""Give GGUF entries the whole quantization label of their files (issue 376).

``Q4_K_P``, ``Q3_K_XXS``, ``Q3_K_XS`` and ``Q3_K_XXL`` were read as ``Q4_K`` and ``Q3_K``. The
update check, a repeated download and a scan find an entry by its label, so the stored one has
to be what the parser says now. The alias stays. An entry whose files do not all carry the same
longer label keeps the one it has: it is two builds merged into one.
"""

import logging
import re

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"

log = logging.getLogger("modelharbor.db")

# The parser's rule as it is at this version, written out: the last token of the path counts.
_LABEL = re.compile(r"(?<![A-Za-z0-9])(Q[2-8]_K(?:_(?:XXS|XXL|XS|XL|L|M|S|P))?)(?![A-Za-z0-9])",
                    re.IGNORECASE)
_ADDED = re.compile(r"Q[2-8]_K_(?:XXS|XXL|XS|P)")
# A companion table has a label of its own, which is not the build's.
_TABLE = re.compile(r"(?<![A-Za-z0-9])e?ngram(?![A-Za-z0-9])", re.IGNORECASE)

artifact = sa.table("artifact", *map(sa.column, ("id", "alias", "source", "format",
                                                 "quantization")))
artifact_file = sa.table("artifact_file", *map(sa.column, ("artifact_id", "path")))
found = sa.table("found_model", *map(sa.column, ("id", "tier_id", "path", "key", "format",
                                                 "quantization")),
                 sa.column("files", sa.JSON))


def _label(paths: list[str], stored: str) -> str | None:
    """The longer label all model files in `paths` carry, or None. Projectors and companion
    tables are no model files."""
    labels = set()
    for path in paths:
        name = path.rsplit("/", 1)[-1].lower()
        if not name.endswith(".gguf") or "mmproj" in name or _TABLE.search(name):
            continue
        tokens = _LABEL.findall(path)
        labels.add(tokens[-1].upper() if tokens else None)
    label = labels.pop() if len(labels) == 1 else None
    fits = label and _ADDED.fullmatch(label) and label.startswith(f"{stored.upper()}_")
    return label if fits else None


def upgrade() -> None:
    conn = op.get_bind()
    short = [f"Q{n}_K" for n in range(2, 9)]
    for row in conn.execute(sa.select(artifact).where(
            artifact.c.format == "gguf", artifact.c.source != "local",
            artifact.c.quantization.in_(short))).all():
        paths = conn.scalars(sa.select(artifact_file.c.path).where(
            artifact_file.c.artifact_id == row.id)).all()
        if label := _label(list(paths), row.quantization):
            conn.execute(artifact.update().where(artifact.c.id == row.id)
                         .values(quantization=label))
            log.info("%s: quantization label %s is now %s", row.alias, row.quantization, label)
    # A found model is known by tier, folder and key, so an ignored one stays ignored.
    for row in conn.execute(sa.select(found).where(
            found.c.format == "gguf", found.c.key.in_(short))).all():
        label = _label([f["path"] for f in row.files or []], row.key)
        if label and not conn.scalar(sa.select(sa.func.count()).select_from(found).where(
                found.c.tier_id == row.tier_id, found.c.path == row.path, found.c.key == label)):
            conn.execute(found.update().where(found.c.id == row.id)
                         .values(key=label, quantization=label))
