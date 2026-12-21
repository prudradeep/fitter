import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from app.services.chat_mitigation_steps import ChatMitigationStepsMixin
from app.services.chat_session import ChatSession


class CommonPathwayTests(unittest.TestCase):
    def test_one_prompt_lists_all_selected_groups(self):
        class Service(ChatMitigationStepsMixin):
            async def _find_prior_user_pathway(self, session, groups):
                return ""

        service = Service()
        session = ChatSession(
            policy_adaptation_target_groups=["Age: 18-25", "Age: 25-35", "Homeowner"],
        )

        response = asyncio.run(service._start_policy_adaptation_group_pathways("test", session))

        self.assertIn("Describe Benefit Pathway", response.bot_message)
        self.assertIn("Age: 18-25", response.bot_message)
        self.assertIn("Age: 25-35", response.bot_message)
        self.assertNotIn("Homeowner", response.bot_message)
        self.assertNotIn("1 of 3", response.bot_message)
        self.assertIn("Skip all groups", [option.label for option in response.options])

    def test_skip_all_groups_skips_every_remaining_question(self):
        class Service(ChatMitigationStepsMixin):
            async def _find_prior_user_pathway(self, session, groups):
                return ""

            async def _finish_policy_adaptation_group_pathways(self, session_id, session):
                return "finished"

        service = Service()
        session = ChatSession(policy_adaptation_target_groups=[
            "Age: 18-25", "Age: 25-35", "Housing: Homeowner",
        ])
        asyncio.run(service._start_policy_adaptation_group_pathways("test", session))

        result = asyncio.run(service._handle_policy_adaptation_group_pathway_input(
            "test", session, "Skip all groups",
        ))

        self.assertEqual(result, "finished")
        self.assertEqual(session.policy_adaptation_group_pathway_index, 2)
        self.assertEqual(session.policy_adaptation_group_pathway_skipped, [
            "Age: 18-25", "Age: 25-35", "Housing: Homeowner",
        ])

    def test_one_answer_is_saved_for_every_selected_group_and_finishes(self):
        class RecordingService(ChatMitigationStepsMixin):
            async def _finish_policy_adaptation_group_pathways(self, session_id, session):
                return "finished"

            async def _find_prior_user_pathway(self, session, groups):
                return ""

        service = RecordingService()
        session = ChatSession(
            policy_adaptation_target_groups=["Age: 18-25", "Age: 25-35", "Homeowner"],
            policy_adaptation_group_pathway_inputs={},
        )

        result = asyncio.run(service._store_policy_adaptation_group_pathway(
            "test", session, ", ".join(session.policy_adaptation_target_groups),
            "One common benefit", evidence="", verified=True,
        ))

        self.assertIn("Homeowner", result.bot_message)
        self.assertEqual(session.policy_adaptation_group_pathway_inputs, {
            group: "One common benefit" for group in session.policy_adaptation_target_groups[:2]
        })
        self.assertEqual(session.policy_adaptation_group_pathway_index, 1)

    def test_reuses_prior_answer_then_checks_next_question(self):
        class Service(ChatMitigationStepsMixin):
            async def _find_prior_user_pathway(self, session, groups):
                return "A shared age pathway" if groups[0].startswith("Age:") else ""

        service = Service()
        session = ChatSession(
            policy_adaptation_target_groups=["Age: 18-25", "Age: 25-35", "Housing: Homeowner"],
            policy_adaptation_answers=["Gap", "A policy adjustment"],
        )

        response = asyncio.run(service._start_policy_adaptation_group_pathways("test", session))

        self.assertEqual(session.policy_adaptation_group_pathway_index, 1)
        self.assertEqual(len(session.policy_adaptation_group_pathway_inputs), 2)
        self.assertIn("Housing: Homeowner", response.bot_message)
        self.assertNotIn("Age: 18-25", response.bot_message)
        self.assertIn("including the pathway you just submitted", response.bot_message)

    def test_prior_answer_lookup_uses_user_answers_and_can_find_no_pathway(self):
        service = ChatMitigationStepsMixin()
        session = ChatSession(policy_adaptation_answers=[
            "Survey access gap", "Fund in-person surveys for rural households",
        ])
        with patch("app.services.chat_mitigation_steps.ask_llm_chat", new_callable=AsyncMock) as ask:
            ask.return_value = '{"found":true,"pathway":"Fund in-person surveys to improve access."}'
            found = asyncio.run(service._find_prior_user_pathway(session, ["Housing: Homeowner"]))
            self.assertEqual(found, "Fund in-person surveys to improve access.")
            self.assertIn("Fund in-person surveys", ask.call_args.kwargs["messages"][0]["content"])

            ask.return_value = '{"found":false,"pathway":""}'
            missing = asyncio.run(service._find_prior_user_pathway(session, ["Age: 18-25"]))
            self.assertEqual(missing, "")

    def test_next_lookup_receives_previous_submitted_pathway(self):
        service = ChatMitigationStepsMixin()
        session = ChatSession(
            policy_adaptation_answers=["Gap", "Proposed adjustment"],
            policy_adaptation_group_pathway_inputs={
                "Age: 18-25": "User-provided, not independently verified: Young families living in remote areas"
            },
        )
        with patch("app.services.chat_mitigation_steps.ask_llm_chat", new_callable=AsyncMock) as ask:
            ask.return_value = '{"found":false,"pathway":""}'
            asyncio.run(service._find_prior_user_pathway(session, ["Housing: Homeowner"]))
            content = ask.call_args.kwargs["messages"][0]["content"]
            self.assertIn("Young families living in remote areas", content)
            self.assertIn("Housing: Homeowner", content)


if __name__ == "__main__":
    unittest.main()
