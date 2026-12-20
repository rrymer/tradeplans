"""Provision one tunnel service dependent on the selected environment's MCP host."""
from tradeplans import windows_service
from tradeplans_deploy.mcp import service_config, windows as mcp_windows
from tradeplans_deploy.tunnel import config

pywintypes = windows_service.pywintypes


def manage(action, *, account=None, operator=None, manual_start=False,
           executable=None, profile_file=None, log_level="info"):
    mcp_name = service_config.service_name()
    name = config.service_name(mcp_name)
    if action == "provision":
        windows_service._require_admin()
        mcp_definition = windows_service.query_definition(mcp_name)
        port = mcp_windows.verify_definition(mcp_name, mcp_definition)
        exe = config.executable_path(executable)
        profile, health, key_path = config.validate_profile(profile_file, port)
        owner = windows_service.security.ConvertSidToStringSid(windows_service._account(account)[0])
        windows_service.verify_key_acl(key_path, owner)
        return windows_service.provision(
            name, "TradePlans OpenAI Tunnel (" + name.removeprefix("tradeplans-tunnel-") + ")",
            lambda owner: config.image(config.encode(owner, mcp_name, port, exe, profile, health, log_level)),
            account=account, operator=operator, manual_start=manual_start,
            restricted=True, dependencies=(mcp_name,),
        )

    def verify(definition):
        payload = definition[3].rsplit(" ", 1)[-1]
        owner, dependency, *_ = config.decode(payload)
        windows_service.verify_owner(definition, owner)
        if (dependency != mcp_name or list(definition[6] or []) != [mcp_name]
                or definition[3] != config.image(payload)):
            raise ValueError("Unexpected tunnel service definition; inspect manually")

    return windows_service.manage(name, action, verify)
