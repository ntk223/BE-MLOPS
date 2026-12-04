"""Durable ML rescore previews and history; no DDL on ml_predictions."""
from alembic import op
import sqlalchemy as sa

revision = '5c6d7e8f9012'
down_revision = '4b5c6d7e8f90'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('prediction_rescores',
        sa.Column('request_id', sa.String(36), primary_key=True),
        sa.Column('code_module', sa.String(8), nullable=False),
        sa.Column('code_presentation', sa.String(8), nullable=False),
        sa.Column('student_key', sa.String(16), nullable=False),
        sa.Column('actor_id', sa.BigInteger(), sa.ForeignKey('users.user_id'), nullable=False),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('before_json', sa.Text(), nullable=False),
        sa.Column('after_json', sa.Text(), nullable=False),
        sa.Column('artifact_stamp', sa.String(64), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('confirmed_at', sa.DateTime(timezone=True)),
    )
    op.create_index('ix_rescores_profile', 'prediction_rescores',
                    ['code_module', 'code_presentation', 'student_key', 'created_at'])


def downgrade():
    op.drop_table('prediction_rescores')
