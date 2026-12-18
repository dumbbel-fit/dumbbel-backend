"""All tables from spec §3 (MySQL 8 flavour) + idempotency_keys.

MySQL has no partial indexes, so the spec's partial-unique rules are enforced with
STORED generated columns that are NULL when the rule doesn't apply (UNIQUE ignores NULLs):
  * plans: UNIQUE(gym_id, lower(name)) among active          -> active_name_key
  * payments: UNIQUE(gym_id, method, reference) while recorded -> ref_guard
  * gym_staff: exactly one owner per gym                       -> owner_guard
"""
from datetime import timezone

from sqlalchemy import (JSON, BigInteger, Boolean, Computed, Date, Enum, ForeignKey, Index, Integer, Numeric,
                        SmallInteger, String, Text, UniqueConstraint, func)
from sqlalchemy.dialects.mysql import DATETIME, LONGBLOB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from app.db import Base
from app.utils import uuid7


class UTCDateTime(TypeDecorator):
    """Stores naive UTC DATETIME(6); always returns tz-aware UTC."""
    impl = DATETIME(fsp=6)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value.replace(tzinfo=timezone.utc)


def pk():
    return mapped_column(String(36), primary_key=True, default=uuid7)


def fk(target: str, nullable=False, index=False, ondelete=None):
    return mapped_column(String(36), ForeignKey(target, ondelete=ondelete), nullable=nullable, index=index)


def created():
    return mapped_column(UTCDateTime, server_default=func.now(6), nullable=False)


def updated():
    return mapped_column(UTCDateTime, server_default=func.now(6), onupdate=func.now(6), nullable=False)


TS = UTCDateTime

APP_ENUM = ("admin", "member", "web", "console")


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = pk()
    phone: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    name: Mapped[str | None] = mapped_column(String(200))
    email: Mapped[str | None] = mapped_column(String(254))
    dob = mapped_column(Date, nullable=True)
    gender = mapped_column(Enum("female", "male", "other", name="gender"), nullable=True)
    photo_url: Mapped[str | None] = mapped_column(String(500))
    weekly_goal: Mapped[int] = mapped_column(SmallInteger, default=4, server_default="4", nullable=False)
    fitness_profile = mapped_column(JSON, nullable=True)  # age, height_cm, weight_kg, goal, diet, activity, allergies…
    show_on_leaderboard: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1", nullable=False)
    pingme_visible: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1", nullable=False)
    first_login_at = mapped_column(TS, nullable=True)
    last_login_at = mapped_column(TS, nullable=True)
    is_platform_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    deletion_requested_at = mapped_column(TS, nullable=True)
    deleted_at = mapped_column(TS, nullable=True)
    created_at = created()
    updated_at = updated()


class OtpCode(Base):
    __tablename__ = "otp_codes"
    id: Mapped[str] = pk()
    phone: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    code_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    app = mapped_column(Enum(*APP_ENUM, name="otp_app"), nullable=False)
    attempts: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0", nullable=False)
    expires_at = mapped_column(TS, nullable=False)
    consumed_at = mapped_column(TS, nullable=True)
    provider_ref: Mapped[str | None] = mapped_column(String(100))
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(500))
    created_at = created()
    __table_args__ = (Index("ix_otp_phone_created", "phone", "created_at"),)


class Session(Base):
    __tablename__ = "sessions"
    id: Mapped[str] = pk()
    user_id: Mapped[str] = fk("users.id", index=True)
    app = mapped_column(Enum(*APP_ENUM, name="session_app"), nullable=False)
    refresh_token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    device_name: Mapped[str | None] = mapped_column(String(200))
    platform: Mapped[str | None] = mapped_column(String(100))
    expires_at = mapped_column(TS, nullable=False)
    revoked_at = mapped_column(TS, nullable=True)
    last_used_at = mapped_column(TS, nullable=True)
    created_at = created()
    updated_at = updated()


class Gym(Base):
    __tablename__ = "gyms"
    id: Mapped[str] = pk()
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    code_prefix: Mapped[str] = mapped_column(String(3), unique=True, nullable=False)
    owner_user_id: Mapped[str] = fk("users.id", index=True)
    phone: Mapped[str | None] = mapped_column(String(32))
    email: Mapped[str | None] = mapped_column(String(254))
    address_line: Mapped[str | None] = mapped_column(String(300))
    area: Mapped[str | None] = mapped_column(String(120))
    city: Mapped[str | None] = mapped_column(String(120))
    state: Mapped[str | None] = mapped_column(String(120))
    pincode: Mapped[str | None] = mapped_column(String(10))
    lat = mapped_column(Numeric(9, 6), nullable=True)
    lng = mapped_column(Numeric(9, 6), nullable=True)
    hours = mapped_column(JSON, nullable=True)
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Kolkata", server_default="Asia/Kolkata", nullable=False)
    gstin: Mapped[str | None] = mapped_column(String(15))
    logo_url: Mapped[str | None] = mapped_column(String(500))
    status = mapped_column(Enum("pending", "active", "rejected", "suspended", name="gym_status"),
                           default="pending", server_default="pending", nullable=False, index=True)
    status_reason: Mapped[str | None] = mapped_column(Text)
    approved_at = mapped_column(TS, nullable=True)
    approved_by: Mapped[str | None] = fk("users.id", nullable=True)
    settings = mapped_column(JSON, nullable=True)
    org_id: Mapped[str | None] = mapped_column(String(36), index=True)  # branches of one business share an org_id
    checkin_secret: Mapped[str | None] = mapped_column(String(64))  # signs the printed check-in QR; rotate to revoke
    member_seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    receipt_seq: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    # demo / QA gym: kept as is, but left out of the console's platform numbers and Explore (app/services/testgyms.py)
    is_test: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    test_marked_at = mapped_column(TS, nullable=True)
    test_marked_by: Mapped[str | None] = mapped_column(String(36))
    created_at = created()
    updated_at = updated()


