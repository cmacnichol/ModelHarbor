"""How Alembic runs the migrations: on the connection and in the transaction that
modelharbor/schema.py gives it, never on one of its own."""

from alembic import context

from modelharbor.schema import VERSION_TABLE

given = context.config.attributes


def render_item(kind, item, _autogen):
    """A migration does not import the models, which change after it: a type of theirs is
    written as the database's own."""
    if kind == "type" and type(item).__module__.startswith("modelharbor."):
        return f"sa.{item.impl!r}"
    return False


context.configure(connection=given["connection"], target_metadata=given["target"],
                  version_table=VERSION_TABLE, transactional_ddl=True, render_as_batch=True,
                  render_item=render_item)
with context.begin_transaction():
    context.run_migrations()
