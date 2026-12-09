"""服务层派查入口：把纯领域配签/揭签流程暴露给其他服务或验收脚本。

HTTP 路由见 ``src.routes.dispatch``；本模块仅做 re-export，不触碰数据库。
"""

from src.domain.dispatch import (  # noqa: F401
    DISPATCH_RULE,
    SESSION_STORE,
    DispatchSession,
    DispatchError,
    NoFeasibleMatching,
    ReserveShortfall,
    TicketNotFound,
    SessionStore,
    build_plan,
    plan_dispatch,
    run_dispatch,
    demo_scenario,
    demo_request,
    check_spec_compliance,
)
from src.domain import dispatch as _core


def __getattr__(name: str):
    return getattr(_core, name)