class GymDocument(Base):
    __tablename__ = "gym_documents"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id", index=True)
    type = mapped_column(Enum("gst_certificate", "trade_licence", "owner_id", name="doc_type"), nullable=False)
    file_key: Mapped[str] = mapped_column(String(500), nullable=False)
    status = mapped_column(Enum("submitted", "accepted", "rejected", name="doc_status"),
                           default="submitted", server_default="submitted", nullable=False)
    review_note: Mapped[str | None] = mapped_column(Text)
    reviewed_by: Mapped[str | None] = fk("users.id", nullable=True)
    reviewed_at = mapped_column(TS, nullable=True)
    created_at = created()
    updated_at = updated()


class GymStaff(Base):
    __tablename__ = "gym_staff"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id")
    user_id: Mapped[str] = fk("users.id", index=True)
    role = mapped_column(Enum("owner", "staff", name="staff_role"), nullable=False)
    can_record_payments: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    status = mapped_column(Enum("invited", "active", "deactivated", name="staff_status"),
                           default="invited", server_default="invited", nullable=False)
    invited_by: Mapped[str | None] = fk("users.id", nullable=True)
    invited_at = mapped_column(TS, nullable=True)
    joined_at = mapped_column(TS, nullable=True)
    deactivated_at = mapped_column(TS, nullable=True)
    staff_role: Mapped[str | None] = mapped_column(String(20), server_default="staff")  # manager|receptionist|trainer|staff
    permissions = mapped_column(JSON, nullable=True)  # explicit permission list; overrides the role preset
    owner_guard = mapped_column(SmallInteger, Computed("IF(role = 'owner', 1, NULL)", persisted=True))
    created_at = created()
    updated_at = updated()
    __table_args__ = (UniqueConstraint("gym_id", "user_id", name="uq_staff_gym_user"),
                      UniqueConstraint("gym_id", "owner_guard", name="uq_staff_one_owner"))


class GymMember(Base):
    __tablename__ = "gym_members"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id")
    user_id: Mapped[str] = fk("users.id", index=True)
    member_code: Mapped[str] = mapped_column(String(32), nullable=False)
    display_name: Mapped[str] = mapped_column(String(200), nullable=False)
    source = mapped_column(Enum("manual", "import", "app", name="member_source"), default="manual", nullable=False)
    import_id: Mapped[str | None] = fk("imports.id", nullable=True)
    emergency_contact: Mapped[str | None] = mapped_column(String(200))
    notes: Mapped[str | None] = mapped_column(Text)
    status = mapped_column(Enum("active", "archived", name="member_status"),
                           default="active", server_default="active", nullable=False)
    joined_on = mapped_column(Date, nullable=False)
    last_checkin_at = mapped_column(TS, nullable=True)
    best_streak: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)  # cache (§4)
    badges = mapped_column(JSON, nullable=True)  # {badge_key: earned_at ISO} — engagement
    claimed_at = mapped_column(TS, nullable=True)
    claim_disputed_at = mapped_column(TS, nullable=True)
    claim_dispute_note: Mapped[str | None] = mapped_column(Text)
    wa_opted_out_at = mapped_column(TS, nullable=True)  # member said STOP / staff switched WhatsApp off
    wa_opt_source: Mapped[str | None] = mapped_column(String(16))  # member | staff
    # personal training (info only: the fee is what the gym charges for PT, not a payment record)
    pt_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    pt_fee_paise: Mapped[int | None] = mapped_column(Integer)
    pt_trainer: Mapped[str | None] = mapped_column(String(120))
    created_at = created()
    updated_at = updated()
    __table_args__ = (UniqueConstraint("gym_id", "user_id", name="uq_member_gym_user"),
                      UniqueConstraint("gym_id", "member_code", name="uq_member_code"),
                      Index("ix_member_gym_status", "gym_id", "status"),
                      Index("ix_member_gym_lastcheckin", "gym_id", "last_checkin_at"),
                      Index("ix_member_gym_name", "gym_id", "display_name"))


class Plan(Base):
    __tablename__ = "plans"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id", index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    duration_days: Mapped[int] = mapped_column(Integer, nullable=False)
    price_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1", nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    offer_price_paise: Mapped[int | None] = mapped_column(Integer)  # when set, this is what members pay
    joining_fee_paise: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    gst_mode: Mapped[str] = mapped_column(String(10), default="inclusive", server_default="inclusive", nullable=False)
    gst_rate: Mapped[int] = mapped_column(SmallInteger, default=18, server_default="18", nullable=False)
    facilities = mapped_column(JSON, nullable=True)
    description: Mapped[str | None] = mapped_column(Text)
    freeze_allowed: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1", nullable=False)
    max_freeze_days: Mapped[int | None] = mapped_column(Integer)  # per-plan override of the gym setting
    cancellation_policy: Mapped[str | None] = mapped_column(Text)
    refund_policy: Mapped[str | None] = mapped_column(Text)
    group_size: Mapped[int | None] = mapped_column(SmallInteger)  # no longer used (group plans were removed); kept so no data is dropped
    active_name_key = mapped_column(String(120), Computed("IF(active, LOWER(name), NULL)", persisted=True))
    created_at = created()
    updated_at = updated()
    __table_args__ = (UniqueConstraint("gym_id", "active_name_key", name="uq_plan_active_name"),)


class Membership(Base):
    __tablename__ = "memberships"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id")
    member_id: Mapped[str] = fk("gym_members.id", index=True)
    plan_id: Mapped[str | None] = fk("plans.id", nullable=True, index=True)
    plan_name: Mapped[str] = mapped_column(String(120), nullable=False)
    price_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    discount_paise: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    start_date = mapped_column(Date, nullable=False)
    end_date = mapped_column(Date, nullable=False)
    state = mapped_column(Enum("scheduled", "active", "frozen", "cancelled", name="membership_state"),
                          default="active", nullable=False)
    cancelled_at = mapped_column(TS, nullable=True)
    cancel_reason: Mapped[str | None] = mapped_column(Text)
    refund_note: Mapped[str | None] = mapped_column(Text)
    source = mapped_column(Enum("manual", "import", name="membership_source"), default="manual", nullable=False)
    created_by: Mapped[str | None] = fk("users.id", nullable=True)
    joining_fee_paise: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    gst_paise: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    suspended_at = mapped_column(TS, nullable=True)  # access paused, days keep running
    suspended_by: Mapped[str | None] = mapped_column(String(36))
    suspend_reason: Mapped[str | None] = mapped_column(Text)
    group_id: Mapped[str | None] = mapped_column(String(36))  # memberships assigned together (Add member → Custom)
    created_at = created()
    updated_at = updated()
    __table_args__ = (Index("ix_ms_gym_end", "gym_id", "end_date"),
                      # "did they renew?" (a later plan for the same member) without reading every plan row
                      Index("ix_ms_member_state_start", "member_id", "state", "start_date", "created_at"),
                      # platform-wide "plans ending in this period" (console)
                      Index("ix_ms_end_state", "end_date", "state", "gym_id"),
                      # one gym's plans sold in a period (home screen, console)
                      Index("ix_ms_gym_created", "gym_id", "created_at"),
                      # one gym's live / ending plans from the index alone
                      Index("ix_ms_gym_end_cover", "gym_id", "end_date", "state", "start_date", "member_id"))


