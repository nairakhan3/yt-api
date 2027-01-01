from datetime import datetime, timedelta
from json import loads

from sqlmodel import Column, Field, Session, SQLModel, Text, create_engine
from yt_dlp_bonus.models import ExtractedInfo

from app.config import loaded_config
from app.utils import utc_now

engine = create_engine(url=loaded_config.database_engine)

video_info_cache_period = timedelta(
    hours=loaded_config.video_info_cache_period_in_hrs
)


class VideoInfo(SQLModel, table=True):
    id: str | None = Field(
        default=None, primary_key=True, description="Youtube video id"
    )
    info: str = Field(
        sa_column=Column(Text, default=None, nullable=False),
        description="Video info_dict",
    )
    updated_on: datetime = Field(
        default_factory=utc_now, description="Last time to be updated"
    )

    @property
    def is_valid(self) -> bool:
        return (utc_now() - self.updated_on) <= video_info_cache_period

    @property
    def extracted_info(self) -> ExtractedInfo:
        return ExtractedInfo(**loads(self.info))


class CustomerAccount(SQLModel, table=True):
    """A customer identity created after Firebase verifies their sign-in."""
    uid: str = Field(primary_key=True, max_length=128)
    email: str | None = Field(default=None, index=True, max_length=320)
    display_name: str | None = Field(default=None, max_length=160)
    provider: str = Field(default="unknown", max_length=32)
    credits_remaining: int = Field(default=2000, ge=0)
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class CustomerUsage(SQLModel, table=True):
    """Successful audio/video downloads made with a customer's API key."""
    uid: str = Field(primary_key=True, max_length=128)
    audio_downloads: int = Field(default=0, ge=0)
    video_downloads: int = Field(default=0, ge=0)
    updated_at: datetime = Field(default_factory=utc_now)


class CustomerAPIKey(SQLModel, table=True):
    """Customer-owned API key; only a SHA-256 digest is stored."""
    id: int | None = Field(default=None, primary_key=True)
    uid: str = Field(index=True, max_length=128)
    name: str = Field(max_length=80)
    prefix: str = Field(index=True, max_length=20)
    key_hash: str = Field(index=True, max_length=64)
    created_at: datetime = Field(default_factory=utc_now)
    revoked_at: datetime | None = None



class PaymentOrder(SQLModel, table=True):
    """Razorpay order mapped to the authenticated customer and fixed plan."""
    order_id: str = Field(primary_key=True, max_length=64)
    uid: str = Field(index=True, max_length=128)
    plan_id: str = Field(max_length=32)
    amount_paise: int = Field(ge=1)
    payment_id: str | None = Field(default=None, index=True, unique=True, max_length=64)
    created_at: datetime = Field(default_factory=utc_now)
    paid_at: datetime | None = None


def create_tables():
    SQLModel.metadata.create_all(bind=engine)


def get_session():
    with Session(engine) as session:
        yield session
