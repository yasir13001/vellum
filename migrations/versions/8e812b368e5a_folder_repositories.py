"""folder repositories

Adds a tree to every commit, so a repository can hold a folder of files rather
than exactly one document.

Existing repositories are migrated rather than special-cased: each is marked as
a `document` repository and every one of its commits gets a one-entry tree
pointing at the blob it already had. After this runs there is a single model —
"a commit contains files" — with no legacy shape to remember.

Revision ID: 8e812b368e5a
Revises: 699dcdf7418e
Create Date: 2026-08-11 12:15:37.284923
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# Alembic renders JSONB columns as `postgresql.JSONB(astext_type=Text())` with a
# bare `Text`, which it does not import itself. Importing it here keeps every
# generated migration runnable without hand-editing.
from sqlalchemy import Text  # noqa: F401

revision: str = '8e812b368e5a'
down_revision: str | None = '699dcdf7418e'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FILE_TYPES = ('docx', 'xlsx', 'pptx', 'pdf', 'jpeg', 'png', 'gif', 'svg', 'webp')
_ILLEGAL = '<>:"|?*\\/'


def _document_path(name: str, file_type: str) -> str:
    """Mirror of app.services.repositories._document_path.

    Deliberately duplicated: a migration has to keep working when the
    application code it was written against has moved on.
    """
    suffix = f'.{file_type}'
    stem = name[: -len(suffix)] if name.lower().endswith(suffix) else name
    cleaned = ''.join('-' if character in _ILLEGAL else character for character in stem).strip()
    cleaned = cleaned.rstrip('. ') or 'document'
    return f'{cleaned}{suffix}'


def upgrade() -> None:
    op.create_table(
        'commit_entries',
        sa.Column('commit_id', sa.Uuid(), nullable=False),
        sa.Column('path', sa.String(length=1024), nullable=False),
        sa.Column('content_hash', sa.String(length=64), nullable=False),
        sa.Column(
            'file_type',
            sa.Enum(*FILE_TYPES, name='filetype', native_enum=False, length=8),
            nullable=False,
        ),
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(['commit_id'], ['commits.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['content_hash'], ['blobs.content_hash'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('commit_id', 'path', name='uq_commit_entries_path'),
    )
    with op.batch_alter_table('commit_entries', schema=None) as batch_op:
        batch_op.create_index('ix_commit_entries_commit', ['commit_id'], unique=False)

    with op.batch_alter_table('commits', schema=None) as batch_op:
        # Folder commits keep their content in the tree, not in a single blob.
        batch_op.alter_column('content_hash', existing_type=sa.VARCHAR(length=64), nullable=True)

    with op.batch_alter_table('repositories', schema=None) as batch_op:
        # server_default so existing rows are valid the moment the column exists;
        # it is dropped again below so the application decides the value from now on.
        batch_op.add_column(
            sa.Column(
                'kind',
                sa.Enum('document', 'folder', name='repositorykind', native_enum=False, length=16),
                nullable=False,
                server_default='document',
            )
        )
        batch_op.alter_column('file_type', existing_type=sa.VARCHAR(length=8), nullable=True)

    _backfill_trees()

    with op.batch_alter_table('repositories', schema=None) as batch_op:
        batch_op.alter_column('kind', server_default=None)


def _backfill_trees() -> None:
    """Give every existing commit the one-entry tree it implicitly always had."""
    connection = op.get_bind()
    rows = connection.execute(
        sa.text(
            """
            SELECT c.id AS commit_id, c.content_hash, r.name, r.file_type
            FROM commits AS c
            JOIN repositories AS r ON r.id = c.repository_id
            WHERE c.content_hash IS NOT NULL
            """
        )
    ).fetchall()

    if not rows:
        return

    # A typed table rather than raw text: SQLAlchemy then renders UUIDs the way
    # each dialect wants them - 32-character hex on SQLite, native uuid on
    # Postgres - which raw bind parameters would get wrong on one or the other.
    entries = sa.table(
        'commit_entries',
        sa.column('id', sa.Uuid()),
        sa.column('commit_id', sa.Uuid()),
        sa.column('path', sa.String()),
        sa.column('content_hash', sa.String()),
        sa.column('file_type', sa.String()),
    )

    connection.execute(
        entries.insert(),
        [
            {
                'id': uuid.uuid4(),
                # SQLite hands back 32-character hex, Postgres a UUID object;
                # UUID() accepts either spelling of the same value.
                'commit_id': uuid.UUID(str(row.commit_id)),
                'path': _document_path(row.name, row.file_type),
                'content_hash': row.content_hash,
                'file_type': row.file_type,
            }
            for row in rows
        ],
    )


def downgrade() -> None:
    connection = op.get_bind()
    folders = connection.execute(
        sa.text("SELECT COUNT(*) FROM repositories WHERE kind = 'folder'")
    ).scalar_one()
    if folders:
        # Their contents cannot be expressed by a single blob per commit, so
        # downgrading would silently discard files. Refuse instead.
        raise RuntimeError(
            f'cannot downgrade: {folders} folder repositories would lose their files. '
            'Delete or export them first.'
        )

    with op.batch_alter_table('commit_entries', schema=None) as batch_op:
        batch_op.drop_index('ix_commit_entries_commit')
    op.drop_table('commit_entries')

    with op.batch_alter_table('commits', schema=None) as batch_op:
        batch_op.alter_column('content_hash', existing_type=sa.VARCHAR(length=64), nullable=False)

    with op.batch_alter_table('repositories', schema=None) as batch_op:
        batch_op.alter_column('file_type', existing_type=sa.VARCHAR(length=8), nullable=False)
        batch_op.drop_column('kind')
