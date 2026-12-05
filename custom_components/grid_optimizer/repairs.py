"""Guide users through reconfiguration of an invalid Nord Pool source."""

from collections.abc import Mapping
from enum import StrEnum

from homeassistant.components.repairs import FlowType, RepairsFlow, RepairsFlowResult
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import UnknownStep
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN

_ISSUE_PREFIX = "nordpool_source_"


class NordPoolSourceStatus(StrEnum):
    """Validity of the saved source, independent of service availability."""

    VALID = "valid"
    ENTRY_MISSING = "entry_missing"
    ENTRY_DISABLED = "entry_disabled"
    AREA_INVALID = "area_invalid"


_ISSUE_TRANSLATIONS = {
    NordPoolSourceStatus.ENTRY_MISSING: "nordpool_entry_missing",
    NordPoolSourceStatus.ENTRY_DISABLED: "nordpool_entry_disabled",
    NordPoolSourceStatus.AREA_INVALID: "nordpool_area_invalid",
}


@callback
def async_nordpool_source_status(
    hass: HomeAssistant, settings: Mapping[str, object]
) -> NordPoolSourceStatus:
    """Check the selected entry and area without fetching any data."""
    source_id = settings.get("nordpool_entry")
    source = (
        hass.config_entries.async_get_entry(source_id)
        if isinstance(source_id, str)
        else None
    )
    if source is None or source.domain != "nordpool":
        return NordPoolSourceStatus.ENTRY_MISSING
    if source.disabled_by is not None:
        return NordPoolSourceStatus.ENTRY_DISABLED
    area: object = settings.get("area")
    source_areas: object = source.data.get("areas")
    if (
        not isinstance(area, str)
        or not area
        or not isinstance(source_areas, (list, tuple))
        or area not in source_areas
    ):
        return NordPoolSourceStatus.AREA_INVALID
    return NordPoolSourceStatus.VALID


@callback
def async_sync_nordpool_issue(
    hass: HomeAssistant, entry: ConfigEntry
) -> NordPoolSourceStatus:
    """Raise or clear this entry's repair based only on durable configuration."""
    status = async_nordpool_source_status(hass, {**entry.data, **entry.options})
    issue_id = f"{_ISSUE_PREFIX}{entry.entry_id}"
    if status is NordPoolSourceStatus.VALID:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
    else:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            config_entry_id=entry.entry_id,
            is_fixable=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key=_ISSUE_TRANSLATIONS[status],
        )
    return status


class _NordPoolSourceRepairFlow(RepairsFlow):
    """Open reconfiguration for the affected Grid Optimizer entry."""

    def __init__(self, entry_id: str | None) -> None:
        """Remember which entry to reconfigure."""
        self._entry_id = entry_id

    async def async_step_init(
        self, user_input: dict[str, object] | None = None
    ) -> RepairsFlowResult:
        """Offer to reconfigure the selected Nord Pool entry or area."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, object] | None = None
    ) -> RepairsFlowResult:
        """Hand off to reconfigure without marking the issue fixed yet."""
        entry = (
            self.hass.config_entries.async_get_entry(self._entry_id)
            if self._entry_id is not None
            else None
        )
        if entry is None or entry.domain != DOMAIN or entry.disabled_by is not None:
            return self.async_abort(reason="entry_unavailable")
        if user_input is None:
            return self.async_show_form(step_id="confirm")

        active_flow = next(
            iter(entry.async_get_active_flows(self.hass, {SOURCE_RECONFIGURE})), None
        )
        if active_flow is None:
            active_flow = await self.hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
            )
        return self.async_abort(
            reason="reconfigure_started",
            next_flow=(FlowType.CONFIG_FLOW, active_flow["flow_id"]),
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    """Provide the fix flow for this integration's Nord Pool source repair."""
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    if issue is None or not issue_id.startswith(_ISSUE_PREFIX):
        raise UnknownStep("Unknown Grid Optimizer repair")
    return _NordPoolSourceRepairFlow(issue.config_entry_id)
