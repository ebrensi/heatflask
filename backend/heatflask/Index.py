# Heatflask -- Copyright (C) 2016-2026 Efrem Rensi
# SPDX-License-Identifier: AGPL-3.0-or-later
# This file is part of Heatflask. See /LICENSE for terms.
"""
Functions and constants pertaining to the Index datastore.  Each record
represents the summary of a user activity.
"""

import os
import polyline
import numpy as np
from logging import getLogger
import datetime
import time
import asyncio
import types
from pymongo import ASCENDING, DESCENDING, ReplaceOne
from aiohttp import ClientResponseError
from typing import Iterable, TypedDict

from . import DataAPIs
from . import History
from . import Strava
from . import Utility
from . import Users
from .Users import UserField as U

log = getLogger(__name__)
log.propagate = True
log.setLevel("INFO")

COLLECTION_NAME = "index_v0"

SECS_IN_HOUR = 60 * 60
SECS_IN_DAY = 24 * SECS_IN_HOUR

# How long we keep a user's index after they last used the app.
#
# The clock runs from last use, not from import: every query of an athlete's
# map refreshes it (touch_if_due), whoever is looking, so this expires only the
# indexes nobody is using. Rebuilding one is cheap in Strava reads --
# about one per fifty activities, against one per activity for streams -- but
# it costs the user a wait, so it wants to be long.
TTL = int(os.environ.get("INDEX_TTL", 60)) * SECS_IN_DAY

myBox = types.SimpleNamespace(collection=None)


async def get_collection():
    if myBox.collection is None:
        myBox.collection = await DataAPIs.init_collection(COLLECTION_NAME, ttl=TTL)
    return myBox.collection


LatLng = tuple[float, float]


class LLBounds(TypedDict):
    SW: LatLng
    NE: LatLng


def polyline_bounds(poly: str) -> LLBounds | None:
    try:
        latlngs = np.array(polyline.decode(poly), dtype=np.float32)
    except Exception:
        return None

    lats = latlngs[:, 0]
    lngs = latlngs[:, 1]

    return {
        "SW": (float(lats.min()), float(lngs.min())),
        "NE": (float(lats.max()), float(lngs.max())),
    }


# One box of a region, as (south, west, north, east)
Box = tuple[float, float, float, float]


def region_boxes(region: LLBounds) -> list[Box]:
    """
    A map region as boxes that do not cross the 180 degree meridian. A region
    that does cross it has its west edge east of its east edge, and is two.
    """
    south, west = (float(x) for x in region["SW"])
    north, east = (float(x) for x in region["NE"])
    if west <= east:
        return [(south, west, north, east)]
    return [(south, west, north, 180.0), (south, -180.0, north, east)]


def bounds_filter(boxes: list[Box]) -> dict:
    """Match activities whose bounding box overlaps any of these"""
    B = ActivitySummaryFields.LATLNG_BOUNDS
    return {
        "$or": [
            {
                f"{B}.NE.0": {"$gte": south},
                f"{B}.SW.0": {"$lte": north},
                f"{B}.NE.1": {"$gte": west},
                f"{B}.SW.1": {"$lte": east},
            }
            for south, west, north, east in boxes
        ]
    }


def route_enters(poly: str, boxes: list[Box]) -> bool:
    """
    True if a route passes through any of these boxes. Its segments are what
    is tested, not its points: a summary polyline is simplified, so it can
    cross a whole box without having a point in it.
    """
    start = np.array(polyline.decode(poly))
    # each point to the next; the last one is a segment of no length
    step = np.diff(start, axis=0, append=start[-1:])
    # a jump across the 180 degree meridian is not a trip around the world
    step[np.abs(step[:, 1]) > 180] = 0

    still = step == 0
    divisor = np.where(still, 1, step)
    for south, west, north, east in boxes:
        lo, hi = np.array([south, west]), np.array([north, east])
        # When each segment is between the box's edges, on each axis, as a
        # fraction of its length. One not moving on an axis is always or never.
        t1, t2 = (lo - start) / divisor, (hi - start) / divisor
        never = still & ((start < lo) | (start > hi))
        enter = np.where(still, -np.inf, np.minimum(t1, t2))
        leave = np.where(still, np.inf, np.maximum(t1, t2))
        enter[never] = np.inf
        # inside is when it is between them on both axes at once
        if np.any(np.maximum(enter.max(axis=1), 0) <= np.minimum(leave.min(axis=1), 1)):
            return True
    return False


