"""add_storage_quotas_to_users_and_groups

Revision ID: 06e662dc3f48
Revises: b5b028633eda
Create Date: 2026-12-08 13:57:20.445985

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "06e662dc3f48"
down_revision: Union[str, Sequence[str], None] = "b5b028633eda"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = inspector.get_table_names()

    if "device_groups" in tables:
        columns = [c["name"] for c in inspector.get_columns("device_groups")]
        with op.batch_alter_table("device_groups", schema=None) as batch_op:
            if "quota_bytes" not in columns:
                batch_op.add_column(sa.Column("quota_bytes", sa.BigInteger(), nullable=True))
            if "device_quota_bytes" not in columns:
                batch_op.add_column(sa.Column("device_quota_bytes", sa.BigInteger(), nullable=True))

    if "users" in tables:
        columns = [c["name"] for c in inspector.get_columns("users")]
        if "quota_bytes" not in columns:
            with op.batch_alter_table("users", schema=None) as batch_op:
                batch_op.add_column(sa.Column("quota_bytes", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    tables = inspector.get_table_names()

    if "users" in tables:
        columns = [c["name"] for c in inspector.get_columns("users")]
        if "quota_bytes" in columns:
            with op.batch_alter_table("users", schema=None) as batch_op:
                batch_op.drop_column("quota_bytes")

    if "device_groups" in tables:
        columns = [c["name"] for c in inspector.get_columns("device_groups")]
        with op.batch_alter_table("device_groups", schema=None) as batch_op:
            if "device_quota_bytes" in columns:
                batch_op.drop_column("device_quota_bytes")
            if "quota_bytes" in columns:
                batch_op.drop_column("quota_bytes")
