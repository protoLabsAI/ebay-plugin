"""Authenticated watchlist API and public, data-free view shells."""

import logging
import math
import re
import sqlite3
from pathlib import Path

from .sourcing import photo

KIND = "ebay-deal-cards"
FRAME = "deals.html"


_BULK = {"quantity", "order_total", "single_price"}


def cards(data):
    return {
        "offers": [
            {
                **{k: o[k] for k in ("item_id", "title", "photo", "total", "price", "shipping", "reason")},
                **({k: o[k] for k in _BULK} if "quantity" in o else {}),
            }
            for o in data["alerts"][:6]
        ]
    }


def validate(props):
    offers = props.get("offers")
    if set(props) != {"offers"} or not isinstance(offers, list) or not 1 <= len(offers) <= 6:
        return "Choose one to six eBay offers."
    for o in offers:
        if (
            not isinstance(o, dict)
            or set(o)
            != {"item_id", "title", "photo", "total", "price", "shipping", "reason"}
            | (_BULK if "quantity" in o else set())
            or (
                "quantity" in o
                and (
                    type(o["quantity"]) is not int
                    or o["quantity"] not in (2, 3, 4)
                    or any(
                        type(o[k]) not in (int, float) or not 0 < o[k] < 6e9 for k in ("order_total", "single_price")
                    )
                )
            )
            or not isinstance(o["title"], str)
            or not 1 <= len(o["title"]) <= 180
            or not isinstance(o["item_id"], str)
            or not re.fullmatch("[0-9]{1,18}", o["item_id"])
            or photo(o["photo"]) != o["photo"]
            or o["reason"] not in ("new match", "price drop")
            or any(
                type(o[k]) not in (int, float) or not 0 <= o[k] < 2e9 or not math.isfinite(o[k])
                for k in ("price", "shipping", "total")
            )
        ):
            return "Invalid eBay offer."
    return None


def register(registry, monitor):
    from fastapi import APIRouter, HTTPException
    from fastapi.responses import HTMLResponse
    from pydantic import BaseModel, ConfigDict, Field

    class WatchRequest(BaseModel):
        model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
        action: str
        watch_id: int = Field(default=0, ge=0, le=2**53 - 1)
        alert_id: int = Field(default=0, ge=0, le=2**53 - 1)
        query: str = ""
        bulk_quantity: int | None = Field(default=None, strict=True)
        item_id: str = ""
        seller: str = ""
        condition: str = "any"
        max_total: float = 0
        us_only: bool = False
        strict: bool = False
        all_words: bool = False
        exclude_phrases: str = ""
        discount_pct: float = 0
        resale: float = 0
        postage: float | None = None
        min_profit: float = 0

    view = APIRouter()
    api = APIRouter()

    @view.get("/acquisition", response_class=HTMLResponse)
    def acquisition_page():
        return Path(__file__).with_name("acquisition.html").read_text(encoding="utf8")

    @api.get("/acquisition")
    def acquisition_data():
        from contextlib import closing

        from .acquisition import connect, lookup

        try:
            with closing(connect(monitor._path())) as db:
                return lookup(db, monitor.cfg)
        except (OSError, sqlite3.Error) as exc:
            # Keep private paths and query details out of both logs and responses.
            logging.getLogger("protoagent.plugins.ebay").warning(
                "Box Values storage unavailable (%s, code=%s)",
                type(exc).__name__,
                getattr(exc, "sqlite_errorname", None) or getattr(exc, "errno", None),
            )
            raise HTTPException(503, "Acquisition storage unavailable.") from None

    @view.get("/deals", response_class=HTMLResponse)
    def page():
        return Path(__file__).with_name("dashboard.html").read_text(encoding="utf8")

    @view.get("/" + FRAME, response_class=HTMLResponse)
    def frame():
        return Path(__file__).with_name(FRAME).read_text(encoding="utf8")

    @api.get("/deals")
    def status():
        try:
            return monitor.dashboard()
        except (OSError, sqlite3.Error):
            raise HTTPException(503, "Watch storage unavailable.") from None

    def change(body: WatchRequest):
        try:
            if body.action in {"save", "check", "resume"} and not monitor.native:
                raise ValueError("Enable native Browse and set the sourcing interval to manage native watches.")
            return monitor.manage(**body.model_dump())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except (OSError, sqlite3.Error):
            raise HTTPException(503, "Watch storage unavailable.") from None

    api.post("/deals")(change)
    registry.register_router(view, prefix="/plugins/ebay")
    registry.register_router(api, prefix="/api/plugins/ebay")
    if hasattr(registry, "register_component"):
        from graph.sdk import encode_component

        registry.register_component(KIND, validate, frame=FRAME)
        monitor.encode = encode_component
