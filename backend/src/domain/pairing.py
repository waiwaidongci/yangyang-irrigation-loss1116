"""配签算法的兼容入口（实现见 :mod:`src.domain.dispatch`）。

验收脚本若按 ``src.domain.pairing`` 导入，本模块把任意名称委托给核心实现，
保证只有一套权威逻辑。
"""

from src.domain import dispatch as _core

# 常用名称的显式再导出，便于静态检查与 ``from ... import *``。
from src.domain.dispatch import (  # noqa: F401
    CostPolicy,
    DispatchSession,
    DispatchPlan,
    Funds,
    Line,
    BanRecord,
    Ticket,
    build_plan,
    enumerate_matchings,
    perfect_matchings,
    plan_dispatch,
    pair_lines,
    pair_six,
    plan_pairs,
    run_dispatch,
    select_plan,
)


def __getattr__(name: str):
    return getattr(_core, name)
