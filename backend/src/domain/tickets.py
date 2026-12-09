"""签（Ticket/Slip）视角的兼容入口，权威实现见 :mod:`src.domain.dispatch`。"""

from src.domain import dispatch as _core

from src.domain.dispatch import (  # noqa: F401
    DispatchSession,
    Ticket,
    TicketNotFound,
    read_ticket,
    run_dispatch,
    plan_dispatch,
)


def __getattr__(name: str):
    return getattr(_core, name)
