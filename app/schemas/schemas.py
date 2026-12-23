import re
from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Optional, List, Any, Dict
from datetime import date, datetime
from enum import Enum

from app.utils.countries import normalize_city, normalize_country


class UserRole(str, Enum):
    SUPERADMIN = "superadmin"
    ADMIN = "admin"
    MEMBER = "member"


class ChallanStatus(str, Enum):
    GENERATED = "generated"
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class ChallanType(str, Enum):
    MONTHLY = "monthly"
    CAMPAIGN = "campaign"


class CampaignTargetMode(str, Enum):
    TARGETED = "targeted"
    UNLIMITED = "unlimited"


class CampaignEndDateMode(str, Enum):
    FIXED = "fixed"
    OPEN = "open"


class RequestType(str, Enum):
    MONTHLY_AMOUNT_CHANGE = "monthly_amount_change"
    PROFILE_UPDATE = "profile_update"
    COMPLAINT = "complaint"
    SUGGESTION = "suggestion"
    GENERAL = "general"


class RequestStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


PLATFORM_START_MONTH_STR = "2024-08"


def _validate_platform_start_month(month_value: str) -> str:
    value = (month_value or "").strip()
    if not value:
        return value
    if len(value) != 7 or value[4] != "-":
        raise ValueError("Month must be in YYYY-MM format")
    if value < PLATFORM_START_MONTH_STR:
        raise ValueError(f"Month must be {PLATFORM_START_MONTH_STR} or later")
    return value


