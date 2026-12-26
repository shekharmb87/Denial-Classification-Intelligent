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


class ProviderEnrollment(Base):
    """An NPI the user states is enrolled / credentialed with a payer. Provider data only; no patient data.
    Absence from this list only means something for a payer that has at least one row here."""
    __tablename__ = "provider_enrollment"
    __table_args__ = (UniqueConstraint("payer_key", "npi"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    payer_key: Mapped[str] = mapped_column(String(120), index=True)
    payer_name: Mapped[str] = mapped_column(String(120))
    npi: Mapped[str] = mapped_column(String(10), index=True)
    note: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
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


class AnalysisRun(Base):
    """One root-cause analysis of a batch. Runs are kept (never overwritten) so later review decisions
    can always point at exactly what the analyst was shown."""
    __tablename__ = "analysis_run"
    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("upload_batch.id"), index=True)
    run_by: Mapped[str] = mapped_column(String(32))
    run_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    as_of: Mapped[dt.date] = mapped_column(Date)                 # date used for deadline calculations
    mapping_version_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    rules_hash: Mapped[str] = mapped_column(String(64))          # fingerprint of the rule + action files used
    lines_analysed: Mapped[int] = mapped_column(Integer)
    counts_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class AnalysisLine(Base):
    """Outcome for one denial line in a run (also covers lines with no hypotheses)."""
    __tablename__ = "analysis_line"
    __table_args__ = (UniqueConstraint("run_id", "line_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("analysis_run.id"), index=True)
    line_id: Mapped[int] = mapped_column(ForeignKey("invoice_line_denial.id"), index=True)
    outcome: Mapped[str] = mapped_column(String(12))             # analysed | non_denial | unmapped
    primary_status: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)
    primary_hypothesis_id: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    warnings_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class RootCauseHypothesis(Base):
    __tablename__ = "root_cause_hypothesis"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("analysis_run.id"), index=True)
    line_id: Mapped[int] = mapped_column(ForeignKey("invoice_line_denial.id"), index=True)
    rule_id: Mapped[str] = mapped_column(String(40))
    hypothesis_id: Mapped[str] = mapped_column(String(60))
    statement: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(12), index=True)  # supported | possible | insufficient | contradicted
    rank: Mapped[int] = mapped_column(Integer)                   # 1 = best for the line
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    evidence_json: Mapped[str] = mapped_column(Text)
    missing_json: Mapped[str] = mapped_column(Text)


