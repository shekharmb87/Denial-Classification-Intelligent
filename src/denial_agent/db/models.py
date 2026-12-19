"""SQLAlchemy models. M1 scope: users, uploads, invoices/lines, issues, payer rules, audit.

Later milestones add classification, root-cause, recommendation, priority, AI output
and review tables. Every table holds synthetic, non-patient data only.
"""
from __future__ import annotations

import datetime as dt
from typing import List, Optional

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _money() -> Numeric:
    return Numeric(12, 2, asdecimal=False)


def utcnow() -> dt.datetime:
    return dt.datetime.utcnow()


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "app_user"
    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(80))
    password_hash: Mapped[str] = mapped_column(String(100))
    role: Mapped[str] = mapped_column(String(16))          # analyst | reviewer | admin
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class UploadBatch(Base):
    __tablename__ = "upload_batch"
    id: Mapped[int] = mapped_column(primary_key=True)
    file_name: Mapped[str] = mapped_column(String(255))
    uploaded_by: Mapped[str] = mapped_column(String(32))
    uploaded_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    schema_version: Mapped[str] = mapped_column(String(8))
    source_rows: Mapped[int] = mapped_column(Integer)
    loaded_rows: Mapped[int] = mapped_column(Integer)
    rejected_rows: Mapped[int] = mapped_column(Integer)
    invoices_loaded: Mapped[int] = mapped_column(Integer)
    error_count: Mapped[int] = mapped_column(Integer)
    warning_count: Mapped[int] = mapped_column(Integer)
    info_count: Mapped[int] = mapped_column(Integer)
    summary_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # column mapping + completeness
    invoices: Mapped[List["Invoice"]] = relationship(back_populates="batch", cascade="all, delete-orphan")
    issues: Mapped[List["ValidationIssue"]] = relationship(back_populates="batch", cascade="all, delete-orphan")


