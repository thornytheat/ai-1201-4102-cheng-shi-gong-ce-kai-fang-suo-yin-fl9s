from collections import Counter
import math

from ..contracts import Rejected, finite, integer
from .contracts import FacilityNoticeSelection, FacilityNoticeMerit


def top(site_scored):
    return sorted(site_scored, key=lambda site_entry: (-site_entry[0], site_entry[1].key))


def site_unique_matches(site_matches):
    lookup = {}
    for site_match in site_matches:
        previous = lookup.get(site_match.key)
        if previous is None or site_match.site_score > previous.site_score:
            lookup[site_match.key] = site_match
    return list(lookup.values())


def quality(site_match):
    relevant = FacilityNoticeMerit.of(site_match)
    return (relevant.relevance / (1 + relevant.relevance), relevant.situation,
            math.log1p(relevant.available) / 7)


def scaled(site_score, site_match):
    return site_match.enrich(publish_priority_score=round(site_score, 8))


def label(facility_notice, key, default):
    raw = facility_notice.get(key, default)
    return raw if isinstance(raw, str) and raw.strip() else default


def validate_site_score(site_match):
    if isinstance(site_match.site_score, bool) or not isinstance(site_match.site_score, (int, float)) or not math.isfinite(site_match.site_score) or site_match.site_score < 0:
        return 'invalid-relevance'
    strength = site_match.site_signals.get('publish_observed_value')
    if isinstance(strength, bool) or not isinstance(strength, (int, float)) or not math.isfinite(strength):
        return 'unusable-context-value'
    return None


def tie_policy(site_query, site_rules):
    preference = site_query.public_access_need.options.get('tie_priority', 'stable-id')
    if preference not in ('stable-id', 'freshest'):
        raise Rejected('invalid-tie-priority', 'tie_priority must specify stable-id or freshest')
    return preference


def site_relevance_floor(site_query, site_rules):
    if 'minimum_relevance' not in site_query.public_access_need.options:
        return 0.0
    return finite(site_query.public_access_need.options['minimum_relevance'], 'minimum_relevance', 0, 1_000_000)


def site_walk_distance(site_match, origin):
    distance = site_match.site_signals.get('distance')
    if distance is not None:
        return finite(distance, 'distance', 0, 100_000)
    if origin is None:
        return finite(site_match.facility_notice.get('default_walk_m', 1000), 'default_walk_m', 0, 100_000)
    coordinate = site_match.facility_notice.get('location')
    if not isinstance(coordinate, list) or len(coordinate) != 2:
        raise Rejected('invalid-location', 'location needs two local-meter coordinates')
    return math.dist(origin, tuple(finite(point, 'coordinate', -100_000, 100_000) for point in coordinate))


def site_route_distance(site_match, origin):
    """Full walking distance of a route.

    A route carries its distance segment by segment, so the walking cap applies
    to the whole journey rather than to one leg.  Single-site records keep using
    the measured or geometric distance.
    """
    segments = site_match.facility_notice.get('segments')
    if segments is None:
        return site_walk_distance(site_match, origin)
    if not isinstance(segments, list) or not 1 <= len(segments) <= 64:
        raise Rejected('invalid-route', 'a route needs between 1 and 64 segments')
    total = 0.0
    for segment in segments:
        if not isinstance(segment, dict):
            raise Rejected('invalid-route', 'each route segment must be an object')
        total += finite(segment.get('distance'), 'distance', 0, 100_000)
    return total


def route_queue_reading(site_match):
    segments = site_match.facility_notice.get('segments')
    if segments is None:
        return site_match.facility_notice
    if not isinstance(segments, list) or not segments or any(not isinstance(segment, dict) for segment in segments):
        raise Rejected('invalid-route', 'a route needs at least one readable segment')
    # The queue that matters is the one at the destination (the last leg).
    return segments[-1]


# A reported queue is only a snapshot.  The longer ago it was taken, the less
# it says about the queue that will greet the walker, so the ranking charges
# stale readings a bounded waiting-time allowance.  A fresh short-queue report
# therefore keeps its advantage, while an equally short but late report does
# not automatically win on travel time alone.
QUEUE_STALENESS_ALLOWANCE_MINUTES = 30.0


def queue_observation_age(site_match, reading, as_of):
    # The destination reading's own capture time is the truest freshness signal.
    recorded = reading.get('plan_visit_updated_at')
    if type(recorded) is int and 0 <= as_of - recorded <= 604_800:
        return as_of - recorded
    stamps = [evidence.get('as_of') for evidence in (site_match.site_signals.get('facility_notice_evidence') or ())
              if isinstance(evidence, dict) and type(evidence.get('as_of')) is int]
    if stamps:
        # Without a per-reading stamp, judge the route by its oldest bound evidence.
        return max(0, as_of - min(stamps))
    return 0