class Recommendation(Base):
    """A suggested next step. Always a suggestion: review_status starts 'pending' and a person must act on it."""
    __tablename__ = "recommendation"
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("analysis_run.id"), index=True)
    line_id: Mapped[int] = mapped_column(ForeignKey("invoice_line_denial.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    action_id: Mapped[str] = mapped_column(String(60))
    label: Mapped[str] = mapped_column(String(200))
    detail: Mapped[str] = mapped_column(Text)
    owner: Mapped[str] = mapped_column(String(60))
    kind: Mapped[str] = mapped_column(String(20))
    draft_only: Mapped[bool] = mapped_column(Boolean, default=False)
    source: Mapped[str] = mapped_column(String(10))              # rule | mapping | system
    hypothesis_id: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    rationale: Mapped[str] = mapped_column(Text)
    evidence_json: Mapped[str] = mapped_column(Text)
    missing_json: Mapped[str] = mapped_column(Text)
    review_status: Mapped[str] = mapped_column(String(12), default="pending")


class PriorityRun(Base):
    """One worklist built from one analysis run. Kept (never overwritten) so later review decisions can point at
    exactly the ranking a person was shown."""
    __tablename__ = "priority_run"
    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("upload_batch.id"), index=True)
    analysis_run_id: Mapped[int] = mapped_column(ForeignKey("analysis_run.id"), index=True)
    run_by: Mapped[str] = mapped_column(String(32))
    run_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    policy_hash: Mapped[str] = mapped_column(String(64))
    items: Mapped[int] = mapped_column(Integer)
    counts_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class PriorityItem(Base):
    """One ranked denial line. Non-denial adjustments are not on the worklist."""
    __tablename__ = "priority_item"
    __table_args__ = (UniqueConstraint("run_id", "line_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("priority_run.id"), index=True)
    line_id: Mapped[int] = mapped_column(ForeignKey("invoice_line_denial.id"), index=True)
    rank: Mapped[int] = mapped_column(Integer)
    tier: Mapped[str] = mapped_column(String(16), index=True)
    score: Mapped[float] = mapped_column(Numeric(5, 1, asdecimal=False))
    outstanding_balance: Mapped[Optional[float]] = mapped_column(_money(), nullable=True)
    appeal_deadline: Mapped[Optional[dt.date]] = mapped_column(Date, nullable=True)
    appeal_days_remaining: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    primary_status: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)
    first_action: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    owner: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    components_json: Mapped[str] = mapped_column(Text)
    reasons_json: Mapped[str] = mapped_column(Text)


class ReviewDecision(Base):
    """One human decision about one suggested step. Append-only (a database trigger blocks UPDATE and DELETE): the step's
    current status is the latest decision, and the whole history stays for audit. Decisions are tied to the analysis run
    the reviewer was shown."""
    __tablename__ = "review_decision"
    id: Mapped[int] = mapped_column(primary_key=True)
    recommendation_id: Mapped[int] = mapped_column(ForeignKey("recommendation.id"), index=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("analysis_run.id"), index=True)
    line_id: Mapped[int] = mapped_column(ForeignKey("invoice_line_denial.id"), index=True)
    action: Mapped[str] = mapped_column(String(14))
    from_status: Mapped[str] = mapped_column(String(12))
    to_status: Mapped[str] = mapped_column(String(12))
    actor: Mapped[str] = mapped_column(String(32))
    actor_role: Mapped[str] = mapped_column(String(16))
    comment: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    attested: Mapped[bool] = mapped_column(Boolean, default=False)       # approver confirmed they reviewed the evidence
    stale_reasons_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)   # what was out of date when they decided
    decided_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class AiOutput(Base):
    """Text written by the AI model. Kept apart from every rule-based table: nothing here feeds back into classification,
    root cause, priority or analytics. `request_json` is exactly what was sent to the model (already de-identified)."""
    __tablename__ = "ai_output"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(24), index=True)            # line_explanation | executive_summary
    batch_id: Mapped[int] = mapped_column(ForeignKey("upload_batch.id"), index=True)
    line_id: Mapped[Optional[int]] = mapped_column(ForeignKey("invoice_line_denial.id"), nullable=True, index=True)
    analysis_run_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    priority_run_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    model_requested: Mapped[str] = mapped_column(String(60))
    model_served: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)
    prompt_version: Mapped[str] = mapped_column(String(12))
    input_hash: Mapped[str] = mapped_column(String(64), index=True)
    request_json: Mapped[str] = mapped_column(Text)
    output_json: Mapped[str] = mapped_column(Text)
    ungrounded_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)   # numbers in the output not found in the input
    usage_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class AppSetting(Base):
    """Small key/value store for admin-editable settings (e.g. the provider name shown in the header)."""
    __tablename__ = "app_setting"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_by: Mapped[str] = mapped_column(String(32))
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)
    username: Mapped[str] = mapped_column(String(32))
    action: Mapped[str] = mapped_column(String(60))
    detail: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class LoginThrottle(Base):
    """Consecutive failed sign-ins per known username (cleared by a good sign-in). Not part of the audit trail: it is working
    state that expires, so it may be updated freely; each failure and lock-out is also written to the audit log."""
    __tablename__ = "login_throttle"
    username: Mapped[str] = mapped_column(String(32), primary_key=True)
    failures: Mapped[int] = mapped_column(Integer, default=0)
    last_failure_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