class Invoice(Base):
    __tablename__ = "invoice"
    __table_args__ = (UniqueConstraint("batch_id", "invoice_number"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("upload_batch.id"), index=True)
    invoice_number: Mapped[str] = mapped_column(String(40), index=True)
    payer_name: Mapped[str] = mapped_column(String(120))
    payer_key: Mapped[str] = mapped_column(String(120), index=True)
    payer_type: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    date_of_service: Mapped[dt.date] = mapped_column(Date)
    claim_submission_date: Mapped[Optional[dt.date]] = mapped_column(Date, nullable=True)
    denial_date: Mapped[dt.date] = mapped_column(Date)
    claim_frequency_code: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    payer_claim_number: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    place_of_service: Mapped[Optional[str]] = mapped_column(String(2), nullable=True)
    rendering_npi: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    billing_npi: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    auth_required_flag: Mapped[Optional[str]] = mapped_column(String(1), nullable=True)
    auth_number: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    eligibility_verified_flag: Mapped[Optional[str]] = mapped_column(String(1), nullable=True)
    coverage_active_flag: Mapped[Optional[str]] = mapped_column(String(1), nullable=True)
    prior_payer_paid: Mapped[Optional[float]] = mapped_column(_money(), nullable=True)
    timely_filing_deadline: Mapped[Optional[dt.date]] = mapped_column(Date, nullable=True)
    appeal_deadline: Mapped[Optional[dt.date]] = mapped_column(Date, nullable=True)
    batch: Mapped[UploadBatch] = relationship(back_populates="invoices")
    lines: Mapped[List["InvoiceLineDenial"]] = relationship(back_populates="invoice", cascade="all, delete-orphan")


class InvoiceLineDenial(Base):
    __tablename__ = "invoice_line_denial"
    __table_args__ = (UniqueConstraint("invoice_id", "line_number", "cpt_hcpcs", "group_code", "carc"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("invoice.id"), index=True)
    source_row: Mapped[int] = mapped_column(Integer)
    line_number: Mapped[int] = mapped_column(Integer)
    cpt_hcpcs: Mapped[str] = mapped_column(String(5))
    modifiers: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    billed_amount: Mapped[float] = mapped_column(_money())
    denied_amount: Mapped[Optional[float]] = mapped_column(_money(), nullable=True)
    allowed_amount: Mapped[Optional[float]] = mapped_column(_money(), nullable=True)
    paid_amount: Mapped[Optional[float]] = mapped_column(_money(), nullable=True)
    patient_responsibility: Mapped[Optional[float]] = mapped_column(_money(), nullable=True)
    outstanding_balance: Mapped[float] = mapped_column(_money())
    group_code: Mapped[str] = mapped_column(String(2))
    carc: Mapped[str] = mapped_column(String(4), index=True)
    rarc: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    remark_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    denial_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    invoice: Mapped[Invoice] = relationship(back_populates="lines")


class ValidationIssue(Base):
    __tablename__ = "validation_issue"
    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("upload_batch.id"), index=True)
    source_row: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    invoice_number: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    field: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    severity: Mapped[str] = mapped_column(String(8), index=True)
    code: Mapped[str] = mapped_column(String(40))
    message: Mapped[str] = mapped_column(Text)
    batch: Mapped[UploadBatch] = relationship(back_populates="issues")


class PayerRule(Base):
    """Supplied by the user. The app never invents payer limits."""
    __tablename__ = "payer_rule"
    id: Mapped[int] = mapped_column(primary_key=True)
    payer_key: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    payer_name: Mapped[str] = mapped_column(String(120))
    payer_type: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    timely_filing_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    appeal_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    source_note: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    updated_by: Mapped[str] = mapped_column(String(32))
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class MappingVersion(Base):
    """One uploaded CARC -> denial-category mapping file. Exactly one version is active."""
    __tablename__ = "mapping_version"
    id: Mapped[int] = mapped_column(primary_key=True)
    file_name: Mapped[str] = mapped_column(String(255))
    sha256: Mapped[str] = mapped_column(String(64))
    uploaded_by: Mapped[str] = mapped_column(String(32))
    uploaded_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    row_count: Mapped[int] = mapped_column(Integer)
    category_count: Mapped[int] = mapped_column(Integer)
    active: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    notes_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # the file's own Read Me, if any
    rows: Mapped[List["CarcMapping"]] = relationship(back_populates="version", cascade="all, delete-orphan")


class CarcMapping(Base):
    """A mapping row. group_code / rarc are '' when the row applies to any value (never NULL,
    so the uniqueness constraint works in SQLite)."""
    __tablename__ = "carc_mapping"
    __table_args__ = (UniqueConstraint("version_id", "carc", "group_code", "rarc"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    version_id: Mapped[int] = mapped_column(ForeignKey("mapping_version.id"), index=True)
    carc: Mapped[str] = mapped_column(String(4), index=True)
    group_code: Mapped[str] = mapped_column(String(2), default="")
    rarc: Mapped[str] = mapped_column(String(10), default="")
    priority: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)   # tie-break among equally specific RARC rows
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    category: Mapped[str] = mapped_column(String(200))
    subcategory: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    category_group: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)   # roll-up used by analytics
    is_denial: Mapped[Optional[str]] = mapped_column(String(1), nullable=True)    # Y / N (N = adjustment, not a denial)
    is_generic: Mapped[Optional[str]] = mapped_column(String(1), nullable=True)   # Y = RARC should refine the category
    suggested_action: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    provenance: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    source: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    source_url: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    version: Mapped[MappingVersion] = relationship(back_populates="rows")


class Classification(Base):
    """Rule-based classification of one denial line. No AI involved. One row per line (latest run)."""
    __tablename__ = "classification"
    id: Mapped[int] = mapped_column(primary_key=True)
    line_id: Mapped[int] = mapped_column(ForeignKey("invoice_line_denial.id"), unique=True, index=True)
    mapping_version_id: Mapped[int] = mapped_column(ForeignKey("mapping_version.id"), index=True)
    status: Mapped[str] = mapped_column(String(10), index=True)      # mapped | unmapped | ambiguous
    category: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    subcategory: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    category_group: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    matched_by: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)   # e.g. "carc", "carc+rarc"
    suggested_action: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    is_denial: Mapped[Optional[str]] = mapped_column(String(1), nullable=True)
    generic: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)         # matched row is a generic CARC
    needs_rarc_rule: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)  # generic CARC + RARC present, no RARC rule
    candidates: Mapped[Optional[str]] = mapped_column(Text, nullable=True)         # for ambiguous matches
    classified_by: Mapped[str] = mapped_column(String(32))
    classified_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)
    username: Mapped[str] = mapped_column(String(32))
    action: Mapped[str] = mapped_column(String(60))
    detail: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
