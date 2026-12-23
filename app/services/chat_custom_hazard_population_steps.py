import html
import json
import logging
import re

from sqlalchemy import delete, select

from app.llm import ask_llm_chat
from app.models import QuestionOption, Region, UserHazardSocioDemographic, UserQuestionResponse
from app.schemas import ChatResponse
from app.services.chat_formatters import (
    evidence_for_display,
    evidence_is_provided,
    normalize_markdown_text,
)
from app.services.chat_json import parse_json_object
from app.services.chat_options import (
    CUSTOM_HAZARD_FINAL_OPTIONS,
    CUSTOM_HAZARD_PROFILE_REASON_OPTIONS,
    CUSTOM_HAZARD_SUMMARY_REVIEW_OPTIONS,
    HAZARD_POPULATION_REVIEW_OPTIONS,
    SOCIO_DEMOGRAPHIC_LISTING_OPTIONS,
    SOCIO_DEMOGRAPHIC_OPTIONS,
    exact_option_label,
    normalize,
    normalize_for_match,
    option_list,
)
from app.services.chat_parsers import is_llm_unavailable_response
from app.services.chat_population_edits import (
    clean_population_edit_items,
    fallback_population_edits,
)
from app.services.chat_session import ChatSession
from app.services.profile_category_matching import match_profile_data_semantic
from app.services.custom_hazard_matching import split_group_entry
from app.services.custom_hazard_validation import (
    build_custom_hazard_grounding_status,
    custom_hazard_validation_details,
    frontend_custom_hazard_payload,
    normalize_custom_group,
)
from app.services.custom_hazard_state_machine import transition_custom_hazard
from app.services.enums import ChatPhase, CustomHazardAction, CustomHazardStatus
from app.services.knowledge_base import VALIDATED_EVIDENCE_SCOPE
from app.services.message_renderer import markdown_to_html, render_message
from app.services.prompt_loader import load_nested_prompt_file, render_prompt_template
from app.services.summary_sources import source_button

logger = logging.getLogger(__name__)


