"""SQLAlchemy persistence models (docs/SCHEMA.md). Private to the server.

No ORM relationship cascades delete related videos or files; owned detail rows are removed
by database ``ON DELETE CASCADE`` or explicitly by services.
"""

from datetime import UTC, datetime
from typing import override

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ColumnElement,
    Dialect,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    Text,
    TypeDecorator,
    UniqueConstraint,
    exists,
    or_,
)
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from videx_contracts.detections import DETECTION_CODES

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class UtcMicros(TypeDecorator[datetime]):
    """Timezone-aware UTC datetime stored as integer microseconds since the Unix epoch."""

    impl = BigInteger
    cache_ok = True

    @override
    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> int | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("timestamps must be timezone-aware")
        delta = value.astimezone(UTC) - datetime(1970, 1, 1, tzinfo=UTC)
        return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds

    @override
    def process_result_value(self, value: int | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        seconds, micros = divmod(value, 1_000_000)
        return datetime.fromtimestamp(seconds, UTC).replace(microsecond=micros)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class Video(Base):
    __tablename__ = "videos"
    __table_args__ = (
        CheckConstraint("length(trim(name)) > 0", name="name_nonblank"),
        CheckConstraint(
            _in("clip_classification", ("unknown", "clip", "not_clip")), name="clip_classification"
        ),
        CheckConstraint(
            "source_video_id IS NULL OR clip_classification = 'clip'", name="source_requires_clip"
        ),
        CheckConstraint("source_video_id IS NULL OR source_video_id <> id", name="source_not_self"),
        CheckConstraint("revision >= 1", name="revision_positive"),
        Index("ix_videos_source_video_id", "source_video_id"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    clip_classification: Mapped[str] = mapped_column(Text, default="unknown")
    source_video_id: Mapped[int | None] = mapped_column(
        ForeignKey("videos.id", ondelete="RESTRICT")
    )
    revision: Mapped[int] = mapped_column(Integer, default=1)

    # Owned by the video and loaded with it; use ``not_wanted``.
    unwanted: Mapped[UnwantedVideo | None] = relationship(
        lazy="joined", cascade="all, delete-orphan", passive_deletes=True
    )

    @hybrid_property
    def not_wanted(self) -> bool:
        """Marked as not wanted; also usable in queries (``Video.not_wanted``)."""
        return self.unwanted is not None

    @not_wanted.inplace.setter
    def _set_not_wanted(self, value: bool) -> None:
        if value != self.not_wanted:
            self.unwanted = UnwantedVideo() if value else None

    @not_wanted.inplace.expression
    @classmethod
    def _not_wanted_expression(cls) -> ColumnElement[bool]:
        return exists().where(UnwantedVideo.video_id == cls.id)


class UnwantedVideo(Base):
    """A video the user decided against, so that no copy of it is wanted. Kept apart from
    ``videos`` so adding it needed no table rebuild."""

    __tablename__ = "unwanted_videos"

    video_id: Mapped[int] = mapped_column(
        ForeignKey("videos.id", ondelete="CASCADE"), primary_key=True
    )


class VideoComponent(Base):
    __tablename__ = "video_components"
    __table_args__ = (
        UniqueConstraint("video_id", "position", name="uq_video_components_position"),
        CheckConstraint("video_id <> component_video_id", name="not_self"),
        CheckConstraint("position >= 0", name="position_nonnegative"),
        Index("ix_video_components_component_video_id", "component_video_id"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    video_id: Mapped[int] = mapped_column(ForeignKey("videos.id", ondelete="CASCADE"))
    component_video_id: Mapped[int] = mapped_column(ForeignKey("videos.id", ondelete="RESTRICT"))
    position: Mapped[int] = mapped_column(BigInteger)
    notes: Mapped[str | None] = mapped_column(Text)


ASSESSMENT_VALUES = ("unreviewed", "kept", "needs_upgrade", "superseded", "rejected")
DERIVATION_VALUES = ("reencode", "remux", "clip_extraction", "assembly", "other_unknown")


class File(Base):
    __tablename__ = "files"
    __table_args__ = (
        CheckConstraint("(hash_algorithm IS NULL) = (full_hash IS NULL)", name="hash_paired"),
        CheckConstraint("hash_algorithm IS NULL OR hash_algorithm = 'blake3'", name="algorithm"),
        CheckConstraint(
            "full_hash IS NULL OR (length(full_hash) = 64 AND full_hash NOT GLOB '*[^0-9a-f]*')",
            name="full_hash_format",
        ),
        CheckConstraint("byte_size IS NULL OR byte_size >= 0", name="byte_size_nonnegative"),
        CheckConstraint(_in("assessment", ASSESSMENT_VALUES), name="assessment"),
        CheckConstraint(
            f"derivation_type IS NULL OR {_in('derivation_type', DERIVATION_VALUES)}",
            name="derivation_type",
        ),
        CheckConstraint("duration_us IS NULL OR duration_us >= 0", name="duration_nonnegative"),
        CheckConstraint("container IS NULL OR length(trim(container)) > 0", name="container"),
        CheckConstraint("video_codec IS NULL OR length(trim(video_codec)) > 0", name="video_codec"),
        CheckConstraint("(width IS NULL) = (height IS NULL)", name="dimensions_paired"),
        CheckConstraint("width IS NULL OR (width > 0 AND height > 0)", name="dimensions_positive"),
        CheckConstraint(
            "scan_type IS NULL OR scan_type IN ('progressive', 'interlaced')", name="scan_type"
        ),
        CheckConstraint("bitrate_bps IS NULL OR bitrate_bps > 0", name="bitrate_positive"),
        CheckConstraint("revision >= 1", name="revision_positive"),
        UniqueConstraint("hash_algorithm", "full_hash", "byte_size", name="uq_files_fingerprint"),
        Index("ix_files_video_id", "video_id"),
        Index("ix_files_assessment", "assessment"),
        Index("ix_files_duration_us", "duration_us"),
        Index("ix_files_full_hash", "full_hash"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    video_id: Mapped[int | None] = mapped_column(ForeignKey("videos.id", ondelete="RESTRICT"))
    hash_algorithm: Mapped[str | None] = mapped_column(Text)
    full_hash: Mapped[str | None] = mapped_column(Text)
    byte_size: Mapped[int | None] = mapped_column(BigInteger)
    assessment: Mapped[str] = mapped_column(Text, default="unreviewed")
    derivation_type: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    flaws: Mapped[str | None] = mapped_column(Text)
    duration_us: Mapped[int | None] = mapped_column(BigInteger)
    container: Mapped[str | None] = mapped_column(Text)
    video_codec: Mapped[str | None] = mapped_column(Text)
    width: Mapped[int | None] = mapped_column(BigInteger)
    height: Mapped[int | None] = mapped_column(BigInteger)
    scan_type: Mapped[str | None] = mapped_column(Text)
    bitrate_bps: Mapped[int | None] = mapped_column(BigInteger)
    revision: Mapped[int] = mapped_column(Integer, default=1)

    # Owned by the file and loaded with it; use ``video_stream_bytes``.
    video_stream: Mapped[FileVideoStream | None] = relationship(
        lazy="joined", cascade="all, delete-orphan", passive_deletes=True
    )

    # Read-only and loaded in one query per batch of files (docs/DESIGN.md "Detected issues").
    # Services write FileDetectionSet and FileDetection rows directly, then expire this.
    detection_set: Mapped[FileDetectionSet | None] = relationship(lazy="selectin", viewonly=True)

    @property
    def video_stream_bytes(self) -> int | None:
        """Bytes of the primary video stream's packets; None when not measured."""
        return None if self.video_stream is None else self.video_stream.byte_size

    @video_stream_bytes.setter
    def video_stream_bytes(self, value: int | None) -> None:
        if value is None:
            self.video_stream = None
        elif self.video_stream is None:
            self.video_stream = FileVideoStream(byte_size=value)
        else:
            self.video_stream.byte_size = value

    @hybrid_property
    def is_provisional(self) -> bool:
        """Without a complete fingerprint; also usable in queries (``File.is_provisional``)."""
        return self.full_hash is None or self.byte_size is None

    @is_provisional.inplace.expression
    @classmethod
    def _is_provisional_expression(cls) -> ColumnElement[bool]:
        return or_(cls.full_hash.is_(None), cls.byte_size.is_(None))


class FileVideoStream(Base):
    """The size of a file's primary video stream, which a remux keeps, for finding other files
    with the same encode. Kept apart from ``files`` so adding it needed no table rebuild."""

    __tablename__ = "file_video_streams"
    __table_args__ = (CheckConstraint("byte_size > 0", name="byte_size_positive"),)

    file_id: Mapped[int] = mapped_column(
        ForeignKey("files.id", ondelete="CASCADE"), primary_key=True
    )
    byte_size: Mapped[int] = mapped_column(BigInteger)


class FileAddition(Base):
    """When a file was added to the catalog. ``estimated`` marks files from before this was
    recorded, dated by their earliest origin; those without an origin have no row. Kept apart
    from ``files`` so adding it needed no table rebuild."""

    __tablename__ = "file_additions"
    __table_args__ = (CheckConstraint("estimated IN (0, 1)", name="estimated_boolean"),)

    file_id: Mapped[int] = mapped_column(
        ForeignKey("files.id", ondelete="CASCADE"), primary_key=True
    )
    added_at: Mapped[datetime] = mapped_column(UtcMicros)
    estimated: Mapped[bool] = mapped_column(Boolean, default=False)


class FileParent(Base):
    __tablename__ = "file_parents"
    __table_args__ = (
        CheckConstraint("child_file_id <> parent_file_id", name="not_self"),
        Index("ix_file_parents_parent_file_id", "parent_file_id"),
    )

    child_file_id: Mapped[int] = mapped_column(
        ForeignKey("files.id", ondelete="RESTRICT"), primary_key=True
    )
    parent_file_id: Mapped[int] = mapped_column(
        ForeignKey("files.id", ondelete="RESTRICT"), primary_key=True
    )


class FileDetectionSet(Base):
    """The detected-issue set stored for a file: the last run of each group of the collector's
    checks (``videx_contracts.detections``) that found its issues. A group's version and
    completeness are null together while that group never ran; at least one group ran."""

    __tablename__ = "file_detection_sets"
    __table_args__ = (
        CheckConstraint("probe_version >= 1", name="probe_version_positive"),
        CheckConstraint("probe_complete IN (0, 1)", name="probe_complete_boolean"),
        CheckConstraint("(probe_version IS NULL) = (probe_complete IS NULL)", name="probe_run"),
        CheckConstraint("read_version >= 1", name="read_version_positive"),
        CheckConstraint("read_complete IN (0, 1)", name="read_complete_boolean"),
        CheckConstraint("(read_version IS NULL) = (read_complete IS NULL)", name="read_run"),
        CheckConstraint(
            "probe_version IS NOT NULL OR read_version IS NOT NULL", name="some_group_ran"
        ),
    )

    file_id: Mapped[int] = mapped_column(
        ForeignKey("files.id", ondelete="CASCADE"), primary_key=True
    )
    probe_version: Mapped[int | None] = mapped_column(Integer)
    probe_complete: Mapped[bool | None] = mapped_column(Boolean)
    read_version: Mapped[int | None] = mapped_column(Integer)
    read_complete: Mapped[bool | None] = mapped_column(Boolean)

    items: Mapped[list[FileDetection]] = relationship(
        lazy="selectin", viewonly=True, order_by="FileDetection.code"
    )


class FileDetection(Base):
    """One detected issue of a file's set; ``details`` is a JSON object."""

    __tablename__ = "file_detections"
    __table_args__ = (
        CheckConstraint(_in("code", DETECTION_CODES), name="code"),
        CheckConstraint("json_valid(details)", name="details_json"),
        CheckConstraint("dismissed IN (0, 1)", name="dismissed_boolean"),
        Index("ix_file_detections_code", "code", "dismissed"),
    )

    file_id: Mapped[int] = mapped_column(
        ForeignKey("file_detection_sets.file_id", ondelete="CASCADE"), primary_key=True
    )
    code: Mapped[str] = mapped_column(Text, primary_key=True)
    details: Mapped[str] = mapped_column(Text)
    dismissed: Mapped[bool] = mapped_column(Boolean, default=False)


class Origin(Base):
    __tablename__ = "origins"
    __table_args__ = (
        CheckConstraint("kind IN ('website', 'url', 'magnet')", name="kind"),
        CheckConstraint("length(value) > 0 AND value = trim(value)", name="value_trimmed"),
        UniqueConstraint("kind", "value", name="uq_origins_locator"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(Text)
    value: Mapped[str] = mapped_column(Text)


class OriginWarning(Base):
    """A warning that applies to every file from an origin, such as a site known for poor
    encodes or watermarks (docs/DESIGN.md "Origin warnings"). Kept apart from ``origins`` so
    the locator row stays immutable."""

    __tablename__ = "origin_warnings"
    __table_args__ = (CheckConstraint("length(trim(warning)) > 0", name="warning_nonblank"),)

    origin_id: Mapped[int] = mapped_column(
        ForeignKey("origins.id", ondelete="CASCADE"), primary_key=True
    )
    warning: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(UtcMicros)


class FileOrigin(Base):
    __tablename__ = "file_origins"
    __table_args__ = (Index("ix_file_origins_origin_id", "origin_id"),)

    file_id: Mapped[int] = mapped_column(
        ForeignKey("files.id", ondelete="CASCADE"), primary_key=True
    )
    origin_id: Mapped[int] = mapped_column(
        ForeignKey("origins.id", ondelete="RESTRICT"), primary_key=True
    )
    label: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)
    added_at: Mapped[datetime] = mapped_column(UtcMicros)


class FileFilename(Base):
    __tablename__ = "file_filenames"
    __table_args__ = (CheckConstraint("length(filename) > 0", name="filename_nonempty"),)

    file_id: Mapped[int] = mapped_column(
        ForeignKey("files.id", ondelete="CASCADE"), primary_key=True
    )
    filename: Mapped[str] = mapped_column(Text, primary_key=True)


class FileOriginFilename(Base):
    __tablename__ = "file_origin_filenames"
    __table_args__ = (
        ForeignKeyConstraint(
            ["file_id", "origin_id"],
            ["file_origins.file_id", "file_origins.origin_id"],
            ondelete="CASCADE",
            name="fk_file_origin_filenames_association",
        ),
        ForeignKeyConstraint(
            ["file_id", "filename"],
            ["file_filenames.file_id", "file_filenames.filename"],
            ondelete="CASCADE",
            name="fk_file_origin_filenames_filename",
        ),
        Index("ix_file_origin_filenames_file_filename", "file_id", "filename"),
    )

    file_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    origin_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    filename: Mapped[str] = mapped_column(Text, primary_key=True)


class RenameEvent(Base):
    __tablename__ = "rename_events"
    __table_args__ = (
        CheckConstraint("length(previous_filename) > 0", name="previous_nonempty"),
        CheckConstraint("length(new_filename) > 0", name="new_nonempty"),
        CheckConstraint("previous_filename <> new_filename", name="names_differ"),
        Index("ix_rename_events_history", "file_id", "completed_at", "event_id"),
    )

    event_id: Mapped[str] = mapped_column(Text, primary_key=True)
    file_id: Mapped[int] = mapped_column(ForeignKey("files.id", ondelete="CASCADE"))
    previous_filename: Mapped[str] = mapped_column(Text)
    new_filename: Mapped[str] = mapped_column(Text)
    completed_at: Mapped[datetime] = mapped_column(UtcMicros)


class OperationReceipt(Base):
    __tablename__ = "operation_receipts"

    operation_id: Mapped[str] = mapped_column(Text, primary_key=True)
    operation_kind: Mapped[str] = mapped_column(Text)
    request_digest: Mapped[str] = mapped_column(Text)
    result_json: Mapped[str] = mapped_column(Text)


class IgnoredPhrase(Base):
    """Text left out of names when they are compared for possible matches."""

    __tablename__ = "ignored_phrases"
    __table_args__ = (
        CheckConstraint("length(trim(phrase)) > 0", name="phrase_nonblank"),
        UniqueConstraint("phrase"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    phrase: Mapped[str] = mapped_column(Text)
    added_at: Mapped[datetime] = mapped_column(UtcMicros)


class BrowserSession(Base):
    __tablename__ = "browser_sessions"
    __table_args__ = (
        CheckConstraint("expires_at > created_at", name="expiry_after_creation"),
        Index("ix_browser_sessions_expires_at", "expires_at"),
    )

    token_digest: Mapped[str] = mapped_column(Text, primary_key=True)
    credential_generation: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UtcMicros)
    expires_at: Mapped[datetime] = mapped_column(UtcMicros)


class ReviewQueue(Base):
    """A list being gone through one by one, in the order it had when that began."""

    __tablename__ = "review_queues"
    __table_args__ = (
        CheckConstraint("kind IN ('unidentified', 'compare')", name="kind"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(Text)
    list_query: Mapped[str] = mapped_column(Text)
    item_ids_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UtcMicros)
