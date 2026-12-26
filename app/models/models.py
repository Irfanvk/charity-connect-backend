from sqlalchemy import Column, Integer, String, Float, Date, DateTime, Boolean, Text, Enum, ForeignKey, UniqueConstraint, Index, text
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from app.database import Base
import enum
from datetime import datetime

class UserRole(str, enum.Enum):
    SUPERADMIN = "superadmin"
    ADMIN = "admin"
    # Views every report, payment and campaign; follows up payments (creates payments, uploads
    # proof, records cash, sends reminders) but never approves, rejects or edits members.
    EXECUTIVE = "executive"
    MEMBER = "member"


class ChallanStatus(str, enum.Enum):
    GENERATED = "generated"
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class ChallanType(str, enum.Enum):
    MONTHLY = "monthly"
    CAMPAIGN = "campaign"


class LegacyRequestType(str, enum.Enum):
    APPROVAL = "approval"
    QUESTION = "question"
    COMPLAINT = "complaint"
    SUGGESTION = "suggestion"
    PAYMENT_CHANGE = "payment_change"
    OTHER = "other"


class RequestType(str, enum.Enum):
    MONTHLY_AMOUNT_CHANGE = "monthly_amount_change"
    PROFILE_UPDATE = "profile_update"
    COMPLAINT = "complaint"
    SUGGESTION = "suggestion"
    GENERAL = "general"


class RequestStatus(str, enum.Enum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class NotificationStatus(str, enum.Enum):
    SENT = "sent"
    READ = "read"
    UNREAD = "unread"


class User(Base):
    __tablename__ = "users"
    
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String(255), unique=True, index=True, nullable=False)
    email = Column(String(255), unique=True, index=True, nullable=True)
    phone = Column(String(20), unique=True, index=True, nullable=True)
    password_hash = Column(String(255), nullable=False)
    role = Column(Enum(UserRole), default=UserRole.MEMBER, nullable=False)
    is_active = Column(Boolean, default=True)
    avatar_url = Column(String(500), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    full_name = Column(String(255), nullable=True)
    preferred_language = Column(String(5), nullable=True)  # en | ml | kn (app language)
    last_seen_at = Column(DateTime, nullable=True)
    notification_permission = Column(String(20), nullable=True)
    notification_permission_updated_at = Column(DateTime, nullable=True)
    device_display_mode = Column(String(30), nullable=True)
    last_activity_user_agent = Column(String(500), nullable=True)
    quiet_hours_enabled = Column(Boolean, default=False, nullable=False)
    quiet_hours_start = Column(String(5), nullable=True)  # 'HH:MM' IST
    quiet_hours_end = Column(String(5), nullable=True)  # 'HH:MM' IST
    whatsapp_phone = Column(String(20), nullable=True)
    # Set when a self-activation is approved; cleared once the welcome screen is seen.
    welcome_pending = Column(Boolean, default=False, nullable=False, server_default="false")
    # Monthly payment reminder. NULL enabled = on (default); NULL day = the organisation's day.
    payment_reminder_enabled = Column(Boolean, nullable=True)
    payment_reminder_day = Column(Integer, nullable=True)  # 1-28
    onboarding_completed_at = Column(DateTime, nullable=True)
    # Web app build last reported by this user's device (see /users/me/device-status).
    app_version = Column(String(40), nullable=True)
    app_version_seen_at = Column(DateTime, nullable=True)
    
    # Relationships
    member = relationship("Member", back_populates="user", uselist=False)
    notifications = relationship("Notification", back_populates="user")
    audit_logs = relationship("AuditLog", back_populates="user")
    requests = relationship("Request", back_populates="created_by_user")

    @property
    def member_code(self):
        return self.member.member_code if self.member else None

    @property
    def actor_label(self) -> str:
        """How this person is shown as the one who did something: "admin (A12)" for admins
        (never their name), their own name for members."""
        from app.utils.admin_codes import actor_label
        return actor_label(self)


class Member(Base):
    __tablename__ = "members"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, unique=True)
    member_code = Column(String(50), unique=True, nullable=False, index=True)
    monthly_amount = Column(Float, default=0.0)
    address = Column(Text, nullable=True)
    country = Column(String(2), nullable=True, index=True)  # ISO code, see app/utils/countries.py
    city = Column(String(100), nullable=True)
    date_of_birth = Column(Date, nullable=True)  # only the year is shown, on the member ID card
    join_date = Column(DateTime, server_default=func.now())
    status = Column(String(50), default="active")  # active, inactive, suspended
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    full_name = Column(String(255), nullable=True)
    # False: not a monthly member (e.g. gives one-time contributions only) - owes no monthly fees.
    monthly_member = Column(Boolean, nullable=False, default=True, server_default="1")
    # False while a fee the member chose when joining by invite waits for an admin to confirm it.
    fee_confirmed = Column(Boolean, nullable=False, default=True, server_default="1")
    
    # Relationships
    user = relationship("User", back_populates="member")
    challans = relationship("Challan", back_populates="member")

    @property
    def username(self):
        return self.user.username if self.user else None

    @property
    def member_id(self):
        return self.member_code

    @property
    def phone(self):
        if self.user:
            return self.user.phone
        return None

    @property
    def email(self):
        if self.user:
            return self.user.email
        return None


