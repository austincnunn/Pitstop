"""add users.phone_number and sms_messages

Revision ID: a9c4e7b2d5f1
Revises: f8c3d1a6b9e2
Create Date: 2026-12-23 00:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = 'a9c4e7b2d5f1'
down_revision = 'f8c3d1a6b9e2'
branch_labels = None
depends_on = None


def upgrade():
    # Both may already exist: app startup runs db.create_all() and the column patcher
    inspector = sa.inspect(op.get_bind())

    if 'phone_number' not in [c['name'] for c in inspector.get_columns('users')]:
        op.add_column('users', sa.Column('phone_number', sa.String(length=20), nullable=True))
    if 'ix_users_phone_number' not in [i['name'] for i in inspector.get_indexes('users')]:
        op.create_index('ix_users_phone_number', 'users', ['phone_number'], unique=True)

    if 'sms_messages' not in inspector.get_table_names():
        op.create_table(
            'sms_messages',
            sa.Column('id', sa.Integer(), primary_key=True),
            sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
            sa.Column('provider_id', sa.String(length=64), nullable=True, unique=True),
            sa.Column('from_number', sa.String(length=20), nullable=False),
            sa.Column('to_number', sa.String(length=20), nullable=True),
            sa.Column('body', sa.Text(), nullable=False),
            sa.Column('media_urls', sa.Text(), nullable=False),
            sa.Column('status', sa.String(length=20), nullable=False),
            sa.Column('error', sa.Text(), nullable=True),
            sa.Column('created_at', sa.DateTime(), nullable=False),
            sa.Column('processed_at', sa.DateTime(), nullable=True),
        )


def downgrade():
    inspector = sa.inspect(op.get_bind())
    if 'sms_messages' in inspector.get_table_names():
        op.drop_table('sms_messages')
    if 'ix_users_phone_number' in [i['name'] for i in inspector.get_indexes('users')]:
        op.drop_index('ix_users_phone_number', table_name='users')
    if 'phone_number' in [c['name'] for c in inspector.get_columns('users')]:
        with op.batch_alter_table('users', schema=None) as batch_op:
            batch_op.drop_column('phone_number')
