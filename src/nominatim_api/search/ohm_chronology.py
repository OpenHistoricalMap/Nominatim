# SPDX-License-Identifier: GPL-3.0-or-later
#
# This file is part of Nominatim. (https://nominatim.org)
#
# Copyright (C) 2025 by the Nominatim developer community.
# For a full list of authors see the git log.
"""
OHM: group search results that belong to the same chronology relation.
See https://github.com/OpenHistoricalMap/issues/issues/1478
"""
from typing import Optional, Tuple, Dict, Any
import math

import sqlalchemy as sa

from ..connection import SearchConnection
from ..results import SearchResult, SearchResults
from ..logging import log


async def group_chronologies(conn: SearchConnection, results: SearchResults) -> SearchResults:
    """ OHM: show one result per chronology relation instead of one
        per member. The newest member found stands in for the
        chronology: it keeps its geometry and names but points to the
        chronology, takes the best ranking of the group and gets the
        date range of all members. Members of no chronology are left
        as they are.
    """
    member_ids = [r.osm_object[1] for r in results
                  if r.osm_object is not None and r.osm_object[0] == 'R']
    if not member_ids:
        return results

    async def _has_table() -> bool:
        return bool(await conn.scalar(
            sa.select(sa.func.to_regclass('ohm_chronology_member').is_not(None))))

    if not await conn.get_cached_value('OHM', 'chronology_table', _has_table):
        return results

    t = sa.table('ohm_chronology_member',
                 sa.column('chronology_id', sa.BigInteger),
                 sa.column('member_id', sa.BigInteger))
    sql = sa.select(t.c.member_id, sa.func.min(t.c.chronology_id))\
            .where(t.c.member_id.in_(member_ids))\
            .group_by(t.c.member_id)
    chronology_of = {row[0]: row[1] for row in await conn.execute(sql)}
    if not chronology_of:
        return results

    # Dates of all members of these chronologies, not only the ones found.
    # A missing decimal date means open ended.
    p = conn.t.placex
    sql = sa.select(t.c.chronology_id, t.c.member_id,
                    p.c.start_decdate, p.c.end_decdate, p.c.extratags)\
            .select_from(t.join(p, sa.and_(p.c.osm_type == 'R',
                                           p.c.osm_id == t.c.member_id)))\
            .where(t.c.chronology_id.in_(set(chronology_of.values())))

    newest: Dict[int, Tuple[float, float]] = {}
    spans: Dict[int, Dict[str, Any]] = {}
    for row in await conn.execute(sql):
        start = row.start_decdate if row.start_decdate is not None else -math.inf
        end = row.end_decdate if row.end_decdate is not None else math.inf
        newest[row.member_id] = (end, start)
        tags = row.extratags or {}
        span = spans.setdefault(row.chronology_id, {'start': math.inf, 'end': -math.inf})
        if start < span['start']:
            span['start'], span['start_date'] = start, tags.get('start_date')
        if end > span['end']:
            span['end'], span['end_date'] = end, tags.get('end_date')

    def _chronology_member(result: SearchResult) -> Optional[int]:
        """ OSM id of the result if it is a member of a chronology. """
        if result.osm_object is None or result.osm_object[0] != 'R' \
           or result.osm_object[1] not in chronology_of:
            return None
        return result.osm_object[1]

    no_dates = (-math.inf, -math.inf)

    ranked = sorted(results, key=lambda r: r.ranking)

    stand_in: Dict[int, Tuple[int, SearchResult]] = {}
    for result in ranked:
        mid = _chronology_member(result)
        if mid is not None:
            cid = chronology_of[mid]
            if cid not in stand_in \
               or newest.get(mid, no_dates) > newest.get(stand_in[cid][0], no_dates):
                stand_in[cid] = (mid, result)

    grouped = SearchResults()
    seen = set()
    for result in ranked:
        mid = _chronology_member(result)
        if mid is not None:
            cid = chronology_of[mid]
            if ('R', cid) in seen:
                continue
            best_accuracy = result.accuracy
            member_id, result = stand_in[cid]
            result.osm_object = ('R', cid)
            result.accuracy = best_accuracy
            tags = dict(result.extratags or {})
            tags['ohm:chronology_member'] = f'r{member_id}'
            for key in ('start_date', 'end_date'):
                value = spans.get(cid, {}).get(key)
                if value:
                    tags[key] = value
                else:
                    tags.pop(key, None)
            result.extratags = tags
        if result.osm_object is not None:
            if result.osm_object in seen:
                continue
            seen.add(result.osm_object)
        grouped.append(result)

    log().var_dump('Chronologies grouped', len(results) - len(grouped))
    return grouped
