"""派查配签流程的描述性兼容入口，权威实现见 :mod:`src.domain.dispatch`。"""

from src.domain import dispatch as _core

from src.domain.dispatch import (  # noqa: F401
    DispatchSession,
    DispatchPlan,
    build_plan,
    plan_dispatch,
    run_dispatch,
)


def __getattr__(name: str):
    return getattr(_core, name)
