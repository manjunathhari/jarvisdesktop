"""A person's own settings for JARVIS: for now, the humour level (brief "butler-humour").

Approved by the owner on 1 Dec 2026.

- `conv.person_settings` holds one row per person who has changed a setting. `humour` is a
  percentage, 0 to 100; a person with no row is at the default (20, `core.settings`).
  `updated_at` is when it last changed.
- jarvis_app may SELECT, INSERT and UPDATE it, and nothing may DELETE. jarvis_gateway, which has
  USAGE on the schema, has no access to the table.

Downgrade refuses once a setting is stored (nothing is destroyed); otherwise it drops the table.

Revision ID: 0018
Revises: 0017
"""

from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
    CREATE TABLE conv.person_settings (
        person_id   uuid PRIMARY KEY REFERENCES ledger.person(id),
        humour      integer NOT NULL DEFAULT 20 CHECK (humour BETWEEN 0 AND 100),
        updated_at  timestamptz NOT NULL DEFAULT now()
    );

    REVOKE ALL ON conv.person_settings FROM PUBLIC;
    GRANT SELECT, INSERT, UPDATE ON conv.person_settings TO jarvis_app;
    """)


def downgrade() -> None:
    op.execute("""
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM conv.person_settings) THEN
            RAISE EXCEPTION 'person settings exist; 0018 cannot be undone without destroying them';
        END IF;
    END $$;
    DROP TABLE conv.person_settings;
    """)
