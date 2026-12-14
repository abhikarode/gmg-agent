import json
import unittest

from people_match import MatchUnavailable, PeopleIndex, expertise_topic, recommend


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

    def test_broad_ai_queries_match_the_same_ordered_evidence_across_pages(self):
        topics = [
            member("Learning", "Machine learning engineer", "San Jose"),
            member("Acronym", "AI Infrastructure", "Fremont"),
            member("ML", "ML engineer", "Cupertino"),
            member("Judge", "", "San Ramon", _gmg_professional_evidence={
                "text": "Artificial intelligence hackathon mentor", "source": "GMG activity", "url": ""}),
            member("Generative", "Generative AI engineer", "Oakland"),
            member("Language", "Large language models", "Los Altos"),
            member("Research", "LLM researcher", "Palo Alto"),
            member("Reported", "Product Manager", "Mountain View",
                   _gmg_member_expertise=["Artificial intelligence and machine learning"]),
        ]
        index = PeopleIndex(topics + [
            member("Finance", "Business Intelligence Manager", "Fremont"),
            member("Training", "Learning and development", "Oakland"),
            member("Disjoint", "Artificial materials", "Palo Alto", Specialization="Intelligence"),
            member("Unrelated", "Mail systems", "San Jose"),
            member("Domain", "Manager at example.ai", "Fremont"),
            member("Embedded", "Accountant at Example AI", "San Jose"),
            member("Accountant", "", "San Jose", work_experiences=[
                {"designation": "Accountant", "company": "Example AI"}]),
            member("Contact", "", "San Jose", _gmg_linkedin_work={"company": "Example AI"}),
            member("Unlocated", "AI Engineer at Bay Area Labs", ""),
            member("Remote", "LLM engineer", "San Diego"),
            member("Other country", "AI engineer", "San José", **{"current-country": "Costa Rica"}),
        ])
        expected = None
        for need, place in [
            ("AI", "Bay Area"), ("Artificial Intelligence", "Bay Area"),
            ("artificial intelligence (AI)", "Bay Area"), ("AI / ML", "Bay Area"),
            ("AI and machine learning", "Bay Area"), ("AI experts near the SF Bay Area", ""),
            ("Use GMG Desk and check Bay Area professionals who are experts in AI", ""),
            ("मला बे एरियात कृत्रिम बुद्धिमत्ता तज्ञ शोधा", ""),
        ]:
            with self.subTest(need=need):
                self.assertEqual(expertise_topic(need), "ai")
                resolved, matches = index.directory_candidates(need, place)
                self.assertEqual(resolved, "Bay Area")
                names = [m.member["name"] for m in matches]
                self.assertCountEqual(names, [m["name"] for m in topics])
                self.assertEqual(names[0], "Reported")
                if expected is None:
                    expected = names
                self.assertEqual(names, expected)
                self.assertEqual([m.name for m in index.suggest(need, place, "offline").members], names[:6])

    def test_supply_chain_enforces_phrases_and_recorded_locations(self):
        index = PeopleIndex([
            member("Procurement", "Procurement Lead", "Fremont"),
            member("Direct", "NPI Supply Chain Program Manager", "San Jose"),
            member("Acronym", "SCM consultant", "Oakland"),
            member("Logistics", "Logistics", "Palo Alto"),
            member("Reported", "", "San Jose", _gmg_member_expertise=["Procurement, supply chain and logistics"]),
            member("Power", "Power Supply Engineer", "Oakland"),
            member("Typo", "Suppky chain", "Oakland"),
            member("Retail", "Chain store management", "San Jose"),
            member("Split", "Supply", "San Jose", Specialization="Chain"),
            member("Separate", "Supply manager at Retail Chain", "Oakland"),
            member("Adjacent", "Operations Manager", "Palo Alto"),
            member("Remote", "Supply-chain specialist", "Los Angeles"),
            member("Unlocated", "SCM consultant at San Jose", ""),
            member("Engineer", "", "San Jose", work_experiences=[
                {"designation": "Software Developer", "company": "Logistics Inc"}]),
        ])
        for need, place in [
            ("supply chain", "Bay Area"), ("supply-chain management", "Bay Area"),
            ("SCM", "Bay Area"), ("Supply Chain Management (SCM)", "Bay Area"),
            ("Procurement, supply chain and logistics", "Bay Area"),
            ("Supply‑chain management", "Bay Area"),
            ("Bay Area professionals who are experts in supply chain management", ""),
            ("Use GMG desk and check bay area professionals who are experts in suppky chain management", ""),
            ("suply-chain management", "Bay Area"),
            ("बे एरियात पुरवठा साखळी व्यवस्थापन", ""),
        ]:
            with self.subTest(need=need):
                self.assertEqual(expertise_topic(need), "supply_chain")
                resolved, matches = index.directory_candidates(need, place)
                self.assertEqual(resolved, "Bay Area")
                self.assertEqual([m.member["name"] for m in matches],
                                 ["Reported", "Direct", "Acronym", "Procurement", "Logistics"])
        self.assertEqual(len(index.directory_candidates("SCM", "")[1]), 7)
        self.assertEqual(len(index.directory_candidates("SCM in San Jose", "")[1]), 2)
        self.assertEqual(index.directory_candidates("SCM", "Boston")[1], [])
        self.assertEqual(index.directory_candidates("SCM in Cupertino", "")[1], [])
        self.assertIn("Engineer", [m.member["name"] for m in index.directory_candidates("Logistics Inc", "")[1]])

    def test_specific_or_ambiguous_needs_are_left_for_the_planner(self):
        for need in ("AI governance", "AI for diagnostics", "AI engineer", "SCM implementation",
                     "AI and supply chain", "chain management", "business intelligence", "suppky", "suply chain for healthcare",
                     "logistics software", "mail", "supply chain for healthcare", "generative AI"):
            with self.subTest(need=need):
                self.assertEqual(expertise_topic(need), "")

    def test_directory_candidates_do_not_inherit_the_model_or_display_limit(self):
        people = [member(f"Specialist {i}", "Tax Accountant", "Oakland") for i in range(30)]
        index = PeopleIndex(people)
        _, results = index.directory_candidates("accountant", "Bay Area")
        self.assertEqual([r.member["name"] for r in results], [m["name"] for m in people])
        self.assertEqual(len(index.suggest("accountant", "Bay Area", "").members), 6)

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