class MembershipFreeze(Base):
    __tablename__ = "membership_freezes"
    id: Mapped[str] = pk()
    membership_id: Mapped[str] = fk("memberships.id", index=True)
    from_date = mapped_column(Date, nullable=False)
    to_date = mapped_column(Date, nullable=True)
    days: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reason = mapped_column(Enum("travel", "medical", "other", name="freeze_reason"), nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[str | None] = fk("users.id", nullable=True)
    ended_by: Mapped[str | None] = fk("users.id", nullable=True)
    ended_at = mapped_column(TS, nullable=True)
    created_at = created()
    updated_at = updated()


class Payment(Base):
    __tablename__ = "payments"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id")
    member_id: Mapped[str] = fk("gym_members.id", index=True)
    membership_id: Mapped[str | None] = fk("memberships.id", nullable=True, index=True)
    amount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    method = mapped_column(Enum("cash", "upi", "card", "bank", name="pay_method"), nullable=False)
    reference: Mapped[str | None] = mapped_column(String(100))
    paid_at = mapped_column(TS, nullable=False)
    source = mapped_column(Enum("manual", "import", "app", name="pay_source"), default="manual", nullable=False)
    receipt_no: Mapped[str] = mapped_column(String(40), nullable=False)
    status = mapped_column(Enum("recorded", "voided", name="pay_status"), default="recorded", nullable=False)
    void_reason: Mapped[str | None] = mapped_column(Text)
    voided_by: Mapped[str | None] = fk("users.id", nullable=True)
    voided_at = mapped_column(TS, nullable=True)
    recorded_by: Mapped[str | None] = fk("users.id", nullable=True)
    note: Mapped[str | None] = mapped_column(Text)
    ref_guard = mapped_column(String(120), Computed(
        "IF(status = 'recorded' AND reference IS NOT NULL, CONCAT(method, ':', reference), NULL)", persisted=True))
    created_at = created()
    updated_at = updated()
    __table_args__ = (UniqueConstraint("gym_id", "receipt_no", name="uq_receipt"),
                      UniqueConstraint("gym_id", "ref_guard", name="uq_payment_reference"),
                      Index("ix_pay_gym_paid", "gym_id", "paid_at"),
                      # platform-wide money for a period (console), answered from the index alone
                      Index("ix_pay_paid_all", "paid_at", "status", "source", "gym_id", "amount_paise"),
                      # paid so far per plan (dues), answered from the index alone
                      Index("ix_pay_ms_status_amt", "membership_id", "status", "amount_paise"),
                      # one gym's money (collected today / this month / all time) from the index alone
                      Index("ix_pay_gym_status_paid", "gym_id", "status", "paid_at", "source", "amount_paise"))


class Checkin(Base):
    __tablename__ = "checkins"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id")
    member_id: Mapped[str | None] = fk("gym_members.id", nullable=True)
    membership_id: Mapped[str | None] = fk("memberships.id", nullable=True)
    at = mapped_column(TS, nullable=False)
    local_date = mapped_column(Date, nullable=False)
    method = mapped_column(Enum("qr", "manual", "self", name="checkin_method"), nullable=False)  # self = member scanned gym QR
    result = mapped_column(Enum("success", "duplicate", "expired", "frozen", "cancelled", "not_started",
                                "not_member", "invalid_token", "gym_inactive", "suspended",
                                "too_far", "location_required", name="checkin_result"), nullable=False)
    staff_user_id: Mapped[str | None] = fk("users.id", nullable=True)
    token_jti: Mapped[str | None] = mapped_column(String(64))
    device_id: Mapped[str | None] = mapped_column(String(120))
    distance_m: Mapped[int | None] = mapped_column(Integer)  # self check-in: member's distance from the gym
    note: Mapped[str | None] = mapped_column(Text)
    created_at = created()
    __table_args__ = (Index("ix_ci_gym_at", "gym_id", "at"),
                      Index("ix_ci_member_date", "member_id", "local_date"),
                      Index("ix_ci_gym_date_result", "gym_id", "local_date", "result"),
                      # one gym's check-ins by result then date (+ member, method, time), so "how many came in",
                      # first/last visit day, plan refusals and per-gym adoption counts are answered from the index alone
                      Index("ix_ci_gym_res_date_all", "gym_id", "result", "local_date", "member_id", "method", "at"),
                      # one gym's latest successful check-in and its self (gym QR) check-ins, from the index alone
                      Index("ix_ci_gym_res_method_at", "gym_id", "result", "method", "at"),
                      # platform-wide check-ins for a period (console, early warning): date first so recent days are
                      # one small range, and member/gym in the index so counts never read the rows
                      Index("ix_ci_date_all", "local_date", "result", "gym_id", "member_id", "method", "at"),
                      # one member's visits (streaks, "did they come in before their plan ended") from the index alone
                      Index("ix_ci_member_date_result", "member_id", "local_date", "result"))


class Import(Base):
    __tablename__ = "imports"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id", index=True)
    created_by: Mapped[str | None] = fk("users.id", nullable=True)
    file_key: Mapped[str | None] = mapped_column(String(500))
    file_name: Mapped[str | None] = mapped_column(String(300))
    file_size: Mapped[int | None] = mapped_column(Integer)
    status = mapped_column(Enum("uploaded", "parsing", "previewed", "committing", "completed", "failed", "cancelled",
                                name="import_status"), default="uploaded", nullable=False)
    headers = mapped_column(JSON, nullable=True)
    mapping = mapped_column(JSON, nullable=True)
    column_info = mapped_column(JSON, nullable=True)
    counts = mapped_column(JSON, nullable=True)
    error: Mapped[str | None] = mapped_column(Text)
    committed_at = mapped_column(TS, nullable=True)
    completed_at = mapped_column(TS, nullable=True)
    created_at = created()
    updated_at = updated()


class ImportRow(Base):
    __tablename__ = "import_rows"
    id: Mapped[str] = pk()
    import_id: Mapped[str] = fk("imports.id", ondelete="CASCADE")
    row_number: Mapped[int] = mapped_column(Integer, nullable=False)
    raw = mapped_column(JSON, nullable=False)
    normalized = mapped_column(JSON, nullable=True)
    overrides = mapped_column(JSON, nullable=True)  # owner edits from PATCH row; survive re-mapping
    outcome = mapped_column(Enum("ready", "existing", "fix", "skipped", "imported", "failed", name="import_outcome"),
                            nullable=False, default="fix")
    issues = mapped_column(JSON, nullable=True)
    suggestion = mapped_column(JSON, nullable=True)
    member_id: Mapped[str | None] = fk("gym_members.id", nullable=True)
    created_at = created()
    updated_at = updated()
    __table_args__ = (Index("ix_ir_import_outcome", "import_id", "outcome", "row_number"),)


class Invite(Base):
    __tablename__ = "invites"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id")
    member_id: Mapped[str | None] = fk("gym_members.id", nullable=True)
    staff_id: Mapped[str | None] = fk("gym_staff.id", nullable=True)
    kind = mapped_column(Enum("member_app", "staff", name="invite_kind"), nullable=False)
    phone: Mapped[str] = mapped_column(String(32), nullable=False)
    status = mapped_column(Enum("queued", "sent", "failed", "joined", name="invite_status"), default="queued", nullable=False)
    batch_id: Mapped[str | None] = mapped_column(String(36), index=True)
    provider_message_id: Mapped[str | None] = mapped_column(String(120))
    error: Mapped[str | None] = mapped_column(Text)
    sent_at = mapped_column(TS, nullable=True)
    joined_at = mapped_column(TS, nullable=True)
    created_at = created()
    updated_at = updated()
    __table_args__ = (Index("ix_inv_member_created", "member_id", "created_at"),
                      Index("ix_inv_gym_phone", "gym_id", "phone"))


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    gym_id: Mapped[str | None] = mapped_column(String(36), index=True)
    actor_user_id: Mapped[str | None] = mapped_column(String(36))
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_type: Mapped[str | None] = mapped_column(String(40))
    entity_id: Mapped[str | None] = mapped_column(String(36))
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    before = mapped_column(JSON, nullable=True)
    after = mapped_column(JSON, nullable=True)
    at = mapped_column(TS, server_default=func.now(6), nullable=False)
    created_at = created()
    __table_args__ = (Index("ix_audit_gym_id", "gym_id", "id"),
                      Index("ix_audit_actor", "gym_id", "actor_user_id", "id"),
                      Index("ix_audit_at", "at", "gym_id", "actor_user_id"))  # console usage: activity by day


class DeviceToken(Base):
    __tablename__ = "device_tokens"
    id: Mapped[str] = pk()
    user_id: Mapped[str] = fk("users.id", index=True)
    app = mapped_column(Enum("admin", "member", name="device_app"), nullable=False)
    platform = mapped_column(Enum("android", "ios", "web", name="device_platform"), nullable=False)
    expo_push_token: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    last_seen_at = mapped_column(TS, nullable=True)
    created_at = created()
    updated_at = updated()


class IdempotencyKey(Base):
    """Idempotency-Key store (spec §1): same key within 24 h returns the original response."""
    __tablename__ = "idempotency_keys"
    id: Mapped[str] = pk()
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    key: Mapped[str] = mapped_column(String(100), nullable=False)
    route: Mapped[str] = mapped_column(String(200), nullable=False)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    response = mapped_column(JSON, nullable=False)
    created_at = created()
    __table_args__ = (UniqueConstraint("user_id", "key", name="uq_idem_user_key"),)


class MemberNote(Base):
    """Dated note history on a member (staff only, never shown to the member)."""
    __tablename__ = "member_notes"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id")
    member_id: Mapped[str] = fk("gym_members.id", index=True)
    author_id: Mapped[str | None] = fk("users.id", nullable=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    deleted_at = mapped_column(TS, nullable=True)
    created_at = created()
    updated_at = updated()


class GymUpiAccount(Base):
    """The gym's own UPI IDs; members pay straight to the gym (0% fees, no aggregator)."""
    __tablename__ = "gym_upi_accounts"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id", index=True)
    vpa: Mapped[str] = mapped_column(String(120), nullable=False)
    payee_name: Mapped[str] = mapped_column(String(120), nullable=False)
    label: Mapped[str | None] = mapped_column(String(60))
    # personal = individual UPI ID (UPI apps block "tap to pay" links to these → QR / copy-ID flow)
    # merchant = business UPI ID (PhonePe/Paytm/GPay for Business, BharatPe…) → one-tap app links work
    account_type: Mapped[str] = mapped_column(String(10), default="personal", server_default="personal", nullable=False)
    merchant_code: Mapped[str | None] = mapped_column(String(4))  # MCC, e.g. 7997 (health/fitness clubs)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="1", nullable=False)
    created_by: Mapped[str | None] = fk("users.id", nullable=True)
    created_at = created()
    updated_at = updated()
    __table_args__ = (UniqueConstraint("gym_id", "vpa", name="uq_gym_vpa"),)


class StaffShift(Base):
    """A staff member's day at the gym: check-in and check-out from their phone, with where they were at that moment
    (only at those two moments; nothing is tracked in between)."""
    __tablename__ = "staff_shifts"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id", index=True)
    staff_id: Mapped[str] = fk("gym_staff.id", index=True)
    user_id: Mapped[str] = fk("users.id")
    local_date = mapped_column(Date, nullable=False)
    in_at = mapped_column(TS, nullable=False)
    in_lat = mapped_column(Numeric(9, 6), nullable=True)
    in_lng = mapped_column(Numeric(9, 6), nullable=True)
    in_accuracy_m: Mapped[int | None] = mapped_column(Integer)
    in_distance_m: Mapped[int | None] = mapped_column(Integer)  # from the gym; null = gym location not set or not shared
    out_at = mapped_column(TS, nullable=True)
    out_lat = mapped_column(Numeric(9, 6), nullable=True)
    out_lng = mapped_column(Numeric(9, 6), nullable=True)
    out_accuracy_m: Mapped[int | None] = mapped_column(Integer)
    out_distance_m: Mapped[int | None] = mapped_column(Integer)
    auto_out = mapped_column(Boolean, nullable=False, default=False, server_default="0")  # ended by itself after 8 h
    created_at = created()
    updated_at = updated()
    __table_args__ = (Index("ix_shift_gym_date", "gym_id", "local_date"),)


class UpiPaymentRequest(Base):
    """A UPI collection: QR / intent with exact amount -> member submits UTR -> staff verify -> Payment recorded.
    A UTR is a claim, not proof: staff must confirm the credit in their bank app (see YouPI-PG guidance)."""
    __tablename__ = "upi_payment_requests"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id")
    member_id: Mapped[str] = fk("gym_members.id", index=True)
    membership_id: Mapped[str | None] = fk("memberships.id", nullable=True)
    upi_account_id: Mapped[str] = fk("gym_upi_accounts.id")
    vpa: Mapped[str] = mapped_column(String(120), nullable=False)  # snapshot
    payee_name: Mapped[str] = mapped_column(String(120), nullable=False)
    account_type: Mapped[str] = mapped_column(String(10), default="personal", server_default="personal", nullable=False)
    merchant_code: Mapped[str | None] = mapped_column(String(4))
    amount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    ref: Mapped[str] = mapped_column(String(35), nullable=False, unique=True)  # UPI tr
    note: Mapped[str | None] = mapped_column(String(80))
    status = mapped_column(Enum("pending", "claimed", "verified", "rejected", "expired", "cancelled",
                                name="upi_req_status"), default="pending", nullable=False)
    created_via = mapped_column(Enum("staff", "member", name="upi_req_via"), nullable=False)
    purpose: Mapped[str] = mapped_column(String(10), default="dues", server_default="dues", nullable=False)  # dues|renewal
    plan_id: Mapped[str | None] = mapped_column(String(36))  # renewal: plan to start once verified
    result_membership_id: Mapped[str | None] = mapped_column(String(36))  # renewal: membership created on verify
    created_by: Mapped[str | None] = fk("users.id", nullable=True)
    utr: Mapped[str | None] = mapped_column(String(40))
    auto_confirmed = mapped_column(Boolean, nullable=False, default=False, server_default="0")  # confirmed by the member's UTR
    checked_at = mapped_column(TS, nullable=True)  # owner looked at their bank and said "received"
    claimed_at = mapped_column(TS, nullable=True)
    decided_by: Mapped[str | None] = fk("users.id", nullable=True)
    decided_at = mapped_column(TS, nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(Text)
    payment_id: Mapped[str | None] = fk("payments.id", nullable=True)
    expires_at = mapped_column(TS, nullable=False)
    renewal_token_id: Mapped[str | None] = mapped_column(String(36), index=True)  # started from a renewal link
    created_at = created()
    updated_at = updated()
    __table_args__ = (Index("ix_upi_gym_status", "gym_id", "status", "created_at"),)


class CreditApplication(Base):
    """Member credit (advance / overpayment) used to pay a membership's dues. Not money in: just an allocation.
    due(membership) = price − payments on it − credit applied to it."""
    __tablename__ = "credit_applications"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id")
    member_id: Mapped[str] = fk("gym_members.id", index=True)
    membership_id: Mapped[str] = fk("memberships.id", index=True)
    amount_paise: Mapped[int] = mapped_column(Integer, nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(36))
    reversed_at = mapped_column(TS, nullable=True)  # set when the credit behind it was voided
    created_at = created()
    updated_at = updated()


class FoodLog(Base):
    """Member food & water log (nutrition tab). Macros entered or estimated by the AI from free text."""
    __tablename__ = "food_logs"
    id: Mapped[str] = pk()
    user_id: Mapped[str] = fk("users.id")
    local_date = mapped_column(Date, nullable=False)
    meal: Mapped[str] = mapped_column(String(12), nullable=False)  # breakfast|lunch|snack|dinner|water
    text: Mapped[str | None] = mapped_column(String(300))
    items = mapped_column(JSON, nullable=True)
    kcal: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    protein_g: Mapped[float] = mapped_column(Numeric(6, 1), default=0, server_default="0", nullable=False)
    carbs_g: Mapped[float] = mapped_column(Numeric(6, 1), default=0, server_default="0", nullable=False)
    fat_g: Mapped[float] = mapped_column(Numeric(6, 1), default=0, server_default="0", nullable=False)
    water_ml: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    source: Mapped[str] = mapped_column(String(8), default="manual", server_default="manual", nullable=False)  # manual|ai
    created_at = created()
    updated_at = updated()
    __table_args__ = (Index("ix_food_user_date", "user_id", "local_date"),)


class GymPhoto(Base):
    """Photos of the gym (at least 3 are required before a gym can be approved)."""
    __tablename__ = "gym_photos"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id", index=True)
    file_key: Mapped[str] = mapped_column(String(500), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    created_by: Mapped[str | None] = mapped_column(String(36))
    created_at = created()
    updated_at = updated()


class GymVisit(Base):
    """A visit / free trial booked from DUMBBEL Explore. requested → confirmed → visited → joined
    (or cancelled by either side, or no_show)."""
    __tablename__ = "gym_visits"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id", index=True)
    user_id: Mapped[str] = fk("users.id", index=True)
    name: Mapped[str | None] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(32))
    visit_date = mapped_column(Date, nullable=False)
    slot: Mapped[str] = mapped_column(String(5), nullable=False)  # "HH:MM" gym local time
    note: Mapped[str | None] = mapped_column(String(500))
    goal: Mapped[str | None] = mapped_column(String(40))
    status = mapped_column(Enum("requested", "confirmed", "cancelled", "visited", "no_show", "joined", name="visit_status"),
                           default="requested", server_default="requested", nullable=False)
    cancelled_by: Mapped[str | None] = mapped_column(String(10))  # member | gym
    gym_note: Mapped[str | None] = mapped_column(String(500))
    handled_by: Mapped[str | None] = mapped_column(String(36))
    handled_at = mapped_column(TS, nullable=True)
    member_id: Mapped[str | None] = mapped_column(String(36))
    created_at = created()
    updated_at = updated()
    __table_args__ = (Index("ix_visit_gym_status_date", "gym_id", "status", "visit_date"),)


class StoredFile(Base):
    """Uploaded files (photos, logos, documents, import sheets) kept in the database when no S3/R2/GCS bucket is
    configured — Cloud Run's disk is wiped on every restart/deploy, the database isn't."""
    __tablename__ = "stored_files"
    key: Mapped[str] = mapped_column(String(300), primary_key=True)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    data = mapped_column(LONGBLOB, nullable=False)
    created_at = created()


# ---------------- WhatsApp (Meta Cloud API) ----------------
class GymWhatsApp(Base):
    """One WhatsApp Business number per gym. The access token is stored encrypted (Fernet) and never returned."""
    __tablename__ = "gym_whatsapp"
    gym_id: Mapped[str] = mapped_column(String(36), ForeignKey("gyms.id"), primary_key=True)
    provider: Mapped[str] = mapped_column(String(8), default="cloud", server_default="cloud", nullable=False)  # cloud (Meta) | web (QR link via Evolution API)
    instance_name: Mapped[str | None] = mapped_column(String(60), unique=True)  # Evolution instance (web provider)
    next_send_at = mapped_column(TS, nullable=True)  # web provider: earliest time the linked number may send again
    waba_id: Mapped[str | None] = mapped_column(String(40), index=True)
    phone_number_id: Mapped[str | None] = mapped_column(String(40), unique=True)
    display_phone: Mapped[str | None] = mapped_column(String(32))
    verified_name: Mapped[str | None] = mapped_column(String(200))
    quality: Mapped[str | None] = mapped_column(String(20))
    token_enc: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="disconnected", server_default="disconnected", nullable=False)  # connected|error|disconnected
    last_error: Mapped[str | None] = mapped_column(String(500))
    connected_via: Mapped[str | None] = mapped_column(String(16))  # manual | embedded
    connected_by: Mapped[str | None] = mapped_column(String(36))
    connected_at = mapped_column(TS, nullable=True)
    checked_at = mapped_column(TS, nullable=True)
    # linked (web) numbers: when the link last dropped. Stays "connected" while WhatsApp reconnects on its own;
    # only a link that is still down after the grace period (or a logout from the phone) is shown as unlinked.
    link_lost_at = mapped_column(TS, nullable=True)
    consent_confirmed_at = mapped_column(TS, nullable=True)  # owner attested members agreed to WhatsApp updates
    settings = mapped_column(JSON, nullable=True)  # automations, send hour
    created_at = created()
    updated_at = updated()


class WaTemplate(Base):
    __tablename__ = "wa_templates"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id", index=True)
    key: Mapped[str] = mapped_column(String(40), nullable=False)  # expiry_reminder, welcome, …
    meta_name: Mapped[str | None] = mapped_column(String(120))
    meta_id: Mapped[str | None] = mapped_column(String(40))
    language: Mapped[str] = mapped_column(String(10), default="en", server_default="en", nullable=False)
    category: Mapped[str] = mapped_column(String(16), nullable=False)  # UTILITY | MARKETING
    body: Mapped[str] = mapped_column(Text, nullable=False)  # with {{member_name}}-style variables
    button_text: Mapped[str | None] = mapped_column(String(25))  # set → URL button to the renewal link
    status: Mapped[str] = mapped_column(String(16), default="draft", server_default="draft", nullable=False)  # draft|pending|approved|rejected|paused|disabled
    reject_reason: Mapped[str | None] = mapped_column(String(300))
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    submitted_at = mapped_column(TS, nullable=True)
    created_at = created()
    updated_at = updated()
    __table_args__ = (UniqueConstraint("gym_id", "key", name="uq_wa_tpl_gym_key"),)


class WaMessage(Base):
    """Outbox + history. queued → sending → sent → delivered → read, or failed / cancelled.
    `dedupe_key` (unique per gym) is what stops a reminder going out twice."""
    __tablename__ = "wa_messages"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id")
    member_id: Mapped[str | None] = mapped_column(String(36), index=True)
    membership_id: Mapped[str | None] = mapped_column(String(36))
    phone: Mapped[str] = mapped_column(String(32), nullable=False)
    event: Mapped[str] = mapped_column(String(40), nullable=False)
    category: Mapped[str] = mapped_column(String(16), nullable=False)
    template_key: Mapped[str] = mapped_column(String(40), nullable=False)
    vars = mapped_column(JSON, nullable=True)
    body: Mapped[str | None] = mapped_column(Text)  # rendered text shown in history
    status: Mapped[str] = mapped_column(String(12), default="queued", server_default="queued", nullable=False)
    wamid: Mapped[str | None] = mapped_column(String(120), unique=True)
    error_code: Mapped[str | None] = mapped_column(String(20))
    error: Mapped[str | None] = mapped_column(String(500))
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    next_attempt_at = mapped_column(TS, nullable=True)
    dedupe_key: Mapped[str | None] = mapped_column(String(120))
    batch_id: Mapped[str | None] = mapped_column(String(36), index=True)
    trigger: Mapped[str] = mapped_column(String(10), default="auto", server_default="auto", nullable=False)  # auto | manual
    created_by: Mapped[str | None] = mapped_column(String(36))
    sent_at = mapped_column(TS, nullable=True)
    delivered_at = mapped_column(TS, nullable=True)
    read_at = mapped_column(TS, nullable=True)
    failed_at = mapped_column(TS, nullable=True)
    created_at = created()
    updated_at = updated()
    __table_args__ = (UniqueConstraint("gym_id", "dedupe_key", name="uq_wa_msg_dedupe"),
                      Index("ix_wa_msg_gym_created", "gym_id", "created_at"),
                      Index("ix_wa_msg_queue", "status", "next_attempt_at"))


class RenewalToken(Base):
    """Personal renewal link (https://dumbbel.fit/renew/<token>). Only the SHA-256 of the token is stored."""
    __tablename__ = "renewal_tokens"
    id: Mapped[str] = pk()
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    gym_id: Mapped[str] = fk("gyms.id", index=True)
    member_id: Mapped[str] = mapped_column(String(36), index=True, nullable=False)
    message_id: Mapped[str | None] = mapped_column(String(36), index=True)
    source: Mapped[str] = mapped_column(String(16), default="whatsapp", server_default="whatsapp", nullable=False)
    expires_at = mapped_column(TS, nullable=False)
    opened_at = mapped_column(TS, nullable=True)
    used_at = mapped_column(TS, nullable=True)  # a renewal through this link was completed
    result_membership_id: Mapped[str | None] = mapped_column(String(36))
    revoked_at = mapped_column(TS, nullable=True)
    created_at = created()


class ExploreEvent(Base):
    """What people look for in DUMBBEL Explore (search / gym page view). Feeds the console demand map.
    Location is rounded to ~1 km before it is stored; no IP address or device is kept."""
    __tablename__ = "explore_events"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(8), nullable=False)  # search | view
    user_id: Mapped[str | None] = mapped_column(String(36))
    gym_id: Mapped[str | None] = mapped_column(String(36), index=True)
    lat = mapped_column(Numeric(6, 2), nullable=True)
    lng = mapped_column(Numeric(6, 2), nullable=True)
    q: Mapped[str | None] = mapped_column(String(80))
    city: Mapped[str | None] = mapped_column(String(80))
    results: Mapped[int | None] = mapped_column(Integer)  # search: gyms returned
    nearest_km = mapped_column(Numeric(6, 1), nullable=True)  # search: distance to the closest listed gym
    created_at = created()
    __table_args__ = (Index("ix_explore_ev_kind_at", "kind", "created_at"),)


class ExecFollowup(Base):
    """Console call-list log: the team called / messaged a gym, snoozed an alert, or left a note."""
    __tablename__ = "exec_followups"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id", index=True)
    reason: Mapped[str | None] = mapped_column(String(40))  # the alert it answers; NULL = the whole gym
    action: Mapped[str] = mapped_column(String(12), nullable=False)  # called | messaged | snoozed | note
    note: Mapped[str | None] = mapped_column(String(500))
    snooze_until = mapped_column(Date, nullable=True)
    by_user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    created_at = created()


# ---------------- Gym deletion (owner asks, console deletes) ----------------
class GymDeletionRequest(Base):
    """An owner asked for their gym to be deleted. Only the console acts on it. `gym_id` is a plain column (no foreign
    key) so the request survives the gym it deleted. pending → completed | rejected | cancelled."""
    __tablename__ = "gym_deletion_requests"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = mapped_column(String(36), index=True, nullable=False)
    gym_name: Mapped[str] = mapped_column(String(200), nullable=False)
    code_prefix: Mapped[str | None] = mapped_column(String(3))
    city: Mapped[str | None] = mapped_column(String(120))
    requested_by: Mapped[str] = mapped_column(String(36), nullable=False)
    requester_name: Mapped[str | None] = mapped_column(String(200))
    requester_phone: Mapped[str | None] = mapped_column(String(32))
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(12), default="pending", server_default="pending", nullable=False, index=True)
    decided_by: Mapped[str | None] = mapped_column(String(36))
    decided_at = mapped_column(TS, nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text)
    archive_id: Mapped[str | None] = mapped_column(String(36))
    pending_guard = mapped_column(String(36), Computed("IF(status = 'pending', gym_id, NULL)", persisted=True))
    created_at = created()
    updated_at = updated()
    __table_args__ = (UniqueConstraint("pending_guard", name="uq_gym_del_one_pending"),)


