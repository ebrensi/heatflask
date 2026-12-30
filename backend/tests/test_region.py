# Heatflask -- Copyright (C) 2016-2026 Efrem Rensi
# SPDX-License-Identifier: AGPL-3.0-or-later
# This file is part of Heatflask. See /LICENSE for terms.
"""
The region filter: an activity counts if its route enters the region, not
merely if its bounding box overlaps it. The query tests want a real MongoDB
and skip without one on localhost, as test_sport_types.py does.
"""

import time

import polyline
import pytest

from heatflask import Index

from test_privacy import mongo_is_running

F = Index.ActivitySummaryFields
OWNER, LEGACY = 1, 2

REGION = {"SW": (10, 20), "NE": (11, 21)}
FIJI = {"SW": (-20, 175), "NE": (-15, -175)}

INSIDE = [(10.4, 20.4), (10.6, 20.6)]
# no point of it is in the region
THROUGH = [(10.5, 19), (10.5, 22)]
AROUND = [(9, 19), (9, 22), (12, 22), (12, 19), (9, 19)]
# its bounding box overlaps the region, but it cuts the corner outside it
PAST_THE_CORNER = [(9.5, 20.6), (10.6, 21.7)]
ELSEWHERE = [(40, 50), (41, 51)]
ACROSS_180 = [(-17, 179), (-17, -179)]


def enters(route, region=REGION) -> bool:
    return Index.route_enters(polyline.encode(route), Index.region_boxes(region))


def test_a_route_that_goes_there_enters():
    assert enters(INSIDE)
    assert enters(THROUGH)
    assert enters([(9, 19), (12, 22)])
    assert enters([(10.5, 20.5)])


def test_a_route_around_or_past_does_not():
    assert not enters(AROUND)
    assert not enters(PAST_THE_CORNER)
    assert not enters(ELSEWHERE)
    assert not enters([(9, 20.5)])


def test_the_180_degree_meridian():
    assert enters(ACROSS_180, FIJI)
    assert enters([(-17, 176), (-17, 177)], FIJI)
    assert enters([(-17, -177), (-17, -176)], FIJI)
    assert not enters([(-17, 0), (-17, 10)], FIJI)
    # hopping the meridian is not a trip through everywhere else
    assert not enters(ACROSS_180, {"SW": (-20, 0), "NE": (-15, 10)})


def entry(aid, owner, route, keep_route=True):
    doc = Index.mongo_doc(
        id=aid,
        athlete={"id": owner},
        type="Run",
        # a higher id is a more recent activity
        start_date=f"2026-01-{aid:02}T00:00:00Z",
        map={"summary_polyline": polyline.encode(route)},
    )
    if not keep_route:
        del doc[F.ROUTE]
    return doc


@pytest.fixture
async def index(monkeypatch):
    if not mongo_is_running():
        pytest.skip("no MongoDB on localhost:27017")
    from pymongo import AsyncMongoClient

    client = AsyncMongoClient("mongodb://127.0.0.1:27017", tz_aware=True)
    db = client[f"heatflask_test_{time.monotonic_ns()}"]
    coll = db["index"]
    await coll.insert_many(
        [
            entry(1, OWNER, INSIDE),
            entry(2, OWNER, THROUGH),
            entry(3, OWNER, AROUND),
            entry(4, OWNER, ELSEWHERE),
            entry(5, OWNER, ACROSS_180),
            entry(6, LEGACY, AROUND, keep_route=False),
            entry(7, LEGACY, ELSEWHERE, keep_route=False),
        ]
    )

    async def get_collection():
        return coll

    monkeypatch.setattr(Index, "get_collection", get_collection)
    yield
    await client.drop_database(db.name)
    await client.close()


async def query(**kwargs):
    return await Index.query(update_index_access=False, **kwargs)


async def ids(**kwargs) -> list[int]:
    return [doc[F.ACTIVITY_ID] for doc in (await query(**kwargs))["docs"]]


async def test_query_by_region(index):
    assert await ids(user_id=OWNER, overlaps=REGION) == [2, 1]
    assert await ids(user_id=OWNER, overlaps=FIJI) == [5]
    assert await ids(user_id=OWNER) == [5, 4, 3, 2, 1]


async def test_limit_counts_activities_in_the_region(index):
    """The loop around it is more recent, and must not use up the limit"""
    assert await ids(user_id=OWNER, overlaps=REGION, limit=1) == [2]
    assert await ids(user_id=OWNER, overlaps=REGION, limit=2) == [2, 1]


async def test_region_with_other_filters(index):
    assert await ids(user_id=OWNER, overlaps=REGION, sport_type=["Swim"]) == []
    result = await query(user_id=OWNER, overlaps=REGION, exclude_ids=[1, 3])
    assert [d[F.ACTIVITY_ID] for d in result["docs"]] == [2]
    assert result["delete"] == [3]


async def test_region_keeps_privacy(index):
    nobody = Index.visible_to(None, sharing=[])
    assert await ids(overlaps=REGION, privacy=nobody) == []


async def test_entries_without_a_route_match_by_bounding_box(index):
    assert await ids(user_id=LEGACY, overlaps=REGION) == [6]
    assert await Index.lacks_routes(**{"_id": LEGACY})
    assert not await Index.lacks_routes(**{"_id": OWNER})


async def test_the_route_is_never_sent(index):
    for kwargs in ({}, {"overlaps": REGION}, {"exclude_ids": [1]}):
        for doc in (await query(user_id=OWNER, **kwargs))["docs"]:
            assert F.ROUTE not in doc
