"""SQLite database layer with async SQLAlchemy."""

from datetime import datetime, timezone
from typing import Optional
from enum import Enum
import json

from sqlalchemy import (
    String,
    Text,
    DateTime,
    Boolean,
    Integer,
    ForeignKey,
    JSON,
    Index,
    select,
    delete,
    update,
    func,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
)
from sqlalchemy.ext.asyncio import (
    create_async_engine,
    AsyncSession,
    async_sessionmaker,
)

from .config import settings


class Base(DeclarativeBase):
    """Base class for all models."""

    pass


class ReminderStatus(str, Enum):
    """Status of a reminder."""

    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"
    CANCELLED = "cancelled"


class User(Base):
    """User model - identified by phone number or user_id."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    external_id: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    phone_number: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    metadata_: Mapped[Optional[dict]] = mapped_column("metadata", JSON, nullable=True)

    # Relationships
    lists: Mapped[list["List"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    reminders: Mapped[list["Reminder"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
    notes: Mapped[list["Note"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    conversation_contexts: Mapped[list["ConversationContext"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class List(Base):
    """A named list belonging to a user (watchlist, grocery, etc.)."""

    __tablename__ = "lists"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    name: Mapped[str] = mapped_column(String(255), index=True)
    list_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    # Relationships
    user: Mapped["User"] = relationship(back_populates="lists")
    items: Mapped[list["ListItem"]] = relationship(
        back_populates="list_", cascade="all, delete-orphan"
    )

    __table_args__ = (
        Index("ix_lists_user_name", "user_id", "name", unique=True),
    )


class ListItem(Base):
    """An item within a list."""

    __tablename__ = "list_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    list_id: Mapped[int] = mapped_column(ForeignKey("lists.id"), index=True)
    content: Mapped[str] = mapped_column(Text)
    metadata_: Mapped[Optional[dict]] = mapped_column("metadata", JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )

    # Relationships
    list_: Mapped["List"] = relationship(back_populates="items")


class Reminder(Base):
    """A scheduled reminder for a user."""

    __tablename__ = "reminders"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    content: Mapped[str] = mapped_column(Text)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    status: Mapped[str] = mapped_column(
        String(20), default=ReminderStatus.PENDING.value, index=True
    )
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    last_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    metadata_: Mapped[Optional[dict]] = mapped_column("metadata", JSON, nullable=True)

    # Relationships
    user: Mapped["User"] = relationship(back_populates="reminders")


class Note(Base):
    """A general scratchpad note."""

    __tablename__ = "notes"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    content: Mapped[str] = mapped_column(Text)
    tags: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # Comma-separated
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    metadata_: Mapped[Optional[dict]] = mapped_column("metadata", JSON, nullable=True)

    # Relationships
    user: Mapped["User"] = relationship(back_populates="notes")


class ConversationContext(Base):
    """
    Stores context from previous conversations for continuity.
    Used when non-transactional queries need prior context.
    """

    __tablename__ = "conversation_contexts"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    conversation_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    summary: Mapped[str] = mapped_column(Text)
    topics: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # Comma-separated
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=lambda: datetime.now(timezone.utc)
    )
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # Relationships
    user: Mapped["User"] = relationship(back_populates="conversation_contexts")


# Database engine and session factory
engine = create_async_engine(settings.database_url, echo=False)
async_session_factory = async_sessionmaker(engine, expire_on_commit=False)


async def init_db():
    """Initialize the database, creating all tables."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def get_session() -> AsyncSession:
    """Get a new database session."""
    return async_session_factory()


# --- Repository functions ---


async def get_or_create_user(session: AsyncSession, external_id: str) -> User:
    """Get an existing user or create a new one."""
    result = await session.execute(
        select(User).where(User.external_id == external_id)
    )
    user = result.scalar_one_or_none()

    if not user:
        user = User(external_id=external_id)
        session.add(user)
        await session.commit()
        await session.refresh(user)

    return user


