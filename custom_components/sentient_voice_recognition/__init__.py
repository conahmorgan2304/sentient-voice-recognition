"""Home Assistant integration for local speaker identification."""

from homeassistant.components import frontend
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ConfigEntryError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
import voluptuous as vol
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.service import async_register_admin_service

from .const import CONF_ADAPT, CONF_ENGINE_INSTALL, CONF_THRESHOLD, CONF_TOKEN, DEFAULT_THRESHOLD, DOMAIN, RECORDER_PATH
from .recorder import async_register_recorder, async_setup_recorder
from .recognition import EngineClient, engine_url
from .runtime import ProfileError, Runtime, profile_store
from .satellite import WINDOW_SECONDS
from .speaker_context import SPEAKER_FOR_TURN, speaker_for_turn

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type VoiceRecognitionEntry = ConfigEntry[Runtime]
PLATFORMS = (Platform.STT, Platform.CONVERSATION)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the recorder and the optional local speaker lookup."""
    await async_setup_recorder(hass)
    hass.data[SPEAKER_FOR_TURN] = speaker_for_turn

    def runtime() -> Runtime:
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            return entry.runtime_data
        raise ServiceValidationError("Sentient Voice Recognition isn't running.")

    async def start_enrolment(call: ServiceCall) -> dict:
        if not call.data["consent"]:
            raise ServiceValidationError("Confirm that the person agreed to enrol their voice.")
        try:
            sentence = runtime().start_satellite_enrollment(call.data["name"], call.data["satellite_id"])
        except ProfileError as err:
            raise ServiceValidationError(f"Can't start recording: {err.args[0].replace('_', ' ')}") from err
        return {"sentence": sentence, "minutes": WINDOW_SECONDS // 60}

    async def cancel_enrolment(call: ServiceCall) -> None:
        runtime().cancel_satellite_enrollment()

    async def status(call: ServiceCall) -> dict:
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            try:
                await entry.runtime_data.engine.async_check()
                engine = True
            except Exception:  # any fault means the engine can't be used right now
                engine = False
            return {"engine": engine, "profiles": entry.runtime_data.distinctness(),
                    "threshold": entry.options.get(CONF_THRESHOLD, DEFAULT_THRESHOLD)}
        raise ServiceValidationError("Sentient Voice Recognition isn't running.")

    async def set_threshold(call: ServiceCall) -> None:
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_THRESHOLD: call.data["value"]})
            return
        raise ServiceValidationError("Sentient Voice Recognition isn't running.")

    async def delete_speaker(call: ServiceCall) -> None:
        try:
            await runtime().async_delete(call.data["speaker_id"])
        except ProfileError as err:
            raise ServiceValidationError(f"Can't delete that voice: {err.args[0].replace('_', ' ')}") from err

    async_register_admin_service(
        hass, DOMAIN, "delete_speaker", delete_speaker, schema=vol.Schema({vol.Required("speaker_id"): cv.string}))
    async_register_admin_service(hass, DOMAIN, "status", status, schema=vol.Schema({}), supports_response=SupportsResponse.ONLY)
    async_register_admin_service(
        hass, DOMAIN, "set_match_threshold", set_threshold,
        schema=vol.Schema({vol.Required("value"): vol.All(vol.Coerce(float), vol.Range(min=0.5, max=0.9))}))
    async_register_admin_service(
        hass, DOMAIN, "start_speaker_enrolment", start_enrolment,
        schema=vol.Schema({
            vol.Required("name"): cv.string,
            vol.Required("satellite_id"): cv.entity_id,
            vol.Required("consent"): bool,
        }), supports_response=SupportsResponse.ONLY)
    async_register_admin_service(hass, DOMAIN, "cancel_speaker_enrolment", cancel_enrolment, schema=vol.Schema({}))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: VoiceRecognitionEntry) -> bool:
    """Load profiles and register the two optional Assist adapters."""
    engine = EngineClient(
        hass, entry.options[CONF_TOKEN], engine_url(entry.options.get(CONF_ENGINE_INSTALL))
    )
    runtime = Runtime(hass, entry.entry_id, engine)
    runtime.adaptive = bool(entry.options.get(CONF_ADAPT))
    try:
        await runtime.async_load()
    except (OSError, ValueError, KeyError, TypeError) as err:
        raise ConfigEntryError("Stored voice profiles could not be loaded") from err

    entry.runtime_data = runtime
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    await async_register_recorder(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: VoiceRecognitionEntry) -> bool:
    """Unload both adapters."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.async_close()
    frontend.async_remove_panel(hass, RECORDER_PATH)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: VoiceRecognitionEntry) -> None:
    """Delete stored voice profiles when the integration is removed."""
    await profile_store(hass, entry.entry_id).async_remove()
