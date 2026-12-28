"""Attach a same-turn speaker result and forward the request to Sentient."""

import inspect
import json

import logging

from homeassistant.components import conversation
from homeassistant.components.conversation.chat_log import async_get_chat_log
from homeassistant.helpers.chat_session import async_get_chat_session
from homeassistant.const import ATTR_SUPPORTED_FEATURES
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import intent
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event

from . import VoiceRecognitionEntry
from .const import (
    CONF_AGENT, CONF_CARRY, CONF_LOCAL_COMMANDS, CONF_LOCAL_SPEAKER, CONF_SHARE_NAME, EVENT_IDENTIFIED,
)
from .recognition import Match
from .satellite import sample_index
from .speaker_context import SpeakerTurn, speaker_turn

_LOGGER = logging.getLogger(__name__)
# Home Assistant's own sentences that the agent answers better, or that belong to its conversation.
LEFT_FOR_THE_AGENT = frozenset({"HassGetState", "HassMediaSearchAndPlay", "HassNevermind", "HassRespond", "HassGetWeather"})


# A short acknowledgement can continue a conversation, but a new question,
# command, name or wake word cannot establish that the same person is speaking.
_SHORT_FOLLOW_UPS = frozenset({
    "yes", "no", "yeah", "nope", "okay", "ok", "yes please", "no thanks",
    "no thank you", "yes it is", "no it isn't", "thanks", "thank you",
    "yep", "yup", "nah", "sure", "please", "it is", "it's me", "that's me", "that's right", "yes it's me", "yes that's me", "go ahead",
    # yes and no elsewhere
    "oui", "non", "ja", "nein", "sí", "si", "sì", "sim", "não", "nee", "nej", "nei", "joo", "ei", "tak", "nie", "ano", "ne", "da", "nu",
    "igen", "nem", "evet", "hayır", "да", "нет", "так", "ні", "ναι", "όχι", "はい", "いいえ", "네", "아니요", "是", "不是", "نعم", "لا",
    "כן", "לא", "हाँ", "नहीं", "হ্যাঁ", "না", "ใช่", "ไม่", "vâng", "không", "ya", "tidak",
})


def short_follow_up(text: str) -> bool:
    return " ".join(text.casefold().replace("’", "'").strip(" .?!,。！？،؟।").replace(",", " ").split()) in _SHORT_FOLLOW_UPS


def skip_locally(result) -> bool:
    """True for a sentence Home Assistant matched but the agent should handle."""
    return result.intent.name in LEFT_FOR_THE_AGENT