def in_region(doc: dict, boxes: list[Box]) -> bool:
    """
    Whether an entry whose bounding box overlaps the region goes there itself,
    rather than, say, looping around it. An entry made before we stored the
    route has only its bounding box to go by, so it counts.
    """
    poly = doc.get(ActivitySummaryFields.ROUTE)
    if not poly:
        return True
    (s, w), (n, e) = (doc[ActivitySummaryFields.LATLNG_BOUNDS][c] for c in ("SW", "NE"))
    for south, west, north, east in boxes:
        if south <= s and n <= north and west <= w and e <= east:
            return True  # all of it is inside: no need to decode
    return route_enters(poly, boxes)


class ActivitySummaryFields:
    ACTIVITY_ID = "_id"
    USER_ID = "U"
    N_ATHLETES = "#a"
    N_PHOTOS = "#p"
    ELEVATION_GAIN = "+"
    UTC_START_TIME = "s"
    UTC_LOCAL_OFFSET = "o"
    DISTANCE_METERS = "D"
    TIME_SECONDS = "T"
    MOVING_SECONDS = "M"
    LATLNG_BOUNDS = "B"
    # Strava's summary polyline, for the region filter. Never sent to the
    # browser. Entries made before 2026-12-30 have none; see lacks_routes.
    ROUTE = "r"
    FLAG_COMMUTE = "c"
    FLAG_PRIVATE = "p"
    ACTIVITY_NAME = "N"
    ACTIVITY_TYPE = "t"
    # A string, not an index into a list the way ACTIVITY_TYPE is: Strava adds
    # sport types often enough that a positional list would go stale. Entries
    # made before 2026-09-21 have none; see has_legacy_entries.
    SPORT_TYPE = "st"
    VISIBILITY = "v"
    # When this entry was last written or touched. Drives the TTL index, and
    # is the one field here that is about us rather than about the activity.
    TIMESTAMP = "ts"


F = ActivitySummaryFields


# see https://developers.strava.com/docs/reference/#api-models-SummaryActivity
def mongo_doc(
    # From Strava SummaryActivity record
    id=None,
    athlete=None,
    name=None,
    distance=None,
    moving_time=None,
    elapsed_time=None,
    total_elevation_gain=None,
    type=None,
    sport_type=None,
    start_date=None,
    utc_offset=None,
    athlete_count=None,
    total_photo_count=None,
    map=None,
    commute=None,
    private=None,
    visibility=None,
    # my additions
    _id=None,
    title=None,
    update=False,
    # Named rather than left to **and_more, where it was silently dropped:
    # every caller passed one, no entry ever had it, and so the TTL that
    # INDEX_TTL was supposed to drive had nothing to act on.
    ts=None,
    **and_more,
):
    if not (update or (start_date and map and map.get("summary_polyline"))):
        return

    utc_start_time = int(Utility.to_datetime(start_date).timestamp())
    return Utility.cleandict(
        {
            F.ACTIVITY_ID: int(_id or id),
            F.USER_ID: int(athlete["id"]),
            F.ACTIVITY_NAME: name or title,
            F.DISTANCE_METERS: distance,
            F.TIME_SECONDS: elapsed_time,
            F.MOVING_SECONDS: moving_time,
            F.ELEVATION_GAIN: total_elevation_gain,
            F.ACTIVITY_TYPE: Strava.ATYPES_LOOKUP.get(type, type),
            # never left out: has_legacy_entries takes a missing one to mean
            # the index predates the field, and would rebuild it every query
            F.SPORT_TYPE: sport_type or type or "Workout",
            F.UTC_START_TIME: utc_start_time,
            F.UTC_LOCAL_OFFSET: utc_offset,
            F.N_ATHLETES: athlete_count,
            F.N_PHOTOS: total_photo_count,
            F.VISIBILITY: visibility,
            F.FLAG_COMMUTE: commute,
            F.FLAG_PRIVATE: private,
            F.LATLNG_BOUNDS: polyline_bounds(map["summary_polyline"]),
            F.ROUTE: map["summary_polyline"],
            F.TIMESTAMP: ts or datetime.datetime.now(datetime.timezone.utc),
        }
    )