# Auth Schemas
class UserLogin(BaseModel):
    username: Optional[str] = None  # Can be username or email
    email: Optional[str] = None     # Backward compatibility
    password: str
    remember_me: bool = False       # Long-lived session on this device

    @field_validator("username", "email", mode="before")
    @classmethod
    def lowercase_identifier(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        return str(v).strip().lower() or None


class UserRegisterWithInvite(BaseModel):
    invite_code: str
    username: str
    password: str
    full_name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    country: Optional[str] = None
    city: Optional[str] = None
    monthly_amount: Optional[float] = 0.0
    # Required by the app; optional here so an older cached app can still sign up (asked after sign-in).
    date_of_birth: Optional[date] = None
    # Existing member joining: their full mobile, matching the one on record (or the email on record when
    # there is no mobile), instead of re-typing their contacts.
    verify: Optional[str] = None

    @field_validator("country", mode="before")
    @classmethod
    def validate_country(cls, v):
        return normalize_country(v)

    @field_validator("city", mode="before")
    @classmethod
    def validate_city(cls, v):
        return normalize_city(v)

    @field_validator("email", mode="before")
    @classmethod
    def lowercase_email(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        return str(v).strip().lower() or None

    @field_validator("monthly_amount")
    @classmethod
    def validate_monthly_amount(cls, value: Optional[float]) -> float:
        if value is None:
            return 0.0
        if value and (value < 50 or value > 10000):
            raise ValueError("Monthly amount must be between ₹50 and ₹10,000")
        return value

    @field_validator("password")
    @classmethod
    def validate_password_strength(cls, value: str) -> str:
        if len(value or "") < 8:
            raise ValueError("Password must be at least 8 characters long")
        if not re.search(r"[A-Z]", value):
            raise ValueError("Password must include at least one uppercase letter")
        if not re.search(r"[a-z]", value):
            raise ValueError("Password must include at least one lowercase letter")
        if not re.search(r"\d", value):
            raise ValueError("Password must include at least one number")
        if not re.search(r"[^A-Za-z0-9]", value):
            raise ValueError("Password must include at least one special character")
        return value


class UserResponse(BaseModel):
    id: int
    username: str
    full_name: Optional[str] = None
    email: Optional[str]
    phone: Optional[str]
    role: UserRole
    is_active: bool
    avatar_url: Optional[str] = None
    created_at: datetime
    member_code: Optional[str] = None
    last_seen_at: Optional[datetime] = None
    notification_permission: Optional[str] = None
    notification_permission_updated_at: Optional[datetime] = None
    device_display_mode: Optional[str] = None
    whatsapp_phone: Optional[str] = None
    welcome_pending: bool = False
    # From GET /auth/me: true = this person changes their own photo straight away (Settings),
    # false = a new photo is sent to an admin for approval.
    can_change_photo: Optional[bool] = None
    payment_reminder_enabled: Optional[bool] = None
    payment_reminder_day: Optional[int] = None
    onboarding_completed_at: Optional[datetime] = None
    preferred_language: Optional[str] = None  # en | ml | kn

    class Config:
        from_attributes = True


class UserUpdate(BaseModel):
    username: Optional[str] = None
    full_name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    role: Optional[UserRole] = None
    is_active: Optional[bool] = None

    @field_validator("email", mode="before")
    @classmethod
    def lowercase_email(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        return str(v).strip().lower() or None


class DeviceStatusUpdate(BaseModel):
    notification_permission: str = Field(pattern="^(default|granted|denied|unsupported)$")
    device_display_mode: Optional[str] = Field(default=None, max_length=30)
    app_version: Optional[str] = Field(default=None, max_length=40, pattern=r"^[0-9A-Za-z._-]+$")


class TokenResponse(BaseModel):
    access_token: str
    token_type: str
    user: UserResponse
    expires_in: Optional[int] = None  # seconds until the access token expires
    remember_me: bool = False


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def validate_new_password_strength(cls, value: str) -> str:
        if len(value or "") < 8:
            raise ValueError("Password must be at least 8 characters long")
        if not re.search(r"[A-Z]", value):
            raise ValueError("Password must include at least one uppercase letter")
        if not re.search(r"[a-z]", value):
            raise ValueError("Password must include at least one lowercase letter")
        if not re.search(r"\d", value):
            raise ValueError("Password must include at least one number")
        if not re.search(r"[^A-Za-z0-9]", value):
            raise ValueError("Password must include at least one special character")
        return value


# Member Schemas
class MemberCreate(BaseModel):
    # Legacy path: create member for an existing user.
    user_id: Optional[int] = None
    member_code: Optional[str] = None

    # Admin onboarding path (offline member creation from admin UI/import).
    member_id: Optional[str] = None
    full_name: Optional[str] = None
    username: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None

    monthly_amount: float = 0.0
    address: Optional[str] = None
    join_date: Optional[datetime] = None
    status: Optional[str] = "active"
    country: Optional[str] = None
    city: Optional[str] = None
    notes: Optional[str] = None

    @field_validator("country", mode="before")
    @classmethod
    def validate_country(cls, v):
        return normalize_country(v)

    @field_validator("city", mode="before")
    @classmethod
    def validate_city(cls, v):
        return normalize_city(v)


class MemberUpdate(BaseModel):
    member_id: Optional[str] = None
    member_code: Optional[str] = None
    full_name: Optional[str] = None
    username: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    monthly_amount: Optional[float] = None
    address: Optional[str] = None
    status: Optional[str] = None
    join_date: Optional[datetime] = None
    country: Optional[str] = None
    city: Optional[str] = None
    notes: Optional[str] = None

    @field_validator("country", mode="before")
    @classmethod
    def validate_country(cls, v):
        return normalize_country(v)

    @field_validator("city", mode="before")
    @classmethod
    def validate_city(cls, v):
        return normalize_city(v)

    @field_validator("monthly_amount")
    @classmethod
    def validate_monthly_amount(cls, value: Optional[float]) -> Optional[float]:
        if value is not None and (value < 50 or value > 10000):
            raise ValueError("Monthly amount must be between ₹50 and ₹10,000")
        return value


class MemberLocationUpdate(BaseModel):
    """A member's own country and city (both required; checked in the route for a clear message)."""
    country: Optional[str] = None
    city: Optional[str] = None

    @field_validator("country", mode="before")
    @classmethod
    def validate_country(cls, v):
        return normalize_country(v)

    @field_validator("city", mode="before")
    @classmethod
    def validate_city(cls, v):
        return normalize_city(v)


class MemberResponse(BaseModel):
    id: int
    user_id: int
    member_id: Optional[str] = None
    full_name: Optional[str] = None
    member_code: str
    username: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    monthly_amount: float
    monthly_member: bool = True
    fee_confirmed: bool = True  # False: the fee chosen when joining waits for an admin
    address: Optional[str]
    country: Optional[str] = None
    city: Optional[str] = None
    date_of_birth: Optional[date] = None
    join_date: datetime
    status: str
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class MemberImportSummary(BaseModel):
    total_rows: int
    members_created: int
    members_linked_existing: int
    challans_created: int
    rows_skipped: int
    errors: list[str]


class MemberSummaryResponse(BaseModel):
    total_members: int
    active_members: int
    registered_members: int = 0


class MemberCommunityView(BaseModel):
    """Limited member view for the community directory. Members get names (and join date) only;
    member IDs and active/inactive status are sent to staff only."""
    id: int
    full_name: Optional[str] = None
    member_code: Optional[str] = None
    status: Optional[str] = None
    join_date: Optional[datetime] = None

    class Config:
        from_attributes = True


class ChallanHistoryImportSummary(BaseModel):
    total_rows: int
    challans_created: int
    members_linked_existing: int
    rows_skipped: int
    errors: list[str]


class CampaignPaymentImportSummary(BaseModel):
    total_rows: int
    campaigns_created: int
    challans_created: int
    members_linked_existing: int
    rows_skipped: int
    errors: list[str]


class ImportJobCreateResponse(BaseModel):
    job_id: str
    status: str
    message: str


class ImportJobStatusResponse(BaseModel):
    job_id: str
    job_type: str
    filename: str
    status: str
    progress: int
    message: str
    created_at: str
    updated_at: str
    result: Optional[Any] = None
    error: Optional[str] = None


class SystemWipeRequest(BaseModel):
    confirm_text: str
    purpose: str
    password_attempts: List[str] = Field(default_factory=list)
    keep_admins: bool = True
    wipe_files: bool = True
    # The request another superadmin approved (POST /admin/system/wipe/requests, then .../approve).
    wipe_request_id: Optional[int] = None


class WipeAskIn(BaseModel):
    purpose: str
    password: str


class WipeApproveIn(BaseModel):
    password: str


class SystemWipeResponse(BaseModel):
    users_deleted: int
    members_deleted: int
    challans_deleted: int
    campaigns_deleted: int
    invites_deleted: int
    notifications_deleted: int
    requests_deleted: int
    audit_logs_deleted: int
    bulk_groups_deleted: int
    files_deleted: int
    kept_superadmins: int
    kept_admins: int


# Invite Schemas
class InviteCreate(BaseModel):
    email: Optional[str] = None
    phone: Optional[str] = None
    expiry_date: Optional[datetime] = None
    expires_at: Optional[datetime] = None

    class Config:
        extra = "ignore"


class InviteResponse(BaseModel):
    id: int
    invite_code: str
    email: Optional[str]
    phone: Optional[str]
    is_used: bool
    expiry_date: datetime
    created_at: datetime
    invited_by: Optional[str] = None
    status: str = "pending"
    registration_url: Optional[str] = None
    expiry_label: Optional[str] = None
    share_message: Optional[str] = None
    whatsapp_share_url: Optional[str] = None

    class Config:
        from_attributes = True


class InviteValidate(BaseModel):
    invite_code: str
    email_or_phone: str


class InviteUpdate(BaseModel):
    email: Optional[str] = None
    phone: Optional[str] = None
    expiry_date: Optional[datetime] = None
    expires_at: Optional[datetime] = None


# Campaign Schemas
class CampaignCreate(BaseModel):
    title: str
    description: Optional[str] = None
    image_url: Optional[str] = None
    target_mode: CampaignTargetMode = CampaignTargetMode.TARGETED
    target_amount: Optional[float] = None
    min_amount: Optional[float] = None  # None → platform setting default_campaign_min_amount
    start_date: datetime
    end_date_mode: CampaignEndDateMode = CampaignEndDateMode.FIXED
    end_date: Optional[datetime] = None

    @model_validator(mode="after")
    def validate_campaign_rules(self):
        if self.min_amount is not None and self.min_amount <= 0:
            raise ValueError("Minimum amount must be greater than 0")

        if self.target_mode == CampaignTargetMode.TARGETED:
            if self.target_amount is None or self.target_amount <= 0:
                raise ValueError("Target amount must be greater than 0 for targeted campaigns")
        else:
            self.target_amount = None

        if self.end_date_mode == CampaignEndDateMode.FIXED:
            if self.end_date is None:
                raise ValueError("End date is required for fixed-duration campaigns")
            if self.end_date < self.start_date:
                raise ValueError("End date cannot be earlier than start date")
        else:
            self.end_date = None

        return self


class CampaignUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    image_url: Optional[str] = None
    target_mode: Optional[CampaignTargetMode] = None
    target_amount: Optional[float] = None
    min_amount: Optional[float] = None
    start_date: Optional[datetime] = None
    end_date_mode: Optional[CampaignEndDateMode] = None
    end_date: Optional[datetime] = None
    is_active: Optional[bool] = None
    status: Optional[str] = None  # ✅ ADD

    @model_validator(mode="after")
    def validate_partial_campaign_rules(self):
        if self.min_amount is not None and self.min_amount <= 0:
            raise ValueError("Minimum amount must be greater than 0")

        if self.target_mode == CampaignTargetMode.UNLIMITED:
            self.target_amount = None
        elif self.target_amount is not None and self.target_amount <= 0:
            raise ValueError("Target amount must be greater than 0")

        if self.end_date_mode == CampaignEndDateMode.OPEN:
            self.end_date = None

        if self.start_date and self.end_date and self.end_date < self.start_date:
            raise ValueError("End date cannot be earlier than start date")

        return self


class CampaignResponse(BaseModel):
    id: int
    title: str
    description: Optional[str]
    image_url: Optional[str] = None
    target_mode: CampaignTargetMode = CampaignTargetMode.TARGETED
    target_amount: Optional[float]
    min_amount: float = 100.0
    collected_amount: float = 0.0
    participants_count: int = 0
    start_date: datetime
    end_date_mode: CampaignEndDateMode = CampaignEndDateMode.FIXED
    end_date: Optional[datetime]
    is_active: bool
    status: str = "active"  # ✅ ADD
    created_at: datetime
    updated_at: datetime
    created_by_name: Optional[str] = None  # "admin (A12)"

    class Config:
        from_attributes = True

# Challan Schemas
class ChallanCreate(BaseModel):
    member_id: Optional[int] = None
    type: ChallanType
    month: Optional[str] = None  # YYYY-MM format
    campaign_id: Optional[int] = None
    amount: float
    payment_method: Optional[str] = None
    notes: Optional[str] = Field(default=None, max_length=500)  # shown on the challan in the list

    @field_validator("month")
    @classmethod
    def validate_month_floor(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        return _validate_platform_start_month(value)


class MultiChallanCreate(BaseModel):
    """Create multiple challans for one or more months with optional bulk proof.
    
    proof_type options:
    - 'individual': Each challan gets its own proof file
    - 'bulk': All selected months share a single proof (routes to bulk challan flow)
    """
    months: list[str]  # List of YYYY-MM format months
    amount: float  # Amount per month
    type: ChallanType = ChallanType.MONTHLY
    campaign_id: Optional[int] = None
    payment_method: Optional[str] = None
    proof_type: str = "individual"  # 'individual' or 'bulk'
    same_number: bool = False  # one payment, proof uploaded later for all months together
    member_id: Optional[int] = None  # Optional for members (uses current user), required for admins
    notes: Optional[str] = Field(default=None, max_length=500)  # saved on every challan created

    @field_validator("months")
    @classmethod
    def validate_months_floor(cls, values: list[str]) -> list[str]:
        return [_validate_platform_start_month(month) for month in values]


class ChallanUpdate(BaseModel):
    month: Optional[str] = None
    campaign_id: Optional[int] = None
    amount: Optional[float] = None
    payment_method: Optional[str] = None

    @field_validator("month")
    @classmethod
    def validate_month_floor(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return value
        return _validate_platform_start_month(value)


class ChallanProofUpload(BaseModel):
    pass  # File upload handled separately


from app.services.verification_service import Verification  # noqa: E402


class ChallanApprove(Verification):
    """Approve, with what the admin checked against the bank (all optional)."""
    approved_by_admin_id: Optional[int] = None


class ChallanReject(BaseModel):
    rejection_reason: str

    @field_validator("rejection_reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if len(cleaned) < 10:
            raise ValueError("Rejection reason must be at least 10 characters")
        return cleaned


class ChallanRevert(BaseModel):
    reason: str

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if len(cleaned) < 10:
            raise ValueError("Reason must be at least 10 characters")
        return cleaned


class ChallanResponse(BaseModel):
    id: int
    member_id: int
    member_code: Optional[str] = None
    member_name: Optional[str] = None
    type: ChallanType
    month: Optional[str]
    campaign_id: Optional[int]
    amount: float
    payment_method: Optional[str]
    proof_path: Optional[str]
    status: ChallanStatus
    rejection_reason: Optional[str] = None
    bulk_group_id: Optional[str] = None
    created_at: datetime
    proof_uploaded_at: Optional[datetime]
    approved_at: Optional[datetime]
    approved_by_admin_id: Optional[int] = None
    approved_by_name: Optional[str] = None
    member_user_id: Optional[int] = None
    reversed_at: Optional[datetime] = None
    reversed_by_admin_id: Optional[int] = None
    reversed_by_name: Optional[str] = None
    reversal_reason: Optional[str] = None
    rejected_at: Optional[datetime] = None
    rejected_by_name: Optional[str] = None
    created_by_user_id: Optional[int] = None
    created_by_name: Optional[str] = None
    proof_uploaded_by_name: Optional[str] = None  # who handed in the proof (None on older rows)
    submitted: bool = True  # False = not paid yet (nothing handed in)
    entry_source: Optional[str] = None
    challan_no: Optional[str] = None  # real payment number, e.g. PG-2526-0042 (None on older rows)
    proof_duplicate_of: Optional[str] = None  # "Same proof file as ..." when the file was used before
    proof_utr: Optional[str] = None  # UTR read from the proof screenshot (a hint; admins check it)
    proof_paid_on: Optional[date] = None  # date and amount read from it (hints too)
    proof_amount: Optional[float] = None

    @field_validator("proof_path", "bank_record_path", mode="after")
    @classmethod
    def _short_lived_proof_link(cls, value):
        """Privately stored proofs are sent as a link that works for 30 minutes."""
        if value and "/private/" in value:
            from app.utils.file_handler import signed_url

            return signed_url(value)
        return value
    transaction_ref: Optional[str] = None
    received_on: Optional[date] = None
    received_amount: Optional[float] = None
    verification_note: Optional[str] = None
    bank_record_path: Optional[str] = None
    collected_by_user_id: Optional[int] = None
    collected_by_name: Optional[str] = None
    entry_notes: Optional[str] = None
    updated_at: datetime
    is_inferred_due: bool = False

    class Config:
        from_attributes = True

class CampaignDonationCreate(BaseModel):
    amount: float
    payment_method: Optional[str] = None

    @field_validator("amount")
    @classmethod
    def validate_amount(cls, value: float) -> float:
        if value <= 0:
            raise ValueError("Donation amount must be greater than 0")
        return value


class ChallanSummaryResponse(BaseModel):
    total_challans: int
    approved_count: int
    pending_count: int
    total_collected: float
    monthly_collection: float


class CollectionStatsResponse(BaseModel):
    today: float
    this_week: float
    this_month: float
    this_year: float
    all_time: float


class AppSettingsResponse(BaseModel):
    member_stats_visible: bool = False
    can_edit: bool = False
    settings: List[Dict[str, Any]] = []


class AppSettingsUpdate(BaseModel):
    member_stats_visible: Optional[bool] = None


class ChallanListResponse(BaseModel):
    items: List[ChallanResponse]
    total: int
    skip: int
    limit: int


class OutstandingReceivablesResponse(BaseModel):
    items: List[ChallanResponse]
    total: int
    total_amount: float
    skip: int
    limit: int


class ChallanPayableMonthsResponse(BaseModel):
    member_id: int
    current_month: str
    business_timezone: str = "Asia/Kolkata"
    pending_months: List[str]
    current_month_payable: bool
    upcoming_months: List[str]
    all_months: List[str]
    month_fees: dict = Field(default_factory=dict)  # each listed month's fee (fee history)
    monthly_member: bool = True                    # False: no monthly fee is owed at all
    excused_months: List[str] = Field(default_factory=list)  # not owed, not offered
    pledge_years: List[int] = Field(default_factory=list)    # years (Jan-Dec) with a yearly pledge


# Notification Schemas
class NotificationCreate(BaseModel):
    user_id: Optional[int] = None
    title: str
    message: str
    target_role: Optional[UserRole] = None
    type: Optional[str] = "info"


class NotificationUpdate(BaseModel):
    is_read: bool


class NotificationAdminUpdate(BaseModel):
    title: Optional[str] = None
    message: Optional[str] = None
    is_read: Optional[bool] = None
    type: Optional[str] = None


class NotificationReadPatchRequest(BaseModel):
    notification_ids: Optional[List[int]] = None
    mark_all: bool = False


class NotificationResponse(BaseModel):
    id: int
    user_id: int
    title: str
    message: str
    type: Optional[str] = "info"
    is_read: bool
    created_at: datetime
    read_at: Optional[datetime]
    category: Optional[str] = None
    link_url: Optional[str] = None
    entity_type: Optional[str] = None
    entity_id: Optional[int] = None
    is_urgent: bool = False

    class Config:
        from_attributes = True


class NotificationSentBatchResponse(BaseModel):
    batch_created_at: datetime
    title: str
    message: str
    target_role: Optional[UserRole] = None
    audience_label: str
    total_recipients: int
    member_recipients: int
    admin_recipients: int
    superadmin_recipients: int
    unread_count: int


class NotificationSentDeleteRequest(BaseModel):
    batch_created_at: datetime
    title: str
    message: str
    recipient_scope: str = "all"  # all | members | admins | superadmins


class NotificationSentDeleteResponse(BaseModel):
    deleted_count: int
    message: str


class MemberRequestCreate(BaseModel):
    request_type: RequestType
    subject: Optional[str] = None
    message: str
    requested_amount: Optional[float] = None
    requested_changes: Optional[dict[str, Any]] = None

    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str) -> str:
        text = (value or "").strip()
        if not text:
            raise ValueError("message is required")
        if len(text) < 5:
            raise ValueError("message must be at least 5 characters")
        return text


class MemberRequestResponse(BaseModel):
    id: int
    member_id: int
    user_id: int
    request_type: str
    status: str
    subject: Optional[str]
    message: str
    requested_amount: Optional[float]
    current_amount: Optional[float]
    requested_changes: Optional[str]
    admin_notes: Optional[str]
    rejection_reason: Optional[str]
    admin_id: Optional[int]
    created_at: datetime
    updated_at: datetime
    resolved_at: Optional[datetime]
    member_name: Optional[str] = None
    member_code: Optional[str] = None
    # Admins may delete pending/rejected, non-critical requests 7 days after they were sent.
    admin_deletable_from: Optional[datetime] = None
    admin_can_delete: bool = False

    class Config:
        from_attributes = True


class MemberRequestAdminAction(BaseModel):
    action: str
    admin_notes: Optional[str] = None
    rejection_reason: Optional[str] = None

    @field_validator("action")
    @classmethod
    def validate_action(cls, value: str) -> str:
        action = (value or "").strip().lower()
        if action not in {"approve", "reject"}:
            raise ValueError("action must be 'approve' or 'reject'")
        return action


class MemberRequestListResponse(BaseModel):
    items: List[MemberRequestResponse]
    total: int
    skip: int
    limit: int


# Audit Log Schemas
class AuditLogResponse(BaseModel):
    id: int
    user_id: Optional[int]
    action: str
    entity_type: str
    entity_id: int
    performed_by: Optional[str] = None
    performed_by_name: Optional[str] = None
    performed_by_role: Optional[str] = None
    old_values: Optional[str]
    new_values: Optional[str]
    ip_address: Optional[str]
    created_at: datetime

    class Config:
        from_attributes = True


class AuditLogCreate(BaseModel):
    user_id: Optional[int] = None
    action: str
    entity_type: str
    entity_id: int = 0
    old_values: Optional[str] = None
    new_values: Optional[str] = None
    ip_address: Optional[str] = None

# Bulk Challan Schemas (v1.1)
class BulkChallanCreate(BaseModel):
    months: list[str]  # List of YYYY-MM format months
    amount_per_month: float
    proof_file_id: Optional[str] = None
    member_id: Optional[int] = None  # Optional for members (uses current user), required for admins
    notes: Optional[str] = None

    @field_validator("months")
    @classmethod
    def validate_months_floor(cls, values: list[str]) -> list[str]:
        return [_validate_platform_start_month(month) for month in values]


class BulkChallanLinkedChallan(BaseModel):
    challan_id: int
    month: str
    amount: float
    status: str
    created_at: datetime

    class Config:
        from_attributes = True


class BulkChallanResponse(BaseModel):
    bulk_group_id: str
    challan_no: Optional[str] = None
    member_id: int
    created_challans: int
    challan_ids: list[int]
    months: list[str]
    total_amount: float
    proof_file_id: str
    status: str
    created_at: datetime
    notes: Optional[str] = None

    class Config:
        from_attributes = True


class BulkChallanListItem(BaseModel):
    bulk_group_id: str
    challan_no: Optional[str] = None
    proof_duplicate_of: Optional[str] = None
    proof_utr: Optional[str] = None
    proof_paid_on: Optional[date] = None
    proof_amount: Optional[float] = None
    member_id: int
    member_name: Optional[str] = None
    member_email: Optional[str] = None
    member_user_id: Optional[int] = None
    approved_by_admin_id: Optional[int] = None
    months: list[str]
    months_count: int
    total_amount: float
    amount_per_month: float
    proof_file_id: str
    proof_url: Optional[str] = None
    status: str
    created_at: datetime
    created_by_email: Optional[str] = None
    notes: Optional[str] = None
    member_code: Optional[str] = None
    created_by_user_id: Optional[int] = None
    created_by_name: Optional[str] = None
    entered_by_admin: bool = False
    has_proof: bool = True
    rejected_at: Optional[datetime] = None
    rejected_by_name: Optional[str] = None
    rejection_reason: Optional[str] = None
    reversal_reason: Optional[str] = None
    approved_at: Optional[datetime] = None
    approved_by_name: Optional[str] = None
    challans_missing: bool = False

    class Config:
        from_attributes = True


class BulkChallanListResponse(BaseModel):
    pending: int  # always the number waiting for review
    total: Optional[int] = None  # number matching the requested status
    bulk_operations: list[BulkChallanListItem]

    class Config:
        from_attributes = True


class BulkChallanApprove(Verification):
    approved: bool
    admin_notes: Optional[str] = None


class BulkChallanApproveResponse(BaseModel):
    bulk_group_id: str
    status: str
    approved_challans: int
    challan_ids: list[int]
    months_approved: list[str]
    total_amount_approved: float
    approved_by: Optional[str] = None
    approved_at: datetime
    admin_notes: Optional[str] = None

    class Config:
        from_attributes = True


class BulkChallanReject(BaseModel):
    reason: str
    action: str = "reject"  # "reject" keeps the records; "delete" (older apps) is treated the same


class BulkChallanRejectResponse(BaseModel):
    bulk_group_id: str
    status: str
    rejected_challans: int
    challan_ids: list[int]
    rejected_at: datetime
    reason: str
    rejected_by: Optional[str] = None

    class Config:
        from_attributes = True


class BulkChallanDetails(BaseModel):
    bulk_group_id: str
    challan_no: Optional[str] = None
    proof_duplicate_of: Optional[str] = None
    proof_utr: Optional[str] = None
    proof_paid_on: Optional[date] = None
    proof_amount: Optional[float] = None
    member_id: int
    member_name: Optional[str] = None
    member_code: Optional[str] = None
    member_user_id: Optional[int] = None
    member_email: Optional[str] = None
    created_by_user_id: Optional[int] = None
    created_by_name: Optional[str] = None
    entered_by_admin: bool = False
    has_proof: bool = True
    rejected_at: Optional[datetime] = None
    rejection_reason: Optional[str] = None
    reversal_reason: Optional[str] = None
    months: list[str]
    total_amount: float
    amount_per_month: float
    proof_file_id: str
    proof_url: Optional[str] = None
    status: str
    created_at: datetime
    created_by_email: Optional[str] = None
    approved_at: Optional[datetime] = None
    approved_by: Optional[str] = None
    approved_by_name: Optional[str] = None
    rejected_by_name: Optional[str] = None
    admin_notes: Optional[str] = None
    notes: Optional[str] = None
    linked_challans: list[BulkChallanLinkedChallan]

    class Config:
        from_attributes = True


# ── Fund Utilization Schemas ──────────────────────────────────────────────────

class FundUtilizationCreate(BaseModel):
    title: str
    description: Optional[str] = None
    amount: float
    category: Optional[str] = None
    recipient: Optional[str] = None
    date: Optional[datetime] = None


class FundUtilizationUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    amount: Optional[float] = None
    category: Optional[str] = None
    recipient: Optional[str] = None
    date: Optional[datetime] = None


class FundUtilizationResponse(BaseModel):
    id: int
    title: str
    description: Optional[str] = None
    amount: float
    category: Optional[str] = None
    recipient: Optional[str] = None
    date: datetime
    registered_by_admin_id: int
    registered_by_name: Optional[str] = None
    rejected_by_name: Optional[str] = None
    rejected_at: Optional[datetime] = None
    status: str = "pending"
    approved_by_admin_id: Optional[int] = None
    approved_by_name: Optional[str] = None
    approved_at: Optional[datetime] = None
    rejection_reason: Optional[str] = None
    reversed_at: Optional[datetime] = None
    reversed_by_admin_id: Optional[int] = None
    reversed_by_name: Optional[str] = None
    reversal_reason: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class FundUtilizationReasonAction(BaseModel):
    reason: str

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if len(cleaned) < 10:
            raise ValueError("Reason must be at least 10 characters")
        return cleaned


class FundUtilizationSummary(BaseModel):
    total_collected: float
    total_utilized: float
    available_balance: float
    utilization_count: int
    pending_utilized_total: float = 0.0
    pending_count: int = 0


# ── Password Reset Schemas ────────────────────────────────────────────────────

class ForgotPasswordRequest(BaseModel):
    identifier: str  # email, username, or phone number


class PasswordResetApprove(BaseModel):
    admin_notes: Optional[str] = None


class PasswordResetReject(BaseModel):
    rejection_reason: str
    admin_notes: Optional[str] = None


class PasswordResetComplete(BaseModel):
    token: str
    new_password: str


class PasswordResetRequestResponse(BaseModel):
    id: int
    identifier: str
    user_id: Optional[int] = None
    status: str
    admin_id: Optional[int] = None
    admin_notes: Optional[str] = None
    rejection_reason: Optional[str] = None
    created_at: datetime
    resolved_at: Optional[datetime] = None
    # Enriched from related user
    user_full_name: Optional[str] = None
    user_username: Optional[str] = None
    user_phone: Optional[str] = None
    user_email: Optional[str] = None
    # WhatsApp direct chat link for admin to manually message the user
    whatsapp_chat_url: Optional[str] = None
    # Pending or rejected requests can be deleted 7 days after they were sent
    can_delete: bool = False
    deletable_from: Optional[datetime] = None

    class Config:
        from_attributes = True


class PasswordResetTokenVerifyResponse(BaseModel):
    valid: bool
    user_username: Optional[str] = None
    message: str