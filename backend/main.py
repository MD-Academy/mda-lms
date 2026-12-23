import os
import base64
import logging
import secrets
import string
from typing import Optional, List
from datetime import date, datetime, timedelta, timezone

logger = logging.getLogger("mda")

from fastapi import FastAPI, HTTPException, Header, Depends, Request, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from supabase import create_client, Client
from dotenv import load_dotenv

import emails
import subtitles

load_dotenv()

SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY")
ALLOWED_ORIGINS = os.environ.get(
    "ALLOWED_ORIGINS",
    "https://students.medicaldoctor-studies.com,https://admin.medicaldoctor-studies.com"
).split(",")

CRON_SECRET = os.environ.get("CRON_SECRET")
SUBTITLES_WEBHOOK_SECRET = os.environ.get("SUBTITLES_WEBHOOK_SECRET")

if not SUPABASE_URL or not SUPABASE_SERVICE_KEY:
    raise RuntimeError("SUPABASE_URL and SUPABASE_SERVICE_KEY must be set.")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_KEY)

app = FastAPI(title="MDA LMS Backend", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── GLOBAL ERROR HANDLERS ─────────────────────────────────────
# Ensure EVERY response — including unhandled 500s — carries CORS
# headers, so the browser shows the real error instead of a
# misleading "blocked by CORS policy" message.

def _cors_headers(request: Request) -> dict:
    origin = request.headers.get("origin")
    if origin and origin in ALLOWED_ORIGINS:
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Allow-Credentials": "true",
        }
    return {}


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=_cors_headers(request),
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    # Surface the real error text so it is visible in the browser.
    return JSONResponse(
        status_code=500,
        content={"detail": f"Server error: {type(exc).__name__}: {str(exc)}"},
        headers=_cors_headers(request),
    )


# ── SESSION-END BEACON ────────────────────────────────────────
# Fired via navigator.sendBeacon when a tab closes/navigates away, since a
# regular fetch() started in beforeunload/pagehide is routinely killed by the
# browser mid-flight before it reaches Supabase. No auth: the session_id is
# an unguessable UUID the browser already holds, and this only ever stamps
# an end time on a row that already exists — nothing sensitive is exposed.
class SessionEndReq(BaseModel):
    session_id: str
    table: str

_TRACKABLE_SESSION_TABLES = {"login_sessions", "admin_sessions", "section_sessions"}

@app.post("/track/session-end")
async def track_session_end(body: SessionEndReq):
    if body.table not in _TRACKABLE_SESSION_TABLES:
        raise HTTPException(status_code=400, detail="Invalid table.")
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    supabase.table(body.table).update({"last_seen_at": now, "ended_at": now}).eq("id", body.session_id).execute()
    return {"ok": True}


# ── AUTH HELPERS ──────────────────────────────────────────────

def _verify_user(authorization: str, allowed_roles: tuple):
    """Verify the Bearer token and that the user's role is in allowed_roles."""
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid authorization header.")

    token = authorization.split(" ", 1)[1]

    try:
        user_response = supabase.auth.get_user(token)
        user = user_response.user
        if not user:
            raise HTTPException(status_code=401, detail="Invalid or expired session.")
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid or expired session.")

    try:
        profile = supabase.table("profiles").select("role").eq("id", user.id).single().execute()
    except Exception as e:
        raise HTTPException(status_code=403, detail=f"Could not verify profile: {str(e)}")

    role = (profile.data or {}).get("role")
    if role not in allowed_roles:
        raise HTTPException(status_code=403, detail="Access denied.")

    return user


def get_admin_user(authorization: str = Header(...)):
    """Admin OR superadmin — content management and shared operations."""
    return _verify_user(authorization, ("admin", "superadmin"))


def get_superadmin_user(authorization: str = Header(...)):
    """Superadmin only — student management and admin/superadmin management."""
    return _verify_user(authorization, ("superadmin",))


# ── PASSWORD / USERNAME GENERATORS ───────────────────────────

def generate_password() -> str:
    chars = string.ascii_letters + string.digits
    random_part = "".join(secrets.choice(chars) for _ in range(8))
    return f"MDA-{random_part}"


def _find_auth_user_id_by_email(email: str) -> Optional[str]:
    """Look up an existing auth user by email by scanning admin.list_users()
    (the admin API has no server-side email filter). Used to recover when a
    create-user call fails because the account already exists — e.g. a
    previous attempt created the auth user but failed before the profile
    row was written, so a plain retry would otherwise fail forever on
    "already registered" with no way to finish setting the account up."""
    target = email.strip().lower()
    page = 1
    for _ in range(50):   # safety cap — ~10k users at 200/page
        try:
            users = supabase.auth.admin.list_users(page=page, per_page=200)
        except Exception:
            return None
        if not users:
            return None
        for u in users:
            if (getattr(u, "email", None) or "").strip().lower() == target:
                return u.id
        if len(users) < 200:
            return None
        page += 1
    return None


def _is_duplicate_email_error(e: Exception) -> bool:
    msg = str(e).lower()
    return "already" in msg and ("regist" in msg or "exist" in msg)


def _existing_profile_status(user_id: str) -> Optional[str]:
    """Current profiles.status for this id, or None if there's no row yet."""
    try:
        res = supabase.table("profiles").select("status").eq("id", user_id).limit(1).execute()
        rows = res.data or []
        return rows[0].get("status") if rows else None
    except Exception:
        return None


def _sync_auth_ban(user_id: str, suspended: bool) -> Optional[str]:
    """Mirror profiles.status onto the actual Supabase Auth account so a
    suspended user can't still sign in and mint a fresh session directly
    against Supabase (status alone only stops them inside our own app/API —
    the Auth account itself was otherwise left completely untouched).
    Returns an error string on failure, else None."""
    try:
        supabase.auth.admin.update_user_by_id(user_id, {"ban_duration": "876000h" if suspended else "none"})
        return None
    except Exception as e:
        logger.error("Failed to sync auth ban for %s (suspended=%s): %s", user_id, suspended, e)
        return str(e)


def generate_username(full_name: str, existing: set) -> str:
    parts = full_name.lower().strip().split()
    if len(parts) >= 2:
        base = f"{parts[0]}.{parts[-1]}"
    else:
        base = parts[0] if parts else "student"

    base = "".join(c for c in base if c.isalnum() or c == ".")

    username = base
    counter = 1
    while username in existing:
        username = f"{base}{counter}"
        counter += 1
    return username


# ── MODELS ───────────────────────────────────────────────────

class CreateStudentRequest(BaseModel):
    full_name: str
    email: str
    password: Optional[str] = None
    expiry_date: Optional[str] = None
    course_id: Optional[str] = None          # legacy: single course (still accepted)
    course_ids: Optional[List[str]] = None   # enrol into these courses on creation (>=1 required)


class CreateAdminRequest(BaseModel):
    full_name: str
    email: str
    role: Optional[str] = "admin"   # 'admin' (teacher) or 'superadmin'


class BulkStudentEntry(BaseModel):
    full_name: str
    email: str


class BulkCreateRequest(BaseModel):
    students: List[BulkStudentEntry]
    expiry_date: Optional[str] = None
    course_id: Optional[str] = None   # optional: enrol the whole batch into this course


class UpdateStudentRequest(BaseModel):
    full_name: Optional[str] = None
    status: Optional[str] = None
    expiry_date: Optional[str] = None


class SignedUrlRequest(BaseModel):
    storage_path: str


class ImportPdfRequest(BaseModel):
    pdf_base64: str
    filename: Optional[str] = None


class NotifPrefsRequest(BaseModel):
    notify_announcements: bool
    notify_schedule: bool


class NotifyAnnouncementRequest(BaseModel):
    title: str
    body: str
    course_id: Optional[str] = None   # None = all students; else only that course's enrolled


class NotifyScheduleRequest(BaseModel):
    topic: str
    entry_date: str
    subject_name: Optional[str] = None
    details: Optional[str] = None
    course_id: Optional[str] = None


class RequestResetRequest(BaseModel):
    email: str


# ── ROUTES ───────────────────────────────────────────────────

@app.get("/health")
def health_check():
    return {"status": "ok", "service": "MDA LMS Backend"}


@app.post("/admin/create-student")
def create_student(body: CreateStudentRequest, _=Depends(get_superadmin_user)):
    """Create a single student account. A student must be enrolled in at least one course."""
    if not emails.is_valid_email(body.email):
        raise HTTPException(status_code=400, detail=f"'{body.email}' is not a valid email address.")

    # Normalise the course list (accept course_ids or legacy course_id) — at least one is required.
    course_ids = list(dict.fromkeys((body.course_ids or []) + ([body.course_id] if body.course_id else [])))
    if not course_ids:
        raise HTTPException(status_code=400, detail="A student must be assigned to at least one course.")

    password = body.password or generate_password()

    user_id = None
    try:
        result = supabase.auth.admin.create_user({
            "email": body.email,
            "password": password,
            "email_confirm": True,
            "user_metadata": {
                "full_name": body.full_name,
                "role": "student"
            }
        })
        if not result or not getattr(result, "user", None):
            raise HTTPException(status_code=400, detail="User creation returned no user object.")
        user_id = result.user.id
    except HTTPException:
        raise
    except Exception as e:
        # The auth account may already exist from a previous attempt that got
        # this far but failed on the next step (e.g. the profile write below).
        # Recover it instead of dead-ending on "already registered" forever —
        # but don't touch its password yet, until we know it isn't blocked.
        if _is_duplicate_email_error(e):
            user_id = _find_auth_user_id_by_email(body.email)
        if not user_id:
            raise HTTPException(status_code=400, detail=f"Failed to create user: {str(e)}")

    # Never silently reactivate (or hand new working credentials to) a
    # blocked/suspended account just because this email was recovered or
    # re-submitted — abort entirely with nothing changed.
    if _existing_profile_status(user_id) == "suspended":
        raise HTTPException(
            status_code=409,
            detail="This email belongs to an account that is BLOCKED/SUSPENDED. Nothing was changed — no password reset, no enrollment, no email. Use Students → Activate first if you intended to unblock them."
        )

    # Recovered account (pre-existing auth user, new/blank profile): give it
    # the fresh password so the credentials shown below actually work.
    try:
        supabase.auth.admin.update_user_by_id(user_id, {"password": password})
    except Exception:
        pass

    update_data = {"full_name": body.full_name, "email": body.email, "role": "student", "status": "active"}
    if body.expiry_date:
        update_data["expiry_date"] = body.expiry_date

    try:
        supabase.table("profiles").upsert({"id": user_id, **update_data}).execute()
    except Exception as e:
        raise HTTPException(
            status_code=400,
            detail=f"User was created in auth but profile update failed: {str(e)}"
        )

    # Enrol into the chosen course(s) right away. Never break creation if this fails.
    for cid in course_ids:
        try:
            supabase.table("course_enrollments").insert({"course_id": cid, "student_id": user_id}).execute()
        except Exception as e:
            logger.error("Auto-enrol failed for %s into %s: %s", user_id, cid, e)

    # Welcome email with login details. Never let a mail failure break creation —
    # the admin still gets the credentials in the response to hand over manually.
    subject, html = emails.welcome_email(body.full_name, body.email, password, body.expiry_date)
    email_sent = emails.send_email(body.email, subject, html)

    return {
        "success": True,
        "user_id": user_id,
        "email": body.email,
        "password": password,
        "full_name": body.full_name,
        "email_sent": email_sent
    }


@app.post("/admin/bulk-create-students")
def bulk_create_students(body: BulkCreateRequest, _=Depends(get_superadmin_user)):
    """Bulk create student accounts from a list. All are enrolled into one required course."""
    if not body.course_id:
        raise HTTPException(status_code=400, detail="A course is required — every imported student must be enrolled in one.")

    created = []
    failed = []

    existing_usernames: set = set()

    for entry in body.students:
        if not emails.is_valid_email(entry.email):
            failed.append({
                "full_name": entry.full_name,
                "email": entry.email,
                "error": "Invalid email address"
            })
            continue

        password = generate_password()
        username = generate_username(entry.full_name, existing_usernames)
        existing_usernames.add(username)

        try:
            user_id = None
            try:
                result = supabase.auth.admin.create_user({
                    "email": entry.email,
                    "password": password,
                    "email_confirm": True,
                    "user_metadata": {
                        "full_name": entry.full_name,
                        "role": "student"
                    }
                })
                user_id = result.user.id
            except Exception as e:
                # Recover an auth account left over from a previous failed attempt
                # for this same email, instead of failing this row again.
                if _is_duplicate_email_error(e):
                    user_id = _find_auth_user_id_by_email(entry.email)
                if not user_id:
                    raise

            # Never silently reactivate (or hand new credentials to) a
            # blocked/suspended account just because its email showed up in
            # this import — skip the row entirely instead.
            if _existing_profile_status(user_id) == "suspended":
                raise Exception("This email belongs to a BLOCKED/SUSPENDED account — skipped, nothing changed. Use Students → Activate first if you intended to unblock them.")

            try:
                supabase.auth.admin.update_user_by_id(user_id, {"password": password})
            except Exception:
                pass

            update_data = {
                "id": user_id,
                "full_name": entry.full_name,
                "email": entry.email,
                "role": "student",
                "status": "active"
            }
            if body.expiry_date:
                update_data["expiry_date"] = body.expiry_date

            supabase.table("profiles").upsert(update_data).execute()

            if body.course_id:
                try:
                    supabase.table("course_enrollments").insert({"course_id": body.course_id, "student_id": user_id}).execute()
                except Exception as e:
                    logger.error("Auto-enrol failed for %s into %s: %s", user_id, body.course_id, e)

            subject, html = emails.welcome_email(entry.full_name, entry.email, password, body.expiry_date)
            email_sent = emails.send_email(entry.email, subject, html)

            created.append({
                "full_name": entry.full_name,
                "email": entry.email,
                "password": password,
                "user_id": user_id,
                "email_sent": email_sent
            })

        except Exception as e:
            failed.append({
                "full_name": entry.full_name,
                "email": entry.email,
                "error": str(e)
            })

    return {
        "success": True,
        "created_count": len(created),
        "failed_count": len(failed),
        "created": created,
        "failed": failed
    }


