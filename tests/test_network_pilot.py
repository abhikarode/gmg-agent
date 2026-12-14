from copy import deepcopy
import unittest

from member_enrichment import LINKEDIN_CONNECTION_SOURCE, merge_network_contacts, visible_directory
from people_match import PeopleIndex
from prepare_network_pilot import prepare_connections


class NetworkPilotTests(unittest.TestCase):
    def test_visible_directory_filters_hidden_profiles_before_enrichment(self):
        members = [
            {"name": "Visible", "unique_profile_id": "one", "visible_to_members": True,
             "profile_url_linkedin": "linkedin.com/in/visible"},
            {"name": "Legacy", "unique_profile_id": "two"},
        ]
        for flag in (False, None, 1, "yes"):
            with self.subTest(flag=flag):
                hidden = {"name": "Hidden", "unique_profile_id": "three", "visible_to_members": flag,
                          "profile_url_linkedin": "https://uk.linkedin.com/in/HIDDEN/?original=1"}
                contacts = [
                    {"name": "Different spelling", "profile_url_linkedin": "linkedin.com/in/hidden"},
                    {"name": "Hidden contact", "profile_url_linkedin": "linkedin.com/in/other",
                     "visible_to_members": flag},
                    {"name": "Visible", "profile_url_linkedin": "linkedin.com/in/visible",
                     "visible_to_members": flag, "_gmg_linkedin_work": {"company": "Private Co"}},
                ]
                self.assertEqual(visible_directory([*members, hidden], []), members)
                self.assertEqual(visible_directory([*members, hidden], contacts), members)

    def test_visible_directory_shares_only_safe_network_fields_without_mutation(self):
        members = [{"name": "Existing", "unique_profile_id": "one",
                    "profile_url_linkedin": "linkedin.com/in/existing", "current-city": "San Jose"}]
        contacts = [
            {"name": name, "profile_url_linkedin": f"https://www.linkedin.com/in/{key}/",
             "unique_profile_id": f"gmg-directory:linkedin:in/{key}",
             "_gmg_connection_source": "Private donor label", "email": "private@example.test",
             "_gmg_linkedin_work": {"company": "Example Co", "designation": "Seed Investor"},
             "current-city": "San Jose", "Specialization": "Private specialty"}
            for name, key in (("Existing", "existing"), ("Network Only", "network"))
        ]
        contacts[1]["visible_to_members"] = True
        original = deepcopy((members, contacts))
        merged = visible_directory(members, contacts)
        self.assertEqual((members, contacts), original)
        self.assertEqual(merged, [
            {**members[0], "_gmg_linkedin_work": {"company": "Example Co"}},
            {"name": "Network Only", "profile_url_linkedin": "https://www.linkedin.com/in/network/",
             "unique_profile_id": "gmg-directory:linkedin:in/network",
             "_gmg_connection_source": LINKEDIN_CONNECTION_SOURCE,
             "_gmg_linkedin_work": {"company": "Example Co"}},
        ])
        people = PeopleIndex(merged)
        self.assertEqual(people.suggest("Startup funding", "", "directory").members, [])
        self.assertEqual([m.name for m in people.suggest("Example Co", "Bay Area", "directory").members],
                         ["Existing"])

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