class GymArchive(Base):
    """Everything a deleted gym had, as zlib-compressed JSON (one list of rows per table). Uploaded files are not
    kept: only their keys. Read the rows back with GET /internal/gym-archives/{id}/download."""
    __tablename__ = "gym_archives"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = mapped_column(String(36), index=True, nullable=False)
    gym_name: Mapped[str] = mapped_column(String(200), nullable=False)
    code_prefix: Mapped[str | None] = mapped_column(String(3))
    city: Mapped[str | None] = mapped_column(String(120))
    owner_user_id: Mapped[str | None] = mapped_column(String(36))
    owner_name: Mapped[str | None] = mapped_column(String(200))
    owner_phone: Mapped[str | None] = mapped_column(String(32))
    request_id: Mapped[str | None] = mapped_column(String(36))
    reason: Mapped[str | None] = mapped_column(Text)
    counts = mapped_column(JSON, nullable=True)  # rows archived per table, files removed, accounts removed
    raw_bytes: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0", nullable=False)
    data_bytes: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0", nullable=False)
    data = mapped_column(LONGBLOB, nullable=False)
    deleted_by: Mapped[str] = mapped_column(String(36), nullable=False)
    deleted_at = mapped_column(TS, nullable=False)
    created_at = created()


class AssistantLog(Base):
    """Ask DUMBBEL: what owners and managers asked, what it answered, and whether it helped. Lets the team see
    what gyms find hard. Holds only the question and answer text (the numbers it used are counts and money)."""
    __tablename__ = "assistant_logs"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id", index=True)
    user_id: Mapped[str] = fk("users.id")
    question: Mapped[str] = mapped_column(Text, nullable=False)
    answer: Mapped[str | None] = mapped_column(Text)
    topic: Mapped[str | None] = mapped_column(String(20))  # numbers | how_to | other
    provider: Mapped[str | None] = mapped_column(String(16))
    ms: Mapped[int | None] = mapped_column(Integer)
    helpful = mapped_column(Boolean, nullable=True)
    created_at = created()