@app.patch("/admin/update-student/{user_id}")
def update_student(user_id: str, body: UpdateStudentRequest, _=Depends(get_superadmin_user)):
    """Update student profile — name, status, expiry date."""
    update_data = {}
    if body.full_name is not None:
        update_data["full_name"] = body.full_name
    if body.status is not None:
        if body.status not in ("active", "suspended"):
            raise HTTPException(status_code=400, detail="Status must be 'active' or 'suspended'.")
        update_data["status"] = body.status
    if body.expiry_date is not None:
        update_data["expiry_date"] = body.expiry_date if body.expiry_date != "" else None

    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update.")

    supabase.table("profiles").update(update_data).eq("id", user_id).execute()

    ban_warning = None
    if "status" in update_data:
        ban_warning = _sync_auth_ban(user_id, update_data["status"] == "suspended")

    resp = {"success": True, "updated": update_data}
    if ban_warning:
        resp["warning"] = (
            f"Blocked in the app, but could not also lock the login itself: {ban_warning}. "
            f"They are kept out of the LMS/admin app, but may still be able to sign in directly against "
            f"Supabase until this is retried."
        ) if update_data.get("status") == "suspended" else (
            f"Activated in the app, but could not lift the login-level lock: {ban_warning}."
        )
    return resp


@app.post("/admin/resync-suspension-bans")
def resync_suspension_bans(_=Depends(get_superadmin_user)):
    """One-off/occasional fix-up: apply the real Supabase Auth ban to every
    profile already marked suspended. Needed once after the ban-sync feature
    shipped — suspensions set before that only kept someone out of our own
    app/API and never actually locked their Supabase Auth sign-in. Safe to
    re-run any time; already-banned accounts are simply re-confirmed."""
    rows = supabase.table("profiles").select("id, full_name").eq("status", "suspended").execute().data or []
    failed = []
    synced = 0
    for r in rows:
        err = _sync_auth_ban(r["id"], True)
        if err:
            failed.append({"id": r["id"], "full_name": r.get("full_name"), "error": err})
        else:
            synced += 1
    return {"success": True, "total": len(rows), "synced": synced, "failed": failed}


class StaffRoleReq(BaseModel):
    job_title: Optional[str] = None


@app.post("/admin/set-staff-role/{user_id}")
def set_staff_role(user_id: str, body: StaffRoleReq, _=Depends(get_superadmin_user)):
    """Super-admin sets a staff member's descriptive role (job_title), e.g.
    "Biology & Physiology Teacher". Only applies to admin/superadmin accounts."""
    target = (supabase.table("profiles").select("id, role").eq("id", user_id).limit(1).execute().data or [])
    if not target:
        raise HTTPException(status_code=404, detail="Staff member not found.")
    if target[0].get("role") not in ("admin", "superadmin"):
        raise HTTPException(status_code=400, detail="Role can only be set on staff accounts.")
    jt = (body.job_title or "").strip()
    if len(jt) > 80:
        raise HTTPException(status_code=400, detail="Role is too long (max 80 characters).")
    supabase.table("profiles").update({"job_title": jt or None}).eq("id", user_id).execute()
    return {"success": True, "job_title": jt or None}


class StaffPhotoReq(BaseModel):
    image_base64: str


@app.post("/admin/set-staff-photo/{user_id}")
def set_staff_photo(user_id: str, body: StaffPhotoReq, _=Depends(get_superadmin_user)):
    """Super-admin uploads/replaces a staff member's profile photo — for staff who
    won't get around to doing it themselves. They can still change or remove it
    afterward from their own My Profile; this just sets a starting photo."""
    import re as _re
    import base64 as _b64
    import time as _time

    target = (supabase.table("profiles").select("id, role").eq("id", user_id).limit(1).execute().data or [])
    if not target:
        raise HTTPException(status_code=404, detail="Staff member not found.")
    if target[0].get("role") not in ("admin", "superadmin"):
        raise HTTPException(status_code=400, detail="A photo can only be set on a staff account.")

    raw = (body.image_base64 or "").strip()
    content_type, ext = "image/jpeg", "jpg"
    if raw.startswith("data:") and "," in raw:
        header, raw = raw.split(",", 1)
        m = _re.match(r"data:(image/[\w.+-]+);base64", header)
        if m:
            content_type = m.group(1).lower()
    ext_by_type = {"image/png": "png", "image/jpeg": "jpg", "image/jpg": "jpg", "image/webp": "webp", "image/gif": "gif"}
    if content_type not in ext_by_type:
        raise HTTPException(status_code=400, detail="Invalid image type. Use PNG, JPG, WEBP or GIF.")
    ext = ext_by_type[content_type]

    try:
        img_bytes = _b64.b64decode(raw)
    except Exception:
        raise HTTPException(status_code=400, detail="Could not read the uploaded image.")
    if not img_bytes:
        raise HTTPException(status_code=400, detail="The uploaded image is empty.")
    if len(img_bytes) > 500 * 1024:
        raise HTTPException(status_code=400, detail=f"Image is too large ({len(img_bytes) // 1024} KB). Maximum is 500 KB.")

    path = f"{user_id}/avatar.{ext}"
    try:
        try:
            supabase.storage.from_("avatars").remove([path])
        except Exception:
            pass
        supabase.storage.from_("avatars").upload(path, img_bytes, {"content-type": content_type})
    except Exception as e:
        logger.error("Staff photo upload failed for %s: %s", user_id, e)
        raise HTTPException(status_code=500, detail=f"Could not save the photo: {str(e)}")

    url = f"{SUPABASE_URL}/storage/v1/object/public/avatars/{path}?t={int(_time.time())}"
    supabase.table("profiles").update({"avatar_url": url}).eq("id", user_id).execute()
    return {"success": True, "avatar_url": url}


@app.delete("/admin/delete-student/{user_id}")
def delete_student(user_id: str, _=Depends(get_superadmin_user)):
    """Permanently delete a student account."""
    try:
        supabase.auth.admin.delete_user(user_id)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to delete user: {str(e)}")
    return {"success": True, "deleted_user_id": user_id}


@app.post("/admin/reset-password/{user_id}")
def reset_password(user_id: str, _=Depends(get_superadmin_user)):
    """Generate a new password, apply it, AND email it to the user. Also returns it
    to the admin so they can pass it on if the email doesn't arrive."""
    new_password = generate_password()
    try:
        supabase.auth.admin.update_user_by_id(user_id, {"password": new_password})
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to reset password: {str(e)}")

    # Email the user their new password (best-effort — never fails the reset).
    emailed = False
    try:
        p = (supabase.table("profiles").select("full_name, email, role")
             .eq("id", user_id).limit(1).execute().data or [{}])[0]
        to = p.get("email")
        if to and emails.is_valid_email(to):
            login_url = emails.ADMIN_URL if p.get("role") in ("admin", "superadmin") else emails.STUDENT_URL
            subject, html = emails.password_reset_email(p.get("full_name"), to, new_password, login_url)
            emailed = emails.send_email(to, subject, html)
    except Exception as e:
        logger.error("Password-reset email failed for %s: %s", user_id, e)

    return {"success": True, "new_password": new_password, "emailed": emailed}


@app.get("/admin/auth-email/{user_id}")
def get_auth_email(user_id: str, _=Depends(get_superadmin_user)):
    """The real sign-in email for a user, straight from auth (source of truth).
    Lets a super-admin see exactly which email a colleague must log in with."""
    try:
        res = supabase.auth.admin.get_user_by_id(user_id)
        u = getattr(res, "user", None)
        return {"email": getattr(u, "email", None) if u else None}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Could not read the account: {str(e)}")


class UpdateUserEmailReq(BaseModel):
    email: str
    full_name: Optional[str] = None


@app.post("/admin/update-user-email/{user_id}")
def update_user_email(user_id: str, body: UpdateUserEmailReq, _=Depends(get_superadmin_user)):
    """Super-admin changes a user's LOGIN email (auth) — and keeps profiles.email in
    sync. Works for admins and students. The email is auto-confirmed so they can log
    in immediately with the new address."""
    new_email = (body.email or "").strip().lower()
    if not emails.is_valid_email(new_email):
        raise HTTPException(status_code=400, detail="That doesn't look like a valid email address.")
    try:
        supabase.auth.admin.update_user_by_id(user_id, {"email": new_email, "email_confirm": True})
    except Exception as e:
        msg = str(e)
        if "already" in msg.lower() or "registered" in msg.lower() or "duplicate" in msg.lower():
            raise HTTPException(status_code=400, detail="That email is already used by another account.")
        raise HTTPException(status_code=400, detail=f"Could not update the login email: {msg}")

    patch = {"email": new_email}
    if body.full_name is not None and body.full_name.strip():
        patch["full_name"] = body.full_name.strip()
    warning = None
    try:
        supabase.table("profiles").update(patch).eq("id", user_id).execute()
    except Exception as e:
        logger.error("profiles email sync failed for %s: %s", user_id, e)
        warning = "Login email updated, but the profile copy didn't sync."

    # Notify the user at their NEW address that their login email changed.
    emailed = False
    try:
        role = None
        prof = (supabase.table("profiles").select("full_name, role").eq("id", user_id).limit(1).execute().data or [{}])[0]
        role = prof.get("role")
        login_url = emails.ADMIN_URL if role in ("admin", "superadmin") else emails.STUDENT_URL
        subject, html = emails.email_changed_email(patch.get("full_name") or prof.get("full_name"), new_email, login_url)
        emailed = emails.send_email(new_email, subject, html)
    except Exception as e:
        logger.error("Email-changed notification failed for %s: %s", user_id, e)

    out = {"success": True, "email": new_email, "emailed": emailed}
    if warning:
        out["warning"] = warning
    return out


# ── EMAIL NOTIFICATIONS (Phase 2) ────────────────────────────

def _active_subscribed_students(pref_column: str, course_id: str = None):
    """Active, non-expired students opted in to `pref_column`, with a valid email.
    If course_id is given, restrict to students enrolled in that course."""
    today = date.today().isoformat()
    enrolled_ids = None
    if course_id:
        er = supabase.table("course_enrollments").select("student_id").eq("course_id", course_id).execute().data or []
        enrolled_ids = {e["student_id"] for e in er}
        if not enrolled_ids:
            return []
    rows = (supabase.table("profiles")
            .select("id, full_name, email, status, expiry_date")
            .eq("role", "student").eq("status", "active").eq(pref_column, True)
            .execute().data or [])
    out = []
    for r in rows:
        if enrolled_ids is not None and r.get("id") not in enrolled_ids:
            continue  # not in the targeted course
        exp = r.get("expiry_date")
        if exp and exp < today:
            continue  # expired → suppress
        if r.get("email"):
            out.append(r)
    return out


@app.post("/student/notification-prefs")
def set_notification_prefs(body: NotifPrefsRequest, authorization: str = Header(...)):
    """A student updates their own email-notification toggles."""
    user = _require_active_student(authorization)
    supabase.table("profiles").update({
        "notify_announcements": body.notify_announcements,
        "notify_schedule": body.notify_schedule,
    }).eq("id", user.id).execute()
    return {"success": True}


@app.post("/admin/notify/announcement")
def notify_announcement(body: NotifyAnnouncementRequest, _=Depends(get_admin_user)):
    """Email subscribed students that a new announcement was posted."""
    students = _active_subscribed_students("notify_announcements", body.course_id)
    messages = []
    for s in students:
        subject, html = emails.announcement_email(s.get("full_name"), body.title, body.body)
        messages.append({"to": s["email"], "subject": subject, "html": html})
    sent = emails.send_batch(messages)
    return {"success": True, "recipients": len(students), "sent": sent}


@app.post("/admin/notify/schedule")
def notify_schedule(body: NotifyScheduleRequest, _=Depends(get_admin_user)):
    """Email subscribed students that a new session was scheduled."""
    students = _active_subscribed_students("notify_schedule", body.course_id)
    messages = []
    for s in students:
        subject, html = emails.schedule_email(s.get("full_name"), body.topic, body.entry_date,
                                               body.subject_name, body.details)
        messages.append({"to": s["email"], "subject": subject, "html": html})
    sent = emails.send_batch(messages)
    return {"success": True, "recipients": len(students), "sent": sent}


class FeedbackNotifyReq(BaseModel):
    note_id: str


