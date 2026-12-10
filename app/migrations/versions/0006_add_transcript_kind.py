"""add transcripts.kind

"audio" or "video" for transcripts made by Whisper, "image" for text read from
an image by OCR. Existing rows are "audio", or "video" when the file name has a
video extension (new transcripts get their kind from the file's content).

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-10

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# File name endings that count as video for existing transcripts. Telegram
# video messages are saved as "Video message <date>.mp4".
VIDEO_EXTENSIONS = (
    '.mp4', '.m4v', '.mov', '.mkv', '.webm', '.avi', '.wmv', '.mpg', '.mpeg', '.3gp'
)

# revision identifiers, used by Alembic.
revision: str = '0006'
down_revision: Union[str, Sequence[str], None] = '0005'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table('transcripts', schema=None) as batch_op:
        batch_op.add_column(
            sa.Column('kind', sa.String(length=16), nullable=False, server_default='audio')
        )
    transcripts = sa.table('transcripts', sa.column('kind'), sa.column('original_name'))
    name = sa.func.lower(transcripts.c.original_name)
    op.execute(
        transcripts.update()
        .where(sa.or_(*(name.like('%' + ext) for ext in VIDEO_EXTENSIONS)))
        .values(kind='video')
    )


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('transcripts', schema=None) as batch_op:
        batch_op.drop_column('kind')