class PaymentReminderLog(Base):
    """One row per reminder sent, so a member never gets the same reminder twice."""
    __tablename__ = "payment_reminder_logs"
    __table_args__ = (UniqueConstraint("member_id", "month", "kind", name="uq_payment_reminder_member_month_kind"),)

    id = Column(Integer, primary_key=True, index=True)
    member_id = Column(Integer, ForeignKey("members.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    month = Column(String(7), nullable=False)  # YYYY-MM (IST)
    kind = Column(String(20), nullable=False)  # first | follow_up
    sent_at = Column(DateTime, server_default=func.now(), nullable=False)


class MemberFee(Base):
    """A member's monthly fee over time: ``amount`` applies from ``effective_from`` (YYYY-MM)
    until the next entry. The fee for a month is the latest entry starting on or before it
    (for a tie, the one saved last). A member with no entries pays ``members.monthly_amount``
    for every month (the state before fee history existed)."""
    __tablename__ = "member_fees"

    id = Column(Integer, primary_key=True, index=True)
    member_id = Column(Integer, ForeignKey("members.id"), nullable=False, index=True)
    amount = Column(Float, nullable=False)
    effective_from = Column(String(7), nullable=False)
    source = Column(String(20), nullable=False, default="admin")  # start | admin | request
    changed_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    note = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    # Admin change "from a chosen month": the fee before it (for the history), and later entries
    # it overrode are kept but marked replaced (never deleted; ignored when working out a fee).
    old_amount = Column(Float, nullable=True)
    replaced_at = Column(DateTime, nullable=True)
    replaced_by_fee_id = Column(Integer, nullable=True)


class SignInPlace(Base):
    """Where a login signed in from (approximate, from the connection's internet address): one row
    per place, with when it was first and last seen and how often. The address itself is not
    kept. Admins and superadmins see these ("Sign-in locations")."""
    __tablename__ = "sign_in_places"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    city = Column(String(120), nullable=True)
    region = Column(String(120), nullable=True)
    country_code = Column(String(2), nullable=False)
    first_seen = Column(DateTime, nullable=False, default=datetime.utcnow)
    last_seen = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    times = Column(Integer, nullable=False, default=1)
    last_source = Column(String(20), nullable=True)  # sign_in | app_open


class ExcusedMonth(Base):
    """A month a member owes nothing for (e.g. no work that month), agreed by an admin.
    status: approved (counts) | requested (asked by the member, waiting) | rejected."""
    __tablename__ = "excused_months"
    __table_args__ = (UniqueConstraint("member_id", "month", name="uq_excused_member_month"),)

    id = Column(Integer, primary_key=True, index=True)
    member_id = Column(Integer, ForeignKey("members.id"), nullable=False, index=True)
    month = Column(String(7), nullable=False)
    status = Column(String(12), nullable=False, default="approved", index=True)
    reason = Column(Text, nullable=True)
    requested_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    decided_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    decided_at = Column(DateTime, nullable=True)
    decision_note = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)


class MemberPledge(Base):
    """For one year (January to December) the member promises a total amount
    instead of paying every month - for seasonal work. Months are not owed one by one; what
    is left of the pledge is owed by the end of July."""
    __tablename__ = "member_pledges"
    __table_args__ = (UniqueConstraint("member_id", "year", name="uq_pledge_member_year"),)

    id = Column(Integer, primary_key=True, index=True)
    member_id = Column(Integer, ForeignKey("members.id"), nullable=False, index=True)
    year = Column(Integer, nullable=False)
    amount = Column(Float, nullable=False)
    note = Column(Text, nullable=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class ProofFile(Base):
    """Every payment proof uploaded through the app, with its fingerprint, so a proof chosen
    first and attached later (multi-month payments) can still be checked for reuse."""
    __tablename__ = "proof_files"

    id = Column(Integer, primary_key=True, index=True)
    ref = Column(String(500), nullable=False, unique=True, index=True)  # stored URL / path
    sha256 = Column(String(64), nullable=False, index=True)
    utr = Column(String(40), nullable=True, index=True)  # UTR read from the screenshot (receipt_reader), if any
    paid_on = Column(Date, nullable=True)  # date and amount read from the screenshot, if any
    paid_amount = Column(Float, nullable=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)


class NumberSequence(Base):
    """Running numbers, one row per series (e.g. ``PG-2526`` for Aug 2025 - Jul 2026)."""
    __tablename__ = "number_sequences"

    key = Column(String(30), primary_key=True)
    last = Column(Integer, nullable=False, default=0)


class NudgeLog(Base):
    """One row per follow-up sent (key like ``challan:12:48h`` or ``admin-digest:2026-11-20``),
    so restarts and several workers never send the same one twice."""
    __tablename__ = "nudge_logs"

    id = Column(Integer, primary_key=True, index=True)
    key = Column(String(80), unique=True, nullable=False, index=True)
    sent_at = Column(DateTime, server_default=func.now(), nullable=False)


class MemberActivation(Base):
    """An existing (imported) member asking to activate their own account.

    Nothing touches the member's user account until an admin approves. The
    chosen password is kept here (hashed) so the applicant can sign in to see
    the status of their request.
    """
    __tablename__ = "member_activations"

    id = Column(Integer, primary_key=True, index=True)
    member_id = Column(Integer, ForeignKey("members.id"), nullable=False, index=True)
    member_code_entered = Column(String(50), nullable=False)
    full_name = Column(String(255), nullable=False)
    username = Column(String(255), nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)
    phone = Column(String(20), nullable=False)
    email = Column(String(255), nullable=True)
    whatsapp_phone = Column(String(20), nullable=True)
    country = Column(String(2), nullable=True)
    city = Column(String(100), nullable=True)
    last_paid_month = Column(String(7), nullable=True)  # YYYY-MM, optional proof
    date_of_birth = Column(Date, nullable=True)
    status = Column(String(20), nullable=False, default="pending", index=True)  # pending | approved | rejected
    rejection_reason = Column(Text, nullable=True)
    admin_notes = Column(Text, nullable=True)
    reviewed_by_admin_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    source_ip = Column(String(64), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    # The member whose card (QR or shared link) the person came from, if any. Admins only.
    referred_by_member_id = Column(Integer, ForeignKey("members.id"), nullable=True)

    member = relationship("Member", foreign_keys=[member_id])
    reviewed_by = relationship("User", foreign_keys=[reviewed_by_admin_id])
    referred_by = relationship("Member", foreign_keys=[referred_by_member_id])


class MembershipApplication(Base):
    """Someone new asking to become a member (from a member's card page or the login page).

    Nothing is created until an admin approves: approval makes the member record (next Member
    ID, the fee and start month the admin sets) and the login with the username and password the
    person chose (kept hashed here so they can sign in to see where their request stands).
    """
    __tablename__ = "membership_applications"

    id = Column(Integer, primary_key=True, index=True)
    full_name = Column(String(255), nullable=False)
    username = Column(String(255), nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)
    phone = Column(String(20), nullable=False)
    email = Column(String(255), nullable=True)
    whatsapp_phone = Column(String(20), nullable=True)
    country = Column(String(2), nullable=True)
    city = Column(String(100), nullable=True)
    date_of_birth = Column(Date, nullable=True)
    note = Column(Text, nullable=True)  # why they want to join / how they know the member
    photo_url = Column(String(500), nullable=True)  # waiting photo; becomes their photo on approval
    referred_by_member_id = Column(Integer, ForeignKey("members.id"), nullable=True)
    came_from = Column(String(20), nullable=True)  # card | login
    status = Column(String(20), nullable=False, default="pending", index=True)  # pending | approved | rejected
    rejection_reason = Column(Text, nullable=True)
    admin_notes = Column(Text, nullable=True)
    reviewed_by_admin_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    reviewed_at = Column(DateTime, nullable=True)
    created_member_id = Column(Integer, ForeignKey("members.id"), nullable=True)
    source_ip = Column(String(64), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    referred_by = relationship("Member", foreign_keys=[referred_by_member_id])
    created_member = relationship("Member", foreign_keys=[created_member_id])
    reviewed_by = relationship("User", foreign_keys=[reviewed_by_admin_id])


class Invite(Base):
    __tablename__ = "invites"
    
    id = Column(Integer, primary_key=True, index=True)
    invite_code = Column(String(50), unique=True, nullable=False, index=True)
    email = Column(String(255), nullable=True, index=True)
    phone = Column(String(20), nullable=True, index=True)
    is_used = Column(Boolean, default=False)
    used_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    expiry_date = Column(DateTime, nullable=False)
    created_by_admin_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime, server_default=func.now())
    
    # Relationships
    used_by = relationship("User", foreign_keys=[used_by_user_id])
    created_by = relationship("User", foreign_keys=[created_by_admin_id])


class Campaign(Base):
    __tablename__ = "campaigns"
    
    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    image_url = Column(String(1024), nullable=True)
    target_mode = Column(String(20), nullable=False, default="targeted")
    target_amount = Column(Float, nullable=True)
    min_amount = Column(Float, nullable=False, default=100.0)
    start_date = Column(DateTime, nullable=False)
    end_date_mode = Column(String(20), nullable=False, default="fixed")
    end_date = Column(DateTime, nullable=True)
    is_active = Column(Boolean, default=True)
    created_by_admin_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    
    # Relationships
    created_by = relationship("User", foreign_keys=[created_by_admin_id])
    challans = relationship("Challan", back_populates="campaign")

    @property
    def created_by_name(self):
        return self.created_by.actor_label if self.created_by else None

    @property
    def status(self):
        if not self.is_active:
            return "cancelled"
        if self.end_date and self.end_date < datetime.utcnow():
            return "completed"
        return "active"

class Challan(Base):
    __tablename__ = "challans"
    # One live monthly payment per member per month (rejected ones don't count). The app checks
    # this too; the database rule stops two taps at once creating two. Added to existing
    # databases at startup (see app/database.py) only when no duplicates exist.
    __table_args__ = (
        Index(
            "uq_challans_member_month_live", "member_id", "month", unique=True,
            postgresql_where=text("type = 'MONTHLY' AND status <> 'REJECTED'"),
            sqlite_where=text("type = 'MONTHLY' AND status <> 'REJECTED'"),
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    member_id = Column(Integer, ForeignKey("members.id"), nullable=False)
    type = Column(Enum(ChallanType), nullable=False)  # monthly or campaign
    campaign_id = Column(Integer, ForeignKey("campaigns.id"), nullable=True)
    month = Column(String(20), nullable=True)  # YYYY-MM format for monthly
    amount = Column(Float, nullable=False)
    payment_method = Column(String(50), nullable=True)  # cash, bank transfer, etc.
    proof_path = Column(String(255), nullable=True)
    status = Column(Enum(ChallanStatus), default=ChallanStatus.GENERATED, nullable=False)
    approved_by_admin_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    rejection_reason = Column(Text, nullable=True)
    bulk_group_id = Column(String(50), ForeignKey("challan_bulk_groups.bulk_group_id"), nullable=True, index=True)
    created_at = Column(DateTime, server_default=func.now())
    proof_uploaded_at = Column(DateTime, nullable=True)
    # Who handed in the proof (the member, an executive or an admin). Older rows: unknown.
    proof_uploaded_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    approved_at = Column(DateTime, nullable=True)
    reversed_at = Column(DateTime, nullable=True)
    reversed_by_admin_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    reversal_reason = Column(Text, nullable=True)
    # Who rejected it and when (older rejections are filled in from the audit log).
    rejected_by_admin_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    rejected_at = Column(DateTime, nullable=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    entry_source = Column(String(20), nullable=True)  # self | admin | import
    transaction_ref = Column(String(100), nullable=True)
    received_on = Column(Date, nullable=True)
    collected_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    entry_notes = Column(Text, nullable=True)
    # Real payment number, e.g. PG-2526-0042 (financial year + running number). Months paid
    # together with one proof share it. Older and imported rows have none (shown as CH-<id>).
    challan_no = Column(String(30), nullable=True, index=True)
    # Fingerprint of the proof file, and a note when the same file was used for another payment.
    proof_sha256 = Column(String(64), nullable=True, index=True)
    proof_duplicate_of = Column(String(255), nullable=True)
    proof_utr = Column(String(40), nullable=True)  # UTR read from the proof screenshot (a hint for admins)
    proof_paid_on = Column(Date, nullable=True)  # date and amount read from it (hints too)
    proof_amount = Column(Float, nullable=True)
    # Checked against the bank when approved: amount actually received, note, bank record file
    received_amount = Column(Float, nullable=True)
    verification_note = Column(Text, nullable=True)
    bank_record_path = Column(String(500), nullable=True)

    @property
    def member_code(self) -> str | None:
        """The member's ID as people know it (e.g. MEM-0042), not the database number."""
        return self.member.member_code if self.member else None

    @property
    def submitted(self) -> bool:
        """False for a 'not paid yet' challan (generated, or imported pending without proof)."""
        from app.services.challan_state import is_submitted
        return is_submitted(self)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    
    # Relationships
    member = relationship("Member", back_populates="challans")
    campaign = relationship("Campaign", back_populates="challans")
    approved_by = relationship("User", foreign_keys=[approved_by_admin_id])
    reversed_by = relationship("User", foreign_keys=[reversed_by_admin_id])
    rejected_by = relationship("User", foreign_keys=[rejected_by_admin_id])
    created_by = relationship("User", foreign_keys=[created_by_user_id])
    collected_by = relationship("User", foreign_keys=[collected_by_user_id])
    proof_uploaded_by = relationship("User", foreign_keys=[proof_uploaded_by_user_id])
    bulk_group = relationship("BulkChallanGroup", back_populates="challans")

    @property
    def created_by_name(self):
        return self.created_by.actor_label if self.created_by else None

    @property
    def collected_by_name(self):
        return self.collected_by.actor_label if self.collected_by else None

    @property
    def approved_by_name(self):
        return self.approved_by.actor_label if self.approved_by else None

    @property
    def member_user_id(self):
        return self.member.user_id if self.member else None

    @property
    def reversed_by_name(self):
        return self.reversed_by.actor_label if self.reversed_by else None

    @property
    def rejected_by_name(self):
        return self.rejected_by.actor_label if self.rejected_by else None

    @property
    def proof_uploaded_by_name(self):
        return self.proof_uploaded_by.actor_label if self.proof_uploaded_by else None


class BulkChallanGroup(Base):
    __tablename__ = "challan_bulk_groups"
    
    id = Column(Integer, primary_key=True, index=True)
    bulk_group_id = Column(String(50), unique=True, nullable=False, index=True)
    challan_no = Column(String(30), nullable=True, index=True)  # same number as its challans
    proof_sha256 = Column(String(64), nullable=True, index=True)
    proof_duplicate_of = Column(String(255), nullable=True)
    proof_utr = Column(String(40), nullable=True)  # UTR read from the proof screenshot (a hint for admins)
    proof_paid_on = Column(Date, nullable=True)  # date and amount read from it (hints too)
    proof_amount = Column(Float, nullable=True)
    # Checked against the bank when approved (also copied onto each month's challan)
    received_on = Column(Date, nullable=True)
    transaction_ref = Column(String(100), nullable=True)
    payment_method = Column(String(50), nullable=True)
    received_amount = Column(Float, nullable=True)
    verification_note = Column(Text, nullable=True)
    bank_record_path = Column(String(500), nullable=True)
    member_id = Column(Integer, ForeignKey("members.id"), nullable=False)
    amount_per_month = Column(Float, nullable=False)
    total_amount = Column(Float, nullable=False)
    proof_file_id = Column(String(255), nullable=False)
    status = Column(String(20), default="pending_approval", nullable=False)  # pending_approval, approved, rejected
    months_list = Column(Text, nullable=False)  # JSON array of months
    challan_ids_list = Column(Text, nullable=False)  # JSON array of challan IDs
    admin_notes = Column(Text, nullable=True)
    approved_by_admin_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    rejection_reason = Column(Text, nullable=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime, server_default=func.now())
    approved_at = Column(DateTime, nullable=True)
    rejected_at = Column(DateTime, nullable=True)
    rejected_by_admin_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    reversed_at = Column(DateTime, nullable=True)
    reversed_by_admin_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    reversal_reason = Column(Text, nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    notes = Column(Text, nullable=True)  # Member notes
    
    # Relationships
    member = relationship("Member")
    created_by = relationship("User", foreign_keys=[created_by_user_id])
    approved_by = relationship("User", foreign_keys=[approved_by_admin_id])
    challans = relationship("Challan", back_populates="bulk_group")


class Notification(Base):
    __tablename__ = "notifications"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    title = Column(String(255), nullable=False)
    message = Column(Text, nullable=False)
    target_role = Column(Enum(UserRole), nullable=True)  # Send to specific role if null=all
    type = Column(String(20), nullable=False, default="info")  # info|success|warning|payment|campaign (display category)
    is_read = Column(Boolean, default=False)
    read_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    category = Column(String(30), nullable=True)
    link_url = Column(String(255), nullable=True)
    entity_type = Column(String(30), nullable=True)
    entity_id = Column(Integer, nullable=True)
    is_urgent = Column(Boolean, default=False, nullable=False)

    # Relationships
    user = relationship("User", back_populates="notifications")


class PushSubscription(Base):
    __tablename__ = "push_subscriptions"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    endpoint = Column(Text, nullable=False, unique=True)
    p256dh = Column(String(255), nullable=False)
    auth = Column(String(255), nullable=False)
    user_agent = Column(String(500), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    vapid_key_id = Column(String(32), nullable=True)
    last_success_at = Column(DateTime, nullable=True)
    last_failure_at = Column(DateTime, nullable=True)
    last_failure_reason = Column(String(255), nullable=True)
    device_label = Column(String(100), nullable=True)

    user = relationship("User")


class NotificationPreference(Base):
    __tablename__ = "notification_preferences"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    category = Column(String(30), nullable=False)
    push_enabled = Column(Boolean, default=True, nullable=False)


class Request(Base):
    __tablename__ = "requests"

    id = Column(Integer, primary_key=True, index=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    request_type = Column(Enum(LegacyRequestType, name="requesttype"), nullable=False, default=LegacyRequestType.QUESTION)
    subject = Column(String(255), nullable=False)
    message = Column(Text, nullable=False)
    priority = Column(String(20), nullable=False, default="medium")
    status = Column(String(20), nullable=False, default="pending")
    admin_response = Column(Text, nullable=True)
    resolved_by = Column(String(255), nullable=True)
    resolved_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    # Relationships
    created_by_user = relationship("User", back_populates="requests")


class MemberRequest(Base):
    __tablename__ = "member_requests"

    id = Column(Integer, primary_key=True, index=True)
    member_id = Column(Integer, ForeignKey("members.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    request_type = Column(
        Enum(
            RequestType,
            name="requesttype_v2",
            values_callable=lambda enum_cls: [item.value for item in enum_cls],
        ),
        nullable=False,
    )
    status = Column(
        Enum(
            RequestStatus,
            name="requeststatus",
            values_callable=lambda enum_cls: [item.value.lower() for item in enum_cls],
        ),
        nullable=False,
        default=RequestStatus.PENDING,
    )



    subject = Column(String(255), nullable=True)
    message = Column(Text, nullable=False)

    requested_amount = Column(Float, nullable=True)
    current_amount = Column(Float, nullable=True)
    requested_changes = Column(Text, nullable=True)

    admin_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    admin_notes = Column(Text, nullable=True)
    rejection_reason = Column(Text, nullable=True)

    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now(), nullable=False)
    resolved_at = Column(DateTime, nullable=True)

    member = relationship("Member", foreign_keys=[member_id])
    user = relationship("User", foreign_keys=[user_id])
    admin = relationship("User", foreign_keys=[admin_id])


class AuditLog(Base):
    __tablename__ = "audit_logs"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    action = Column(String(255), nullable=False)
    entity_type = Column(String(50), nullable=False)  # Member, Challan, Campaign, etc.
    entity_id = Column(Integer, nullable=False)
    old_values = Column(Text, nullable=True)  # JSON
    new_values = Column(Text, nullable=True)  # JSON
    ip_address = Column(String(45), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    
    # Relationships
    user = relationship("User", back_populates="audit_logs")

    @property
    def performed_by(self):
        if self.user:
            return self.user.email or self.user.username or f"User #{self.user_id}"
        if self.user_id is not None:
            return f"User #{self.user_id}"
        return "System"

    @property
    def performed_by_name(self):
        if self.user:
            return self.user.full_name or self.user.username or self.user.email or f"User #{self.user_id}"
        if self.user_id is not None:
            return f"User #{self.user_id}"
        return "System"

    @property
    def performed_by_role(self):
        if self.user and self.user.role is not None:
            return self.user.role.value if hasattr(self.user.role, "value") else str(self.user.role)
        return None


class ReliefClaim(Base):
    """Relief fund claim for a GCC member: death, serious illness or retirement (see relief_service)."""
    __tablename__ = "relief_claims"

    id = Column(Integer, primary_key=True, index=True)
    member_id = Column(Integer, ForeignKey("members.id"), nullable=False, index=True)
    reason = Column(String(20), nullable=False)               # death | illness | retirement
    illness_type = Column(String(30), nullable=True)          # heart_attack | kidney_failure | cancer | stroke
    details = Column(Text, nullable=True)
    amount = Column(Float, nullable=False)
    status = Column(String(20), nullable=False, default="pending", index=True)  # pending | approved | rejected | paid | cancelled
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=False)

    receiver_name = Column(String(255), nullable=False)
    receiver_relation = Column(String(50), nullable=True)     # self | wife | son | ...
    receiver_phone = Column(String(30), nullable=True)
    receiver_bank_account = Column(String(40), nullable=True)
    receiver_ifsc = Column(String(20), nullable=True)
    receiver_bank_name = Column(String(120), nullable=True)
    receiver_upi = Column(String(120), nullable=True)

    gulf_from_year = Column(Integer, nullable=True)
    gulf_to_year = Column(Integer, nullable=True)
    documents = Column(Text, nullable=False, default="[]")      # JSON [{kind, url, name}]
    eligibility = Column(Text, nullable=True)                  # JSON snapshot of the checks when created

    rejected_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    rejection_reason = Column(Text, nullable=True)
    decided_at = Column(DateTime, nullable=True)
    fund_utilization_id = Column(Integer, ForeignKey("fund_utilizations.id"), nullable=True)
    paid_on = Column(DateTime, nullable=True)
    paid_method = Column(String(30), nullable=True)
    paid_reference = Column(String(120), nullable=True)
    paid_receipt_url = Column(String(500), nullable=True)
    paid_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    cancelled_reason = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    member = relationship("Member", foreign_keys=[member_id])
    created_by = relationship("User", foreign_keys=[created_by_user_id])
    approvals = relationship("ReliefApproval", back_populates="claim", cascade="all, delete-orphan",
                             order_by="ReliefApproval.created_at")


class ReliefApproval(Base):
    """One admin's decision on a relief claim; one per admin per claim."""
    __tablename__ = "relief_approvals"
    __table_args__ = (UniqueConstraint("claim_id", "admin_user_id", name="uq_relief_approval_admin"),)

    id = Column(Integer, primary_key=True, index=True)
    claim_id = Column(Integer, ForeignKey("relief_claims.id"), nullable=False, index=True)
    admin_user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    decision = Column(String(10), nullable=False)               # approve | reject
    note = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    claim = relationship("ReliefClaim", back_populates="approvals")
    admin = relationship("User", foreign_keys=[admin_user_id])


class Banner(Base):
    """An image banner for occasions, shown on the login page and/or dashboards between two times."""
    __tablename__ = "banners"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(120), nullable=False)           # admins' name for it; shown as the image's alt text
    message = Column(String(300), nullable=True)
    image_url = Column(String(500), nullable=False)
    button_label = Column(String(40), nullable=True)
    button_link = Column(String(300), nullable=True)       # app path (/Campaigns) or https link
    show_on_login = Column(Boolean, nullable=False, default=False)
    show_to_members = Column(Boolean, nullable=False, default=True)
    show_to_admins = Column(Boolean, nullable=False, default=True)
    starts_at = Column(DateTime, nullable=False)           # naive UTC
    ends_at = Column(DateTime, nullable=False)             # naive UTC
    is_active = Column(Boolean, nullable=False, default=True)  # False = paused
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    updated_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    created_by = relationship("User", foreign_keys=[created_by_user_id])
    updated_by = relationship("User", foreign_keys=[updated_by_user_id])


class AppSetting(Base):
    """Key-value store for application-level settings managed by admins."""
    __tablename__ = "app_settings"

    id = Column(Integer, primary_key=True, index=True)
    key = Column(String(100), unique=True, nullable=False, index=True)
    value = Column(Text, nullable=False, default="")
    updated_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class FundUtilization(Base):
    """Records how collected funds have been utilized."""
    __tablename__ = "fund_utilizations"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    amount = Column(Float, nullable=False)
    category = Column(String(100), nullable=True)      # e.g. "Medical", "Education", "Infrastructure"
    recipient = Column(String(255), nullable=True)     # person/org that received the funds
    date = Column(DateTime, nullable=False, default=datetime.utcnow)
    registered_by_admin_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    status = Column(String(20), nullable=False, default="pending", server_default="pending")
    approved_by_admin_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    approved_at = Column(DateTime, nullable=True)
    rejection_reason = Column(Text, nullable=True)
    rejected_by_admin_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    rejected_at = Column(DateTime, nullable=True)
    reversed_at = Column(DateTime, nullable=True)
    reversed_by_admin_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    reversal_reason = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    # Relationships
    registered_by = relationship("User", foreign_keys=[registered_by_admin_id])
    approved_by = relationship("User", foreign_keys=[approved_by_admin_id])
    reversed_by = relationship("User", foreign_keys=[reversed_by_admin_id])
    rejected_by = relationship("User", foreign_keys=[rejected_by_admin_id])


class PasswordResetRequest(Base):
    """Tracks admin-mediated password reset requests."""
    __tablename__ = "password_reset_requests"

    id = Column(Integer, primary_key=True, index=True)
    identifier = Column(String(255), nullable=False)           # email / username / phone submitted
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)  # resolved user
    status = Column(String(20), nullable=False, default="pending")  # pending|approved|rejected|used
    reset_token = Column(String(128), unique=True, nullable=True, index=True)
    token_expires_at = Column(DateTime, nullable=True)
    admin_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    admin_notes = Column(Text, nullable=True)
    rejection_reason = Column(Text, nullable=True)
    created_at = Column(DateTime, server_default=func.now(), nullable=False)
    resolved_at = Column(DateTime, nullable=True)

    # Relationships
    user = relationship("User", foreign_keys=[user_id])
    admin = relationship("User", foreign_keys=[admin_id])


class WipeApproval(Base):
    """The superadmin "System wipe" needs a second superadmin: one asks (with a purpose), another
    approves, then the first runs it within 24 hours, once. A fresh backup must exist too."""
    __tablename__ = "system_wipe_approvals"

    id = Column(Integer, primary_key=True, index=True)
    requested_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    purpose = Column(Text, nullable=False)
    requested_at = Column(DateTime, server_default=func.now(), nullable=False)
    approved_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    approved_at = Column(DateTime, nullable=True)
    used_at = Column(DateTime, nullable=True)


class PasskeyCredential(Base):
    """A fingerprint / face / screen-lock sign-in (WebAuthn passkey) a person added on a device.
    Only the public key is stored; the secret never leaves their phone."""
    __tablename__ = "passkey_credentials"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    credential_id = Column(String(512), nullable=False, unique=True, index=True)  # base64url
    public_key = Column(Text, nullable=False)                                      # base64url (COSE)
    sign_count = Column(Integer, nullable=False, default=0)
    transports = Column(String(200), nullable=True)                                # "internal,hybrid"
    label = Column(String(80), nullable=True)                                      # "Android phone"
    created_at = Column(DateTime, server_default=func.now())
    last_used_at = Column(DateTime, nullable=True)

    user = relationship("User")