@app.post("/admin/notify/feedback")
def notify_feedback(body: FeedbackNotifyReq, _=Depends(get_admin_user)):
    """Email a student the feedback a teacher has just written for them.

    The entry itself is already saved by the client — this only delivers it.
    A failure here must never look like the feedback wasn't recorded, so we
    always return 200 with `emailed` telling the caller what happened.
    """
    from datetime import datetime, timezone
    rows = (supabase.table("student_notes")
            .select("id, student_id, course_id, body, visible_to_student, author_name, emailed_at")
            .eq("id", body.note_id).limit(1).execute().data or [])
    if not rows:
        raise HTTPException(status_code=404, detail="Feedback entry not found")
    note = rows[0]

    if not note.get("visible_to_student"):
        return {"success": True, "emailed": False, "reason": "Internal note — not sent to the student."}
    if note.get("emailed_at"):
        return {"success": True, "emailed": False, "reason": "Already emailed."}

    prof = (supabase.table("profiles").select("full_name, email, status")
            .eq("id", note["student_id"]).limit(1).execute().data or [])
    if not prof:
        raise HTTPException(status_code=404, detail="Student not found")
    student = prof[0]
    if not student.get("email"):
        return {"success": True, "emailed": False, "reason": "No email address on file for this student."}
    if student.get("status") == "suspended":
        return {"success": True, "emailed": False, "reason": "Student account is blocked — no email sent."}

    course_name = None
    if note.get("course_id"):
        c = (supabase.table("courses").select("name").eq("id", note["course_id"]).limit(1).execute().data or [])
        if c:
            course_name = c[0].get("name")

    subject, html = emails.teacher_feedback_email(
        student.get("full_name"), note.get("author_name"), note.get("body"), course_name
    )
    ok = emails.send_email(student["email"], subject, html)
    if ok:
        # Stamped so a later correction to the wording doesn't re-send the email.
        supabase.table("student_notes").update(
            {"emailed_at": datetime.now(timezone.utc).isoformat()}
        ).eq("id", note["id"]).execute()

    return {
        "success": True,
        "emailed": bool(ok),
        "to": student["email"],
        "reason": None if ok else "The email could not be sent — the feedback is still saved in the portal.",
    }


class FeedbackReplyReq(BaseModel):
    note_id: str
    body: str


def _feedback_thread_context(note_id: str):
    """Load the note + student + course name for a reply. Shared by both directions."""
    rows = (supabase.table("student_notes")
            .select("id, student_id, course_id, body, visible_to_student, author_id, author_name")
            .eq("id", note_id).limit(1).execute().data or [])
    if not rows:
        raise HTTPException(status_code=404, detail="Feedback entry not found.")
    note = rows[0]
    course_name = None
    if note.get("course_id"):
        c = (supabase.table("courses").select("name").eq("id", note["course_id"]).limit(1).execute().data or [])
        if c:
            course_name = c[0].get("name")
    return note, course_name