# # **************************************
# Import-progress flags used to be Redis keys with a native TTL. They now live
# in a Mongo collection. Mongo's TTL monitor only sweeps once a minute, so a
# doc can outlive its TTL by up to ~60s; the index is therefore garbage
# collection only, and expiry is enforced by comparing each doc's own `ttl`.
IMPORT_FLAG_COLLECTION = "import_flags_v0"
IMPORT_FLAG_TTL = 20  # seconds
IMPORT_ERROR_TTL = 5

flagBox = types.SimpleNamespace(collection=None)


async def get_flag_collection():
    if flagBox.collection is None:
        flagBox.collection = await DataAPIs.init_collection(
            IMPORT_FLAG_COLLECTION, ttl=IMPORT_FLAG_TTL
        )
    return flagBox.collection


async def _set_flag(user_id: int, val: str, ttl: int):
    flags = await get_flag_collection()
    await flags.replace_one(
        {"_id": int(user_id)},
        {
            "_id": int(user_id),
            "msg": val,
            "ttl": ttl,
            "ts": datetime.datetime.now(datetime.timezone.utc),
        },
        upsert=True,
    )


async def set_import_flag(user_id: int, val: str):
    await _set_flag(user_id, val, IMPORT_FLAG_TTL)
    log.debug(f"{user_id} import flag set to '%s'", val)


async def set_import_error(user_id: int, e):
    val = f"Strava error {e.status}: {e.message}"
    await _set_flag(user_id, val, IMPORT_ERROR_TTL)


async def clear_import_flag(user_id: int):
    flags = await get_flag_collection()
    await flags.delete_one({"_id": int(user_id)})
    log.debug(f"{user_id} import flag unset")


async def check_import_progress(user_id: int):
    flags = await get_flag_collection()
    doc = await flags.find_one({"_id": int(user_id)})
    if not doc:
        return None
    age = datetime.datetime.now(datetime.timezone.utc) - doc["ts"]
    if age.total_seconds() > doc.get("ttl", IMPORT_FLAG_TTL):
        return None
    return doc["msg"]


async def set_empty_flag(user_id: int):
    """Note that an import found no activities at all; see found_empty"""
    flags = await get_flag_collection()
    key = f"empty:{int(user_id)}"
    now = datetime.datetime.now(datetime.timezone.utc)
    await flags.replace_one(
        {"_id": key},
        {"_id": key, "msg": "no activities", "ttl": IMPORT_FLAG_TTL, "ts": now},
        upsert=True,
    )


async def found_empty(user_id: int) -> bool:
    """
    Whether the import that just ran found no activities on Strava at all.
    With no index entries every query imports again, so this is always about
    the latest one; an import that failed leaves no such flag. Under its own
    key, like due_for_update's, so check_import_progress never sees it.
    """
    flags = await get_flag_collection()
    doc = await flags.find_one({"_id": f"empty:{int(user_id)}"})
    if not doc:
        return False
    age = datetime.datetime.now(datetime.timezone.utc) - doc["ts"]
    return age.total_seconds() <= doc.get("ttl", IMPORT_FLAG_TTL)


# # **************************************
async def fake_import(uid=None):
    log.info("Starting fake import for user %s", uid)
    await set_import_flag(uid, "Building index...")
    for i in range(10):
        await asyncio.sleep(1)
        log.info("fake import %d", i)
        await set_import_flag(uid, f"Building index...{i}")
    log.info("Finished fake import")
    await clear_import_flag(uid)


async def import_index_progress(user_id: int, poll_delay=0.5):
    """
    Yield each new progress message while an index import for this user runs.

    Checked before sleeping, not after: with no import running, which is
    nearly every query, this used to sleep poll_delay anyway before noticing,
    and put half a second on every map and list the app served.
    """
    last_msg = None
    while msg := await check_import_progress(user_id):
        if msg != last_msg:
            yield msg
            last_msg = msg
        await asyncio.sleep(poll_delay)


