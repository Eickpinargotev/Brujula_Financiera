"""Páginas HTML: login, logout y el dashboard protegido."""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Form, Request, Response, status
from fastapi.responses import HTMLResponse, RedirectResponse

from brujula.config.settings import get_settings
from brujula.core.security import verify_password
from brujula.services.movement_inputs import MAX_MOVEMENT_DESCRIPTION
from brujula.web import auth
from brujula.web.templating import templates

router = APIRouter(include_in_schema=False)


@router.get("/login", response_class=HTMLResponse)
async def login_form(request: Request, proyecto: int = 0, suscripcion: int = 0) -> Response:
    if auth.is_authenticated(request):
        return RedirectResponse("/" + project_query(proyecto, suscripcion),
                                status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(request, "login.html", {
        "error": None, "proyecto": proyecto, "suscripcion": suscripcion,
    })


def project_query(project: int, subscription: int) -> str:
    if project <= 0:
        return ""
    return "?" + urlencode({"proyecto": project, "suscripcion": subscription})


@router.post("/login")
async def login_submit(
    request: Request, password: str = Form(""),
    proyecto: int = Form(0), suscripcion: int = Form(0),
) -> Response:
    settings = get_settings()
    context = {"proyecto": proyecto, "suscripcion": suscripcion}

    if not auth.login_allowed(request):
        return templates.TemplateResponse(
            request,
            "login.html",
            {**context, "error": "Demasiados intentos. Espera unos minutos."},
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    if not verify_password(password, settings.dashboard_password):
        auth.register_failed_attempt(request)
        return templates.TemplateResponse(
            request,
            "login.html",
            {**context, "error": "Contraseña incorrecta."},
            status_code=status.HTTP_401_UNAUTHORIZED,
        )

    auth.reset_attempts(request)
    response = RedirectResponse("/" + project_query(proyecto, suscripcion),
                                status_code=status.HTTP_303_SEE_OTHER)
    auth.set_session_cookie(response, settings)
    return response


@router.get("/logout")
async def logout() -> RedirectResponse:
    response = RedirectResponse("/login", status_code=status.HTTP_303_SEE_OTHER)
    auth.clear_session_cookie(response)
    return response


@router.get("/", response_class=HTMLResponse)
async def dashboard(request: Request, proyecto: int = 0, suscripcion: int = 0) -> Response:
    if not auth.is_authenticated(request):
        return RedirectResponse("/login" + project_query(proyecto, suscripcion),
                                status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(
        request, "dashboard.html", {"max_movement_description": MAX_MOVEMENT_DESCRIPTION}
    )
