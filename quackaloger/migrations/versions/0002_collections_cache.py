"""collections, sort keys and provider cache

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-14 20:00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
import sqlmodel


revision: str = '0002'
down_revision: Union[str, None] = '0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('collection',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('source_id', sa.Integer(), nullable=False),
    sa.Column('vertical', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('key', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('title', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('data', sa.JSON(), nullable=False),
    sa.Column('created_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
    sa.Column('updated_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
    sa.ForeignKeyConstraint(['source_id'], ['source.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('source_id', 'key', name='uq_collection_source_key')
    )
    with op.batch_alter_table('collection', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_collection_source_id'), ['source_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_collection_vertical'), ['vertical'], unique=False)
        batch_op.create_index(batch_op.f('ix_collection_key'), ['key'], unique=False)
        batch_op.create_index(batch_op.f('ix_collection_title'), ['title'], unique=False)

    op.create_table('providercache',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('provider', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('key', sqlmodel.sql.sqltypes.AutoString(), nullable=False),
    sa.Column('value', sa.JSON(), nullable=True),
    sa.Column('fetched_at', sqlmodel.sql.sqltypes.UTCDateTime(), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('provider', 'key', name='uq_cache_provider_key')
    )
    with op.batch_alter_table('providercache', schema=None) as batch_op:
        batch_op.create_index(batch_op.f('ix_providercache_provider'), ['provider'], unique=False)
        batch_op.create_index(batch_op.f('ix_providercache_fetched_at'), ['fetched_at'], unique=False)

    with op.batch_alter_table('item', schema=None) as batch_op:
        batch_op.add_column(sa.Column('collection_id', sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column('sort_key', sqlmodel.sql.sqltypes.AutoString(), nullable=False,
                                      server_default=''))
        batch_op.create_index(batch_op.f('ix_item_collection_id'), ['collection_id'], unique=False)
        batch_op.create_index(batch_op.f('ix_item_sort_key'), ['sort_key'], unique=False)

    with op.batch_alter_table('linkrecord', schema=None) as batch_op:
        batch_op.add_column(sa.Column('shared', sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table('linkrecord', schema=None) as batch_op:
        batch_op.drop_column('shared')
    with op.batch_alter_table('item', schema=None) as batch_op:
        batch_op.drop_index(batch_op.f('ix_item_sort_key'))
        batch_op.drop_index(batch_op.f('ix_item_collection_id'))
        batch_op.drop_column('sort_key')
        batch_op.drop_column('collection_id')
    op.drop_table('providercache')
    op.drop_table('collection')
