"""logic.py - what each request does (file 2 of 3). Every function is (store, user, data) -> dict.
The server decides uid, owner, status and timestamps; extra fields from the browser are ignored."""
import base64
import os
import time

import core
from core import ApiError

ROLES = ("farmer", "owner")


def now_ms():
    return int(time.time() * 1000)


def _name(store, user):
    return store.get(f"users/{user['uid']}/name") or user["name"]


# ------------------------------ profile ------------------------------
def profile_create(store, user, data):
    old = store.get(f"users/{user['uid']}") or {}
    p = {"uid": user["uid"], "name": core.text(data, "name", 60, True, "Name"),
         "role": core.choice(data, "role", ROLES, "farmer", "Role"),
         "email": user["email"], "created_at": old.get("created_at") or now_ms()}
    store.set(f"users/{user['uid']}", p)
    return {"profile": p}


def profile_me(store, user, data):
    p = store.get(f"users/{user['uid']}")
    if not p:  # heals a signup whose profile sync failed
        return profile_create(store, user, {"name": user["name"], "role": "farmer"})
    return {"profile": p}


# ------------------------------ equipment ------------------------------
def _equipment_view(eid, e):
    v = dict(e)
    v["id"] = eid
    v["owner"] = e.get("owner_name") or "FarmLink member"
    for k, d in (("unit", "day"), ("rating", "New"), ("reviews", 0), ("distance", "Nearby"),
                 ("spec", "Not specified"), ("available", True), ("image", "")):
        v.setdefault(k, d)
    return v


def equipment_list(store, user, data):
    rows = [_equipment_view(k, v) for k, v in store.recent("equipment", "created_at", 200).items()]
    return {"equipment": sorted(rows, key=lambda r: r.get("created_at", 0), reverse=True)}


def equipment_create(store, user, data):
    eid = store.new_key("equipment")
    rec = {"id": eid, "title": core.text(data, "title", 100, True, "Title"),
           "category": core.text(data, "category", 50, True, "Category"),
           "price": core.price(data), "unit": "day",
           "location": core.text(data, "location", 100, True, "Location"),
           "condition": core.text(data, "condition", 30) or "Good",
           "description": core.text(data, "description", 1000),
           "image": core.https_url(data, "image"), "available": True,
           "owner_id": user["uid"], "owner_name": _name(store, user), "created_at": now_ms()}
    store.set(f"equipment/{eid}", rec)
    return {"equipment": _equipment_view(eid, rec)}


def _delete_own(store, user, kind, data):
    pid = core.ident(data.get("id"), "post id")
    post = store.get(f"{kind}/{pid}")
    if not post:
        raise ApiError(404, "Post not found.")
    if post.get("owner_id") != user["uid"]:
        raise ApiError(403, "You can only delete your own posts.")
    store.delete(f"{kind}/{pid}")
    return {"deleted": True, "id": pid}


def equipment_delete(store, user, data):
    return _delete_own(store, user, "equipment", data)


# ------------------------------ needs ------------------------------
def needs_list(store, user, data):
    rows = [{**v, "id": k} for k, v in store.where("needs", "owner_id", user["uid"]).items()]
    return {"needs": sorted(rows, key=lambda r: r.get("created_at", 0), reverse=True)}


def needs_create(store, user, data):
    nid = store.new_key("needs")
    name = _name(store, user)
    rec = {"id": nid, "title": core.text(data, "title", 100, True, "Title"),
           "location": core.text(data, "location", 100, True, "Location"),
           "date": core.text(data, "date", 20), "duration": core.text(data, "duration", 50),
           "description": core.text(data, "description", 1000), "status": "open",
           "owner_id": user["uid"], "owner_name": name, "owner": name, "created_at": now_ms()}
    store.set(f"needs/{nid}", rec)
    return {"need": rec}


def needs_delete(store, user, data):
    return _delete_own(store, user, "needs", data)


# ------------------------------ bookings ------------------------------
def booking_request(store, user, data):
    uid = user["uid"]
    eid = core.ident(data.get("equipment_id"), "equipment id")
    start = core.future_date(data, "date", "Start date")
    days = core.integer(data, "duration", 1, 365, "Duration")
    eq = store.get(f"equipment/{eid}")
    if not eq:
        raise ApiError(404, "This equipment no longer exists.")
    if not eq.get("available", True):
        raise ApiError(409, "This equipment is currently unavailable.")
    if eq["owner_id"] == uid:
        raise ApiError(400, "You cannot book your own equipment.")
    if store.get(f"pending_bookings/{uid}/{eid}"):
        raise ApiError(409, "You already have a pending request for this equipment.")
    bid = store.new_key("bookings")
    rec = {"id": bid, "equipment_id": eid, "title": eq["title"], "price": eq["price"],
           "owner_id": eq["owner_id"], "owner": eq.get("owner_name", ""),
           "farmer_id": uid, "farmer_name": _name(store, user),
           "date": start, "duration": days, "status": "pending", "created_at": now_ms()}
    store.update({f"bookings/{bid}": rec, f"user_bookings/{uid}/{bid}": True,
                  f"user_bookings/{eq['owner_id']}/{bid}": True,
                  f"pending_bookings/{uid}/{eid}": bid})
    return {"booking": {**rec, "direction": "sent"}}