async def import_user_entries(**user):
    uid = int(user[U.ID])
    if await check_import_progress(uid):
        log.info(f"Already importing entries for user {uid}")
        return

    t0 = time.perf_counter()
    cost = History.ReadCost()
    await set_import_flag(uid, "Building index...")

    strava = Users.strava_client(user)
    await strava.update_access_token()
    now = datetime.datetime.now(datetime.timezone.utc)

    docs = []

    async def keep_flag_alive():
        """
        Refresh the import flag while the import runs.

        The flag expires after IMPORT_FLAG_TTL seconds, and was refreshed only
        once per page of activities. A slow page, and certainly a wait for
        Strava's rate limit to reset, let it lapse: the query waiting on the
        import then gave up and served an empty index, and the next query
        started a second import alongside the first.
        """
        while True:
            await set_import_flag(uid, f"Building index...{len(docs)}")
            await asyncio.sleep(IMPORT_FLAG_TTL / 4)

    heartbeat = asyncio.create_task(keep_flag_alive())
    error = None
    try:
        async for A in strava.get_all_activities(on_sent=cost.sent):
            if A is not None:
                docs.append(mongo_doc(**A, ts=now))
    except (ClientResponseError, Strava.RateLimitExceeded) as e:
        error = e
    finally:
        # Wait for it to stop, so a refresh already under way cannot land on
        # top of the error flag or the cleared flag that follows
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)

    if error:
        log.info(
            "%d Index import aborted due to Strava error %d: %s",
            uid,
            error.status,
            error.message,
        )
        History.record_soon(
            History.Kind.ERROR,
            f"index import aborted: Strava {error.status} {error.message}",
            user=uid,
            status=error.status,
        )
        await set_import_error(uid, error)
        return

    docs = list(filter(None, docs))
    t1 = time.perf_counter()
    fetch_time = (t1 - t0) * 1000

    if not docs:
        # A Strava account with no activities. This used to return with the
        # import flag still set, so every query waited out IMPORT_FLAG_TTL for
        # an import that had already finished, and the page said nothing
        # useful. Say so instead, for the query that is waiting on it.
        await set_empty_flag(uid)
        History.record_soon(
            History.Kind.IMPORT,
            f"imported index of 0 activities ({cost.reads} Strava reads)",
            user=uid,
            activities=0,
            reads=cost.reads,
            ms=round(fetch_time),
        )
        await clear_import_flag(uid)
        return

    index = await get_collection()
    await delete_user_entries(**user)
    try:
        insert_result = await index.insert_many(docs, ordered=False)
    except Exception:
        log.exception("Index insert error")
        log.error(docs)
        return
    insert_time = (time.perf_counter() - t1) * 1000
    count = len(insert_result.inserted_ids)

    History.record_soon(
        History.Kind.IMPORT,
        f"imported index of {count} activities ({cost.reads} Strava reads)",
        user=uid,
        activities=count,
        reads=cost.reads,
        ms=round(fetch_time),
    )
    await clear_import_flag(uid)
    log.debug(
        "fetched %s entries in %dms, insert_many %dms", count, fetch_time, insert_time
    )


"""
How often an existing index is topped up from Strava, in seconds. A check
costs one API request and normally returns nothing, so this only needs to be
short enough that "I just finished a ride" works after a reload.
"""
UPDATE_INTERVAL = 300
UPDATE_FLAG_TTL = UPDATE_INTERVAL


async def due_for_update(user_id: int) -> bool:
    """
    True at most once per UPDATE_INTERVAL, and it claims the slot when it says
    so -- reloading the page in a loop must not mean a Strava request per load.

    This reuses the import-flag collection, which already has a TTL index, but
    under a separate key so it cannot be mistaken for an import in progress:
    check_import_progress looks up the bare user id.
    """
    flags = await get_flag_collection()
    key = f"update:{int(user_id)}"
    now = datetime.datetime.now(datetime.timezone.utc)

    doc = await flags.find_one({"_id": key})
    if doc:
        age = (now - doc["ts"]).total_seconds()
        if age < UPDATE_INTERVAL:
            return False

    await flags.replace_one(
        {"_id": key},
        {"_id": key, "msg": "index update", "ttl": UPDATE_FLAG_TTL, "ts": now},
        upsert=True,
    )
    return True


async def newest_entry_timestamp(user_id: int) -> int | None:
    """The start time of the user's most recent indexed activity, as an epoch."""
    index = await get_collection()
    doc = await index.find_one(
        {F.USER_ID: int(user_id)},
        {F.UTC_START_TIME: True},
        sort=[(F.UTC_START_TIME, DESCENDING)],
    )
    if not doc:
        return None

    ts = doc.get(F.UTC_START_TIME)
    if isinstance(ts, datetime.datetime):
        return int(ts.timestamp())
    return int(ts) if ts else None


