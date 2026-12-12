import json
import unittest

from people_match import MatchUnavailable, PeopleIndex, recommend


def member(name, title, city, **fields):
    return {
        "name": name, "current-city": city, "current-state": "California",
        "current-country": "United States", "work_experiences": [{"designation": title}],
        **fields,
    }


class PeopleMatchTests(unittest.TestCase):
    def setUp(self):
        self.index = PeopleIndex([
            member("GMG Member One", "Tax Accountant", "San Jose",
                   primary_email="private@example.test",
                   profile_url_linkedin="https://www.linkedin.com/in/test/?utm_source=search",
                   _gmg_linkedin_work={"designation": "Tax Accountant", "company": "Example"}),
            member("GMG Member Two", "Tax Accountant", "Los Angeles"),
            member("GMG Member Three", "Engineering Manager", "San Jose"),
        ])

    def test_model_is_constrained_to_real_evidence_and_selected_location(self):
        def complete(_system, request, _schema, _timeout):
            payload = json.loads(request)
            if "candidates" not in payload:
                return json.dumps({"intent": "Help with taxes", "terms": ["tax accountant", "accounting manager"]})
            self.assertEqual(len(payload["candidates"]), 1)
            self.assertNotIn("GMG Member", request)
            self.assertNotIn("private@", request)
            self.assertNotIn("linkedin.com", request)
            return json.dumps({"matches": [{"id": 91, "evidence": 1}, {"id": 1, "evidence": 1}]})

        result = recommend(self.index, "मला करासाठी मदत हवी आहे", "Bay Area", "test-model", complete)
        self.assertEqual(result.ranking, "model")
        self.assertEqual([card.name for card in result.members], ["GMG Member One"])
        self.assertEqual(result.members[0].summary, "Tax Accountant at Example")
        self.assertEqual(result.members[0].summarySource, "LinkedIn export")
        self.assertEqual(result.members[0].linkedin, "https://www.linkedin.com/in/test")

    def test_generic_partial_overlaps_do_not_create_candidate_and_place_must_be_explicit(self):
        self.assertEqual(self.index.retrieve(["Accounting Manager"], "San Jose"), [])
        self.assertEqual(self.index.resolve_place("", "San Jose", "Need an accountant"), "")
        self.assertEqual(self.index.resolve_place("", "San Jose", "Need an accountant in San Jose"), "San Jose")

    def test_ranking_failure_is_labeled_and_planning_failure_does_not_guess(self):
        def complete(_system, request, _schema, _timeout):
            if "candidates" in json.loads(request):
                raise MatchUnavailable("offline")
            return '{"terms":["accountant"]}'

        matches = recommend(self.index, "Help with my finances", "", "test-model", complete)
        self.assertEqual(matches.ranking, "directory")
        self.assertEqual(len(matches.members), 2)
        with self.assertRaises(MatchUnavailable):
            recommend(self.index, "Help with my finances", "", "test-model", lambda *_: "invalid")

    def test_bay_area_topic_keeps_direct_evidence_with_incomplete_model_ranking(self):
        index = PeopleIndex([
            member("Local Mentor", "", "San Ramon", _gmg_professional_evidence={
                "text": "Artificial intelligence hackathon mentor and judge",
                "source": "GMG activity", "url": "https://www.garjemarathi.com/",
            }),
            member("Remote Mentor", "Artificial intelligence mentor", "Los Angeles"),
        ])

        def complete(_system, request, _schema, _timeout):
            if "candidates" in json.loads(request):
                return '{"matches":[]}'
            return '{"terms":["AI systems architect"]}'

        result = recommend(index, "Artificial Intelligence in Bay Area", "", "test-model", complete)
        self.assertEqual(result.place, "Bay Area")
        self.assertEqual([match.name for match in result.members], ["Local Mentor"])
        self.assertEqual(result.members[0].sourceUrl, "https://www.garjemarathi.com/")

    def test_directory_fallback_interprets_common_marathi_terms_and_keeps_place(self):
        def unavailable(*_):
            raise MatchUnavailable("allowance")

        result = recommend(self.index, "मला हिशेब आणि करासाठी मदत हवी आहे", "Bay Area",
                           "test-model", unavailable, fallback_on_plan_failure=True)
        self.assertEqual(result.ranking, "directory")
        self.assertEqual(result.place, "Bay Area")
        self.assertEqual([match.name for match in result.members], ["GMG Member One"])

    def test_other_location_matches_a_recorded_region_but_never_a_company(self):
        people = PeopleIndex([
            member("Local Mentor", "Seed investor", "Denver", **{"current-state": "Colorado"}),
            member("Elsewhere", "Seed investor at Colorado Studio", "San Jose"),
        ])
        self.assertEqual([person.name for person in people.suggest("Startup funding", "Colorado", "").members],
                         ["Local Mentor"])
        self.assertEqual(people.suggest("Startup funding", "Edinburgh", "").members, [])

    def test_start_up_funding_fallback_requires_funding_evidence_and_location(self):
        index = PeopleIndex([
            member("Local Investor", "Venture Capital Partner", "San Jose"),
            member("Local Operator", "Startup Operations", "San Jose"),
            member("Remote Investor", "Angel Investor", "Los Angeles"),
        ])
        result = index.suggest("Start up funding", "Bay Area", "test-model")
        self.assertEqual(result.place, "Bay Area")
        self.assertEqual(result.ranking, "directory")
        self.assertEqual([match.name for match in result.members], ["Local Investor"])

        def complete(_system, request, _schema, _timeout):
            payload = json.loads(request)
            if "candidates" not in payload:
                return '{"terms":["startup operations","investor"]}'
            self.assertEqual(payload["candidates"][0]["evidence"], ["Venture Capital Partner"])
            self.assertEqual(len(payload["candidates"]), 1)
            return '{"matches":[]}'

        ranked = recommend(index, "Start up funding", "Bay Area", "test-model", complete)
        self.assertEqual(ranked.ranking, "directory")
        self.assertEqual([match.name for match in ranked.members], ["Local Investor"])

    def test_funding_uses_specific_recorded_phrases_with_a_strict_bay_area_filter(self):
        local = [
            member("Local VC", "VC Partner", "San José"),
            member("Local Seed", "Seed Investments", "San Mateo, CA"),
            member("Local Venture", "", "San Francisco Bay Area",
                   _gmg_linkedin_work={"designation": "Venture Investor"}),
            member("Local Startup", "", "Oakland", Specialization="Start-up fund raising"),
            member("Local Angel", "Angel Investing", "Fremont"),
        ]
        index = PeopleIndex(local + [
            member("Office", "Startup operations", "Fremont", Specialization="Charity fundraising"),
            member("Finance", "Corporate Finance", "Oakland"),
            member("Generic", "Investor", "Palo Alto"),
            member("Charity", "Charity fundraising", "San Mateo"),
            member("Unlocated", "VC Partner", ""),
            member("Other State", "Seed Investments", "San Mateo", **{"current-state": "FL"}),
            member("Other Country", "Angel Investor", "San José", **{"current-country": "Costa Rica"}),
            member("Remote", "Angel Investor", "San Diego, CA"),
        ])
        for need in ("Startup funding", "Start up funding", "Funding for my start-up", "स्टार्टअपसाठी निधी"):
            with self.subTest(need=need):
                result = index.suggest(need, "Bay Area", "offline")
                self.assertEqual(result.place, "Bay Area")
                self.assertCountEqual([m.name for m in result.members], [m["name"] for m in local])

    def test_hosted_funding_search_enforces_explicit_region_before_ranking(self):
        index = PeopleIndex([
            member("Local", "Venture Investor", "San Francisco Bay Area"),
            member("Remote", "Angel Investor", "Miami"),
            member("Local Operator", "Startup Operations", "Oakland"),
        ])

        def complete(_system, request, _schema, _timeout):
            payload = json.loads(request)
            if "candidates" not in payload:
                return '{"terms":["operations","investor"],"place":""}'
            self.assertEqual(payload["candidates"], [{"id": 1, "evidence": ["Venture Investor"]}])
            return '{"matches":[{"id":1,"evidence":1}]}'

        result = recommend(index, "Startup funding in the Bay Area", "", "test-model", complete)
        self.assertEqual(result.place, "Bay Area")
        self.assertEqual(result.ranking, "model")
        self.assertEqual([m.name for m in result.members], ["Local"])
