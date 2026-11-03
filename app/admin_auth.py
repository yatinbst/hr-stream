import hmac
from datetime import datetime, timezone

from fastapi import HTTPException, Request

from app.config import get_settings
from app.security import derive_admin_token, hash_api_key

ROLE_PERMISSIONS = {
    "super_admin": {"*"},
    "moderator": {
        "dashboard.view",
        "users.view",
        "courses.view",
        "courses.manage",
        "subjects.manage",
        "chapters.manage",
        "contents.manage",
        "files.view",
        "logs.view",
    },
}


async def _log_activity(request: Request, admin: dict, outcome: str) -> None:
    database = getattr(request.app.state, "database", None)
    activity_logs = getattr(database, "activity_logs", None) if database is not None else None
    if activity_logs is not None:
        await activity_logs.insert_one({
            "actor_id": admin["telegram_user_id"],
            "actor_role": admin["role"],
            "action": request.method,
            "resource": request.url.path,
            "outcome": outcome,
            "created_at": datetime.now(timezone.utc),
        })


async def require_admin(request: Request, permission: str = "super_admin") -> dict:
    settings = get_settings()
    presented = request.headers.get("x-admin-token", "")
    super_token = derive_admin_token(settings.bot_token, settings.admin_id)
    if hmac.compare_digest(presented, super_token):
        admin = {
            "telegram_user_id": settings.admin_id,
            "role": "super_admin",
            "permissions": ["*"],
        }
    else:
        if not presented:
            raise HTTPException(status_code=401, detail="Admin authorization required")
        database = request.app.state.database
        admin = await database.admins.find_one({
            "token_hash": hash_api_key(presented),
            "active": True,
        })
        if not admin:
            raise HTTPException(status_code=401, detail="Invalid or inactive admin token")
        expires_at = admin.get("expires_at")
        if expires_at:
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if expires_at <= datetime.now(timezone.utc):
                raise HTTPException(status_code=401, detail="Admin token expired")
        if admin.get("role") not in ROLE_PERMISSIONS:
            raise HTTPException(status_code=403, detail="Admin role is invalid")
        admin["permissions"] = admin.get("permissions") or sorted(ROLE_PERMISSIONS[admin["role"]])

    permissions = set(admin.get("permissions", []))
    if "*" not in permissions and permission not in permissions:
        await _log_activity(request, admin, "denied")
        raise HTTPException(status_code=403, detail="Admin role lacks the required permission")

    request.state.admin = admin
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        await _log_activity(request, admin, "allowed")
    return admin
