# API Changelog

## 2026-12-26

### Membership applications (new people) and "referred by"
- New public `GET /membership-applications/availability?ref=<card token>` → `{enabled, referrer_first_name}`.
- New public `POST /membership-applications/photo` (multipart `file`, JPEG/PNG ≤ 3 MB) → `{file_url}` (kept as a
  waiting photo in `members/applications/`). Rate limit 5 per hour per IP (shared with submit).
- New public `POST /membership-applications` `{full_name, phone, whatsapp_phone?, email?, country, city, date_of_birth,
  username, password, note?, photo_url?, ref?}` → 201 `{id, status, updated, message}`. One waiting application per
  mobile (sending again updates it). 409 when the mobile/username/email has an account or the username waits in an
  activation or application. 403 when setting `membership_applications_enabled` is off. Admins and superadmins
  get "New membership application" (`/admin/requests?tab=applications&request=<id>`).
- Admins/superadmins: `GET /membership-applications?status=`, `GET /membership-applications/{id}` (with `checks:
  {conflicts, possible_members}` and `referred_by`), `POST /{id}/approve {monthly_member, monthly_amount,
  start_month, admin_notes?}` (creates user + member with the next Member ID, `join_date` = start month; audit
  `membership_application_approved`; welcome notification), `POST /{id}/reject {rejection_reason, admin_notes?}`
  (audit `membership_application_rejected`, photo deleted).
- `POST /auth/login` with an applicant's username/password: 403 `detail.type` `application_pending` /
  `application_rejected` (with `reason`), like activations.
- `POST /member-activations` accepts `ref` (card token); `referred_by {member_code, full_name}` in admin views.
- `GET /auth/check-username` also counts usernames waiting in applications.

### App versions list for admins
- New `GET /admin/app-versions` (admins and superadmins; executives 403): every active user with `app_version`,
  `app_version_seen_at`, `device_type` (ios / android / desktop, from the last device-status call), `device_label`,
  `installed`, `member_code`, `role`; plus `newest_seen`. The app compares with its `/version.json`.

## 2026-12-25

### Unfinished payments: cancel many at once, Sunday clean-up summary
- New `POST /challans/unfinished/cancel` `{challan_ids: [...], reason?}` (admins and superadmins, up to 500, any
  members). Only payments still unfinished are cancelled; others come back in `skipped` with why (proof handed in,
  approved before, your own). Each cancel is logged like a single one (`challan_delete`, `bulk: true`); each member
  gets ONE notification listing theirs. Returns `{cancelled, challan_ids, members, skipped}`.
- Sundays from 09:00 IST admins and superadmins get "Weekly clean-up: unfinished payments" (total, open 30+ days,
  already-paid leftovers, members with 3 or more), link `/Unfinished?min=720`. Once per Sunday.
- Cancel messages to members now end the reason with a full stop.

## 2026-12-24

### Sign-in locations (admins and superadmins)
- The approximate place (city, region, country) each login connects from is noted at sign-in (password and
  fingerprint) and when the app opens (`POST /users/me/device-status`): table `sign_in_places`, one row per place
  with first/last seen and a count. The internet address itself is not stored; places not seen for a year are removed.
- Looked up on our own server in the free DB-IP City Lite file (`GEOIP_DB_PATH`, default
  `/root/geoip/dbip-city-lite.mmdb`, installed and refreshed monthly by `vps-tools/Setup-Sign-In-Locations.cmd`).
  No file: nothing is recorded. Behind the proxy the address comes from X-Real-IP / the last public X-Forwarded-For.
- New `GET /admin/sign-in-locations?search=&country=&only_different=&skip=&limit=`: every member, lives in vs last
  place, `different_country`, counts, countries, `database: {ready, updated}`. Another country first.
- New `GET /members/{id}/sign-in-locations`: the member's last 10 places. Each look is logged
  (`sign_in_locations_viewed`). Both admins and superadmins only (executives 403).
- New requirement: `maxminddb`.

### Fee changes are also told to all admins
- When a member's monthly fee changes, every active admin and superadmin gets a "Member fee changed" notification
  (category `admin_requests`, link `/Members`): member code and name, new fee and the month it starts, the old fee,
  who changed it and why. Covers `POST /members/{id}/fee-change` (not previews), approving a monthly amount change
  request, and changing the fee in Edit member. The member still gets their own "Monthly fee changed" /
  request notification; an admin whose own fee changed is not told twice.

## 2026-12-23

### Date of birth, and the card number (country code - birth year - member number)
- Members have `date_of_birth` (DATE, added on startup); also on `member_activations`. `MemberResponse` includes it.
  Checked everywhere: a real date, year 1920 or later, at least 10 years ago (400 otherwise).
- Sign-up: `POST /auth/register` and `POST /member-activations` accept `date_of_birth` ("YYYY-MM-DD"). The app
  requires it; the server still accepts it missing so an older cached app can sign up (asked after sign-in).
  Existing members joining keep a date already on record; activation copies it to the member on approval.
- New `PUT /members/me/date-of-birth` `{date_of_birth}`: the member's own, once (409 when already saved). Logged
  `member_dob_set`.
- New `PUT /members/{id}/date-of-birth` `{date_of_birth, reason}` (admins): enter, or correct one already saved
  (reason needed; not your own once saved → 403). Old and new logged (`member_dob_set` / `member_dob_change`).
- Card: `GET /members/{id}/card` and the public check add `card_id`, e.g. `974-1987-0010` (calling code of the
  country the member lives in - birth year - member number), `null` until both are known; the card also returns
  `missing: ["date_of_birth", "country"]`. Only the year ever leaves the member's profile and staff screens.
- Members change a saved date through a request: `POST /requests/` with `request_type: "profile_update"` and
  `requested_changes: {"date_of_birth": "YYYY-MM-DD"}` (on its own). One waiting at a time (409); after a rejection
  the member gets 403 "Need to update this? Please contact the committee." (admins still correct it in Edit member).
  Approval saves it and logs `member_dob_change` with the old and new date, the reason and the request number.

## 2026-12-22

### Member ID card
- New `GET /members/{id}/card` (a member for their own card, admins and executives for any member; else 403):
  `{organisation, logo_url, member_id, member_code, full_name, avatar_url, member_since: "YYYY-MM" (real join month),
  city, country, country_name, active, valid_on, token, check_url}`. The picture is made in the app; nothing is stored.
- New public `GET /members/card-check/{token}` (behind the card's QR code, `/c/<token>` in the app):
  `{organisation, logo_url, member_code, full_name, avatar_url, member_since, active}`; made-up or changed tokens → 404.
  The token is signed with the server's secret (like receipt links), so it cannot be guessed. `active` is checked
  today, so an old shared card of a member who left shows as no longer valid.
- Never on the card or the check page: phone, email, address, fee, payments.

## 2026-12-21

### Admins set a member's fee from a chosen month
- New `POST /members/{id}/fee-change` (admins and superadmins; not for your own fee → 403), body
  `{amount, effective_from: "YYYY-MM", reason, dry_run?}`.
  - `effective_from`: the member's first month up to 12 months ahead (past months allowed).
  - `reason` needed (min 3 characters); the member sees it.
  - **Floor:** if the fee just before that month was ₹500 or more, `amount` may not be below ₹500 (400).
  - Months not paid yet from that month on take the new fee; paid or sent months keep what was paid.
    Later fee entries are overridden: kept, marked `replaced_at` / `replaced_by_fee_id` (never deleted).
  - `dry_run: true` returns the same answer without saving: `old_fee_at_month`, `fee_before`, `current_fee`,
    `unpaid_repriced` [{number, month, from, to}], `paid_months_kept`, `replaced` [{effective_from, amount}].
  - Saved: audit `member_fee_change_from_month`; the member gets a "Monthly fee changed" notification.
- The existing fee change (member form, member's request) is unchanged: still from next month.
- `GET /members/{id}/fees`: **members can now read their own** (others → 403); for them `changed_by` is
  "the committee". Each entry also has `old_amount`, `replaced`, `replaced_at`; replaced entries are
  listed but not used for any fee.
- New columns `member_fees.old_amount`, `replaced_at`, `replaced_by_fee_id` (added on startup).

## 2026-12-19

### Member says a UPI payment did not go through (or is pending)
- New `POST /challans/pay-attempt` (members, own payments only), body
  `{challan_ids: [..], outcome: "not_paid"|"pending", reason?, note?, app?}`.
  - `reason` (needed for `not_paid`): `cancelled`, `failed`, `balance`, `declined`, `limit`, `no_app`, `other`
    (`other` needs a `note`, max 200 characters).
  - Only payments with nothing handed in (no proof, not checked) → else 409; someone else's → 404;
    at most 20 a day per payment → 429.
  - Writes one `challan_pay_attempt` audit row per month. **Nothing else changes**: the payment stays unpaid.
    It is the member's word, not a bank result (UPI apps tell a web app nothing).
- Payment history shows it to the member and admins: "Tried to pay: not paid" (reason) or
  "Tried to pay: still pending in the UPI app", plus `app` (UPI / GPay / PhonePe / Paytm).

## 2026-12-18

### Date paid and amount are read from payment screenshots too
- Besides the UTR, the date paid (`15 Nov 2026`, `15/11/2026`, `Nov 15, 2026`, `15 Nov` without a year) and the
  amount (`Rs 500`, `INR 2,000.00`, the big amount line) are read and stored on `proof_files.paid_on` /
  `proof_files.paid_amount`, and copied to the payment.
- New fields on challan responses, bulk payment list/details and the review list items:
  `proof_paid_on` (date `YYYY-MM-DD` or null) and `proof_amount` (number or null). Hints for the approve window;
  nothing is checked or blocked with them.
- Bank transfer references (NEFT/RTGS such as `HDFCH01422878140`, `FDRLM8328894467`) are now also read after
  `Reference ID`, `Ref No` and `RRN`, not only after `UTR`.
- **Proof warning must be shown to the approver.** `PATCH /challans/{id}/approve` and `PATCH /admin/bulk/{id}/approve`
  take `seen_proof_warning` (bool). When the payment has a `proof_duplicate_of` warning and this is not true, the answer
  is 409 with `detail = {"message": ..., "proof_warning": "<the warning>"}` and nothing is approved. The decision stays
  with the approver: with `seen_proof_warning: true` it is approved as usual.
- New `GET /challans/reference-check?ref=…&challan_id=…|bulk_group_id=…` (admins): `{"duplicate_of": "PG-2026-0003 (MEM-0001)" | null}`, so the approve screen can show "approve anyway" before approving (the approval runs after the Undo time, when the screen is closed).
- `GET /files/proof-link` also returns `proof_warning` (string or null; staff only), so the approve screen can show the
  warning whichever list it was opened from.
- The approve audit entries (`challan_approve`, `bulk_approve`) also store `proof_warning`, `proof_warning_seen`,
  `duplicate_ref_confirmed`, `read_from_screenshot` (`transaction_ref`, `received_on`, `received_amount` as read) and
  `changed_from_screenshot` (the fields the approver entered differently). The payment history (staff only) shows them
  on the approve step as `warning`, `warning_seen`, `duplicate_ref_confirmed` and `changed_from_screenshot`
  (`[{field, from, to}]`).
- New columns are added on start: `proof_files.paid_on`, `proof_files.paid_amount`, `challans.proof_paid_on`,
  `challans.proof_amount`, `challan_bulk_groups.proof_paid_on`, `challan_bulk_groups.proof_amount`.

## 2026-12-17

### The UTR is read from payment screenshots
- Every proof image uploaded (`POST /files/upload`, proof uploads, admin-recorded payments) is read on the server with
  Tesseract (`apt install tesseract-ocr`; `TESSERACT_CMD` to point elsewhere). The UTR found (a 12-digit UPI/IMPS
  reference next to a label such as UTR / UPI Ref No / UPI transaction ID, the only 12-digit number on the receipt, or a
  NEFT reference after "UTR") is stored on `proof_files.utr` and copied to the payment as `proof_utr`.
- New field `proof_utr` (string or null) on challan responses, bulk payment list/details and the review list items.
- `proof_duplicate_of` can now also say `Same UTR 866683878153 as PG-2026-0003 (MEM-0001, Oct 2026)` when another
  payment that isn't rejected shows the same UTR on its proof, or an admin typed it as its reference (after the
  existing `Same proof file as ...` part, joined with `; `).
- Nothing changes for members. No Tesseract, a PDF or an unreadable picture: `proof_utr` stays null, as before.
- New columns are added on start: `proof_files.utr`, `challans.proof_utr`, `challan_bulk_groups.proof_utr`.

## 2026-12-16

### Uploaded files: a folder per task and names that say what they belong to
- No request or response shape changes; only the Cloudinary names inside the returned links change (`app/utils/storage_paths.py`):
  `members/MEM-0012/MEM-0012-photo-…` (and `…-photo-waiting-…` until approved), `payments/2026/PG-2026-0042-…`
  (older Aug–Jul numbers in `payments/2025-26/`), `payments/2026/PG-2026-0042-bank-record-…`,
  `relief/RC-0007/RC-0007-MEM-0012-<document kind>-…`, `campaigns/CMP-0003-<title>/…`, `banners/banner-<date>-…`,
  `app-branding/branding-<date>-…`.
- A file uploaded with `POST /files/upload` before its payment or relief claim exists is moved to that payment's or
  claim's folder when it is attached (bulk/multi-month payments, admin-recorded payments, bank records, relief documents
  and paid receipts). A file another payment or claim already uses is never moved.
