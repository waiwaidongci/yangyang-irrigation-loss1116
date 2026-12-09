"""三晚配签派查 HTTP 接口（改造后的现有派查流程）。

这些接口是纯领域算法表面：不依赖 PostgreSQL / Redis / 登录令牌，与
``/api/workflow``、``/healthz`` 一样可直接被验收脚本调用；既有业务路由与
鉴权保持不变。有状态会话保存在进程内 ``SESSION_STORE``，按签号回读机会与占款。
"""

from fastapi import APIRouter

from src.domain.dispatch import (
    DISPATCH_RULE,
    SESSION_STORE,
    DispatchError,
    NoFeasibleMatching,
    ReserveShortfall,
    TicketNotFound,
    demo_request,
    plan_dispatch,
    run_dispatch,
)
from src.errors import Problem
from src.schemas.dispatch import (
    DispatchRequest,
    LateBanRequest,
    RevealRequest,
)

router = APIRouter(prefix="/dispatch", tags=["Dispatch pairing 派查配签"])


def _lines_payload(data: DispatchRequest) -> list[dict]:
    return [line.model_dump() for line in data.lines]


def _bans_payload(bans) -> list[dict]:
    return [ban.model_dump(exclude_none=True) for ban in bans]


def _funds_payload(data: DispatchRequest) -> dict:
    return {
        "excavation": data.funds.excavation_fund,
        "flood": data.funds.flood_reserve,
    }


def _policy_payload(data: DispatchRequest) -> dict | None:
    return data.policy.model_dump() if data.policy is not None else None


def _to_problem(exc: DispatchError) -> Problem:
    if isinstance(exc, TicketNotFound):
        return Problem(404, "ticket_not_found", str(exc))
    if isinstance(exc, NoFeasibleMatching):
        return Problem(409, "no_feasible_matching", str(exc))
    if isinstance(exc, ReserveShortfall):
        return Problem(409, "reserve_shortfall", str(exc))
    return Problem(422, "dispatch_invalid", str(exc))


@router.get("/rule")
def dispatch_rule() -> dict:
    """返回派查改造规则、术语映射与 300ms 验收线。"""
    return DISPATCH_RULE


@router.get("/demo")
def dispatch_demo() -> dict:
    """运行题面同款六根冲突场景（含首晚并发晚到禁停），返回完整回读。"""
    try:
        return run_dispatch(**demo_request())
    except DispatchError as exc:  # pragma: no cover - 演示场景必须自洽
        raise _to_problem(exc) from exc


@router.post("/plans")
def create_plan(data: DispatchRequest) -> dict:
    """配签：枚举六根的全部合法匹配，按双目标 + 备用金锁足规则出三枚签。"""
    try:
        return plan_dispatch(
            _lines_payload(data),
            forbidden=_bans_payload(data.forbidden),
            funds=_funds_payload(data),
            policy=_policy_payload(data),
            preserve=data.preserve,
            seed=data.seed,
        )
    except DispatchError as exc:
        raise _to_problem(exc) from exc


@router.post("/runs")
def create_run(data: DispatchRequest) -> dict:
    """一站式三晚派查：首晚揭签（含并发晚到记录）、余签续配、两晚续揭与整簿回读。"""
    try:
        return run_dispatch(
            _lines_payload(data),
            forbidden=_bans_payload(data.forbidden),
            late_bans=_bans_payload(data.late_bans),
            funds=_funds_payload(data),
            policy=_policy_payload(data),
            preserve=data.preserve,
            seed=data.seed,
        )
    except DispatchError as exc:
        raise _to_problem(exc) from exc


@router.post("/sessions", status_code=201)
def create_session(data: DispatchRequest) -> dict:
    """建立有状态派查会话并完成首次配签（尚未揭签）。"""
    try:
        session = SESSION_STORE.create(
            lines=_lines_payload(data),
            forbidden=_bans_payload(data.forbidden),
            funds=_funds_payload(data),
            policy=_policy_payload(data),
            preserve=data.preserve,
            seed=data.seed,
        )
    except DispatchError as exc:
        raise _to_problem(exc) from exc
    return {"session_id": session.session_id, "readback": session.readback()}


@router.get("/sessions/{session_id}")
def get_session(session_id: str) -> dict:
    session = SESSION_STORE.get(session_id)
    if session is None:
        raise Problem(404, "dispatch_session_missing", f"派查会话 {session_id} 不存在。")
    return session.readback()


@router.post("/sessions/{session_id}/reveal")
def reveal_session(session_id: str, data: RevealRequest) -> dict:
    """揭下一晚的签；``late_bans`` 与本次揭签并发到达，原签照价记工、余签续配。"""
    session = SESSION_STORE.get(session_id)
    if session is None:
        raise Problem(404, "dispatch_session_missing", f"派查会话 {session_id} 不存在。")
    try:
        outcome = session.reveal_next(
            late_bans=_bans_payload(data.late_bans),
            draw_seed=data.draw_seed,
        )
    except DispatchError as exc:
        raise _to_problem(exc) from exc
    return {"session_id": session.session_id, "reveal": outcome, "readback": session.readback()}


@router.post("/sessions/{session_id}/late-bans")
def add_late_bans(session_id: str, data: LateBanRequest) -> dict:
    """单独提交晚到禁停记录（与揭签并发的另一侧入口，线程安全）。"""
    session = SESSION_STORE.get(session_id)
    if session is None:
        raise Problem(404, "dispatch_session_missing", f"派查会话 {session_id} 不存在。")
    records = session.submit_late_bans(_bans_payload(data.records))
    return {
        "session_id": session.session_id,
        "late_records": records,
        "forbidden_pairs": [list(edge) for edge in sorted(session.ban_edges)],
    }


@router.get("/sessions/{session_id}/tickets/{sign_no}")
def read_ticket(session_id: str, sign_no: str) -> dict:
    """按签号回读每对机会（chance）与占款（occupied）。"""
    session = SESSION_STORE.get(session_id)
    if session is None:
        raise Problem(404, "dispatch_session_missing", f"派查会话 {session_id} 不存在。")
    try:
        ticket = session.read_ticket(sign_no)
    except TicketNotFound as exc:
        raise _to_problem(exc) from exc
    return {"session_id": session.session_id, "sign_no": sign_no, "ticket": ticket}