class WorkoutPlan(Base):
    """A member's workout plan for one week (Mon–Sun, India time) and what they've done of it. Exercises stay the
    same through a 4-week block (week_in_block 1–4) so progress can be tracked; a new block brings fresh ones."""
    __tablename__ = "workout_plans"
    id: Mapped[str] = pk()
    user_id: Mapped[str] = fk("users.id", index=True)
    week_start = mapped_column(Date, nullable=False)
    block_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    week_in_block: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    variant: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    inputs = mapped_column(JSON, nullable=False)    # the profile the plan was built from
    plan = mapped_column(JSON, nullable=False)
    progress = mapped_column(JSON, nullable=True)   # {"days": {"0": {"done": true, "at": "...", "sets": {"main_legs": 3}}}}
    created_at = created()
    updated_at = updated()
    __table_args__ = (UniqueConstraint("user_id", "week_start", name="uq_workout_week"),)


class StepDay(Base):
    """Steps a member walked on one day (India time), as counted by their phone (Health Connect on Android, Apple
    Health on iPhone, or the web app's motion sensor). The phone sends its running totals for the day; we keep the
    highest numbers seen, so a late or repeated sync never lowers them."""
    __tablename__ = "step_days"
    id: Mapped[str] = pk()
    user_id: Mapped[str] = fk("users.id", index=True)
    day = mapped_column(Date, nullable=False)
    steps: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="web")  # web · android · ios · manual
    calories = mapped_column(Integer, nullable=True)    # active kcal from Health Connect / HealthKit; null = we estimate
    distance_m = mapped_column(Integer, nullable=True)  # metres from the phone; null = we estimate
    created_at = created()
    updated_at = updated()
    __table_args__ = (UniqueConstraint("user_id", "day", name="uq_step_day"),)


