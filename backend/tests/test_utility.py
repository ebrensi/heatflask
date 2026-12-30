# Heatflask -- Copyright (C) 2016-2026 Efrem Rensi
# SPDX-License-Identifier: AGPL-3.0-or-later
# This file is part of Heatflask. See /LICENSE for terms.
from datetime import datetime

from heatflask import Utility


def test_dates_as_strava_and_the_browser_send_them():
    noon = datetime(2026, 9, 1, 12)
    assert Utility.to_datetime("2026-09-01T12:00:00Z") == noon
    assert Utility.to_datetime(1788264000) == noon
    assert Utility.to_datetime("2026-09-01") == datetime(2026, 9, 1)
    assert Utility.to_epoch("2026-09-01T12:00:00Z") == 1788264000


def test_what_is_not_a_date_is_none():
    for x in (None, "", "junk", "2026-13-01"):
        assert Utility.to_datetime(x) is None
        assert Utility.to_epoch(x) is None
