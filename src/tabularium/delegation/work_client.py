"""Local callable contract for the engineer, backed by `specialist_client`."""
from tabularium.channels.owner_telegram import OWNER_CHAT_ID
from tabularium.core import roster
from tabularium.delegation.specialist_client import (
    CONTRACT_INSTRUCTIONS,
    ENGINEERING_SPEC,
    run_call,
    run_cli,
    secret_check,
)
from tabularium.paths import home as _home

_IMPORT_ROOT = _home() / roster.role_of('engineer').name
ROOT = _IMPORT_ROOT


def call(action, request=None, request_id=None, agent_name: str = ""):
    override = ROOT if ROOT != _IMPORT_ROOT else None
    return run_call(ENGINEERING_SPEC, action, request=request, request_id=request_id,
                    agent_name=agent_name, root_override=override, owner_chat_id=OWNER_CHAT_ID)


if __name__ == '__main__':
    run_cli(ENGINEERING_SPEC, __doc__, call)
