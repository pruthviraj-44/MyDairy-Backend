"""HTTP API (versioned under /api/v1). Thin layer: validation + auth, all rules live in the services."""
from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session
from starlette.middleware.cors import CORSMiddleware

from . import content
from . import push as phone_push
from .admin_api import admin_router
from .auth import AuthService, DemoOtpSender, OtpSender, user_dict
from .config import Settings, load_settings
from .db import make_engine, make_session_factory, run_migrations
from .errors import DomainError
from .locations import LocationService
from .schema import Media, User, utcnow
from .service import DairyService
from .staff import StaffService

log = logging.getLogger("mydairy.api")
API_VERSION = "v1"


class OtpRequestIn(BaseModel):
    phone: str = Field(max_length=20)


class OtpVerifyIn(BaseModel):
    challenge_id: str = Field(max_length=40)
    otp: str = Field(pattern=r"^\d{6}$")


class RefreshIn(BaseModel):
    refresh_token: str = Field(max_length=200)


class OpIn(BaseModel):
    op_id: str = Field(max_length=40)
    type: str = Field(max_length=40)
    payload: dict[str, Any] = {}


class PushIn(BaseModel):
    ops: list[OpIn] = Field(max_length=200)


def _err(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": code, "message": message}})


def create_app(settings: Settings | None = None, migrate: bool = True, otp_sender: OtpSender | None = None,
               push_sender: phone_push.Sender | None = None) -> FastAPI:
    cfg = settings or load_settings()
    if migrate:
        run_migrations(cfg.database_url)
    engine = make_engine(cfg.database_url)
    sf = make_session_factory(engine)
    locations = LocationService(cfg.locations_db)
    # Production: pass a real SMS sender as `otp_sender`; the demo sender delivers nothing.
    auth = AuthService(cfg, otp_sender or DemoOtpSender())
    dairy = DairyService(locations)
    if cfg.demo_mode:
        with sf() as s0:
            content.seed_samples(s0)

    app = FastAPI(title="MyDairy API", version="1.0.0", docs_url=None if cfg.is_production else "/api/docs",
                  openapi_url=None if cfg.is_production else "/api/openapi.json", redoc_url=None)
    app.state.settings, app.state.session_factory, app.state.engine = cfg, sf, engine
    # Phone push: a background thread sends new notifications (not in tests, which call push.deliver_due themselves).
    pusher = phone_push.PushWorker(sf, push_sender or phone_push.expo_sender)
    app.state.pusher = pusher
    if cfg.push_enabled and cfg.env != "test":
        app.add_event_handler("startup", pusher.start)
        app.add_event_handler("shutdown", pusher.stop)
    # Browser origins: the web app (CORS_ORIGINS) and the admin panel (ADMIN_PANEL_ORIGINS). Bearer tokens, no cookies.
    app.add_middleware(CORSMiddleware, allow_origins=[*cfg.cors_origins, *cfg.admin_panel_origins], allow_credentials=False,
                       allow_methods=["GET", "POST", "PATCH", "DELETE"], allow_headers=["Authorization", "Content-Type"])

    @app.exception_handler(DomainError)
    async def _domain(_: Request, e: DomainError):
        return _err(e.status, e.code, e.message)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, e: RequestValidationError):
        return _err(422, "validation_error", "Some of the submitted data is not valid")

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, e: Exception):
        log.exception("Unhandled error on %s %s", request.method, request.url.path)
        return _err(500, "server_error", "Something went wrong on the server")

    def db():
        with sf() as s:
            yield s

    def current_user(authorization: str = Header(default=""), s: Session = Depends(db)) -> User:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise DomainError("unauthorized", "Please sign in again", 401)
        user = auth.user_from_access(s, token)
        now = utcnow()
        if user.last_seen_at is None or now - user.last_seen_at > timedelta(minutes=5):  # "last sync" in the admin panel
            user.last_seen_at = now
            s.commit()
        return user

    def base_url(request: Request) -> str:
        return cfg.public_base_url or str(request.base_url).rstrip("/")

    r = APIRouter(prefix=f"/api/{API_VERSION}")

    @r.get("/health")
    def health(s: Session = Depends(db)):
        s.execute(text("select 1"))
        return {"status": "ok", "api": API_VERSION, "env": cfg.env, "demo_mode": cfg.demo_mode}

    # ---- auth ----
    @r.post("/auth/otp/request")
    def otp_request(body: OtpRequestIn, request: Request, s: Session = Depends(db)):
        return auth.request_otp(s, body.phone, request.client.host if request.client else "")

    @r.post("/auth/otp/verify")
    def otp_verify(body: OtpVerifyIn, s: Session = Depends(db)):
        return auth.verify_otp(s, body.challenge_id, body.otp)

    @r.post("/auth/refresh")
    def refresh(body: RefreshIn, s: Session = Depends(db)):
        return auth.refresh(s, body.refresh_token)

    @r.post("/auth/logout")
    def logout(body: RefreshIn, s: Session = Depends(db)):
        auth.logout(s, body.refresh_token)
        return {"ok": True}

    @r.post("/auth/logout-all")
    def logout_all(user: User = Depends(current_user), s: Session = Depends(db)):
        auth.logout_all(s, user)
        return {"ok": True}

    @r.get("/me")
    def me(user: User = Depends(current_user)):
        return user_dict(user)

    @r.patch("/me")
    def update_me(body: dict[str, Any], user: User = Depends(current_user), s: Session = Depends(db)):
        return user_dict(dairy.update_profile(s, user, body))

    # ---- locations (Maharashtra reference data) ----
    @r.get("/locations/states")
    def states(_: User = Depends(current_user)):
        return {"items": locations.states()}

    @r.get("/locations/districts")
    def districts(_: User = Depends(current_user)):
        return {"items": locations.districts()}

    @r.get("/locations/talukas")
    def talukas(district_code: str = Query(max_length=10), _: User = Depends(current_user)):
        return {"items": locations.talukas(district_code)}

    @r.get("/locations/villages")
    def villages(taluka_code: str = Query(max_length=10), q: str = Query("", max_length=60), limit: int = Query(100, ge=1, le=500),
                 offset: int = Query(0, ge=0), _: User = Depends(current_user)):
        return {"items": locations.villages(taluka_code, q, limit, offset)}

    # ---- setup & dairy ----
    @r.post("/setup")
    def setup(body: dict[str, Any], user: User = Depends(current_user), s: Session = Depends(db)):
        d = dairy.setup(s, user, body)
        return {"dairy": d, "user": user_dict(user)}

    @r.get("/dairy")
    def get_dairy(user: User = Depends(current_user), s: Session = Depends(db)):
        return dairy.get_dairy(s, user)

    @r.patch("/dairy")
    def update_dairy(body: dict[str, Any], user: User = Depends(current_user), s: Session = Depends(db)):
        return dairy.update_dairy(s, user, body)

    @r.get("/rates")
    def rates(user: User = Depends(current_user), s: Session = Depends(db)):
        if user.dairy_id is None:
            raise DomainError("setup_required", "Complete the dairy setup first", 409)
        return {"configs": dairy.rate_configs(s, user.dairy_id)}

    # ---- subscription & collectors ----
    @r.get("/subscription")
    def subscription(user: User = Depends(current_user), s: Session = Depends(db)):
        return dairy.subscription(s, user)

    @r.get("/plans")
    def plans(user: User = Depends(current_user), s: Session = Depends(db)):
        return dairy.plans(s, user)

    @r.get("/subscription/payments")
    def subscription_payments(user: User = Depends(current_user), s: Session = Depends(db)):
        return dairy.subscription_payments(s, user)

    @r.post("/subscription/payments")
    def request_payment(body: dict[str, Any], user: User = Depends(current_user), s: Session = Depends(db)):
        return dairy.request_payment(s, user, body)

    @r.get("/dairy/collectors")
    def list_collectors(user: User = Depends(current_user), s: Session = Depends(db)):
        return dairy.list_collectors(s, user)

    @r.post("/dairy/collectors")
    def add_collector(body: dict[str, Any], user: User = Depends(current_user), s: Session = Depends(db)):
        return dairy.add_collector(s, user, body)

    @r.patch("/dairy/collectors/{collector_id}")
    def update_collector(collector_id: int, body: dict[str, Any], user: User = Depends(current_user), s: Session = Depends(db)):
        return dairy.update_collector(s, user, collector_id, body)

    # ---- reads ----
    @r.get("/customers")
    def customers(q: str = Query("", max_length=60), active: bool | None = None, limit: int = Query(50, ge=1, le=200),
                  offset: int = Query(0, ge=0), user: User = Depends(current_user), s: Session = Depends(db)):
        return dairy.list_customers(s, user, q, active, limit, offset)

    @r.get("/customers/{customer_id}/ledger")
    def ledger(customer_id: str, limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
               user: User = Depends(current_user), s: Session = Depends(db)):
        return dairy.customer_ledger(s, user, customer_id, limit, offset)

    @r.get("/collections")
    def collections(start: date | None = None, end: date | None = None, customer_id: str | None = Query(None, max_length=40),
                    limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0),
                    user: User = Depends(current_user), s: Session = Depends(db)):
        return dairy.list_collections(s, user, start, end, customer_id, limit, offset)

    # ---- sync: every write is an idempotent operation ----
    @r.post("/sync/push")
    def push(body: PushIn, user: User = Depends(current_user), s: Session = Depends(db)):
        return {"results": [dairy.apply_op(s, user, op.model_dump()) for op in body.ops]}

    @r.get("/sync/pull")
    def pull(since: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=1000), user: User = Depends(current_user), s: Session = Depends(db)):
        return dairy.pull(s, user, since, limit)

    # ---- company content: private ads + notifications ----
    @r.get("/content")
    def get_content(request: Request, response: Response, since_id: int = Query(0, ge=0), user: User = Depends(current_user),
                    s: Session = Depends(db)):
        response.headers["Cache-Control"] = "no-store"  # ad changes must show on the next refresh
        return content.content_for(s, user, since_id, base_url(request))

    # ---- phone push notifications ----
    @r.post("/push/token")
    def push_token(body: dict[str, Any], user: User = Depends(current_user), s: Session = Depends(db)):
        """Saves this phone's Expo push token (sent after sign-in and on each app start)."""
        return phone_push.register(s, user, body)

    @r.post("/push/unregister")
    def push_unregister(body: dict[str, Any], user: User = Depends(current_user), s: Session = Depends(db)):
        """Stops pushes to this phone (sent before sign-out)."""
        return phone_push.unregister(s, user, str(body.get("token") or ""))

    @r.get("/media/{media_id}")
    def media(media_id: str, s: Session = Depends(db)):
        """Ad images. Public (the app's image loader sends no token); ids are random and never listed."""
        m = s.get(Media, media_id[:36])
        if not m:
            raise DomainError("not_found", "Not found", 404)
        return Response(m.data, media_type=m.content_type, headers={"Cache-Control": "public, max-age=31536000, immutable",
                                                                    "X-Content-Type-Options": "nosniff"})

    r.include_router(admin_router(db, StaffService(cfg), dairy, base_url, pusher.wake))
    app.include_router(r)
    return app
