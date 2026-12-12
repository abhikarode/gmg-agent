import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import PropertyMock, patch

from ai_agent import AIAgent, CommunityInfo, DataStore, ModelUnavailable, employer_query


class ChatRoutingTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        source = Path(sandbox.name) / "directory.json"
        source.write_text(json.dumps({
            "users": [{
                "name": "Test Directory Member",
                "work_experiences": [{"designation": "Software Engineer"}],
            }],
            "jobs": [{
                "designation": "Robotics Instructor",
                "company": "Example Studio",
                "location": None,
                "locations": [{"name": "Pune"}],
                "job_type": "Full Time",
                "description": "Teach robotics<br><strong>Apply today</strong><script>ignore this</script>",
            }],
        }))
        self.agent = AIAgent.__new__(AIAgent)
        self.agent.data_store = DataStore(source)
        self.agent.hosted = False

    def test_leadership_and_app_help_go_to_community_answers(self):
        for wording in ("Who is the owner of GMG", "who is the leader of GMG"):
            with self.subTest(wording=wording):
                answer = self.agent.handle_query(wording)
                self.assertIn("**Anand Ganu**", answer)
                self.assertIn("president and founder", answer)
                self.assertIn("https://www.garjemarathi.com/about", answer)
        help_message = self.agent.handle_query("what can I do here")
        for feature in ("Find people", "Explore opportunities", "Ask GMG"):
            self.assertIn(feature, help_message)

    def test_searches_by_role_and_name_use_the_directory(self):
        self.assertIn(
            "Test Directory Member",
            self.agent.handle_query("who is a software engineer in GMG"),
        )
        self.assertIn(
            "Test Directory Member",
            self.agent.handle_query("Find members Test Directory Member"),
        )

    def test_employer_questions_search_both_sources_without_inference(self):
        self.agent.data_store = DataStore(snapshot={"users": [
            {"name": "Pilot Member", "work_experiences": [{"company": "Amazon Web Services, Inc.", "designation": "Engineer"}]},
            {"name": "Pilot Contact", "_gmg_linkedin_work": {"company": "AWS", "designation": "Architect"},
             "_gmg_connection_source": "Connections export", "profile_url_linkedin": "https://www.linkedin.com/in/pilot-contact/"},
            {"name": "Amazon Employee", "work_experiences": [{"company": "Amazon"}]},
            {"name": "Former Employee", "work_experiences": [{"company": "Example Studio"}, {"company": "AWS"}]},
            {"name": "Partner Employee", "work_experiences": [{"company": "AWS Partner"}]},
        ]})
        with patch.object(self.agent, "_answer_with_context") as inference:
            for query in ("Who works at AWS?", "Who works ate AWS?", "Which members work for Amazon Web Services?"):
                with self.subTest(query=query):
                    answer = self.agent.handle_query(query)
                    self.assertIn("**2** people", answer)
                    self.assertIn("Pilot Member", answer)
                    self.assertIn("[Pilot Contact](https://www.linkedin.com/in/pilot-contact/)", answer)
                    self.assertNotIn("Former Employee", answer)
                    self.assertNotIn("Amazon Employee", answer)
                    self.assertNotIn("Partner Employee", answer)
            self.assertIn("No people", self.agent.handle_query("Who works at Unknown Company?"))
            inference.assert_not_called()

    def test_employer_results_use_one_recorded_company_independent_of_role(self):
        export = {"company": "AWS", "designation": "Consultant"}
        store = DataStore(snapshot={"users": [
            {"name": "Other Employer", "work_experiences": [
                {"company": "Example Labs", "designation": "AWS Architect"}, {"company": "AWS"},
            ], "_gmg_linkedin_work": export},
            {"name": "Uncertain Employer", "work_experiences": [{"designation": "Director at Example Labs"}],
             "_gmg_linkedin_work": export},
            {"name": "Skill Only", "Specialization": "AWS", "work_experiences": [{"designation": "AWS Engineer"}]},
            {"name": "Substring Only", "work_experiences": [{"company": "PAWS"}]},
            {"name": "Known Employer", "work_experiences": [
                {"company": "Amazon Web Services (AWS)", "designation": "Piping Engineer"},
            ], "_gmg_linkedin_work": {"company": "Example Labs", "designation": "Developer"}},
        ]})
        self.assertEqual([(user["name"], work["designation"]) for user, work in store.search_employer("AWS")],
                         [("Known Employer", "Piping Engineer")])
        self.assertEqual([user["name"] for user, _ in store.search_employer("Example Labs")], ["Other Employer"])

    def test_exported_title_and_employer_are_labeled_separately(self):
        self.agent.data_store = DataStore(snapshot={"users": [
            {"name": "Test Contact", "_gmg_connection_source": "Connections export",
             "_gmg_linkedin_work": {"company": "Amazon Web Services (AWS)", "designation": "Example Labs Director"}},
        ]})
        answer = self.agent.handle_query("Who works at AWS?")
        self.assertIn("recorded employer", answer)
        self.assertIn("Employer: Amazon Web Services (AWS) · Title: Example Labs Director · LinkedIn export", answer)
        self.assertNotIn("Example Labs Director at Amazon", answer)
        self.assertIn("No people", self.agent.handle_query("Who works at Example Labs?"))

    def test_desk_employer_results_are_complete_and_stable_while_chat_stays_capped(self):
        users = [{"name": "Same Name", "unique_profile_id": f"test-{i:02}",
                  "work_experiences": [{"company": "AWS", "designation": "Developer"}]} for i in range(99)]
        query = 'Who  currently works at “AWS”?'
        self.assertIsNone(employer_query("Who is a cloud architect?"))
        self.assertEqual(employer_query(query), "AWS")
        for order in (users, users[::-1]):
            self.agent.data_store = DataStore(snapshot={"users": order})
            matches = self.agent.data_store.search_employer(employer_query(query))
            self.assertEqual([user["unique_profile_id"] for user, _ in matches],
                             [user["unique_profile_id"] for user in users])
            answer = self.agent.handle_query(query)
            self.assertIn("**99** people", answer)
            self.assertEqual(answer.count("Same Name"), 10)

    def test_chat_never_repeats_private_connection_source_from_existing_snapshots(self):
        source = "Private Donor’s LinkedIn connections export"
        self.agent.data_store = DataStore(snapshot={"users": [
            {"name": "Example Contact", "_gmg_connection_source": source,
             "_gmg_enrichment_sources": {"work": source},
             "_gmg_linkedin_work": {"company": "AWS", "designation": "Developer"}},
        ]})
        for question in ("Who works at AWS?", "Who is Example Contact?"):
            with self.subTest(question=question):
                answer = self.agent.handle_query(question)
                self.assertIn("Example Contact", answer)
                self.assertNotIn("Private Donor", answer)

    def test_opportunity_description_has_clean_markdown_and_the_stored_location(self):
        answer = self.agent.handle_query("Show jobs in Pune")
        self.assertIn("### Robotics Instructor at Example Studio", answer)
        self.assertIn("- **Location** Pune", answer)
        self.assertIn("Teach robotics Apply today", answer)
        for unwanted in ("None", "<br>", "<strong>", "ignore this"):
            self.assertNotIn(unwanted, answer)

    def test_hosted_chat_keeps_directory_records_in_the_app(self):
        self.agent.hosted = True
        context = self.agent._format_users(self.agent.data_store.search_users("Test Directory Member"))
        with patch.object(self.agent, "_call_llm") as inference:
            self.assertEqual(self.agent._answer_with_context("Find a member", context), context)
        inference.assert_not_called()

    def test_gmg_question_still_offers_official_sources_when_model_fails(self):
        with patch.object(AIAgent, "_answer_with_context", side_effect=ModelUnavailable), \
             patch.object(AIAgent, "community_info", new_callable=PropertyMock,
                          return_value=CommunityInfo("Garje Marathi Global", "GMG")):
            answer = self.agent.handle_query("Where can I volunteer to help GMG?")
        self.assertIn("couldn’t generate a tailored answer", answer)
        self.assertIn("https://www.garjemarathi.com/about", answer)

    def test_hosted_website_context_fits_the_provider_payload_limit(self):
        self.agent.hosted = True
        info = CommunityInfo("Garje Marathi Global", "GMG", website_context="मराठी समुदाय " * 1000)
        with patch.object(AIAgent, "community_info", new_callable=PropertyMock, return_value=info), \
                patch.object(self.agent, "_call_llm", return_value="Volunteer at a mentoring event.") as call:
            answer = self.agent.handle_query("Suggest one way a new volunteer can contribute to GMG.")
        self.assertEqual(answer, "Volunteer at a mentoring event.")
        prompt = call.call_args.args[0]
        self.assertIn("मराठी समुदाय", prompt)
        wire = json.dumps([self.agent._get_system_prompt(), prompt], ensure_ascii=False).encode()
        self.assertLess(len(wire), 3700)
