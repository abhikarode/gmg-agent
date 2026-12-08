import unittest

from member_enrichment import merge_network_contacts
from people_match import PeopleIndex
from prepare_network_pilot import prepare_connections


class NetworkPilotTests(unittest.TestCase):
    def test_import_and_merge_preserve_alma_shines_identity(self):
        snapshot, stats = prepare_connections([
            ["Pilot", "Person", "https://linkedin.com/in/pilot-person/?trk=sample", "AWS", "Network Engineer"],
            ["Pilot", "Person", "https://www.linkedin.com/in/pilot-person/", "AWS", "Network Engineer"],
            ["Two", "People", "https://www.linkedin.com/in/unrelated-person/", "Example Company", "Developer"],
            ["Two", "People", "https://example.test/in/no-profile", "Example Company", "Developer"],
        ])
        self.assertEqual(stats, {"input_rows": 4, "duplicate_rows": 1, "unusable_rows": 1,
                                 "usable_profiles": 2, "ambiguous_urls": 0})
        original = [
            {"name": "Pilot Person", "unique_profile_id": "alma-id", "profile_url_linkedin": "https://linkedin.com/in/pilot-person"},
            {"name": "Pilot Person", "unique_profile_id": "old-duplicate", "profile_url_linkedin": "https://linkedin.com/in/pilot-person/"},
            {"name": "Two People", "unique_profile_id": "another-person"},
        ]
        merged = merge_network_contacts(original, snapshot["users"])
        self.assertEqual([member["unique_profile_id"] for member in merged],
                         ["alma-id", "another-person", "gmg-directory:linkedin:in/unrelated-person"])
        self.assertNotIn("_gmg_linkedin_work", original[0])
        self.assertNotIn("_gmg_connection_source", merged[0])
        self.assertEqual(merged[0]["_gmg_linkedin_work"]["company"], "AWS")
        matches = PeopleIndex(merged).suggest("network engineer", "", "directory")
        self.assertIn("Pilot Person", [person.name for person in matches.members])
