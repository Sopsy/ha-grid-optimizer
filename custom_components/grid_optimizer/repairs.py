"""Report an unusable Nord Pool source and guide users to another price area."""

from enum import StrEnum

from homeassistant.components.repairs import FlowType, RepairsFlow, RepairsFlowResult
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN
from .market import async_nordpool_areas

_ISSUE_PREFIX = "nordpool_source_"


class NordPoolSourceStatus(StrEnum):
    """Whether Nord Pool supplies the saved area, independent of its availability."""

    VALID = "valid"
    ENTRY_MISSING = "entry_missing"  # Nord Pool is not set up or is disabled.
    AREA_INVALID = "area_invalid"


@callback
def async_nordpool_source_status(
    hass: HomeAssistant, area: str
) -> NordPoolSourceStatus:
    """Check the saved price area against Nord Pool without fetching any data."""
    areas = async_nordpool_areas(hass)
    if area in areas:
        return NordPoolSourceStatus.VALID
    if areas:
        return NordPoolSourceStatus.AREA_INVALID
    return NordPoolSourceStatus.ENTRY_MISSING


@callback
def async_sync_nordpool_issue(
    hass: HomeAssistant, entry: ConfigEntry
) -> NordPoolSourceStatus:
    """Raise or clear this entry's repair based only on durable configuration."""
    status = async_nordpool_source_status(hass, entry.data["area"])
    issue_id = f"{_ISSUE_PREFIX}{entry.entry_id}"
    if status is NordPoolSourceStatus.VALID:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
    else:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            config_entry_id=entry.entry_id,
            # Reconfiguring can select another area, but cannot bring Nord Pool back.
            is_fixable=status is NordPoolSourceStatus.AREA_INVALID,
            severity=ir.IssueSeverity.ERROR,
            translation_key=f"nordpool_{status}",
        )
    return status


class _NordPoolSourceRepairFlow(RepairsFlow):
    """Open reconfiguration for the affected Grid Optimizer entry."""

    async def async_step_init(
        self, user_input: dict[str, object] | None = None
    ) -> RepairsFlowResult:
        """Offer to reconfigure the price area."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, object] | None = None
    ) -> RepairsFlowResult:
        """Hand off to reconfigure without marking the issue fixed yet."""
        entry = self.hass.config_entries.async_get_entry(
            self.issue_id.removeprefix(_ISSUE_PREFIX)
        )
        if entry is None or entry.disabled_by is not None:
            return self.async_abort(reason="entry_unavailable")
        if user_input is None:
            return self.async_show_form(step_id="confirm")

        active_flow = next(
            entry.async_get_active_flows(self.hass, {SOURCE_RECONFIGURE}), None
        )
        if active_flow is None:
            active_flow = await self.hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
            )
            if active_flow["type"] is FlowResultType.ABORT:
                # Nord Pool went missing after this issue was raised.
                return self.async_abort(reason=active_flow["reason"])
        return self.async_abort(
            reason="reconfigure_started",
            next_flow=(FlowType.CONFIG_FLOW, active_flow["flow_id"]),
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    """Provide the fix flow for this integration's price area repair."""
    return _NordPoolSourceRepairFlow()
