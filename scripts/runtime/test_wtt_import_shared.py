import sys
import unittest
from pathlib import Path


RUNTIME_DIR = Path(__file__).resolve().parent
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))

import wtt_import_shared as shared


class WttImportSharedTests(unittest.TestCase):
    def test_timezone_uses_unified_country_and_legacy_location_rules(self):
        cases = [
            ("WTT Champions Montpellier 2026", "FRA", "Europe/Paris"),
            ("Generic event", "FRA", "Europe/Paris"),
            ("Generic event", "USA", None),
            ("WTT London", None, "Europe/London"),
            ("WTT event", "Ontario, California", "America/Los_Angeles"),
            ("China Smash", None, "Asia/Shanghai"),
            ("WTT event", "Japan", "Asia/Tokyo"),
            ("WTT Macau", None, "Asia/Macau"),
        ]
        for name, location, expected in cases:
            with self.subTest(name=name, location=location):
                self.assertEqual(expected, shared.infer_time_zone({"name": name, "location": location}))

    def test_infers_united_states_smash_time_zone_from_event_name(self):
        event = {
            "name": "United States Smash 2026",
            "location": "USA",
            "href": "/eventInfo?eventId=3242",
            "time_zone": None,
        }

        self.assertEqual("America/Los_Angeles", shared.infer_time_zone(event))

    def test_normalize_round_maps_main_draw_codes(self):
        cases = {
            "R128-": ("MAIN_DRAW", "R128"),
            "R64-": ("MAIN_DRAW", "R64"),
            "R64": ("MAIN_DRAW", "R64"),
            "R32-": ("MAIN_DRAW", "R32"),
            "8FNL": ("MAIN_DRAW", "R16"),
            "QFNL": ("MAIN_DRAW", "QF"),
            "SFNL": ("MAIN_DRAW", "SF"),
            "FNL-": ("MAIN_DRAW", "F"),
            "34--": ("MAIN_DRAW", "BR"),
            "BR": ("MAIN_DRAW", "BR"),
        }
        for raw, (stage, round_code) in cases.items():
            info = shared.normalize_round(raw)
            self.assertEqual(stage, info.stage_code, raw)
            self.assertEqual(round_code, info.round_code, raw)

    def test_normalize_round_maps_placement_codes(self):
        cases = {
            "58--": ("POSITION_DRAW", "P5_8"),
            "56--": ("POSITION_DRAW", "P5_6"),
            "78--": ("POSITION_DRAW", "P7_8"),
            "912-": ("POSITION_DRAW", "P9_12"),
            "910-": ("POSITION_DRAW", "P9_10"),
            "1112": ("POSITION_DRAW", "P11_12"),
            "1316": ("POSITION_DRAW", "P13_16"),
            "1314": ("POSITION_DRAW", "P13_14"),
            "1516": ("POSITION_DRAW", "P15_16"),
            "916-": ("POSITION_DRAW", "P9_16"),
            "1732": ("POSITION_DRAW", "P17_32"),
        }
        for raw, (stage, round_code) in cases.items():
            info = shared.normalize_round(raw)
            self.assertEqual(stage, info.stage_code, raw)
            self.assertEqual(round_code, info.round_code, raw)
        # Ensure plain numeric knockout sizes are not misclassified as placements.
        for non_placement in ("16", "32", "64", "128"):
            self.assertIsNone(shared.parse_placement_range(non_placement), non_placement)

    def test_normalize_round_maps_all_qualifying_rounds(self):
        for n in (1, 2, 3):
            info = shared.normalize_round(f"RND{n}")
            self.assertEqual("PRELIMINARY", info.stage_code)
            self.assertEqual(f"R{n}", info.round_code)

    def test_normalize_round_unknown_falls_back(self):
        info = shared.normalize_round("WHAT")
        self.assertEqual("UNKNOWN", info.stage_code)
        self.assertEqual("UNKNOWN", info.round_code)

    def test_normalize_status_maps_running_to_live(self):
        self.assertEqual("live", shared.normalize_status("Running"))
        self.assertEqual("live", shared.normalize_status("Intermediate"))

    def test_resolve_roster_player_id_matches_reversed_given_family_order(self):
        roster = {
            ("JPN", "ODO SATSUKI"): 133405,
            ("JPN", "TOGAMI SHUNSUKE"): 133694,
        }
        self.assertEqual(133405, shared.resolve_roster_player_id(roster, "JPN", "Satsuki ODO"))
        self.assertEqual(133694, shared.resolve_roster_player_id(roster, "JPN", "Shunsuke TOGAMI"))
        self.assertIsNone(shared.resolve_roster_player_id(roster, "CHN", "Satsuki ODO"))


if __name__ == "__main__":
    unittest.main()