def bookings_list(store, user, data):
    uid, out = user["uid"], []
    for bid in (store.get(f"user_bookings/{uid}") or {}):
        b = store.get(f"bookings/{bid}")
        if b:
            out.append({**b, "id": bid, "direction": "sent" if b["farmer_id"] == uid else "received"})
    return {"bookings": sorted(out, key=lambda r: r.get("created_at", 0), reverse=True)}


def booking_respond(store, user, data):
    bid = core.ident(data.get("booking_id"), "booking id")
    status = core.choice(data, "status", ("accepted", "declined"), None, "Status")
    b = store.get(f"bookings/{bid}")
    if not b:
        raise ApiError(404, "Booking not found.")
    if b["owner_id"] != user["uid"]:
        raise ApiError(403, "Only the equipment owner can respond to this request.")
    if b["status"] != "pending":
        raise ApiError(409, f"This request was already {b['status']}.")
    store.update({f"bookings/{bid}/status": status, f"bookings/{bid}/updated_at": now_ms(),
                  f"pending_bookings/{b['farmer_id']}/{b['equipment_id']}": None})
    return {"booking": {**b, "status": status, "direction": "received"}}


# ------------------------------ messages ------------------------------
def _conv_view(cid, c, uid):
    other = next((u for u in c.get("participants", {}) if u != uid), "")
    return {"id": cid, "other_user_id": other,
            "other_user_name": (c.get("names") or {}).get(other, "FarmLink user"),
            "last_message": c.get("last_message", ""), "updated_at": c.get("updated_at", 0),
            "unread_count": (c.get("unread") or {}).get(uid, 0), "post_title": c.get("post_title", "")}


def _member(store, uid, cid):
    c = store.get(f"conversations/{cid}")
    if not c or uid not in (c.get("participants") or {}):
        raise ApiError(404, "Conversation not found.")
    return c


def conversation_open(store, user, data):
    uid = user["uid"]
    other = core.ident(data.get("user_id"), "user id")
    if other == uid:
        raise ApiError(400, "You cannot message yourself.")
    other_profile = store.get(f"users/{other}")
    if not other_profile:
        raise ApiError(404, "That user does not exist.")
    post_id = data.get("post_id")
    post_type = data.get("post_type")
    title = ""
    if post_id and post_type in ("equipment", "needs"):
        title = (store.get(f"{post_type}/{core.ident(post_id, 'post id')}") or {}).get("title", "")
    cid = "_".join(sorted([uid, other]))
    c = store.get(f"conversations/{cid}")
    if not c:
        c = {"participants": {uid: True, other: True},
             "names": {uid: _name(store, user), other: other_profile.get("name", "FarmLink user")},
             "last_message": "", "updated_at": now_ms(), "post_title": title}
        store.update({f"conversations/{cid}": c, f"user_conversations/{uid}/{cid}": True,
                      f"user_conversations/{other}/{cid}": True})
    elif title:
        store.set(f"conversations/{cid}/post_title", title)
        c["post_title"] = title
    return {"conversation": _conv_view(cid, c, uid)}


def conversations_list(store, user, data):
    rows = []
    for cid in (store.get(f"user_conversations/{user['uid']}") or {}):
        c = store.get(f"conversations/{cid}")
        if c:
            rows.append(_conv_view(cid, c, user["uid"]))
    return {"conversations": sorted(rows, key=lambda r: r["updated_at"], reverse=True)}


def conversation_messages(store, user, data):
    cid = core.ident(data.get("id"), "conversation id", 300)
    _member(store, user["uid"], cid)
    msgs = store.get(f"messages/{cid}") or {}
    store.set(f"conversations/{cid}/unread/{user['uid']}", 0)
    rows = [{"id": k, **v} for k, v in msgs.items()]
    return {"messages": sorted(rows, key=lambda r: r.get("created_at", 0))}


def send_message(store, user, data):
    uid = user["uid"]
    cid = core.ident(data.get("conversation_id"), "conversation id", 300)
    msg = core.text(data, "message", 1000, True, "Message")
    c = _member(store, uid, cid)
    other = next(u for u in c["participants"] if u != uid)
    core.rate_limit(store, uid, f"msg_to_{other}", 20, 60)      # per recipient
    mid, t = store.new_key(f"messages/{cid}"), now_ms()
    out = {"sender_id": uid, "message": msg, "created_at": t}
    store.update({f"messages/{cid}/{mid}": out, f"conversations/{cid}/last_message": msg[:120],
                  f"conversations/{cid}/updated_at": t})
    store.incr(f"conversations/{cid}/unread/{other}")
    return {"message": {"id": mid, **out}}


# ------------------------------ image upload (ImgBB) ------------------------------
def upload_image(store, user, raw, content_type):
    core.validate_image(raw, content_type)
    key = os.environ.get("IMGBB_API_KEY")
    if not key:
        raise ApiError(503, "Image upload is not configured on the server.")
    import requests
    try:
        r = requests.post("https://api.imgbb.com/1/upload", params={"key": key},
                          data={"image": base64.b64encode(raw).decode()}, timeout=25)
        r.raise_for_status()
        info = r.json()["data"]
        return {"url": info.get("url") or info["display_url"]}
    except Exception:  # never put the key in an error message
        raise ApiError(502, "Image upload failed. Please try again.")