@app.post("/student/feedback-reply")
def student_feedback_reply(body: FeedbackReplyReq, authorization: str = Header(...)):
    """A student replies to a piece of feedback. Saved here (service role, RLS-safe)
    and the teacher who wrote it is emailed so they don't have to check the portal."""
    user = _require_active_student(authorization)
    text = (body.body or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Your reply can't be empty.")
    if len(text) > 5000:
        raise HTTPException(status_code=400, detail="Your reply is too long.")

    note, course_name = _feedback_thread_context(body.note_id)
    # Only on your own, still-shared feedback.
    if note["student_id"] != user.id or not note.get("visible_to_student"):
        raise HTTPException(status_code=403, detail="This isn't your feedback.")

    prof = (supabase.table("profiles").select("full_name").eq("id", user.id).limit(1).execute().data or [{}])[0]
    student_name = prof.get("full_name") or "A student"

    try:
        supabase.table("student_note_replies").insert({
            "note_id": note["id"], "author_role": "student",
            "author_id": user.id, "author_name": student_name, "body": text,
        }).execute()
    except Exception as e:
        logger.error("Feedback reply insert failed: %s", e)
        raise HTTPException(status_code=500, detail=f"Could not save your reply: {str(e)}")

    # Email the teacher who wrote the feedback (best-effort; never fails the reply).
    emailed = False
    try:
        if note.get("author_id"):
            teacher = (supabase.table("profiles").select("full_name, email")
                       .eq("id", note["author_id"]).limit(1).execute().data or [])
            if teacher and teacher[0].get("email") and emails.is_valid_email(teacher[0]["email"]):
                subject, html = emails.feedback_reply_to_staff_email(
                    teacher[0].get("full_name"), student_name, note.get("body"), text, course_name
                )
                emailed = emails.send_email(teacher[0]["email"], subject, html)
    except Exception as e:
        logger.error("Feedback reply notification failed: %s", e)

    return {"success": True, "emailed": emailed}


class AdminFeedbackReplyReq(BaseModel):
    reply_id: str


@app.post("/admin/notify/feedback-reply")
def notify_feedback_reply(body: AdminFeedbackReplyReq, _=Depends(get_admin_user)):
    """A teacher replied in the thread from admin (row already inserted by the
    client). Email the student so they see it. Always 200 with `emailed`."""
    rows = (supabase.table("student_note_replies")
            .select("id, note_id, author_role, author_name, body")
            .eq("id", body.reply_id).limit(1).execute().data or [])
    if not rows:
        raise HTTPException(status_code=404, detail="Reply not found.")
    reply = rows[0]
    if reply.get("author_role") != "staff":
        return {"success": True, "emailed": False, "reason": "Not a staff reply."}

    note, course_name = _feedback_thread_context(reply["note_id"])
    student = (supabase.table("profiles").select("full_name, email, status")
               .eq("id", note["student_id"]).limit(1).execute().data or [])
    if not student:
        raise HTTPException(status_code=404, detail="Student not found.")
    s = student[0]
    if not s.get("email"):
        return {"success": True, "emailed": False, "reason": "No email on file for this student."}
    if s.get("status") == "suspended":
        return {"success": True, "emailed": False, "reason": "Student account is blocked."}

    subject, html = emails.feedback_reply_to_student_email(
        s.get("full_name"), reply.get("author_name"), reply.get("body"), course_name
    )
    ok = emails.send_email(s["email"], subject, html)
    return {"success": True, "emailed": bool(ok), "to": s["email"]}


# ── PASSWORD RESET (self-service) ────────────────────────────

def _extract_action_link(res):
    """Pull the action_link out of a generate_link response (shape varies by version)."""
    props = getattr(res, "properties", None)
    if props is not None:
        link = getattr(props, "action_link", None)
        if link:
            return link
        if isinstance(props, dict):
            return props.get("action_link")
    if isinstance(res, dict):
        return (res.get("properties") or {}).get("action_link")
    return getattr(res, "action_link", None)


@app.post("/student/request-reset")
def request_reset(body: RequestResetRequest):
    """Public: email a password-reset link. Always returns success (no account enumeration)."""
    email = (body.email or "").strip()
    if emails.is_valid_email(email):
        try:
            prof = (supabase.table("profiles").select("id, full_name, role, status")
                    .eq("email", email).limit(1).execute().data)
            if prof and prof[0].get("role") == "student" and prof[0].get("status") == "active":
                link_res = supabase.auth.admin.generate_link({
                    "type": "recovery",
                    "email": email,
                    "options": {"redirect_to": emails.RESET_URL},
                })
                action_link = _extract_action_link(link_res)
                if action_link:
                    subject, html = emails.reset_link_email(prof[0].get("full_name"), action_link)
                    emails.send_email(email, subject, html)
        except Exception as e:
            logger.error("request-reset failed for %s: %s", email, e)
    # Always the same response so callers can't probe which emails exist.
    return {"success": True}


# ── SCHEDULED REMINDERS (daily cron) ─────────────────────────

def _to_date(val):
    if not val:
        return None
    try:
        return date.fromisoformat(str(val)[:10])
    except Exception:
        return None


def _fetch_all(table: str, columns: str, build=None, page_size: int = 1000):
    """Select() with no .range() is silently capped at PostgREST's default
    max-rows (1000 on Supabase), so any table that grows past that loses its
    oldest/newest rows depending on ordering. Page through explicitly so
    callers always see the full table regardless of its size.

    `build`, if given, is applied to the query before `.range()` is added —
    e.g. `lambda q: q.eq("exam_id", exam_id).order("order_index")` — so this
    also covers filtered/ordered reads, not just whole-table scans."""
    rows = []
    start = 0
    while True:
        q = supabase.table(table).select(columns)
        if build:
            q = build(q)
        batch = q.range(start, start + page_size - 1).execute().data or []
        rows.extend(batch)
        if len(batch) < page_size:
            break
        start += page_size
    return rows


def _escalate_overdue_messages():
    """Student-initiated messages (student_notes.initiated_by='student') with no
    staff reply after 4 days get reassigned to the messages owner
    (app_settings.messages_owner_id), so nothing sits unanswered indefinitely.
    Returns the number reassigned."""
    from datetime import datetime, timezone

    owner_row = supabase.table("app_settings").select("value").eq("key", "messages_owner_id").execute().data
    owner_id = owner_row[0]["value"] if owner_row else None
    if not owner_id:
        return 0
    owner_prof = supabase.table("profiles").select("full_name").eq("id", owner_id).single().execute().data
    owner_name = (owner_prof or {}).get("full_name")

    cutoff = (datetime.now(timezone.utc) - timedelta(days=4)).isoformat()
    candidates = (supabase.table("student_notes")
                  .select("id, staff_id")
                  .eq("initiated_by", "student")
                  .lte("created_at", cutoff)
                  .neq("staff_id", owner_id)
                  .execute().data or [])
    if not candidates:
        return 0

    note_ids = [c["id"] for c in candidates]
    replied = (supabase.table("student_note_replies")
               .select("note_id")
               .eq("author_role", "staff")
               .in_("note_id", note_ids)
               .execute().data or [])
    replied_ids = {r["note_id"] for r in replied}

    to_escalate = [c["id"] for c in candidates if c["id"] not in replied_ids]
    if not to_escalate:
        return 0

    supabase.table("student_notes").update(
        {"staff_id": owner_id, "staff_name": owner_name}
    ).in_("id", to_escalate).execute()
    return len(to_escalate)


# Auto-cleanup window: announcements and past calendar events are hard-deleted
# once they are this many days old, so the dashboard never accumulates forever.
PURGE_DAYS = 21


def _purge_old_announcements():
    """Hard-delete announcements posted more than PURGE_DAYS ago."""
    cutoff = (date.today() - timedelta(days=PURGE_DAYS)).isoformat()
    try:
        res = supabase.table("announcements").delete().lt("posted_at", cutoff).execute()
        return len(res.data or [])
    except Exception as e:
        logger.error("Announcement purge failed: %s", e)
        return 0


def _purge_old_schedule():
    """Hard-delete calendar entries whose date passed more than PURGE_DAYS ago."""
    cutoff = (date.today() - timedelta(days=PURGE_DAYS)).isoformat()
    try:
        res = supabase.table("schedule_entries").delete().lt("entry_date", cutoff).execute()
        return len(res.data or [])
    except Exception as e:
        logger.error("Schedule purge failed: %s", e)
        return 0


def _run_daily_reminders(force=False):
    """Inactivity (7/15/30d) + one-time expiry (<=7d) + weekly attendance/grade warnings.
    Idempotent via email_log. force=True re-processes attendance/grade warnings even if
    already sent this week (used by the manual 'Run warnings now' trigger)."""
    today = date.today()
    today_iso = today.isoformat()

    students_active = (supabase.table("profiles")
                .select("id, full_name, email, status, expiry_date, created_at")
                .eq("role", "student").eq("status", "active").execute().data or [])
    students_active = [s for s in students_active if s.get("email")]
    # Inactivity/expiry nudges skip accounts already past expiry; attendance/grade
    # warnings (below) use students_active so end-of-term students still get warned + recorded.
    students = [s for s in students_active
                if not (s.get("expiry_date") and s["expiry_date"] < today_iso)]
    sid_set = {s["id"] for s in students}

    # Last activity per student (most recent login session).
    sessions = supabase.table("login_sessions").select("student_id, started_at").execute().data or []
    last_act = {}
    for ses in sessions:
        sid = ses.get("student_id")
        if sid not in sid_set:
            continue
        d = _to_date(ses.get("started_at"))
        if d and (sid not in last_act or d > last_act[sid]):
            last_act[sid] = d

    logs = _fetch_all("email_log", "user_id, type, ref_date")
    sent_keys = {(l["user_id"], l["type"], l.get("ref_date")) for l in logs}

    inactivity_sent = 0
    expiry_sent = 0
    new_logs = []
    warning_rows = []   # permanent audit records for the admin (student_warnings)

    for s in students:
        sid, email, name = s["id"], s["email"], s.get("full_name")

        # Inactivity — anchor on last login, else account creation.
        anchor = last_act.get(sid) or _to_date(s.get("created_at")) or today
        days = (today - anchor).days
        anchor_iso = anchor.isoformat()
        for t in (30, 15, 7):           # only the highest threshold reached is considered
            if days >= t:
                if (sid, f"inactive_{t}", anchor_iso) not in sent_keys:
                    subject, html = emails.inactivity_email(name, email, days)
                    if emails.send_email(email, subject, html):
                        inactivity_sent += 1
                    new_logs.append({"user_id": sid, "type": f"inactive_{t}", "ref_date": anchor_iso})
                    sent_keys.add((sid, f"inactive_{t}", anchor_iso))
                break

        # Expiry — one reminder when within a week of expiring.
        exp = s.get("expiry_date")
        ed = _to_date(exp)
        if ed:
            dte = (ed - today).days
            if 0 <= dte <= 7 and (sid, "expiry_7", exp) not in sent_keys:
                subject, html = emails.expiry_email(name, email, exp, dte)
                if emails.send_email(email, subject, html):
                    expiry_sent += 1
                new_logs.append({"user_id": sid, "type": "expiry_7", "ref_date": exp})
                sent_keys.add((sid, "expiry_7", exp))

    # ── Weekly attendance summary (deduped to once per calendar week — NOT a daily alert) ──
    # Every student with any class history this week gets one calm digest of lessons
    # attended/missed across their courses. Courses below the required % are still flagged
    # within it and logged to student_warnings for the office, but the email itself is a
    # routine summary, not a per-incident warning.
    attendance_sent = 0
    try:
        amin_row = supabase.table("app_settings").select("value").eq("key", "attendance_min").limit(1).execute().data
        attendance_min = float(amin_row[0]["value"]) if (amin_row and amin_row[0].get("value")) else 80.0
    except Exception:
        attendance_min = 80.0
    week_start = (today - timedelta(days=today.weekday())).isoformat()   # Monday of this week
    try:
        # _fetch_all, not .select().execute() — a plain select with no .range() is
        # silently capped at PostgREST's default 1000 rows. attendance is one row
        # per (session x student), so any course with real history blows past that
        # easily; a truncated read here makes present_ct undercount students whose
        # rows fell outside the first 1000, sending them a false "missed lessons"
        # email even though every session is marked present in the admin UI (which
        # queries attendance scoped to one course page, well under the cap).
        # attendance_tracked=false enrollments are access-only (e.g. cross-enrolled
        # just to watch another branch's recordings) — they must not show up in
        # that course's attendance roster/seeding (admin side) or trigger this
        # "you missed classes" email for a course the student never attends.
        enrolls = [e for e in _fetch_all("course_enrollments", "student_id, course_id, attendance_tracked")
                   if e.get("attendance_tracked") is not False]
        sessions_all = _fetch_all("class_sessions", "id, course_id")
        session_course = {se["id"]: se["course_id"] for se in sessions_all}
        sessions_by_course = {}
        for se in sessions_all:
            sessions_by_course.setdefault(se["course_id"], []).append(se["id"])
        att_all = _fetch_all("attendance", "session_id, student_id, present")
        present_ct = {}
        for a in att_all:
            if not a.get("present"):
                continue
            cid = session_course.get(a["session_id"])
            if cid:
                present_ct[(a["student_id"], cid)] = present_ct.get((a["student_id"], cid), 0) + 1
        course_names = {c["id"]: c["name"] for c in _fetch_all("courses", "id, name")}
        enroll_by_student = {}
        for e in enrolls:
            enroll_by_student.setdefault(e["student_id"], set()).add(e["course_id"])

        for s in students_active:
            sid, email, name = s["id"], s["email"], s.get("full_name")
            summary = []   # (course_id, course_name, attended, missed, total, pct, is_low)
            for cid in enroll_by_student.get(sid, ()):
                total = len(sessions_by_course.get(cid, []))
                if total == 0:
                    continue   # nothing held yet for this course — nothing to report
                present = present_ct.get((sid, cid), 0)
                pct = round(present / total * 100)
                summary.append((cid, course_names.get(cid, "your course"), present, total - present, total, pct, pct < attendance_min))
            if not summary:
                continue   # no class history at all yet — skip, nothing to summarize

            # Email at most once per week (email_log); build the audit record every time
            # (the insert de-dups per week, so records self-heal without ever duplicating).
            subject = "Your weekly attendance summary"
            already = (sid, "attendance_weekly", week_start) in sent_keys
            delivered = already
            if not already:
                subject, html = emails.attendance_weekly_email(
                    name, email,
                    [(cn, att, miss, tot, pc) for (_, cn, att, miss, tot, pc, _) in summary],
                    attendance_min,
                )
                delivered = emails.send_email(email, subject, html)
                if delivered:
                    attendance_sent += 1
                new_logs.append({"user_id": sid, "type": "attendance_weekly", "ref_date": week_start})
                sent_keys.add((sid, "attendance_weekly", week_start))
            for (cid, cn, att, miss, tot, pc, is_low) in summary:
                if not is_low:
                    continue
                warning_rows.append({
                    "student_id": sid, "student_name": name, "type": "attendance_low",
                    "course_id": cid, "course_name": cn,
                    "detail": f"Attendance {pc}% ({att} of {tot} classes) — below the required {int(attendance_min)}%",
                    "channel": "email", "email_to": email, "subject": subject, "delivered": bool(delivered),
                })
    except Exception as e:
        logger.error("Attendance summary failed: %s", e)

    # ── Low overall grade (weekly, deduped) ──
    grade_sent = 0
    grade_error = None
    try:
        gs_rows = supabase.table("app_settings").select("key, value").in_("key", ["grade_pass_min", "grade_quizzes_weight", "grade_bonus_cap"]).execute().data or []
        gsd = {r["key"]: r["value"] for r in gs_rows}
        grade_pass_min = float(gsd.get("grade_pass_min") or 60)
        quiz_weight = float(gsd.get("grade_quizzes_weight") or 10)
        bonus_cap = float(gsd.get("grade_bonus_cap") or 10)

        enrolls_g = _fetch_all("course_enrollments", "student_id, course_id")
        enroll_by_student_g = {}
        for e in enrolls_g:
            enroll_by_student_g.setdefault(e["student_id"], set()).add(e["course_id"])
        cnames = {c["id"]: c["name"] for c in (supabase.table("courses").select("id, name").execute().data or [])}

        ec = supabase.table("exam_courses").select("exam_id, course_id").execute().data or []
        exam_ids = list({r["exam_id"] for r in ec})
        exams_by_id = {}
        if exam_ids:
            for ex in (supabase.table("exams").select("id, weight_percent, is_visible").in_("id", exam_ids).execute().data or []):
                exams_by_id[ex["id"]] = ex
        exams_by_course = {}
        for r in ec:
            ex = exams_by_id.get(r["exam_id"])
            if ex and ex.get("is_visible") is not False:   # match the portal: null/true both count
                exams_by_course.setdefault(r["course_id"], []).append((r["exam_id"], float(ex.get("weight_percent") or 0)))
        # Same truncation risk as attendance above: one row per student per
        # exam/oral, easily past 1000 for a real school — _fetch_all, not a
        # plain select, or some students' real scores silently drop out and
        # they get a false "low grades" email.
        exam_score = {}
        for a in _fetch_all("exam_attempts", "exam_id, student_id, score"):
            if a.get("score") is not None:
                exam_score[(a["student_id"], a["exam_id"])] = float(a["score"])

        orals_by_course = {}
        for o in _fetch_all("oral_presentations", "id, course_id, weight_percent"):
            orals_by_course.setdefault(o["course_id"], []).append((o["id"], float(o.get("weight_percent") or 0)))
        oral_score = {}
        for g in _fetch_all("oral_grades", "oral_presentation_id, student_id, score"):
            if g.get("score") is not None:
                oral_score[(g["student_id"], g["oral_presentation_id"])] = float(g["score"])

        adj_by = {(r["course_id"], r["student_id"]): float(r.get("adjustment") or 0)
                  for r in (supabase.table("course_grade_adjustments").select("course_id, student_id, adjustment").execute().data or [])}

        cs_rows = supabase.table("course_subjects").select("course_id, room_id").execute().data or []
        rooms_by_course = {}
        for r in cs_rows:
            rooms_by_course.setdefault(r["course_id"], []).append(r["room_id"])
        all_room_ids = list({r["room_id"] for r in cs_rows})
        quizzes_by_room = {}
        if all_room_ids:
            for q in (supabase.table("quizzes").select("id, room_id, is_visible").in_("room_id", all_room_ids).execute().data or []):
                if q.get("is_visible", True):
                    quizzes_by_room.setdefault(q["room_id"], []).append(q["id"])
        quizzes_by_course = {}
        for cid2, rids in rooms_by_course.items():
            qs = [qid for rid in rids for qid in quizzes_by_room.get(rid, [])]
            if qs:
                quizzes_by_course[cid2] = qs
        passed_by = {}
        for a in _fetch_all("quiz_attempts", "quiz_id, student_id, passed"):
            if a.get("passed"):   # per-quiz pass_threshold, stored at submit time
                passed_by.setdefault(a["student_id"], set()).add(a["quiz_id"])

        for s in students_active:
            sid, email, name = s["id"], s["email"], s.get("full_name")
            low_g = []
            for cid in enroll_by_student_g.get(sid, ()):
                earned = 0.0; wsum = 0.0
                for (exid, w) in exams_by_course.get(cid, []):
                    sc = exam_score.get((sid, exid))
                    if sc is not None:
                        earned += sc * w; wsum += w
                for (oid, w) in orals_by_course.get(cid, []):
                    sc = oral_score.get((sid, oid))
                    if sc is not None:
                        earned += sc * w; wsum += w
                cq = quizzes_by_course.get(cid, [])
                if cq and quiz_weight > 0 and all(q in passed_by.get(sid, set()) for q in cq):
                    earned += 100 * quiz_weight; wsum += quiz_weight
                if wsum <= 0:
                    continue
                net = earned / wsum
                a = max(-bonus_cap, min(bonus_cap, adj_by.get((cid, sid), 0.0)))
                overall = max(0.0, min(100.0, net + a))
                if overall < grade_pass_min:
                    low_g.append((cid, cnames.get(cid, "your course"), round(overall)))
            if low_g:
                subject = "Grade reminder — your overall grade is below the required minimum"
                already = (sid, "grade_low", week_start) in sent_keys
                delivered = already
                if not already:
                    subject, html = emails.grade_low_email(name, email, [(cn, pc) for (_, cn, pc) in low_g], grade_pass_min)
                    delivered = emails.send_email(email, subject, html)
                    if delivered:
                        grade_sent += 1
                    new_logs.append({"user_id": sid, "type": "grade_low", "ref_date": week_start})
                    sent_keys.add((sid, "grade_low", week_start))
                for (cid, cn, pc) in low_g:
                    warning_rows.append({
                        "student_id": sid, "student_name": name, "type": "grade_low",
                        "course_id": cid, "course_name": cn,
                        "detail": f"Overall grade {pc}% — below the required {int(grade_pass_min)}%",
                        "channel": "email", "email_to": email, "subject": subject, "delivered": bool(delivered),
                    })
    except Exception as e:
        grade_error = str(e)
        logger.error("Grade reminders failed: %s", e)

    warnings_recorded = 0
    warnings_error = None
    if warning_rows:
        try:
            # Idempotent: only insert records that don't already exist this week for the
            # same student/type/course. Records are permanent; this just avoids duplicates
            # while letting a missing record regenerate.
            existing = supabase.table("student_warnings").select("student_id, type, course_id") \
                .gte("created_at", week_start + "T00:00:00").execute().data or []
            seen = {(e.get("student_id"), e.get("type"), e.get("course_id")) for e in existing}
            fresh = [w for w in warning_rows if (w.get("student_id"), w.get("type"), w.get("course_id")) not in seen]
            if fresh:
                supabase.table("student_warnings").insert(fresh).execute()
                warnings_recorded = len(fresh)
        except Exception as e:
            warnings_error = str(e)
            logger.error("Failed to record student_warnings: %s", e)

    if new_logs:
        try:
            supabase.table("email_log").insert(new_logs).execute()
        except Exception as e:
            logger.error("Failed to record email_log: %s", e)

    messages_escalated = 0
    messages_escalate_error = None
    try:
        messages_escalated = _escalate_overdue_messages()
    except Exception as e:
        messages_escalate_error = str(e)
        logger.error("Message escalation failed: %s", e)

    return {"success": True, "candidates": len(students), "active_students": len(students_active),
            "inactivity_sent": inactivity_sent, "expiry_sent": expiry_sent,
            "attendance_sent": attendance_sent, "grade_sent": grade_sent,
            "messages_escalated": messages_escalated, "messages_escalate_error": messages_escalate_error,
            "warnings_built": len(warning_rows), "warnings_recorded": warnings_recorded,
            "warnings_error": warnings_error, "grade_error": grade_error}


class RunRemindersReq(BaseModel):
    force: Optional[bool] = False


@app.post("/admin/run-reminders")
def admin_run_reminders(body: RunRemindersReq, _=Depends(get_superadmin_user)):
    """Manual 'Run warnings now' — runs the daily reminders/warnings immediately.
    force=True re-processes attendance/grade warnings even if already sent this week."""
    return _run_daily_reminders(force=bool(body.force))


@app.post("/cron/daily-emails")
def cron_daily_emails(request: Request):
    """Triggered once a day by an external cron. Protected by CRON_SECRET."""
    provided = request.headers.get("x-cron-key") or request.query_params.get("key")
    if not CRON_SECRET or provided != CRON_SECRET:
        raise HTTPException(status_code=401, detail="Unauthorized")
    result = _run_daily_reminders()
    result["announcements_purged"] = _purge_old_announcements()
    result["schedule_purged"] = _purge_old_schedule()
    return result


# ── SUBTITLES (auto EN/HE/FR captions for every recording) ───

@app.post("/webhooks/recording-subtitles")
async def webhook_recording_subtitles(request: Request, background_tasks: BackgroundTasks):
    """Fired by a Supabase Database Webhook on recordings INSERT/UPDATE (see
    migrations/recording_subtitles.sql) — this is the ONLY trigger for subtitle
    generation, so it covers a recording created from either admin page, or even
    a row inserted straight into Supabase, with nothing for admin to click."""
    provided = request.headers.get("x-webhook-key") or request.query_params.get("key")
    if not SUBTITLES_WEBHOOK_SECRET or provided != SUBTITLES_WEBHOOK_SECRET:
        raise HTTPException(status_code=401, detail="Unauthorized")

    payload = await request.json()
    record = payload.get("record") or {}
    old_record = payload.get("old_record") or {}
    recording_id, aws_url = record.get("id"), record.get("aws_url")
    if not recording_id or not aws_url:
        return {"queued": False}
    if payload.get("type") == "UPDATE" and old_record.get("aws_url") == aws_url:
        return {"queued": False}   # only the video itself changing is worth regenerating for

    background_tasks.add_task(subtitles.generate_subtitles_for_recording, supabase, recording_id, aws_url)
    return {"queued": True}


@app.post("/cron/retry-subtitles")
def cron_retry_subtitles(request: Request, background_tasks: BackgroundTasks):
    """Safety net for the webhook above: re-triggers any recording_subtitles
    row still stuck in 'processing' after 30+ minutes, most likely because a
    server restart dropped the background task mid-job. Protected by CRON_SECRET."""
    provided = request.headers.get("x-cron-key") or request.query_params.get("key")
    if not CRON_SECRET or provided != CRON_SECRET:
        raise HTTPException(status_code=401, detail="Unauthorized")

    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
    stuck = (supabase.table("recording_subtitles").select("recording_id, source_aws_url")
             .eq("status", "processing").lt("updated_at", cutoff).execute().data or [])
    retried = set()
    for row in stuck:
        rid = row["recording_id"]
        if rid in retried or not row.get("source_aws_url"):
            continue
        retried.add(rid)
        background_tasks.add_task(subtitles.generate_subtitles_for_recording, supabase, rid, row["source_aws_url"], True)
    return {"retried": len(retried)}


# ── ADMIN / SUPERADMIN MANAGEMENT (superadmin only) ──────────

@app.post("/admin/create-admin")
def create_admin(body: CreateAdminRequest, _=Depends(get_superadmin_user)):
    """Create an admin (teacher) or superadmin account. Superadmin only."""
    role = body.role if body.role in ("admin", "superadmin") else "admin"
    password = generate_password()

    user_id = None
    try:
        result = supabase.auth.admin.create_user({
            "email": body.email,
            "password": password,
            "email_confirm": True,
            "user_metadata": {"full_name": body.full_name, "role": role}
        })
        if not result or not getattr(result, "user", None):
            raise HTTPException(status_code=400, detail="User creation returned no user object.")
        user_id = result.user.id
    except HTTPException:
        raise
    except Exception as e:
        if _is_duplicate_email_error(e):
            user_id = _find_auth_user_id_by_email(body.email)
        if not user_id:
            raise HTTPException(status_code=400, detail=f"Failed to create user: {str(e)}")

    if _existing_profile_status(user_id) == "suspended":
        raise HTTPException(
            status_code=409,
            detail="This email belongs to an account that is BLOCKED/SUSPENDED. Nothing was changed — no password reset, no email. Use Admins → Activate first if you intended to unblock them."
        )

    try:
        supabase.auth.admin.update_user_by_id(user_id, {"password": password})
    except Exception:
        pass

    try:
        supabase.table("profiles").upsert({
            "id": user_id, "full_name": body.full_name, "email": body.email, "role": role, "status": "active"
        }).execute()
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"User created but profile update failed: {str(e)}")

    return {
        "success": True,
        "user_id": user_id,
        "email": body.email,
        "password": password,
        "full_name": body.full_name,
        "role": role
    }