async def get_or_create_list(
    session: AsyncSession, user_id: int, list_name: str, list_type: Optional[str] = None
) -> List:
    """Get an existing list or create a new one."""
    # Normalize list name
    normalized_name = list_name.lower().strip()

    result = await session.execute(
        select(List).where(List.user_id == user_id, List.name == normalized_name)
    )
    list_obj = result.scalar_one_or_none()

    if not list_obj:
        list_obj = List(user_id=user_id, name=normalized_name, list_type=list_type)
        session.add(list_obj)
        await session.commit()
        await session.refresh(list_obj)

    return list_obj


async def add_item_to_list(
    session: AsyncSession,
    user_id: int,
    list_name: str,
    item_content: str,
    metadata: Optional[dict] = None,
) -> ListItem:
    """Add an item to a list (creates list if doesn't exist)."""
    list_obj = await get_or_create_list(session, user_id, list_name)

    item = ListItem(list_id=list_obj.id, content=item_content, metadata_=metadata)
    session.add(item)
    await session.commit()
    await session.refresh(item)

    return item


async def remove_item_from_list(
    session: AsyncSession, user_id: int, list_name: str, item_content: str
) -> bool:
    """
    Remove an item from a list by content match.
    Returns True if item was found and removed.
    """
    normalized_name = list_name.lower().strip()
    normalized_content = item_content.lower().strip()

    # Find the list
    result = await session.execute(
        select(List).where(List.user_id == user_id, List.name == normalized_name)
    )
    list_obj = result.scalar_one_or_none()

    if not list_obj:
        return False

    # Find and delete the item (case-insensitive match)
    result = await session.execute(
        select(ListItem).where(
            ListItem.list_id == list_obj.id,
            func.lower(ListItem.content) == normalized_content,
        )
    )
    item = result.scalar_one_or_none()

    if item:
        await session.delete(item)
        await session.commit()
        return True

    return False


async def get_list_items(
    session: AsyncSession, user_id: int, list_name: str
) -> list[ListItem]:
    """Get all items in a list."""
    normalized_name = list_name.lower().strip()

    result = await session.execute(
        select(List).where(List.user_id == user_id, List.name == normalized_name)
    )
    list_obj = result.scalar_one_or_none()

    if not list_obj:
        return []

    result = await session.execute(
        select(ListItem)
        .where(ListItem.list_id == list_obj.id)
        .order_by(ListItem.created_at.desc())
    )
    return list(result.scalars().all())


async def get_all_user_lists(session: AsyncSession, user_id: int) -> list[List]:
    """Get all lists for a user."""
    result = await session.execute(
        select(List).where(List.user_id == user_id).order_by(List.updated_at.desc())
    )
    return list(result.scalars().all())


async def find_item_in_lists(
    session: AsyncSession, user_id: int, item_content: str
) -> list[tuple[List, ListItem]]:
    """
    Find which lists contain an item (for disambiguation).
    Returns list of (List, ListItem) tuples.
    """
    normalized_content = item_content.lower().strip()

    result = await session.execute(
        select(List, ListItem)
        .join(ListItem, List.id == ListItem.list_id)
        .where(
            List.user_id == user_id,
            func.lower(ListItem.content).contains(normalized_content),
        )
    )
    return list(result.all())


async def create_reminder(
    session: AsyncSession,
    user_id: int,
    content: str,
    scheduled_at: datetime,
    metadata: Optional[dict] = None,
) -> Reminder:
    """Create a new reminder."""
    reminder = Reminder(
        user_id=user_id,
        content=content,
        scheduled_at=scheduled_at,
        metadata_=metadata,
    )
    session.add(reminder)
    await session.commit()
    await session.refresh(reminder)
    return reminder


async def get_pending_reminders(
    session: AsyncSession, user_id: int
) -> list[Reminder]:
    """Get all pending reminders for a user."""
    result = await session.execute(
        select(Reminder)
        .where(
            Reminder.user_id == user_id,
            Reminder.status == ReminderStatus.PENDING.value,
        )
        .order_by(Reminder.scheduled_at)
    )
    return list(result.scalars().all())


async def get_due_reminders(session: AsyncSession) -> list[Reminder]:
    """Get all reminders that are due (scheduled_at <= now and pending)."""
    now = datetime.now(timezone.utc)
    result = await session.execute(
        select(Reminder)
        .where(
            Reminder.status == ReminderStatus.PENDING.value,
            Reminder.scheduled_at <= now,
        )
        .order_by(Reminder.scheduled_at)
    )
    return list(result.scalars().all())


