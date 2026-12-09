"""main.py - the front door (file 3 of 3). Every request from the frontend arrives here.

1. Guard (core.py) wraps everything: size limit, content type, throttling, security headers.
2. The Firebase login token is checked once per request (auth_user).
3. The request goes to the function in logic.py for that route.

Run locally: uvicorn main:app --reload
"""
import os

from fastapi import Body, Depends, FastAPI, File, Header, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as HTTPError

import core
import logic

# No docs/openapi pages: they would show attackers every route.
app = FastAPI(title="FarmLink API", docs_url=None, redoc_url=None, openapi_url=None)

app.add_middleware(core.Guard)
# Only needed if the frontend is hosted on another address: list it in ALLOWED_ORIGINS.
# Added last = outermost, so even Guard's error replies carry the CORS headers.
origins = [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", "").split(",")
           if o.strip() and o.strip() != "*"]
if origins:
    app.add_middleware(CORSMiddleware, allow_origins=origins,
                       allow_methods=["GET", "POST", "DELETE"],
                       allow_headers=["Authorization", "Content-Type"], max_age=600)


def auth_user(authorization: str = Header(default=None)):
    return core.verify_token(authorization)


RATES = {"write": (30, 60), "message": (40, 60), "upload": (10, 60), "profile": (10, 60)}


def _limit(user, bucket):
    if bucket:
        core.rate_limit(core.get_store(), user["uid"], bucket, *RATES[bucket])


def _public(fn, bucket):
    def endpoint():
        return fn(core.get_store(), None, {})
    return endpoint


def _get(fn, bucket):
    def endpoint(user: dict = Depends(auth_user)):
        return fn(core.get_store(), user, {})
    return endpoint


def _post(fn, bucket):
    def endpoint(data: dict = Body(...), user: dict = Depends(auth_user)):
        _limit(user, bucket)
        return fn(core.get_store(), user, data)
    return endpoint


def _by_id(fn, bucket):
    def endpoint(item_id: str, user: dict = Depends(auth_user)):
        _limit(user, bucket)
        return fn(core.get_store(), user, {"id": item_id})
    return endpoint


# (kind, method, path, function, rate-limit bucket)
ROUTES = [
    ("public", "GET",    "/api/equipment",                              logic.equipment_list,        None),
    ("post",   "POST",   "/api/equipment/create",                       logic.equipment_create,      "write"),
    ("id",     "DELETE", "/api/equipment/{item_id}",                    logic.equipment_delete,      "write"),
    ("get",    "GET",    "/api/needs",                                  logic.needs_list,            None),
    ("post",   "POST",   "/api/needs/create",                           logic.needs_create,          "write"),
    ("id",     "DELETE", "/api/needs/{item_id}",                        logic.needs_delete,          "write"),
    ("post",   "POST",   "/api/profile/create",                         logic.profile_create,        "profile"),
    ("get",    "GET",    "/api/profile/me",                             logic.profile_me,            None),
    ("get",    "GET",    "/api/bookings",                               logic.bookings_list,         None),
    ("post",   "POST",   "/api/bookings/request",                       logic.booking_request,       "write"),
    ("post",   "POST",   "/api/bookings/respond",                       logic.booking_respond,       "write"),
    ("get",    "GET",    "/api/messages/conversations",                 logic.conversations_list,    None),
    ("post",   "POST",   "/api/messages/conversations/open",            logic.conversation_open,     "write"),
    ("id",     "GET",    "/api/messages/conversations/{item_id}/messages", logic.conversation_messages, None),
    ("post",   "POST",   "/api/messages/send",                          logic.send_message,          "message"),
]
KINDS = {"public": _public, "get": _get, "post": _post, "id": _by_id}
for kind, method, path, fn, bucket in ROUTES:
    app.add_api_route(path, KINDS[kind](fn, bucket), methods=[method])


@app.post(core.UPLOAD_PATH)
def upload(file: UploadFile = File(...), user: dict = Depends(auth_user)):
    _limit(user, "upload")
    raw = file.file.read(core.UPLOAD_MAX + 1)
    return logic.upload_image(core.get_store(), user, raw, file.content_type or "")


@app.get("/api/health")
def health():
    return {"status": "ok"}


# ---- every error becomes clean JSON: {"detail": "one clear sentence"} ----
@app.exception_handler(core.ApiError)
async def api_error(request, exc):
    return JSONResponse({"detail": exc.message}, status_code=exc.status, headers=exc.headers)


@app.exception_handler(RequestValidationError)
async def bad_request(request, exc):
    return JSONResponse({"detail": "Invalid request."}, status_code=400)


@app.exception_handler(HTTPError)
async def http_error(request, exc):
    msgs = {404: "Not found.", 405: "Method not allowed.", 413: "Request is too large."}
    return JSONResponse({"detail": msgs.get(exc.status_code, "Invalid request.")},
                        status_code=exc.status_code)
# Unexpected crashes are caught by Guard: logged with a reference id, the user sees a generic message.

