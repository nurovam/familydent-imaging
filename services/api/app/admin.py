import secrets
from datetime import timedelta
from typing import NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from .auth import ResetFactor, consume_totp
from .common import (
    Context,
    account_mutation,
    audit,
    authenticated,
    database,
    deny,
    lock_account,
    mutation,
    require_role,
    revoke_logins,
    throttle,
)
from .models import Assignment, Clinic, Membership, User
from .schemas import AccountPage, ClinicInput, DirectorySearch, UserInput
from .security import digest, hash_password

router = APIRouter(tags=["account management"])


@router.post("/api/admin/clinics", status_code=201)
def create_clinic(
    data: ClinicInput,
    request: Request,
    ctx: Context = Depends(mutation),
    db: Session = Depends(database, scope="function"),
):
    require_role(ctx, "platform_admin")
    clinic = Clinic(name=data.name)
    db.add(clinic)
    db.flush()
    audit(db, request, "clinic.created", actor=ctx.user.id, clinic=clinic.id)
    return {"id": str(clinic.id), "name": clinic.name}


@router.get("/api/clinics")
def clinics(ctx: Context = Depends(authenticated), db: Session = Depends(database, scope="function")):
    require_role(ctx, "platform_admin", "imaging_staff")
    return [
        {"id": str(c.id), "name": c.name} for c in db.scalars(select(Clinic).where(Clinic.active.is_(True)))
    ]


@router.post("/api/admin/users", status_code=201)
def create_user(
    data: UserInput,
    request: Request,
    ctx: Context = Depends(mutation),
    db: Session = Depends(database, scope="function"),
):
    require_role(ctx, "platform_admin", "imaging_staff")
    if ctx.user.role == "imaging_staff" and data.role != "doctor":
        raise HTTPException(403, "FORBIDDEN")
    clinic = db.get(Clinic, data.clinic_id) if data.clinic_id else None
    if data.role == "doctor" and (not clinic or not clinic.active):
        raise HTTPException(422, "CLINIC_REQUIRED")
    user = User(
        email=data.email,
        display_name=data.display_name,
        role=data.role,
        password_hash=hash_password(data.password.get_secret_value()),
    )
    db.add(user)
    db.flush()
    if data.role == "doctor":
        db.add(Membership(user_id=user.id, clinic_id=data.clinic_id))
    audit(db, request, "account.created", actor=ctx.user.id, subject=user.id)
    return {"id": str(user.id), "role": user.role}


@router.get("/api/staff/doctors")
def doctors(
    limit: int = Query(100, ge=1, le=100),
    offset: int = Query(0, ge=0),
    ctx: Context = Depends(authenticated),
    db: Session = Depends(database, scope="function"),
):
    require_role(ctx, "platform_admin", "imaging_staff")
    rows = db.execute(
        select(User, Membership, Clinic.name)
        .select_from(User)
        .join(Membership)
        .join(Clinic)
        .where(
            User.role == "doctor", User.active.is_(True), Membership.active.is_(True), Clinic.active.is_(True)
        )
        .order_by(User.email, Membership.clinic_id)
        .limit(limit)
        .offset(offset)
    ).all()
    return [
        {"id": str(u.id), "display_name": u.display_name, "clinic_id": str(m.clinic_id), "clinic_name": name}
        for u, m, name in rows
    ]


@router.post("/api/admin/users/{user_id}/disable", status_code=204)
def disable(
    user_id: UUID,
    request: Request,
    ctx: Context = Depends(mutation),
    db: Session = Depends(database, scope="function"),
):
    require_role(ctx, "platform_admin")
    if ctx.user.id == user_id:
        raise HTTPException(409, "CANNOT_DISABLE_SELF")
    user = lock_account(db, user_id)
    if not user:
        raise HTTPException(404, "ACCOUNT_UNAVAILABLE")
    now = request.app.state.now()
    user.active = False
    user.recovery_hash = None
    user.recovery_until = None
    revoke_logins(db, request, user_id)
    db.execute(update(Assignment).where(Assignment.doctor_id == user_id).values(revoked_at=now))
    audit(db, request, "account.disabled", actor=ctx.user.id, subject=user_id)