async def update_user_entries(**user) -> int:
    """
    Add activities recorded since the last one we have, and return how many.

    The index is built once, by import_user_entries, and after that only
    Strava's webhooks kept it current -- which means it never updates in local
    development, since Strava cannot reach localhost, and misses anything
    recorded while a webhook was missed or the app was down. An activity you
    finished an hour ago simply would not appear.

    This asks Strava only for what started after the newest activity we
    already hold, which is normally a single request returning nothing.

    The index's TTL clock is not this function's business: query() restarts
    it for whoever's map is looked at, owner or not.
    """
    uid = int(user[U.ID])

    after = await newest_entry_timestamp(uid)
    if after is None:
        # Nothing indexed yet: that is import_user_entries' job, not this one
        return 0

    strava = Users.strava_client(user)
    await strava.update_access_token()
    now = datetime.datetime.now(datetime.timezone.utc)

    docs = []
    try:
        async for A in strava.get_activities_since(after):
            if A is not None:
                doc = mongo_doc(**A, ts=now)
                if doc:
                    docs.append(doc)
    except Exception:
        # Freshness is a nicety; never fail a query because Strava is unhappy
        log.exception("%d index update failed", uid)
        return 0

    if not docs:
        return 0

    index = await get_collection()
    try:
        # upsert, because `after` is inclusive-ish at the boundary and a
        # webhook may already have delivered some of these
        await index.bulk_write(
            [
                ReplaceOne({F.ACTIVITY_ID: d[F.ACTIVITY_ID]}, d, upsert=True)
                for d in docs
            ],
            ordered=False,
        )
    except Exception:
        log.exception("%d index update insert failed", uid)
        return 0

    log.info("%d index updated with %d new entries", uid, len(docs))
    return len(docs)


async def refresh_one(activity_id: int, **user) -> str:
    """
    Make the index entry for one activity match Strava, whatever it was.

    Webhooks call this for create, update and delete alike. Strava does not
    sign webhook deliveries, so their contents are a hint about which activity
    changed, never a statement of what it now is: applying a delivery's
    {"private": "false"} as sent would let anyone who can POST to the callback
    make a private activity public. So we ask Strava.

    Returns what happened: "imported", "removed" or "unchanged".

      * Strava returns it, with a GPS track: stored as Strava has it now.
      * Strava returns it without one: removed. The index holds only
        activities with a track.
      * 404 or 403: removed. It is deleted, or no longer visible with this
        athlete's token -- either way it should not be shown.
      * Anything else (rate limit, Strava down, a revoked token): unchanged.
        Nothing is known, so nothing is touched.
    """
    client = Users.strava_client(user)
    index = await get_collection()
    try:
        activity = await client.get_activity(activity_id, raise_exception=True)
    except ClientResponseError as e:
        if e.status not in (403, 404):
            log.info("activity %d: Strava error %d, left as is", activity_id, e.status)
            return "unchanged"
        activity = None
    except Exception as e:
        log.info("activity %d: could not fetch (%r), left as is", activity_id, e)
        return "unchanged"

    doc = (
        mongo_doc(**activity, ts=await index_timestamp(user[U.ID]))
        if activity
        else None
    )
    if not doc:
        await index.delete_one({F.ACTIVITY_ID: activity_id})
        log.debug("%s removed activity %d from index", user[U.ID], activity_id)
        return "removed"

    await index.replace_one({F.ACTIVITY_ID: activity_id}, doc, upsert=True)
    log.debug("%s refreshed activity %d", user[U.ID], activity_id)
    return "imported"


async def index_timestamp(user_id: int) -> datetime.datetime | None:
    """
    The TTL clock of this user's index: the oldest `ts` among their entries.

    An entry a webhook adds takes this rather than now. With now, an athlete
    whose map nobody opens but who keeps recording would see it expire all
    but the activities that arrived by webhook since -- and that remainder is
    an index, so nothing would rebuild it: has_user_entries says yes, and
    update_user_entries only asks Strava for what is newer. Their history
    would be gone for good. Sharing the oldest clock, the index expires as one
    piece, and the next visit imports it whole.

    None when no entry carries a ts; mongo_doc then uses now.
    """
    index = await get_collection()
    doc = await index.find_one(
        {F.USER_ID: int(user_id), F.TIMESTAMP: {"$exists": True}},
        projection={F.TIMESTAMP: True},
        sort=[(F.TIMESTAMP, ASCENDING)],
    )
    return doc and doc[F.TIMESTAMP]