@app.delete("/admin/delete-admin/{user_id}")
def delete_admin(user_id: str, _=Depends(get_superadmin_user)):
    """Delete an admin/superadmin account. Superadmin only."""
    try:
        supabase.auth.admin.delete_user(user_id)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to delete user: {str(e)}")
    return {"success": True, "deleted_user_id": user_id}


@app.post("/admin/clear-mfa/{user_id}")
def clear_mfa(user_id: str, _=Depends(get_superadmin_user)):
    """Remove all 2FA factors for a user (lockout recovery). Superadmin only."""
    try:
        res = supabase.auth.admin.mfa.list_factors({"user_id": user_id})
        factors = getattr(res, "factors", None)
        if factors is None and isinstance(res, dict):
            factors = res.get("factors", [])
        factors = factors or []
        removed = 0
        for f in factors:
            fid = getattr(f, "id", None) or (f.get("id") if isinstance(f, dict) else None)
            if fid:
                supabase.auth.admin.mfa.delete_factor({"user_id": user_id, "id": fid})
                removed += 1
        return {"success": True, "removed": removed}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Could not reset 2FA: {str(e)}")


@app.post("/materials/signed-url")
def get_signed_url(body: SignedUrlRequest, _=Depends(get_admin_user)):
    """Generate a short-lived signed URL for a private material file."""
    try:
        result = supabase.storage.from_("materials").create_signed_url(
            body.storage_path, 7200
        )
        return {"success": True, "signed_url": result["signedURL"]}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to generate signed URL: {str(e)}")


class ImportQBankReq(BaseModel):
    xml_base64: str


_SUBSCRIPT_DIGITS = str.maketrans("0123456789", "₀₁₂₃₄₅₆₇₈₉")


def _qb_strip_html(s: str) -> str:
    """Moodle wraps text in HTML — reduce it to clean plain text."""
    import re, html as _html
    if not s:
        return ""
    # Preserve exponents/powers (e.g. "10<sup>-8</sup>", "km<sup>3</sup>") as "10^-8", "km^3" —
    # dropping the tag outright turns "10-8" into something that reads like subtraction.
    s = re.sub(r"(?i)<sup>\s*(.*?)\s*</sup>", r"^\1", s)
    # Preserve chemical formula atom counts (e.g. "Ca(ClO)<sub>2</sub>") as real subscript
    # digits ("Ca(ClO)₂") instead of dropping the tag and leaving a regular-size "2".
    s = re.sub(r"(?i)<sub>\s*(.*?)\s*</sub>", lambda m: m.group(1).translate(_SUBSCRIPT_DIGITS), s)
    s = re.sub(r"(?i)<br\s*/?>", " ", s)
    s = re.sub(r"(?i)</(p|div|li)>", " ", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = _html.unescape(s).replace("\xa0", " ")
    return re.sub(r"\s+", " ", s).strip()


@app.post("/admin/import-question-bank")
def import_question_bank(body: ImportQBankReq, _=Depends(get_superadmin_user)):
    """Import a Moodle XML question export into the reusable question bank.
    Keeps single-answer multiple-choice questions only; skips short-answer and
    other unsupported types. Text is stripped to plain text; <generalfeedback>
    is kept as an explanation (shown after a student reviews an attempt), and
    embedded images are uploaded to the question-images bucket and kept as a
    separate URL list rather than inlined as HTML — question text is rendered
    as escaped plain text everywhere, so images are never part of that string.
    Idempotent-ish: a question whose exact text is already in the bank is
    skipped, so re-importing the same file doesn't duplicate."""
    import base64 as _b64
    import uuid as _uuid
    import xml.etree.ElementTree as ET

    raw = (body.xml_base64 or "").strip()
    if raw.lower().startswith("data:") and "," in raw:
        raw = raw.split(",", 1)[1]
    try:
        xml_bytes = _b64.b64decode(raw)
    except Exception:
        raise HTTPException(status_code=400, detail="Could not read the uploaded file.")
    if not xml_bytes:
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")
    if len(xml_bytes) > 20 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="That file is too large (max 20 MB).")
    try:
        root = ET.fromstring(xml_bytes)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"This doesn't look like a valid Moodle XML file: {e}")

    counts = {"multichoice": 0, "imported": 0, "skipped_shortanswer": 0,
              "skipped_image": 0, "skipped_unsupported": 0, "duplicates": 0}
    parsed = []
    current_category = None
    seen_texts = set()   # de-dup within this file
    duplicate_samples = []   # a few skipped question texts, so the admin can see which ones

    def _raw_text(el):
        t = el.find("text") if el is not None else None
        return (t.text or "") if (t is not None and t.text) else ""

    def _upload_question_images(q_el):
        """Decode every embedded base64 <file> anywhere under this <question>
        node (Moodle nests them inside <questiontext>/<answer>, not as direct
        children) and upload each to the public question-images bucket.
        Returns the list of public URLs actually uploaded (may be empty)."""
        urls = []
        for f in q_el.iter("file"):
            b64 = (f.text or "").strip()
            if not b64:
                continue
            try:
                img_bytes = _b64.b64decode(b64)
            except Exception:
                continue
            if not img_bytes:
                continue
            name = f.get("name") or "image"
            ext = (name.rsplit(".", 1)[-1] if "." in name else "png").lower()
            if ext not in ("png", "jpg", "jpeg", "gif", "webp"):
                ext = "png"
            content_type = f"image/{'jpeg' if ext == 'jpg' else ext}"
            path = f"{_uuid.uuid4()}.{ext}"
            try:
                supabase.storage.from_("question-images").upload(path, img_bytes, {"content-type": content_type})
                urls.append(f"{SUPABASE_URL}/storage/v1/object/public/question-images/{path}")
            except Exception as e:
                logger.warning("Question-image upload failed: %s", e)
        return urls

    for q in root.findall("question"):
        qtype = q.get("type")
        if qtype == "category":
            cat = _raw_text(q.find("category"))
            if cat:
                current_category = cat.split("/")[-1].strip() or current_category
            continue
        if qtype == "shortanswer":
            counts["skipped_shortanswer"] += 1
            continue
        if qtype != "multichoice":
            continue   # description etc. — not a question we import
        counts["multichoice"] += 1

        # Only single-correct MCQs (our quizzes/exams pick one answer).
        if (q.findtext("single") or "").strip().lower() == "false":
            counts["skipped_unsupported"] += 1
            continue

        qtext_raw = _raw_text(q.find("questiontext"))
        answers_raw = [(_raw_text(a), a.get("fraction", "0")) for a in q.findall("answer")]
        feedback_raw = _raw_text(q.find("generalfeedback"))

        # Embedded image/file: extract and upload instead of skipping the
        # whole question. Only fall back to skipping if detection fired but
        # nothing could actually be extracted.
        blob = qtext_raw + " " + " ".join(t for t, _ in answers_raw)
        images = []
        if "<img" in blob.lower() or "@@pluginfile@@" in blob.lower() or q.find("file") is not None:
            images = _upload_question_images(q)
            if not images:
                counts["skipped_image"] += 1
                continue

        options, fractions = [], []
        for txt, frac in answers_raw:
            clean = _qb_strip_html(txt)
            if not clean:
                continue
            options.append(clean)
            try:
                fractions.append(float(frac))
            except (TypeError, ValueError):
                fractions.append(0.0)

        question_text = _qb_strip_html(qtext_raw)
        if not question_text or len(options) < 2 or not fractions or max(fractions) <= 0:
            counts["skipped_unsupported"] += 1
            continue

        correct_index = fractions.index(max(fractions))

        key = question_text.lower()
        if key in seen_texts:
            counts["duplicates"] += 1
            if len(duplicate_samples) < 50:
                duplicate_samples.append(question_text[:80])
            continue
        seen_texts.add(key)

        parsed.append({
            "category": current_category,
            "question_text": question_text,
            "options_json": options,
            "correct_answer_index": correct_index,
            "explanation": _qb_strip_html(feedback_raw) or None,
            "images": images,
            "source": "moodle",
        })

    # De-dup against what's already in the bank (so re-import doesn't duplicate).
    # _fetch_all, not a plain select() — the bank can hold well over 1000 rows
    # (this import alone adds ~1,836), and a plain select() silently caps at
    # PostgREST's default max-rows, which would let real duplicates through.
    if parsed:
        existing = set()
        try:
            rows = _fetch_all("question_bank", "question_text")
            existing = {(r.get("question_text") or "").lower() for r in rows}
        except Exception:
            pass
        fresh = []
        for p in parsed:
            if p["question_text"].lower() in existing:
                counts["duplicates"] += 1
                if len(duplicate_samples) < 50:
                    duplicate_samples.append(p["question_text"][:80])
            else:
                fresh.append(p)
        # Insert in chunks.
        for i in range(0, len(fresh), 200):
            chunk = fresh[i:i + 200]
            try:
                supabase.table("question_bank").insert(chunk).execute()
                counts["imported"] += len(chunk)
            except Exception as e:
                logger.error("Question-bank insert failed: %s", e)
                raise HTTPException(status_code=500, detail=f"Import failed while saving: {str(e)}")

    return {"success": True, **counts, "duplicate_samples": duplicate_samples}


