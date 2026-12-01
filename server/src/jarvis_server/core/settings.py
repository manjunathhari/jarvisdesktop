"""A person's own settings for JARVIS (migration 0018): for now, the humour level.

The humour level is a percentage, 0 (no jokes) to 100. A person who has never set it is at
`DEFAULT_HUMOUR`. It is read into every turn's prompt (`prompt.build`) and set by voice through
the `set_humour` tool (`core.turn`). Every function takes the person: nothing in a tool call
names whose setting it is.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import psycopg

DEFAULT_HUMOUR = 20
HUMOUR_MIN = 0
HUMOUR_MAX = 100


def valid_humour(percent: object) -> bool:
    """Whether `percent` is a whole number from 0 to 100 (a bool is not a number here)."""
    return (
        isinstance(percent, int)
        and not isinstance(percent, bool)
        and HUMOUR_MIN <= percent <= HUMOUR_MAX
    )


def humour_of(conn: psycopg.Connection[Any], person_id: UUID) -> int:
    """The person's humour level; `DEFAULT_HUMOUR` when they have never set one."""
    row = conn.execute(
        "SELECT humour FROM conv.person_settings WHERE person_id = %s", (person_id,)
    ).fetchone()
    return DEFAULT_HUMOUR if row is None else int(row[0])


def set_humour(conn: psycopg.Connection[Any], person_id: UUID, percent: int) -> None:
    """Store the person's humour level. Raises ValueError for anything but 0 to 100."""
    if not valid_humour(percent):
        raise ValueError("humour is a whole number from 0 to 100")
    conn.execute(
        "INSERT INTO conv.person_settings (person_id, humour) VALUES (%s, %s)"
        " ON CONFLICT (person_id) DO UPDATE SET humour = EXCLUDED.humour, updated_at = now()",
        (person_id, percent),
    )