async def delete_one(activity_id: int):
    index = await get_collection()
    return await index.delete_one({F.ACTIVITY_ID: activity_id})


async def touch_user_entries(user_id: int) -> None:
    """
    Restart the TTL clock on this user's whole index.

    Without this the index would expire TTL after it was *imported*, taking
    the index of somebody who uses Heatflask every week along with it. What
    should expire is an index nobody is using.
    """
    index = await get_collection()
    await index.update_many(
        {F.USER_ID: int(user_id)},
        {"$set": {F.TIMESTAMP: datetime.datetime.now(datetime.timezone.utc)}},
    )


"""
How often a map in use restarts its index's TTL clock, in seconds. Against a
60-day TTL a day is as good as every load, and it is one bulk write per athlete
per day rather than one per page view.
"""
TOUCH_INTERVAL = 24 * 3600


async def touch_if_due(user_id: int) -> None:
    """
    Restart this athlete's index clock if it has not been in TOUCH_INTERVAL.

    Called for every map that is queried, whoever is looking: the index is
    there to save Strava reads, and a shared map that people keep opening
    saves them just the same as the owner's visits do. Only what the browser
    keeps is the viewer's own business.
    """
    flags = await get_flag_collection()
    key = f"touch:{int(user_id)}"
    now = datetime.datetime.now(datetime.timezone.utc)

    doc = await flags.find_one({"_id": key})
    if doc and (now - doc["ts"]).total_seconds() < TOUCH_INTERVAL:
        return

    await flags.replace_one(
        {"_id": key},
        {"_id": key, "msg": "index touch", "ttl": TOUCH_INTERVAL, "ts": now},
        upsert=True,
    )
    await touch_user_entries(user_id)


async def note_access(user_ids) -> None:
    """These athletes' maps were just queried: record it, and keep them."""

    async def one(uid):
        await Users.add_or_update(id=uid, update_index_access=True)
        await touch_if_due(uid)

    await asyncio.gather(*(one(uid) for uid in set(user_ids)))


async def delete_user_entries(**user):
    uid = int(user[U.ID])
    index = await get_collection()
    result = await index.delete_many({F.USER_ID: int(uid)})
    log.debug("%d deleted %s entries", uid, result.deleted_count)


async def count_user_entries(**user):
    uid = int(user[U.ID])
    index = await get_collection()
    return await index.count_documents({F.USER_ID: int(uid)})


async def has_legacy_entries(**user) -> bool:
    """
    True if some of this user's index was made before we stored sport_type.
    Such an index is rebuilt whole the next time it is queried: it costs one
    Strava request per 200 activities, once, and a partly-rebuilt index would
    leave the sport filter guessing for the rest.
    """
    index = await get_collection()
    return not not (
        await index.find_one(
            {F.USER_ID: int(user[U.ID]), F.SPORT_TYPE: {"$exists": False}},
            projection={F.ACTIVITY_ID: True},
        )
    )


async def lacks_routes(**user) -> bool:
    """
    True if some of this user's index was made before we stored the route.
    Such an index is rebuilt whole, as in has_legacy_entries, but only once
    somebody filters it by region: nothing else needs the route.
    """
    index = await get_collection()
    return not not (
        await index.find_one(
            {F.USER_ID: int(user[U.ID]), F.ROUTE: {"$exists": False}},
            projection={F.ACTIVITY_ID: True},
        )
    )


def sport_type_filter(sport_types: list[str], exclude=False) -> dict:
    """
    Match these sport types, or with `exclude`, every other one.

    Entries without a sport type -- made before it was stored, and not yet
    rebuilt -- have only the coarser ActivityType, and each direction errs
    toward showing them. Included, one is matched by the ActivityType Strava
    files the sport under, so TrailRun brings in all of its Runs. Excluded, it
    goes only if its ActivityType is itself excluded: leaving out TrailRun
    keeps its Runs, and leaving out Run drops them.
    """
    if exclude:
        legacy = set(sport_types)
    else:
        legacy = set(Strava.legacy_type(st) for st in sport_types)
        # and the names themselves: a type ATYPES does not list is stored raw
        legacy |= set(sport_types)
    match = {
        "$or": [
            {F.SPORT_TYPE: {"$in": list(sport_types)}},
            {
                F.SPORT_TYPE: {"$exists": False},
                F.ACTIVITY_TYPE: {
                    "$in": [Strava.ATYPES_LOOKUP.get(t, t) for t in legacy]
                },
            },
        ]
    }
    return {"$nor": [match]} if exclude else match