- Photos waiting for approval from before this change (`avatars_pending/`) are still recognised.
- Files uploaded earlier are renamed on the server with `vps-tools/Rename-Cloudinary-Files.cmd` (links in the database
  updated in the same step, an audit-log entry `file_renamed` per file). Deploy this first.

## 2026-12-10

### Invite sign-up: full mobile number instead of the last 4 digits
- `GET` invite sign-up preview (existing member): `member.check` is now `"phone_full"` (was `"phone_last4"`) when there is a mobile on record; `"email"` is unchanged. `phone_hint` still shows the country code and last 4 digits.
- `POST` register with invite: `verify` must be the member's **whole mobile**, matching the one on record however it is written (`+971 50 123 4567`, `00971...`, `971-50-...`, local `050...`). The last 4 digits alone are now refused (**400** "That is not the mobile number the committee has for you (it ends in 4567). Type the whole number with the country code..."). No `verify`: "Please enter your full mobile number to confirm it is you." The full mobile in `phone` (older apps) still works.
- Deploy the app first (it asks for the full number for both `phone_last4` and `phone_full`), then this.

## 2026-12-01

### Maintenance mode
- While maintenance is on, every `POST/PUT/PATCH/DELETE` answers **503** `{"detail": [{"msg", "type": "maintenance"}], "maintenance": {on, source, message, until}}` with `Retry-After: 120`, except for active superadmins (checked against the account, not only the token). Still allowed for everyone: sign-in/out, passkey sign-in, language, welcome/onboarding, marking notifications read, notification preferences, push subscribe/unsubscribe, the WhatsApp webhook. GETs are never blocked.
- On when the `maintenance_enabled` setting is on (Platform settings → Maintenance, with `maintenance_message` and `maintenance_until`), or when the deploy's flag file `MAINTENANCE` (repo root, env `MAINTENANCE_FLAG_FILE`) is less than 30 minutes old.
- `GET /settings/maintenance` (no sign-in): `{on, source: "switch"|"deploy"|null, message, until}`.
- Automatic reminders and summaries wait while it is on. System health shows it, and a left-over deploy flag.
- Deploy (`deploy.yml`): flag on → 20 s for running saves → backup (`/root/backups/backup_daily.sh`) → pull, install, restart → health check → flag off. Failing before the restart turns it off again; a new version that does not start leaves it on (max 30 min).

## 2026-11-28

### Community page
- `GET /challans/community-passbook?year=` (any signed-in user): `{year, opening_balance, closing_balance, total_in, total_spent, months: [{month, opening, fees_in, donations_in, money_in, spent, closing}]}` up to the current month. Approved challans in (by `approved_at`, else `created_at`), approved fund use out (by `date`): the same rule as `/fund-utilizations/summary`, so this year's closing balance equals `available_balance`.
- `GET /challans/community-paid-this-month` (any signed-in user): `{month, members, paid, being_checked}`, counts only. Members = active monthly members with a fee; paid = approved monthly challan this month; being checked = handed in (shared `submitted_clause`) and not yet approved.
- `GET /fund-utilizations/` no longer sends `recipient` to members (staff still get it).

### Health, data quality, outreach, settings history (read-only)
- `GET /admin/health` (superadmins): checks `[{key, label, state: ok|warn|bad, detail, fix}]` for duplicates, members waiting for approval, nightly backup (`/root/backups/last_ok`, env `WIPE_BACKUP_MARKER` / `BACKUP_ROOT`) and Google Drive copy (latest `logs/daily_*.log`), web push, WhatsApp, the scheduler, superadmins without a passkey, staff without a member record; plus `server: {commit, date}` (git). `{checks, server, bad, warn}`.
- `GET /admin/backup-status` (superadmins): the backup part on its own.
- `GET /admin/data-health` (staff): active members with no phone, no monthly fee (monthly members), a phone shared with another member, or no name. `{groups: [{key, title, hint, items}], total, members_checked}`.
- `GET /admin/not-using-app` (staff): active members with no login (`/activate` message) or a login never used (`last_seen_at` empty), each with a free `wa.me` link; `activation_enabled`.
- `GET /admin/settings-history?key=` (admins): `{items: [{at, key, from, to, reset, by}]}` from the `app_settings_update` / `app_settings_reset` audit rows.

### Admin time savers (no new services)
- `GET /admin/review-queue` (staff): every payment waiting to be checked (single payments not in a bulk payment, and bulk payments), oldest first, with what the approve screen needs and `blocked_reason` when the viewer may not approve it (own member record, entered or collected it, created the bulk payment, moved it back or changed it since; executives). `{items, count, can_check}`.
- `GET /admin/search?q=` (staff, 2+ characters): members by name, member ID, username or phone (4+ digits); payments by payment number, bank reference or `CH-<id>` (one row per bulk payment). `{members, payments, q}`.
- `GET /admin/remind-dues?min_months=2` (preview) and `POST /admin/remind-dues` `{min_months}` (staff): app notification "Payment reminder" (link `/Challans?pay=1`) to every active member owing that many months, at most once a day each (`nudge_logs` key `dues-remind:<member>:<date>`); each row has `has_app_notifications` and a free `wa.me` link with the message. Audit `dues_reminder_sent`.
- `GET /admin/monthly-summary?month=YYYY-MM` (admins; default last month): collected (approved, by date received) and paying members, waiting now, owed now, fund use. On the 1st from 09:00 IST admins get it once as a notification (scheduler; key `monthly-summary:<month>`).

### Fingerprint / face sign-in (passkeys)
- New table `passkey_credentials` (public key only). New dependency `webauthn==2.7.1`.
- `GET /auth/passkeys`, `POST /auth/passkeys/register/options`, `POST /auth/passkeys/register` `{credential, challenge_token, label?}`, `DELETE /auth/passkeys/{id}` (own only) - signed in.
- `POST /auth/passkeys/login/options` and `POST /auth/passkeys/login` `{credential, challenge_token}` (public) -> the same `TokenResponse` as a password sign-in, always "stay signed in" (remember-me token: stops working when the password changes or the account is deactivated). Same checks as a password sign-in (inactive 403, waiting for approval 403).
- Only the app's own web addresses (`ALLOWED_ORIGINS`) may ask (else 400); the passkey is bound to that host (optional `PASSKEY_RP_ID` env to share one across sub-domains). User verification (fingerprint / face / PIN) is required. Challenges are 5-minute tokens signed with a separate key, never usable as sign-in tokens. Audit `passkey_added`, `passkey_removed`.

### Several months: what was saved
- `POST /challans/multi` now also returns `items: [{id, month, amount, challan_no}]` (sorted by month): the member's pay screen shows these, not what the phone assumed.

### WhatsApp reminder (off until set up)
- New settings: `whatsapp_payment_reminders` (bool, off), `whatsapp_reminder_template` (approved Meta template name), `whatsapp_template_language` (default `en`). When on and a template is set, the monthly reminder is also sent as that template with 4 body values: member name, month, amount, Pay now link (`/Challans?pay=1`). The old plain-text WhatsApp reminder (which Meta does not deliver outside a 24-hour chat) is no longer sent. `Check-WhatsApp-Setup.cmd` shows what is set on the server (no secrets printed).

## 2026-11-24

### Who is who (staff)
- New `GET /admin/staff-directory` (admins, superadmins, executives; members 403): `{items: [{user_id, code, name, role, member_code, is_you}], count}` for every active superadmin, admin and executive, superadmins first. `code` is the one the app shows ("A12", "E7"; "AD<id>"/"EX<id>" without a member record).

### Screenshot always required; reference (UTR) optional
- `POST /challans/admin-record` with `upi`, `bank_transfer` or `cheque`: the screenshot (or cheque photo) is now **always required**, also when a `transaction_ref` is given (400 "Add the payment screenshot (or photo of the cheque) ..."); the `transaction_ref` is optional (it used to be required). A reference that is given is still checked for duplicates (409).
- Approval: unchanged on the server (the reference was already optional). The app now asks, when there is no reference, how the admin checked the money ("Seen in the bank statement", "Seen in the bank / UPI app", "Bank SMS or e-mail", or Other + note), saved in `verification_note` as "No reference · ...".