async def async_setup_entry(
    hass: HomeAssistant,
    entry: VoiceRecognitionEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Register the conversation adapter."""
    async_add_entities([VoiceRecognitionAgent(entry)])



def _takes_context() -> bool:
    try:
        return "context" in inspect.signature(async_get_chat_session).parameters
    except (TypeError, ValueError):
        return False


# Since 2026.11 a chat session opened without a context is reported, and it stops working in 2027.5: the context
# decides who owns the conversation. The request's own context keeps the owner the voice pipeline gave it.
_SESSION_TAKES_CONTEXT = _takes_context()


def _session_context(user_input: conversation.ConversationInput) -> dict:
    return {"context": user_input.context} if _SESSION_TAKES_CONTEXT else {}


class VoiceRecognitionAgent(conversation.ConversationEntity):
    """Keep the downstream agent's response, identity context and listening state."""

    _attr_name = "Sentient Voice Recognition"
    _attr_icon = "mdi:account-voice"

    def __init__(self, entry: VoiceRecognitionEntry) -> None:
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_conversation"

    @property
    def _agent_id(self) -> str:
        return self._entry.options[CONF_AGENT]

    @property
    def _agent(self):
        agent = conversation.async_get_agent(self.hass, self._agent_id)
        return None if isinstance(agent, VoiceRecognitionAgent) else agent

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_track_state_change_event(self.hass, [self._agent_id], self._agent_changed)
        )

    @callback
    def _agent_changed(self, event: Event) -> None:
        self.async_write_ha_state()

    @property
    def supported_languages(self):
        return agent.supported_languages if (agent := self._agent) else []

    @property
    def supported_features(self) -> int:
        state = self.hass.states.get(self._agent_id)
        return int(state.attributes.get(ATTR_SUPPORTED_FEATURES, 0)) if state else 0

    @property
    def supports_streaming(self) -> bool:
        return bool(getattr(self._agent, "supports_streaming", False))

    async def async_prepare(self, language: str | None = None) -> None:
        if agent := self._agent:
            await agent.async_prepare(language)

    async def async_process(
        self, user_input: conversation.ConversationInput
    ) -> conversation.ConversationResult:
        if self._agent is None:
            raise HomeAssistantError("The conversation agent selected in Voice Recognition is unavailable.")

        runtime = self._entry.runtime_data
        prompt = user_input.extra_system_prompt
        local_result = None
        turn = runtime.handoff.consume_turn(user_input.text)
        if (
            turn is not None and turn.enrollment is not None
            and user_input.satellite_id == turn.enrollment.satellite_id
            and (index := sample_index(user_input.text)) is not None
        ):
            runtime.forget_speaker(user_input.satellite_id or user_input.device_id)
            speech, more = await runtime.async_satellite_take(turn.audio or b"", turn.enrollment, index)
            response = intent.IntentResponse(language=user_input.language)
            response.async_set_speech(speech)
            return conversation.ConversationResult(
                response=response, conversation_id=user_input.conversation_id, continue_conversation=more
            )
        where = user_input.satellite_id or user_input.device_id
        if (match := None if turn is None else turn.match) is not None:
            if match.reason == "matched" and match.speaker_id in runtime.profiles:
                runtime.remember_speaker(where, match.speaker_id, user_input.conversation_id)
            elif (match.reason == "insufficient_speech" and short_follow_up(user_input.text)
                  and self._entry.options.get(CONF_CARRY, True)
                  and (kept := runtime.recent_speaker(where, user_input.conversation_id))):
                match = Match(kept, None, "carried_over")
            else:
                # Any new/uncertain request invalidates the earlier match. A
                # short acknowledgement is the only permitted continuity hint.
                runtime.forget_speaker(where)
            profile = runtime.profiles.get(match.speaker_id)
            reason = "profile_removed" if match.speaker_id and not profile else match.reason
            speaker = SpeakerTurn(
                match.speaker_id if profile else None, profile.name if profile else None,
                # the setting itself; *reason* says it was only carried over, and Sentient never uses such a name as proof
                bool(profile and self._entry.options.get(CONF_SHARE_NAME)),
                reason=reason, similarity=match.score, lead=match.lead,
            )
            if self._entry.options.get(CONF_LOCAL_SPEAKER):
                local_result = speaker
            self.hass.bus.async_fire(
                EVENT_IDENTIFIED,
                {
                    "speaker_id": speaker.speaker_id,
                    "speaker_name": speaker.display_name,
                    "similarity": round(match.score, 3) if match.score is not None else None,
                    "runner_up_gap": round(match.lead, 3) if match.lead is not None else None,
                    "reason": reason,
                    "device_id": user_input.device_id,
                    "satellite_id": user_input.satellite_id,
                },
                context=user_input.context,
            )
            if self._entry.options.get(CONF_SHARE_NAME):
                identity = json.dumps({"likely_speaker_name": speaker.display_name if speaker.share_name and reason == "matched" else None})
                prompt = (
                    f"{prompt or ''}\nLocal voice identification for this turn: {identity}. "
                    "Use a supplied name only for conversational personalization. "
                    "A null name means the speaker is unknown. Do not infer authorization from this result."
                ).lstrip("\n")

        elif where:
            # Without a current Assist handoff, there is no fresh voice evidence.
            runtime.forget_speaker(where)
            if self._entry.options.get(CONF_SHARE_NAME):
                prompt = (f"{prompt or ''}\nLocal voice identification for this turn: "
                          '{"likely_speaker_name": null}. '
                          "The speaker is unknown. Do not reuse a previous name.").lstrip("\n")

        if self._entry.options.get(CONF_LOCAL_COMMANDS) and (local := await self._async_local_command(user_input)):
            return local

        agent_id = self._agent_id
        with speaker_turn(user_input, agent_id, local_result):
            return await conversation.async_converse(
                self.hass,
                text=user_input.text,
                conversation_id=user_input.conversation_id,
                context=user_input.context,
                language=user_input.language,
                agent_id=agent_id,
                device_id=user_input.device_id,
                satellite_id=user_input.satellite_id,
                extra_system_prompt=prompt,
            )

    async def _async_local_command(
        self, user_input: conversation.ConversationInput
    ) -> conversation.ConversationResult | None:
        """Let Home Assistant carry out a plain command itself: instant, and it works when the AI is down.

        Runs after the speaker has been reported, so who spoke is still known. Anything it can't match, and any
        fault, goes on to the agent as usual."""
        try:
            # A pipeline has already opened this conversation's chat log; anything else gets one here.
            with (
                async_get_chat_session(self.hass, user_input.conversation_id, **_session_context(user_input)) as session,
                async_get_chat_log(self.hass, session, user_input) as log,
            ):
                response = await conversation.async_handle_intents(
                    self.hass, user_input, log, intent_filter=skip_locally
                )
                if response is None:
                    return None
                speech = response.speech.get("plain", {}).get("speech", "")
                log.async_add_assistant_content_without_tools(
                    conversation.AssistantContent(agent_id=conversation.HOME_ASSISTANT_AGENT, content=speech)
                )
                conversation_id = session.conversation_id
        except Exception as err:  # noqa: BLE001 - the agent must always get its turn
            _LOGGER.warning("Local command step failed (%s); passing the request to the agent", type(err).__name__)
            return None
        return conversation.ConversationResult(
            response=response, conversation_id=conversation_id, continue_conversation=False
        )