class ChatCustomHazardPopulationStepsMixin:
    def _start_mitigation_additional_dg_review(
        self, session_id: str, session: ChatSession
    ) -> ChatResponse:
        hazard = session.selected_hazard or "the selected hazard"
        profiles = self._stored_hazard_profiles(session, hazard)
        known = {normalize(str(item.get("name") or item.get("profile") or "")) for item in profiles}
        for label in session.additional_dgs or []:
            if normalize(label) not in known:
                profiles.append({"name": label, "profile": label, "explanation": ""})
                known.add(normalize(label))
        session.pending_affected_population_profiles = [dict(item) for item in profiles]
        session.pending_additional_dgs = []
        session.pending_additional_dg_group = None
        session.pending_additional_dg_reason_mode = None
        return self._mitigation_additional_dg_review_step(session_id, session)

    def _mitigation_additional_dg_review_step(
        self,
        session_id: str,
        session: ChatSession,
        error_reason: str | None = None,
    ) -> ChatResponse:
        hazard = session.selected_hazard or "the selected hazard"
        profiles = session.pending_affected_population_profiles or []
        message = render_message(
            "mitigation_affected_population_review.md",
            hazard=hazard,
            profiles=self._format_population_profiles_for_review(profiles),
            error_reason=error_reason or "",
        )
        session.phase = "mitigation_additional_dg_review"
        return ChatResponse(
            session_id=session_id,
            step="mitigation_additional_dg_review",
            bot_message=message,
            options=HAZARD_POPULATION_REVIEW_OPTIONS,
            session=session.summary(),
            input_mode="textarea",
            error=bool(error_reason),
        )

    async def _handle_mitigation_additional_dg_review(
        self, session_id: str, session: ChatSession, message: str
    ) -> ChatResponse:
        profiles = [dict(item) for item in (session.pending_affected_population_profiles or [])]
        action = normalize(exact_option_label(message, HAZARD_POPULATION_REVIEW_OPTIONS) or message)
        if action == normalize("Confirm affected groups"):
            if not profiles:
                return self._mitigation_additional_dg_review_step(
                    session_id, session, "Add at least one affected group before confirming."
                )
            hazard = session.selected_hazard or "the selected hazard"
            if session.hazard_profiles is None:
                session.hazard_profiles = {}
            session.hazard_profiles[hazard] = profiles
            profile_names = {
                normalize(str(item.get("name") or item.get("profile") or ""))
                for item in profiles
            }
            user_names = [
                label for label in (session.additional_dgs or [])
                if normalize(label) in profile_names
            ]
            user_names.extend(
                str(item.get("name") or item.get("profile") or "").strip()
                for item in profiles
                if item.get("source") == "user_review"
            )
            session.additional_dgs = list(dict.fromkeys(user_names)) or None
            session.pending_affected_population_profiles = None
            session.pending_additional_dgs = None
            session.phase = "socio_demographic_review"
            self._record_activity(
                session_id, session, "socio_demographics_added", hazard
            )
            return ChatResponse(
                session_id=session_id,
                step="socio_demographic_review",
                bot_message=(
                    markdown_to_html(
                        f"Affected population groups are confirmed for **{hazard}**."
                    )
                    + self._format_population_profiles_for_final(profiles)
                    + markdown_to_html(
                        "Choose **Confirm & Continue to mitigation** to proceed."
                    )
                ),
                options=SOCIO_DEMOGRAPHIC_LISTING_OPTIONS,
                session=session.summary(),
                error=False,
            )

        revise_match = re.match(r"^(?:revise|edit)\s+(.+?)\s*:\s*(.+)$", message.strip(), re.I)
        if ":" in message:
            group_label, reason = [part.strip() for part in message.split(":", 1)]
            if revise_match:
                group_label, reason = revise_match.group(1).strip(), revise_match.group(2).strip()
            match = next((item for item in profiles if self._profiles_are_similar(
                str(item.get("name") or item.get("profile") or ""), group_label
            )), None)
            if match is not None:
                review = await self._validate_custom_affected_group_reason(
                    session, str(match.get("name") or match.get("profile") or group_label), reason
                )
                if review is not None and not review["valid"]:
                    return self._mitigation_additional_dg_review_step(
                        session_id, session, str(review["reason"])
                    )
                name = str(match.get("name") or match.get("profile") or group_label)
                reflection = await self._generate_affected_population_reflection(session, name, reason)
                match["explanation"] = reason
                match["reflection"] = reflection
                session.pending_affected_population_profiles = profiles
                return self._mitigation_additional_dg_review_step(session_id, session)

        additions = await self._extract_mitigation_group_additions(message)
        edits = await self._extract_affected_population_edits(
            session, message, hazard=session.selected_hazard
        )
        remove_items = edits.get("remove", [])
        add_items = [item["group"] for item in additions] if additions else [
            group for group in edits.get("add", [])
            if f" {normalize_for_match(group)} " in f" {normalize_for_match(message)} "
        ]
        if not remove_items and not add_items:
            return self._mitigation_additional_dg_review_step(
                session_id,
                session,
                "Tell me which affected groups to add or remove, or choose Confirm affected groups.",
            )
        profiles = [
            item for item in profiles
            if not any(self._profiles_are_similar(
                str(item.get("name") or item.get("profile") or ""), target
            ) for target in remove_items)
        ]
        starting_profile_count = len(profiles)
        queued: list[str] = []
        invalid_labels: list[str] = []
        for label in add_items:
            cleaned = self._clean_affected_group_label(label)
            label_error = self._custom_affected_group_label_error(cleaned)
            if label_error:
                invalid_labels.append(label_error)
                continue
            if not any(self._profiles_are_similar(
                str(item.get("name") or item.get("profile") or ""), cleaned
            ) for item in profiles) and normalize(cleaned) not in {normalize(item) for item in queued}:
                supplied_reason = next((
                    item["effect"] for item in additions
                    if self._profiles_are_similar(item["group"], cleaned)
                ), "")
                if supplied_reason:
                    review = await self._validate_custom_affected_group_reason(
                        session, cleaned, supplied_reason
                    )
                    if review is None or review["valid"]:
                        reflection = await self._generate_affected_population_reflection(
                            session, cleaned, supplied_reason
                        )
                        profiles.append({
                            "name": cleaned,
                            "profile": cleaned,
                            "explanation": supplied_reason,
                            "reflection": reflection,
                            "source": "user_review",
                            "variable_name": "user_review_affected_population",
                        })
                        continue
                queued.append(cleaned)
        session.pending_affected_population_profiles = profiles
        if queued:
            session.pending_additional_dgs = queued[1:]
            session.pending_additional_dg_group = queued[0]
            session.pending_additional_dg_reason_mode = "add"
            return self._mitigation_additional_dg_reason_step(session_id, session)
        if not profiles:
            return self._mitigation_additional_dg_review_step(
                session_id, session, invalid_labels[0] if invalid_labels else "At least one affected population group is required."
            )
        return self._mitigation_additional_dg_review_step(
            session_id, session,
            invalid_labels[0] if invalid_labels and len(profiles) == starting_profile_count and not remove_items else None,
        )

    async def _extract_mitigation_group_additions(self, message: str) -> list[dict[str, str]]:
        """Extract groups and optional impact explanations from free-form review edits."""
        fallback = re.match(
            r"^\s*(?:please\s+)?(?:add|include)\s+(.+?)\s+because\s+(.+?)\s*[.!?]?\s*$",
            message, re.IGNORECASE,
        )
        if fallback:
            return [{
                "group": fallback.group(1).strip(),
                "effect": fallback.group(2).strip(),
            }]
        bare_group = message.strip().strip("`*_#.- ")
        if (
            bare_group
            and len(bare_group.split()) <= 5
            and re.fullmatch(r"[\w\s'-]+", bare_group)
            and not re.search(
                r"\b(?:add|include|please|remove|delete|exclude|omit|drop|take|off|leave|out|revise|edit|confirm|continue|face|faces|affected|because|should|want|need)\b",
                bare_group, re.I,
            )
        ):
            return [{"group": bare_group, "effect": ""}]
        response = await ask_llm_chat(
            context=load_nested_prompt_file("llm/mitigation_group_additions.txt"),
            messages=[{"role": "user", "content": message}],
            temperature=0,
            max_tokens=350,
        )
        if is_llm_unavailable_response(response):
            return []
        parsed = parse_json_object(response) or {}
        items = parsed.get("add") if isinstance(parsed, dict) else None
        if not isinstance(items, list):
            return []
        additions = []
        for item in items:
            if not isinstance(item, dict):
                continue
            group = self._clean_affected_group_label(str(item.get("group") or ""))
            effect = re.sub(r"\s+", " ", str(item.get("effect") or "")).strip()
            normalized_group = normalize_for_match(group)
            normalized_message = normalize_for_match(message)
            if group and normalized_group and f" {normalized_group} " in f" {normalized_message} ":
                additions.append({"group": group, "effect": effect[:1200]})
        return additions

    def _mitigation_additional_dg_reason_step(
        self, session_id: str, session: ChatSession, error_reason: str | None = None
    ) -> ChatResponse:
        group = session.pending_additional_dg_group or "this group"
        message = f"How does **{session.selected_hazard or 'the selected hazard'}** affect **{group}**?"
        if error_reason:
            message = f"**{error_reason}**\n\n{message}"
        session.phase = "mitigation_additional_dg_reason"
        return ChatResponse(
            session_id=session_id,
            step="mitigation_additional_dg_reason",
            bot_message=markdown_to_html(message),
            options=CUSTOM_HAZARD_PROFILE_REASON_OPTIONS,
            session=session.summary(),
            input_mode="textarea",
            error=bool(error_reason),
        )

    async def _handle_mitigation_additional_dg_reason(
        self, session_id: str, session: ChatSession, message: str
    ) -> ChatResponse:
        group = str(session.pending_additional_dg_group or "").strip()
        reason = message.strip()
        if normalize(reason) == normalize("Back to affected groups"):
            session.pending_additional_dg_group = None
            session.pending_additional_dgs = None
            session.pending_additional_dg_reason_mode = None
            return self._mitigation_additional_dg_review_step(session_id, session)
        if not group or not reason:
            return self._mitigation_additional_dg_reason_step(
                session_id, session, "Please explain the impact on this group."
            )
        review = await self._validate_custom_affected_group_reason(session, group, reason)
        if review is not None and not review["valid"]:
            return self._mitigation_additional_dg_reason_step(
                session_id, session, str(review["reason"])
            )
        reflection = await self._generate_affected_population_reflection(session, group, reason)
        profiles = [dict(item) for item in (session.pending_affected_population_profiles or [])]
        mode = session.pending_additional_dg_reason_mode
        if mode == "revise":
            for item in profiles:
                if self._profiles_are_similar(str(item.get("name") or item.get("profile") or ""), group):
                    item["explanation"] = reason
                    item["reflection"] = reflection
        else:
            profiles.append({
                "name": group,
                "profile": group,
                "explanation": reason,
                "reflection": reflection,
                "source": "user_review",
                "variable_name": "user_review_affected_population",
            })
        session.pending_affected_population_profiles = profiles
        remaining = list(session.pending_additional_dgs or [])
        if remaining:
            session.pending_additional_dg_group = remaining.pop(0)
            session.pending_additional_dgs = remaining
            return self._mitigation_additional_dg_reason_step(session_id, session)
        session.pending_additional_dg_group = None
        session.pending_additional_dg_reason_mode = None
        session.pending_additional_dgs = []
        return self._mitigation_additional_dg_review_step(session_id, session)

    def _custom_hazard_population_review_step(
        self,
        session_id: str,
        session: ChatSession,
        error_reason: str | None = None,
    ) -> ChatResponse:
        hazard = session.accepted_custom_hazard or "the new hazard"
        generated_title = str(session.generated_custom_hazard_title or "").strip()
        if isinstance(session.custom_hazard, dict):
            state = self._custom_hazard_state(session)
            generated_title = generated_title or str(
                state.get("generated_title") or ""
            ).strip()
            groups = state.get("affected_groups") or []
            profiles = [
                {
                    "name": self._clean_affected_group_label(str(group.get("group") or "")),
                    "profile": self._clean_affected_group_label(str(group.get("group") or "")),
                    "explanation": str(group.get("reason") or "").strip(),
                    "reflection": str(
                        group.get("reflection") or group.get("reason") or ""
                    ).strip(),
                    "source": str(group.get("source") or "custom_hazard_grounding").strip(),
                    "basis": str((state.get("affected_group_support") or {}).get(
                        normalize_for_match(str(group.get("group") or "")), {}
                    ).get("basis") or "inferred"),
                    "source_label": str((state.get("affected_group_support") or {}).get(
                        normalize_for_match(str(group.get("group") or "")), {}
                    ).get("source") or "Hazard description or user explanation"),
                }
                for group in groups
                if isinstance(group, dict)
                and self._clean_affected_group_label(str(group.get("group") or ""))
            ]
        else:
            profiles = self._stored_hazard_profiles(session, hazard)
        session.pending_affected_population_profiles = [dict(profile) for profile in profiles]
        transition_custom_hazard(
            session,
            ChatPhase.CUSTOM_HAZARD_GROUP_REVIEW
            if isinstance(session.custom_hazard, dict)
            else ChatPhase.CUSTOM_HAZARD_POPULATION_REVIEW,
        )
        message = render_message(
            "hazard_population_review.md",
            hazard=hazard,
            generated_title=generated_title,
            profiles=self._format_population_profiles_for_review(profiles),
            error_reason=error_reason or "",
            visibility_notice=self._crowd_sourcing_visibility_notice(
                session,
                "hazard",
            ),
        )
        # Older saved templates can still contain these introductory fields.
        message = re.sub(
            r"<p>\s*Hazard to be co-created:\s*</p>\s*<ul>.*?</ul>\s*",
            "", message, count=1, flags=re.IGNORECASE | re.DOTALL,
        )
        message = re.sub(
            r"<p>\s*<strong>Generated title:</strong>.*?</p>\s*",
            "", message, count=1, flags=re.IGNORECASE | re.DOTALL,
        )
        if isinstance(session.custom_hazard, dict):
            return self._custom_hazard_response(
                session_id=session_id,
                session=session,
                step="custom_hazard_group_review",
                bot_message=message,
                options=HAZARD_POPULATION_REVIEW_OPTIONS,
                input_mode="textarea",
                error=bool(error_reason),
            )
        return ChatResponse(
            session_id=session_id,
            step="custom_hazard_population_review",
            bot_message=message,
            options=HAZARD_POPULATION_REVIEW_OPTIONS,
            session=session.summary(),
            input_mode="textarea",
            error=bool(error_reason),
        )

    async def _handle_custom_hazard_population_review(
        self, session_id: str, session: ChatSession, message: str
    ) -> ChatResponse:
        exact_label = exact_option_label(message, HAZARD_POPULATION_REVIEW_OPTIONS)
        action = normalize(exact_label or message)
        if isinstance(session.custom_hazard, dict):
            state = self._custom_hazard_state(session)
            if session.phase == "custom_hazard_profile_reason":
                reason_action = exact_option_label(
                    message, CUSTOM_HAZARD_PROFILE_REASON_OPTIONS
                )
                if normalize(reason_action or "") == normalize(
                    "Back to affected groups"
                ):
                    state["pending_profile_reason_group"] = ""
                    state["pending_profile_reason_queue"] = []
                    state["awaiting_group_add"] = False
                    transition_custom_hazard(
                        session, ChatPhase.CUSTOM_HAZARD_GROUP_REVIEW
                    )
                    return self._custom_hazard_population_review_step(
                        session_id, session
                    )
                pending_group = str(state.get("pending_profile_reason_group") or "").strip()
                reason = message.strip()
                if not pending_group or not reason:
                    return self._custom_hazard_response(
                        session_id=session_id,
                        session=session,
                        step="custom_hazard_profile_reason",
                        bot_message=f"How does this hazard affect '{pending_group or 'this group'}'?",
                        options=CUSTOM_HAZARD_PROFILE_REASON_OPTIONS,
                        input_mode="textarea",
                        error=not bool(reason),
                    )
                pending_group = self._clean_affected_group_label(pending_group)
                reason_review = await self._validate_custom_affected_group_reason(
                    session,
                    pending_group,
                    reason,
                )
                if reason_review is not None and not reason_review["valid"]:
                    return self._custom_hazard_response(
                        session_id=session_id,
                        session=session,
                        step="custom_hazard_profile_reason",
                        bot_message=(
                            f"How does this hazard affect '{pending_group}'?\n\n"
                            f"{reason_review['reason']}"
                        ),
                        options=CUSTOM_HAZARD_PROFILE_REASON_OPTIONS,
                        input_mode="textarea",
                        error=True,
                    )
                added = list(state.get("added_affected_groups") or [])
                reflection = await self._generate_affected_population_reflection(
                    session,
                    pending_group,
                    reason,
                )
                added_group = normalize_custom_group(pending_group, reason)
                added_group["reflection"] = reflection
                added.append(added_group)
                state["added_affected_groups"] = added
                groups = list(state.get("affected_groups") or [])
                groups.append(added_group)
                state["affected_groups"] = groups
                pending_queue = [
                    self._clean_affected_group_label(str(group))
                    for group in list(state.get("pending_profile_reason_queue") or [])
                    if self._clean_affected_group_label(str(group))
                ]
                if pending_queue:
                    next_group = pending_queue.pop(0)
                    state["pending_profile_reason_group"] = next_group
                    state["pending_profile_reason_queue"] = pending_queue
                    return self._custom_hazard_response(
                        session_id=session_id,
                        session=session,
                        step="custom_hazard_profile_reason",
                        bot_message=f"How does this hazard affect '{next_group}'?",
                        options=CUSTOM_HAZARD_PROFILE_REASON_OPTIONS,
                        input_mode="textarea",
                        error=False,
                    )
                state["pending_profile_reason_group"] = ""
                state["pending_profile_reason_queue"] = []
                transition_custom_hazard(session, ChatPhase.CUSTOM_HAZARD_GROUP_REVIEW)
                return self._custom_hazard_population_review_step(session_id, session)

            if action in {
                normalize("Confirm affected groups"),
                normalize("Continue"),
                normalize("Looks good"),
                normalize("Done"),
            }:
                unsupported = next(
                    (group for group in state.get("affected_groups") or []
                     if isinstance(group, dict)
                     and group.get("needs_review")
                     and group.get("evidence_error")), None
                )
                if unsupported:
                    return self._custom_hazard_population_review_step(
                        session_id, session,
                        error_reason=str(unsupported.get("evidence_error") or "Please clarify how this group is affected."),
                    )
                if not list(state.get("affected_groups") or []):
                    state["confirmed_affected_groups"] = []
                    return self._custom_hazard_population_review_step(
                        session_id,
                        session,
                        error_reason=(
                            "No affected groups are selected. Add an affected group before confirming, "
                            "or edit the hazard clarification so affected groups can be extracted."
                        ),
                    )
                state["confirmed_affected_groups"] = list(state.get("affected_groups") or [])
                state["affected_groups_reviewed"] = True
                state["status"] = CustomHazardStatus.READY.value
                state["next_action"] = CustomHazardAction.VALIDATE.value
                return await self._route_custom_hazard_next_action(session_id, session)

            edits = await self._extract_affected_population_edits(
                session, message,
                current_groups=[str(group.get("group") or "") for group in state.get("affected_groups") or [] if isinstance(group, dict)],
            )
            remove_items = edits.get("remove", [])
            additions = await self._extract_mitigation_group_additions(message)
            add_items = [item["group"] for item in additions] if additions else [
                group for group in edits.get("add", [])
                if f" {normalize_for_match(group)} " in f" {normalize_for_match(message)} "
            ]
            if remove_items or add_items:
                valid_add_items = []
                invalid_labels = []
                for group in add_items:
                    group_error = self._custom_affected_group_label_error(group)
                    if group_error:
                        invalid_labels.append(group_error)
                    else:
                        valid_add_items.append(group)
                add_items = valid_add_items
                if invalid_labels and not add_items and not remove_items:
                    return self._custom_hazard_population_review_step(
                        session_id, session, error_reason=invalid_labels[0]
                    )
                for target in remove_items:
                    removal_error = self._remove_custom_affected_group(state, target)
                    if removal_error:
                        return self._custom_hazard_population_review_step(
                            session_id,
                            session,
                            error_reason=removal_error,
                        )
                if add_items:
                    pending = []
                    for group in add_items:
                        if self._custom_affected_group_matches(state, group):
                            continue
                        effect = next((
                            item["effect"] for item in additions
                            if self._profiles_are_similar(item["group"], group)
                        ), "")
                        if effect:
                            review = await self._validate_custom_affected_group_reason(
                                session, group, effect
                            )
                            if review is None or review["valid"]:
                                reflection = await self._generate_affected_population_reflection(
                                    session, group, effect
                                )
                                added_group = normalize_custom_group(group, effect)
                                added_group["reflection"] = reflection
                                state.setdefault("added_affected_groups", []).append(added_group)
                                state.setdefault("affected_groups", []).append(added_group)
                                continue
                        pending.append(group)
                    if not pending:
                        return self._custom_hazard_population_review_step(session_id, session)
                    state["pending_profile_reason_group"] = pending[0]
                    state["pending_profile_reason_queue"] = pending[1:]
                    state["awaiting_group_add"] = False
                    transition_custom_hazard(session, ChatPhase.CUSTOM_HAZARD_PROFILE_REASON)
                    return self._custom_hazard_response(
                        session_id=session_id,
                        session=session,
                        step="custom_hazard_profile_reason",
                        bot_message=f"How does this hazard affect '{pending[0]}'?",
                        options=CUSTOM_HAZARD_PROFILE_REASON_OPTIONS,
                        input_mode="textarea",
                        error=False,
                    )
                return self._custom_hazard_population_review_step(session_id, session)

            is_add_group_action = action == normalize("Add affected group") or re.match(
                r"^add(?: (?:affected )?group)?\b\s*:?",
                message.strip(),
                flags=re.IGNORECASE,
            )
            if is_add_group_action:
                group = re.sub(
                    r"^(add affected group|add group|add)\s*:?",
                    "",
                    message.strip(),
                    flags=re.IGNORECASE,
                ).strip()
                group = self._clean_affected_group_label(group)
                if not group or normalize(group) == normalize("Add affected group"):
                    state["awaiting_group_add"] = True
                    return self._custom_hazard_response(
                        session_id=session_id,
                        session=session,
                        step="custom_hazard_group_review",
                        bot_message="Which affected group should I add?",
                        options=HAZARD_POPULATION_REVIEW_OPTIONS,
                        input_mode="textarea",
                        error=False,
                    )
                group_error = self._custom_affected_group_label_error(group)
                if group_error:
                    return self._custom_hazard_population_review_step(
                        session_id,
                        session,
                        error_reason=group_error,
                    )
                state["pending_profile_reason_group"] = group
                state["awaiting_group_add"] = False
                transition_custom_hazard(session, ChatPhase.CUSTOM_HAZARD_PROFILE_REASON)
                return self._custom_hazard_response(
                    session_id=session_id,
                    session=session,
                    step="custom_hazard_profile_reason",
                    bot_message=f"How does this hazard affect '{group}'?",
                    options=CUSTOM_HAZARD_PROFILE_REASON_OPTIONS,
                    input_mode="textarea",
                    error=False,
                )

            is_remove_group_action = action == normalize("Remove affected group") or re.match(
                r"^remove (?:affected )?group\s*:",
                message.strip(),
                flags=re.IGNORECASE,
            )
            if is_remove_group_action:
                target = re.sub(
                    r"^(remove affected group|remove group)\s*:?",
                    "",
                    message.strip(),
                    flags=re.IGNORECASE,
                ).strip()
                if not target or normalize(target) == normalize("Remove affected group"):
                    return self._custom_hazard_response(
                        session_id=session_id,
                        session=session,
                        step="custom_hazard_group_review",
                        bot_message="Which affected group should I remove?",
                        options=HAZARD_POPULATION_REVIEW_OPTIONS,
                        input_mode="textarea",
                        error=False,
                    )
                removal_error = self._remove_custom_affected_group(state, target)
                return self._custom_hazard_population_review_step(
                    session_id,
                    session,
                    error_reason=removal_error,
                )

            if action == normalize("Edit group reason"):
                return self._custom_hazard_response(
                    session_id=session_id,
                    session=session,
                    step="custom_hazard_group_review",
                    bot_message="Tell me the affected group and the revised reason, for example: `low-income households: higher upfront retrofit costs`.",
                    options=HAZARD_POPULATION_REVIEW_OPTIONS,
                    input_mode="textarea",
                    error=False,
                )

            if ":" in message and any(
                isinstance(group, dict) and self._profiles_are_similar(
                    str(group.get("group") or ""), message.split(":", 1)[0].strip()
                ) for group in state.get("affected_groups") or []
            ):
                group_label, reason = [part.strip() for part in message.split(":", 1)]
                matched_group = next(
                    (
                        group
                        for group in state.get("affected_groups") or []
                        if isinstance(group, dict)
                        and self._profiles_are_similar(
                            str(group.get("group") or ""),
                            group_label,
                        )
                    ),
                    None,
                )
                if matched_group is not None:
                    reason_review = await self._validate_custom_affected_group_reason(
                        session,
                        str(matched_group.get("group") or group_label),
                        reason,
                    )
                    if reason_review is not None and not reason_review["valid"]:
                        return self._custom_hazard_population_review_step(
                            session_id,
                            session,
                            error_reason=str(reason_review["reason"]),
                        )
                    reflection = await self._generate_affected_population_reflection(
                        session,
                        str(matched_group.get("group") or group_label),
                        reason,
                    )
                else:
                    reflection = ""
                groups = []
                updated = False
                for group in state.get("affected_groups") or []:
                    if isinstance(group, dict) and self._profiles_are_similar(
                        str(group.get("group") or ""),
                        group_label,
                    ):
                        next_group = dict(group)
                        next_group["reason"] = reason
                        next_group["reflection"] = reflection
                        next_group["needs_review"] = False
                        groups.append(next_group)
                        updated = True
                    else:
                        groups.append(group)
                state["affected_groups"] = groups
                return self._custom_hazard_population_review_step(
                    session_id,
                    session,
                    None if updated else "I could not find that affected group to edit.",
                )

            if state.get("awaiting_group_add"):
                group = message.strip()
                if group:
                    group = self._clean_affected_group_label(group)
                    group_error = self._custom_affected_group_label_error(group)
                    if group_error:
                        return self._custom_hazard_population_review_step(
                            session_id,
                            session,
                            error_reason=group_error,
                        )
                    state["pending_profile_reason_group"] = group
                    state["awaiting_group_add"] = False
                    transition_custom_hazard(session, ChatPhase.CUSTOM_HAZARD_PROFILE_REASON)
                    return self._custom_hazard_response(
                        session_id=session_id,
                        session=session,
                        step="custom_hazard_profile_reason",
                        bot_message=f"How does this hazard affect '{group}'?",
                        options=CUSTOM_HAZARD_PROFILE_REASON_OPTIONS,
                        input_mode="textarea",
                        error=False,
                    )

        if action in {
            normalize("Continue"),
            normalize("Looks good"),
            normalize("Done"),
            normalize("Confirm affected groups"),
        }:
            return await self._custom_hazard_summary_review_step(session_id, session)

        edits = await self._extract_affected_population_edits(session, message)
        remove_items = edits.get("remove", [])
        add_items = edits.get("add", [])
        if not remove_items and not add_items:
            return self._custom_hazard_population_review_step(
                session_id,
                session,
                error_reason=(
                    "Tell me which affected groups to add or remove, or choose Continue."
                ),
            )

        hazard = session.accepted_custom_hazard or "New hazard"
        profiles = [dict(profile) for profile in self._stored_hazard_profiles(session, hazard)]
        if remove_items:
            profiles = [
                profile
                for profile in profiles
                if not any(
                    self._profiles_are_similar(
                        str(profile.get("name") or profile.get("profile") or ""),
                        item,
                    )
                    for item in remove_items
                )
            ]
        for item in add_items:
            label = re.sub(r"\s+", " ", normalize_markdown_text(item)).strip("`*_ #.-")
            if not label:
                continue
            group_error = self._custom_affected_group_label_error(label)
            if group_error:
                return self._custom_hazard_population_review_step(
                    session_id,
                    session,
                    error_reason=group_error,
                )
            if any(
                self._profiles_are_similar(
                    label,
                    str(profile.get("name") or profile.get("profile") or ""),
                )
                for profile in profiles
            ):
                continue
            profiles.append(
                {
                    "name": label[:120],
                    "profile": label[:120],
                    "variable_name": "user_review_affected_population",
                    "explanation": "Affected population group added during user review.",
                    "statistical_basis": "User-entered affected population review.",
                    "source": "user_review",
                }
            )

        if not profiles:
            if remove_items and not add_items:
                if session.hazard_profiles is None:
                    session.hazard_profiles = {}
                session.hazard_profiles[hazard] = []
                session.socio_demographic_profiles = []
                return self._custom_hazard_population_review_step(
                    session_id,
                    session,
                    error_reason=(
                        "No affected groups remain. Add an affected group before confirming, "
                        "or continue editing the affected group list."
                    ),
                )
            return self._custom_hazard_population_review_step(
                session_id,
                session,
                error_reason="At least one affected population group is required.",
            )

        if session.hazard_profiles is None:
            session.hazard_profiles = {}
        profiles = self._attach_target_population_matches_to_profiles(profiles)
        session.hazard_profiles[hazard] = profiles
        session.socio_demographic_profiles = [
            str(profile.get("name") or profile.get("profile") or "").strip()
            for profile in profiles
            if str(profile.get("name") or profile.get("profile") or "").strip()
        ]
        self._record_activity(
            session_id,
            session,
            "affected_population_profiles_reviewed",
            message,
        )
        return self._custom_hazard_population_review_step(session_id, session)

    async def _extract_affected_population_edits(
        self, session: ChatSession, message: str, *, hazard: str | None = None,
        current_groups: list[str] | None = None,
    ) -> dict[str, list[str]]:
        explicit_edits = self._fallback_population_edits(message)
        if explicit_edits.get("add") or explicit_edits.get("remove"):
            return explicit_edits

        selected_hazard = hazard or session.accepted_custom_hazard or "New hazard"
        pending_profiles = session.pending_affected_population_profiles
        if current_groups is not None:
            current = list(current_groups)
        else:
            profiles = (
                pending_profiles if pending_profiles is not None
                else self._stored_hazard_profiles(session, selected_hazard)
            )
            current = [
                str(profile.get("name") or profile.get("profile") or "").strip()
                for profile in profiles
                if str(profile.get("name") or profile.get("profile") or "").strip()
            ]
        context = load_nested_prompt_file("llm/affected_population_edits.txt")
        response = await ask_llm_chat(
            context=context,
            messages=[
                {
                    "role": "user",
                    "content": render_prompt_template(
                        "llm/affected_population_edits_user.txt",
                        current_groups="\n".join(f"- {item}" for item in current)
                        or "- None",
                        message=message,
                    ),
                }
            ],
            temperature=0,
            max_tokens=220,
        )
        if not is_llm_unavailable_response(response):
            parsed = parse_json_object(response) or {}
            if isinstance(parsed, dict):
                add = self._clean_population_edit_items(parsed.get("add"))
                remove = self._clean_population_edit_items(parsed.get("remove"))
                if add or remove:
                    return {"add": add, "remove": remove}
        return self._fallback_population_edits(message)

    @staticmethod
    def _clean_population_edit_items(value: object) -> list[str]:
        return clean_population_edit_items(value)

    @staticmethod
    def _fallback_population_edits(message: str) -> dict[str, list[str]]:
        return fallback_population_edits(message)

    @staticmethod
    def _format_population_profiles_for_review(profiles: list[dict[str, str]]) -> str:
        lines: list[str] = []
        for profile in profiles:
            name = str(profile.get("name") or profile.get("profile") or "").strip()
            reflection = str(
                profile.get("reflection") or profile.get("explanation") or ""
            ).strip()
            if not name:
                continue
            basis_label = ""
            if profile.get("basis"):
                basis = str(profile["basis"]).strip().casefold()
                display_basis = (
                    "Documented - Moderate" if basis == "documented"
                    else "Inferred"
                )
                source_label = str(profile.get("source_label") or "").strip()
                if basis == "documented" and source_label:
                    basis_label = source_button(
                        [{"field": "Source", "value": source_label}],
                        basis=display_basis,
                    )
                else:
                    basis_label = '<span class="evidence-basis-label">[Inferred]</span>'
            if reflection:
                lines.append(f"- **{name}:** {reflection} {basis_label}".rstrip())
            else:
                lines.append(f"- **{name}** {basis_label}".rstrip())
        return "\n".join(lines) or "- No affected population groups identified yet."

    async def _ensure_affected_population_provenance(self, session: ChatSession) -> None:
        state = self._custom_hazard_state(session)
        support = state.setdefault("affected_group_support", {})
        for group in state.get("affected_groups") or []:
            if not isinstance(group, dict):
                continue
            label = str(group.get("group") or "").strip()
            key = normalize_for_match(label)
            if not label or key in support:
                continue
            reason = str(group.get("reason") or group.get("reflection") or "").strip()
            result = await self._custom_affected_group_evidence_support(session, label, reason)
            if not result.get("valid"):
                group["needs_review"] = True
                group["evidence_error"] = str(result.get("reason") or "Clarify the evidence for this group.")
            else:
                group["needs_review"] = False
                group.pop("evidence_error", None)

    @staticmethod
    def _is_affected_population_placeholder(value: str) -> bool:
        normalized = re.sub(r"\s+", " ", str(value or "")).strip().casefold()
        return normalized in {
            "matched a known affected-group expression.",
            "identified during hazard-title validation.",
            "explicitly named in the hazard or clarification text.",
        }

    def _affected_population_reflection_fallback(
        self,
        session: ChatSession,
        group: str,
        reason: str,
    ) -> str:
        cleaned_reason = re.sub(r"\s+", " ", str(reason or "")).strip()
        if cleaned_reason and not self._is_affected_population_placeholder(cleaned_reason):
            return cleaned_reason[:1200]

        impact_source = (
            session.selected_hazard
            if session.phase in {
                "mitigation_additional_dg_review",
                "mitigation_additional_dg_reason",
            }
            else self._custom_hazard_user_description(session)
        )
        impact = re.sub(
            r"\s+",
            " ",
            impact_source,
        ).strip().rstrip(".")
        label = self._clean_affected_group_label(group) or "this group"
        if impact:
            return f"For {label}, the stated hazard impact is: {impact}."[:1200]
        return f"The specific impact of this hazard on {label} requires review."

    async def _ensure_affected_population_reflections(
        self,
        session: ChatSession,
    ) -> None:
        """Populate review reflections without replacing meaningful user content."""
        state = self._custom_hazard_state(session)
        enriched_groups: list[object] = []
        seen_labels: set[str] = set()
        for item in state.get("affected_groups") or []:
            if not isinstance(item, dict):
                enriched_groups.append(item)
                continue
            parts = split_group_entry(item)
            for part in parts:
                group = dict(item) if len(parts) == 1 else {**item, **part, "reflection": ""}
                label = self._clean_affected_group_label(str(group.get("group") or ""))
                key = normalize(label)
                if not label or key in seen_labels:
                    continue
                seen_labels.add(key)
                if len(parts) > 1:
                    original_label = str(item.get("group") or "").strip()
                    group["reason"] = re.sub(
                        re.escape(original_label), label,
                        str(group.get("reason") or ""), flags=re.IGNORECASE,
                    )
                reason = str(group.get("reason") or "").strip()
                reflection = str(group.get("reflection") or "").strip()
                if not reflection or self._is_affected_population_placeholder(reflection):
                    group["reflection"] = await self._generate_affected_population_reflection(
                        session,
                        label,
                        "" if self._is_affected_population_placeholder(reason) else reason,
                    )
                enriched_groups.append(group)
        state["affected_groups"] = enriched_groups

    async def _generate_affected_population_reflection(
        self,
        session: ChatSession,
        group: str,
        reason: str,
    ) -> str:
        """Turn a validated impact reason into a concise, grounded review reflection."""
        fallback = self._affected_population_reflection_fallback(
            session,
            group,
            reason,
        )
        state = self._custom_hazard_state(session)
        mitigation_dg_review = session.phase in {
            "mitigation_additional_dg_review",
            "mitigation_additional_dg_reason",
        }
        payload = {
            "hazard": (
                session.selected_hazard or ""
                if mitigation_dg_review
                else self._custom_hazard_user_description(session)
            ),
            "affected_group": self._clean_affected_group_label(group),
            "validated_impact_reason": fallback,
            "confirmed_mechanism": "" if mitigation_dg_review else str(state.get("selected_mechanism") or "").strip(),
            "causal_linkage": "" if mitigation_dg_review else str(state.get("mechanism_causal_linkage") or "").strip(),
            "evidence_reflection": "" if mitigation_dg_review else str(state.get("evidence_reflection") or "").strip(),
            "supporting_policy": "" if mitigation_dg_review else str(
                state.get("supporting_policy_summary")
                or state.get("supporting_policy_details")
                or ""
            ).strip(),
            "required_output_schema": {"reflection": ""},
        }
        try:
            response = await ask_llm_chat(
                context=load_nested_prompt_file(
                    "llm/custom_hazard_population_reflection.txt"
                ),
                messages=[
                    {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}
                ],
                temperature=0.0,
                max_tokens=320,
            )
            if not is_llm_unavailable_response(response):
                parsed = parse_json_object(response) or {}
                reflection = re.sub(
                    r"\s+", " ", str(parsed.get("reflection") or "")
                ).strip()
                if reflection:
                    return reflection[:1200]
        except Exception:
            logger.exception("Affected-population reflection generation failed")
        return fallback

    def _format_population_profiles_for_final(
        self,
        profiles: list[dict[str, str]],
    ) -> str:
        rows = self._hazard_profile_table_rows(profiles)
        if not rows:
            return self._format_population_profiles_for_review(profiles)
        return self._hazard_profile_table_html(
            rows,
            show_admin_details=self._show_profile_admin_details(),
        )

    def _population_comparison_regions(self, session: ChatSession) -> list[Region]:
        if session.country_id is None:
            return []
        regions = self.db.scalars(
            select(Region)
            .where(Region.country_id == session.country_id)
            .order_by(Region.name)
        ).all()
        return [
            region
            for region in regions
            if str(region.id) != str(session.region_id)
            and normalize(str(region.name)) != normalize(str(session.region or ""))
        ]

    def _custom_hazard_population_region_comparison_step(
        self,
        session_id: str,
        session: ChatSession,
        *,
        error_reason: str = "",
    ) -> ChatResponse:
        regions = self._population_comparison_regions(session)
        if not regions:
            session.phase = ChatPhase.HAZARDS.value
            return ChatResponse(
                session_id=session_id,
                step=ChatPhase.HAZARDS.value,
                bot_message=markdown_to_html(
                    "No other regions are available for comparison within "
                    f"**{session.country or 'the selected country'}**."
                ),
                options=CUSTOM_HAZARD_FINAL_OPTIONS,
                session=session.summary(),
                error=True,
            )
        session.phase = ChatPhase.HAZARD_POPULATION_REGION_COMPARISON.value
        message = (
            f"## Compare regional affected population\n\n"
            f"Current region: **{session.region or 'Selected region'}**\n\n"
            f"Select another region in **{session.country or 'the selected country'}** "
            "to compare affected population percentages."
        )
        if error_reason:
            message = f"**{error_reason}**\n\n{message}"
        return ChatResponse(
            session_id=session_id,
            step=ChatPhase.HAZARD_POPULATION_REGION_COMPARISON.value,
            bot_message=markdown_to_html(message),
            options=option_list(regions),
            session=session.summary(),
            error=bool(error_reason),
        )

    async def _profiles_for_population_region_comparison(
        self,
        session: ChatSession,
        hazard: str,
        profiles: list[dict[str, str]],
        region: Region,
    ) -> list[dict[str, str]]:
        compared_profiles: list[dict[str, str]] = []
        for profile in profiles:
            updated = dict(profile)
            profile_name = str(profile.get("name") or profile.get("profile") or "").strip()
            prevalence = None
            if profile_name:
                updated["confirmed_predictor_category"] = profile_name
                try:
                    prevalence = await self.eurostat.get_prevalence(
                        profile_name,
                        country_code=str(session.country or ""),
                        nuts_code=str(region.name),
                        sector=str(session.sector or ""),
                        hazard=hazard,
                        confirmed_predictor_category=profile_name,
                    )
                except Exception:
                    logger.exception(
                        "Failed to fetch population analysis for comparison region"
                    )
            updated["regional_population_pct"] = (
                prevalence.get("population_pct") if prevalence is not None else None
            )
            updated["population_pct"] = updated["regional_population_pct"]
            updated["national_population_pct"] = (
                prevalence.get("national_population_pct") if prevalence is not None else None
            )
            updated["population_data_status"] = (
                "available"
                if prevalence is not None and prevalence.get("population_pct") is not None
                else "unavailable"
            )
            updated["population_source"] = (
                prevalence.get("source") if prevalence is not None else ""
            )
            if profile_name:
                updated["proposed_eurostat_dataset"] = (
                    prevalence.get("proposed_eurostat_dataset", "NA")
                    if prevalence is not None
                    else "NA"
                )
                updated["proposed_indicator_label"] = (
                    prevalence.get("proposed_indicator_label", profile_name)
                    if prevalence is not None
                    else profile_name
                )
            compared_profiles.append(updated)
        return compared_profiles

    async def _handle_custom_hazard_population_region_comparison(
        self,
        session_id: str,
        session: ChatSession,
        message: str,
    ) -> ChatResponse:
        regions = self._population_comparison_regions(session)
        selected_region = next(
            (
                region
                for region in regions
                if str(region.id) == str(message).strip()
                or normalize(str(region.name)) == normalize(message)
            ),
            None,
        )
        if selected_region is None:
            fuzzy_region = self._fuzzy_row_by_name(regions, message)
            if fuzzy_region is not None:
                selected_region = fuzzy_region
        if selected_region is None:
            return self._custom_hazard_population_region_comparison_step(
                session_id,
                session,
                error_reason="Please select one of the available comparison regions.",
            )

        hazard = str(session.accepted_custom_hazard or "").strip()
        profiles = self._stored_hazard_profiles(session, hazard)
        compared_profiles = await self._profiles_for_population_region_comparison(
            session,
            hazard,
            profiles,
            selected_region,
        )
        table = self._hazard_profile_region_comparison_table_html(
            profiles,
            compared_profiles,
            current_region=str(session.region or "Current region"),
            selected_region=str(selected_region.name),
            show_admin_details=self._show_profile_admin_details(),
        )
        session.phase = ChatPhase.HAZARDS.value
        return ChatResponse(
            session_id=session_id,
            step="hazard_population_region_comparison_result",
            bot_message=markdown_to_html(
                "## Regional affected population comparison\n\n"
                f"{table}\n\n"
                "Choose **Compare regional population** to compare another region."
            ),
            options=CUSTOM_HAZARD_FINAL_OPTIONS,
            session=session.summary(),
            error=False,
        )

    def _record_target_population_answer(
        self,
        session_id: str,
        session: ChatSession,
        question: dict[str, object],
        selected_labels: list[str],
    ) -> None:
        if session.target_population_answers is None:
            session.target_population_answers = []
        answer_text = ", ".join(selected_labels)
        question_id = str(question["id"])
        session.target_population_answers = [
            answer
            for answer in session.target_population_answers
            if str(answer.get("question_id") or "") != question_id
        ]
        session.target_population_answers.append(
            {
                "question_id": question_id,
                "question": str(question["question"]),
                "answer": answer_text,
                "selected": list(selected_labels),
            }
        )
        hazard_id = session.accepted_custom_hazard_record_id or session.selected_hazard_record_id
        custom_hazard_id = session.accepted_custom_hazard_id
        if custom_hazard_id is None and (session.accepted_custom_hazard or session.selected_hazard):
            custom_hazard_id = self._custom_hazard_id_for_context(
                session,
                session.accepted_custom_hazard or session.selected_hazard or "",
            )
        if hazard_id is not None or custom_hazard_id is not None:
            filters = [
                UserQuestionResponse.question_id == question_id,
                UserQuestionResponse.category == "target_population",
            ]
            if custom_hazard_id is not None:
                filters.append(UserQuestionResponse.custom_hazard_id == custom_hazard_id)
            else:
                filters.append(UserQuestionResponse.user_hazard_id == hazard_id)
            self.db.execute(delete(UserQuestionResponse).where(*filters))
            self.db.commit()
        for selected in selected_labels:
            question_option_id = self.db.scalar(
                select(QuestionOption.id).where(
                    QuestionOption.question_id == question_id,
                    QuestionOption.option == selected,
                )
            )
            self._store_question_response(
                session_id,
                session,
                question_id=question_id,
                category="target_population",
                response_text=selected,
                question_option_id=question_option_id,
                hazard_id=hazard_id,
                custom_hazard_id=custom_hazard_id,
            )
        self._record_activity(
            session_id,
            session,
            "target_population_question_answered",
            f"{question['question']} -> {answer_text}",
        )

    def _custom_hazard_summary_review_response(
        self,
        session_id: str,
        session: ChatSession,
        *,
        error_reason: str | None = None,
    ) -> ChatResponse:
        transition_custom_hazard(session, ChatPhase.CUSTOM_HAZARD_SUMMARY_REVIEW)
        state = self._custom_hazard_state(session)
        state["summary_confirmed"] = False
        summary = str(session.accepted_custom_hazard_summary or "").strip()
        message = render_message(
            "hazard_summary_review.md",
            hazard=session.accepted_custom_hazard or "New hazard",
            generated_title=session.generated_custom_hazard_title or "",
            summary=summary,
            error_reason=error_reason or "",
        )
        return self._custom_hazard_response(
            session_id=session_id,
            session=session,
            step="custom_hazard_summary_review",
            bot_message=message,
            options=CUSTOM_HAZARD_SUMMARY_REVIEW_OPTIONS,
            input_mode="textarea",
            error=bool(error_reason),
        )

    async def _custom_hazard_summary_review_step(
        self,
        session_id: str,
        session: ChatSession,
    ) -> ChatResponse:
        original_hazard = session.accepted_custom_hazard or "New hazard"
        generated_title = await self._ensure_custom_hazard_generated_title(
            session,
            original_hazard,
        )
        await self._ensure_custom_hazard_summary(
            session,
            original_hazard,
            generated_title,
        )
        return self._custom_hazard_summary_review_response(session_id, session)

    def _custom_hazard_summary_review_step_sync(
        self,
        session_id: str,
        session: ChatSession,
    ) -> ChatResponse:
        original_hazard = session.accepted_custom_hazard or "New hazard"
        generated_title = str(
            session.generated_custom_hazard_title or original_hazard
        ).strip()
        session.generated_custom_hazard_title = generated_title
        if not str(session.accepted_custom_hazard_summary or "").strip():
            state = self._custom_hazard_state(session)
            groups = [
                {
                    "group": str(group.get("group") or group.get("name") or "").strip(),
                    "reason": str(group.get("reason") or "").strip(),
                }
                for group in (
                    state.get("confirmed_affected_groups")
                    or state.get("affected_groups")
                    or []
                )
                if isinstance(group, dict)
            ]
            session.accepted_custom_hazard_summary = self._custom_hazard_summary_fallback(
                session,
                original_hazard,
                generated_title,
                [
                    item
                    for item in state.get("clarifications") or []
                    if isinstance(item, dict)
                ],
                groups,
            )
            state["generated_summary"] = session.accepted_custom_hazard_summary
        return self._custom_hazard_summary_review_response(session_id, session)

    async def _handle_custom_hazard_summary_review(
        self,
        session_id: str,
        session: ChatSession,
        message: str,
    ) -> ChatResponse:
        exact_label = exact_option_label(message, CUSTOM_HAZARD_SUMMARY_REVIEW_OPTIONS)
        action = normalize(exact_label or "")
        state = self._custom_hazard_state(session)

        revision_mode = str(state.get("summary_review_revision_mode") or "")
        if revision_mode == "title" and not exact_label:
            title = self._limit_custom_hazard_generated_title(message.strip())
            if not title:
                return self._custom_hazard_summary_review_response(
                    session_id, session,
                    error_reason="Enter a concise title for this hazard.",
                )
            state["summary_review_revision_mode"] = ""
            session.generated_custom_hazard_title = title
            state["generated_title"] = title
            session.accepted_custom_hazard_summary = ""
            state["generated_summary"] = ""
            summary = await self._generate_custom_hazard_summary(
                session, session.accepted_custom_hazard or "New hazard", title
            )
            session.accepted_custom_hazard_summary = summary
            state["generated_summary"] = summary
            state["summary_confirmed"] = False
            return self._custom_hazard_summary_review_response(session_id, session)
        if revision_mode == "title":
            state["summary_review_revision_mode"] = ""

        if revision_mode == "summary" and not exact_label:
            state["summary_review_revision_mode"] = ""
            action = ""

        if action in {normalize("Confirm and save"), normalize("Continue")}:
            if not str(session.accepted_custom_hazard_summary or "").strip():
                return self._custom_hazard_summary_review_response(
                    session_id,
                    session,
                    error_reason="A summary must be generated before it can be confirmed.",
                )
            state["summary_confirmed"] = True
            return await self._custom_hazard_added_step(session_id, session)

        if action == normalize("Back to affected groups"):
            session.accepted_custom_hazard_summary = None
            state["generated_summary"] = ""
            state["summary_confirmed"] = False
            transition_custom_hazard(session, ChatPhase.CUSTOM_HAZARD_GROUP_REVIEW)
            return self._custom_hazard_population_review_step(session_id, session)

        revision_request = message.strip()
        if action == normalize("Revise title"):
            state["summary_review_revision_mode"] = "title"
            return self._custom_hazard_summary_review_response(
                session_id, session,
                error_reason="Enter the revised hazard title in the text area, then submit it.",
            )
        if action == normalize("Revise summary"):
            state["summary_review_revision_mode"] = "summary"
            return self._custom_hazard_summary_review_response(
                session_id, session,
                error_reason="Enter summary revision instructions or the wording you prefer.",
            )
        if not revision_request:
            return self._custom_hazard_summary_review_response(
                session_id, session,
                error_reason="Enter your revised summary or instructions, or choose Confirm and save.",
            )
        if action in {normalize("Regenerate summary"), normalize("Regenerate")}:
            revision_request = (
                "Write a fresh alternative using different concise wording while preserving "
                "all validated facts."
            )
        if not revision_request:
            return self._custom_hazard_summary_review_response(
                session_id,
                session,
                error_reason=(
                    "Enter instructions or context for revising the summary, or choose Continue."
                ),
            )

        original_hazard = session.accepted_custom_hazard or "New hazard"
        generated_title = await self._ensure_custom_hazard_generated_title(
            session,
            original_hazard,
        )
        current_summary = str(session.accepted_custom_hazard_summary or "").strip()
        revised_summary = await self._revise_custom_hazard_summary(
            session,
            original_hazard,
            generated_title,
            current_summary,
            revision_request,
        )
        if not revised_summary:
            return self._custom_hazard_summary_review_response(
                session_id,
                session,
                error_reason=(
                    "I could not revise the summary right now. The current summary has been "
                    "kept; please try again or choose Continue."
                ),
            )

        session.accepted_custom_hazard_summary = revised_summary
        state["generated_summary"] = revised_summary
        state["summary_confirmed"] = False
        history = list(state.get("summary_revision_history") or [])
        history.append({"request": revision_request, "summary": revised_summary})
        state["summary_revision_history"] = history
        return self._custom_hazard_summary_review_response(session_id, session)

    def _prepare_custom_hazard_added_profiles(
        self, session_id: str, session: ChatSession
    ) -> str:
        transition_custom_hazard(session, ChatPhase.HAZARDS)
        accepted_hazard = session.accepted_custom_hazard or "New hazard"
        if not self._stored_hazard_profiles(session, accepted_hazard):
            self._set_custom_hazard_profiles_from_target_population(session)
        stored_profiles = self._stored_hazard_profiles(session, accepted_hazard)
        profile_items = stored_profiles or [
            {"name": profile, "profile": profile}
            for profile in (session.socio_demographic_profiles or [])
        ]
        profile_items = self._attach_target_population_matches_to_profiles(
            [
                dict(profile)
                if isinstance(profile, dict)
                else {"name": str(profile), "profile": str(profile)}
                for profile in profile_items
            ]
        )
        hazard_record_id = (
            session.accepted_custom_hazard_record_id or session.selected_hazard_record_id
        )
        custom_hazard_id = session.accepted_custom_hazard_id
        shared_hazard = self._ensure_custom_hazard(
            session,
            accepted_hazard,
            reason=session.accepted_custom_hazard_reason,
            evidence=session.accepted_custom_hazard_evidence,
            summary=session.accepted_custom_hazard_summary,
        )
        if shared_hazard is not None:
            custom_hazard_id = shared_hazard.id
        elif custom_hazard_id is None:
            custom_hazard_id = self._custom_hazard_id_for_context(
                session,
                accepted_hazard,
            )
        session.accepted_custom_hazard_id = custom_hazard_id
        if custom_hazard_id is not None:
            self._promote_temporary_policy_references(
                session,
                custom_hazard_id,
            )
        if accepted_hazard and not any(
            normalize(item) == normalize(accepted_hazard)
            for item in (session.custom_hazards or [])
        ):
            if session.custom_hazards is None:
                session.custom_hazards = []
            session.custom_hazards.append(accepted_hazard)
        if session.custom_hazard_evidence_statuses is None:
            session.custom_hazard_evidence_statuses = {}
        session.custom_hazard_evidence_statuses[normalize(accepted_hazard)] = (
            evidence_is_provided(session.accepted_custom_hazard_evidence)
        )
        if session.custom_hazard_evidence is None:
            session.custom_hazard_evidence = {}
        if evidence_is_provided(session.accepted_custom_hazard_evidence):
            session.custom_hazard_evidence[normalize(accepted_hazard)] = str(
                session.accepted_custom_hazard_evidence
            )
        else:
            session.custom_hazard_evidence.pop(normalize(accepted_hazard), None)
        if session.custom_hazard_summaries is None:
            session.custom_hazard_summaries = {}
        if str(session.accepted_custom_hazard_summary or "").strip():
            session.custom_hazard_summaries[normalize(accepted_hazard)] = str(
                session.accepted_custom_hazard_summary
            ).strip()
        else:
            session.custom_hazard_summaries.pop(normalize(accepted_hazard), None)
        self._record_activity(session_id, session, "custom_hazard_added", accepted_hazard)
        if session.accepted_custom_hazard_evidence not in {None, "", "Not provided"}:
            self._promote_temporary_evidence(
                session,
                target_scope=VALIDATED_EVIDENCE_SCOPE,
                provenance="validated_user_evidence",
            )
        if hazard_record_id is not None:
            self._clear_target_population_profiles(hazard_record_id)
        for profile in profile_items:
            profile_payload = (
                dict(profile)
                if isinstance(profile, dict)
                else {"name": str(profile), "profile": str(profile)}
            )
            profile_source = str(profile_payload.get("source") or "custom_hazard_extraction").strip()
            profile_payload["source"] = profile_source[:40] or "custom_hazard_extraction"
            self._store_custom_hazard_profile(custom_hazard_id, profile_payload)
            if hazard_record_id is not None:
                self._store_socio_demographic(
                    session,
                    str(profile_payload.get("name") or profile_payload.get("profile") or ""),
                    user_hazard_id=hazard_record_id,
                    source=profile_source[:40] or "custom_hazard_extraction",
                    variable_name=str(profile_payload.get("variable_name") or "") or None,
                    explanation=str(profile_payload.get("explanation") or "") or None,
                    statistical_basis=str(profile_payload.get("statistical_basis") or "") or None,
                    metadata=profile_payload,
                )
        return accepted_hazard

    @staticmethod
    def _ensure_custom_hazard_summary_visible(message: str, summary: str) -> str:
        """Keep required output visible when a DB prompt predates this field."""
        summary = str(summary or "").strip()
        if not summary or re.search(
            r"<strong>\s*Summary\s*:</strong>", message, flags=re.IGNORECASE
        ):
            return message

        summary_html = (
            '<p><strong>Summary:</strong> '
            f"{html.escape(summary)}</p>"
        )
        for marker in (
            r"(?=<p><strong>\s*Reason\s*:</strong>)",
            r"(?=<h[1-6][^>]*>\s*Affected Population Groups\s*</h[1-6]>)",
        ):
            updated = re.sub(
                marker,
                summary_html,
                message,
                count=1,
                flags=re.IGNORECASE,
            )
            if updated != message:
                return updated
        return f"{message}{summary_html}"

    def _custom_hazard_added_step_sync(self, session_id: str, session: ChatSession) -> ChatResponse:
        if not str(session.accepted_custom_hazard_summary or "").strip():
            hazard = session.accepted_custom_hazard or "New hazard"
            state = session.custom_hazard if isinstance(session.custom_hazard, dict) else {}
            clarifications = [
                item
                for item in state.get("clarifications") or []
                if isinstance(item, dict)
            ]
            groups = [
                {
                    "group": str(profile.get("name") or profile.get("profile") or "").strip(),
                    "reason": str(profile.get("explanation") or "").strip(),
                }
                for profile in self._stored_hazard_profiles(session, hazard)
                if isinstance(profile, dict)
            ]
            session.accepted_custom_hazard_summary = self._custom_hazard_summary_fallback(
                session,
                hazard,
                session.generated_custom_hazard_title or hazard,
                clarifications,
                groups,
            )
        accepted_hazard = self._prepare_custom_hazard_added_profiles(session_id, session)
        added_message = render_message(
            "hazard_added.md",
            hazard=session.generated_custom_hazard_title or accepted_hazard,
            original_hazard=accepted_hazard,
            summary=session.accepted_custom_hazard_summary or "",
            reason=session.accepted_custom_hazard_reason or "Not provided",
            evidence=evidence_for_display(session.accepted_custom_hazard_evidence),
            affected_population_groups=self._format_population_profiles_for_final(
                self._stored_hazard_profiles(session, accepted_hazard)
            ),
            visibility_notice=self._crowd_sourcing_visibility_notice(
                session,
                "saved_hazard",
            ),
        )
        added_message = self._ensure_custom_hazard_summary_visible(
            added_message,
            session.accepted_custom_hazard_summary or "",
        )
        return ChatResponse(
            session_id=session_id,
            step="hazards",
            bot_message=added_message,
            options=CUSTOM_HAZARD_FINAL_OPTIONS,
            session=session.summary(),
            error=False,
        )

    async def _custom_hazard_added_step(
        self, session_id: str, session: ChatSession
    ) -> ChatResponse:
        original_hazard = session.accepted_custom_hazard or "New hazard"
        generated_hazard = await self._ensure_custom_hazard_generated_title(
            session,
            original_hazard,
        )
        await self._ensure_custom_hazard_summary(
            session,
            original_hazard,
            generated_hazard,
        )
        accepted_hazard = self._prepare_custom_hazard_added_profiles(session_id, session)
        profiles = self._stored_hazard_profiles(session, accepted_hazard)
        enriched_profiles = await self._additional_profiles_with_population_context(
            session,
            accepted_hazard,
            profiles,
        )
        if enriched_profiles:
            if session.hazard_profiles is None:
                session.hazard_profiles = {}
            session.hazard_profiles[accepted_hazard] = enriched_profiles
        added_message = render_message(
            "hazard_added.md",
            hazard=generated_hazard or accepted_hazard,
            original_hazard=accepted_hazard,
            summary=session.accepted_custom_hazard_summary or "",
            reason=session.accepted_custom_hazard_reason or "Not provided",
            evidence=evidence_for_display(session.accepted_custom_hazard_evidence),
            affected_population_groups=self._format_population_profiles_for_final(
                self._stored_hazard_profiles(session, accepted_hazard)
            ),
            visibility_notice=self._crowd_sourcing_visibility_notice(
                session,
                "saved_hazard",
            ),
        )
        added_message = self._ensure_custom_hazard_summary_visible(
            added_message,
            session.accepted_custom_hazard_summary or "",
        )
        response = ChatResponse(
            session_id=session_id,
            step="hazards",
            bot_message=added_message,
            options=CUSTOM_HAZARD_FINAL_OPTIONS,
            session=session.summary(),
            error=False,
        )
        if isinstance(session.custom_hazard, dict):
            response.validation_details = custom_hazard_validation_details(session.custom_hazard)
            response.custom_hazard = frontend_custom_hazard_payload(session.custom_hazard)
            response.custom_hazard_grounding_status = build_custom_hazard_grounding_status(
                session.custom_hazard
            )
        return response

    def _clear_target_population_profiles(self, hazard_id: str | None) -> None:
        if hazard_id is None:
            return
        try:
            self.db.execute(
                delete(UserHazardSocioDemographic).where(
                    UserHazardSocioDemographic.user_hazard_id == hazard_id,
                    UserHazardSocioDemographic.source == "target_population",
                )
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            logger.exception("Failed to clear prior target-population profiles")
