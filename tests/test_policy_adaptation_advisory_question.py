import asyncio
import unittest

from app.services.chat_mitigation_steps import ChatMitigationStepsMixin
from app.services.chat_session import ChatSession


class PolicyAdaptationAdvisoryQuestionTests(unittest.TestCase):
    def setUp(self):
        self.service = ChatMitigationStepsMixin()
        self.session = ChatSession(
            phase="policy_adaptation_question",
            policy_adaptation_index=0,
            selected_context_policy="Digital survey policy",
            selected_hazard="Digital exclusion",
        )

    def test_unavailable_check_shows_specific_question_at_both_stages(self):
        self.session.policy_adaptation_pending_review = {
            "advisory_reason": "The AI check could not be completed confidently."
        }
        self.session.policy_adaptation_question_stage = "question1_advisory_decision"
        decision = self.service._policy_adaptation_question_response("test", self.session)
        self.assertIn("Which current requirement or gap in Digital survey policy", decision.bot_message)
        self.assertIn("Digital exclusion", decision.bot_message)

        self.session.policy_adaptation_question_stage = "question1_advisory_clarification"
        clarification = self.service._policy_adaptation_question_response("test", self.session)
        self.assertIn("Which current requirement or gap in Digital survey policy", clarification.bot_message)

    def test_unverified_claims_ask_for_supporting_evidence(self):
        self.session.policy_adaptation_pending_review = {
            "status": "clear", "policy_relevance": "aligned", "support_source_ids": []
        }
        self.session.policy_adaptation_question_stage = "question1_advisory_decision"
        response = self.service._policy_adaptation_question_response("test", self.session)
        self.assertIn("What source or concrete example supports", response.bot_message)

    def test_submitted_clarification_advances_without_repeating_advisory(self):
        class RecordingService(ChatMitigationStepsMixin):
            async def _store_policy_adaptation_answer(
                self, session_id, session, index, answer, evidence, review,
            ):
                return (index, answer, evidence, review)

        self.session.policy_adaptation_pending_answer = "Initial answer"
        self.session.policy_adaptation_pending_review = {
            "advisory_reason": "The AI check could not be completed confidently."
        }
        for stage in ("question1_advisory_decision", "question1_advisory_clarification"):
            with self.subTest(stage=stage):
                self.session.policy_adaptation_question_stage = stage
                result = asyncio.run(RecordingService()._handle_policy_adaptation_answer(
                    "test", self.session, "The scheme does not cover in-person survey costs."
                ))
                self.assertEqual(result[0], 0)
                self.assertIn("Initial answer", result[1])
                self.assertIn("Clarification: The scheme does not cover", result[1])
                self.assertIsNone(self.session.policy_adaptation_question_stage)

    def test_question_two_extracts_and_confirms_all_named_types(self):
        self.session.policy_adaptation_index = 1
        self.session.policy_adaptation_answers = ["A policy gap"]
        answer = "Economic incentives, public services and information/education. All 3"
        response = asyncio.run(self.service._handle_policy_adaptation_answer(
            "test", self.session, answer,
        ))

        self.assertEqual(self.session.policy_adaptation_question_stage, "question2_type_confirmation")
        self.assertEqual(self.session.policy_adaptation_types, [
            "Economic incentives", "Public services", "Information/education",
        ])
        self.assertEqual(self.session.policy_adaptation_pending_answer, answer)
        self.assertIn("Are these the types you intended?", response.bot_message)
        self.assertNotIn("Regulation", response.bot_message)

        self.service._target_population_questions = lambda: []
        next_question = asyncio.run(self.service._handle_policy_adaptation_answer(
            "test", self.session, "Yes, confirm types",
        ))
        self.assertEqual(self.session.policy_adaptation_index, 2)
        self.assertEqual(self.session.policy_adaptation_answers[1], answer)
        self.assertIn("Question 3 of 3: Target population", next_question.bot_message)

        self.session.policy_adaptation_index = 1
        self.session.policy_adaptation_question_stage = "question2_type_confirmation"
        self.session.policy_adaptation_pending_answer = answer

        revised = asyncio.run(self.service._handle_policy_adaptation_answer(
            "test", self.session, "No, revise my answer",
        ))
        self.assertIsNone(self.session.policy_adaptation_types)
        self.assertIsNone(self.session.policy_adaptation_pending_answer)
        self.assertIn("Question 2 of 3", revised.bot_message)


if __name__ == "__main__":
    unittest.main()