class PlatformSetting(Base):
    """Global platform settings controlled from the executive console (e.g. seasonal/festival dashboard effects)."""
    __tablename__ = "platform_settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value = mapped_column(JSON, nullable=True)
    updated_by: Mapped[str | None] = mapped_column(String(36))
    updated_at = updated()


# ---------------- PingMe (in-app gym check-in 1-to-1 messaging) ----------------
class PingMeThread(Base):
    """1-to-1 DM thread between two members of the same gym.
    Canonical ordering: member_a_id < member_b_id so each pair has at most one thread per gym."""
    __tablename__ = "pingme_threads"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id", index=True)
    member_a_id: Mapped[str] = fk("gym_members.id", index=True)
    member_b_id: Mapped[str] = fk("gym_members.id", index=True)
    last_message_at = mapped_column(TS, nullable=True, index=True)
    last_message_preview: Mapped[str | None] = mapped_column(String(160))
    last_sender_member_id: Mapped[str | None] = mapped_column(String(36))
    member_a_read_at = mapped_column(TS, nullable=True)
    member_b_read_at = mapped_column(TS, nullable=True)
    created_at = created()
    updated_at = updated()
    __table_args__ = (
        UniqueConstraint("gym_id", "member_a_id", "member_b_id", name="uq_pingme_thread_pair"),
        Index("ix_pingme_threads_gym_last", "gym_id", "last_message_at"),
    )