async def sport_type_counts(privacy: dict | None, user_id: int | None) -> dict:
    """How many activities of each sport type this viewer can see"""
    match: dict = {"$and": [privacy]} if privacy else {}
    if user_id:
        match[F.USER_ID] = int(user_id)
    index = await get_collection()
    cursor = await index.aggregate(
        [
            {"$match": match},
            {
                "$group": {
                    "_id": {"st": f"${F.SPORT_TYPE}", "t": f"${F.ACTIVITY_TYPE}"},
                    "n": {"$sum": 1},
                }
            },
        ]
    )
    counts: dict[str, int] = {}
    async for doc in cursor:
        st, t = doc["_id"].get("st"), doc["_id"].get("t")
        if st is None:
            # a legacy entry: its ActivityType, which is a sport type too
            st = Strava.ATYPES[t] if isinstance(t, int) else t
        if st:
            counts[st] = counts.get(st, 0) + doc["n"]
    return counts


async def has_user_entries(**user):
    uid = int(user[U.ID])
    index = await get_collection()
    return not not (
        await index.find_one({F.USER_ID: int(uid)}, projection={F.ACTIVITY_ID: True})
    )


async def triage(*args):
    now_ts = datetime.datetime.now().timestamp()
    cutoff = now_ts - TTL
    # The users collection, which is where LAST_INDEX_ACCESS lives. This was
    # this module's get_collection() -- the index itself, whose documents have
    # no such field -- so triage found nothing and no index ever expired.
    users = await Users.get_collection()
    cursor = users.find({U.LAST_INDEX_ACCESS: {"$lt": cutoff}}, {U.ID: True})
    stale_ids = [u[U.ID] async for u in cursor]
    tasks = [
        asyncio.create_task(delete_user_entries(**{U.ID: sid})) for sid in stale_ids
    ]
    await asyncio.gather(*tasks)


SORT_SPECS = [(F.UTC_START_TIME, DESCENDING)]


# Strava visibility settings that keep an activity from the public. Followers
# is among them: Heatflask cannot tell who follows whom, so it cannot honour
# "followers only" except by treating it as private.
NON_PUBLIC_VISIBILITY = ["only_me", "followers_only"]


def visible_to(viewer_id: int | None, sharing: Iterable[int]) -> dict:
    """
    A Mongo filter for the activities this viewer may see: all of their own,
    and the public activities of the athletes in `sharing` -- those who have
    chosen to share their map (Users.sharing_ids). None is an anonymous
    viewer, who sees only those.

    Strava's API Agreement (2.3) lets us show an athlete's data to that athlete
    only, so an activity being public on Strava is not enough by itself: its
    owner has to have opted in here too.

    Public means not flagged private and not restricted by visibility. Missing
    fields count as public, since older index entries may lack visibility.
    """
    shared = {
        F.USER_ID: {"$in": [int(uid) for uid in sharing]},
        F.FLAG_PRIVATE: {"$ne": True},
        F.VISIBILITY: {"$nin": NON_PUBLIC_VISIBILITY},
    }
    if viewer_id is None:
        return shared
    return {"$or": [shared, {F.USER_ID: int(viewer_id)}]}