@router.post("/api/admin/users/{user_id}/reset-totp")
def reset_totp(
    user_id: UUID,
    data: ResetFactor,
    request: Request,
    ctx: Context = Depends(account_mutation),
    db: Session = Depends(database, scope="function"),
):
    actor = ctx.user
    if actor.role != "platform_admin":
        deny(db, request, "FORBIDDEN", 403, actor=actor.id, action="account.totp_reset")

    def reject(code: str, status: int) -> NoReturn:
        audit(
            db,
            request,
            "account.totp_reset",
            actor=actor.id,
            subject=user_id if db.get(User, user_id) else None,
            result="denied",
        )
        db.commit()
        raise HTTPException(status, code)

    if not data.identity_verified:
        reject("IDENTITY_REQUIRED", 422)
    if user_id == actor.id:
        reject("CANNOT_RESET_SELF", 409)
    target = db.get(User, user_id)
    if not target or target.role == "platform_admin":
        reject("ACCOUNT_UNAVAILABLE", 409)
    target = lock_account(db, user_id)
    if not target or not target.active or (not target.totp_secret and not target.recovery_until):
        reject("ACCOUNT_UNAVAILABLE", 409)
    attempts = throttle(db, request, "totp-account", str(actor.id), 5)
    assert actor.totp_secret
    counter = consume_totp(request, actor.totp_secret, data.code, actor.last_totp_counter)
    if counter is None:
        reject("FRESH_TOTP_REQUIRED", 403)
    attempts.attempts = 0
    actor.last_totp_counter = counter
    code = secrets.token_hex(10).upper()
    target.totp_secret = None
    target.last_totp_counter = -1
    target.recovery_hash = digest(code, request.app.state.settings, "recovery")
    target.recovery_until = request.app.state.now() + timedelta(minutes=15)
    revoke_logins(db, request, user_id)
    audit(db, request, "account.totp_reset", actor=actor.id, subject=user_id)
    return {"recovery_code": code, "expires_at": target.recovery_until}


@router.post("/api/admin/memberships/{user_id}/{clinic_id}/revoke", status_code=204)
def revoke_membership(
    user_id: UUID,
    clinic_id: UUID,
    request: Request,
    ctx: Context = Depends(mutation),
    db: Session = Depends(database, scope="function"),
):
    require_role(ctx, "platform_admin")
    member = db.get(Membership, (user_id, clinic_id), with_for_update=True)
    if not member:
        raise HTTPException(404, "MEMBERSHIP_UNAVAILABLE")
    now = request.app.state.now()
    member.active = False
    db.execute(
        update(Assignment)
        .where(Assignment.doctor_id == user_id, Assignment.clinic_id == clinic_id)
        .values(revoked_at=now)
    )
    audit(db, request, "membership.revoked", actor=ctx.user.id, subject=user_id, clinic=clinic_id)


@router.get("/api/admin/users")
def accounts(
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
    ctx: Context = Depends(authenticated),
    db: Session = Depends(database, scope="function"),
):
    require_role(ctx, "platform_admin")
    return [
        {
            "id": str(u.id),
            "display_name": u.display_name,
            "email": u.email,
            "role": u.role,
            "active": u.active,
        }
        for u in db.scalars(select(User).order_by(User.email).limit(limit).offset(offset))
    ]


@router.post("/api/admin/users/search", response_model=AccountPage)
def search_accounts(
    data: DirectorySearch,
    request: Request,
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
    ctx: Context = Depends(mutation),
    db: Session = Depends(database, scope="function"),
):
    require_role(ctx, "platform_admin")
    query = select(
        User.id,
        User.email,
        User.display_name,
        User.active,
        User.role,
        User.totp_secret.is_not(None).label("enrolled"),
        User.recovery_until.is_not(None).label("recovering"),
    )
    if data.q:
        query = query.where(
            User.display_name.icontains(data.q, autoescape=True)
            | User.email.icontains(data.q, autoescape=True)
        )
    audit(db, request, "account.list", actor=ctx.user.id)
    return {
        "items": db.execute(query.order_by(User.email, User.id).limit(limit).offset(offset)).mappings().all(),
        "total": db.scalar(select(func.count()).select_from(query.subquery())),
        "limit": limit,
        "offset": offset,
    }