class PingMeMessage(Base):
    """A single 1-to-1 message sent inside a PingMeThread while both members were checked in."""
    __tablename__ = "pingme_messages"
    id: Mapped[str] = pk()
    thread_id: Mapped[str] = fk("pingme_threads.id", index=True)
    gym_id: Mapped[str] = fk("gyms.id", index=True)
    sender_member_id: Mapped[str] = fk("gym_members.id", index=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    client_id: Mapped[str | None] = mapped_column(String(64))
    deleted_at = mapped_column(TS, nullable=True)
    created_at = created()
    __table_args__ = (
        Index("ix_pingme_msg_thread_created", "thread_id", "created_at"),
    )


class PingMeBlock(Base):
    """User-level block in PingMe: hides each other on the floor and locks any existing DM thread."""
    __tablename__ = "pingme_blocks"
    id: Mapped[str] = pk()
    blocker_user_id: Mapped[str] = fk("users.id", index=True)
    blocked_user_id: Mapped[str] = fk("users.id", index=True)
    gym_id: Mapped[str | None] = fk("gyms.id", nullable=True, index=True)
    created_at = created()
    __table_args__ = (
        UniqueConstraint("blocker_user_id", "blocked_user_id", name="uq_pingme_block_pair"),
    )


class PingMeReport(Base):
    """Safety report filed by a member against another member or message inside PingMe."""
    __tablename__ = "pingme_reports"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id", index=True)
    reporter_user_id: Mapped[str] = fk("users.id", index=True)
    reported_user_id: Mapped[str] = fk("users.id", index=True)
    thread_id: Mapped[str | None] = fk("pingme_threads.id", nullable=True)
    message_id: Mapped[str | None] = fk("pingme_messages.id", nullable=True)
    reason = mapped_column(
        Enum("harassment", "spam", "inappropriate", "fake_profile", "other", name="pingme_report_reason"),
        nullable=False,
    )
    note: Mapped[str | None] = mapped_column(String(500))
    status = mapped_column(
        Enum("open", "reviewed", "dismissed", name="pingme_report_status"),
        default="open",
        server_default="open",
        nullable=False,
    )
    created_at = created()


class PingMeFriend(Base):
    """Friend request & friendship between two members of the same gym.
    Canonical ordering: member_a_id < member_b_id so each pair has one row per gym."""
    __tablename__ = "pingme_friends"
    id: Mapped[str] = pk()
    gym_id: Mapped[str] = fk("gyms.id", index=True)
    member_a_id: Mapped[str] = fk("gym_members.id", index=True)
    member_b_id: Mapped[str] = fk("gym_members.id", index=True)
    requester_member_id: Mapped[str] = fk("gym_members.id", index=True)
    status = mapped_column(
        Enum("pending", "accepted", "declined", name="pingme_friend_status"),
        default="pending",
        server_default="pending",
        nullable=False,
        index=True,
    )
    responded_at = mapped_column(TS, nullable=True)
    created_at = created()
    updated_at = updated()
    __table_args__ = (
        UniqueConstraint("gym_id", "member_a_id", "member_b_id", name="uq_pingme_friend_pair"),
        Index("ix_pingme_friends_gym_status", "gym_id", "status"),
    )