async def cancel_reminder(session: AsyncSession, reminder_id: int, user_id: int) -> bool:
    """Cancel a reminder. Returns True if found and cancelled."""
    result = await session.execute(
        select(Reminder).where(
            Reminder.id == reminder_id,
            Reminder.user_id == user_id,
            Reminder.status == ReminderStatus.PENDING.value,
        )
    )
    reminder = result.scalar_one_or_none()

    if reminder:
        reminder.status = ReminderStatus.CANCELLED.value
        await session.commit()
        return True

    return False


async def update_reminder_status(
    session: AsyncSession,
    reminder_id: int,
    status: ReminderStatus,
    error_message: Optional[str] = None,
    increment_retry: bool = True,
) -> None:
    """Update a reminder's status after send attempt."""
    result = await session.execute(
        select(Reminder).where(Reminder.id == reminder_id)
    )
    reminder = result.scalar_one_or_none()

    if reminder:
        reminder.status = status.value
        reminder.last_attempt_at = datetime.now(timezone.utc)
        if increment_retry:
            reminder.retry_count += 1
        if error_message:
            reminder.error_message = error_message
        await session.commit()


async def increment_reminder_retry(
    session: AsyncSession,
    reminder_id: int,
) -> int:
    """Increment a reminder's retry count without changing status. Returns new count."""
    result = await session.execute(
        select(Reminder).where(Reminder.id == reminder_id)
    )
    reminder = result.scalar_one_or_none()

    if reminder:
        reminder.retry_count += 1
        reminder.last_attempt_at = datetime.now(timezone.utc)
        await session.commit()
        return reminder.retry_count
    return 0


async def create_note(
    session: AsyncSession,
    user_id: int,
    content: str,
    tags: Optional[list[str]] = None,
    metadata: Optional[dict] = None,
) -> Note:
    """Create a new note."""
    tags_str = ",".join(tags) if tags else None
    note = Note(
        user_id=user_id,
        content=content,
        tags=tags_str,
        metadata_=metadata,
    )
    session.add(note)
    await session.commit()
    await session.refresh(note)
    return note


async def search_notes(
    session: AsyncSession, user_id: int, query: str, limit: int = 10
) -> list[Note]:
    """Search notes by content or tags."""
    normalized_query = query.lower().strip()

    result = await session.execute(
        select(Note)
        .where(
            Note.user_id == user_id,
            (
                func.lower(Note.content).contains(normalized_query)
                | func.lower(Note.tags).contains(normalized_query)
            ),
        )
        .order_by(Note.created_at.desc())
        .limit(limit)
    )
    return list(result.scalars().all())


async def get_recent_notes(
    session: AsyncSession, user_id: int, limit: int = 5
) -> list[Note]:
    """Get the most recent notes for a user."""
    result = await session.execute(
        select(Note)
        .where(Note.user_id == user_id)
        .order_by(Note.created_at.desc())
        .limit(limit)
    )
    return list(result.scalars().all())


async def save_conversation_context(
    session: AsyncSession,
    user_id: int,
    summary: str,
    conversation_id: Optional[str] = None,
    topics: Optional[list[str]] = None,
    expires_at: Optional[datetime] = None,
) -> ConversationContext:
    """Save conversation context for future reference."""
    topics_str = ",".join(topics) if topics else None
    context = ConversationContext(
        user_id=user_id,
        conversation_id=conversation_id,
        summary=summary,
        topics=topics_str,
        expires_at=expires_at,
    )
    session.add(context)
    await session.commit()
    await session.refresh(context)
    return context


async def get_recent_conversation_context(
    session: AsyncSession, user_id: int, limit: int = 3
) -> list[ConversationContext]:
    """Get recent conversation contexts that haven't expired."""
    now = datetime.now(timezone.utc)

    result = await session.execute(
        select(ConversationContext)
        .where(
            ConversationContext.user_id == user_id,
            (
                (ConversationContext.expires_at.is_(None))
                | (ConversationContext.expires_at > now)
            ),
        )
        .order_by(ConversationContext.created_at.desc())
        .limit(limit)
    )
    return list(result.scalars().all())

