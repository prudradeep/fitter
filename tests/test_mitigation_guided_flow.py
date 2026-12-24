import asyncio
import json
import unittest
from dataclasses import asdict
from unittest.mock import AsyncMock, MagicMock, patch

from app.schemas import ChatResponse
from app.services.chat_service import ChatService
from app.services.chat_session import ChatSession, ChatSessionStore


def run(coro):
    return asyncio.run(coro)


class MitigationGuidedFlowTests(unittest.TestCase):
    def test_adaptation_preview_uses_reviewed_hazard_groups(self):
        self.session.selected_hazard = "Higher electricity bills"
        self.session.socio_demographic_profiles = ["Removed group", "Original group"]
        self.session.additional_dgs = ["Added group"]
        self.session.hazard_profiles = {
            "HIGHER ELECTRICITY BILLS": [
                {"name": "Original group"},
                {"name": "Added group", "source": "user_review"},
            ]
        }

        section = self.service._adaptation_profiles_section(self.session)

        self.assertIn("Original group", section)
        self.assertIn("Added group", section)
        self.assertNotIn("Removed group", section)

    def test_adopted_group_extractor_ignores_invented_group(self):
        message = "Low-income renters benefit from reduced heating costs."
        extraction = {"add": [
            {"group": "Low-income renters", "benefit": "reduced heating costs"},
            {"group": "socially vulnerable populations", "benefit": "reduced heating costs"},
        ]}
        with patch(
            "app.services.chat_mitigation_creation_guided.ask_llm_chat",
            AsyncMock(return_value=json.dumps(extraction)),
        ):
            groups = run(self.service._extract_mitigation_beneficiary_groups(message))
        self.assertEqual([item["group"] for item in groups], ["Low-income renters"])

    def test_adopted_group_review_accepts_natural_group_and_benefit(self):
        self.session.mitigation_target_population = ["tenants"]
        self.service._extract_affected_population_edits = AsyncMock(return_value={"add": [], "remove": []})
        self.service._extract_mitigation_beneficiary_groups = AsyncMock(return_value=[{
            "group": "low-income renters",
            "benefit": "the measure reduces their heating costs",
        }])
        self.service._validate_added_mitigation_dg = AsyncMock(return_value={
            "clear": True, "relevant": True, "normalized_group": "low-income renters",
        })
        self.service._guided_text_review = AsyncMock(return_value={"clear": True})

        error = run(self.service._apply_mitigation_beneficiary_edits(
            self.session, "Low-income renters benefit because the measure reduces their heating costs."
        ))

        self.assertEqual(error, "")
        self.assertEqual(self.session.mitigation_target_population, ["tenants", "low-income renters"])
        self.assertEqual(
            self.session.mitigation_dg_benefit_explanations["low-income renters"],
            "the measure reduces their heating costs",
        )

    def setUp(self):
        self.service = object.__new__(ChatService)
        self.service.invalid_message = "Invalid selection"
        self.session = ChatSession(
            country="Germany",
            region="Bavaria",
            sector="Energy",
            selected_hazard="Low-income households lose access to affordable heat",
        )

    def test_summary_omits_group_evidence_when_no_group_evidence_was_requested(self):
        self.session.mitigation_target_population = ["Low-income households"]

        summary = run(self.service._generate_guided_summary(self.session))
        self.assertNotIn("Disadvantaged group evidence", summary)

        self.session.mitigation_dg_evidence = {"Older adults": ""}
        summary = run(self.service._generate_guided_summary(self.session))
        self.assertIn("Disadvantaged group evidence:** 0 of 1", summary)

    def test_summary_uses_confirmed_policy_types_instead_of_raw_answer(self):
        self.session.policy_adaptation_types = [
            "Economic incentives", "Public services", "Information/education",
        ]
        self.session.pending_mitigation_measure = (
            "Economic incentives, public services and information/education. All 3 "
            "Proposed changes: Economic incentives, public services and information/education. All 3"
        )

        summary = run(self.service._generate_guided_summary(self.session))

        self.assertIn(
            "**Measure:** Economic incentives, Public services, Information/education",
            summary,
        )
        self.assertNotIn("All 3", summary)
        self.assertNotIn("Proposed changes:", summary)

    def test_population_review_commands_bypass_general_input_quality(self):
        self.service._handle_other_nav_action = AsyncMock(return_value=None)
        self.service._common_user_input_quality_response = AsyncMock(
            side_effect=AssertionError("General input quality must not handle group review commands")
        )
        for phase, message, handler_name in (
            ("new_policy_target_population_add", "Skip adding groups",
             "_handle_new_policy_target_population_add"),
            ("new_policy_target_population_add", "Older adults",
             "_handle_new_policy_target_population_add"),
            ("new_policy_target_population_review", "Confirm target populations",
             "_handle_new_policy_target_population_review"),
            ("new_policy_target_population_review", "Add low-income renters, elderly adults",
             "_handle_new_policy_target_population_review"),
            ("mitigation_dg_review", "Remove General Population",
             "_handle_mitigation_dg_review"),
        ):
            with self.subTest(phase=phase, message=message):
                self.session.phase = phase
                expected = ChatResponse(
                    session_id="session-1", step=phase,
                    bot_message="Review handled", session=self.session.summary(),
                )
                handler = AsyncMock(return_value=expected)
                setattr(self.service, handler_name, handler)

                response = run(self.service._chat_response(
                    "session-1", self.session, message
                ))

                self.assertIs(response, expected)
                handler.assert_awaited_once_with("session-1", self.session, message)
        self.service._common_user_input_quality_response.assert_not_awaited()

    def test_target_population_review_phase_survives_session_reload(self):
        self.session.phase = "new_policy_target_population_review"
        self.session.mitigation_proposal_type = "new_policy"
        self.session.new_policy_title = "Inclusive energy access"
        self.session.new_policy_description = "Provide grants for low-income renters"
        self.session.pending_mitigation_measure = self.session.new_policy_description
        self.session.new_policy_target_population = ["Low-income renters"]
        snapshot = asdict(self.session)

        restored = ChatSessionStore().put("session-1", snapshot)
        self.assertEqual(restored.phase, "new_policy_target_population_review")

        snapshot["phase"] = "wizard"
        snapshot["current_step"] = "complete"
        recovered = ChatSessionStore().put("session-2", snapshot)
        self.assertEqual(recovered.phase, "new_policy_target_population_review")

        snapshot["phase"] = "new_policy_target_population_add"
        snapshot["current_step"] = "new_policy_target_population_add"
        optional_add = ChatSessionStore().put("session-3", snapshot)
        self.assertEqual(optional_add.phase, "new_policy_target_population_add")

    def test_confirmed_proposal_reviews_suggested_groups_directly(self):
        self.session.new_policy_title = "Inclusive energy access"
        self.session.new_policy_description = "Provide grants for low-income renters"
        self.service._match_mitigation_target_population_answer = AsyncMock(
            return_value=["Level of income: Low income"]
        )
        self.service._mitigation_target_population_labels = MagicMock(return_value=[
            "Old Dwellings", "Solar install likelihood", "Home type: Semi-detached house"
        ])

        response = run(self.service._handle_new_policy_confirmation(
            "session-1", self.session, "Yes, confirm proposal"
        ))

        self.assertEqual(response.step, "new_policy_target_population_review")
        self.assertEqual(response.input_mode, "textarea")
        self.assertIn("Review target population groups", response.bot_message)
        self.assertEqual([option.label for option in response.options], ["Confirm target populations"])
        self.assertEqual(self.session.mitigation_target_population, [
            "Level of income: Low income", "Old Dwellings",
            "Solar install likelihood", "Home type: Semi-detached house",
        ])

        self.assertIn("Old Dwellings", response.bot_message)
        self.assertIn("Solar install likelihood", response.bot_message)
        self.assertIn("Home type: Semi-detached house", response.bot_message)

    def test_optional_group_entry_adds_validated_groups_before_review(self):
        self.session.new_policy_target_population = ["Low-income households"]
        self.session.mitigation_target_population = ["Low-income households"]
        self.service._validate_added_mitigation_dg = AsyncMock(return_value={
            "clear": True, "relevant": True, "normalized_group": "Older adults",
        })

        response = run(self.service._handle_new_policy_target_population_add(
            "session-1", self.session, "Older adults"
        ))

        self.assertEqual(response.step, "new_policy_target_population_review")
        self.assertEqual(self.session.new_policy_target_population,
                         ["Low-income households", "Older adults"])
        self.service._validate_added_mitigation_dg.assert_awaited_once()

    def test_optional_group_entry_accepts_add_command(self):
        self.session.new_policy_target_population = []
        self.session.mitigation_target_population = []
        self.service._validate_added_mitigation_dg = AsyncMock(return_value={
            "clear": True, "relevant": True, "normalized_group": "Older adults",
        })

        response = run(self.service._handle_new_policy_target_population_add(
            "session-1", self.session, "Add older adults"
        ))

        self.assertEqual(response.step, "new_policy_target_population_review")
        self.assertEqual(self.session.new_policy_target_population, ["Older adults"])

    def test_optional_group_entry_preserves_natural_benefit_sentence(self):
        message = "Low-income renters benefit because the proposal reduces their heating costs."
        self.service._apply_mitigation_beneficiary_edits = AsyncMock(return_value="")

        response = run(self.service._handle_new_policy_target_population_add(
            "session-1", self.session, message
        ))

        self.assertEqual(response.step, "new_policy_target_population_review")
        self.service._apply_mitigation_beneficiary_edits.assert_awaited_once_with(
            self.session, message
        )

    def test_proposal_group_review_accepts_combined_free_text_edits(self):
        self.session.new_policy_target_population = ["General Population", "Tenants"]
        self.session.mitigation_target_population = list(self.session.new_policy_target_population)
        self.service._validate_added_mitigation_dg = AsyncMock(return_value={
            "clear": True, "relevant": True,
            "normalized_group": "households with utility arrears",
        })

        response = run(self.service._handle_new_policy_target_population_review(
            "session-1", self.session,
            "Remove tenants and add households with utility arrears"
        ))

        self.assertEqual(response.step, "new_policy_target_population_review")
        self.assertEqual(
            self.session.new_policy_target_population,
            ["General Population", "households with utility arrears"],
        )
        self.assertIn("households with utility arrears", response.bot_message)

    def test_proposal_group_review_rejects_invalid_added_group(self):
        self.session.new_policy_target_population = ["Low-income renters"]
        self.session.mitigation_target_population = ["Low-income renters"]
        self.service._validate_added_mitigation_dg = AsyncMock(return_value={
            "clear": False, "relevant": False,
            "clarification_question": "Name a specific group affected by the hazard.",
        })

        response = run(self.service._handle_new_policy_target_population_review(
            "session-1", self.session, "Add everyone"
        ))

        self.assertTrue(response.error)
        self.assertIn("Name a specific group", response.bot_message)
        self.assertEqual(self.session.new_policy_target_population, ["Low-income renters"])

    def test_skipped_optional_entry_can_confirm_empty_review(self):
        self.session.new_policy_target_population = []
        self.session.mitigation_target_population = []
        self.service._mitigation_mechanism_reflection_step = AsyncMock(return_value=ChatResponse(
            session_id="session-1", step="mitigation_mechanism_reflection_review",
            bot_message="Reflection next", session=self.session.summary(),
        ))

        review = run(self.service._handle_new_policy_target_population_add(
            "session-1", self.session, "Skip adding groups"
        ))
        response = run(self.service._handle_new_policy_target_population_review(
            "session-1", self.session, "Confirm target populations"
        ))

        self.assertEqual(review.step, "new_policy_target_population_review")
        self.assertEqual(response.step, "mitigation_mechanism_reflection_review")

    def test_confirmed_proposal_groups_continue_to_reflection_without_pathway_prompt(self):
        self.session.new_policy_description = "Provide grants for low-income renters"
        self.session.new_policy_target_population = ["Low-income renters"]
        self.session.mitigation_target_population = ["Low-income renters"]
        expected = ChatResponse(
            session_id="session-1", step="mitigation_mechanism_reflection_review",
            bot_message="Reflection next", session=self.session.summary(),
        )
        self.service._mitigation_mechanism_reflection_step = AsyncMock(return_value=expected)

        response = run(self.service._handle_new_policy_target_population_review(
            "session-1", self.session, "Confirm target populations"
        ))

        self.assertIs(response, expected)
        self.assertEqual(self.session.mitigation_target_population, ["Low-income renters"])
        self.assertIsNone(self.session.new_policy_target_pathway_groups)

    def test_suggested_disadvantaged_groups_accept_free_text_edits(self):
        self.session.mitigation_target_population = ["General Population", "Low-income renters"]
        self.service._mitigation_dg_benefit_reasons = AsyncMock(return_value={})
        self.service._validate_added_mitigation_dg = AsyncMock(return_value={
            "clear": True, "relevant": True, "normalized_group": "older adults",
        })

        review = run(self.service._guided_dg_suggestion_step("session-1", self.session))
        self.assertEqual(review.input_mode, "textarea")
        self.assertIn("Suggested target groups", review.bot_message)
        self.assertEqual([option.label for option in review.options], ["Confirm target groups"])

        response = run(self.service._handle_mitigation_dg_review(
            "session-1", self.session, "Remove General Population and add older adults"
        ))

        self.assertEqual(response.step, "mitigation_dg_review")
        self.assertEqual(self.session.mitigation_target_population, ["Low-income renters", "older adults"])

    def test_suggested_group_pathway_revision_uses_mitigation_validation(self):
        self.session.mitigation_target_population = ["Low-income renters"]
        self.session.mitigation_dg_benefit_explanations = {
            "Low-income renters": "Generic benefit."
        }
        self.service._guided_text_review = AsyncMock(return_value={
            "clear": True,
            "normalized_text": "Grants remove the up-front installation cost for renters.",
        })
        self.service._mitigation_dg_benefit_reasons = AsyncMock(
            side_effect=lambda session, groups: session.mitigation_dg_benefit_explanations
        )

        response = run(self.service._handle_mitigation_dg_review(
            "session-1", self.session,
            "Revise Low-income renters: Grants remove installation costs"
        ))

        self.assertEqual(response.step, "mitigation_dg_review")
        self.assertIn("up-front installation cost", response.bot_message)
        self.service._guided_text_review.assert_awaited_once()

    def test_clarification_refers_to_the_mitigation_measure_not_policy(self):
        response = self.service._guided_clarification_response(
            "session-1",
            self.session,
            "mitigation_mechanism_input",
            {
                "clarification_question": (
                    "Please clarify what specific economic outcome (e.g., utility bills, "
                    "energy expenses) this policy is intended to reduce."
                )
            },
        )

        self.assertIn("this mitigation measure is intended to reduce", response.bot_message)
        self.assertNotIn("this policy is intended to reduce", response.bot_message)

    def test_mechanism_first_step_shows_general_guidance_and_selectable_mechanisms(self):
        self.service._practical_policy_recommendations = AsyncMock(
            return_value="## General considerations\n\n- Protect affordability."
        )
        self.service._mitigation_mechanism_planning_overview = AsyncMock(
            return_value={
                "general_suggestions": ["Phase support before costs are passed on."],
                "mechanisms": [
                    {
                        "mechanism": "Up-front retrofit costs exclude low-income households",
                        "policy_title": "Minimum energy performance standards",
                        "causal_linkage": "Compliance costs are passed through before support arrives.",
                        "considerations": ["Coordinate grants with compliance dates."],
                        "mitigation_suggestions": ["Provide advance means-tested grants."],
                    }
                ],
            }
        )

        response = run(
            self.service._mitigation_mechanism_selection_step(
                "session-1", self.session
            )
        )

        self.assertEqual(response.step, "mitigation_mechanism_selection")
        self.assertEqual(response.input_mode, "textarea")
        self.assertEqual(
            [option.label for option in response.options],
            ["Up-front retrofit costs exclude low-income households"],
        )
        self.assertIn("General considerations", response.bot_message)
        self.assertIn("Mechanisms leading to the hazard", response.bot_message)
        self.assertIn("General suggestions for mitigation", response.bot_message)
        self.assertIn("Which mechanism", response.bot_message)

    def test_selecting_offered_mechanism_checks_policy_before_guidance(self):
        mechanism = "Up-front retrofit costs exclude low-income households"
        self.session.phase = "mitigation_mechanism_selection"
        self.session.mitigation_mechanism_candidates = [
            {
                "mechanism": mechanism,
                "policy_title": "Minimum energy performance standards",
                "causal_linkage": "Compliance costs reach households before financial support.",
                "considerations": ["Align support and compliance timing."],
                "mitigation_suggestions": ["Offer advance grants."],
            }
        ]
        expected = ChatResponse(
            session_id="session-1",
            step="mitigation_policy_confirmation",
            bot_message="Confirm policy",
            options=[],
            session=self.session.summary(),
        )
        self.service._start_mitigation_policy_gate = AsyncMock(return_value=expected)

        response = run(
            self.service._handle_mitigation_mechanism_selection(
                "session-1", self.session, mechanism
            )
        )

        self.assertEqual(response.step, "mitigation_policy_confirmation")
        self.assertEqual(self.session.selected_mitigation_mechanism, mechanism)
        self.assertIsNone(self.session.selected_mitigation_policy)
        self.service._start_mitigation_policy_gate.assert_awaited_once_with(
            "session-1", self.session
        )

    def test_free_text_mechanism_is_normalized_then_checks_policy(self):
        self.session.phase = "mitigation_mechanism_selection"
        self.session.mitigation_mechanism_candidates = []
        self.service._guided_text_review = AsyncMock(
            return_value={
                "clear": True,
                "normalized_text": "Landlords pass retrofit costs through higher rents",
            }
        )
        self.service._mitigation_specific_mechanism_guidance = AsyncMock(
            return_value={
                "mechanism": "Landlords pass retrofit costs through higher rents",
                "policy_title": "Building renovation requirement",
                "causal_linkage": "Required renovation can create rent pass-through pressure.",
                "considerations": ["Monitor post-renovation rent increases."],
                "mitigation_suggestions": ["Add rent and anti-displacement protections."],
            }
        )
        self.service._start_mitigation_policy_gate = AsyncMock(
            return_value=ChatResponse(
                session_id="session-1",
                step="mitigation_policy_reference",
                bot_message="Provide policy",
                options=[],
                session=self.session.summary(),
            )
        )

        response = run(
            self.service._handle_mitigation_mechanism_selection(
                "session-1", self.session, "owners make tenants pay for renovation"
            )
        )

        self.assertEqual(response.step, "mitigation_policy_reference")
        self.assertEqual(
            self.session.selected_mitigation_mechanism,
            "Landlords pass retrofit costs through higher rents",
        )
        self.service._mitigation_specific_mechanism_guidance.assert_awaited_once()

    def test_kb_policy_is_shown_for_confirmation_before_guidance(self):
        mechanism = "Up-front retrofit costs exclude low-income households"
        self.session.selected_mitigation_mechanism = mechanism
        self.session.mitigation_mechanism_guidance = {
            "policy_title": "Building Renovation Policy",
            "considerations": ["Coordinate support timing."],
            "mitigation_suggestions": ["Provide advance grants."],
        }
        result = {
            "title": "Building Renovation Policy",
            "source_uri": "https://example.test/policy",
            "page_number": 4,
            "content": "The policy requires renovation standards and financial support.",
        }
        self.service._shared_knowledge_results = AsyncMock(return_value=[result])
        self.service._mitigation_policy_reference_results = MagicMock(return_value=[])
        self.service.grounding_models = MagicMock()
        self.service.grounding_models.ground_results = AsyncMock(return_value=[result])

        with (
            patch(
                "app.services.chat_mitigation_creation_guided.validate_policy_reference_twin_transition",
                new=AsyncMock(return_value={"related": True, "reason": "Relevant policy."}),
            ),
            patch(
                "app.services.chat_mitigation_creation_guided.summarize_custom_hazard_supporting_policy",
                new=AsyncMock(
                    return_value={
                        "supported": True,
                        "summary": "The policy establishes renovation requirements.",
                        "policy_details": "Financial support accompanies the requirements.",
                        "causal_linkage": "Renovation duty -> upfront costs -> exclusion risk",
                        "reason": "Supported.",
                    }
                ),
            ),
        ):
            response = run(
                self.service._start_mitigation_policy_gate("session-1", self.session)
            )

        self.assertEqual(response.step, "mitigation_policy_confirmation")
        self.assertIn("Building Renovation Policy", response.bot_message)
        self.assertIn("Policy-to-mechanism-to-hazard linkage", response.bot_message)
        self.assertIsNone(self.session.selected_mitigation_policy)

    def test_missing_kb_policy_requests_policy_document(self):
        self.session.selected_mitigation_mechanism = "Retrofit costs increase arrears"
        self.service._shared_knowledge_results = AsyncMock(return_value=[])
        self.service._mitigation_policy_reference_results = MagicMock(return_value=[])
        self.service.grounding_models = MagicMock()
        self.service.grounding_models.ground_results = AsyncMock(return_value=[])

        response = run(
            self.service._start_mitigation_policy_gate("session-1", self.session)
        )

        self.assertEqual(response.step, "mitigation_policy_reference")
        self.assertEqual(response.input_mode, "policy_reference")
        self.assertIn("could not find", response.bot_message)

    def test_kb_result_without_supported_causal_link_is_treated_as_not_found(self):
        self.session.selected_mitigation_mechanism = "Retrofit costs increase arrears"
        result = {
            "title": "General Energy Report",
            "content": "General discussion of energy efficiency.",
        }
        self.service._shared_knowledge_results = AsyncMock(return_value=[result])
        self.service._mitigation_policy_reference_results = MagicMock(return_value=[])
        self.service.grounding_models = MagicMock()
        self.service.grounding_models.ground_results = AsyncMock(return_value=[result])

        with (
            patch(
                "app.services.chat_mitigation_creation_guided.validate_policy_reference_twin_transition",
                new=AsyncMock(return_value={"related": True, "reason": "Broadly relevant."}),
            ),
            patch(
                "app.services.chat_mitigation_creation_guided.summarize_custom_hazard_supporting_policy",
                new=AsyncMock(
                    return_value={
                        "supported": False,
                        "causal_linkage": "",
                        "reason": "No supporting policy provision was found.",
                    }
                ),
            ),
        ):
            response = run(
                self.service._start_mitigation_policy_gate("session-1", self.session)
            )

        self.assertEqual(response.step, "mitigation_policy_reference")
        self.assertNotEqual(response.step, "mitigation_policy_retry")

    def test_confirmed_policy_then_shows_mechanism_guidance(self):
        self.session.selected_mitigation_mechanism = "Retrofit costs increase arrears"
        self.session.pending_mitigation_policy = {
            "title": "Building Renovation Policy",
            "causal_linkage": "Renovation duty -> higher costs -> arrears",
        }
        self.session.mitigation_mechanism_guidance = {
            "considerations": ["Coordinate support timing."],
            "mitigation_suggestions": ["Provide advance grants."],
        }

        response = run(
            self.service._handle_mitigation_policy_confirmation(
                "session-1", self.session, "Yes, use this policy"
            )
        )

        self.assertEqual(response.step, "mitigation_measure")
        self.assertEqual(response.input_mode, "mitigation_measure")
        self.assertEqual(
            self.session.selected_mitigation_policy, "Building Renovation Policy"
        )
        self.assertIn("Guidance for the selected mechanism", response.bot_message)

    def test_rejected_kb_policy_requests_another_policy(self):
        self.session.selected_mitigation_mechanism = "Retrofit costs increase arrears"
        self.session.pending_mitigation_policy = {
            "title": "Building Renovation Policy",
            "causal_linkage": "Renovation duty -> higher costs -> arrears",
        }

        response = run(
            self.service._handle_mitigation_policy_confirmation(
                "session-1", self.session, "No, provide another policy"
            )
        )

        self.assertEqual(response.step, "mitigation_policy_reference")
        self.assertEqual(response.input_mode, "policy_reference")
        self.assertIsNone(self.session.selected_mitigation_policy)

    def test_uploaded_policy_without_linkage_offers_clarify_or_upload_again(self):
        self.session.selected_mitigation_mechanism = "Retrofit costs increase arrears"
        self.service._policy_reference_context = AsyncMock(return_value="Readable policy text")

        with (
            patch(
                "app.services.chat_mitigation_creation_guided.validate_policy_reference_twin_transition",
                new=AsyncMock(return_value={"related": True, "reason": "Relevant."}),
            ),
            patch(
                "app.services.chat_mitigation_creation_guided.summarize_custom_hazard_supporting_policy",
                new=AsyncMock(
                    return_value={
                        "supported": False,
                        "causal_linkage": "",
                        "reason": "No provision connects the policy to this mechanism.",
                    }
                ),
            ),
        ):
            response = run(
                self.service._handle_mitigation_policy_reference(
                    "session-1",
                    self.session,
                    "Policy reference file: policy.pdf\nPolicy reference document ID: doc-1",
                )
            )

        self.assertEqual(response.step, "mitigation_policy_retry")
        self.assertTrue(response.error)
        self.assertEqual(
            [option.label for option in response.options],
            ["Clarify the relevance", "Provide policy again"],
        )

    def test_uploaded_supported_policy_is_shown_for_confirmation(self):
        self.session.selected_mitigation_mechanism = "Retrofit costs increase arrears"
        self.service._policy_reference_context = AsyncMock(return_value="Readable policy text")

        with (
            patch(
                "app.services.chat_mitigation_creation_guided.validate_policy_reference_twin_transition",
                new=AsyncMock(return_value={"related": True, "reason": "Relevant."}),
            ),
            patch(
                "app.services.chat_mitigation_creation_guided.summarize_custom_hazard_supporting_policy",
                new=AsyncMock(
                    return_value={
                        "supported": True,
                        "summary": "The policy requires home renovation.",
                        "policy_details": "Article 4 establishes minimum standards.",
                        "causal_linkage": "Article 4 -> retrofit costs -> arrears risk",
                        "reason": "Supported.",
                    }
                ),
            ),
        ):
            response = run(
                self.service._handle_mitigation_policy_reference(
                    "session-1",
                    self.session,
                    "Policy reference URL: https://example.test/policy\n"
                    "Policy reference document ID: doc-1",
                )
            )

        self.assertEqual(response.step, "mitigation_policy_confirmation")
        self.assertIn("Article 4", response.bot_message)

    def test_policy_text_clarification_is_revalidated_before_confirmation(self):
        self.session.selected_mitigation_mechanism = "Retrofit costs increase arrears"
        self.session.pending_mitigation_policy_context = "Readable policy text"
        self.session.pending_mitigation_policy = {
            "title": "Building Renovation Policy",
            "sources": [],
            "origin": "user-provided policy",
        }
        policy_validator = AsyncMock(
            return_value={
                "supported": True,
                "summary": "The policy requires home renovation.",
                "policy_details": "Article 4 establishes minimum standards.",
                "causal_linkage": "Article 4 -> retrofit costs -> arrears risk",
                "reason": "Supported after clarification.",
            }
        )

        with (
            patch(
                "app.services.chat_mitigation_creation_guided.validate_policy_reference_twin_transition",
                new=AsyncMock(return_value={"related": True, "reason": "Relevant."}),
            ),
            patch(
                "app.services.chat_mitigation_creation_guided.summarize_custom_hazard_supporting_policy",
                new=policy_validator,
            ),
        ):
            response = run(
                self.service._handle_mitigation_policy_clarification(
                    "session-1",
                    self.session,
                    "Article 4 makes landlords pay upfront before grants arrive.",
                )
            )

        self.assertEqual(response.step, "mitigation_policy_confirmation")
        self.assertEqual(
            policy_validator.await_args.kwargs["relevance_clarification"],
            "Article 4 makes landlords pay upfront before grants arrive.",
        )

    def test_selected_mechanism_is_preserved_when_measure_is_validated(self):
        self.session.selected_mitigation_mechanism = (
            "Up-front retrofit costs exclude low-income households"
        )
        self.session.mitigation_mechanisms = [self.session.selected_mitigation_mechanism]
        self.session.mitigation_mechanism_guidance = {
            "causal_linkage": "Compliance costs arrive before household support."
        }
        self.service._assess_measure_policy_and_mechanisms = AsyncMock(
            return_value=({"relevant": True, "reason": "Relevant"}, [])
        )
        self.service._mitigation_target_population_labels = MagicMock(
            return_value=["Low-income households"]
        )
        self.service._mitigation_dg_benefit_reasons = AsyncMock(
            return_value={"Low-income households": "Advance grants cover up-front costs."}
        )

        response = run(
            self.service._start_guided_mitigation_flow(
                "session-1",
                self.session,
                "Provide advance means-tested retrofit grants",
            )
        )

        self.assertEqual(response.step, "mitigation_evidence_decision")
        self.assertEqual(
            self.session.mitigation_mechanisms,
            ["Up-front retrofit costs exclude low-income households"],
        )
        self.assertEqual(
            self.session.pending_mitigation_reason,
            "Compliance costs arrive before household support.",
        )
        with patch(
            "app.services.chat_mitigation_creation_guided.ask_llm_chat",
            new=AsyncMock(
                return_value=(
                    '{"reflection":"Advance grants remove the up-front cost barrier."}'
                )
            ),
        ):
            response = run(
                self.service._handle_mitigation_evidence_decision("session-1", self.session, "No")
            )
        self.assertEqual(response.step, "mitigation_mechanism_reflection_review")

    def test_missing_benefit_pathway_is_deferred_until_group_confirmation(self):
        self.service._assess_measure_policy_and_mechanisms = AsyncMock(
            return_value=({"relevant": True}, ["Up-front energy costs create arrears"])
        )
        self.service._mitigation_target_population_labels = MagicMock(
            return_value=["Low-income households"]
        )
        self.service._mitigation_dg_benefit_reasons = AsyncMock(
            side_effect=lambda session, groups: session.mitigation_dg_benefit_explanations or {}
        )
        expected = ChatResponse(
            session_id="session-1", step="mitigation_evidence_decision",
            bot_message="Evidence next", session=self.session.summary(),
        )
        self.service._continue_with_knowledge_base_evidence_or_request_user_evidence = AsyncMock(
            return_value=expected
        )

        response = run(
            self.service._start_guided_mitigation_flow(
                "session-1", self.session, "Provide local energy advice"
            )
        )

        self.assertIs(response, expected)
        self.assertIsNone(self.session.mitigation_revision_stage)
        self.assertIsNone(self.session.mitigation_dg_benefit_explanations)

    def test_missing_target_group_is_requested_before_reflection(self):
        self.service._assess_measure_policy_and_mechanisms = AsyncMock(
            return_value=({"relevant": True}, [])
        )
        self.service._mitigation_target_population_labels = MagicMock(return_value=[])
        self.service._continue_with_knowledge_base_evidence_or_request_user_evidence = AsyncMock()

        response = run(
            self.service._start_guided_mitigation_flow(
                "session-1", self.session, "Provide targeted energy advice"
            )
        )

        self.assertEqual(response.step, "mitigation_dg_input")
        self.assertEqual(self.session.mitigation_revision_stage, "initial_target_population")
        self.service._continue_with_knowledge_base_evidence_or_request_user_evidence.assert_not_awaited()

        self.service._guided_text_review = AsyncMock(
            return_value={"clear": True, "normalized_text": "Low-income tenants"}
        )
        self.service._match_mitigation_target_population_answer = AsyncMock(
            return_value=["Low-income tenants"]
        )
        self.service._mitigation_dg_benefit_reasons = AsyncMock(
            return_value={"Low-income tenants": "Advice helps tenants compare energy tariffs."}
        )
        expected = ChatResponse(
            session_id="session-1",
            step="mitigation_evidence_decision",
            bot_message="Evidence next",
            session=self.session.summary(),
        )
        self.service._continue_with_knowledge_base_evidence_or_request_user_evidence.return_value = expected

        resumed = run(
            self.service._handle_mitigation_dg_input(
                "session-1", self.session, "Low-income tenants"
            )
        )

        self.assertIs(resumed, expected)
        self.assertEqual(self.session.mitigation_target_population, ["Low-income tenants"])
        self.assertIsNone(self.session.mitigation_revision_stage)

    def test_confirmed_flow_reaches_self_evaluation_after_equity(self):
        self.service._mitigation_target_population_labels = MagicMock(
            return_value=["Low-income households"]
        )
        self.service._mitigation_dg_benefit_reasons = AsyncMock(
            return_value={"Low-income households": "Means-tested grants cover up-front costs."}
        )
        mechanism_result = (
            '{"relevant": true, "reason": "Relevant", '
            '"mechanisms": ["Up-front retrofit costs exclude low-income households"]}'
        )
        with patch(
            "app.services.chat_mitigation_creation_guided.ask_llm_chat",
            new=AsyncMock(return_value=mechanism_result),
        ):
            response = run(
                self.service._start_guided_mitigation_flow(
                    "session-1",
                    self.session,
                    "Provide means-tested grants for home insulation",
                )
            )
        self.assertEqual(response.step, "mitigation_evidence_decision")

        with patch(
            "app.services.chat_mitigation_creation_guided.ask_llm_chat",
            new=AsyncMock(
                return_value=(
                    '{"reflection":"Means-tested grants remove the cost barrier."}'
                )
            )
        ):
            response = run(
                self.service._handle_mitigation_evidence_decision("session-1", self.session, "No")
            )
        self.assertEqual(response.step, "mitigation_mechanism_confirmation")

        response = run(
            self.service._handle_mitigation_mechanism_confirmation(
                "session-1", self.session, "Confirm mechanisms"
            )
        )
        self.assertEqual(response.step, "mitigation_mechanism_reflection_review")

        self.service._identify_mitigation_policy_effects = AsyncMock(return_value=[])
        response = run(
            self.service._handle_mitigation_mechanism_reflection_review(
                "session-1", self.session, "Confirm reflection"
            )
        )
        self.assertEqual(response.step, "mitigation_summary_review")
        self.assertIn("Up-front retrofit costs", response.bot_message)

        self.service._mitigation_target_population_labels = MagicMock(
            return_value=["Low-income households"]
        )
        self.session.hazard_profiles = {
            self.session.selected_hazard: [
                {
                    "name": "Households with limited income",
                    "target_population_labels": ["Low-income households"],
                    "explanation": "Low-income households have limited capacity to absorb high energy costs.",
                }
            ]
        }
        with patch(
            "app.services.chat_mitigation_creation_guided.ask_llm_chat",
            new=AsyncMock(
                return_value=(
                    '{"benefits":[{"group":"Low-income households",'
                    '"supported":true,"explanation":"Means-tested grants remove '
                    'up-front retrofit costs for households with limited income."}]}'
                )
            ),
        ):
            response = run(
                self.service._handle_mitigation_summary_review(
                    "session-1", self.session, "Confirm summary"
                )
            )
        self.assertEqual(response.step, "mitigation_dg_review")
        self.assertIn("Low-income households:", response.bot_message)
        self.assertIn("Means-tested grants remove up-front retrofit costs", response.bot_message)
        self.assertNotIn("limited capacity to absorb high energy costs", response.bot_message)

        response = run(
            self.service._handle_mitigation_dg_review(
                "session-1", self.session, "Confirm disadvantaged groups"
            )
        )
        self.assertEqual(response.step, "mitigation_dg_summary_review")

        response = run(
            self.service._handle_mitigation_dg_summary_review(
                "session-1", self.session, "Confirm DG summary"
            )
        )
        self.assertEqual(response.step, "mitigation_final_summary_review")

        expected = ChatResponse(
            session_id="session-1",
            step="mitigation_review",
            bot_message="Final summary with Venn diagram",
            options=[],
            session=self.session.summary(),
            error=False,
        )
        self.service._finalize_validated_mitigation = AsyncMock(return_value=expected)
        response = run(
            self.service._handle_mitigation_final_summary_review(
                "session-1", self.session, "Confirm final summary"
            )
        )
        self.assertEqual(response.step, "mitigation_review")
        self.service._finalize_validated_mitigation.assert_awaited_once()

    def test_disadvantaged_groups_come_from_selected_hazard_profiles(self):
        self.session.pending_mitigation_measure = "Upgrade local grid infrastructure"
        self.session.mitigation_mechanisms = ["Dependence on external providers"]
        self.service._mitigation_target_population_labels = MagicMock(
            return_value=["Low-income households", "Rural residents"]
        )
        self.service._infer_mitigation_target_population_from_inputs = AsyncMock()

        with patch(
            "app.services.chat_mitigation_creation_guided.ask_llm_chat",
            new=AsyncMock(
                return_value=(
                    '{"benefits":['
                    '{"group":"Low-income households","supported":true,'
                    '"explanation":"Grid upgrades improve service reliability for low-income households."},'
                    '{"group":"Rural residents","supported":true,'
                    '"explanation":"Grid upgrades improve service reliability for rural residents."}'
                    ']}'
                )
            ),
        ):
            response = run(
                self.service._guided_dg_suggestion_step("session-1", self.session)
            )

        self.assertEqual(response.step, "mitigation_dg_review")
        self.assertEqual(
            self.session.mitigation_target_population,
            ["Low-income households", "Rural residents"],
        )
        self.assertIn("Low-income households", response.bot_message)
        self.assertIn("Rural residents", response.bot_message)
        self.service._mitigation_target_population_labels.assert_called_once_with(
            self.session
        )
        self.service._infer_mitigation_target_population_from_inputs.assert_not_awaited()

    def test_missing_measure_benefit_pathway_is_requested_after_group_confirmation(self):
        self.session.pending_mitigation_measure = "Upgrade local grid infrastructure"
        self.session.mitigation_target_population = ["Low-income households"]

        with patch(
            "app.services.chat_mitigation_creation_guided.ask_llm_chat",
            new=AsyncMock(
                return_value=(
                    '{"benefits":[{"group":"Low-income households",'
                    '"supported":false,"explanation":""}]}'
                )
            ),
        ):
            response = run(
                self.service._guided_dg_suggestion_step("session-1", self.session)
            )

        self.assertEqual(response.step, "mitigation_dg_review")
        self.assertIn("Low-income households", response.bot_message)
        self.assertIn("Pathway to be described after confirmation", response.bot_message)
        self.assertIsNone(self.session.mitigation_revision_stage)

        response = run(self.service._handle_mitigation_dg_review(
            "session-1", self.session, "Confirm target groups"
        ))

        self.assertEqual(response.step, "mitigation_dg_input")
        self.assertIn("You confirmed the disadvantaged groups benefited", response.bot_message)
        self.assertIn("<strong>Upgrade local grid infrastructure</strong>", response.bot_message)
        self.assertIn("<strong>Low-income households</strong>", response.bot_message)
        self.assertIn("Skip remaining pathways", [option.label for option in response.options])
        self.assertEqual(self.session.mitigation_revision_stage, "benefit_pathway")

    def test_pathway_prompt_uses_confirmed_policy_types_instead_of_raw_answer(self):
        self.session.policy_adaptation_types = [
            "Economic incentives", "Public services", "Information/education",
        ]
        self.session.pending_mitigation_measure = (
            "Economic incentives, public services and information/education. All 3 "
            "Proposed changes: Economic incentives, public services and information/education. All 3"
        )

        response = self.service._request_mitigation_dg_pathway(
            "session-1", self.session, ["Age range: >65"],
        )

        self.assertIn(
            "<strong>Economic incentives, Public services, Information/education</strong>",
            response.bot_message,
        )
        self.assertNotIn("All 3", response.bot_message)
        self.assertNotIn("Proposed changes:", response.bot_message)

    def test_plain_language_skip_bypasses_pathway_clarification(self):
        self.session.mitigation_target_population = ["Age range: >65"]
        self.service._request_mitigation_dg_pathway(
            "session-1", self.session, ["Age range: >65"],
        )
        self.service._guided_text_review = AsyncMock(
            side_effect=AssertionError("A skip request must not be reviewed as pathway text")
        )
        self.service._start_mitigation_policy_effect_review = AsyncMock(
            return_value=ChatResponse(
                session_id="session-1", step="mitigation_policy_effect_review",
                bot_message="Next step", session=self.session.summary(),
            )
        )

        response = run(self.service._handle_mitigation_dg_input(
            "session-1", self.session, "Skip this step please",
        ))

        self.assertEqual(response.step, "mitigation_policy_effect_review")
        self.assertEqual(
            self.session.mitigation_dg_benefit_explanations["Age range: >65"],
            "User skipped providing this pathway.",
        )
        self.service._guided_text_review.assert_not_awaited()

    def test_plain_language_skip_routes_to_current_step_action(self):
        self.session.phase = "policy_adaptation_group_pathway_input"
        self.session.mitigation_revision_stage = None
        self.assertEqual(
            self.service._resolve_plain_language_skip(self.session, "Skip this step please"),
            "Skip benefit pathway",
        )
        self.assertEqual(
            self.service._resolve_plain_language_skip(self.session, "Skip all groups please"),
            "Skip all groups",
        )
        self.session.phase = "policy_adaptation_question"
        self.assertEqual(
            self.service._resolve_plain_language_skip(self.session, "I want to skip this question"),
            "Skip this question",
        )

    def test_disadvantaged_group_review_shows_each_supported_pathway(self):
        groups = [
            "Level of income: Low income",
            "Old Dwellings",
            "Solar install likelihood",
            "Home type: Semi-detached house",
        ]
        self.session.pending_mitigation_measure = (
            "Offer households a no-upfront-cost share in local renewable projects"
        )
        self.session.mitigation_target_population = groups

        async def pathway_for_group(*, messages, **_kwargs):
            group = json.loads(messages[0]["content"])["groups"][0]["group"]
            return json.dumps({"benefits": [{
                "group": group,
                "supported": True,
                "explanation": f"Local project shares give {group} financial benefits without installation costs.",
            }]})

        with patch(
            "app.services.chat_mitigation_creation_guided.ask_llm_chat",
            new=AsyncMock(side_effect=pathway_for_group),
        ) as llm:
            response = run(
                self.service._guided_dg_suggestion_step("session-1", self.session)
            )

        self.assertEqual(response.step, "mitigation_dg_review")
        self.assertEqual(llm.await_count, len(groups))
        for group in groups:
            self.assertIn(f"Local project shares give {group} financial benefits", response.bot_message)
            self.assertIn(group, self.session.mitigation_dg_benefit_explanations)
        self.assertNotIn("Pathway to be described after confirmation", response.bot_message)

    def test_long_group_pathway_is_not_cut_off(self):
        self.session.pending_mitigation_measure = "Offer no-upfront-cost renewable participation"
        self.session.mitigation_target_population = ["tenants"]
        explanation = (
            "The measure lets tenants participate in local renewable energy projects "
            "without paying the upfront installation cost or owning a suitable roof. "
            "They can receive financial benefits from those projects through the "
            "participation mechanism."
        )
        with patch(
            "app.services.chat_mitigation_creation_guided.ask_llm_chat",
            new=AsyncMock(return_value=json.dumps({"benefits": [{
                "group": "tenants", "supported": True, "explanation": explanation,
            }]})),
        ):
            response = run(self.service._guided_dg_suggestion_step("session-1", self.session))

        self.assertIn("participation mechanism.", response.bot_message)
        self.assertEqual(self.session.mitigation_dg_benefit_explanations["tenants"], explanation)

    def test_incomplete_group_pathway_is_requested_after_confirmation(self):
        self.session.pending_mitigation_measure = "Offer no-upfront-cost renewable participation"
        self.session.mitigation_target_population = ["tenants"]
        self.session.mitigation_dg_benefit_explanations = {
            "tenants": "This allows tenants who."
        }
        with patch(
            "app.services.chat_mitigation_creation_guided.ask_llm_chat",
            new=AsyncMock(return_value=json.dumps({"benefits": [{
                "group": "tenants", "supported": True,
                "explanation": "The measure helps tenants by implementing a no-upfront-cost.",
            }]})),
        ):
            review = run(self.service._guided_dg_suggestion_step("session-1", self.session))

        self.assertNotIn("This allows tenants who", review.bot_message)
        self.assertNotIn("by implementing a no-upfront-cost", review.bot_message)
        self.assertIn("Pathway to be described after confirmation", review.bot_message)
        response = run(self.service._handle_mitigation_dg_review(
            "session-1", self.session, "Confirm target groups"
        ))
        self.assertEqual(response.step, "mitigation_dg_input")
        self.assertIn("tenants", response.bot_message)

    def test_confirmation_rechecks_saved_incomplete_group_pathway(self):
        self.session.pending_mitigation_measure = "Offer renewable participation"
        self.session.mitigation_target_population = ["tenants"]
        self.session.mitigation_dg_benefit_explanations = {
            "tenants": "This allows tenants who."
        }

        response = run(self.service._handle_mitigation_dg_review(
            "session-1", self.session, "Confirm target groups"
        ))

        self.assertEqual(response.step, "mitigation_dg_input")
        self.assertIn("tenants", response.bot_message)

    def test_confirm_reflection_shows_groups_before_policy_effects(self):
        expected = ChatResponse(
            session_id="session-1", step="mitigation_dg_review",
            bot_message="Suggested target groups",
            session=self.session.summary(),
        )
        self.service._guided_dg_suggestion_step = AsyncMock(return_value=expected)
        self.service._start_mitigation_policy_effect_review = AsyncMock()

        response = run(self.service._handle_mitigation_mechanism_reflection_review(
            "session-1", self.session, "Confirm reflection"
        ))

        self.assertIs(response, expected)
        self.service._guided_dg_suggestion_step.assert_awaited_once()
        self.service._start_mitigation_policy_effect_review.assert_not_awaited()

    def test_confirm_groups_asks_only_for_missing_pathways(self):
        self.session.mitigation_target_population = [
            "Low-income households", "Residents of semi-detached houses"
        ]
        self.session.mitigation_dg_benefit_explanations = {
            "Low-income households": "Grants cover their up-front costs."
        }

        response = run(self.service._handle_mitigation_dg_review(
            "session-1", self.session, "Confirm target groups"
        ))

        self.assertEqual(response.step, "mitigation_dg_input")
        self.assertEqual(
            self.session.mitigation_dg_pathway_groups,
            ["Residents of semi-detached houses"],
        )
        self.assertIn("Residents of semi-detached houses", response.bot_message)

    def test_confirm_groups_with_all_pathways_continues_to_policy_effects(self):
        self.session.mitigation_target_population = ["Low-income households"]
        self.session.mitigation_dg_benefit_explanations = {
            "Low-income households": "Grants cover their up-front costs."
        }
        expected = ChatResponse(
            session_id="session-1", step="mitigation_policy_effect_review",
            bot_message="Policy effects next", session=self.session.summary(),
        )
        self.service._start_mitigation_policy_effect_review = AsyncMock(return_value=expected)

        response = run(self.service._handle_mitigation_dg_review(
            "session-1", self.session, "Confirm target groups"
        ))

        self.assertIs(response, expected)
        self.service._start_mitigation_policy_effect_review.assert_awaited_once()

    def test_other_consideration_strips_excerpt_leadin(self):
        self.assertEqual(
            self.service._strip_excerpt_leadin(
                "The excerpt indicates that governance structures can hinder social acceptance."
            ),
            "governance structures can hinder social acceptance.",
        )

    def test_user_clarified_benefit_pathway_continues_after_group_confirmation(self):
        self.session.pending_mitigation_measure = "Provide targeted insulation grants"
        self.session.mitigation_target_population = ["Low-income households"]
        self.session.phase = "mitigation_dg_input"
        self.session.mitigation_revision_stage = "benefit_pathway"
        self.session.mitigation_dg_pathway_groups = ["Low-income households"]
        self.service._guided_text_review = AsyncMock(
            return_value={
                "clear": True,
                "normalized_text": "The grant removes the up-front insulation cost for low-income households.",
            }
        )
        expected = ChatResponse(
            session_id="session-1", step="mitigation_policy_effect_review",
            bot_message="Policy effects next", session=self.session.summary(),
        )
        self.service._start_mitigation_policy_effect_review = AsyncMock(return_value=expected)

        response = run(
            self.service._handle_mitigation_dg_input(
                "session-1", self.session, "The grant removes the up-front cost."
            )
        )

        self.assertIs(response, expected)
        self.assertIn("up-front insulation cost", self.session.mitigation_dg_benefit_explanations["Low-income households"])

    def test_stored_custom_hazard_profiles_supply_disadvantaged_groups(self):
        hazard = "Regional energy affordability shock"
        session = ChatSession(
            country="Germany",
            region="Bavaria",
            sector="Energy",
            selected_hazard=hazard,
            hazard_profiles={
                hazard: [
                    {"name": "Low-income households"},
                    {"name": "Tenant households"},
                ]
            },
        )

        groups = self.service._mitigation_target_population_labels(session)

        self.assertEqual(groups, ["Low-income households", "Tenant households"])

    def test_equity_question_can_be_skipped_without_storing_button_text(self):
        self.session.phase = "mitigation_equity"
        self.session.pending_mitigation_measure = "Provide means-tested retrofit grants"
        self.session.mitigation_target_population = ["Low-income households"]
        self.service._guided_text_review = AsyncMock()
        self.assertTrue(self.service._matches_current_step_option(self.session, "Skip this"))

        response = run(
            self.service._handle_mitigation_equity(
                "session-1", self.session, "Skip this"
            )
        )

        self.assertEqual(response.step, "mitigation_final_summary_review")
        self.assertIsNone(self.session.mitigation_equity)
        self.assertTrue(self.session.mitigation_equity_skipped)
        self.assertIn("Not provided (skipped)", response.bot_message)
        self.service._guided_text_review.assert_not_awaited()

    def test_irrelevant_evidence_requests_clarification_and_remains_optional(self):
        self.session.pending_mitigation_measure = "Provide advance retrofit grants"
        self.session.pending_mitigation_reason = "Reduce the up-front cost barrier"
        self.session.mitigation_mechanisms = ["Up-front retrofit cost barrier"]
        self.service._guided_evidence_relevance = AsyncMock(
            return_value={
                "outcome": "ambiguous",
                "relevant": False,
                "reason": "Only general background is provided.",
                "clarification_question": "How does this source support the grant mechanism?",
            }
        )

        response = run(
            self.service._guided_after_evidence(
                "session-1", self.session, "https://example.test/evidence"
            )
        )

        self.assertEqual(response.step, "mitigation_evidence")
        self.assertTrue(response.error)
        self.assertIn("How does this source", response.bot_message)
        self.assertIn("Skip", [option.label for option in response.options])

    def test_measure_evidence_relevance_does_not_use_confirmed_mechanisms(self):
        measure = "Provide advance retrofit grants"
        mechanism = "An unrelated confirmed mechanism"
        self.session.pending_mitigation_measure = measure
        self.session.mitigation_mechanisms = [mechanism]
        self.service._mitigation_evidence_context = AsyncMock(
            return_value="The source documents advance retrofit grants."
        )

        with patch(
            "app.services.chat_mitigation_creation_guided.ask_llm_chat",
            new=AsyncMock(
                return_value=(
                    '{"outcome":"relevant","relevant":true,'
                    '"reason":"The source supports the proposed grant.",'
                    '"clarification_question":""}'
                )
            ),
        ) as llm:
            result = run(
                self.service._guided_evidence_relevance(
                    self.session, "https://example.test/grant-evidence"
                )
            )

        self.assertTrue(result["relevant"])
        context_call = self.service._mitigation_evidence_context.await_args
        self.assertEqual(context_call.args[2], "")
        self.assertEqual(context_call.kwargs["retrieval_query"], measure)
        validation_message = llm.await_args.kwargs["messages"][0]["content"]
        self.assertIn(f"Measure: {measure}", validation_message)
        self.assertNotIn("Mechanisms:", validation_message)
        self.assertNotIn(mechanism, validation_message)

    def test_agreed_policy_effect_requires_additional_mitigation_then_summarizes(self):
        self.session.mitigation_policy_effects = [
            {
                "policy_aspect": "Rent regulation",
                "problem": "Renovation costs could be passed through as rent increases",
                "causal_pathway": "Grant gaps leave residual costs for landlords",
                "basis": "The mapped policy links renovation obligations and affordability",
                "user_position": "pending",
                "additional_mitigation": "",
                "disagreement_reason": "",
            }
        ]
        self.session.mitigation_policy_effect_index = 0

        response = run(
            self.service._handle_mitigation_policy_effect_review(
                "session-1", self.session, "Yes"
            )
        )
        self.assertEqual(response.step, "mitigation_policy_effect_mitigation")

        self.service._guided_text_review = AsyncMock(
            return_value={
                "clear": True,
                "normalized_text": "Cap post-renovation rent increases for five years",
            }
        )
        response = run(
            self.service._handle_mitigation_policy_effect_mitigation(
                "session-1", self.session, "protect tenants"
            )
        )

        self.assertEqual(response.step, "mitigation_summary_review")
        self.assertEqual(
            self.session.mitigation_policy_effects[0]["additional_mitigation"],
            "Cap post-renovation rent increases for five years",
        )
        self.assertIn("Other policy effects reviewed", response.bot_message)

    def test_policy_effect_uses_retrieved_text_and_expands_ranking_labels(self):
        self.session.selected_mitigation_policy = "Citizen participation laws"
        self.session.pending_mitigation_measure = "Require binding household agreements"
        self.service._new_policy_suggestion_policy_rows = MagicMock(return_value=[{
            "policy_title": "Citizen participation laws",
            "short_description": "Citizens participate in local renewable energy projects.",
            "hazard_name": "Low participation in renewable energy projects",
            "mitigation_effect": "Low mitigation",
            "excel_row_number": 42,
        }])
        self.service.grounding_models = MagicMock()
        self.service.grounding_models.ground_results = AsyncMock(
            side_effect=lambda _query, results: results
        )
        self.service._shared_knowledge_results = AsyncMock(return_value=[{
            "title": "Citizen participation laws (Bürgerbeteiligungsgesetze)",
            "content": (
                "Participation for citizens in renewable energy projects, "
                "including wind power projects, is intended to raise acceptance."
            ),
            "page_number": 3,
        }])
        self.service._mitigation_policy_reference_results = MagicMock(return_value=[])
        llm_response = (
            '{"effects":[{"source_id":"S1","policy_aspect":"P4 participation rules",'
            '"problem":"P4 could discourage participation",'
            '"causal_pathway":"Binding agreements could deter households",'
            '"supporting_quote":"Participation for citizens in renewable energy projects"}]}'
        )

        with patch(
            "app.services.chat_mitigation_creation_guided.ask_llm_chat",
            new=AsyncMock(return_value=llm_response),
        ):
            effects = run(self.service._identify_mitigation_policy_effects(self.session))

        self.assertEqual(len(effects), 1)
        self.assertEqual(effects[0]["source_label"],
                         "Citizen participation laws (Bürgerbeteiligungsgesetze), page 3")
        self.assertNotIn("P4", effects[0]["problem"])
        self.session.mitigation_policy_effects = effects
        self.session.mitigation_policy_effect_index = 0
        message = self.service._mitigation_policy_effect_review_step(
            "session-1", self.session
        ).bot_message
        self.assertIn("Citizens participate in local renewable energy projects", message)
        self.assertIn("Participation for citizens in renewable energy projects", message)
        self.assertNotIn("P4", message)

    def test_policy_effect_discards_unmatched_source_id(self):
        self.service._mitigation_policy_effect_sources = AsyncMock(return_value=[{
            "source_id": "S1",
            "policy_title": "Policy on community energy",
            "related_hazard": "Low community participation",
            "mapped_effect": "Medium mitigation",
            "original_policy_text": "The policy supports community energy participation.",
            "source_excerpt": "The policy supports community energy participation.",
            "source_label": "MM Target group.xlsx, row 9",
        }])
        with patch(
            "app.services.chat_mitigation_creation_guided.ask_llm_chat",
            new=AsyncMock(return_value=(
                '{"effects":[{"source_id":"S9","policy_aspect":"Funding",'
                '"problem":"Invented problem","causal_pathway":"Invented pathway"}]}'
            )),
        ):
            effects = run(self.service._identify_mitigation_policy_effects(self.session))
        self.assertEqual(effects, [])

    def test_policy_effect_discards_a_quote_missing_from_its_source(self):
        self.service._mitigation_policy_effect_sources = AsyncMock(return_value=[{
            "source_id": "S1",
            "policy_title": "Community energy policy",
            "related_hazard": "Low community participation",
            "mapped_effect": "Medium mitigation",
            "original_policy_text": "The policy supports community energy participation.",
            "source_excerpt": "The policy supports community energy participation.",
            "source_label": "MM Target group.xlsx, row 9",
        }])
        with patch(
            "app.services.chat_mitigation_creation_guided.ask_llm_chat",
            new=AsyncMock(return_value=(
                '{"effects":[{"source_id":"S1","policy_aspect":"Funding",'
                '"problem":"Invented problem","causal_pathway":"Invented pathway",'
                '"supporting_quote":"A provision that does not exist in the source"}]}'
            )),
        ):
            effects = run(self.service._identify_mitigation_policy_effects(self.session))
        self.assertEqual(effects, [])

    def test_policy_effect_keeps_spreadsheet_text_when_document_is_unrelated(self):
        self.service._new_policy_suggestion_policy_rows = MagicMock(return_value=[{
            "policy_title": "Community energy participation",
            "short_description": (
                "Residents may participate financially in local renewable "
                "energy projects and receive information about project plans."
            ),
            "hazard_name": "Low participation in local renewable energy",
            "mitigation_effect": "Medium mitigation",
            "excel_row_number": 17,
        }])
        self.service.grounding_models = MagicMock()
        self.service.grounding_models.ground_results = AsyncMock(
            side_effect=lambda _query, results: results
        )
        self.service._shared_knowledge_results = AsyncMock(return_value=[{
            "title": "Unrelated energy tariff policy",
            "content": "Tariffs must be set by the regulator for all households.",
            "page_number": 8,
        }])
        self.service._mitigation_policy_reference_results = MagicMock(return_value=[])

        sources = run(self.service._mitigation_policy_effect_sources(self.session))

        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["source_label"], "MM Target group.xlsx, row 17")
        self.assertEqual(
            sources[0]["source_excerpt"], sources[0]["original_policy_text"]
        )
        self.assertNotIn("Tariffs", sources[0]["source_excerpt"])

    def test_policy_effect_loads_document_when_spreadsheet_description_is_empty(self):
        self.service._new_policy_suggestion_policy_rows = MagicMock(return_value=[{
            "policy_title": "Citizen participation laws",
            "short_description": "",
            "hazard_name": "Low citizen participation",
            "mitigation_effect": "Low mitigation",
            "excel_row_number": 4,
        }])
        self.service.grounding_models = MagicMock()
        self.service.grounding_models.ground_results = AsyncMock(
            side_effect=lambda _query, results: results
        )
        self.service._shared_knowledge_results = AsyncMock(return_value=[])
        self.service._mitigation_policy_reference_results = MagicMock(return_value=[])
        self.service.db = MagicMock()
        document = MagicMock()
        document.id = "document-1"
        document.title = "Citizen participation laws (Bürgerbeteiligungsgesetze)"
        self.service.db.scalars.return_value.all.return_value = [document]
        passage = (
            "Citizens may participate in local renewable energy projects "
            "to strengthen community acceptance and local value creation."
        )
        with patch(
            "app.services.chat_mitigation_creation_guided.KnowledgeBaseService"
        ) as kb_service:
            kb_service.return_value.document_results.return_value = [{
                "title": document.title,
                "content": passage,
                "page_number": 2,
            }]
            sources = run(self.service._mitigation_policy_effect_sources(self.session))

        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["source_excerpt"], passage)
        self.assertEqual(sources[0]["source_label"], f"{document.title}, page 2")

    def test_policy_effect_semantic_rank_can_reject_unrelated_policies(self):
        candidates = [
            {"content": "Tariff policy: household bills"},
            {"content": "Community participation: local renewable energy projects"},
        ]
        with patch(
            "app.services.chat_mitigation_creation_guided.ask_llm_chat",
            new=AsyncMock(return_value='{"ranked_ids":["C2"]}'),
        ):
            ranked = run(self.service._semantic_policy_effect_rank(
                "local renewable energy participation", candidates
            ))
        self.assertEqual(ranked, [candidates[1]])

    def test_skipped_policy_effect_advances_to_the_next_effect(self):
        self.session.mitigation_policy_effects = [
            {
                "problem": "First potential problem",
                "user_position": "pending",
                "additional_mitigation": "",
                "disagreement_reason": "",
            },
            {
                "problem": "Second potential problem",
                "user_position": "pending",
                "additional_mitigation": "",
                "disagreement_reason": "",
            },
        ]
        self.session.mitigation_policy_effect_index = 0

        response = run(
            self.service._handle_mitigation_policy_effect_review(
                "session-1", self.session, "Skip"
            )
        )

        self.assertEqual(response.step, "mitigation_policy_effect_review")
        self.assertEqual(self.session.mitigation_policy_effect_index, 1)
        self.assertEqual(self.session.mitigation_policy_effects[0]["user_position"], "skipped")
        self.assertIn("Second potential problem", response.bot_message)

    def test_disagreed_policy_effect_requires_specific_reason_with_unlimited_clarification(self):
        self.session.mitigation_policy_effects = [
            {
                "problem": "Benefits could bypass rural households",
                "user_position": "pending",
                "additional_mitigation": "",
                "disagreement_reason": "",
            }
        ]
        self.session.mitigation_policy_effect_index = 0
        response = run(
            self.service._handle_mitigation_policy_effect_review(
                "session-1", self.session, "No"
            )
        )
        self.assertEqual(response.step, "mitigation_policy_effect_disagreement")

        self.service._guided_text_review = AsyncMock(
            return_value={
                "clear": False,
                "clarification_question": "Which delivery safeguard reaches rural households?",
            }
        )
        for _ in range(6):
            response = run(
                self.service._handle_mitigation_policy_effect_disagreement(
                    "session-1", self.session, "It will be fine"
                )
            )
            self.assertEqual(response.step, "mitigation_policy_effect_disagreement")
        self.assertEqual(self.session.mitigation_policy_effect_index, 0)

    def test_ambiguous_mechanism_input_repeats_without_a_turn_cap(self):
        self.session.phase = "mitigation_mechanism_input"
        unclear = (
            '{"clear": false, "normalized_text": "", '
            '"clarification_question": "What specific causal process does it change?"}'
        )
        with patch(
            "app.services.chat_mitigation_creation_guided.ask_llm_chat",
            new=AsyncMock(return_value=unclear),
        ):
            for _ in range(7):
                response = run(
                    self.service._handle_mitigation_mechanism_input(
                        "session-1", self.session, "It generally helps"
                    )
                )
                self.assertEqual(response.step, "mitigation_mechanism_input")
                self.assertFalse(response.error)
        self.assertEqual(self.session.phase, "mitigation_mechanism_input")

    def test_clarified_mechanism_is_shown_for_confirmation_again(self):
        self.session.phase = "mitigation_mechanism_input"
        self.session.pending_mitigation_measure = "Provide targeted energy-cost support"
        self.service._guided_text_review = AsyncMock(
            return_value={
                "clear": True,
                "normalized_text": "High energy costs create utility arrears",
            }
        )
        self.service._mitigation_mechanism_explanations = AsyncMock(
            return_value=["The support reduces the arrears caused by high energy costs."]
        )

        response = run(
            self.service._handle_mitigation_mechanism_input(
                "session-1",
                self.session,
                "High energy costs create utility arrears",
            )
        )

        self.assertEqual(response.step, "mitigation_mechanism_confirmation")
        self.assertIn("High energy costs create utility arrears", response.bot_message)
        self.assertIn("Confirm mechanisms", [option.label for option in response.options])

    def test_providing_different_mechanisms_returns_updated_confirmation(self):
        self.session.phase = "mitigation_mechanism_confirmation"
        self.session.mitigation_mechanisms = ["Original mechanism"]
        self.session.pending_mitigation_measure = "Provide targeted energy-cost support"

        response = run(
            self.service._handle_mitigation_mechanism_confirmation(
                "session-1", self.session, "Provide different mechanisms"
            )
        )
        self.assertEqual(response.step, "mitigation_mechanism_input")

        self.service._guided_text_review = AsyncMock(
            return_value={
                "clear": True,
                "normalized_text": "Unaffordable tariffs create utility arrears",
            }
        )
        self.service._mitigation_mechanism_explanations = AsyncMock(
            return_value=["The support makes tariffs more affordable before arrears build up."]
        )
        response = run(
            self.service._handle_mitigation_mechanism_input(
                "session-1",
                self.session,
                "Unaffordable tariffs create utility arrears",
            )
        )

        self.assertEqual(response.step, "mitigation_mechanism_confirmation")
        self.assertIn("Unaffordable tariffs create utility arrears", response.bot_message)
        self.assertIn("Confirm mechanisms", [option.label for option in response.options])

    def test_skipping_optional_measure_evidence_moves_to_mechanism_confirmation(self):
        self.session.phase = "mitigation_evidence_input"
        self.session.pending_mitigation_measure = "Provide targeted energy-cost support"
        self.session.pending_mitigation_reason = "Reduce unaffordable energy bills"
        self.session.pending_mitigation_mechanism_suggestions = [
            "Unaffordable tariffs create utility arrears"
        ]
        self.service._mitigation_mechanism_explanations = AsyncMock(
            return_value=["The support makes energy bills affordable before arrears build up."]
        )

        response = run(
            self.service._capture_mitigation_evidence("session-1", self.session, "Skip")
        )

        self.assertTrue(self.session.mitigation_evidence_declined)
        self.assertEqual(response.step, "mitigation_mechanism_confirmation")
        self.assertIn("Confirm mechanisms", [option.label for option in response.options])

    def test_invalid_confirmation_stays_on_guided_step(self):
        self.session.phase = "mitigation_mechanism_confirmation"
        self.session.mitigation_mechanisms = ["A concrete cost pass-through mechanism"]

        response = run(
            self.service._handle_mitigation_mechanism_confirmation(
                "session-1", self.session, "Unrelated response"
            )
        )

        self.assertEqual(response.step, "mitigation_mechanism_confirmation")
        self.assertTrue(response.error)

    def test_mechanism_confirmation_explains_how_each_mechanism_is_mitigated(self):
        self.session.pending_mitigation_measure = "Provide targeted energy-cost support"
        self.service._mitigation_mechanism_explanations = AsyncMock(
            return_value=["The support reduces the arrears that trigger service disconnection."]
        )

        response = run(
            self.service._mitigation_mechanism_confirmation_step(
                "session-1", self.session, ["Utility arrears lead to disconnection"]
            )
        )

        self.assertIn("Utility arrears lead to disconnection:", response.bot_message)
        self.assertIn("reduces the arrears", response.bot_message)

    def test_mechanism_reflection_removes_causal_wording(self):
        self.session.mitigation_mechanisms = ["High energy costs create arrears"]
        self.session.pending_mitigation_measure = "Provide targeted support"

        with patch(
            "app.services.chat_mitigation_creation_guided.ask_llm_chat",
            new=AsyncMock(
                return_value='{"reflection":"The measure changes the causal mechanism directly."}'
            ),
        ):
            response = run(
                self.service._mitigation_mechanism_reflection_step(
                    "session-1", self.session
                )
            )

        self.assertNotIn("causal", response.bot_message.casefold())
        self.assertIn("mechanism directly", response.bot_message)

    def test_reflection_clarification_can_confirm_suggestion_or_return_to_mechanisms(self):
        self.session.mitigation_mechanisms = ["High energy costs create arrears"]
        self.session.pending_mitigation_measure = "Provide targeted support"
        self.session.phase = "mitigation_mechanism_reflection_review"

        response = run(
            self.service._handle_mitigation_mechanism_reflection_review(
                "session-1", self.session, "Modify reflection"
            )
        )

        self.assertEqual(response.step, "mitigation_mechanism_reflection_input")
        self.assertEqual(
            [option.label for option in response.options],
            ["Confirm suggested reflection", "Back to mechanisms"],
        )
        expected = ChatResponse(
            session_id="session-1",
            step="mitigation_dg_review",
            bot_message="Suggested target groups",
            options=[],
            session=self.session.summary(),
            error=False,
        )
        self.service._guided_dg_suggestion_step = AsyncMock(return_value=expected)

        response = run(
            self.service._handle_mitigation_mechanism_reflection_input(
                "session-1", self.session, "Confirm suggested reflection"
            )
        )

        self.assertEqual(response.step, "mitigation_dg_review")
        self.service._guided_dg_suggestion_step.assert_awaited_once()

    def test_clarified_reflection_is_shown_for_confirmation_again(self):
        self.session.phase = "mitigation_mechanism_reflection_input"
        self.session.mitigation_mechanisms = ["High energy costs create arrears"]
        self.session.pending_mitigation_measure = "Provide targeted support"
        self.service._guided_text_review = AsyncMock(
            return_value={
                "clear": True,
                "normalized_text": "The support prevents arrears by making essential energy bills affordable.",
            }
        )

        response = run(
            self.service._handle_mitigation_mechanism_reflection_input(
                "session-1",
                self.session,
                "The support prevents arrears by making essential energy bills affordable.",
            )
        )

        self.assertEqual(response.step, "mitigation_mechanism_reflection_review")
        self.assertIn("prevents arrears", response.bot_message)
        self.assertIn("Confirm reflection", [option.label for option in response.options])

    def test_dg_input_can_return_to_suggested_groups(self):
        self.session.phase = "mitigation_dg_input"
        self.session.mitigation_revision_stage = "add_dg"
        self.session.mitigation_target_population = ["Low-income households"]
        expected = ChatResponse(
            session_id="session-1",
            step="mitigation_dg_review",
            bot_message="Suggested target groups",
            options=[],
            session=self.session.summary(),
            error=False,
        )
        self.service._guided_dg_suggestion_step = AsyncMock(return_value=expected)

        response = run(
            self.service._handle_mitigation_dg_input(
                "session-1", self.session, "Back to suggested disadvantaged groups"
            )
        )

        self.assertIs(response, expected)
        self.assertIsNone(self.session.mitigation_revision_stage)
        self.service._guided_dg_suggestion_step.assert_awaited_once_with(
            "session-1", self.session
        )

    def test_added_disadvantaged_group_without_kb_evidence_is_eligible_for_optional_evidence(self):
        self.session.phase = "mitigation_dg_input"
        self.session.mitigation_revision_stage = "add_dg"
        self.session.mitigation_target_population = ["Low-income households"]
        self.service._guided_text_review = AsyncMock(
            return_value={"clear": True, "normalized_text": "Older tenants"}
        )
        self.service._validate_added_mitigation_dg = AsyncMock(
            return_value={
                "clear": True,
                "relevant": True,
                "normalized_group": "Older tenants",
            }
        )
        self.service._added_dg_kb_evidence = AsyncMock(return_value="")
        self.service._mitigation_dg_benefit_reasons = AsyncMock(return_value={})

        response = run(
            self.service._handle_mitigation_dg_input(
                "session-1", self.session, "Older tenants"
            )
        )

        self.assertEqual(response.step, "mitigation_dg_review")
        self.assertIn("Older tenants", self.session.mitigation_target_population)

        evidence = run(self.service._guided_dg_evidence_decision_step("session-1", self.session))
        self.assertEqual(evidence.step, "mitigation_dg_evidence_decision")
        self.assertIn("Older tenants", evidence.bot_message)

    def test_declining_target_group_evidence_advances_to_next_group_and_summary(self):
        self.session.mitigation_target_population = ["unemployed", "tenants"]
        self.session.mitigation_user_added_groups = ["unemployed", "tenants"]
        expected = ChatResponse(
            session_id="session-1", step="mitigation_final_summary_review",
            bot_message="Final summary", session=self.session.summary(),
        )
        self.service._continue_to_final_mitigation_summary = AsyncMock(return_value=expected)

        first = run(self.service._guided_dg_evidence_decision_step("session-1", self.session))
        self.assertEqual(
            [option.label for option in first.options],
            ["Yes, target group evidence", "No, target group evidence"],
        )
        self.assertIn("unemployed", first.bot_message)

        second = run(self.service._handle_mitigation_dg_evidence_decision(
            "session-1", self.session, "No, target group evidence"
        ))
        self.assertEqual(second.step, "mitigation_dg_evidence_decision")
        self.assertIn("tenants", second.bot_message)
        self.assertNotIn("unemployed", second.bot_message)
        self.assertEqual(self.session.mitigation_dg_evidence, {"unemployed": ""})

        final = run(self.service._handle_mitigation_dg_evidence_decision(
            "session-1", self.session, "No, target group evidence"
        ))
        self.assertIs(final, expected)
        self.assertEqual(self.session.mitigation_dg_evidence, {
            "unemployed": "", "tenants": "",
        })

    def test_skipping_target_group_evidence_after_yes_advances_to_summary(self):
        self.session.mitigation_target_population = ["tenants"]
        self.session.mitigation_user_added_groups = ["tenants"]
        expected = ChatResponse(
            session_id="session-1", step="mitigation_final_summary_review",
            bot_message="Final summary", session=self.session.summary(),
        )
        self.service._continue_to_final_mitigation_summary = AsyncMock(return_value=expected)

        evidence_input = run(self.service._handle_mitigation_dg_evidence_decision(
            "session-1", self.session, "Yes, target group evidence"
        ))
        self.assertEqual(evidence_input.step, "mitigation_dg_evidence_input")
        self.assertEqual(
            [option.label for option in evidence_input.options],
            ["Skip target group evidence"],
        )

        final = run(self.service._handle_mitigation_dg_evidence_input(
            "session-1", self.session, "Skip target group evidence"
        ))
        self.assertIs(final, expected)
        self.assertEqual(self.session.mitigation_dg_evidence, {"tenants": ""})

    def test_confirmed_equity_shows_final_review_before_self_evaluation(self):
        self.session.mitigation_measure = "Means-tested insulation grants"
        self.session.mitigation_reason = "Reduces up-front retrofit cost exclusion"
        self.session.mitigation_target_population = ["Low-income households"]
        self.session.mitigation_equity = "The grant removes up-front costs."
        self.service._selected_hazard_reference = MagicMock(
            return_value={
                "user_session_id": "user-session-1",
                "user_hazard_id": None,
                "custom_hazard_id": None,
                "system_hazard_id": "hazard-1",
                "additional_hazard_id": None,
            }
        )
        self.service._store_mitigation_measure = MagicMock(return_value="measure-1")
        self.service._update_mitigation_creation_details = MagicMock()
        self.service._record_activity = MagicMock()
        expected = ChatResponse(
            session_id="session-1",
            step="mitigation_review",
            bot_message="Final summary with Venn diagram",
            options=[],
            session=self.session.summary(),
            error=False,
        )
        self.service._start_evaluation_questions = MagicMock()
        self.service._mitigation_review_step = AsyncMock(return_value=expected)

        response = run(self.service._finalize_validated_mitigation("session-1", self.session))

        self.assertEqual(response.step, "mitigation_review")
        self.service._start_evaluation_questions.assert_not_called()
        self.service._mitigation_review_step.assert_awaited_once_with("session-1", self.session)


if __name__ == "__main__":
    unittest.main()