async def query(
    user_id: int = None,
    activity_ids: list[int] = None,
    exclude_ids: list[int] = None,
    after: int = None,
    before: int = None,
    limit: int = None,
    activity_type: list[str] = None,
    sport_type: list[str] = None,
    exclude_sport_type: list[str] = None,
    commute: bool = None,
    private: bool = None,
    visibility: bool = None,
    overlaps=None,
    #
    update_index_access=True,
    privacy: dict | None = None,
):
    """
    `privacy` is a filter from visible_to(), ANDed with everything else. The
    route sets it for every query that is not an admin's; nothing a client
    sends can remove it.

    `overlaps` is a region of the map, {"SW": (lat, lng), "NE": (lat, lng)}:
    only activities whose route enters it. `limit` counts those.
    """
    mongo_query: dict = {"$and": [privacy]} if privacy else {}

    # The route is for filtering only, and is most of the size of an entry.
    # F.TIMESTAMP is ours, not the activity's, and these docs are msgpacked
    # straight onto the wire -- where a datetime raises TypeError and takes
    # the whole response with it. It never leaves the server.
    projection = {F.TIMESTAMP: False, F.ROUTE: False}

    limit = int(limit) if limit else 0

    if user_id:
        mongo_query[F.USER_ID] = int(user_id)
        projection[F.USER_ID] = False

    if before or after:
        mongo_query[F.UTC_START_TIME] = Utility.cleandict(
            {
                "$lt": None if before is None else Utility.to_epoch(before),
                "$gte": None if after is None else Utility.to_epoch(after),
            }
        )

    if activity_ids:
        mongo_query[F.ACTIVITY_ID] = {
            "$in": list(set(int(aid) for aid in activity_ids))
        }

    if activity_type:
        mongo_query[F.ACTIVITY_TYPE] = {"$in": activity_type}

    if sport_type:
        # an $or of its own, so it goes in the $and beside the privacy filter
        mongo_query.setdefault("$and", []).append(sport_type_filter(sport_type))
    if exclude_sport_type:
        mongo_query.setdefault("$and", []).append(
            sport_type_filter(exclude_sport_type, exclude=True)
        )

    if visibility:
        # ["everyone", "followers_only", "only_me"]
        mongo_query[F.VISIBILITY] = {"$in": visibility}

    if private is not None:
        mongo_query[F.FLAG_PRIVATE] = private

    if commute is not None:
        mongo_query[F.FLAG_COMMUTE] = commute

    boxes = region_boxes(overlaps) if overlaps else None
    if boxes:
        # Overlapping bounding boxes: all that Mongo can tell. Whether the
        # route itself goes there is checked below, by in_region.
        mongo_query.setdefault("$and", []).append(bounds_filter(boxes))

    to_delete = None
    # athletes whose entries matched, for note_access
    accessed: set[int] = set()

    index = await get_collection()

    result = {}

    if exclude_ids or boxes:
        t0 = time.perf_counter()
        fields = {F.ACTIVITY_ID: True, F.USER_ID: True}
        if boxes:
            fields.update({F.LATLNG_BOUNDS: True, F.ROUTE: True})
        cursor = index.find(
            filter=mongo_query,
            projection=fields,
            sort=SORT_SPECS,
            # with a region, Mongo's matches are only candidates
            limit=0 if boxes else limit,
        )

        # These are the ids of activities that matched the mongo_query
        matched = []
        async with cursor:
            async for doc in cursor:
                if boxes and not in_region(doc, boxes):
                    continue
                matched.append(doc)
                if limit and len(matched) == limit:
                    break
        mongo_query_ids = set(doc[F.ACTIVITY_ID] for doc in matched)
        accessed = set(doc[F.USER_ID] for doc in matched)
        excl = set(int(aid) for aid in exclude_ids or [])
        to_fetch = list(mongo_query_ids - excl)

        if exclude_ids:
            to_delete = list(excl - mongo_query_ids)
            result["delete"] = to_delete
        mongo_query = {F.ACTIVITY_ID: {"$in": to_fetch}}

        elapsed = (time.perf_counter() - t0) * 1000
        log.debug("queried %d ids in %dms", len(mongo_query_ids), elapsed)

    t0 = time.perf_counter()
    cursor = index.find(
        filter=mongo_query,
        projection=projection,
        sort=SORT_SPECS,
        limit=limit,
    )

    docs = await cursor.to_list(length=None)
    result["docs"] = docs

    t1 = time.perf_counter()
    elapsed = (t1 - t0) * 1000
    log.debug("queried %d activities in %dms", len(docs), elapsed)

    if update_index_access:
        # Everyone whose activities this query matched, including those the
        # browser already had and so were not sent again
        await note_access(
            [int(user_id)] if user_id else accessed | {a[F.USER_ID] for a in docs}
        )
    return result


def stats():
    return DataAPIs.stats(COLLECTION_NAME)


def drop():
    return DataAPIs.drop(COLLECTION_NAME)
