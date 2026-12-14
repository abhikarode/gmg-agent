"""Directory-only matching uses artificial intelligence and हिशेब / करासाठी aliases."""

import unittest
from unittest.mock import Mock, patch

if __package__:
    from .test_mcp_member_lookup import DirectoryClient, SAM
else:
    from test_mcp_member_lookup import DirectoryClient, SAM


EXPERTISE = "gmg_find_expertise"
LOCAL = {
    **SAM,
    "name": "Local Example", "current-city": "Oakland", "current-state": "CA",
    "work_experiences": [{"designation": "Machine Learning Engineer", "company": "Sample Lab"}],
    "profile_url_linkedin": "https://www.linkedin.com/in/local-example/?utm_source=example",
    "primary_email": "private@example.org", "unique_profile_id": "internal",
}
LOCAL_CARD = {
    "name": "Local Example", "role": "Machine Learning Engineer", "organization": "Sample Lab",
    "location": "Oakland, CA", "linkedin": "https://www.linkedin.com/in/local-example",
}
ACCOUNTANT = {
    **SAM, "current-city": "San Jose", "work_experiences": [{"designation": "Tax Accountant"}],
}
ACCOUNTANT_CARD = {"name": "Sam Example", "role": "Tax Accountant", "organization": "", "location": "San Jose"}


class ExpertiseTest(DirectoryClient, unittest.TestCase):
    def check_available(self, client):
        self.assertIn(EXPERTISE, self.names(client))

    def test_suggestions_are_local_visible_and_projected_without_provider(self):
        rows = [
            {**LOCAL, "name": "Elsewhere", "current-city": "Los Angeles"},
            {**LOCAL, "name": "Hidden", "visible_to_members": False},
            {**LOCAL, "name": "Unmarked", "visible_to_members": None},
            {**LOCAL, "name": "private@example.org"}, LOCAL, ACCOUNTANT,
        ]
        with self.client(lambda: rows) as client, patch("people_match.recommend", side_effect=OSError) as provider:
            self.check_available(client)
            query = {"need": "artificial intelligence", "location": "Bay Area"}
            self.assert_cards(self.call(client, query, EXPERTISE), [LOCAL_CARD])
            self.assert_cards(self.call(client, {"name": "Local"}), [])
            provider.assert_not_called()

    def test_marathi_synonyms_and_unrelated_queries(self):
        rows = [ACCOUNTANT, {**ACCOUNTANT, "name": "Elsewhere", "current-city": "Los Angeles"}]
        with self.client(lambda: rows) as client:
            self.check_available(client)
            for need in ("मला हिशेब आणि करासाठी मदत हवी आहे", "हिशेब", "करासाठी", "लेखांकन"):
                with self.subTest(need=need):
                    self.assert_cards(self.call(client, {"need": need, "location": "Bay Area"}, EXPERTISE),
                                      [ACCOUNTANT_CARD])
            for need in ("हिसेबब", "accoutnant", "marine biologist"):
                self.assert_cards(self.call(client, {"need": need}, EXPERTISE), [])

    def test_denial_and_validation_precede_directory_read(self):
        reader = Mock(return_value=[])
        with self.client(reader) as client:
            self.check_available(client)
            for args in ({}, {"need": ""}, {"need": " "}, {"need": 1}, {"need": "x" * 501},
                         {"need": "AI", "location": "x" * 91}, {"need": "AI", "location": None},
                         {"need": "AI", "member": "other"}):
                with self.subTest(args=args):
                    self.assert_error(self.call(client, args, EXPERTISE), "INVALID_ARGUMENTS")
            self.roster.clear()
            self.assertNotIn(EXPERTISE, self.names(client))
            self.assert_error(self.call(client, {"need": "AI"}, EXPERTISE), "ACCESS_DENIED")
        with self.client(reader, kind="partner") as client:
            self.assertNotIn(EXPERTISE, self.names(client))
            self.assert_error(self.call(client, {"need": "AI"}, EXPERTISE), "ACCESS_DENIED")
        reader.assert_not_called()

    def test_boundaries_and_five_results(self):
        rows = [{**ACCOUNTANT, "name": f"Accountant {i}"} for i in range(8)]
        with self.client(lambda: rows) as client:
            self.check_available(client)
            self.assert_cards(self.call(client, {"need": "x" * 500, "location": "y" * 90}, EXPERTISE), [])
            self.assert_cards(self.call(client, {"need": "accountant"}, EXPERTISE),
                              [{**ACCOUNTANT_CARD, "name": f"Accountant {i}"} for i in range(5)])

    def test_namesakes_are_never_joined_by_display_name(self):
        other = {**ACCOUNTANT, "name": LOCAL["name"], "current-city": LOCAL["current-city"]}
        with self.client(lambda: [other, LOCAL]) as client:
            self.check_available(client)
            self.assert_cards(self.call(client, {"need": "artificial intelligence"}, EXPERTISE), [LOCAL_CARD])
            self.assert_cards(self.call(client, {"need": "accountant"}, EXPERTISE),
                              [{**ACCOUNTANT_CARD, "name": LOCAL["name"], "location": "Oakland"}])