@app.post("/exams/import-pdf")
def import_exam_pdf(body: ImportPdfRequest, _=Depends(get_admin_user)):
    """Read an existing multiple-choice exam PDF and extract its questions (and, where the
    PDF includes an answer key, the correct answers) using Claude. Returns the questions for
    the teacher to review before saving — nothing is stored here. Needs ANTHROPIC_API_KEY."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise HTTPException(status_code=500, detail="PDF import isn't configured yet. Add ANTHROPIC_API_KEY in the backend environment.")

    raw = (body.pdf_base64 or "").strip()
    if raw.lower().startswith("data:") and "," in raw:
        raw = raw.split(",", 1)[1]   # strip a data: URL prefix if the browser sent one
    try:
        pdf_bytes = base64.b64decode(raw)
    except Exception:
        raise HTTPException(status_code=400, detail="Could not read the uploaded PDF.")
    if len(pdf_bytes) == 0:
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")
    if len(pdf_bytes) > 25 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="That PDF is too large to import (max 25 MB). Please split it into smaller files.")
    pdf_b64 = base64.b64encode(pdf_bytes).decode("ascii")

    tool = {
        "name": "save_questions",
        "description": "Save the multiple-choice questions extracted from the exam PDF.",
        "input_schema": {
            "type": "object",
            "properties": {
                "questions": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "question": {"type": "string", "description": "The full question text, without any option letters."},
                            "options": {"type": "array", "items": {"type": "string"}, "description": "The answer choices in order, each WITHOUT its A/B/C/D/E letter or number prefix."},
                            "correct_index": {"type": "integer", "description": "0-based index of the correct option per the PDF's answer key, or -1 if the correct answer is not indicated anywhere in the PDF."},
                        },
                        "required": ["question", "options", "correct_index"],
                    },
                }
            },
            "required": ["questions"],
        },
    }

    prompt = (
        "This PDF is a multiple-choice exam. Extract EVERY multiple-choice question, in the order they appear.\n"
        "For each: the question text (without option letters) and the answer options (each without its A/B/C/D/E "
        "letter or number prefix).\n"
        "If the PDF includes an answer key anywhere (inline, bolded/marked, or a separate key section or page), set "
        "correct_index to the 0-based index of the correct option for that question. If a question's correct answer is "
        "not indicated anywhere in the PDF, set correct_index to -1.\n"
        "Only include genuine multiple-choice questions — skip instructions, section headers, and open-ended questions "
        "with no options. Do not invent questions or options that aren't in the PDF. Then call the save_questions tool."
    )

    try:
        import anthropic
        client = anthropic.Anthropic()
        msg = client.messages.create(
            model="claude-opus-4-8",
            max_tokens=16000,
            tools=[tool],
            tool_choice={"type": "tool", "name": "save_questions"},
            messages=[{
                "role": "user",
                "content": [
                    {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": pdf_b64}},
                    {"type": "text", "text": prompt},
                ],
            }],
        )
    except Exception as e:
        logger.error("PDF import (Claude) failed: %s", e)
        raise HTTPException(status_code=502, detail="Couldn't read the PDF with the AI service. Please try again, or check the file.")

    extracted = []
    for block in msg.content:
        if getattr(block, "type", None) == "tool_use" and getattr(block, "name", None) == "save_questions":
            extracted = (block.input or {}).get("questions", []) or []
            break

    # Keep only well-formed MCQs (>=2 options); clamp correct_index into range.
    cleaned = []
    for q in extracted:
        text = (str(q.get("question") or "")).strip()
        opts = [str(o).strip() for o in (q.get("options") or []) if str(o).strip()]
        ci = q.get("correct_index", -1)
        if not isinstance(ci, int):
            ci = -1
        if not text or len(opts) < 2:
            continue
        if ci < 0 or ci >= len(opts):
            ci = -1
        cleaned.append({"question": text, "options": opts, "correct_index": ci})

    return {"success": True, "questions": cleaned, "count": len(cleaned)}


@app.post("/admin/recordings/{recording_id}/regenerate-subtitles")
def regenerate_subtitles(recording_id: str, background_tasks: BackgroundTasks, _=Depends(get_admin_user)):
    """Manual retry button for a recording whose subtitles failed or are stuck."""
    rec = supabase.table("recordings").select("aws_url").eq("id", recording_id).maybe_single().execute()
    aws_url = (rec.data or {}).get("aws_url") if rec and rec.data else None
    if not aws_url:
        raise HTTPException(status_code=404, detail="Recording not found.")
    background_tasks.add_task(subtitles.generate_subtitles_for_recording, supabase, recording_id, aws_url, True)
    return {"queued": True}


@app.post("/materials/signed-url/student")
def get_signed_url_student(body: SignedUrlRequest, authorization: str = Header(...)):
    """Generate a signed URL for a student to access a material."""
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid authorization header.")

    token = authorization.split(" ", 1)[1]

    try:
        user_response = supabase.auth.get_user(token)
        user = user_response.user
        if not user:
            raise HTTPException(status_code=401, detail="Invalid session.")
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid session.")

    profile = supabase.table("profiles").select("status, expiry_date, role").eq("id", user.id).single().execute()
    p = profile.data
    if not p:
        raise HTTPException(status_code=403, detail="Account not found.")
    if p["status"] == "suspended":
        raise HTTPException(status_code=403, detail="Your account has been suspended.")
    if p["expiry_date"]:
        if date.fromisoformat(p["expiry_date"]) < date.today():
            raise HTTPException(status_code=403, detail="Your account has expired.")

    # Verify the student is actually allowed to open THIS file (visible + enrolled),
    # so they can't fetch arbitrary or hidden files by guessing a path.
    today_iso = date.today().isoformat()
    allowed = False

    mat = supabase.table("materials").select("room_id, is_visible, is_sample").eq("storage_path", body.storage_path).limit(1).execute()
    if mat.data:
        m = mat.data[0]
        if m.get("is_visible"):
            enr = supabase.table("course_enrollments").select("course_id, expires_at, access_level").eq("student_id", user.id).execute()
            enrollments = enr.data or []
            # Preview-tier enrollments can see the course/subject structure (that's the
            # whole point), but never count as real access to any file — UNLESS the
            # admin marked this specific material a free sample, in which case a
            # preview-tier enrollment counts too (same as a sample video, which never
            # goes through this endpoint at all since it's played from a direct URL).
            is_sample = bool(m.get("is_sample"))
            course_ids = [r["course_id"] for r in enrollments if is_sample or (r.get("access_level") or "full") == "full"]
            enr_expiry_by_course = {r["course_id"]: r.get("expires_at") for r in enrollments}
            if course_ids:
                cs = supabase.table("course_subjects").select("course_id").eq("room_id", m["room_id"]).in_("course_id", course_ids).execute()
                cand = [r["course_id"] for r in (cs.data or [])]
                if cand:
                    crs = supabase.table("courses").select("id, is_visible, expires_at").in_("id", cand).execute()
                    for c in (crs.data or []):
                        enr_exp = enr_expiry_by_course.get(c["id"])
                        if (c.get("is_visible")
                                and (not c.get("expires_at") or c["expires_at"] >= today_iso)
                                and (not enr_exp or enr_exp >= today_iso)):
                            allowed = True
                            break
    else:
        bk = supabase.table("booklets").select("is_visible").eq("storage_path", body.storage_path).limit(1).execute()
        if bk.data and bk.data[0].get("is_visible"):
            # Booklets aren't tied to one course, so they're open to every real
            # (full-access) student — but a student whose every enrollment is
            # preview-tier isn't a real student yet and shouldn't get this either.
            enr = supabase.table("course_enrollments").select("access_level").eq("student_id", user.id).execute().data or []
            allowed = any((r.get("access_level") or "full") == "full" for r in enr)
        else:
            exm = supabase.table("exams").select("id, is_visible").eq("storage_path", body.storage_path).limit(1).execute()
            if exm.data and exm.data[0].get("is_visible"):
                try:
                    _verify_exam_access(user.id, exm.data[0]["id"])
                    allowed = True
                except HTTPException:
                    allowed = False

    if not allowed:
        raise HTTPException(status_code=403, detail="You don't have access to this file.")

    try:
        result = supabase.storage.from_("materials").create_signed_url(
            body.storage_path, 7200
        )
        return {"success": True, "signed_url": result["signedURL"]}
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to generate signed URL: {str(e)}")


# ── STUDENT EXAM TAKING (server-side grading; answers never sent to client) ──

class ExamQReq(BaseModel):
    exam_id: str

class ExamSubmitReq(BaseModel):
    exam_id: str
    answers: dict   # { question_id: selected_option_index }


def _require_active_student(authorization: str):
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid authorization header.")
    token = authorization.split(" ", 1)[1]
    try:
        user = supabase.auth.get_user(token).user
        if not user:
            raise HTTPException(status_code=401, detail="Invalid session.")
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid session.")
    p = supabase.table("profiles").select("role, status, expiry_date").eq("id", user.id).single().execute().data
    if not p or p.get("role") != "student":
        raise HTTPException(status_code=403, detail="Students only.")
    if p.get("status") == "suspended":
        raise HTTPException(status_code=403, detail="Your account has been suspended.")
    if p.get("expiry_date") and date.fromisoformat(p["expiry_date"]) < date.today():
        raise HTTPException(status_code=403, detail="Your account has expired.")
    return user


def _staff_rows():
    """All active staff, in the super-admin's chosen display order (staff_order),
    falling back to super-admins-first-then-name for anyone not yet arranged.
    Shared by the student and admin directories."""
    rows = (supabase.table("profiles")
            .select("id, full_name, job_title, specialty, bio, education, avatar_url, role, status, staff_order")
            .in_("role", ["admin", "superadmin"]).execute().data or [])
    rows = [r for r in rows if r.get("status") != "suspended"]
    rows.sort(key=lambda r: (
        r.get("staff_order") if r.get("staff_order") is not None else 10**9,
        0 if r.get("role") == "superadmin" else 1,
        (r.get("full_name") or "").lower(),
    ))
    return [{
        "id": r["id"],
        "full_name": r.get("full_name") or "Staff",
        "job_title": r.get("job_title"),
        "specialty": r.get("specialty"),
        "bio": r.get("bio"),
        "education": r.get("education"),
        "avatar_url": r.get("avatar_url"),
    } for r in rows]


class StaffOrderReq(BaseModel):
    order: List[str]   # staff ids, in the desired display order


@app.post("/admin/set-staff-order")
def set_staff_order(body: StaffOrderReq, _=Depends(get_superadmin_user)):
    """Super-admin sets the display order of the Staff directory / student roster."""
    ids = [i for i in (body.order or []) if i]
    if not ids:
        raise HTTPException(status_code=400, detail="No staff order was provided.")
    for idx, uid in enumerate(ids):
        supabase.table("profiles").update({"staff_order": idx}).eq("id", uid).execute()
    return {"success": True, "updated": len(ids)}


@app.get("/student/staff-directory")
def student_staff_directory(authorization: str = Header(...)):
    """The teaching & supporting staff, for students to see who's who (photo + about).
    Students can't read staff profiles directly (RLS), so this returns them via the
    service role. Also used to show a teacher's photo beside the feedback they wrote."""
    _require_active_student(authorization)
    return {"staff": _staff_rows()}


@app.get("/admin/staff-directory")
def admin_staff_directory(_=Depends(get_admin_user)):
    """The same staff profiles, for the admin-side Staff page (any admin can view)."""
    return {"staff": _staff_rows()}


class ContactStaffReq(BaseModel):
    staff_id: str
    body: str


