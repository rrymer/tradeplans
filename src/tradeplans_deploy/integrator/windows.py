"""Manage the locally configured release integrator service, not deployments."""

from tradeplans import windows_service
from tradeplans_deploy.integrator import config

pywintypes = windows_service.pywintypes


def manage(action, *, account=None, operator=None, manual_start=False):
    if action == "provision":
        path = config.integrator_directory()
        return windows_service.provision(
            config.SERVICE_NAME, "TradePlans Release Integrator",
            lambda owner: config.image(config.encode(owner, path)),
            account=account, operator=operator, manual_start=manual_start, restricted=True,
        )

    def verify(definition):
        payload = definition[3].rsplit(" ", 1)[-1]
        owner, _ = config.decode(payload)
        windows_service.verify_owner(definition, owner)
        if definition[3] != config.image(payload):
            raise ValueError("Unexpected integrator service command; inspect manually using the original installation")

    return windows_service.manage(config.SERVICE_NAME, action, verify)