### Undo many "not paid yet" payments made one by one
- New `POST /challans/join` `{challan_ids}` (admins): 2-36 open monthly payments of one member (nothing handed in, never approved, not in a bulk payment) get one payment number (the earliest month's). The member then sees one payment and uploads one proof for all (pay together -> one bulk payment). Audit `challan_join` per payment (old number kept); history label "Joined into one payment".
- New `POST /challans/cancel-many` `{challan_ids, reason?}` (admins): cancels up to 60 such payments of one member at once; each is logged as `challan_delete` with the reason. Same rules as a single cancel (only the admin who made an admin entry; not for your own member record).
- An admin's "pay later" challan (`entry_source = admin`, status generated, no proof) now counts as **not paid yet**, not as money handed in: it can be joined, filled by "Money already received", and paid together by the member (it used to block all three).
- `GET /challans/payable-months` with `include_upcoming` and `include_unpaid_placeholders` (admins) also lists later months that already have an open "not paid yet" payment, however far ahead; `POST /challans/admin-record` accepts them and fills those payments (one bulk payment for several months) instead of 422.

### Moved back for checking, then approved again
- **Two people every time**: `PATCH /challans/{id}/approve` and `PATCH /admin/bulk/{id}/approve` -> 403 "You moved this payment back or changed it, so a different admin must check and approve it again." for whoever moved the payment back, or changed it (edit, new proof, reject) since it was last approved. Only for payments approved once and moved back; first approvals are unchanged.
- **Date received needed** when approving such a payment again (in the request or already on it), else 400, so it is counted in the right month.
- **Story of a payment**: new `GET /challans/{id}/history` and `GET /challans/bulk/{bulk_group_id}/history` (staff: any; members: their own) -> `{number, moved_back, steps: [{id, action, label, at, by, reason, changes: [{field, from, to}]}]}` built from the audit log. Members see "the committee" for staff and "You" for themselves.
- **Old values kept**: `challan_update` audit rows now have the old value of each changed field; `challan_proof_upload` has the old proof in `old_values`.
- **Moved back list**: new `GET /challans/moved-back` (staff) -> `{items: [{kind, id, bulk_group_id, number, member_code, member_name, what, amount, moved_back_at, days, reason, moved_back_by}], count, remind_after_days: 7}`. Admins get a notification "Payments waiting to be approved again" once a week per payment after 7 days (with the unfinished-payment run, from 09:00 IST; not tied to the unfinished reminders setting).
- **Corrected receipt**: receipts (`for_challan`, bulk, public view) have `corrected: true` when approved again after being moved back; the WhatsApp receipt says "Corrected receipt ... (replaces the earlier one)".

### Who changes their own profile photo (Settings)
- Two new settings (superadmin, "Members & invites", public): `members_can_change_photo` and `admins_can_change_photo` (admins and executives), both default `false` (as before: a new photo goes to an admin as a profile update request). On: `POST /auth/me/avatar` and `DELETE /auth/me/avatar` work directly for them instead of 403. An account with no member record (e.g. a superadmin who is not a member) always changes it directly.
- `GET /auth/me` has a new `can_change_photo` (true = change directly, false = send for approval).
- Direct changes are audited: `profile_photo_changed`, `profile_photo_removed`.

### Record rules (committee's rules for payments, members and data)
- **New members are approved before they can log in.** A member who joined by invite with their own fee (`fee_confirmed = false`) gets 403 on `POST /auth/login` ("Your account is waiting for the committee to approve it...") and 401 on any request from an open session. `POST /members/{id}/confirm-fee` now approves them (notification "Membership approved"). New `POST /members/{id}/decline-join` `{reason}` (admins): removes the waiting account and member while they have no payment records (else 400); audit `member_join_declined`. Admin task title: "Approve a new member".
- **One live monthly payment per member per month** in the database: unique index `uq_challans_member_month_live` on `challans (member_id, month)` where `type = 'MONTHLY' AND status <> 'REJECTED'`. Added at startup only when no duplicates exist (otherwise a warning is logged; `Check-Records-And-Backups.cmd` lists them). A second one at the same moment -> 409 `duplicate_month` "A payment for this month already exists". History import skips such rows with a note instead of failing.
- **Who uploaded the proof**: new `challans.proof_uploaded_by_user_id`; `proof_uploaded_by_name` in payment responses ("admin (A12)" / "executive (E7)" for staff, the member's name, "the committee" for members). `POST /challans/{id}/upload-proof` is now audited (`challan_proof_upload`).
- **Payment records are never deleted once approved**: `DELETE /challans/{id}` -> 400 for a payment that was approved and moved back (reject it with a reason instead). `DELETE /members/{id}` -> 400 when the member has any payment handed in, approved or rejected (make them inactive; `TEST-` members can still be deleted). `DELETE /campaigns/{id}` -> 400 when donations were given to it (they used to be unlinked).
- **Members' directory**: `GET /members/community` sends members `id`, `full_name`, `join_date` only (`member_code`, `status` are null) and searches by name only; staff get everything as before.
- **System wipe needs two superadmins and a fresh backup**: `POST /admin/system/wipe/requests` `{purpose, password}` (asker; other superadmins are notified), `GET /admin/system/wipe/requests`, `POST /admin/system/wipe/requests/{id}/approve` `{password}` (a different superadmin, within 24 h), then `POST /admin/system/wipe` with the new `wipe_request_id` (asker, within 24 h of approval, once) and only when `/root/backups/last_ok` (env `WIPE_BACKUP_MARKER`) is under an hour old. New table `system_wipe_approvals`.

### Joining by invite without re-typing
- `GET /invites/status/{code}` (public): for a usable code it now also returns what the sign-up form needs. New member: `invite_email`, `invite_phone` (the contacts the admin typed). Existing member: `has_account` and `member` = `{full_name, member_code, phone_hint ("+971 ••••• 4567"), email_hint ("l•••@gmail.com"), check: "phone_last4" | "email", needs_location}`. Unusable codes still return only `status`.
- `POST /auth/register` (invite): new optional `verify`. An existing member sends the last 4 digits of the mobile on record (or the email on record when there is no mobile) instead of their contacts; wrong or missing -> 400. Older apps that send the full mobile/email that matches the record still work. A blank `email`/`phone` means the invite's. The committee's contacts are kept (the form only fills ones the record lacks); country/city/address are saved when the record has none (they used to be dropped). An existing member who already has a login gets 409 "This member already has an account...".
- Mobiles written differently match: spaces, dashes, `+`/`00`, and a local number with a leading 0 (`0501234567` = `+971501234567`). Used by invite matching, sign-up and `/invites/validate`.
- New `GET /invites/match?email=&phone=` (admins): `{"member": {member_id, member_code, full_name, has_account}}` when the contact belongs to a member on record, else `{"member": null}`.

## 2026-11-23

### All payments report: method filter, payment number search
- `GET /reports/payments?method=cash`: now matches only payments someone made (paid, or proof handed in). "Not paid yet" rows carry a default method nobody chose, so they no longer match (they used to swamp the list).
- `search` also finds the payment number (`PG-2026-0042`; older rows as `CH-<id>`) and the bank/UPI reference.
- Each item has a new `payment_no` (the real number, or `CH-<id>`). Additive.

### Dashboard top donors carry the member's name
- `GET /admin/dashboard/charts`: each `top_donors` row has a new `full_name` (the member's name). `name` is still the login username. Additive.

### A month of a bulk payment can't be decided alone
- `PATCH /challans/{id}/approve`, `/reject` and `/revert` now return 400 for a month that belongs to a bulk payment (several months, one proof): "This month is part of payment PG-2627-0006 (bulk BCH-0009, ...). Please approve the whole payment from its bulk payment details." Approving months one by one had left the bulk payment `pending_approval` (no receipt, "Approve all" offered again). Use `PATCH /admin/bulk/{id}/approve | reject | revert`.

### Password reset requests: tidier list, delete after 7 days
- `POST /auth/forgot-password` (reply unchanged): asking again while a request for the same account is still pending updates that request (what was typed) instead of adding a new one, and admins are not notified again. A name or number that matches no account is still saved (so the reply never shows whether an account exists) but admins are not notified.
- `GET /admin/password-reset-requests` lists only requests that match an account (older unmatched pending ones are linked first when they now match). New fields `can_delete`, `deletable_from`.
- `DELETE /admin/password-reset-requests/{id}` (admins) -> 204: pending or rejected requests, 7 days after they were sent; approved and used ones are kept (400). A request for an admin or executive account can only be deleted by the superadmin (403). Audit action `password_reset_request_deleted`.

### The year is January to December (was August to July)
- Every "year" is now the calendar year: `GET /reports/paid-list?year=2026` (Jan-Dec 2026, `label` "2026", `months` 2026-01..2026-12), `GET /reports/my-statement?year=2026` (`label` "2026", `years` from the member's first year), yearly pledges (`year` 2026 = Jan-Dec 2026, `label` "2026"), the excused-months-per-year limit, and the seasonal overview (`current_year`, `current_year_label`). The year chart was already Jan-Dec.
- New payment numbers: `<prefix>-<year>-<running number>`, e.g. **PG-2026-0001** (restarts at 0001 each January). Numbers already given (PG-2526-..., PG-2627-...) stay as they are.
- Pledges saved before this change keep their `year` number, which now means January-December of that year (it meant August of that year to July of the next).
- Relief: the "Aug 2024 - Mar 2025 fully paid" check (`first_year_paid`) is gone from `checks`, and `first_year` from the scheme.

### Joining by invite: crash fixed, new members' fees confirmed by an admin (new column `members.fee_confirmed`, added at startup; new setting `min_monthly_fee`)
- **Fixed:** `POST /auth/register` saved the account and marked the invite used, then failed with 500 (new members since 2026-10-31, and existing members claiming their account). It now returns normally. On iPhone the 500 showed as "Load failed", and a second try said the invite was used.
- **Fixed:** existing members were not recognised from their invite (`POST /invites/validate` said `new_member`), because the role was compared as `str(enum)`. Same fix for the sent-notification counts per role.
- **New members:** `monthly_amount` must be at least `min_monthly_fee` (setting, default 100, public) or 400 "Please enter your monthly payment: at least ₹100."; saved with `fee_confirmed=false`; every active admin gets "Confirm a new member's fee" (category `admin_requests`, link `/Members?member=<id>&tab=fee`); the welcome message says the fee waits for the committee. `MemberResponse.fee_confirmed`.
- `GET /members/fees-to-confirm` (admins) -> `[{member_id, member_code, full_name, monthly_amount, joined}]`; `POST /members/{id}/confirm-fee {monthly_amount?, note?}` (admins; empty amount = keep; a different amount needs `note`, which the member sees; the fee then applies from the member's first month, "not paid yet" monthly rows get the new amount, handed-in payments keep theirs) -> `{member_id, monthly_amount, changed, unpaid_rows_updated}`; 409 when already confirmed; audit `member_fee_confirmed`; the member is told.
- **Existing members** (invite claim and activation approval): the welcome message states the fee on record ("Your monthly fee on our records is ₹500. If this is not right, send a request from your Profile.") or that they are not a monthly member.
- `GET /invites/status/{code}` also returns `registration_mode` (new_member | existing_member) and, for new members, `min_monthly_fee`.

## 2026-11-22

### City must be a city
- Every place a city is saved (registration, activation, my location, member create / update, profile) now refuses a country name as the city ("Saudi Arabia", "KSA", "UAE", "U.A.E", "India", "Qatar", ...) with 422 "Please enter your city, not the country (for example Riyadh, Dubai or Doha).", and refuses text with no letters. Known cities are saved with their usual spelling ("riyadh" -> "Riyadh"); "Kuwait" is saved as "Kuwait City". Cities already saved are not changed; an admin editing such a member must correct the city. Lists: `CITY_SUGGESTIONS` in `app/utils/countries.py`.

### Invite link status (public)
- `GET /invites/status/{invite_code}` -> `{status: valid | used | expired | not_found}` (no sign-in, nothing about the person). The sign-up page uses it so opening a used invite link again shows "already registered, log in" instead of the form.

### Executive role; members see "the committee" (new role value `executive`, added to the Postgres enum at startup)
- **Role `executive`** (set by a superadmin with `PUT /users/{id} {role: "executive"}`): can see everything an admin sees for members and money: every report (`/reports/*`), receipts list, cash collected, dashboard charts, members list / detail / fee history / countries / by code, excused months and pledges (read), all payments (`GET /challans`, `/challans/{id}`, `/challans/member/{id}`, summary, outstanding, collection stats, payable months), bulk payment lists and details, unfinished payments, proofs. Can do: create payments for a member (`POST /challans`, `/challans/multi`, `/bulk-create`), upload proof for a member, record cash or a payment (`POST /challans/admin-record`, may be the collector), send a reminder (`POST /challans/{id}/remind`), delete a payment they entered by mistake while not approved. Cannot: approve, reject or revert anything, edit amounts or months, change members, fees, excused months or pledges, requests, activations, relief, fund use, settings, banners, invites. New dependency `get_current_staff` (admin, superadmin, executive). Executives get member broadcasts, the daily unfinished-payments summary (category `admin_payment_reviews`), admin dashboard banners; their password is reset only by a superadmin.
- **Who did it, by viewer** (replaces the wording below): staff (admin, superadmin, executive) see `admin (A12)` / `executive (E12)` (E + the executive's member number, `EX<user id>` without one); members, and anyone not signed in, see `the committee` (never a name or code). Members who did something themselves keep their name. Applies to every `*_by_name`, `decided_by`, `changed_by`, `resolved_by`, `invited_by`, `updated_by`, relief names, etc. Receipts (`approved_by`) always say `the committee` (it is the member's document); staff find the code in the receipts list `checked_by`.
- Notifications to members now end "... Approved by the committee." / "Rejected by the committee." (payments, bulk payments, requests, excused months, activation, relief); notifications to admins keep the code (fund use decisions, relief claim decisions, "executive (E12) recorded cash payment ...", and a proof uploaded for a member: "(uploaded by executive (E12))").

### Admins shown as "admin (A12)" for everything they do (new columns `challans.rejected_by_admin_id`, `challans.rejected_at`, `challan_bulk_groups.rejected_by_admin_id`, `fund_utilizations.rejected_by_admin_id`, `fund_utilizations.rejected_at`, added at startup; older rejections filled in from the audit log)
- Every "done by" name in responses is now `admin (A12)` for an admin or superadmin (code from their member ID, `AD<user id>` without one), never the name or email; members keep their own name. Changed: challan `approved_by_name`, `reversed_by_name`, `created_by_name`, `collected_by_name`; bulk list/detail `created_by_name`, `approved_by_name`, detail `approved_by` (was an email); bulk reject response `rejected_by` (was an email); cash collectors `collected_by_name`; fund utilization `registered_by_name`, `approved_by_name`, `reversed_by_name`; activation `reviewed_by_name`; relief `created_by_name`, `decisions[].admin_name`; excused months `decided_by`, `requested_by`; fee history `changed_by` (was `A12`); receipt `approved_by` (was `A12`; the receipts list keeps the bare code in `checked_by` / `checked_by_codes` for the filter); settings `updated_by`; invites `invited_by` (was an email).
- New fields: challan `rejected_by_name`, `rejected_at`; bulk list/detail `rejected_by_name`, detail `approved_by_name`; fund utilization `rejected_by_name`, `rejected_at`; relief `rejected_by_name`, `paid_by_name`; member requests `resolved_by`; activation status for a rejected login `reviewed_by`; campaigns `created_by_name`; banners (admin view) `created_by_name`, `updated_by_name`.
- Notifications name the admin: payment and bulk payment approved / rejected / moved back ("... Approved by admin (A12)."), fund utilization decisions, member requests, excused months, account activation, relief approved (all approving admins) / rejected / paid, and "recorded for you by admin (A12)".

## 2026-11-20

### Excused months, yearly pledges, monthly membership (new tables `excused_months`, `member_pledges`; new column `members.monthly_member`, added at startup)
- **Excused month**: not owed (e.g. no work). New month state `excused` (amount 0, `note` = reason) in the member statement, dues, year grid and paid list (mark `E`); no monthly reminder; left out of `GET /challans/payable-months` (new `excused_months`). A month paid or sent for approval cannot be excused; excusing removes that month's "not paid yet" row. New setting `excused_months_per_year` (int 0-12, default 0 = no limit, per Aug-Jul year).
- **Yearly pledge** (seasonal members): a total for one Aug-Jul year instead of every month. Unpaid months of that year have state `pledge` (amount 0, not owed one by one; no reminders); what is left of the pledge counts in `amount_due`. Statement / dues `totals` add `months_excused`, `pledges: [{year, label, amount, note, paid, waiting, left, ended}]`, `pledge_left`; dues rows add `months_excused`, `pledge_left`, `pledges` (a member with only pledge left is listed when `min_months` is 1); paid list rows add `pledge` (that year's summary; `pending_amount` includes what is left), `excused_months`, `monthly_member`. Payable months add `pledge_years`.
- **Not a monthly member** (`monthly_member=false`): owes no monthly fee; months show `not_monthly` (paid list `-`), no reminders, no payable months, a monthly payment gives 400. Turning it off sets the fee to 0, removes the "not paid yet" monthly rows and a waiting fee change; paid months stay. Member responses and the statement add `monthly_member`.
- Admin routes: `GET /members/{id}/seasonal` -> `{member_id, monthly_member, monthly_fee, excused_limit_per_year, excused_this_year, current_year, current_year_label, excused: [{id, month, status approved|requested|rejected, reason, requested_by, decided_by (admin code), decided_at, decision_note, created_at}], pledges: [{id, year, label, amount, note, paid, waiting, left, set_by}]}`; `POST /members/{id}/excused {months (1-12), reason}`; `POST /members/{id}/excused/{eid}/decide {approve, note}` (rejecting needs a note); `DELETE /members/{id}/excused/{eid}`; `PUT /members/{id}/pledges {year, amount, note}` (create or change; removes that year's "not paid yet" rows); `DELETE /members/{id}/pledges/{pid}`; `PUT /members/{id}/monthly-member {monthly_member}`; `GET /excused/requests` (every waiting request, with `member_code`, `member_name`). All in the audit log.
- Member routes: `GET /members/me/seasonal`; `POST /members/me/excused-requests {months, reason (5+ characters)}` (admins are notified, category `admin_requests`, link `/Members?member=<id>&tab=seasonal`; the member is told the decision, category `requests`); `DELETE /members/me/excused-requests/{eid}` (only while waiting).

### Monthly fee history (new table `member_fees`; new column `users.preferred_language`, added at startup)
- A fee change (admin member edit, or an approved fee-change request) always starts NEXT month (India time); `members.monthly_amount` stays this month's fee and switches by itself when the month begins (checked every 30 minutes with the reminders). Changing it again in the same month replaces the waiting change. The first change writes the old fee from the member's start month (join month, not before Aug 2024) and the new fee from next month; members without changes have no entries and pay `members.monthly_amount` for every month, as before.
- The fee for a month = the latest entry starting on or before it (same month twice: the later one). Used for new payments (single, separate months, one-proof bulk and admin-recorded: each month at its own fee unless an admin gives an amount), re-pricing of unpaid months (each to its own month's fee; paid months keep what was paid), the member statement, dues, year grid and the yearly paid list.
- `GET /challans/payable-months` adds `month_fees` `{month: fee}`. `GET /members/{id}/fees` (admins): `{member_id, current_fee, upcoming: {amount, effective_from}|null, history: [{amount, effective_from, source start|admin|request, changed_by (admin code), note, created_at}]}`. Paid list rows add `fee_varies`, `received_amount`, `pending_amount` (sums for a year in which the fee changed). `POST /admin-record` without `amount_per_month` charges each month its own fee.
- App language: `PUT /auth/me/language {language: en|ml|kn}`; `GET /auth/me` returns `preferred_language`.

### Statements, receipts list, admin codes, link address
- `GET /reports/my-statement?year=` (anyone with a member record, admins too): one Aug-Jul year (`year` = start year, default this year) month by month from the join month (`months`, `totals`, `member`, `current_month`), `year`, `label` "2026-2027", `years` available, and `history`: every payment newest first, one entry per payment (bulk payments and months started together count once; imported "not paid yet" rows left out) `{key, number, type, months, campaign_title, amount, state paid|waiting|not_paid|rejected, rejection_reason, started_on, sent_on, paid_on, receipt: {challan_id}|{bulk_group_id}|null}`. 404 without a member record.
- `GET /receipts` (admins): every receipt, newest first, `search` (number, member, reference, month, campaign), `date_from` / `date_to` (date received, else approved; India time), `kind` all|monthly|campaign, `method`, `checked_by` (admin code), `skip`, `limit` (max 500) -> `{total, total_amount, items: [{kind, challan_id, bulk_group_id, number, member_code, member_name, type, months, campaign_title, amount, received_amount, date, payment_method, transaction_ref, checked_by}], checked_by_codes}`.
- Admin codes: members see an admin as a short code made from the admin's member ID (MEM-0012 -> A12; no member record -> AD<user id>), never the name: receipt `approved_by`, and the "(by ...)" in rejection notifications.
- Shared links (receipts, invites, password resets) use FRONTEND_BASE_URL unless it is a hosting or local address (netlify.app, vercel.app, localhost), then the new setting `PUBLIC_SITE_URL` (default `https://poyyathabailgcc.com`).

### Bank check on approval, receipts, private proofs (new table `proof_files`; new columns on `challans` and `challan_bulk_groups`, added at startup)
- **Approve with a bank check.** `PATCH /challans/{id}/approve` and `PATCH /admin/bulk/{id}/approve` take optional `received_on` (date, not in the future), `transaction_ref` (max 100), `received_amount`, `payment_method`, `verification_note` (max 300), `bank_record_file_id` (an uploaded file) and `confirm_duplicate_ref`. A reference already used by another not-rejected payment gives 409 `{detail: [{msg, input: {duplicate_of}}]}` unless confirmed; an amount different from the amount due needs a note (400). Saved on the challans (and the bulk group: new columns `received_on`, `transaction_ref`, `payment_method`); in the audit log. Challan responses add `received_amount`, `verification_note`, `bank_record_path`.
- **Receipts.** `GET /receipts/challan/{id}` and `GET /receipts/bulk/{bulk_group_id}` (admins, or the member it belongs to; 409 until approved): `{organisation, logo_url, kind, number, valid, status, member_code, member_name, member_phone, type, months, campaign_title, amount, received_amount, received_on, payment_method, transaction_ref, approved_on, approved_by, token, verify_url}`. A month of a bulk payment returns the whole payment's receipt. Public `GET /receipts/verify/{token}` (no login): the receipt with the name shortened ("Amina K.") and no reference / approver; `valid: false` if the payment was reverted; 404 for a made-up token (tokens are signed with SECRET_KEY). `verify_url` = FRONTEND_BASE_URL + `/r/{token}`. The WhatsApp receipt adds the link.
- **Proofs.** New proofs are stored privately on Cloudinary and named after the payment number (`PG-2627-0042-xxxxxxxx`), or the member ID until the number is known (renamed when the bulk payment gets its number); profile photos are named by member ID. Responses carry a link that works for 30 minutes (`proof_path`, `bank_record_path`, bulk `proof_url`); older public proofs are unchanged. New `GET /files/proof-link?challan_id=` or `?bulk_group_id=` (admins, or the owner): a fresh link `{url, expires_in}`.
- **Reused proofs.** Each proof's SHA-256 is saved (`proof_files`, and `proof_sha256` on challans and bulk groups). When the same file was used for another not-rejected payment, `proof_duplicate_of` ("Same proof file as PG-2627-0003 (MEM-0012, Sep 2026)") is set on the challan / bulk payment (in the challan, bulk list and bulk details responses) and added to the admins' "New payment proof" notification.
- **CI.** Backend tests run on every push and pull request; deploy runs only after they pass.

### Payment numbers and paying months together (new table `number_sequences`; new column `challan_no` on `challans` and `challan_bulk_groups`, added at startup)
- Every new payment gets a real number `<prefix>-<yy><yy+1>-<nnnn>`, e.g. `PG-2627-0001`: the Aug-Jul financial year of the day it is started (India time), counting from 0001 each year; the counter row is locked so numbers never repeat. One number per payment: a single challan, each month of "separate proof" multi-month, all months of a bulk payment (also on the group), all months of one admin-recorded entry, and all months started with `same_number`. Older and imported rows have none (show `CH-<id>`). New setting `challan_number_prefix` (string, default `PG`, letters/digits only, max 6).
- `challan_no` added to challan responses, `BulkChallanResponse`, the admin bulk list and bulk details; challan search also matches it. `POST /challans/multi` takes `same_number` (bool): one number for all months whose single proof comes later; the response adds `challan_numbers` and `same_number`.
- `POST /challans/pay-together` `{challan_ids (2-36), proof_file_id, notes?}`: your own open monthly challans (generated, or pending with nothing handed in, including imported "not paid yet" rows) become one bulk payment `BCH-xxxx` with one proof, status pending, for an admin to approve in one step. Keeps their shared number if they all have the same one, otherwise gets a new one. 400 (fewer than two, no proof, not monthly), 403 (not yours), 409 (already paid or sent). Admins are notified as for any proof; audited `bulk_pay_together`.
- Approval / rejection notifications and the WhatsApp receipt show the number; `msg_payment_approved` can use `{number}`.

### Unfinished payments (new table `nudge_logs`, created at startup)
- "Unfinished" = a challan the member started themself (`entry_source` "self" with a `created_by_user_id`), still generated/pending, with nothing handed in. Imported "not paid yet" rows and admin entries never count.
- `GET /challans/unfinished?min_hours=48`: admins get everyone's open at least `min_hours` (default 48); members get their own, any age. `{items: [{id, member_id, member_code, member_name, phone, type, month, campaign_id, campaign_title, what, amount, created_at (UTC, Z), hours_open, reminders_sent: ["48h","7d"], reminded_today, already_paid}], count, min_hours}`. `already_paid` = that month was since paid or handed in with another challan (a leftover to cancel).
- `POST /challans/{id}/remind` (admins): sends the member a reminder now; once per challan per day (409), 404 if it is no longer unfinished, 400 if the member has no active login. Audited `challan_unfinished_remind`.
- `DELETE /challans/{id}?reason=` (max 300): when an admin cancels a payment the member started, the member gets a "Payment cancelled" notification with the reason; the reason is saved in the audit log.
- Scheduler (same loop as the monthly reminders, from 09:00 IST): members get one notification 48 hours after starting, and a follow-up at 7 days (at least 3 days after the first); several due together go in one notification; link `/Challans?unfinished=1`. Admins get one summary a day listing those open 48+ hours, link `/Unfinished`. Leftovers get no reminders. Every send is logged once by key in `nudge_logs`. New setting `unfinished_payment_reminders` (bool, default on).

## 2026-11-16

### Yearly paid list
- `GET /reports/paid-list?year=2025` (admins): the Aug 2025 – Jul 2026 list. `{organisation, year, label, months, current_month, campaigns: [{id, title, total}], rows: [{si, member_number, pending_months, member_code, name, place, status, monthly_amount, months: ["P"|"W"|"-"|""] x12, campaigns: {campaign_id: amount}}]}`. All members (inactive too) in member-ID order; P = approved, W = handed in and waiting, - = before joining; campaigns are those with approved donations received in that year. `member_number` is the number in a MEM-#### code (null otherwise); `pending_months` counts months up to the current one that are not paid (blank or W).

### Month limits up to 36
- Settings `upcoming_months_payable` (Advance months payable) and `max_months_per_payment` (Max months per payment) now default to 36 and accept up to 36 (were 12 and 12, max 12 and 24). `GET /challans/payable-months?upcoming_count=` accepts up to 36 (was 12). A value already saved in Settings stays until a superadmin changes it.

### Occasion banners (new table `banners`, created at startup)
- Public `GET /banners/login`; signed in `GET /banners/for-me` (members' or admins' banners by role). Both return banners showing now (active, started, not ended), newest first, at most 5: `{items: [{id, title, message, image_url, button_label, button_link, ends_at, updated_at}]}`.
- Admins: `GET /banners` (all, with `status` active / scheduled / paused / past and counts), `POST /banners`, `PUT /banners/{id}` (partial; `is_active` pauses), `DELETE /banners/{id}`, `POST /banners/image` (JPG/PNG, max 3 MB) -> `{image_url}`. Rules: title required; message <= 300; button needs text and an app path or https link; at least one place; end after start, at most a year. Changes are audited (`banner_create/update/delete`).

### Profile photos and own requests
- `POST/DELETE /auth/me/avatar` now return 403 for anyone with a member record (admins too): photo changes go through a profile update request and an admin's approval. Accounts without a member record still change it directly.
- `GET /requests/?mine=true` lists only the signed-in user's own requests, also for admins.

## 2026-11-15

### Member IDs and deleting members
- New member IDs are the highest `MEM-####` number in use plus one (was: the last-added member's number plus one). Codes outside the sequence, such as `TEST-0001` for a temporary test member, are ignored. Used by admin-created members, imports and invite registration.
- `DELETE /members/{id}` (superadmin) also removes the member's requests, relief claims (and their approvals), payment reminder log and activation requests, which used to make the delete fail, and switches off the member's login (`is_active = false`; admins keep their admin login).

### Forgot password: phone in any format
- `POST /auth/forgot-password`: when the identifier looks like a phone number and is not an exact email, username or phone, it is matched by digits against the phone and WhatsApp numbers, ignoring spaces, dashes, brackets, a leading 0, a 0 right after the country code, and a missing country code (8+ digits). Only a single match is linked; otherwise the request is saved unmatched as before. The response is unchanged (202 either way).

### Admin-recorded payments: any number of months
- `POST /challans/admin-record`: no `max_months_per_payment` limit. Months with a "not paid yet" challan (generated, or pending with nothing handed in) are filled in instead of refused; months paid or waiting for approval still return 400. Two or more months are grouped as one bulk payment (`bulk_group_id` BCH-xxxx), approved with `PATCH /admin/bulk/{id}/approve` by a different admin.
- `GET /challans/payable-months?include_unpaid_placeholders=true` (admins only; ignored for members) lists those "not paid yet" months as payable.

### Challans: notes and member ID
- `POST /challans/` takes `notes` (max 500); `POST /challans/multi` and `POST /challans/bulk-create` save their `notes` on every challan created. All are returned as `entry_notes`.
- Challan responses add `member_code` (e.g. `MEM-0042`). `member_id` is the database id.

## 2026-11-14

### Relief fund (new tables `relief_claims`, `relief_approvals`, created at startup)
- Settings (category "Relief fund"): `relief_amount_death` 50000, `relief_amount_illness` 40000, `relief_amount_retirement` 40000, `relief_required_approvals` 3, `relief_max_unpaid_months` 3, `relief_min_membership_months` 6, `relief_min_gulf_years` 10.
- `GET /relief/me` (any signed-in user): `{scheme, eligibility, claims}`; claims without receiver or bank details.
- Admins: `GET /relief/eligibility/{member_id}?reason&gulf_from_year&gulf_to_year`, `GET /relief/claims?status=pending|approved|rejected|paid|cancelled|to_decide&search`, `GET /relief/claims/{id}`, `POST /relief/claims`, `POST /relief/claims/{id}/approve {note}`, `/reject {reason}`, `/paid {paid_on, method, reference, receipt_url}`, `/cancel {reason}` (creator or superadmin, pending only).
- Eligibility checks are warnings stored on the claim (`eligibility.checks`, `warnings`): unpaid months (overdue, not this month) at most the limit, months as member (death and illness), Aug 2024 – Mar 2025 paid, lives abroad (not for retirement), Gulf service years (retirement).
- Hard rules: required documents per reason (`application` + `death_certificate` / `medical_report` / `gulf_proof`), amount not below the default, one active (pending, approved or paid) claim per member and reason (409), N approvals from admins or superadmins other than the creator, one per admin; any rejection rejects. The last approval creates an approved `FundUtilization` (category "Relief") linked by `fund_utilization_id`. Every step is in Audit Logs (`relief_claim_*`) and notifies the other admins / creator ("Fund approvals") and the member ("Payment updates").

### Paying ahead: up to 12 months
- Setting `upcoming_months_payable` ("Advance months payable") now defaults to **12** (was 3; still 0–12). A value a superadmin saved before is kept. `GET /challans/payable-months?include_upcoming=true&upcoming_count=N` returns N future months, capped by the setting.

### Reports API (admins and superadmins)
Month states everywhere: `paid` (approved), `waiting` (handed in: proof, bulk payment or recorded by an admin, not yet approved), `not_paid` (nothing handed in, a generated or imported "pending" challan, or only rejected ones). Months count from the join month (Aug 2024 when no join date) through this month.
- `GET /reports/member-statement/{member_id}?from_month&to_month`: `{organisation, generated_on, member{...}, from_month, to_month, current_month, months: [{month, state, amount, paid_on, handed_in_on, method, note, challan_id, ahead}], totals: {months_paid, amount_paid, months_waiting, amount_waiting, months_due, amount_due, months_overdue, this_month_due, paid_up_to, last_paid_month, last_payment_on, due_months}, donations, donations_total}`. Months paid ahead of `to_month` are included with `ahead: true`.
- `GET /reports/dues?country&min_months&search&status=active|inactive|all&sort=amount_desc|months_desc|name|code`: members with unpaid months plus `members_with_dues`, `total_amount_due`, `total_months_due`, `fee_missing`, `organisation`.
- `GET /reports/payments?type=monthly|campaign&state&month_from&month_to&campaign_id&country&member_id&search&method&sort&skip&limit` (limit up to 500): `{items, total, has_more, totals: {paid|waiting|not_paid|rejected: {count, amount}}, organisation}`. Monthly fees filter by the month they are for, donations by the India-time day they were given.
- `GET /reports/year-grid?year&status&country`: one row per member with 12 month states (`before_join` and `future` too), `paid` and `due` counts.

### Audit logs: feed for the Audit Logs page
- New `GET /audit-logs/feed` (admins): `{items, total, skip, limit, has_more, counts: {admin, superadmin, actors}}`, newest first, `limit` up to 100 (default 50). Filters: `user_id`, `role` (`admin|superadmin|member|system`), `area` (`members|payments|bulk|requests|campaigns|funds|notifications|reports|settings|other`; mixed entity spellings such as `Challan`/`challan` are grouped), `action`, `start_date`/`end_date` (inclusive, India-time days), `search` (action, entity, recorded values, who did it). Items carry `area`, `target_name` (member name, "Member · Oct 2026", campaign title, ...; taken from the recorded values when the item was deleted), `old_values`/`new_values` as objects, `changes: [{field, before, after}]` (unchanged fields left out) and `created_at` marked as UTC. Fields whose name contains password, token, secret or hash read "(hidden)".
- New `GET /audit-logs/filters` (admins): `{actors: [{user_id, name, role, count}], actions: [{action, count}], areas: [{area, label, count}], system_count}`.
- New `GET /audit-logs/export` (admins): CSV of every entry matching the same filters (max 5000), times in India time.
- `GET /audit-logs/` is unchanged.

### Notifications: admins get everything
- Admins (not superadmins) no longer filter pushes: category switches, quiet hours and payment-reminder choices are ignored for them (reminders go on the organisation's default day). `GET /notifications/preferences` adds `simple_settings` (true for admins); `PUT /notifications/preferences` with any field returns 403 for them. Members and superadmins are unchanged.
- Push payloads already carry `data.notification_id`; the app now marks it read when the push is tapped.

### Requests: admins may delete old ones
- `DELETE /requests/{id}` by an admin or superadmin (not their own request): allowed for **pending** or **rejected** requests at least 7 days old, except monthly amount changes and account closure requests (400 with the reason otherwise). It is audited (`request_deleted`), and for a pending request the member gets a "Request closed" notification. Members still cancel their own pending requests at any time.
- Request items add `admin_can_delete` (bool) and `admin_deletable_from` (when an admin may delete it; null if never).

## 2026-11-13

### Members: country and city
- New member fields `country` (ISO code from the phone country list: SA, AE, KW, OM, QA, BH, IN, CA, US, GB, AU, IQ, AZ, MA, ZA) and `city` (max 100). Added to `members` and `member_activations` at startup. Any other country returns 422 (400 on activation).
- `POST /auth/register` and `POST /member-activations` accept `country` and `city`; they are optional for older app versions, and an approved activation copies them to the member.
- New `PUT /members/me/location` `{country, city}` (both required, 400 otherwise): the signed-in member sets their own, no approval.
- `PUT /members/{id}` and `POST /members/` accept `country` and `city`; an admin update can change but not clear them.
- `GET /members/` (admins) takes `country` (ISO or `none` = not entered) and `phone_code` (`971`, `+971` or `AE`; `other` = no phone or a code not on the list). `search` also matches phone, WhatsApp number and city. Items and `MemberResponse` include `country` and `city`. The community directory does not.
- `GET /members/` (admins) also takes `phone` (digits of the phone or WhatsApp number; spaces, dashes, `+` and a leading 0 are ignored; 400 without digits) and `registered` (`yes` = has an account and can sign in, `no` = not registered yet). `GET /members/summary` adds `registered_members`.
- New `GET /members/stats/countries` (admins and superadmins): `{countries: [{country, name, count}], not_set, total}`.

### Push notifications: PEM private key now works
- Phone/browser pop-ups failed for every device with "Could not deserialize key data": the VAPID private key setting resolves to PEM text, which pywebpush does not read. The backend now loads PEM (raw, base64-encoded or from a file) and raw base64url keys itself before sending. No API or setting change; existing subscriptions keep working, nobody needs to re-subscribe.

### Payable months: start month without a join date
- `GET /challans/payable-months` (and the checks that use it): a member with no `join_date` now starts from the platform start, Aug 2024, instead of 12 months ago. Members with a join date are unchanged: their join month (never before Aug 2024).

### Bulk (multi-month) payments: amount, proof, review rules
- **Amount:** for a member's own monthly payment the server always uses `members.monthly_amount`. `amount_per_month` (`POST /challans/bulk-create`) and `amount` (`POST /challans/`, `POST /challans/multi`) are ignored for those; a member with no fee gets 400 "Your monthly amount is not set yet". An admin entering a payment for someone else may still send a different amount (> 0).
- **Who entered it:** a bulk payment an admin enters for another member is stored with `entry_source = "admin"`, so a different admin must approve it (403 otherwise). Approval is also refused to the admin who created the group, which covers groups saved before this change.
- **Proof:** members must send `proof_file_id` (400 otherwise). An admin may leave it out only with `notes` as the reason (minimum reason length). A missing proof never becomes a `proof_url`; list and details return `has_proof: false`.
- **Same month twice:** new payments are refused for a month that is approved or waiting (not only generated/pending). `PATCH /admin/bulk/{id}/approve` returns 409 if a month already has another payment, and `PATCH /admin/bulk/{id}/revert` of a rejected group returns 409 with `duplicate_months` if any month was submitted again.
- **Reject keeps records:** `PATCH /admin/bulk/{id}/reject` always marks the months rejected and keeps the reason; `action: "delete"` (older apps) is treated as `"reject"`, and `action` now defaults to `"reject"`. Rejecting an already rejected group returns 400. Reverting a group whose months were deleted by an older version returns 400.
- **Review list:** `GET /admin/bulk-pending-review` has no age limit by default (`days` is now optional, up to 3650) and takes `status=pending_approval|approved|rejected|all`. `pending` is always the number waiting; new `total` is the number matching `status`. Items add `member_code`, `created_by_user_id`, `created_by_name`, `entered_by_admin`, `has_proof`, `approved_at`, `approved_by_name`, `rejected_at`, `rejection_reason`, `reversal_reason`, `challans_missing`. `member_name` is the member's full name (was the username). `GET /admin/bulk/{id}` adds the same review fields plus `member_user_id`.
- **Locking:** approve, reject and revert lock the group row (`SELECT ... FOR UPDATE`), so two admins acting at once cannot both succeed.
- **Errors:** unexpected errors in bulk create and review return 500 "Something went wrong and nothing was changed. Please try again." and are logged; the raw exception is no longer sent. Error details that carry months now read as one sentence, e.g. "Challan already exists for one or more months: 2026-08, 2026-09"; the structured data stays in `detail[0].input`.

## 2026-11-12

### Bank details are locked in the web app
- The bank account, UPI ID and QR are no longer settings. They live in the web app code (`src/config/bankDetails.js` in CharityConnect) so a stolen admin login or direct database access cannot redirect payments.
- Removed settings: `payment_upi_id`, `payment_upi_qr_image_url`, `payment_bank_name`, `payment_account_name`, `payment_account_number_masked_display`, `payment_ifsc_or_iban`. `PUT /admin/settings` with any of them returns 400 (unknown setting), and `GET /settings/public` no longer returns them, even if old rows remain in `app_settings`.
- New setting `bank_details_enabled` (bool, default `true`, public, superadmin): show or hide the bank details page and card. It cannot change their content.
- `payment_instructions_text` stays; the app shows it as a separate "Note from the admins".

### "Not paid yet" months and the monthly fee
- The 2026-04 import created a `pending` challan, with nothing attached, for every month a member had not paid. A challan now counts as **submitted** only if it is approved or rejected, has a proof (`proof_path` / `proof_uploaded_at`), belongs to a bulk payment (`bulk_group_id`), or was recorded by an admin (`entry_source = admin`). Otherwise it means "not paid yet". Shared rule: `app/services/challan_state.py`.
- `ChallanResponse` adds `submitted: bool`. It is `false` for "not paid yet"; clients without the field should treat it as `true`.
- `GET /challans/?submitted=true|false` filters on that. The admin review list and the nav badge use `status=pending&submitted=true`.
- Monthly fee: months not paid yet always use the member's current `monthly_amount`. They are updated when an amount-change request is approved, and when an admin edits the member. Paid, submitted or rejected challans keep the amount actually paid.
- Payment reminders treat a month as paid only if it is approved, or pending with something handed in. Before this, imported "not paid yet" months wrongly skipped the reminder.
- One-off data correction: `scripts/vps-fix-unpaid-amounts.sh` in CharityConnect. It previews first, saves the old amounts to CSV, then corrects them in one transaction.

## 2026-11-11

### App version tracking
- `POST /users/me/device-status` accepts optional `app_version` (`[0-9A-Za-z._-]`, max 40), stored as `users.app_version` + `app_version_seen_at`. Older clients that do not send it keep working.
- `GET /admin/notifications/delivery-overview` adds `latest_app_version`, `by_app_version` (`"not reported"` for devices that never sent one), `users_on_latest_version`, and per user `app_version`, `app_version_seen_at`, `on_latest_version`. Builds are named `YYYYMMDD.HHMM-<commit>` so the largest is the newest.
- Schema (additive, applied at startup; fallback `migrations/20261111_app_version.sql`): `users.app_version VARCHAR(40)`, `users.app_version_seen_at TIMESTAMP`.

### Celery workers (optional)
- New env `CELERY_WORKERS_ENABLED` (default `false`). Push delivery, deferred quiet-hours pushes and queued notifications go to Celery only when it is `true` **and** the broker answers. Before, a reachable Redis alone was enough, so with Redis but no worker the tasks sat in the queue and pushes were never sent. With it `false` everything is sent directly from the API, as before.
- Production (applied 2026-11-10): Redis and the worker are running, `CELERY_WORKERS_ENABLED=true` is set, and web push keys were created (push was not configured before).
- VPS worker: `charity-celery.service` (`celery -A app.workers.celery_app:celery worker -Q notifications,default --concurrency=2`), `PartOf=charity.service` so every deploy restart also restarts the worker. No Celery beat: monthly reminders run inside the API.

### Monthly payment reminders (per member)
- Each member picks their reminder day (1-28). Default: on, on the organisation's `monthly_reminder_day`. A reminder is skipped when that month already has an approved or pending (submitted) monthly challan; one follow-up is sent 7 days later (capped at month end) if still unpaid. At most two per member per month; logged in the new `payment_reminder_logs` table (unique member + month + kind), so reruns, restarts and multiple workers never duplicate. Sent up to 2 days late if the server was down.
- Runs inside the API process (checks every 30 min from 09:00 IST; env `PAYMENT_REMINDER_SCHEDULER=false` turns it off). Celery is no longer needed for reminders; the Celery task `send_monthly_membership_reminders` now calls the same code.
- Notifications use `category: reminders`, `type: payment`, `link_url: /Challans`. New template setting `msg_monthly_reminder_followup`; `{amount}` is now formatted like `₹1,000`.
- `GET /notifications/preferences` adds `payment_reminder: {enabled, day, uses_default_day, default_day, applies, organisation_enabled}`. `PUT /notifications/preferences` accepts `payment_reminder_enabled` and `payment_reminder_day` (1-28).
- `POST /auth/me/onboarding {address?, payment_reminder_enabled?, payment_reminder_day?}` saves the first-login setup on the server and sets `onboarding_completed_at`. The address is saved directly only if the member has none; otherwise the response says `address_needs_approval: true` and the app sends a profile request.
- `UserResponse` adds `payment_reminder_enabled`, `payment_reminder_day`, `onboarding_completed_at`.
- Schema (additive, applied at startup; fallback `migrations/20261111_payment_reminders.sql`): table `payment_reminder_logs`; `users.payment_reminder_enabled BOOLEAN`, `users.payment_reminder_day INTEGER`, `users.onboarding_completed_at TIMESTAMP`.

### Member self-activation (existing members, admin approval)
Existing (imported) members activate their own account with their Member ID instead of an admin sending each one an invite link. Invite registration is unchanged.
- `GET /member-activations/availability` (public): `{enabled}` from the new superadmin setting `self_activation_enabled` (bool, default `true`, Security).
- `POST /member-activations` (public): `{member_code, full_name, phone, email?, no_email, whatsapp_phone?, username, password, last_paid_month?}`. `member_code` accepts `12`, `0012`, `#12`, `MEM-0012`. Email is required unless `no_email` is true, in which case `whatsapp_phone` is required. `last_paid_month` is optional `YYYY-MM`. Returns `201 {id, status: "pending", member_code, updated, message}`.
  - `404` unknown Member ID; `409` Member ID already active, username/phone/email used by another account, username held by another pending request, or 3 pending requests for that ID; `400` invalid fields; `403` turned off; `429` more than 5 attempts per IP per hour.
  - A resubmission by the same person (same phone or username) for the same Member ID updates the pending request in place. Admins are notified (`category: admin_requests`, `entity_type: member_activation`, `link_url: /admin/requests?tab=activations&request={id}`).
  - Nothing on the member's account changes until approval. The password is stored hashed on the request.
- `POST /auth/login` with the credentials of a pending or rejected activation (no account yet) returns `403` with `detail[0].type` = `activation_pending` | `activation_rejected` and `detail[0].input` = `{member_code, full_name, submitted_at}` or `{member_code, full_name, reason, reviewed_at}`. Wrong passwords stay `401`.
- Admin: `GET /member-activations?status=pending|approved|rejected|all&skip&limit` returns `{items, total, pending_total}`; `GET /member-activations/{id}`; `POST /member-activations/{id}/approve {admin_notes?}`; `POST /member-activations/{id}/reject {rejection_reason, admin_notes?}` (reason at least `min_reason_length`). Items include `record` (what is on file: member code, name, phone, email, status, monthly amount, months paid, last paid month) and `checks` (`name`: match | close | different, `last_paid_month`: match | different | not_given | no_records, `already_active`, `other_pending`, `conflicts`).
- Approve sets the existing member user's username, password, phone, email, WhatsApp and `is_active = true`, keeps the member record and payment history, auto-rejects other pending requests for the same Member ID, writes an audit log, and sends the member a welcome notification. `409` if the account became active meanwhile or a username/phone/email conflict appeared.
- `GET /auth/check-username` also reports usernames held by pending activations as unavailable.
- `UserResponse` adds `whatsapp_phone` and `welcome_pending`. `GET /auth/me/welcome` returns `{show, full_name, member_code, months_paid, total_paid, first_month, last_month}` while `welcome_pending` is true; `POST /auth/me/welcome/seen` clears it.
- Schema (additive, applied at startup; manual fallback `migrations/20261111_member_activation.sql`): new table `member_activations`; `users.whatsapp_phone VARCHAR(20)`, `users.welcome_pending BOOLEAN NOT NULL DEFAULT false`.

## 2026-11-10

### Member requests: email changes
- Approving a `profile_update` request with `requested_changes.email` now updates the user's email (lower-cased); previously it was silently ignored. If the email belongs to another account, approval returns `409` and the request stays pending.

### Auth: remember me
- `POST /auth/login` accepts `remember_me: bool` (default `false`). When true the token lasts `remember_me_days` (new platform setting, default 30, range 1-90, public) instead of `session_timeout_minutes`.
- `TokenResponse` adds `expires_in` (seconds) and `remember_me`.
- Remember-me tokens return `401` once the account is deactivated or its password changes, and authorize with the user's current role. Applies to the SSE stream too.
- `POST /auth/register` still returns a token; the web app no longer signs in with it and redirects to the login page instead.

### Member requests: profile photo
- Fixed: request `status` in responses is lower-case again (`pending` | `approved` | `rejected`). It had become `PENDING` etc., which hid the admin Review/Approve/Reject actions and broke the member's "request already pending" guard. Filters accept either case.
- `POST /requests/` with `requested_changes.avatar_url`: a member has at most one pending profile-photo request. A new submission updates the existing pending request in place (same `id`, no new admin notification) and deletes the superseded upload.
- `requested_changes.avatar_url` must be `null` (removal) or a URL returned by `POST /files/upload/avatar`; other URLs return `400`.
- `POST /files/upload/avatar` now stores the image temporarily (Cloudinary `<folder>/avatars_pending/`, tag `pending_avatar`). Approval moves it to `<folder>/avatars/` and rewrites `requested_changes.avatar_url`; rejection or cancellation deletes it. If the move fails, approval returns `502` and the request stays pending.

## 2026-10-31

### Notifications UX
- `Notification` rows and responses gain `category`, `link_url`, `entity_type`, `entity_id`, `is_urgent`.
- `GET/PUT /notifications/preferences` (category toggles, IST quiet hours); `POST /notifications/test-push` (superadmin may target `user_id`, audited).
- `GET /notifications/push/public-key` now returns `{enabled, public_key, key_id}`.
- `GET /admin/notifications/delivery-overview` (superadmin: all users; admin: own devices).
- Env: `VAPID_PUBLIC_KEY`/`VAPID_PRIVATE_KEY`/`VAPID_SUBJECT` (`WEB_PUSH_*` still accepted). Rotate keys with `scripts/generate_vapid_keys.py`.
- Fixed: `GET /notifications/stream` was shadowed by `/{notification_id}`; SSE frames used literal `\n`.

### Added
- **Admin-recorded payments (maker-checker)**
  - `POST /challans/admin-record` (admin/superadmin, multipart form): `member_id`, `type` (`monthly`|`campaign`), `months` (repeated or comma-separated `YYYY-MM`) or `campaign_id`, `amount_per_month`/`amount`, `payment_method` (`cash`|`bank_transfer`|`upi`|`cheque`|`other`), `transaction_ref`, `received_on` (IST date, not in the future), `collected_by_user_id`, `entry_notes`, optional `proof_file` or `proof_file_id`. Returns the created PENDING challans (one per month). Errors: `400` validation, `403` own record, `409` duplicate `transaction_ref`, `422` unavailable months.
  - `GET /admin/reports/cash-collected?month=YYYY-MM` (admin/superadmin): per collecting admin `count`, `pending_amount`, `approved_amount`, plus totals; month is the IST month of `received_on`.
  - `ChallanResponse` adds `created_by_user_id`, `created_by_name`, `entry_source`, `transaction_ref`, `received_on`, `collected_by_user_id`, `collected_by_name`, `entry_notes`.
  - `GET /settings/branding` (no auth) and `GET /settings/public`; superadmin-only platform settings endpoints with audit trail.
  - `GET /challans/payable-months` now includes `business_timezone` and an IST `current_month`.
- **Fund utilization two-person rule**: `PATCH /fund-utilizations/{id}/approve|reject|revert`; summary counts approved entries only and adds `pending_utilized_total` and `pending_count`.

### Changed
- `POST /members` now allows admin and superadmin (offline members supported). Imports remain superadmin-only.
- `POST /challans/{id}/approve` and `POST /admin/bulk/{id}/approve` return `403` when the approver created the admin-entered challan, or collected the cash (imports exempt). Reject/revert require a reason of at least 10 characters, and an approval can only be reversed by a different admin. All challan/request/reset actions on your own record return `403`.
- Password reset: admin/superadmin account resets need a superadmin; the reset link with token is returned only once in the approve response and never in list responses.
- Proof-upload notifications go to all active admins/superadmins except the uploader.

### Database
- `challans`: `created_by_user_id`, `entry_source`, `transaction_ref`, `received_on`, `collected_by_user_id`, `entry_notes`, plus reversal columns. Existing approved rows with no approver and no proof are backfilled as `import`, all others as `self`.
- `fund_utilizations`: status and approval/reversal columns (existing rows set to `approved`).
- Applied by `ensure_runtime_schema`; SQL in `migrations/20261031_separation_of_duties.sql` and `migrations/20261031_admin_recorded_payments.sql`. Alembic is not configured.
## 2026-08-31

### Fixed
- **Outstanding receivables now includes missing monthly dues**
  - `GET /challans/outstanding` now combines existing `pending`/`generated` challans with monthly dues inferred from active members' payable-month histories when a monthly challan row was never created.
  - Inferred records use `is_inferred_due=true`, retain the standard challan response shape, and do not alter or create database records. Existing pending/generated campaign and monthly challans remain included.

### Changed
- **Notification delivery moved off API request threads when Celery is available**
  - Persisted Web Push notifications now enqueue `send_web_push_notification` on the `notifications` queue. The API retains its direct-delivery fallback if the broker is unavailable.
  - Celery now uses late acknowledgements, rejects work lost with a worker, records ignored-task errors, and applies 45/60-second soft/hard task time limits.
  - Worker process commands now consume both `default` and `notifications` queues.
  - New member requests create notifications for active admins and superadmins, so request moderation does not depend on manual page refresh.

### Added
- **Superadmin user activity and notification monitoring**
  - Added `GET /admin/user-monitoring` (superadmin only) to return each user's last authenticated activity, reported browser notification permission, PWA/browser display mode, and active push-device count.
  - Added `POST /users/me/device-status` for authenticated clients to report their current browser permission (`default`, `granted`, `denied`, or `unsupported`) and display mode.
  - Added additive `users` fields for `last_seen_at`, notification-permission status/timestamp, display mode, and last activity user agent. The endpoint excludes Web Push endpoints and encryption keys.

### Operations
- **Production PostgreSQL backup and recovery tooling added**
  - Added `Backup & Restore/backup_production.ps1` to create a remote custom-format PostgreSQL dump, package it with a manifest and optional globals dump, download it locally, and verify the SHA-256 checksum.
  - Added `Backup & Restore/verify_backup.ps1` for offline checksum validation, archive inspection, PostgreSQL custom-dump signature checks, manifest display, and optional globals reporting.
  - Added `Backup & Restore/restore_production_backup.ps1` to upload and restore a selected archive, optionally restore globals, restart `charity.service`, and confirm the local `/health` endpoint.
  - Added `.cmd` wrappers and `Backup & Restore/README.md` operator guidance for backup, validation, dry-run, restore, retention, and recovery.
  - No HTTP endpoints, request/response schemas, authorization rules, or database migrations changed.

## 2026-03-18

### Git Commits (2026-03-18)

| Commit | Message | Files Changed |
|--------|---------|---------------|
| `f915b7a` | feat: add Celery worker, beat scheduler, and Redis task queue | 28 files, +586 lines |

**Commit `f915b7a` details:**
- `app/workers/celery_app.py` — Celery app factory; broker + results backend on Redis; `task_default_queue="default"` set to align worker queue with task routing
- `app/workers/tasks.py` — 4 async tasks: `send_invite_message`, `send_welcome_notification`, `send_user_notification`, `send_monthly_membership_reminders`
- `app/workers/__init__.py` — Package init
- `app/services/whatsapp_service.py` — WhatsApp dispatch stub (dev-safe, no real API key required in dev)
- `app/routes/notification_routes.py` — `GET /notifications/feed`, `PATCH /notifications/read`
- `app/routes/admin_router.py` — `GET /admin/dashboard/charts` aggregation endpoint
- `app/services/notification_service.py` — Feed query (unread-first), bulk-read logic
- `app/services/auth_service.py` — Dispatch `send_welcome_notification` on registration
- `app/services/invite_service.py` — Dispatch `send_invite_message` via Celery on invite creation
- `app/config.py` — `extra = "ignore"` added to `Settings.Config`; prevents `ValidationError` for legacy `.env` keys
- `requirements.txt` — Added `celery`, `redis`, `kombu`

### Infrastructure Fixes (found during smoke testing)

- **`app/config.py` — Pydantic extra field fix**
  - Added `extra = "ignore"` to `Settings.Config` inner class.
  - Legacy `.env` keys (`r2_endpoint_url`, `r2_bucket_name`, `r2_public_url`, `allowed_origins`, `import_default_password`) caused startup `ValidationError`; now silently ignored.

- **`app/workers/celery_app.py` — Queue routing alignment fix**
  - Added `task_default_queue="default"` to `celery.conf.update()`.
  - Without this, tasks dispatched to queue `default` were invisible to workers consuming the built-in `celery` queue, causing tasks to remain `PENDING` indefinitely.

### Added
- **Redis + Celery Infrastructure (CharityHub branding update)**
  - Added Redis/Celery settings in backend configuration.
  - Added Celery worker bootstrap and task registry under `app/workers/`.
  - Added Celery Beat monthly scheduler for membership reminders.

- **Notification Feed + Patch Read APIs**
  - `GET /notifications/feed`
    - Returns `{ items, unread_count }` for frontend notification context state.
  - `PATCH /notifications/read`
    - Supports selective read (`notification_ids`) and bulk read (`mark_all=true`).

- **Admin Dashboard Charts Endpoint**
  - `GET /admin/dashboard/charts`
  - Returns chart-ready aggregates for:
    - campaign progress
    - monthly donations
    - top donors

- **Queue-backed Notification and Messaging Tasks**
  - Added Celery tasks for:
    - invite message dispatch
    - welcome notification creation for newly registered users
    - monthly membership reminder notifications
  - Queue enqueue paths use safe synchronous fallback if worker infrastructure is unavailable.

- **New Admin Request Listing Endpoint**: `GET /admin/requests/` (admin/superadmin)
  - Returns paginated envelope with filters (`status`, `request_type`, `search`, `skip`, `limit`).
  - Designed for request moderation UI and pending badge counters.

- **Request Moderation Endpoints**
  - `PATCH /requests/{id}/approve`
  - `PATCH /requests/{id}/reject`
  - Admin actions now include optional notes/rejection reason and emit notifications + audit logs.

### Changed
- **Request Domain Migrated to v2.12 Lifecycle**
  - `POST /requests/`, `GET /requests/`, `GET /requests/{id}`, `DELETE /requests/{id}` now operate on new `member_requests` records.
  - Request types changed to:
    - `monthly_amount_change`
    - `profile_update`
    - `complaint`
    - `suggestion`
    - `general`
  - Request statuses standardized to:
    - `pending`
    - `approved`
    - `rejected`

- **Approval Side Effects**
  - Approving `monthly_amount_change` applies `requested_amount` to member monthly amount.
  - Approving `profile_update` applies structured `requested_changes` to member profile.

- **Wipe Endpoint Alignment**
  - `POST /admin/system/wipe` request deletion scope updated to clear `member_requests` counts.

### Infrastructure
- Added additive schema support for `members.notes`.
- Added SQL migration script: `migrations/20260318_member_requests.sql`.
- Added optional Cloudflare R2 support for file uploads with local fallback.

## 2026-03-16

### Changed
- **Campaign schema now supports unlimited goals and open-ended duration**
  - `CampaignCreate`, `CampaignUpdate`, and `CampaignResponse` now support:
    - `target_mode` (`targeted` | `unlimited`)
    - nullable `target_amount`
    - `min_amount`
    - `end_date_mode` (`fixed` | `open`)
    - nullable `end_date`
  - Campaign create/update validation now enforces goal and date rules consistently.
  - Historical campaign records auto-created from imports now default to `target_mode=unlimited` and `end_date_mode=open`.
  - Existing PostgreSQL deployments are upgraded at startup through a safe runtime schema migration.

- **Challans list endpoint now returns pagination metadata**
  - `GET /challans/` now returns `{ items, total, skip, limit }` instead of a bare list.
  - This enables the frontend challans management page to use real server-side pagination.

## 2026-03-15

### Added
- **Challan History Import Endpoint**: `POST /challans/import/history` (superadmin only)
  - Accepts CSV/XLSX historical monthly challan files.
  - Resolves members by `member_code/member_id/code`, `si_no`, or `username` (+ phone/email fallback).
  - Creates monthly challans with duplicate protection (`member_id + month + amount + type`).
  - Returns import summary: `total_rows`, `challans_created`, `members_linked_existing`, `rows_skipped`, `errors`.
  - Files: `app/routes/challan_routes.py`, `app/services/challan_service.py`, `app/schemas/schemas.py`.

- **Campaign Payments Import Endpoint**: `POST /campaigns/import/payments` (superadmin only)
  - Accepts CSV/XLSX campaign payment history files.
  - Resolves members using the same identifier strategy as above.
  - Resolves/creates campaigns from `suggested_campaign_name/campaign_name` (falls back to `General Fund / One-Time Contribution 2024-2025`).
  - Creates campaign challans (`type=campaign`) and links each donor payment to the campaign.
  - Returns import summary: `total_rows`, `campaigns_created`, `challans_created`, `members_linked_existing`, `rows_skipped`, `errors`.
  - Files: `app/routes/campaign_routes.py`, `app/services/campaign_service.py`, `app/schemas/schemas.py`.

## 2026-03-14

### Changed
- **Members Import Compatibility**: `POST /members/import` now supports historical CSV variants used in split legacy files.
  - Added identifier mapping support for `si_no -> MEM-XXXX` and `username` lookup in addition to `member_code/member_id`.
  - Added flexible join date parsing including `join_year` fallback.
  - Added donation parsing support for `period` and `type` fields from historical challan/campaign files.
  - Campaign donation rows (`type=campaign`) now create/link campaign challans (not forced to monthly type).
  - Supports campaign auto-resolution by `suggested_campaign_name`; creates an inactive historical campaign if missing.
  - File: `app/services/member_service.py` and `app/routes/member_routes.py`.

### Notes
- Endpoint remains superadmin-only and backward compatible with existing member import templates.
- Frontend-only cross-reference: Members panel pagination (20/50/100 page size + page navigation) was implemented on `2026-03-14` in `CharityConnect/src/pages/Members.jsx`. No API contract change required.

### Added
- **System Wipe Endpoint**: `POST /admin/system/wipe` (superadmin only)
  - Purpose: destructive cleanup of operational data while preserving superadmins (and optionally admins).
  - Request fields:
    - `confirm_text` (must be `WIPE`)
    - `keep_admins` (default `true`)
    - `wipe_files` (default `true`)
  - Deletes: members, challans, bulk groups, campaigns, invites, notifications, requests, audit logs, and non-preserved users.
  - Optionally deletes uploaded files from backend `app/uploads` storage.
  - Returns deletion summary counters and kept admin/superadmin counts.
  - Files: `app/routes/admin_router.py`, `app/schemas/schemas.py`, `app/schemas/__init__.py`.

## 2026-03-08

### Changed
- **Authentication Enhancement**: Login now accepts either username OR email in the `username` field
  - Backend automatically detects whether the provided value is a username or email
  - Improved error messages: "Invalid username/email or password" instead of generic "Invalid credentials"
  - Frontend updated: Single "Username or Email" field replaces separate email field
  - File: `app/services/auth_service.py` - Updated login() method to accept single identifier field and try username first, then email
  - File: `src/pages/Login.jsx` - Changed credentials state from email to username; updated label to "Username or Email"

### Fixed
- **Admin Bulk Operations**: Fixed 500 error on `GET /admin/bulk-pending-review`
  - Root cause: Admin routes using `current_user.role` (attribute access) while auth middleware returns dict
  - Solution: Added `_is_admin_role()` helper function to safely access dict-based role
  - Applied consistent fix to all 4 admin endpoints: `get_pending_bulk_operations`, `get_bulk_challan_details`, `approve_bulk_challans`, `reject_bulk_challans`
  - File: `app/routes/admin_router.py` - Refactored role checking to use helper function
  - Status: GET /admin/bulk-pending-review now returns 200 with bulk operation data

- **Audit Logs**: Fixed 422 validation error when frontend sends empty `user_id` query parameter
  - Root cause: Frontend sends `user_id=` (empty string), FastAPI validation rejected with int_parsing error
  - Solution: Changed `user_id` from `Optional[int]` to `Optional[str]`, added normalization logic
  - Backend now skips empty/"all"/"null"/"undefined" values, returns 400 for non-numeric values
  - Frontend query builder now filters out empty/null/undefined query parameters before URL building
  - Audit log normalizer maps backend fields (`action`, `user_id`, `entity_type`) to frontend names (`action_type`, `performed_by_name`, `target_name`)
  - File: `app/routes/audit_log_routes.py` - Updated user_id parameter handling
  - File: `src/api/charityClient.js` - Enhanced buildUrl() and normalizeAuditLog() functions
  - File: `src/pages/AuditLogs.jsx` - Hardened filter logic with null-safe access
  - Status: GET /audit-logs now returns 200 with properly formatted audit records

### Security
- **Username Uniqueness**: Enforced unique username constraint across all users
  - Backend: Database UNIQUE constraint on users.username column; registration returns `409 Conflict` if duplicate
  - Validation: Lines 86-89 in `app/services/auth_service.py` check for existing username before creating user
  - Frontend: Enhanced `src/pages/Register.jsx` with real-time username validation
  - Features: 3-30 character limit, alphanumeric + underscore/hyphen only, real-time green/red feedback
  - File: `src/pages/Register.jsx` - Added validateUsername() function and inline validation display
  - Testing: Comprehensive end-to-end testing verified duplicate rejection returns 409 CONFLICT with "Username already taken" message
  - Status: All 5 test scenarios passed; username uniqueness fully enforced

## 2026-03-07

### Changed
- Database maintenance tooling was consolidated to reduce repo artifacts:
  - `optimize_database.py` now contains embedded index optimization SQL (no external SQL dependency).
  - `fix_missing_members.ps1` now contains embedded migration SQL and runs without `fix_missing_members.sql`.
- `fix_missing_members.ps1` role matching is now case-safe using `LOWER(role::text) = 'member'` for broader enum compatibility.
- Notification delivery now guarantees sender-admin visibility:
  - when admin sends a notification, a copy is also stored for the sending admin if they were not already a recipient.

### Added
- `GET /notifications/admin/sent`
  - Admin panel endpoint for grouped sent-notification batches with audience diagnostics.
  - Supports filters: `minutes`, `audience_filter` (`all|members|admins|superadmins`), `skip`, `limit`.
- `DELETE /notifications/admin/sent`
  - Admin panel endpoint to remove a sent batch by `batch_created_at + title + message`.
  - Supports scoped deletion via `recipient_scope` (`all|members|admins|superadmins`).

### Removed
- `fix_missing_members.sql` (replaced by self-contained PowerShell script logic).
- `db_optimize_indexes.sql` (replaced by self-contained Python optimization script logic).

### Notes
- No external API route or payload contract changes were introduced in this entry.

## 2026-03-02

### Changed
- Notification create is treated as canonical on `POST /notifications/` (admin-only).
- Notification ownership scope is enforced for:
  - `GET /notifications/{notification_id}`
  - `PUT /notifications/{notification_id}/read`
- Non-owned notification access returns `404` by design.
- `POST /notifications/mark-all-read` returns `{ marked_read, message }`.
- `GET /notifications/unread/count` uses SQL count-based lookup.
- Auth/member profile responses now include `full_name` (`GET /auth/me`, `GET /members/me`) for dashboard welcome-name rendering.

### Removed
- `POST /notifications/send` is no longer considered available in active integration flows.

## 2026-03-01

### Added
- `GET /users/` (admin user list with filtering)
- `GET /audit-logs/` (admin audit log list)
- `POST /audit-logs/` (admin audit log create)
- `GET /invites/` (admin full invite list with filters/sort/pagination)
- `GET /invites/{invite_id}` (invite detail)
- `PUT /invites/{invite_id}` (invite update)
- `PUT /notifications/{notification_id}` (admin notification update)
- `DELETE /notifications/{notification_id}` (admin notification delete)

### Changed
- OpenAPI contract path is now versioned at `/openapi/v1.json`.
- Invite create (`POST /invites/`) supports `expiry_date` (canonical) and `expires_at` (compatibility alias).
- Invite code generation format aligned to `INV-XXXXXX`.
- Challan action routes canonicalized to:
  - `PATCH /challans/{id}/approve`
  - `PATCH /challans/{id}/reject`

### Deprecated
- `POST /notifications/send` is deprecated. Use `POST /notifications/`.

### Contract Behavior
- Error responses for 4xx/5xx are normalized to `detail[]` shape with `type`, `loc`, `msg`, `input`.