@app.post("/student/contact-staff")
def student_contact_staff(body: ContactStaffReq, authorization: str = Header(...)):
    """A student starts a conversation with a specific staff member. Creates a
    thread (student_notes row, initiated_by='student') the staff member sees in
    admin and can reply to — same engine as feedback. Emails the staff member."""
    user = _require_active_student(authorization)
    text = (body.body or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Your message can't be empty.")
    if len(text) > 3000:
        raise HTTPException(status_code=400, detail="Your message is too long.")

    staff = (supabase.table("profiles").select("id, full_name, email, role, status")
             .eq("id", body.staff_id).limit(1).execute().data or [])
    if not staff or staff[0].get("role") not in ("admin", "superadmin"):
        raise HTTPException(status_code=404, detail="Staff member not found.")
    s = staff[0]

    me = (supabase.table("profiles").select("full_name").eq("id", user.id).limit(1).execute().data or [{}])[0]
    student_name = me.get("full_name") or "A student"

    # If the student already has a conversation they started with this teacher,
    # continue it (add a reply) instead of opening a new blank thread. A fresh
    # thread is created only when there's no previous one.
    existing = (supabase.table("student_notes").select("id")
                .eq("student_id", user.id).eq("staff_id", s["id"]).eq("initiated_by", "student")
                .order("created_at", desc=True).limit(1).execute().data or [])
    continued = bool(existing)

    if continued:
        note_id = existing[0]["id"]
        supabase.table("student_note_replies").insert({
            "note_id": note_id, "author_role": "student",
            "author_id": user.id, "author_name": student_name, "body": text,
        }).execute()
    else:
        ins = supabase.table("student_notes").insert({
            "student_id": user.id,
            "staff_id": s["id"],
            "staff_name": s.get("full_name"),
            "author_id": user.id,
            "author_name": student_name,
            "initiated_by": "student",
            "body": text,
            "visible_to_student": True,
        }).execute()
        note_id = ins.data[0]["id"] if ins.data else None

    # Email the staff member (best-effort; the message is already saved).
    emailed = False
    try:
        if s.get("email") and emails.is_valid_email(s["email"]) and s.get("status") != "suspended":
            subject, html = emails.student_contact_email(s.get("full_name"), student_name, text)
            emailed = emails.send_email(s["email"], subject, html)
    except Exception as e:
        logger.error("Contact-staff notification failed: %s", e)

    return {"success": True, "note_id": note_id, "continued": continued, "emailed": emailed}


def _verify_exam_access(user_id: str, exam_id: str):
    ex = supabase.table("exams").select("id, title, description, type, pass_threshold, time_limit_minutes, max_attempts, is_visible").eq("id", exam_id).limit(1).execute().data
    if not ex or not ex[0].get("is_visible"):
        raise HTTPException(status_code=403, detail="This exam isn't available.")
    e = ex[0]
    enr = supabase.table("course_enrollments").select("course_id, expires_at, access_level").eq("student_id", user_id).execute().data
    enrollments = enr or []
    # Preview-tier enrollments can see the exam's title/structure, but never start it.
    course_ids = [r["course_id"] for r in enrollments if (r.get("access_level") or "full") == "full"]
    enr_expiry_by_course = {r["course_id"]: r.get("expires_at") for r in enrollments}
    if not course_ids:
        raise HTTPException(status_code=403, detail="You don't have access to this exam.")
    ec = supabase.table("exam_courses").select("course_id").eq("exam_id", exam_id).in_("course_id", course_ids).execute().data
    cand = [r["course_id"] for r in (ec or [])]
    if not cand:
        raise HTTPException(status_code=403, detail="You don't have access to this exam.")
    today_iso = date.today().isoformat()
    crs = supabase.table("courses").select("id, is_visible, expires_at").in_("id", cand).execute().data
    if not any(
        c.get("is_visible")
        and (not c.get("expires_at") or c["expires_at"] >= today_iso)
        and (not enr_expiry_by_course.get(c["id"]) or enr_expiry_by_course[c["id"]] >= today_iso)
        for c in (crs or [])
    ):
        raise HTTPException(status_code=403, detail="You don't have access to this exam.")
    return e


@app.post("/student/exam-questions")
def student_exam_questions(body: ExamQReq, authorization: str = Header(...)):
    user = _require_active_student(authorization)
    e = _verify_exam_access(user.id, body.exam_id)
    prev = supabase.table("exam_attempts").select("score, passed, attempts").eq("exam_id", body.exam_id).eq("student_id", user.id).limit(1).execute().data
    used = (prev[0].get("attempts") or 0) if prev else 0
    max_a = e.get("max_attempts")
    if max_a and used >= max_a:
        raise HTTPException(status_code=403, detail=f"You've used all {max_a} attempt(s) for this exam.")
    qs = _fetch_all("exam_questions", "id, question_text, options_json, order_index, images",
                     lambda q: q.eq("exam_id", body.exam_id).order("order_index").order("id"))
    return {
        "exam": {"id": e["id"], "title": e["title"], "description": e.get("description"),
                 "pass_threshold": e["pass_threshold"], "time_limit_minutes": e.get("time_limit_minutes"),
                 "max_attempts": max_a},
        "questions": qs,
        "previous": prev[0] if prev else None,
        "attempts_used": used
    }


class ExamReviewReq(BaseModel):
    exam_id: str


@app.post("/student/exam-review")
def student_exam_review(body: ExamReviewReq, authorization: str = Header(...)):
    """A student's own past exam answers, for their Gradebook. Only for
    multiple-choice exams — PDF exams have no per-question answers to show.
    Never returns correct_answer_index, same reasoning as quiz-review."""
    user = _require_active_student(authorization)
    e = _verify_exam_access(user.id, body.exam_id)
    if e.get("type") != "manual":
        raise HTTPException(status_code=400, detail="This exam has no answers to review.")
    qs = _fetch_all("exam_questions", "id, question_text, options_json, correct_answer_index, order_index, explanation, images",
                     lambda q: q.eq("exam_id", body.exam_id).order("order_index").order("id"))
    attempts = supabase.table("exam_attempts").select("score, passed, answers_json, completed_at") \
        .eq("exam_id", body.exam_id).eq("student_id", user.id).limit(1).execute().data
    attempt = attempts[0] if attempts else None
    answers = (attempt or {}).get("answers_json") or {}

    questions = []
    for q in qs:
        picked = answers.get(q["id"])
        was_correct = False
        try:
            was_correct = picked is not None and int(picked) == q["correct_answer_index"]
        except (ValueError, TypeError):
            pass
        questions.append({
            "id": q["id"], "question_text": q["question_text"], "options_json": q["options_json"],
            "picked_index": picked, "was_correct": was_correct,
            "explanation": q.get("explanation"), "images": q.get("images") or []
        })

    return {
        "exam": {"id": e["id"], "title": e["title"], "pass_threshold": e["pass_threshold"]},
        "questions": questions,
        "attempt": {"score": attempt["score"], "passed": attempt["passed"], "completed_at": attempt["completed_at"]} if attempt else None
    }


@app.post("/student/exam-submit")
def student_exam_submit(body: ExamSubmitReq, authorization: str = Header(...)):
    from datetime import datetime
    user = _require_active_student(authorization)
    e = _verify_exam_access(user.id, body.exam_id)
    qs = _fetch_all("exam_questions", "id, correct_answer_index, order_index",
                     lambda q: q.eq("exam_id", body.exam_id).order("order_index").order("id"))
    if not qs:
        raise HTTPException(status_code=400, detail="This exam has no questions yet.")

    total = len(qs)
    correct = 0
    wrong = []
    for i, q in enumerate(qs, start=1):
        ans = body.answers.get(q["id"])
        try:
            if ans is not None and int(ans) == q["correct_answer_index"]:
                correct += 1
            else:
                wrong.append(i)
        except (ValueError, TypeError):
            wrong.append(i)

    score = round(correct / total * 100)
    passed = score >= e["pass_threshold"]
    row = {
        "score": score, "passed": passed,
        "answers_json": body.answers, "wrong_questions": wrong,
        "completed_at": datetime.utcnow().isoformat()
    }
    existing = supabase.table("exam_attempts").select("id, attempts").eq("exam_id", body.exam_id).eq("student_id", user.id).limit(1).execute().data
    used = (existing[0].get("attempts") or 0) if existing else 0
    max_a = e.get("max_attempts")
    if max_a and used >= max_a:
        raise HTTPException(status_code=403, detail=f"You've used all {max_a} attempt(s) for this exam.")
    if existing:
        # Last score wins (overwrites), attempt count increments.
        row["attempts"] = used + 1
        supabase.table("exam_attempts").update(row).eq("id", existing[0]["id"]).execute()
    else:
        supabase.table("exam_attempts").insert({**row, "exam_id": body.exam_id, "student_id": user.id, "attempts": 1}).execute()

    return {"score": score, "passed": passed, "total": total, "correct": correct,
            "wrong": wrong, "pass_threshold": e["pass_threshold"],
            "attempts_used": used + 1, "max_attempts": max_a}


# ── STUDENT PER-LESSON QUIZZES (configurable question count / pass threshold, with cooldown) ──

class QuizQReq(BaseModel):
    quiz_id: str

class QuizSubmitReq(BaseModel):
    quiz_id: str
    answers: dict


def _verify_quiz_access(user_id: str, quiz_id: str):
    qz = supabase.table("quizzes").select("id, room_id, title, time_limit_minutes, cooldown_minutes, is_visible, required_question_count, pass_threshold").eq("id", quiz_id).limit(1).execute().data
    if not qz or not qz[0].get("is_visible"):
        raise HTTPException(status_code=403, detail="This quiz isn't available.")
    q = qz[0]
    room_id = q.get("room_id")
    if not room_id:
        raise HTTPException(status_code=403, detail="This quiz isn't available.")
    rm = supabase.table("rooms").select("is_visible").eq("id", room_id).limit(1).execute().data
    if not rm or not rm[0].get("is_visible"):
        raise HTTPException(status_code=403, detail="This quiz isn't available.")
    enr = supabase.table("course_enrollments").select("course_id, expires_at, access_level").eq("student_id", user_id).execute().data
    enrollments = enr or []
    # Preview-tier enrollments can see the quiz's title, but never start it.
    course_ids = [r["course_id"] for r in enrollments if (r.get("access_level") or "full") == "full"]
    enr_expiry_by_course = {r["course_id"]: r.get("expires_at") for r in enrollments}
    if not course_ids:
        raise HTTPException(status_code=403, detail="You don't have access to this quiz.")
    cs = supabase.table("course_subjects").select("course_id").eq("room_id", room_id).in_("course_id", course_ids).execute().data
    cand = [r["course_id"] for r in (cs or [])]
    if not cand:
        raise HTTPException(status_code=403, detail="You don't have access to this quiz.")
    today_iso = date.today().isoformat()
    crs = supabase.table("courses").select("id, is_visible, expires_at").in_("id", cand).execute().data
    if not any(
        c.get("is_visible")
        and (not c.get("expires_at") or c["expires_at"] >= today_iso)
        and (not enr_expiry_by_course.get(c["id"]) or enr_expiry_by_course[c["id"]] >= today_iso)
        for c in (crs or [])
    ):
        raise HTTPException(status_code=403, detail="You don't have access to this quiz.")
    return q


def _cooldown_remaining(user_id: str, quiz_id: str, cooldown_minutes: int):
    from datetime import datetime, timezone
    if not cooldown_minutes:
        return 0
    last = supabase.table("quiz_attempts").select("completed_at").eq("quiz_id", quiz_id).eq("student_id", user_id).not_.is_("completed_at", "null").order("completed_at", desc=True).limit(1).execute().data
    if not last or not last[0].get("completed_at"):
        return 0
    ts = last[0]["completed_at"].replace("Z", "+00:00")
    try:
        last_dt = datetime.fromisoformat(ts)
    except Exception:
        return 0
    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=timezone.utc)
    elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
    remaining = cooldown_minutes * 60 - elapsed
    return int(remaining) if remaining > 0 else 0


@app.post("/student/quiz-questions")
def student_quiz_questions(body: QuizQReq, authorization: str = Header(...)):
    user = _require_active_student(authorization)
    q = _verify_quiz_access(user.id, body.quiz_id)
    qs = _fetch_all("quiz_questions", "id, question_text, options_json, order_index, images",
                     lambda qq: qq.eq("quiz_id", body.quiz_id).order("order_index").order("id"))
    return {
        "quiz": {"id": q["id"], "title": q.get("title"), "time_limit_minutes": q.get("time_limit_minutes"),
                 "cooldown_minutes": q.get("cooldown_minutes"), "required_question_count": q.get("required_question_count") or 10,
                 "pass_threshold": q.get("pass_threshold") or 100},
        "questions": qs,
        "cooldown_remaining": _cooldown_remaining(user.id, body.quiz_id, q.get("cooldown_minutes") or 0)
    }


@app.post("/student/quiz-submit")
def student_quiz_submit(body: QuizSubmitReq, authorization: str = Header(...)):
    from datetime import datetime, timezone
    user = _require_active_student(authorization)
    q = _verify_quiz_access(user.id, body.quiz_id)

    remaining = _cooldown_remaining(user.id, body.quiz_id, q.get("cooldown_minutes") or 0)
    if remaining > 0:
        raise HTTPException(status_code=403, detail=f"Please wait {remaining // 60}m {remaining % 60}s before retaking this quiz.")

    qs = _fetch_all("quiz_questions", "id, correct_answer_index, order_index",
                     lambda qq: qq.eq("quiz_id", body.quiz_id).order("order_index").order("id"))
    if not qs:
        raise HTTPException(status_code=400, detail="This quiz has no questions yet.")

    total = len(qs)
    correct = 0
    wrong = []
    for i, qq in enumerate(qs, start=1):
        ans = body.answers.get(qq["id"])
        try:
            if ans is not None and int(ans) == qq["correct_answer_index"]:
                correct += 1
            else:
                wrong.append(i)
        except (ValueError, TypeError):
            wrong.append(i)

    score = round(correct / total * 100)
    passed = score >= (q.get("pass_threshold") or 100)   # configurable per quiz; defaults to the old "all correct" rule
    supabase.table("quiz_attempts").insert({
        "student_id": user.id, "quiz_id": body.quiz_id,
        "score": score, "passed": passed, "answers_json": body.answers,
        "completed_at": datetime.now(timezone.utc).isoformat()
    }).execute()

    return {"score": score, "passed": passed, "total": total, "correct": correct, "wrong": wrong,
            "pass_threshold": q.get("pass_threshold") or 100}


class QuizReviewReq(BaseModel):
    quiz_id: str


@app.post("/student/quiz-review")
def student_quiz_review(body: QuizReviewReq, authorization: str = Header(...)):
    """A student's own past quiz answers, for their Gradebook/subject view.
    Deliberately never returns correct_answer_index — only whether each of
    the student's own picks was right or wrong, computed server-side, so the
    real answer can't be read out of the network response either."""
    user = _require_active_student(authorization)
    q = _verify_quiz_access(user.id, body.quiz_id)
    qs = _fetch_all("quiz_questions", "id, question_text, options_json, correct_answer_index, order_index, explanation, images",
                     lambda qq: qq.eq("quiz_id", body.quiz_id).order("order_index").order("id"))
    attempts = supabase.table("quiz_attempts").select("score, passed, answers_json, completed_at") \
        .eq("quiz_id", body.quiz_id).eq("student_id", user.id) \
        .order("completed_at", desc=True).limit(1).execute().data
    attempt = attempts[0] if attempts else None
    answers = (attempt or {}).get("answers_json") or {}

    questions = []
    for q2 in qs:
        picked = answers.get(q2["id"])
        was_correct = False
        try:
            was_correct = picked is not None and int(picked) == q2["correct_answer_index"]
        except (ValueError, TypeError):
            pass
        questions.append({
            "id": q2["id"], "question_text": q2["question_text"], "options_json": q2["options_json"],
            "picked_index": picked, "was_correct": was_correct,
            "explanation": q2.get("explanation"), "images": q2.get("images") or []
        })

    return {
        "quiz": {"id": q["id"], "title": q.get("title"), "pass_threshold": q.get("pass_threshold") or 100},
        "questions": questions,
        "attempt": {"score": attempt["score"], "passed": attempt.get("passed"), "completed_at": attempt["completed_at"]} if attempt else None
    }


# ── GRADUATION: DIPLOMA + RECOMMENDATION LETTER ───────────────

class GradStatusReq(BaseModel):
    student_id: str
    course_id: str

class DraftLetterReq(BaseModel):
    student_id: str
    course_id: str
    final_grade: Optional[str] = None
    remark: Optional[str] = None

class IssueDiplomaReq(BaseModel):
    student_id: str
    course_id: str
    final_grade: Optional[str] = None
    remark: Optional[str] = None
    recommendation_text: str


def _graduation_status(student_id: str, course_id: str) -> dict:
    """Compute a student's standing for a course: which exams count toward
    graduation, how many they've completed, the GPA, and whether all are passed."""
    course = supabase.table("courses").select("name").eq("id", course_id).single().execute().data
    if not course:
        raise HTTPException(status_code=404, detail="Course not found.")

    ec = supabase.table("exam_courses").select("exam_id").eq("course_id", course_id).execute().data or []
    exam_ids = [r["exam_id"] for r in ec]
    exams = []
    if exam_ids:
        exams = supabase.table("exams").select("id, title, pass_threshold, counts_toward_graduation").in_("id", exam_ids).execute().data or []
    mandatory = [e for e in exams if e.get("counts_toward_graduation", True)]

    attempts = {}
    if exam_ids:
        ats = supabase.table("exam_attempts").select("exam_id, score, passed").eq("student_id", student_id).in_("exam_id", exam_ids).execute().data or []
        for a in ats:
            attempts[a["exam_id"]] = a

    rows, scored, total_score, all_passed = [], 0, 0, True
    for e in mandatory:
        a = attempts.get(e["id"])
        has = a is not None and a.get("score") is not None
        passed = bool(a and a.get("passed"))
        if has:
            scored += 1
            total_score += a["score"]
        if not has or not passed:
            all_passed = False
        rows.append({
            "title": e.get("title"), "score": a["score"] if has else None,
            "passed": passed, "pass_threshold": e.get("pass_threshold"),
        })

    gpa = round(total_score / scored) if scored else None
    return {
        "course_name": course.get("name"),
        "mandatory_total": len(mandatory),
        "completed": scored,
        "gpa": gpa,
        "all_completed": (len(mandatory) > 0 and scored == len(mandatory)),
        "all_passed": (len(mandatory) > 0 and all_passed and scored == len(mandatory)),
        "exams": rows,
    }


