from tests.fixtures_local import CatalogCase
from civic_facilities.contracts import FacilityNoticeMatch, Rejected
from civic_facilities.location_postings.service import retrieve_facility_notices
from civic_facilities.street_coverage.service import screen_facility_notices, visible_facility_notices
from civic_facilities.opening_calendar.service import context_for_facility_notices
from civic_facilities.walking_priority.service import order_site_matches
from civic_facilities.opening_calendar.contracts import FacilityNoticeContext


class TestLiveSelection(CatalogCase):

    def ordered(self, **site_changes):
        instructions = self.parse_site_query(**site_changes)
        site_visible = visible_facility_notices(self.site_edition, instructions)[0]
        site_matches = retrieve_facility_notices(instructions, self.site_edition, site_visible)
        site_eligible = screen_facility_notices(site_matches.site_matches, instructions, self.site_edition.site_rules)
        quoted = context_for_facility_notices(site_eligible.site_eligible, instructions, self.site_edition, None)
        return order_site_matches(quoted, instructions, self.site_edition.site_rules)

    def test_default_order_is_nonempty_and_unique(self):
        selected = self.ordered()
        self.assertTrue(selected.found)
        self.assertEqual(len(selected.found), len({site_match.key for site_match in selected.found}))

    def test_irrelevant_numeric_outlier_does_not_propagate(self):
        # TRAP-32: Invalid floating-point scores cannot enter ordering or JSON.
        site_matches = FacilityNoticeContext((FacilityNoticeMatch(self.site_record(), float('nan')),), {})
        site_outcome = order_site_matches(site_matches, self.parse_site_query(), self.site_edition.site_rules)
        self.assertFalse(site_outcome.found)
        self.assertEqual(site_outcome.holds['invalid-relevance'], 1)

    def test_empty_candidates_preserve_route_metadata(self):
        state = FacilityNoticeContext((), {}, {'variant': 'control'})
        site_result = order_site_matches(state, self.parse_site_query(), self.site_edition.site_rules)
        self.assertEqual(site_result.route, {'variant': 'control'})
        self.assertFalse(site_result.found)

    def test_request_floor_can_disqualify_results(self):
        state = self.ordered(options={'minimum_relevance': 100_000})
        self.assertFalse(state.found)
        self.assertIn('insufficient-relevance', state.holds)

    def test_output_order_is_stable_across_identical_requests(self):
        original = self.ordered()
        another = self.ordered()
        self.assertEqual([site_match.key for site_match in original.found], [site_match.key for site_match in another.found])

    def test_selected_items_are_traceable_to_scored_candidates(self):
        selected = self.ordered()
        for site_result in selected.found:
            self.assertIsInstance(site_result.site_signals['publish_priority_score'], float)
            self.assertGreater(site_result.facility_notice['_revision'], 0)

    def test_preference_changes_actual_business_selection(self):
        site_changes = {'walk_limit': 1}
        self.assertFalse(self.ordered(options=site_changes).found)

    def route(self, key, segments, **changes):
        route = self.site_record() | changes
        route['id'] = key
        route['segments'] = segments
        route.pop('windows', None)
        route.pop('blackouts', None)
        return route

    def measured(self, key, segments, site_signals=None, **changes):
        signals = {'publish_observed_value': self.site_as_of} | (site_signals or {})
        return FacilityNoticeMatch(self.route(key, segments, **changes), 1.0, (), signals)

    def ranked(self, matches, **site_changes):
        quoted = FacilityNoticeContext(tuple(matches), {})
        return order_site_matches(quoted, self.parse_site_query(**site_changes), self.site_edition.site_rules)

    def test_route_walks_the_whole_distance_not_a_single_leg(self):
        # The walking cap applies to the total journey.
        route = self.measured('long-route', [{'distance': 2000}, {'distance': 2000}])
        state = self.ranked([route], options={'walk_limit': 3000})
        self.assertFalse(state.found)
        self.assertEqual(state.holds['outside-walking-radius'], 1)

    def test_any_segment_closing_before_it_is_walked_rules_out_the_route(self):
        # A route whose second leg's gate shuts before arrival cannot be listed.
        closed = {'distance': 60, 'windows': [[self.site_as_of, self.site_as_of + 6]],
                  'facility_notice_live_until': self.site_as_of + 6}
        route = self.measured('closing-route', [{'distance': 10, 'windows': [[self.site_as_of, self.site_as_of + 7200]]},
                                                closed])
        quoted = context_for_facility_notices((route,), self.parse_site_query(), self.site_edition, None)
        self.assertIn('gate-closes-before-arrival', quoted.held)
        state = order_site_matches(quoted, self.parse_site_query(), self.site_edition.site_rules)
        self.assertFalse(state.found)

    def test_fresh_short_queue_outranks_stale_short_queue_on_a_farther_walk(self):
        # Near by is quick to reach but its queue report is late; the farther
        # site just reported a short queue, so the system chooses the farther one.
        near = self.measured('near-stale', [{'distance': 30, 'queue_wait_minutes': 2.0,
                                             'plan_visit_updated_at': self.site_as_of - 600}],
                             {'facility_notice_evidence': [{'as_of': self.site_as_of - 600}]})
        far = self.measured('far-fresh', [{'distance': 260, 'queue_wait_minutes': 2.0,
                                          'plan_visit_updated_at': self.site_as_of - 30}],
                            {'facility_notice_evidence': [{'as_of': self.site_as_of - 30}]})
        state = self.ranked([near, far])
        self.assertEqual([item.key for item in state.found], ['far-fresh', 'near-stale'])
        self.assertIn('system-priority:far-fresh:walk-and-queue', state.notes)

    def test_one_broken_reading_does_not_drop_the_other_candidates(self):
        broken = self.measured('broken', [{'distance': float('inf')}])
        healthy = self.measured('healthy', [{'distance': 40}])
        state = self.ranked([broken, healthy])
        self.assertEqual([item.key for item in state.found], ['healthy'])
        self.assertIn('walking-route-incomplete', state.holds)

    def test_queue_values_beyond_the_band_do_not_overflow_the_order(self):
        # An out-of-range queue reading is dropped alone; the other site ranks.
        broken = self.measured('fresh-queue', [{'distance': 30, 'queue_wait_minutes': 10 ** 9}])
        healthy = self.measured('healthy', [{'distance': 40}])
        state = self.ranked([broken, healthy])
        self.assertEqual([item.key for item in state.found], ['healthy'])
        self.assertEqual(state.holds['walking-route-incomplete'], 1)

    def test_unknown_route_end_is_masked_not_crashing(self):
        route = self.measured('no-end', [{'distance': 40}])
        route.facility_notice.pop('facility_notice_live_until')
        state = self.ranked([route])
        self.assertFalse(state.found)
        self.assertEqual(state.holds['walking-route-incomplete'], 1)
