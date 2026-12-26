"""In-process fake of the Dellivery TMS sandbox, used by tests and the eval harness.

Mirrors the behaviour we measured on the real sandbox (see docs/tms-notes.md):
- Idempotency-Key: a repeated key returns the first response, even if the body differs.
- Writes without a key are applied every time (double reschedule).
- Re-attempt dates: today..today+3 (IST), not Sunday -> 422 BAD_DATE / SUNDAY.
- Address: 6-digit, serviceable pincode -> else 422 BAD_PINCODE / NOT_SERVICEABLE.
- Opted-out shipments reject re-attempts with 409 OPTED_OUT.
Fault injection:
- fail_rate: 500 before anything is applied.
- lost_rate: the write IS applied and remembered for its key, but the response is a 500
  ("the TMS sometimes loses the response to a write that succeeded").
- rate_limit: 429 with Retry-After every Nth request.
"""
from __future__ import annotations

import itertools
import json
import random
import re
from datetime import timedelta

import httpx

from app import clock

SLOTS = {"morning", "afternoon", "evening"}


class FakeTMS:
    def __init__(self, fail_rate: float = 0.0, lost_rate: float = 0.0, seed: int = 7, rate_limit_every: int = 0):
        self.fail_rate = fail_rate
        self.lost_rate = lost_rate
        self.rate_limit_every = rate_limit_every
        self.rng = random.Random(seed)
        self.ndrs: dict[str, dict] = {}
        self.ships: dict[str, dict] = {}
        self.idem: dict[tuple[str, str], tuple[int, dict]] = {}
        self.requests: list[tuple[str, str]] = []
        self._seq = itertools.count(1)
        self.unserviceable_prefixes = ("99",)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)

    # ---- seeding ---------------------------------------------------------------------------
    def add_ndr(self, reason_code: str = "CUSTOMER_NOT_REACHABLE", *, brand: str = "Plum", city: str = "Mumbai",
                pincode: str = "400013", language: str | None = None, name: str = "Test Customer", phone: str | None = None,
                cod_amount: float = 499, remark: str | None = None, payment_mode: str = "COD") -> dict:
        n = next(self._seq)
        awb = f"DLVFAKE{100000 + n}"
        remarks = {
            "CUSTOMER_NOT_REACHABLE": "Phone switched off, no answer at door",
            "ADDRESS_ISSUE": "Address incomplete, house number missing",
            "FUTURE_DELIVERY_REQUESTED": "Customer asked to come later",
            "CUSTOMER_REFUSED": "Refused at door",
            "COD_NOT_READY": "Customer did not have cash",
        }
        ndr = {
            "ndr_id": f"NDRFAKE{n:06d}", "awb": awb, "brand": brand, "reason_code": reason_code,
            "courier_remark": remark or remarks.get(reason_code, ""), "attempt_no": 1,
            "attempted_at": clock.iso(clock.now() - timedelta(hours=2)), "payment_mode": payment_mode, "cod_amount": cod_amount,
            "customer": {"name": name, "phone": phone or f"98{n:08d}", "preferred_language": language},
            "address": {"line1": f"{n}, Old Street", "city": city, "pincode": pincode},
            "items": [{"sku": "SKU1", "name": "Kurta", "qty": 1}],
        }
        self.ndrs[awb] = ndr
        self.ships[awb] = {
            "awb": awb, "brand": brand, "status": "NDR", "payment_mode": payment_mode, "cod_amount": cod_amount,
            "address": dict(ndr["address"]), "next_attempt": None, "opted_out": False, "payment_link": None,
            "timeline": [{"at": ndr["attempted_at"], "event": "DELIVERY_FAILED", "detail": reason_code}],
        }
        return ndr

    def count(self, awb: str, event: str) -> int:
        return sum(1 for e in self.ships[awb]["timeline"] if e["event"] == event)

    def write_events(self, awb: str) -> list[str]:
        return [e["event"] for e in self.ships[awb]["timeline"][1:]]

    # ---- HTTP --------------------------------------------------------------------------------
    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        self.requests.append((method, path))
        if not request.headers.get("authorization", "").startswith("Bearer "):
            return _err(401, "UNAUTHORIZED", "missing key")
        if self.rate_limit_every and len(self.requests) % self.rate_limit_every == 0:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": {"code": "RATE_LIMITED", "message": "slow down"}})
        if method == "GET":
            if self.rng.random() < self.fail_rate:
                return _err(500, "INTERNAL", "flaky read")
            return self._get(request, path)
        if method == "POST":
            return self._post(request, path)
        return _err(405, "METHOD", "nope")

    def _get(self, request: httpx.Request, path: str) -> httpx.Response:
        if path == "/v1/ndr":
            p = request.url.params
            items = list(self.ndrs.values())
            if p.get("awb"):
                items = [n for n in items if n["awb"] == p["awb"]]
                return httpx.Response(200, json={"data": [{**n, "status": "open"} for n in items], "page": 1, "per_page": 50,
                                                 "total": len(items), "next_page": None})
            status = p.get("status")
            if status:
                items = [n for n in items if (self.ships[n["awb"]]["status"] == "NDR") == (status == "open")]
            page, per = int(p.get("page", 1)), int(p.get("per_page", 50))
            chunk = items[(page - 1) * per: page * per]
            nxt = page + 1 if page * per < len(items) else None
            return httpx.Response(200, json={"data": chunk, "page": page, "per_page": per, "total": len(items), "next_page": nxt})
        m = re.fullmatch(r"/v1/shipments/([^/]+)", path)
        if m:
            s = self.ships.get(m.group(1))
            return httpx.Response(200, json=s) if s else _err(404, "NOT_FOUND", "No such shipment")
        m = re.fullmatch(r"/v1/pincodes/([^/]+)", path)
        if m:
            pin = m.group(1)
            valid = bool(re.fullmatch(r"[1-9]\d{5}", pin))
            return httpx.Response(200, json={"pincode": pin, "valid": valid, "serviceable": valid and not pin.startswith(self.unserviceable_prefixes)})
        return _err(404, "NOT_FOUND", path)

    def _post(self, request: httpx.Request, path: str) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if path == "/v1/sandbox/ndr":
            ndr = self.add_ndr(body.get("reason_code", "CUSTOMER_NOT_REACHABLE"), language=body.get("language"), name=body.get("customer_name", "Test"))
            return httpx.Response(201, json=ndr)
        if path == "/v1/webhooks":
            return httpx.Response(200, json={"ok": True})
        m = re.fullmatch(r"/v1/shipments/([^/]+)/(reattempt|address|payment-mode|rto|opt-out)", path)
        if not m:
            return _err(404, "NOT_FOUND", path)
        awb, op = m.groups()
        s = self.ships.get(awb)
        if not s:
            return _err(404, "NOT_FOUND", "No such shipment")
        key = request.headers.get("idempotency-key")
        auth = request.headers["authorization"]
        if key and (auth, key) in self.idem:
            code, resp = self.idem[(auth, key)]
            return httpx.Response(code, json=resp)
        if self.rng.random() < self.fail_rate:
            return _err(500, "INTERNAL", "flaky write (not applied)")
        code, resp = self._apply(s, op, body)
        if code >= 400:
            return httpx.Response(code, json=resp)
        if key:
            self.idem[(auth, key)] = (code, resp)
        if self.rng.random() < self.lost_rate:
            return _err(500, "INTERNAL", "response lost (write applied)")
        return httpx.Response(code, json=resp)

    def _apply(self, s: dict, op: str, body: dict) -> tuple[int, dict]:
        now = clock.iso()
        if op == "reattempt":
            if s["opted_out"]:
                return 409, {"error": {"code": "OPTED_OUT", "message": "Customer opted out of messages"}}
            today = clock.today_ist()
            try:
                from datetime import date
                d = date.fromisoformat(body.get("date", ""))
            except ValueError:
                return 422, {"error": {"code": "BAD_DATE", "message": "bad date"}}
            if d.weekday() == 6:
                return 422, {"error": {"code": "SUNDAY", "message": "No deliveries on Sunday"}}
            if not (today <= d <= today + timedelta(days=3)):
                return 422, {"error": {"code": "BAD_DATE", "message": f"date must be between {today} and {today + timedelta(days=3)}"}}
            if body.get("slot") not in SLOTS:
                return 422, {"error": {"code": "BAD_SLOT", "message": "slot must be morning, afternoon or evening"}}
            s["status"] = "REATTEMPT_SCHEDULED"
            s["next_attempt"] = {"date": body["date"], "slot": body["slot"]}
            s["timeline"].append({"at": now, "event": "REATTEMPT_SCHEDULED", "detail": f"{body['date']} {body['slot']}"})
        elif op == "address":
            pin = str(body.get("pincode", ""))
            if not re.fullmatch(r"\d{6}", pin):
                return 422, {"error": {"code": "BAD_PINCODE", "message": "pincode must be 6 digits"}}
            if pin.startswith(self.unserviceable_prefixes) or pin.startswith("0"):
                return 422, {"error": {"code": "NOT_SERVICEABLE", "message": "We do not deliver to this pincode"}}
            s["address"] = {"line1": body.get("line1"), "landmark": body.get("landmark"), "city": body.get("city"), "pincode": pin}
            s["timeline"].append({"at": now, "event": "ADDRESS_UPDATED", "detail": f"{body.get('line1')}, {pin}"})
        elif op == "payment-mode":
            s["payment_mode"] = "PREPAID_PENDING"
            s["payment_link"] = f"https://pay.dellivery.example/{s['awb']}"
            s["timeline"].append({"at": now, "event": "PAYMENT_MODE_CHANGED", "detail": "PREPAID_PENDING"})
        elif op == "rto":
            s["status"] = "RTO_CONFIRMED"
            s["timeline"].append({"at": now, "event": "RTO_CONFIRMED", "detail": body.get("reason", "")})
        elif op == "opt-out":
            s["opted_out"] = True
            s["timeline"].append({"at": now, "event": "OPTED_OUT", "detail": ""})
        resp = {k: s[k] for k in ("awb", "status", "next_attempt", "address", "payment_mode", "payment_link", "opted_out")}
        return 200, resp


def _err(code: int, c: str, msg: str) -> httpx.Response:
    return httpx.Response(code, json={"error": {"code": c, "message": msg}})
