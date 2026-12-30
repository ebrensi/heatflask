/*
 * Heatflask -- Copyright (C) 2016-2026 Efrem Rensi
 * SPDX-License-Identifier: AGPL-3.0-or-later
 * This file is part of Heatflask. See /LICENSE for terms.
 */
/*
 * Region -- the area of the map a query can be limited to.
 *
 * The model and the URL hold it as "south_west_north_east", in degrees:
 * underscores because a comma in a query string becomes %2C. One that crosses
 * the 180 degree meridian has a west greater than its east.
 */
import type { LngLatBounds } from "maplibre-gl"
import type { BBounds } from "./DataImport"

/** Four decimals of a degree is about 11 metres */
const round = (x: number): number => +x.toFixed(4)
const wrap = (lng: number): number => ((((lng + 180) % 360) + 360) % 360) - 180

export function regionOf(bounds: LngLatBounds): string {
  const south = Math.max(bounds.getSouth(), -90)
  const north = Math.min(bounds.getNorth(), 90)
  let west = bounds.getWest()
  let east = bounds.getEast()
  /* The map repeats sideways, so its edges can be past 180 */
  if (east - west >= 360) [west, east] = [-180, 180]
  else if (west < -180 || east > 180) [west, east] = [wrap(west), wrap(east)]
  return [south, west, north, east].map(round).join("_")
}

/** The corners of a region, as the backend takes them; undefined if it isn't one */
export function parseRegion(region?: string): BBounds | undefined {
  const parts = region ? region.split(/[_,]/) : []
  if (parts.length !== 4 || parts.some((p) => !p.trim())) return
  const [south, west, north, east] = parts.map(Number)
  const valid =
    Math.abs(west) <= 180 &&
    Math.abs(east) <= 180 &&
    south >= -90 &&
    south <= north &&
    north <= 90
  return valid ? { SW: [south, west], NE: [north, east] } : undefined
}

/** For the message line: " in 37.7, -122.52, 37.83, -122.35", or nothing */
export function inRegion(region?: string): string {
  return region ? ` in ${region.split("_").join(", ")}` : ""
}
