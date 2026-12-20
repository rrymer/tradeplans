"""SCM operations for one MCP HTTP service per TradePlans database."""

from tradeplans import windows_service
from tradeplans.mcp import service_config
from tradeplans.services import native

pywintypes = windows_service.pywintypes


def manage(action, *, account=None, operator=None, port=8000, allow_live=False, manual_start=False):
    name = service_config.service_name()
    if action == "provision":
        return windows_service.provision(
            name, "TradePlans MCP (" + name.removeprefix("tradeplans-mcp-") + ")",
            lambda owner: service_config.image(name, service_config.encode(owner, port, allow_live)),
            account=account, operator=operator, manual_start=manual_start,
        )

    def verify(config):
        payload = config[3].rsplit(" ", 1)[-1]
        owner, settings, _, _ = service_config.decode(payload)
        windows_service.verify_owner(config, owner)
        if settings != native.service_settings() or config[3] != service_config.image(name, payload):
            raise ValueError("Unexpected MCP service command; inspect manually using the original installation")

    return windows_service.manage(name, action, verify)
