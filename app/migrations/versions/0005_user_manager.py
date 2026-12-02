"""user manager: users.is_admin, users.telegram_id, app_meta table

is_admin: admins manage users in the web app (the first one comes from the
`admin:` entry in config.yaml). telegram_id: moved from the config `users:`
list into the database. app_meta: remembers one-time steps, such as the
import of that config list.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-02

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0005'
down_revision: Union[str, Sequence[str], None] = '0004'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'app_meta',
        sa.Column('key', sa.String(length=64), nullable=False),
        sa.Column('value', sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint('key'),
    )
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.add_column(
            sa.Column('is_admin', sa.Boolean(), server_default='0', nullable=False)
        )
        batch_op.add_column(sa.Column('telegram_id', sa.BigInteger(), nullable=True))
        batch_op.create_unique_constraint('uq_users_telegram_id', ['telegram_id'])


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.drop_constraint('uq_users_telegram_id', type_='unique')
        batch_op.drop_column('telegram_id')
        batch_op.drop_column('is_admin')
    op.drop_table('app_meta')
