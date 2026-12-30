# Heatflask -- Copyright (C) 2016-2026 Efrem Rensi
# SPDX-License-Identifier: AGPL-3.0-or-later
# This file is part of Heatflask. See /LICENSE for terms.
import aiohttp

from datetime import UTC, datetime
from itertools import islice, repeat, starmap, takewhile
from operator import truth
from logging import getLogger
from typing import Iterable, Iterator

log = getLogger(__name__)
log.setLevel("INFO")
log.propagate = True


def cleandict(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


def href(url: str, text: str) -> str:
    return "<a href='{}' target='_blank'>{}</a>".format(url, text)


def ip_lookup_url(ip: str) -> str:
    return "http://freegeoip.net/json/{}".format(ip) if ip else "#"


async def ip_lookup(session: aiohttp.ClientSession, ip_address: str) -> dict:
    r = await session.get(ip_lookup_url(ip_address))
    return await r.json()


DatetimeObj = int | str | datetime


def to_datetime(obj: DatetimeObj) -> datetime | None:
    """
    A timezone-aware datetime from epoch seconds, an ISO 8601 string or a
    datetime. One that names no timezone is UTC, never the machine's own.
    """
    if not obj:
        return None
    if isinstance(obj, int):
        return datetime.fromtimestamp(obj, UTC)
    if isinstance(obj, str):
        try:
            obj = datetime.fromisoformat(obj)
        except ValueError:
            return None
    return obj if obj.tzinfo else obj.replace(tzinfo=UTC)


def to_epoch(obj: DatetimeObj) -> int | None:
    dt = to_datetime(obj)
    return int(dt.timestamp()) if dt else None


def chunks(iterable: Iterable, size=10) -> Iterator:
    """iterate over an iterable in chunks"""
    return takewhile(truth, map(tuple, starmap(islice, repeat((iter(iterable), size)))))
