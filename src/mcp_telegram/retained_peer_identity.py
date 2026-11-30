"""Last positively observed public identity, scoped to the observing account."""

import sqlite3

from .dialog_identity_contracts import DialogIdentityObservation
from .sync_transactions import require_write_transaction


def _valid_peer_value(owner: int, entity: int, field: str, value: object) -> bool:
    if owner <= 0 or entity <= 0 or entity == owner:
        return False
    return field in {"name", "username"} and isinstance(value, str) and bool(value.strip())


def retain_peer_field(  # noqa: PLR0913, PLR0917 - original observation evidence belongs together
    conn: sqlite3.Connection,
    owner: int,
    entity: int,
    field: str,
    value: object,
    observed_at: int | None,
    source: str,
    order: int | None,
) -> None:
    """Remember only a positively accepted field with its original evidence."""
    require_write_transaction(conn)
    if not _valid_peer_value(owner, entity, field, value):
        return
    if observed_at is None or observed_at < 0 or order is None or order <= 0:
        return
    conn.execute(
        "INSERT INTO retained_peer_identity(owner_account_id,entity_id,field,value,observed_at,source,observation_order) "
        "SELECT ?,?,?,?,?,?,? WHERE EXISTS (SELECT 1 FROM dialog_directory_state WHERE singleton=1 AND account_id=?) "
        "AND NOT EXISTS (SELECT 1 FROM dialog_fact_observations WHERE dialog_id=? AND field=? AND observation_order>?) "
        "ON CONFLICT(owner_account_id,entity_id,field) DO UPDATE SET "
        "value=excluded.value,observed_at=excluded.observed_at,source=excluded.source,"
        "observation_order=excluded.observation_order WHERE excluded.observation_order>retained_peer_identity.observation_order",
        (owner, entity, field, value, observed_at, source, order, owner, entity, field, order),
    )


def retain_observed_identity(
    conn: sqlite3.Connection, owner: int, identity: DialogIdentityObservation, order: int | None
) -> None:
    if identity.retain_public_name:
        retain_peer_field(
            conn, owner, identity.dialog_id, "name", identity.name, identity.observed_at, identity.source, order
        )
    if identity.retain_username:
        retain_peer_field(
            conn, owner, identity.dialog_id, "username", identity.username, identity.observed_at, identity.source, order
        )
