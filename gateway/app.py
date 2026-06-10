"""API gateway (spec §11, arrows 1-4, 7, 8). Stateless apart from its own sockets, so replicas scale freely.

    uvicorn gateway.app:app --port 8000

WS /ws/driver   up:   {"type":"register","driver_ids":[..]}
                      {"type":"pings","pings":[[d,lat,lng,seq,t_ms], ...]}       batched, ~every tick
                      {"type":"accept","driver_id":..,"ride_id":..}           within the 15 s offer lease
                      {"type":"trip_done","driver_id":..,"ride_id":..}
                down: {"type":"assignment","driver_id","ride_id","pickup":[lat,lng],"dropoff"?,"eta_s"}
                      {"type":"accept_ack","driver_id","ride_id","ok"}       ok=false: the offer lapsed
                      {"type":"trip_done_ack","ride_id","ok"}
                      {"type":"reposition","driver_id","target":[lat,lng],"to"}   drive there if still idle
WS /ws/ops      down: {"type":"hexes"|"kpis"|"match"|"forecast"|"reposition"|"chaos","data":...}; on connect the recent matches and the
                      latest kpis and hexes are sent first. Each client has a bounded queue: a slow
                      browser drops frames instead of slowing everyone else.
POST /rides     {lat,lng[,dropoff_lat,dropoff_lng]} -> 202 {ride_id}
GET  /rides/{id}, GET /rides/{id}/explain, GET /hexes?res=9|8|7, GET /kpis, GET /healthz, GET /metrics
POST /runs      policy lab: queue a replay {day, start, hours, speed, matching, cost, reposition, seed, label?}
GET  /runs      recorded runs (protocol + lab) with metrics, plus the active and queued requests
GET  /runs/{id} one run or request; POST /runs/{id}/cancel
POST /chaos     {type: kill|burst|reorder|heal, hex?, pct?, duration_s?} on the live demo (core/chaos.py)
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from typing import Literal

import redis.asyncio as aioredis
from fastapi import FastAPI, HTTPException, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field, field_validator, model_validator

from core import chaos, config, metrics
from core.config import LAT_MAX, LAT_MIN, LNG_MAX, LNG_MIN
from core.scripts import AsyncScripts, ride_key

log = logging.getLogger("gateway")

PINGS, RIDES, EVENTS = "stream:pings", "stream:rides", "stream:events"
OFFERS, HEXES, KPIS = "ch:offers", "ch:hexes", "ch:kpis"
FORECAST, REPOSITION = "ch:forecast", "ch:reposition"
CHAOS_CH = "ch:chaos"
RIDE_TTL_S = 24 * 3600
OPS_QUEUE = 8           # frames buffered per dashboard client before the oldest is dropped
RECENT_MATCHES = 40


def in_nyc(lat: float, lng: float) -> bool:
    return LAT_MIN <= lat <= LAT_MAX and LNG_MIN <= lng <= LNG_MAX


def now_ms() -> int:
    return int(time.time() * 1000)


class DriverSockets:
    """Which socket on THIS replica holds which driver. Offers for drivers elsewhere are ignored here."""

    def __init__(self):
        self.by_driver: dict[str, WebSocket] = {}

    def register(self, ws: WebSocket, ids: list[str]) -> None:
        for d in ids:
            self.by_driver[d] = ws

    def drop(self, ws: WebSocket) -> None:
        for d in [d for d, w in self.by_driver.items() if w is ws]:
            del self.by_driver[d]

    async def deliver(self, msg: dict) -> bool:
        ws = self.by_driver.get(msg.get("driver_id", ""))
        if ws is None:
            return False
        try:
            await ws.send_json(msg)
            return True
        except Exception:  # noqa: BLE001 - socket died between lookup and send
            self.drop(ws)
            return False


class OpsHub:
    """Broadcast to dashboard sockets. Frames are serialised once; each client drains its own queue."""

    def __init__(self):
        self.clients: set[asyncio.Queue] = set()
        self.recent: deque[str] = deque(maxlen=RECENT_MATCHES)

    def broadcast(self, frame: str) -> None:
        for q in self.clients:
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            q.put_nowait(frame)


def _frame(kind: str, data: str) -> str:
    return '{"type":"%s","data":%s}' % (kind, data)


async def _fan_out(r: aioredis.Redis, sockets: DriverSockets, ops: OpsHub) -> None:
    pubsub = r.pubsub()
    await pubsub.subscribe(OFFERS, HEXES, KPIS, FORECAST, REPOSITION, CHAOS_CH)
    try:
        async for m in pubsub.listen():
            if m["type"] != "message":
                continue
            channel, data = m["channel"], m["data"]
            if channel == OFFERS:
                with contextlib.suppress(ValueError):
                    await sockets.deliver(json.loads(data))
                frame = _frame("match", data)
                ops.recent.append(frame)
                ops.broadcast(frame)
            elif channel == HEXES:
                ops.broadcast(_frame("hexes", data))
            elif channel == KPIS:
                ops.broadcast(_frame("kpis", data))
            elif channel == FORECAST:
                ops.broadcast(_frame("forecast", data))
            elif channel == CHAOS_CH:
                ops.broadcast(_frame("chaos", data))
            elif channel == REPOSITION:
                with contextlib.suppress(ValueError):
                    batch = json.loads(data)
                    for m in batch.get("moves", []):
                        await sockets.deliver({"type": "reposition", "driver_id": m["driver_id"],
                                               "target": [m["lat"], m["lng"]], "to": m["to"]})
                    ops.broadcast(_frame("reposition", json.dumps(
                        {"t": batch.get("t"), "n": len(batch.get("moves", [])),
                         "flows": [[m["from"], m["to"]] for m in batch.get("moves", [])]}, separators=(",", ":"))))
    finally:
        await pubsub.aclose()


@asynccontextmanager
async def lifespan(app: FastAPI):
    r = aioredis.Redis.from_url(config.REDIS_URL, decode_responses=True)
    app.state.r = r
    app.state.scripts = AsyncScripts(r)
    app.state.sockets = DriverSockets()
    app.state.ops = OpsHub()
    fan_out = asyncio.create_task(_fan_out(r, app.state.sockets, app.state.ops))
    yield
    fan_out.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await fan_out
    await r.aclose()


app = FastAPI(title="HexDispatch gateway", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=os.environ.get("CORS_ORIGINS", "http://localhost:3000").split(","),
    allow_methods=["GET", "POST"],                     # POST /runs and /runs/{id}/cancel from the lab
    allow_headers=["*"],
)


# ---- REST -----------------------------------------------------------------
class RideRequest(BaseModel):
    lat: float = Field(ge=LAT_MIN, le=LAT_MAX)
    lng: float = Field(ge=LNG_MIN, le=LNG_MAX)
    dropoff_lat: float | None = Field(None, ge=LAT_MIN, le=LAT_MAX)
    dropoff_lng: float | None = Field(None, ge=LNG_MIN, le=LNG_MAX)


@app.post("/rides", status_code=202)
async def create_ride(req: RideRequest) -> dict:
    r: aioredis.Redis = app.state.r
    ride_id = uuid.uuid4().hex[:16]
    t = now_ms()
    ride = {"status": "queued", "lat": req.lat, "lng": req.lng, "t_req": t, "attempts": 0}
    if req.dropoff_lat is not None and req.dropoff_lng is not None:
        ride.update(dlat=req.dropoff_lat, dlng=req.dropoff_lng)
    async with r.pipeline(transaction=True) as pipe:
        pipe.hset(ride_key(ride_id), mapping=ride)
        pipe.expire(ride_key(ride_id), RIDE_TTL_S)
        pipe.xadd(RIDES, {"ride_id": ride_id, "lat": req.lat, "lng": req.lng, "t": t}, maxlen=100_000, approximate=True)
        await pipe.execute()
    metrics.rides_requested.inc()
    return {"ride_id": ride_id}


# ---- policy lab ------------------------------------------------------------
LAB_QUEUE, LAB_ACTIVE, RUNS_INDEX = "lab:queue", "lab:active", "runs:index"
LAB_MAX_QUEUED = 5
LAB_DAYS = (date(2016, 6, 1), date(2016, 6, 30))       # the test month: the models never trained on it


class RunRequest(BaseModel):
    day: date = date(2016, 6, 7)
    start: str = Field("07:00", pattern=r"^\d{2}:(00|15|30|45)$")
    hours: float = Field(2.0, ge=1.0, le=3.0)
    speed: Literal[10, 20] = 10
    matching: Literal["greedy", "batch"] = "batch"
    cost: Literal["distance", "eta"] = "eta"
    reposition: bool = False
    seed: int = Field(1, ge=1, le=99)
    label: str = Field("", max_length=40)

    @field_validator("day")
    @classmethod
    def _june(cls, d: date) -> date:
        if not LAB_DAYS[0] <= d <= LAB_DAYS[1]:
            raise ValueError("pick a day in June 2016 (the held-out test month)")
        return d

    @model_validator(mode="after")
    def _window(self) -> "RunRequest":
        t0 = datetime.combine(self.day, datetime.strptime(self.start, "%H:%M").time())
        if t0 + timedelta(hours=self.hours) > datetime.combine(self.day, datetime.min.time()) + timedelta(days=1):
            raise ValueError("the window must end by midnight")
        return self


def _run_view(run_id: str, h: dict) -> dict:
    """run:{id} hash -> API shape (numbers parsed, metrics decoded)."""
    def num(k):
        try:
            return float(h[k])
        except (KeyError, ValueError):
            return None
    try:
        m = json.loads(h.get("metrics") or "null")
    except ValueError:
        m = None
    return {"id": run_id, "status": h.get("status"), "source": h.get("source"), "label": h.get("label") or "",
            "policy": h.get("policy"), "day": h.get("day"), "start": h.get("start"), "hours": num("hours"),
            "speed": num("speed"), "seed": num("seed"), "reposition": h.get("reposition") == "True",
            "progress": num("progress"), "sim_time": h.get("sim_time"), "requested": num("requested"),
            "requests": num("requests"), "metrics": m}


@app.post("/runs", status_code=202)
async def create_run(req: RunRequest) -> dict:
    r: aioredis.Redis = app.state.r
    if await r.llen(LAB_QUEUE) >= LAB_MAX_QUEUED:
        raise HTTPException(429, f"{LAB_MAX_QUEUED} runs already queued; wait for one to finish")
    rid = uuid.uuid4().hex[:10]
    body = req.model_dump(mode="json") | {"req": rid}
    async with r.pipeline(transaction=True) as pipe:
        pipe.hset(f"lab:req:{rid}", mapping={"status": "queued", "request": json.dumps(body), "queued": int(time.time())})
        pipe.expire(f"lab:req:{rid}", 7 * 86_400)
        pipe.rpush(LAB_QUEUE, json.dumps(body))
        pipe.llen(LAB_QUEUE)
        res = await pipe.execute()
    return {"request_id": rid, "position": res[-1] - 1 + (1 if await r.exists(LAB_ACTIVE) else 0)}


async def _request_view(r: aioredis.Redis, rid: str) -> dict | None:
    h = await r.hgetall(f"lab:req:{rid}")
    if not h:
        return None
    out = {"request_id": rid, "status": h.get("status"), "request": json.loads(h.get("request") or "{}"),
           "error": h.get("error"), "run": None}
    if h.get("run_id"):
        out["run"] = _run_view(h["run_id"], await r.hgetall(f"run:{h['run_id']}"))
    return out


@app.get("/runs")
async def list_runs(limit: int = 100) -> dict:
    r: aioredis.Redis = app.state.r
    ids = await r.zrevrange(RUNS_INDEX, 0, max(1, min(limit, 500)) - 1)
    async with r.pipeline(transaction=False) as pipe:
        for i in ids:
            pipe.hgetall(f"run:{i}")
        hashes = await pipe.execute()
    active = await r.get(LAB_ACTIVE)
    queued = [json.loads(x)["req"] for x in await r.lrange(LAB_QUEUE, 0, -1)]
    pending = [v for v in [await _request_view(r, q) for q in ([active] if active else []) + queued]
               if v and v["status"] in ("queued", "running")]
    return {"runs": [_run_view(i, h) for i, h in zip(ids, hashes) if h], "pending": pending}


@app.get("/runs/{run_id}")
async def get_run(run_id: str) -> dict:
    r: aioredis.Redis = app.state.r
    req = await _request_view(r, run_id)
    if req:
        return req
    h = await r.hgetall(f"run:{run_id}")
    if not h:
        raise HTTPException(404, "no such run or request")
    return _run_view(run_id, h)


@app.post("/runs/{run_id}/cancel")
async def cancel_run(run_id: str) -> dict:
    """A queued request is skipped; a running replay stops at its next progress tick (~2 s)."""
    r: aioredis.Redis = app.state.r
    req = await r.hgetall(f"lab:req:{run_id}")
    if req.get("status") == "queued":
        await r.hset(f"lab:req:{run_id}", "status", "cancelled")
        return {"cancelled": run_id, "was": "queued"}
    target = req.get("run_id") if req else run_id
    if not target or (await r.hget(f"run:{target}", "status")) != "running":
        raise HTTPException(409, "nothing running or queued under that id")
    await r.set(f"run:{target}:cancel", 1, ex=3600)
    return {"cancelled": target, "was": "running"}


# ---- chaos -------------------------------------------------------------------
class ChaosRequest(BaseModel):
    type: Literal["kill", "burst", "reorder", "heal"]
    hex: str | None = Field(None, max_length=20)
    pct: float = Field(0.3, ge=0.05, le=1.0)
    duration_s: float = Field(120, ge=10, le=600)


@app.post("/chaos", status_code=202)
async def create_chaos(req: ChaosRequest) -> dict:
    r: aioredis.Redis = app.state.r
    if await r.exists("demo:paused"):
        raise HTTPException(409, "a policy-lab replay owns the city; chaos acts on the live demo")
    try:
        cmd = chaos.command(req.type, req.hex, req.pct, req.duration_s)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    body = json.dumps(cmd, separators=(",", ":"))
    async with r.pipeline(transaction=True) as pipe:
        pipe.xadd(chaos.STREAM, {"cmd": body}, maxlen=1000, approximate=True)
        pipe.xadd(EVENTS, {"type": "chaos", "kind": req.type, "t": cmd["t"]}, maxlen=1_000_000, approximate=True)
        pipe.set("chaos:last", body, ex=3600)
        pipe.publish(CHAOS_CH, body)
        await pipe.execute()
    return cmd


@app.get("/rides/{ride_id}")
async def get_ride(ride_id: str) -> dict:
    ride = await app.state.r.hgetall(ride_key(ride_id))
    if not ride:
        raise HTTPException(404, "ride not found")
    return {"ride_id": ride_id, **ride}


@app.get("/rides/{ride_id}/explain")
async def explain(ride_id: str) -> dict:
    """Why this driver: every candidate with straight-line metres, OSRM and model seconds, and the cost used."""
    raw = await app.state.r.get(f"explain:{ride_id}")
    if not raw:
        raise HTTPException(404, "no explanation for this ride (unmatched, or older than an hour)")
    return json.loads(raw)


@app.get("/hexes")
async def hexes(res: int = 9) -> dict:
    """Latest aggregator snapshot at one resolution: cells = [[h3, supply, demand], ...]."""
    if res not in (config.RES_DRIVER, config.RES_ETA, config.RES_DEMAND):
        raise HTTPException(422, "res must be 9, 8 or 7")
    snap = await app.state.r.get("hexes:snapshot")
    if not snap:
        return {"res": res, "t": None, "window_s": None, "cells": []}
    data = json.loads(snap)
    return {"res": res, "t": data["t"], "window_s": data["window_s"], "cells": data["res"][str(res)]}


@app.get("/kpis")
async def kpis() -> dict:
    k = await app.state.r.get("kpis:latest")
    return json.loads(k) if k else {}


@app.get("/healthz")
async def healthz() -> dict:
    await app.state.r.ping()
    return {"ok": True}


@app.get("/metrics")
async def prometheus_metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ---- driver socket -----------------------------------------------------------
def _valid_ping(p) -> tuple | None:
    try:
        d, lat, lng, seq, t = str(p[0]), float(p[1]), float(p[2]), int(p[3]), int(p[4])
    except (TypeError, ValueError, IndexError):
        return None
    return (d, lat, lng, seq, t) if d and in_nyc(lat, lng) else None


@app.websocket("/ws/driver")
async def driver_socket(ws: WebSocket) -> None:
    await ws.accept()
    metrics.driver_sockets.inc()
    r: aioredis.Redis = app.state.r
    sockets: DriverSockets = app.state.sockets
    try:
        while True:
            msg = await ws.receive_json()
            kind = msg.get("type")
            if kind == "pings":
                pings = [p for p in map(_valid_ping, msg.get("pings", [])) if p]
                if pings:
                    async with r.pipeline(transaction=False) as pipe:
                        for d, lat, lng, seq, t in pings:
                            pipe.xadd(PINGS, {"d": d, "lat": lat, "lng": lng, "seq": seq, "t": t},
                                      maxlen=1_000_000, approximate=True)
                        await pipe.execute()
                    metrics.pings_received.inc(len(pings))
            elif kind == "register":
                sockets.register(ws, [str(d) for d in msg.get("driver_ids", [])])
            elif kind == "event":
                # Simulator-observed facts the system can't see itself (pickup arrival, drop-off, fleet
                # totals), recorded with everything else for the evaluation report.
                ev = msg.get("event") or {}
                fields = {str(k)[:32]: v for k, v in list(ev.items())[:24]
                          if isinstance(v, (str, int, float)) and not isinstance(v, bool)}
                if fields.get("type"):
                    await r.xadd(EVENTS, fields, maxlen=1_000_000, approximate=True)
            elif kind == "accept":
                d, ride = str(msg.get("driver_id", "")), str(msg.get("ride_id", ""))
                res = await app.state.scripts.accept_offer(d, ride, now_ms())
                if res == 1:
                    await r.xadd(EVENTS, {"type": "accept", "ride": ride, "driver": d, "t": now_ms()},
                                 maxlen=1_000_000, approximate=True)
                await ws.send_json({"type": "accept_ack", "ride_id": ride, "driver_id": d, "ok": res == 1})
            elif kind == "trip_done":
                d, ride = str(msg.get("driver_id", "")), str(msg.get("ride_id", ""))
                ok = await app.state.scripts.release_driver(d, ride, now_ms())
                if ok:
                    await r.xadd(EVENTS, {"type": "complete", "ride": ride, "driver": d, "t": now_ms()},
                                 maxlen=1_000_000, approximate=True)
                await ws.send_json({"type": "trip_done_ack", "ride_id": ride, "ok": ok})
    except WebSocketDisconnect:
        pass
    finally:
        sockets.drop(ws)
        metrics.driver_sockets.dec()


# ---- ops (dashboard) socket ----------------------------------------------------
@app.websocket("/ws/ops")
async def ops_socket(ws: WebSocket) -> None:
    await ws.accept()
    ops: OpsHub = app.state.ops
    q: asyncio.Queue = asyncio.Queue(maxsize=OPS_QUEUE)
    ops.clients.add(q)                                  # subscribe before reading state: no gap to lose frames in
    metrics.ops_sockets.inc()
    snap, k, fc, ch = await app.state.r.mget("hexes:snapshot", "kpis:latest", "forecast:snapshot", "chaos:last")
    for frame in list(ops.recent):
        await ws.send_text(frame)
    if k:
        await ws.send_text(_frame("kpis", k))
    if snap:
        await ws.send_text(_frame("hexes", snap))
    if fc:
        await ws.send_text(_frame("forecast", fc))
    if ch:
        await ws.send_text(_frame("chaos", ch))

    async def wait_closed() -> None:                    # the dashboard never sends; this notices it leaving
        with contextlib.suppress(WebSocketDisconnect, RuntimeError):
            while True:
                await ws.receive_text()

    closed = asyncio.create_task(wait_closed())
    try:
        while True:
            getter = asyncio.create_task(q.get())
            done, _ = await asyncio.wait({getter, closed}, return_when=asyncio.FIRST_COMPLETED)
            if getter not in done:
                getter.cancel()
                break
            await ws.send_text(getter.result())
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        ops.clients.discard(q)
        closed.cancel()
        metrics.ops_sockets.dec()