def _existing_diploma(student_id: str, course_id: str):
    rows = supabase.table("diplomas").select("*").eq("student_id", student_id).eq("course_id", course_id).limit(1).execute().data
    return rows[0] if rows else None


@app.post("/graduation/status")
def graduation_status(body: GradStatusReq, _=Depends(get_admin_user)):
    st = _graduation_status(body.student_id, body.course_id)
    existing = _existing_diploma(body.student_id, body.course_id)
    st["issued"] = bool(existing)
    if existing:
        st["issued_at"] = existing.get("issued_at")
        st["final_grade"] = existing.get("final_grade")
        st["remark"] = existing.get("remark")
    return st


@app.post("/graduation/draft-letter")
def graduation_draft_letter(body: DraftLetterReq, _=Depends(get_admin_user)):
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise HTTPException(status_code=500, detail="Letter drafting isn't configured yet. Add ANTHROPIC_API_KEY in the backend environment.")
    prof = supabase.table("profiles").select("full_name").eq("id", body.student_id).single().execute().data
    if not prof:
        raise HTTPException(status_code=404, detail="Student not found.")
    st = _graduation_status(body.student_id, body.course_id)
    import diplomas
    try:
        text = diplomas.draft_recommendation(
            student_name=prof.get("full_name") or "the student",
            course_name=st["course_name"],
            gpa=st["gpa"],
            final_grade=body.final_grade,
            remark=body.remark,
        )
    except Exception as e:
        logger.error("Letter draft (Claude) failed: %s", e)
        raise HTTPException(status_code=502, detail="Couldn't draft the letter with the AI service. Please try again.")
    return {"success": True, "text": text}


@app.post("/graduation/issue")
def graduation_issue(body: IssueDiplomaReq, admin=Depends(get_admin_user)):
    """Generate the diploma + recommendation letter, store them, record the
    award, and email both PDFs to the student. One record per student+course
    (re-issuing replaces and re-sends)."""
    if not (body.recommendation_text or "").strip():
        raise HTTPException(status_code=400, detail="The recommendation letter text can't be empty.")

    prof = supabase.table("profiles").select("full_name, email").eq("id", body.student_id).single().execute().data
    if not prof:
        raise HTTPException(status_code=404, detail="Student not found.")
    student_name = prof.get("full_name") or "Student"
    student_email = prof.get("email")

    st = _graduation_status(body.student_id, body.course_id)
    gpa = st["gpa"]

    import diplomas
    try:
        diploma_pdf = diplomas.build_diploma_pdf(student_name, final_grade=body.final_grade)
        letter_pdf = diplomas.build_recommendation_pdf(student_name, body.recommendation_text)
    except Exception as e:
        logger.error("Diploma/letter PDF build failed: %s", e)
        raise HTTPException(status_code=500, detail=f"Could not generate the documents: {str(e)}")

    base = f"{body.student_id}/{body.course_id}"
    diploma_path = f"{base}/diploma.pdf"
    letter_path = f"{base}/recommendation.pdf"
    try:
        for path, data in ((diploma_path, diploma_pdf), (letter_path, letter_pdf)):
            # Remove any previous version first so re-issuing always overwrites
            # cleanly (avoids depending on a particular upsert-option spelling).
            try:
                supabase.storage.from_("diplomas").remove([path])
            except Exception:
                pass
            supabase.storage.from_("diplomas").upload(
                path, data, {"content-type": "application/pdf"}
            )
    except Exception as e:
        logger.error("Diploma upload failed: %s", e)
        raise HTTPException(status_code=500, detail=f"Could not save the documents: {str(e)}")

    record = {
        "student_id": body.student_id,
        "course_id": body.course_id,
        "gpa": gpa,
        "final_grade": (body.final_grade or "").strip() or None,
        "remark": (body.remark or "").strip() or None,
        "recommendation_text": body.recommendation_text.strip(),
        "diploma_path": diploma_path,
        "letter_path": letter_path,
        "approved_by": admin.id,
        "issued_at": date.today().isoformat() + "T00:00:00Z",
    }
    try:
        supabase.table("diplomas").upsert(record, on_conflict="student_id,course_id").execute()
    except Exception as e:
        logger.error("Diploma record upsert failed: %s", e)
        raise HTTPException(status_code=500, detail=f"Could not record the award: {str(e)}")

    emailed = False
    if student_email and emails.is_valid_email(student_email):
        import base64 as _b64
        subject, html = emails.diploma_email(student_name, st["course_name"])
        attachments = [
            {"filename": "Premedical-Studies-Diploma.pdf", "content": _b64.b64encode(diploma_pdf).decode("ascii")},
            {"filename": "Letter-of-Recommendation.pdf", "content": _b64.b64encode(letter_pdf).decode("ascii")},
        ]
        emailed = emails.send_email(student_email, subject, html, attachments=attachments)

    return {"success": True, "emailed": emailed, "gpa": gpa}


def _diploma_links(student_id: str, course_id: str = None) -> list:
    q = supabase.table("diplomas").select("*").eq("student_id", student_id)
    if course_id:
        q = q.eq("course_id", course_id)
    recs = q.execute().data or []
    out = []
    for r in recs:
        course = supabase.table("courses").select("name").eq("id", r["course_id"]).single().execute().data
        links = {}
        for key, path in (("diploma_url", r.get("diploma_path")), ("letter_url", r.get("letter_path"))):
            if path:
                try:
                    links[key] = supabase.storage.from_("diplomas").create_signed_url(path, 3600)["signedURL"]
                except Exception:
                    links[key] = None
        out.append({
            "course_id": r["course_id"],
            "course_name": (course or {}).get("name"),
            "issued_at": r.get("issued_at"),
            "final_grade": r.get("final_grade"),
            "gpa": r.get("gpa"),
            **links,
        })
    return out


@app.post("/graduation/links")
def graduation_links(body: GradStatusReq, _=Depends(get_admin_user)):
    """Admin: fresh signed download links for an issued diploma + letter."""
    return {"items": _diploma_links(body.student_id, body.course_id)}


@app.get("/student/my-diplomas")
def student_my_diplomas(authorization: str = Header(...)):
    """Student: their issued diplomas + letters, with fresh signed download links."""
    user = _require_active_student(authorization)
    return {"items": _diploma_links(user.id)}


# ── SUPPORT TICKETS ───────────────────────────────────────────

class CreateTicketReq(BaseModel):
    title: str
    body: str
    screenshot_path: Optional[str] = None

class TicketReplyReq(BaseModel):
    ticket_id: str
    body: str

class TicketStatusReq(BaseModel):
    ticket_id: str
    status: str


def _verify_any(authorization: str):
    """Verify the Bearer token; return (user, profile{role, full_name, email})."""
    if not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Invalid authorization header.")
    token = authorization.split(" ", 1)[1]
    try:
        user = supabase.auth.get_user(token).user
        if not user:
            raise HTTPException(status_code=401, detail="Invalid session.")
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid session.")
    prof = supabase.table("profiles").select("role, full_name, email").eq("id", user.id).single().execute().data
    if not prof:
        raise HTTPException(status_code=403, detail="Account not found.")
    return user, prof


@app.post("/tickets")
def create_ticket(body: CreateTicketReq, authorization: str = Header(...)):
    """A student opens a new support ticket; the office is notified by email."""
    user = _require_active_student(authorization)
    prof = supabase.table("profiles").select("full_name").eq("id", user.id).single().execute().data or {}
    title = (body.title or "").strip()
    msg = (body.body or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="Please add a short title.")
    if not msg:
        raise HTTPException(status_code=400, detail="Please describe the problem.")
    if len(title) > 200:
        title = title[:200]

    try:
        ins = supabase.table("tickets").insert({
            "student_id": user.id, "title": title,
            "screenshot_path": (body.screenshot_path or None),
        }).execute().data
        ticket_id = ins[0]["id"]
        supabase.table("ticket_messages").insert({
            "ticket_id": ticket_id, "author_id": user.id,
            "author_role": "student", "body": msg,
        }).execute()
    except Exception as e:
        logger.error("Ticket create failed: %s", e)
        raise HTTPException(status_code=500, detail=f"Could not open the ticket: {str(e)}")

    try:
        subject, html = emails.ticket_opened_email(prof.get("full_name") or "A student", title, msg)
        emails.send_email(emails.OFFICE_EMAIL, subject, html)
    except Exception as e:
        logger.error("Ticket office notification failed: %s", e)

    return {"success": True, "id": ticket_id}


@app.post("/tickets/reply")
def reply_ticket(body: TicketReplyReq, authorization: str = Header(...)):
    """Add a message to a ticket. Students may only reply on their own ticket;
    staff may reply on any. The other party is emailed."""
    from datetime import datetime, timezone
    user, prof = _verify_any(authorization)
    role = prof.get("role")
    is_staff = role in ("admin", "superadmin")
    msg = (body.body or "").strip()
    if not msg:
        raise HTTPException(status_code=400, detail="Your reply can't be empty.")

    ticket = supabase.table("tickets").select("id, student_id, title").eq("id", body.ticket_id).single().execute().data
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found.")
    if not is_staff and ticket["student_id"] != user.id:
        raise HTTPException(status_code=403, detail="This isn't your ticket.")

    try:
        supabase.table("ticket_messages").insert({
            "ticket_id": body.ticket_id, "author_id": user.id,
            "author_role": "staff" if is_staff else "student", "body": msg,
        }).execute()
        supabase.table("tickets").update({"updated_at": datetime.now(timezone.utc).isoformat()}).eq("id", body.ticket_id).execute()
    except Exception as e:
        logger.error("Ticket reply failed: %s", e)
        raise HTTPException(status_code=500, detail=f"Could not send your reply: {str(e)}")

    try:
        if is_staff:
            stud = supabase.table("profiles").select("full_name, email").eq("id", ticket["student_id"]).single().execute().data or {}
            if stud.get("email") and emails.is_valid_email(stud["email"]):
                subject, html = emails.ticket_update_email(stud.get("full_name"), ticket["title"], reply_text=msg)
                emails.send_email(stud["email"], subject, html)
        else:
            subject, html = emails.ticket_office_reply_email(prof.get("full_name") or "A student", ticket["title"])
            emails.send_email(emails.OFFICE_EMAIL, subject, html)
    except Exception as e:
        logger.error("Ticket reply notification failed: %s", e)

    return {"success": True}


@app.post("/tickets/status")
def set_ticket_status(body: TicketStatusReq, _=Depends(get_admin_user), authorization: str = Header(...)):
    """Staff set a ticket's status; the student is emailed."""
    from datetime import datetime, timezone
    if body.status not in ("open", "in_progress", "completed"):
        raise HTTPException(status_code=400, detail="Invalid status.")
    ticket = supabase.table("tickets").select("id, student_id, title, status").eq("id", body.ticket_id).single().execute().data
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found.")
    if ticket["status"] == body.status:
        return {"success": True, "unchanged": True}

    try:
        supabase.table("tickets").update({"status": body.status, "updated_at": datetime.now(timezone.utc).isoformat()}).eq("id", body.ticket_id).execute()
    except Exception as e:
        logger.error("Ticket status update failed: %s", e)
        raise HTTPException(status_code=500, detail=f"Could not update the status: {str(e)}")

    try:
        stud = supabase.table("profiles").select("full_name, email").eq("id", ticket["student_id"]).single().execute().data or {}
        if stud.get("email") and emails.is_valid_email(stud["email"]):
            subject, html = emails.ticket_update_email(stud.get("full_name"), ticket["title"], status=body.status)
            emails.send_email(stud["email"], subject, html)
    except Exception as e:
        logger.error("Ticket status notification failed: %s", e)

    return {"success": True}


# ── STAFF WORK HOURS (tamper-proof clock in/out; times are server-stamped) ──
# Admins/teachers can only stamp "now" via these endpoints (service role writes,
# no client write access). One open session at a time; closed sessions are immutable.

class ClockInReq(BaseModel):
    note: Optional[str] = None


@app.post("/work/clock-in")
def work_clock_in(body: ClockInReq, user=Depends(get_admin_user)):
    """Start a work session. Server sets started_at; blocks a second open session."""
    from datetime import datetime, timezone
    open_s = supabase.table("work_sessions").select("id").eq("admin_id", user.id).is_("ended_at", "null").limit(1).execute().data
    if open_s:
        raise HTTPException(status_code=400, detail="You're already clocked in. Clock out first.")
    note = (body.note or "").strip()[:500] or None
    res = supabase.table("work_sessions").insert({
        "admin_id": user.id,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "note": note,
    }).execute()
    return {"session": (res.data or [None])[0]}


@app.post("/work/clock-out")
def work_clock_out(user=Depends(get_admin_user)):
    """Close the caller's open work session. Server sets ended_at."""
    from datetime import datetime, timezone
    open_s = supabase.table("work_sessions").select("id").eq("admin_id", user.id).is_("ended_at", "null").order("started_at", desc=True).limit(1).execute().data
    if not open_s:
        raise HTTPException(status_code=400, detail="You're not clocked in.")
    supabase.table("work_sessions").update({"ended_at": datetime.now(timezone.utc).isoformat()}).eq("id", open_s[0]["id"]).execute()
    return {"success": True}
