# ==========================================================
# Unit & Integration Tests for RAPTOR Journey Planner
# File: backend/test_raptor.py
# ==========================================================

import os
import sys
import unittest

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from raptor import RaptorRouter
from router import transit_router
from benchmark import run_benchmark
from main import get_directions, post_directions, health_check, JourneyRequest


class TestRaptorRouter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raptor = RaptorRouter()

    def test_preprocessing_indexes(self):
        self.assertGreaterEqual(len(self.raptor.routes), 46)
        self.assertEqual(len(self.raptor.route_stops), len(self.raptor.routes))
        self.assertEqual(len(self.raptor.route_segments), len(self.raptor.routes))

        # Every indexed (route_idx, pos) must match route_stops[route_idx][pos]
        for stop_id, entries in self.raptor.stop_routes.items():
            for r_idx, pos in entries:
                self.assertEqual(self.raptor.route_stops[r_idx][pos], stop_id)

        # Footpaths must be precomputed, symmetric, and within max_footpath_km
        total_fp = sum(len(v) for v in self.raptor.footpaths.values())
        self.assertGreater(total_fp, 0)
        for s1, neighbors in self.raptor.footpaths.items():
            for s2, dist_km, walk_mins in neighbors:
                self.assertNotEqual(s1, s2)
                self.assertLessEqual(dist_km, self.raptor.max_footpath_km)
                self.assertGreater(walk_mins, 0.0)

    def test_multi_transfer_support_up_to_k3(self):
        # Najafgarh -> Anand Vihar or Kapashera -> Noida Sec 16 leverages 2+ transfers cleanly
        res = transit_router.plan_journey(
            "Najafgarh Terminal", "Anand Vihar ISBT",
            departure_time="09:00", include_road_geometry=False, max_transfers=3
        )
        self.assertEqual(res["routing_algorithm"], "RAPTOR")
        self.assertEqual(res["max_transfers"], 3)
        self.assertGreater(res["options_count"], 0)
        best = res["options"][0]
        self.assertLessEqual(best["transfers_count"], 3)
        self.assertEqual(best["routing_algorithm"], "RAPTOR")
        self.assertGreaterEqual(best["raptor_round"], 1)

    def test_lat_lng_and_landmark_resolution(self):
        res_coords = transit_router.plan_journey(
            "28.6675, 77.2285", "28.5494, 77.2528",
            departure_time="14:00", include_road_geometry=False
        )
        self.assertGreater(res_coords["options_count"], 0)
        res_landmark = transit_router.plan_journey(
            "India Gate", "AIIMS",
            departure_time="09:00", include_road_geometry=False
        )
        self.assertGreater(res_landmark["options_count"], 0)

    def test_traffic_peak_vs_off_peak_impact(self):
        peak = transit_router.plan_journey(
            "Hauz Khas", "Rohini West", departure_time="09:00", include_road_geometry=False
        )
        off_peak = transit_router.plan_journey(
            "Hauz Khas", "Rohini West", departure_time="14:00", include_road_geometry=False
        )
        self.assertGreater(
            peak["options"][0]["total_duration_mins"],
            off_peak["options"][0]["total_duration_mins"]
        )

    def test_preferences_ordering(self):
        few_xfer = transit_router.plan_journey(
            "Kashmere Gate ISBT", "Nehru Place Bus Terminal",
            preference="fewer_transfers", include_road_geometry=False
        )
        x_counts = [o["transfers_count"] for o in few_xfer["options"]]
        self.assertEqual(x_counts, sorted(x_counts))

    def test_api_directions_backward_compatible_and_osrm(self):
        health = health_check()
        self.assertEqual(health["status"], "healthy")
        self.assertEqual(health["routing_algorithm"], "RAPTOR")
        self.assertGreater(health["footpath_links_count"], 0)

        payload = get_directions(
            origin="Badarpur Border Terminal",
            destination="Dhaula Kuan Interchange",
            departure_time="09:00",
            preference="fastest",
            max_transfers=3
        )

        # Verify all legacy required keys + additive RAPTOR keys
        for key in [
            "origin", "destination", "departure_hour", "departure_clock_time",
            "google_maps_url", "preference", "options_count", "options",
            "routing_algorithm", "max_transfers", "raptor_rounds_executed"
        ]:
            self.assertIn(key, payload)

        opt = payload["options"][0]
        for key in [
            "option_id", "title", "summary_route", "total_duration_mins",
            "formatted_duration", "departure_clock_time", "arrival_clock_time",
            "journey_time_statement", "in_vehicle_mins", "total_walk_km",
            "total_walk_mins", "wait_time_mins", "transfers_count",
            "traffic_delay_mins", "crowd_level", "google_maps_comparison",
            "legs", "path_coordinates", "routing_algorithm", "raptor_round"
        ]:
            self.assertIn(key, opt)

        # Verify OSRM road geometry is still populated with road coordinates
        self.assertGreater(len(opt["path_coordinates"]), 20)

        # Verify POST endpoint parity
        post_res = post_directions(
            JourneyRequest(origin="Hauz Khas", destination="Rohini West", departure_time="09:00")
        )
        self.assertEqual(post_res["routing_algorithm"], "RAPTOR")
        self.assertGreater(post_res["options_count"], 0)

    def test_benchmark_regression(self):
        bm = run_benchmark()
        self.assertEqual(bm["status"], "PASS")
        self.assertGreaterEqual(bm["overall_model_accuracy_score"], 85.0)
        self.assertGreaterEqual(bm["correlation_with_google_maps_r2"], 0.80)


if __name__ == "__main__":
    unittest.main(verbosity=2)