def expected_queue_minutes(delay, age_seconds):
    age_minutes = min(age_seconds / 60.0, QUEUE_STALENESS_ALLOWANCE_MINUTES)
    return delay + age_minutes


def route_travel_seconds(site_match, distance, as_of):
    arrival = site_match.site_signals.get('arrival')
    if site_match.facility_notice.get('segments') is not None and type(arrival) is int and arrival >= as_of:
        return arrival - as_of
    return math.ceil(distance / 1.1)


def service_deadline(site_match):
    deadline = site_match.site_signals.get('expires', site_match.facility_notice.get('facility_notice_live_until'))
    if type(deadline) is not int or isinstance(deadline, bool):
        raise Rejected('invalid-window', 'the route end time is unknown')
    return deadline


def select_site_matches(site_matches, site_query, site_rules, site_routing, limit):
    options = site_query.public_access_need.options
    current_site = options.get('origin')
    if current_site is not None and (not isinstance(current_site, list) or len(current_site) != 2):
        raise Rejected('invalid-location', 'use a two-dimensional local walking origin')
    point = tuple(finite(v, 'origin', -100_000, 100_000) for v in current_site) if current_site is not None else None
    allowed = finite(options.get('walk_limit', 3000), 'walk_limit', 1, 100_000)
    as_of = site_query.public_access_need.site_as_of
    selected, site_missing = [], Counter()
    for site in site_matches:
        try:
            distance = site_route_distance(site, point)
            reading = route_queue_reading(site)
            delay = finite(reading.get('queue_wait_minutes', 0), 'queue_wait_minutes', 0, 60)
            deadline = service_deadline(site)
            age = queue_observation_age(site, reading, as_of)
            expected_delay = expected_queue_minutes(delay, age)
            walk_seconds = route_travel_seconds(site, distance, as_of)
            travel = walk_seconds + round(expected_delay * 60)
        except Rejected:
            # One malformed distance, queue reading or route cannot poison the
            # rest of the batch: mask it alone and keep ranking the others.
            site_missing['walking-route-incomplete'] += 1
            continue
        if distance > allowed:
            site_missing['outside-walking-radius'] += 1
            continue
        remaining = deadline - as_of
        if travel >= remaining:
            site_missing['closes-before-walk-in'] += 1
            continue
        site_score = 1000 / (1 + travel) + site.site_score / 100
        selected.append((site_score, site.enrich(distance=round(distance, 2),
                                                 estimated_arrival=as_of + travel,
                                                 queue_wait_minutes=round(delay, 2),
                                                 queue_wait_minutes_expected=round(expected_delay, 2),
                                                 queue_observed_at=as_of - age,
                                                 walk_seconds=walk_seconds)))
    return FacilityNoticeSelection(tuple(scaled(value, venue) for value, venue in top(selected)[:limit]), dict(site_missing), ('walk-before-closing',), site_routing)


def plan_visit_priority(site_match, site_query, site_rules):
    site_recorded = site_match.site_signals.get('approach_eta_minutes')
    if site_recorded is None:
        return site_match
    preference = site_query.public_access_need.options.get('plan_visit_preference')
    if preference is None:
        return site_match
    wanted = finite(preference, 'plan_visit_preference', 0, 1_000_000)
    direction = 1
    deviation = direction * (site_recorded - wanted)
    if deviation > 0:
        return site_match.enrich(site_outside_preference=True)
    relative = min(1.0, -deviation / max(1, wanted))
    return site_match.enrich(site_outside_preference=False,
                      site_relative_preference=round(relative, 4))



def site_timing_eligible(site_record, site_criteria):
    latest = site_criteria.public_access_need.options.get('site_computed_after')
    if latest is None:
        return True
    site_threshold = integer(latest, 'site_computed_after', site_minimum=1)
    if site_threshold > site_criteria.public_access_need.site_as_of:
        raise Rejected('future-ranking-cutoff', 'ranking freshness cutoff cannot be after the request')
    site_stamp = site_record.facility_notice.get('plan_visit_updated_at')
    if not isinstance(site_stamp, int):
        return False
    site_observed = integer(site_stamp, 'plan_visit_updated_at')
    return site_threshold <= site_observed <= site_criteria.public_access_need.site_as_of


def site_readiness_threshold(options):
    value = options.get('site_minimum_clearance')
    if value is None:
        return None
    return finite(value, 'site_minimum_clearance', 0, 100_000)
