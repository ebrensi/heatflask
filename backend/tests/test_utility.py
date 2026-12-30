# Heatflask -- Copyright (C) 2016-2026 Efrem Rensi
# SPDX-License-Identifier: AGPL-3.0-or-later
# This file is part of Heatflask. See /LICENSE for terms.
import time
from datetime import UTC, datetime, timedelta, timezone

import pytest

from heatflask import Index, Utility

NOON = datetime(2026, 9, 1, 12, tzinfo=UTC)
EPOCH = 1788264000


@pytest.fixture(params=["UTC", "America/Los_Angeles"])
def machine_timezone(request, monkeypatch):
    monkeypatch.setenv("TZ", request.param)
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_every_way_of_giving_a_time(machine_timezone):
    for x in (
        EPOCH,
        "2026-09-01T12:00:00Z",
        "2026-09-01T12:00:00",
        "2026-09-01T14:00:00+02:00",
        NOON,  # as Mongo returns it
        NOON.replace(tzinfo=None),
        NOON.astimezone(timezone(timedelta(hours=-7))),
    ):
        assert Utility.to_datetime(x) == NOON
        assert Utility.to_epoch(x) == EPOCH
    assert Utility.to_epoch("2026-09-01") == EPOCH - 12 * 3600


def test_what_is_not_a_date_is_none():
    for x in (None, "", "junk", "2026-13-01"):
        assert Utility.to_datetime(x) is None
        assert Utility.to_epoch(x) is None


def test_start_times_do_not_depend_on_the_machine(machine_timezone):
    doc = Index.mongo_doc(
        id=1,
        athlete={"id": 2},
        type="Run",
        start_date="2026-09-01T12:00:00Z",
        map={"summary_polyline": "_p~iF~ps|U_ulLnnqC"},
    )
    assert doc["s"] == EPOCH
