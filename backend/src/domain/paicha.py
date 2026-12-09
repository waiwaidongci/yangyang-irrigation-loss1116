"""“派查”流程的拼音命名兼容入口，权威实现见 :mod:`src.domain.dispatch`。"""

from src.domain import dispatch as _core

from src.domain.dispatch import (  # noqa: F401
    DispatchSession,
    plan_dispatch,
    run_dispatch,
    check_spec_compliance,
)


def __getattr__(name: str):
    return getattr(_core, name)
