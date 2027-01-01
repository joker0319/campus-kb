"""登录（邮箱验证码）与用户角色管理路由。"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from .. import auth as auth_service, mail, users as users_store
from ..deps import AdminDep, AuthUserDep, enforce_rate_limit
from ..schemas import (
    AuthCodeRequest,
    AuthCodeResponse,
    AuthMeResponse,
    AuthSession,
    AuthVerifyRequest,
    UserListResponse,
    UserOut,
    UserRoleRequest,
)

router = APIRouter()


@router.post("/api/auth/code", response_model=AuthCodeResponse)
def auth_code(req: AuthCodeRequest, request: Request) -> AuthCodeResponse:
    """获取邮箱登录验证码。开发环境把验证码放在 dev_code 里回显，便于本地联调。"""
    enforce_rate_limit(request, "auth_code")
    try:
        result = auth_service.request_code(req.email)
    except mail.MailError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=429 if "频繁" in str(exc) else 400, detail=str(exc)) from exc
    return AuthCodeResponse(**result)


@router.post("/api/auth/verify", response_model=AuthSession)
def auth_verify(req: AuthVerifyRequest, request: Request) -> AuthSession:
    """校验验证码，签发带角色的登录 token（首次登录自动建用户）。"""
    enforce_rate_limit(request, "auth_verify")
    try:
        token, expires_at = auth_service.verify_code(req.email, req.code)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return AuthSession(
        email=req.email.strip().lower(),
        role=auth_service.token_role(token) or users_store.DEFAULT_ROLE,
        token=token,
        expiresAt=expires_at,
        dev=auth_service.dev_mode(),
    )


@router.get("/api/auth/me", response_model=AuthMeResponse)
def auth_me(user: AuthUserDep) -> AuthMeResponse:
    """当前登录态（含当前角色）；token 无效、过期返回 401。"""
    return AuthMeResponse(email=user.email, role=user.role)


@router.post("/api/auth/logout")
def auth_logout() -> dict[str, bool]:
    """无状态 token：登出由前端丢弃本地 token，这里只给一个成功应答。"""
    return {"ok": True}


@router.get("/api/admin/users", response_model=UserListResponse)
def admin_list_users(_admin: AdminDep) -> UserListResponse:
    rows = users_store.list_users()
    return UserListResponse(total=len(rows), users=[UserOut(**row) for row in rows])


@router.post("/api/admin/users/{email}/role", response_model=UserOut)
def admin_set_user_role(email: str, req: UserRoleRequest, _admin: AdminDep) -> UserOut:
    """改用户角色，立即生效（鉴权按 users 表当前角色判定）；不允许降级最后一名管理员。"""
    try:
        row = users_store.set_role(email, req.role)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return UserOut(**row)
