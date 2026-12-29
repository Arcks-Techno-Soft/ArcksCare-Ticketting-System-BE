"""Resolution document — created when an engineer marks a ticket RESOLVED.

Lifecycle:
  1. Engineer hits "Mark resolved" → service creates a Resolution row with a
     unique `customer_sign_token`, used by the public link /sign/<token>.
  2. The customer signs: on site on the assignee's device, on the public link,
     or on a sub-engineer's field link. We save the PNG and set
     `customer_signed_at`.
  3. In the same step the service generates the PDF, sets `pdf_storage_key` and
     closes the ticket, unless payment or a parts shipment still blocks it.

A third-party ticket has no signature: the assignee confirms sign-off, which
does step 3.
"""
from datetime import datetime
from typing import List, Optional

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..database import Base


class Resolution(Base):
    __tablename__ = "resolutions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), unique=True, index=True)

    # Customer signing link
    customer_sign_token: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    customer_sign_token_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    # Customer signature
    customer_signer_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    customer_signature_storage_key: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    customer_signed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Optional photo of the customer captured alongside their signature (any
    # sign-off path). Optional — never blocks closing. Embedded in the PDF.
    customer_photo_storage_key: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    customer_photo_captured_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Second signature. Since CR-001 only a sub-engineer signs here, on a field
    # link. Records from before it may hold the assigned engineer's signature.
    engineer_signature_storage_key: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    engineer_signed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    # The sub-engineer's name, set by the field link. NULL when the assigned
    # engineer signed (old records), where the PDF uses that engineer's name.
    engineer_signer_name: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)

    # Remote field-signing link. When set, a sub-engineer collects BOTH
    # signatures off-site via /field-sign/<token>, and on-site signing in the
    # admin app is locked for this ticket.
    field_sign_link_generated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Which sub-engineer signed remotely (field-signing flow only).
    signed_by_sub_engineer_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("sub_engineers.id", ondelete="SET NULL"), nullable=True
    )

    # PDF
    pdf_storage_key: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    pdf_generated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    ticket: Mapped["Ticket"] = relationship(back_populates="resolution")

    # Optional photos/videos the sub-engineer attaches when collecting the
    # signatures via the remote field-signing link. Never blocks sign-off.
    media: Mapped[List["ResolutionMedia"]] = relationship(
        back_populates="resolution",
        cascade="all, delete-orphan",
        order_by="ResolutionMedia.uploaded_at",
    )


class ResolutionMedia(Base):
    """A photo or video attached to a resolution by the sub-engineer at
    field sign-off. Optional supporting evidence of the on-site work."""

    __tablename__ = "resolution_media"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    resolution_id: Mapped[int] = mapped_column(
        ForeignKey("resolutions.id", ondelete="CASCADE"), index=True
    )
    # "photo" or "video" — derived from the content type at upload time.
    kind: Mapped[str] = mapped_column(String(16))
    filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(120))
    size_bytes: Mapped[int] = mapped_column(Integer)
    storage_url: Mapped[str] = mapped_column(String(500))
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    resolution: Mapped["Resolution"] = relationship(back_populates="media")


# Type-only import to make forward references resolve cleanly.
from .ticket import Ticket  # noqa: E402,F401
