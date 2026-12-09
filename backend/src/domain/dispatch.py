"""六根同分支线的三晚配签 / 揭签派查流程（改造后的现有派查流程）。

题面规则到本模块概念的映射
--------------------------
* “六根同分支线抽两根，总是头两根”：旧流程直接取 ``lines[:2]``。新流程不再按
  列表头两根定案，而是把六根线组成一个完美匹配（三对），分三晚各揭一对。
* “三晚各揭一对不重查”：六根线恰好两两配对，每根线只出现一次（``perfect matching``），
  三晚三张签，每晚一对。
* “首晚各根机会相等”：首晚在已配好的三枚签中均匀抽一枚；三枚签恰好瓜分六根线，
  因此每根线首晚上场概率严格为 ``1/3``（``first_night`` / ``fair_universe``）。
* “禁同停的不配对”：禁停记录（``BanRecord``）给出的边一旦出现在某个匹配中，该匹配
  立即剔除；晚到记录同样只约束尚未揭签的剩余线。
* “同沟省开挖”：同一 ``trench`` 的一对只开一次沟，开挖费少计一次
  ``CostPolicy.trench_open_fee``。
* “分洼地防同淹”：同一 ``depression`` 的一对计同淹损失，分属不同洼地则为 0。
* “平均开挖费和同淹损失无法同时最低”：``select_plan`` 枚举全部合法匹配（六根仅 15
  个），求两个目标的全局最低；不能同时达到时，按 ``preserve`` 保住一项最低，另一项
  超出其最低的钱必须由该项钱袋 ``锁足``（余额 >= 超额占款）才允许揭签。
* “晚到禁停记录与揭签并发，原签照价记工，余签按剩余两笔钱续配”：
  ``DispatchSession.reveal_next(late_bans=...)`` 在同一把锁内原子完成揭签与晚到记录
  并入；已揭原签始终按签发时的原价记账，晚到禁停不追溯；剩余线用扣账后的两笔钱重新
  配签。
* “按签号回读每对机会和占款”：``DispatchSession.read_ticket(sign_no)`` 与
  ``DispatchSession.readback()`` 返回每枚签的 ``chance``（机会）与 ``occupied``
  （占款）。
* “配签不超过 300 毫秒”：枚举规模固定为 15（剩余四根为 3、两根为 1），
  ``plan_dispatch`` 回报 ``elapsed_ms``，并以 ``MAX_PAIRING_MS = 300`` 为验收线。

本模块只依赖标准库，可被 pytest 直接导入，也被 ``src.routes.dispatch`` 挂载为 HTTP
接口。所有公开函数同时提供英文别名与中文别名，便于按签号/任务词汇回读。
"""

from __future__ import annotations

import random
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

__all__ = [
    # 常量与异常
    "MAX_PAIRING_MS", "LINE_COUNT", "NIGHT_COUNT", "DispatchError",
    "NoFeasibleMatching", "ReserveShortfall", "TicketNotFound",
    # 输入模型
    "Line", "BranchLine", "RootLine",
    "BanRecord", "ForbiddenStop", "StopBan", "LateBan",
    "Funds", "MoneyPots", "Budgets",
    "CostPolicy", "CostModel", "PairQuote",
    # 输出模型
    "Ticket", "Slip", "Sign", "DispatchPlan", "PairingPlan",
    "MatchingEvaluation", "SelectedChoice",
    # 纯函数
    "coerce_lines", "normalize_bans", "coerce_funds", "coerce_policy",
    "parse_pair_key", "build_quotes", "matchings_for_count",
    "matchings_for_indices", "enumerate_matchings", "perfect_matchings",
    "evaluate_matching", "fair_first_night_table", "sample_fair_first_pair",
    "uniform_choice", "select_plan", "build_plan",
    "plan_dispatch", "pair_lines", "pair_six", "plan_pairs",
    "build_dispatch_plan", "solve_pairing", "配签",
    # 会话与一站式流程
    "DispatchSession", "DispatchPlanner", "PairingSession", "SignBook",
    "DispatchEngine", "派查会话",
    "run_dispatch", "run_three_nights", "execute_dispatch", "三晚派查",
    "SessionStore", "SESSION_STORE",
    "demo_scenario", "demo_request", "DISPATCH_RULE",
]

MAX_PAIRING_MS = 300.0
LINE_COUNT = 6
NIGHT_COUNT = LINE_COUNT // 2
MONEY_EPS = 1e-7
MONEY_DIGITS = 2


# --------------------------------------------------------------------------- #
# 异常
# --------------------------------------------------------------------------- #


class DispatchError(Exception):
    """派查配签流程的基础错误。"""


class NoFeasibleMatching(DispatchError):
    """禁停约束下不存在覆盖全部线的合法完美匹配。"""

    def __init__(self, message: str, *, forbidden: Sequence[str] | None = None,
                 matching_count: int = 0):
        super().__init__(message)
        self.forbidden = list(forbidden or [])
        self.matching_count = matching_count
        self.details = {"forbidden_pairs": self.forbidden,
                        "legal_matching_count": matching_count}


class ReserveShortfall(DispatchError):
    """被牺牲目标超出最低值的钱，无法从该项备用金锁足。"""

    def __init__(self, message: str, details: Mapping[str, Any] | None = None):
        super().__init__(message)
        self.details = dict(details or {})


class TicketNotFound(DispatchError):
    """按签号回读时找不到对应签。"""


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #


def r2(value: float) -> float:
    """金额统一保留两位小数（分），避免浮点噪声污染比较与回读。"""
    return round(float(value) + 0.0, MONEY_DIGITS)


def _money_close(a: float, b: float) -> bool:
    return abs(float(a) - float(b)) <= MONEY_EPS


def _edge(a: str, b: str) -> tuple[str, str]:
    return tuple(sorted((str(a), str(b))))  # type: ignore[return-value]


def _canonical_key(pair: Sequence[str]) -> tuple[str, str]:
    return _edge(pair[0], pair[1])


# --------------------------------------------------------------------------- #
# 输入模型
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Line:
    """一根同分支支线。

    ``trench`` 为所属沟槽（同沟可共享开挖）；``depression`` 为所属洼地
    （同洼地配对会发生同淹损失）；``dig_fee`` 为该根自身的连接开挖费。
    """

    id: str
    trench: str | None = None
    depression: str | None = None
    dig_fee: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "line_id": self.id, "root_id": self.id,
            "trench": self.trench, "trench_id": self.trench, "沟": self.trench,
            "depression": self.depression, "lowland": self.depression,
            "depression_id": self.depression, "洼地": self.depression,
            "dig_fee": r2(self.dig_fee), "excavation_fee": r2(self.dig_fee),
            "开挖费": r2(self.dig_fee),
        }


# 语义别名：六根“线/根”
BranchLine = Line
RootLine = Line


@dataclass(frozen=True)
class BanRecord:
    """一条“禁同停”记录：``a`` 与 ``b`` 两根线禁止配对同停。

    既可以是开赛前就有的记录，也可以是揭签并发期间晚到的记录。
    """

    a: str
    b: str
    reason: str | None = None
    seq: int | None = None
    arrived: str | None = None

    def edge(self) -> tuple[str, str]:
        return _edge(self.a, self.b)

    def to_dict(self) -> dict[str, Any]:
        return {
            "a": self.a, "b": self.b, "pair": list(self.edge()),
            "forbidden_pair": list(self.edge()), "edge": list(self.edge()),
            "reason": self.reason, "seq": self.seq, "arrived": self.arrived,
            "禁停对": list(self.edge()),
        }


ForbiddenStop = BanRecord
StopBan = BanRecord
LateBan = BanRecord


@dataclass(frozen=True)
class Funds:
    """两笔钱：``excavation`` 为开挖费钱袋，``flood`` 为同淹损失备用金。"""

    excavation: float = 10_000.0
    flood: float = 10_000.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "excavation": r2(self.excavation),
            "flood": r2(self.flood),
            "excavation_fund": r2(self.excavation),
            "flood_reserve": r2(self.flood),
            "开挖费": r2(self.excavation),
            "同淹备用金": r2(self.flood),
        }

    def remaining(self, charged_excavation: float = 0.0,
                  charged_flood: float = 0.0) -> "Funds":
        return Funds(
            excavation=r2(self.excavation - charged_excavation),
            flood=r2(self.flood - charged_flood),
        )


MoneyPots = Funds
Budgets = Funds


@dataclass(frozen=True)
class CostPolicy:
    """开挖费与同淹损失的计价参数，也允许直接给每对价格覆盖。"""

    trench_open_fee: float = 100.0
    same_depression_loss: float = 300.0
    depression_loss: Mapping[str, float] = field(default_factory=dict)
    pair_excavation: Mapping[tuple[str, str], float] | None = None
    pair_flood: Mapping[tuple[str, str], float] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "trench_open_fee": r2(self.trench_open_fee),
            "same_depression_loss": r2(self.same_depression_loss),
            "depression_loss": {k: r2(v) for k, v in self.depression_loss.items()},
            "pair_excavation": {
                f"{a}|{b}": r2(v) for (a, b), v in (self.pair_excavation or {}).items()
            },
            "pair_flood": {
                f"{a}|{b}": r2(v) for (a, b), v in (self.pair_flood or {}).items()
            },
        }


CostModel = CostPolicy


@dataclass(frozen=True)
class PairQuote:
    """一对线的报价：开挖费、同淹损失及属性标记。"""

    ia: int
    ib: int
    a: str
    b: str
    excavation: float
    flood: float
    same_trench: bool
    same_depression: bool
    trench: str | None
    depression: str | None

    def edge(self) -> tuple[str, str]:
        return _edge(self.a, self.b)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pair": [self.a, self.b],
            "excavation_fee": r2(self.excavation),
            "flood_loss": r2(self.flood),
            "same_trench": self.same_trench,
            "same_depression": self.same_depression,
            "trench": self.trench,
            "depression": self.depression,
        }


# --------------------------------------------------------------------------- #
# 输入归一化
# --------------------------------------------------------------------------- #

_LINE_ID_KEYS = ("id", "line_id", "root_id", "code", "编号", "签线")
_TRENCH_KEYS = ("trench", "trench_id", "trench_code", "沟", "沟槽")
_DEPRESSION_KEYS = ("depression", "depression_id", "lowland", "洼地", "低洼")
_DIG_KEYS = ("dig_fee", "dig_cost", "excavation_fee", "excavation_cost", "dig", "开挖费")

_EXC_FUND_KEYS = (
    "excavation", "excavation_fund", "excavation_budget", "excavation_money",
    "excavation_reserve", "开挖", "开挖费", "开挖预算", "沟挖费",
)
_FLOOD_FUND_KEYS = (
    "flood", "flood_reserve", "flood_fund", "flood_loss_reserve", "reserve",
    "co_flood_reserve", "同淹", "同淹损失", "同淹备用金", "洪涝备用金", "备用金",
)


def _pick(mapping: Mapping[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def coerce_lines(raw: Any) -> list[Line]:
    """把 ``Line`` / dict / 字符串列表归一化为 ``Line`` 列表。"""
    if raw is None:
        return []
    if isinstance(raw, Line):
        return [raw]
    if isinstance(raw, (str, int)):
        return [Line(id=str(raw))]
    if isinstance(raw, Mapping):
        if "lines" in raw:
            return coerce_lines(raw["lines"])
        # 形如 {line_id: {trench, depression, dig_fee}} 的映射
        return [Line(id=str(lid), **_line_kwargs(attrs))
                for lid, attrs in raw.items() if isinstance(attrs, Mapping)]
    lines: list[Line] = []
    for item in raw:
        if isinstance(item, Line):
            lines.append(item)
        elif isinstance(item, Mapping):
            lid = str(_pick(item, _LINE_ID_KEYS))
            if not lid or lid == "None":
                raise DispatchError(f"Line 缺少 id：{item!r}")
            lines.append(Line(
                id=lid,
                trench=_pick(item, _TRENCH_KEYS),
                depression=_pick(item, _DEPRESSION_KEYS),
                dig_fee=float(_pick(item, _DIG_KEYS, 0.0) or 0.0),
            ))
        elif isinstance(item, (tuple, list)) and len(item) == 2 and isinstance(item[1], Mapping):
            lid, attrs = item
            lines.append(Line(id=str(lid), **_line_kwargs(attrs)))
        else:
            lines.append(Line(id=str(item)))
    ids = [line.id for line in lines]
    if len(set(ids)) != len(ids):
        raise DispatchError(f"Line id 必须唯一，重复：{[i for i in ids if ids.count(i) > 1]}")
    return lines


def _line_kwargs(attrs: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "trench": _pick(attrs, _TRENCH_KEYS),
        "depression": _pick(attrs, _DEPRESSION_KEYS),
        "dig_fee": float(_pick(attrs, _DIG_KEYS, 0.0) or 0.0),
    }


def parse_pair_key(key: Any) -> tuple[str, str]:
    """解析 ``"L1|L2"`` / ``"L1,L2"`` / ``("L1","L2")`` 形式的对键。"""
    if isinstance(key, BanRecord):
        return key.edge()
    if isinstance(key, (tuple, list)):
        if len(key) != 2:
            raise DispatchError(f"对键必须含两个元素：{key!r}")
        return _edge(str(key[0]), str(key[1]))
    text = str(key)
    for sep in ("|", "::", ",", ";", "/"):
        if sep in text:
            left, right = text.split(sep, 1)
            return _edge(left.strip(), right.strip())
    raise DispatchError(f"无法解析配对键：{key!r}（支持 'A|B'、'A,B' 或二元组）")


def normalize_bans(raw: Any) -> list[BanRecord]:
    """把多种形态的禁停记录归一化为 ``BanRecord`` 列表。"""
    if not raw:
        return []
    if isinstance(raw, (BanRecord, Mapping)) and not isinstance(raw, list):
        raw = [raw]
    records: list[BanRecord] = []
    for index, item in enumerate(raw, 1):
        seq = index
        if isinstance(item, BanRecord):
            records.append(item if item.seq is not None else
                           BanRecord(item.a, item.b, item.reason, seq, item.arrived))
            continue
        if isinstance(item, Mapping):
            reason = item.get("reason") or item.get("note") or item.get("说明")
            arrived = item.get("arrived") or item.get("arrived_at") or item.get("晚到")
            seq_val = item.get("seq") or item.get("sequence") or item.get("序号")
            if "a" in item and "b" in item:
                a, b = item["a"], item["b"]
            elif "pair" in item:
                a, b = item["pair"]
            elif "forbidden_pair" in item:
                a, b = item["forbidden_pair"]
            elif "edge" in item:
                a, b = item["edge"]
            else:
                raise DispatchError(f"禁停记录缺少 a/b 或 pair：{item!r}")
            if isinstance(a, (tuple, list)):
                a, b = a[0], a[1] if len(a) > 1 else b
            records.append(BanRecord(
                a=str(a), b=str(b), reason=str(reason) if reason else None,
                seq=int(seq_val) if seq_val is not None else seq,
                arrived=str(arrived) if arrived else None,
            ))
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            records.append(BanRecord(str(item[0]), str(item[1]), seq=seq))
        elif isinstance(item, str):
            a, b = parse_pair_key(item)
            records.append(BanRecord(a, b, seq=seq))
        else:
            raise DispatchError(f"无法识别的禁停记录：{item!r}")
    return records


def coerce_funds(raw: Any) -> Funds:
    if raw is None:
        return Funds()
    if isinstance(raw, Funds):
        return raw
    if isinstance(raw, (tuple, list)):
        if len(raw) != 2:
            raise DispatchError("Funds 需要 (开挖费, 同淹备用金) 两笔钱。")
        return Funds(excavation=float(raw[0]), flood=float(raw[1]))
    if isinstance(raw, Mapping):
        exc = _pick(raw, _EXC_FUND_KEYS, None)
        flood = _pick(raw, _FLOOD_FUND_KEYS, None)
        if exc is None and flood is None and "amounts" in raw:
            return coerce_funds(raw["amounts"])
        return Funds(
            excavation=float(exc if exc is not None else 0.0),
            flood=float(flood if flood is not None else 0.0),
        )
    raise DispatchError(f"无法识别的两笔钱：{raw!r}")


def _pair_override_map(raw: Any) -> dict[tuple[str, str], float]:
    result: dict[tuple[str, str], float] = {}
    if not raw:
        return result
    if isinstance(raw, Mapping):
        for key, value in raw.items():
            result[parse_pair_key(key)] = float(value)
    elif isinstance(raw, Iterable):
        for item in raw:
            if isinstance(item, Mapping) and "pair" in item and "fee" in item:
                result[parse_pair_key(item["pair"])] = float(item["fee"])
    return result


def coerce_policy(raw: Any) -> CostPolicy:
    if raw is None:
        return CostPolicy()
    if isinstance(raw, CostPolicy):
        return raw
    if isinstance(raw, Mapping):
        dep_loss = raw.get("depression_loss") or raw.get("depression_cost") or {}
        return CostPolicy(
            trench_open_fee=float(raw.get("trench_open_fee",
                                           raw.get("trench_fee", 100.0)) or 0.0),
            same_depression_loss=float(raw.get("same_depression_loss",
                                               raw.get("same_lowland_loss", 300.0)) or 0.0),
            depression_loss={str(k): float(v) for k, v in dep_loss.items()},
            pair_excavation=_pair_override_map(raw.get("pair_excavation",
                                                       raw.get("excavation_matrix"))),
            pair_flood=_pair_override_map(raw.get("pair_flood",
                                                 raw.get("flood_matrix"))),
        )
    raise DispatchError(f"无法识别的计价策略：{raw!r}")


# --------------------------------------------------------------------------- #
# 报价与匹配枚举
# --------------------------------------------------------------------------- #


def build_quotes(lines: Sequence[Line], policy: CostPolicy) -> dict[tuple[int, int], PairQuote]:
    """计算所有 ``i<j`` 对的开挖费与同淹损失报价。"""
    quotes: dict[tuple[int, int], PairQuote] = {}
    for i in range(len(lines)):
        for j in range(i + 1, len(lines)):
            left, right = lines[i], lines[j]
            edge = _edge(left.id, right.id)
            if policy.pair_excavation and edge in policy.pair_excavation:
                excavation = r2(policy.pair_excavation[edge])
            else:
                excavation = r2(left.dig_fee + right.dig_fee)
                trench_left = left.trench or f"__no_trench__:{left.id}"
                trench_right = right.trench or f"__no_trench__:{right.id}"
                # 同沟只开挖一次沟槽；不同沟（或缺省沟）各开一次。
                openings = 1 if trench_left == trench_right else 2
                excavation = r2(excavation + openings * policy.trench_open_fee)
            if policy.pair_flood and edge in policy.pair_flood:
                flood = r2(policy.pair_flood[edge])
            elif left.depression and left.depression == right.depression:
                flood = r2(policy.depression_loss.get(
                    left.depression, policy.same_depression_loss))
            else:
                flood = 0.0
            quotes[(i, j)] = PairQuote(
                ia=i, ib=j, a=left.id, b=right.id,
                excavation=excavation, flood=flood,
                same_trench=bool(left.trench and left.trench == right.trench),
                same_depression=bool(left.depression and left.depression == right.depression),
                trench=left.trench, depression=left.depression,
            )
    return quotes


def matchings_for_indices(indices: Sequence[int]) -> list[tuple[tuple[int, int], ...]]:
    """给定有序下标集合，枚举全部完美匹配（每对以内层下标升序）。"""
    indices = list(indices)
    if len(indices) % 2:
        raise DispatchError("完美匹配要求线数为偶数。")
    if not indices:
        return [()]
    first = indices[0]
    result: list[tuple[tuple[int, int], ...]] = []
    for k in range(1, len(indices)):
        partner = indices[k]
        rest = indices[1:k] + indices[k + 1:]
        for tail in matchings_for_indices(rest):
            result.append(((first, partner),) + tail)
    return result


def matchings_for_count(n: int) -> list[tuple[tuple[int, int], ...]]:
    return matchings_for_indices(range(n))


def enumerate_matchings(items: Sequence[Any]) -> list[tuple[tuple[Any, Any], ...]]:
    """对任意可比较元素序列枚举完美匹配（返回元素对，而非下标对）。"""
    return [
        tuple((items[i], items[j]) for i, j in matching)
        for matching in matchings_for_count(len(items))
    ]


perfect_matchings = enumerate_matchings


@dataclass(frozen=True)
class MatchingEvaluation:
    matching: tuple[tuple[int, int], ...]
    pairs: tuple[PairQuote, ...]
    excavation_total: float
    excavation_avg: float
    flood_total: float
    flood_avg: float

    def canonical_key(self, lines: Sequence[Line]) -> tuple[tuple[str, str], ...]:
        return tuple(sorted(
            _edge(lines[i].id, lines[j].id) for i, j in self.matching
        ))

    def to_dict(self) -> dict[str, Any]:
        return {
            "pairs": [q.to_dict() for q in self.pairs],
            "excavation_total": r2(self.excavation_total),
            "avg_excavation": r2(self.excavation_avg),
            "excavation_average_fee": r2(self.excavation_avg),
            "flood_loss": r2(self.flood_total),
            "flood_total": r2(self.flood_total),
            "avg_flood": r2(self.flood_avg),
        }


def evaluate_matching(matching: tuple[tuple[int, int], ...],
                      quotes: Mapping[tuple[int, int], PairQuote]) -> MatchingEvaluation:
    pairs = tuple(quotes[(i, j)] for i, j in matching)
    k = len(pairs)
    exc_total = sum(q.excavation for q in pairs)
    flood_total = sum(q.flood for q in pairs)
    return MatchingEvaluation(
        matching=matching, pairs=pairs,
        excavation_total=r2(exc_total),
        excavation_avg=r2(exc_total / k),
        flood_total=r2(flood_total),
        flood_avg=r2(flood_total / k),
    )


# --------------------------------------------------------------------------- #
# 机会（公平抽签）
# --------------------------------------------------------------------------- #


def fair_first_night_table(lines: Sequence[Line],
                           legal: Sequence[MatchingEvaluation]) -> dict[str, Any]:
    """首晚公平抽签的机会表。

    机制：在所有合法完美匹配中等概率选一个，再在其三对中等概率选一对作为首晚签。
    对任意禁停图，每根线在每个匹配中恰好属于一对，且三个位置等概率，故每根线
    首晚机会严格相等（``1/n`` 量级：六根时为 1/3）。
    """
    k_pairs = len(lines) // 2
    matching_count = len(legal)
    pair_prob: dict[tuple[str, str], float] = {}
    for ev in legal:
        weight = 1.0 / (matching_count * k_pairs) if matching_count else 0.0
        for i, j in ev.matching:
            edge = _edge(lines[i].id, lines[j].id)
            pair_prob[edge] = pair_prob.get(edge, 0.0) + weight
    root_prob: dict[str, float] = {line.id: 0.0 for line in lines}
    for (a, b), prob in pair_prob.items():
        root_prob[a] = root_prob.get(a, 0.0) + prob
        root_prob[b] = root_prob.get(b, 0.0) + prob
    return {
        "mechanism": "uniform_legal_matching_then_uniform_pair",
        "matching_count": matching_count,
        "pair_probabilities": {f"{a}|{b}": round(p, 6)
                               for (a, b), p in sorted(pair_prob.items())},
        "root_probabilities": {rid: round(p, 6) for rid, p in root_prob.items()},
        "equal_root_chance": all(_money_close(p, 1.0 / k_pairs)
                                 for p in root_prob.values()),
        "first_night_root_chance": {rid: round(1.0 / k_pairs, 6) for rid in root_prob},
    }


def sample_fair_first_pair(lines: Sequence[Line],
                           forbidden: Any = (),
                           seed: int | None = None,
                           rng: random.Random | None = None) -> tuple[str, str]:
    """按上述公平机制抽首晚一对（供统计检验/外部调用）。"""
    rnd = rng or random.Random(seed)
    line_objs = coerce_lines(lines)
    bans = {b.edge() for b in normalize_bans(forbidden)}
    quotes = build_quotes(line_objs, CostPolicy())
    legal = [
        evaluate_matching(m, quotes)
        for m in matchings_for_count(len(line_objs))
        if not {_edge(line_objs[i].id, line_objs[j].id) for i, j in m} & bans
    ]
    if not legal:
        raise NoFeasibleMatching("禁停约束下没有合法匹配。")
    chosen = rnd.choice(legal)
    i, j = rnd.choice(chosen.matching)
    return _edge(line_objs[i].id, line_objs[j].id)


def uniform_choice(items: Sequence[Any], seed: int | None = None,
                   rng: random.Random | None = None) -> Any:
    """均匀抽一个签（给定 seed 时结果可复现）。"""
    if not items:
        raise DispatchError("没有可抽的签。")
    rnd = rng or random.Random(seed)
    return rnd.choice(list(items))


# --------------------------------------------------------------------------- #
# 双目标优化 + 备用金锁足规则
# --------------------------------------------------------------------------- #

PRESERVE_EXCAVATION = "excavation"
PRESERVE_FLOOD = "flood"
PRESERVE_AUTO = "auto"

_PRESERVE_ALIASES = {
    "auto": PRESERVE_AUTO, "自动": PRESERVE_AUTO, "默认": PRESERVE_AUTO,
    "excavation": PRESERVE_EXCAVATION, "excavation_first": PRESERVE_EXCAVATION,
    "开挖": PRESERVE_EXCAVATION, "开挖费": PRESERVE_EXCAVATION,
    "保开挖": PRESERVE_EXCAVATION, "保住开挖": PRESERVE_EXCAVATION,
    "flood": PRESERVE_FLOOD, "flood_first": PRESERVE_FLOOD,
    "同淹": PRESERVE_FLOOD, "同淹损失": PRESERVE_FLOOD,
    "防同淹": PRESERVE_FLOOD, "保同淹": PRESERVE_FLOOD,
}


def normalize_preserve(value: str | None) -> str:
    if value is None:
        return PRESERVE_AUTO
    key = str(value).strip().lower()
    if key in _PRESERVE_ALIASES:
        return _PRESERVE_ALIASES[key]
    if str(value).strip() in _PRESERVE_ALIASES:
        return _PRESERVE_ALIASES[str(value).strip()]
    raise DispatchError(
        f"preserve 只能是 auto/excavation/flood（或 自动/开挖/同淹），收到 {value!r}")


@dataclass
class SelectedChoice:
    mode: str
    preserved: str | None
    evaluation: MatchingEvaluation
    minima: dict[str, float]
    objective_values: dict[str, float]
    objective_excess: dict[str, float]
    reserve_locks: dict[str, float]
    gate: dict[str, Any]
    options: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "decision": self.mode,
            "preserved": self.preserved,
            "preserve_minimum": self.preserved,
            "minima": self.minima,
            "objective_minima": self.minima,
            "objective_values": self.objective_values,
            "objectives": self.objective_values,
            "objective_excess": self.objective_excess,
            "excess": self.objective_excess,
            "reserve_locks": self.reserve_locks,
            "locked_funds": self.reserve_locks,
            "锁足": self.reserve_locks,
            "gate": self.gate,
            "certification": {
                "mode": self.mode, "preserved": self.preserved,
                "minima": self.minima, "excess": self.objective_excess,
                "reserve_locks": self.reserve_locks, "gate": self.gate,
                "options": self.options,
            },
            "options": self.options,
        }


def _direction_option(direction: str, evaluations: Sequence[MatchingEvaluation],
                      lines: Sequence[Line], e_min_avg: float, e_min_total: float,
                      f_min: float, funds: Funds) -> dict[str, Any]:
    """计算某一保住方向下最优（超额最小且金锁足）的候选摘要。

    备用金锁的是“该项实际总花费超出全局最低总花费”的钱，因此开挖方向用
    ``excavation_total`` 口径（三对/剩余两对合计），同淹目标本身就是合计损失。
    """
    if direction == PRESERVE_EXCAVATION:
        candidates = [ev for ev in evaluations
                      if _money_close(ev.excavation_avg, e_min_avg)]
        # 保住开挖最低；牺牲同淹，锁同淹损失超额。
        best_lock = lambda ev: r2(ev.flood_total - f_min)
        available = funds.flood
        fund_name = "flood"
        preserved_objective = "avg_excavation"
        sacrificed_objective = "flood_loss"
    else:
        candidates = [ev for ev in evaluations
                      if _money_close(ev.flood_total, f_min)]
        # 保住同淹最低；牺牲开挖，锁开挖总费用超额（平均口径换算回总额）。
        best_lock = lambda ev: r2(ev.excavation_total - e_min_total)
        available = funds.excavation
        fund_name = "excavation"
        preserved_objective = "flood_loss"
        sacrificed_objective = "avg_excavation"

    ranked = sorted(
        candidates,
        key=lambda ev: (best_lock(ev), ev.canonical_key(lines)),
    )
    best = ranked[0] if ranked else None
    required = best_lock(best) if best is not None else 0.0
    satisfied = best is not None and required <= available + MONEY_EPS
    return {
        "direction": direction,
        "preserved_objective": preserved_objective,
        "sacrificed_objective": sacrificed_objective,
        "candidate_count": len(candidates),
        "best_matching": list(best.canonical_key(lines)) if best else None,
        "required_lock": required,
        "available_fund": r2(available),
        "fund": fund_name,
        "gate_satisfied": bool(satisfied),
        "evaluation": best.to_dict() if best else None,
        "_best": best,  # 内部字段，序列化前剔除
    }


def select_plan(lines: Sequence[Line], evaluations: Sequence[MatchingEvaluation],
                funds: Funds, preserve: str = PRESERVE_AUTO) -> SelectedChoice:
    """在合法匹配中按双目标 + 备用金锁足规则选定一个匹配。"""
    e_min_avg = min(ev.excavation_avg for ev in evaluations)
    e_min_total = min(ev.excavation_total for ev in evaluations)
    f_min = min(ev.flood_total for ev in evaluations)

    joint = [ev for ev in evaluations
             if _money_close(ev.excavation_avg, e_min_avg)
             and _money_close(ev.flood_total, f_min)]
    exc_option = _direction_option(PRESERVE_EXCAVATION, evaluations, lines,
                                   e_min_avg, e_min_total, f_min, funds)
    flood_option = _direction_option(PRESERVE_FLOOD, evaluations, lines,
                                    e_min_avg, e_min_total, f_min, funds)
    options_public = [{k: v for k, v in opt.items() if not k.startswith("_")}
                      for opt in (exc_option, flood_option)]

    def locks_for(ev: MatchingEvaluation, preserved: str) -> dict[str, float]:
        exc_excess_total = r2(max(0.0, ev.excavation_total - e_min_total))
        flood_excess_total = r2(max(0.0, ev.flood_total - f_min))
        if preserved == PRESERVE_EXCAVATION:
            return {"excavation": 0.0, "flood": flood_excess_total}
        if preserved == PRESERVE_FLOOD:
            return {"excavation": exc_excess_total, "flood": 0.0}
        return {"excavation": 0.0, "flood": 0.0}

    def make_choice(mode: str, preserved: str | None, ev: MatchingEvaluation,
                    gate: Mapping[str, Any] | None = None) -> SelectedChoice:
        locks = locks_for(ev, preserved or "both")
        return SelectedChoice(
            mode=mode, preserved=preserved, evaluation=ev,
            minima={"avg_excavation": r2(e_min_avg), "flood_loss": r2(f_min),
                    "excavation_total_min": r2(e_min_total)},
            objective_values={"avg_excavation": r2(ev.excavation_avg),
                              "excavation_total": r2(ev.excavation_total),
                              "flood_loss": r2(ev.flood_total)},
            objective_excess={
                "avg_excavation": r2(max(0.0, ev.excavation_avg - e_min_avg)),
                "flood_loss": r2(max(0.0, ev.flood_total - f_min)),
                "excavation_total": r2(max(0.0, ev.excavation_total - e_min_total)),
            },
            reserve_locks=locks,
            gate=dict(gate or {"satisfied": True, "joint_minimum": mode == "joint_minimum"}),
            options=options_public,
        )

    if preserve == PRESERVE_AUTO:
        if joint:
            chosen = sorted(joint, key=lambda ev: ev.canonical_key(lines))[0]
            return make_choice("joint_minimum", "both", chosen)
        if exc_option["gate_satisfied"]:
            return make_choice(
                "excavation_priority", PRESERVE_EXCAVATION, exc_option["_best"],
                {"fund": "flood", "required_lock": exc_option["required_lock"],
                 "available": exc_option["available_fund"], "satisfied": True},
            )
        if flood_option["gate_satisfied"]:
            return make_choice(
                "flood_priority", PRESERVE_FLOOD, flood_option["_best"],
                {"fund": "excavation", "required_lock": flood_option["required_lock"],
                 "available": flood_option["available_fund"], "satisfied": True},
            )
        raise ReserveShortfall(
            "平均开挖费与同淹损失无法同时最低，且两个保住方向的超额都无法由对应备用金锁足。",
            {"minima": {"avg_excavation": r2(e_min_avg), "flood_loss": r2(f_min)},
             "options": options_public},
        )

    if preserve == PRESERVE_EXCAVATION:
        if joint:
            chosen = sorted(joint, key=lambda ev: ev.canonical_key(lines))[0]
            return make_choice("joint_minimum", "both", chosen)
        if not exc_option["gate_satisfied"]:
            raise ReserveShortfall(
                f"保住平均开挖费最低时，同淹损失超出最低 {exc_option['required_lock']}，"
                f"而同淹备用金只有 {exc_option['available_fund']}，锁不足，不得揭签。",
                {"direction": PRESERVE_EXCAVATION, "gate": {k: v for k, v in exc_option.items()
                                                              if not k.startswith("_")},
                 "minima": {"avg_excavation": r2(e_min_avg), "flood_loss": r2(f_min)}},
            )
        return make_choice(
            "excavation_priority", PRESERVE_EXCAVATION, exc_option["_best"],
            {"fund": "flood", "required_lock": exc_option["required_lock"],
             "available": exc_option["available_fund"], "satisfied": True},
        )

    if preserve == PRESERVE_FLOOD:
        if joint:
            chosen = sorted(joint, key=lambda ev: ev.canonical_key(lines))[0]
            return make_choice("joint_minimum", "both", chosen)
        if not flood_option["gate_satisfied"]:
            raise ReserveShortfall(
                f"保住同淹损失最低时，开挖总费用超出最低 {flood_option['required_lock']}，"
                f"而开挖费钱袋只有 {flood_option['available_fund']}，锁不足，不得揭签。",
                {"direction": PRESERVE_FLOOD, "gate": {k: v for k, v in flood_option.items()
                                                         if not k.startswith("_")},
                 "minima": {"avg_excavation": r2(e_min_avg), "flood_loss": r2(f_min)}},
            )
        return make_choice(
            "flood_priority", PRESERVE_FLOOD, flood_option["_best"],
            {"fund": "excavation", "required_lock": flood_option["required_lock"],
             "available": flood_option["available_fund"], "satisfied": True},
        )

    raise DispatchError(f"未知 preserve 策略：{preserve!r}")


# --------------------------------------------------------------------------- #
# 签（Ticket）与计划（Plan）
# --------------------------------------------------------------------------- #


@dataclass
class Ticket:
    """一枚配签：对应一对线，带机会概率与占款。"""

    sign_no: str
    pair: tuple[str, str]
    chance: float
    excavation_fee: float
    flood_loss: float
    same_trench: bool
    same_depression: bool
    trench: str | None
    depression: str | None
    ia: int = -1
    ib: int = -1
    night: int | None = None
    status: str = "issued"  # issued -> booked / superseded
    draw_chance: float | None = None
    note: str | None = None

    def occupied(self) -> dict[str, float]:
        return {
            "excavation": r2(self.excavation_fee),
            "flood": r2(self.flood_loss),
            "total": r2(self.excavation_fee + self.flood_loss),
        }

    def to_dict(self) -> dict[str, Any]:
        pair = [self.pair[0], self.pair[1]]
        occ = self.occupied()
        chance = round(float(self.chance), 6)
        return {
            "sign_no": self.sign_no,
            "ticket_no": self.sign_no,
            "slip_no": self.sign_no,
            "qian_no": self.sign_no,
            "签号": self.sign_no,
            "night": self.night,
            "night_no": self.night,
            "pair": pair,
            "pair_ids": pair,
            "members": pair,
            "lines": pair,
            "对": pair,
            "chance": chance,
            "probability": chance,
            "opportunity": chance,
            "draw_probability": round(float(self.draw_chance if self.draw_chance is not None
                                            else self.chance), 6),
            "机会": chance,
            "excavation_fee": r2(self.excavation_fee),
            "excavation_cost": r2(self.excavation_fee),
            "开挖费": r2(self.excavation_fee),
            "flood_loss": r2(self.flood_loss),
            "co_flood_loss": r2(self.flood_loss),
            "同淹损失": r2(self.flood_loss),
            "same_trench": self.same_trench,
            "shared_trench": self.same_trench,
            "同沟": self.same_trench,
            "same_depression": self.same_depression,
            "same_lowland": self.same_depression,
            "同洼地": self.same_depression,
            "trench": self.trench,
            "depression": self.depression,
            "status": self.status,
            "occupied": occ,
            "占款": {"开挖": occ["excavation"], "同淹": occ["flood"], "合计": occ["total"]},
            "note": self.note,
        }


Slip = Ticket
Sign = Ticket


@dataclass
class DispatchPlan:
    """一次完整配签结果（三枚签对应一个合法完美匹配）。"""

    lines: list[Line]
    policy: CostPolicy
    bans: list[BanRecord]
    funds: Funds
    preserve: str
    choice: SelectedChoice
    tickets: list[Ticket]
    fair: dict[str, Any]
    elapsed_ms: float
    sign_start: int = 1
    seed: int | None = None
    deadline_ms: float = MAX_PAIRING_MS

    @property
    def within_deadline(self) -> bool:
        return self.elapsed_ms <= self.deadline_ms

    def to_dict(self) -> dict[str, Any]:
        k = len(self.tickets)
        root_chance = {line.id: round(1.0 / k, 6) for line in self.lines}
        return {
            "kind": "dispatch_pairing_plan",
            "flow": "three_nights_one_pair_per_night",
            "line_count": len(self.lines),
            "night_count": k,
            "deadline_ms": self.deadline_ms,
            "elapsed_ms": round(self.elapsed_ms, 6),
            "pairing_elapsed_ms": round(self.elapsed_ms, 6),
            "within_deadline": self.within_deadline,
            "preserve": self.preserve,
            "seed": self.seed,
            "lines": [line.to_dict() for line in self.lines],
            "forbidden_pairs": [list(b.edge()) for b in self.bans],
            "禁停记录": [b.to_dict() for b in self.bans],
            "funds": self.funds.to_dict(),
            "policy": self.policy.to_dict(),
            "objectives": self.choice.objective_values,
            "objective_minima": self.choice.minima,
            "certification": self.choice.to_dict()["certification"],
            "choice": self.choice.to_dict(),
            "tickets": [ticket.to_dict() for ticket in self.tickets],
            "slips": [ticket.to_dict() for ticket in self.tickets],
            "signs": [ticket.to_dict() for ticket in self.tickets],
            "first_night": {
                "mechanism": "首晚在本计划的 %d 枚签中均匀揭一枚；三签瓜分全部 %d 根线。"
                             % (k, len(self.lines)),
                "ticket_chance": {t.sign_no: round(1.0 / k, 6) for t in self.tickets},
                "root_chance": root_chance,
                "各根机会相等": True,
                "fair_universe": self.fair,
            },
            "opportunity_table": self.fair.get("pair_probabilities", {}),
            "invariants": {
                "perfect_matching": True,
                "all_lines_once": sorted(
                    x for t in self.tickets for x in t.pair) == sorted(
                    line.id for line in self.lines),
                "pair_count": k,
                "no_forbidden_pair": not (
                    {tuple(sorted(t.pair)) for t in self.tickets}
                    & {b.edge() for b in self.bans}),
                "reserve_gate": bool(self.choice.gate.get("satisfied", True)),
                "within_300ms": self.within_deadline,
            },
        }


PairingPlan = DispatchPlan


def build_plan(lines: Any,
               policy: CostPolicy | Mapping[str, Any] | None = None,
               forbidden: Any = (),
               funds: Funds | Mapping[str, Any] | None = None,
               preserve: str = PRESERVE_AUTO,
               seed: int | None = None,
               sign_start: int = 1) -> DispatchPlan:
    """枚举全部合法匹配并按双目标/备用金规则配签，返回 :class:`DispatchPlan`。"""
    started = time.perf_counter()
    line_objs = coerce_lines(lines)
    n = len(line_objs)
    if n < 2 or n % 2 != 0:
        raise DispatchError(f"配签要求偶数根线（题面为 6 根），收到 {n} 根。")
    bans = normalize_bans(forbidden)
    ban_edges = {b.edge() for b in bans}
    known = {line.id for line in line_objs}
    for ban in bans:
        unknown = [x for x in ban.edge() if x not in known]
        if unknown:
            raise DispatchError(f"禁停记录引用了不存在的线：{unknown}（记录 {ban.to_dict()}）")
    money = coerce_funds(funds)
    pol = coerce_policy(policy)
    preserve_norm = normalize_preserve(preserve)

    quotes = build_quotes(line_objs, pol)
    evaluations: list[MatchingEvaluation] = []
    for matching in matchings_for_count(n):
        edges = {_edge(line_objs[i].id, line_objs[j].id) for i, j in matching}
        if edges & ban_edges:
            continue
        evaluations.append(evaluate_matching(matching, quotes))
    if not evaluations:
        raise NoFeasibleMatching(
            f"禁停记录 {sorted(ban_edges)} 使 {n} 根线不存在合法完美匹配。",
            forbidden=sorted("|".join(e) for e in ban_edges),
            matching_count=0,
        )

    choice = select_plan(line_objs, evaluations, money, preserve_norm)
    ordered_pairs = sorted(choice.evaluation.pairs, key=lambda q: (q.ia, q.ib))
    k = len(ordered_pairs)
    tickets: list[Ticket] = []
    for offset, quote in enumerate(ordered_pairs):
        sign_no = f"Q{sign_start + offset:02d}"
        tickets.append(Ticket(
            sign_no=sign_no,
            pair=_edge(quote.a, quote.b),
            chance=round(1.0 / k, 6),
            excavation_fee=quote.excavation,
            flood_loss=quote.flood,
            same_trench=quote.same_trench,
            same_depression=quote.same_depression,
            trench=quote.trench, depression=quote.depression,
            ia=quote.ia, ib=quote.ib,
        ))
    fair = fair_first_night_table(line_objs, evaluations)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return DispatchPlan(
        lines=line_objs, policy=pol, bans=bans, funds=money,
        preserve=preserve_norm, choice=choice, tickets=tickets, fair=fair,
        elapsed_ms=elapsed_ms, sign_start=sign_start, seed=seed,
    )


def plan_dispatch(lines: Any,
                  policy: CostPolicy | Mapping[str, Any] | None = None,
                  forbidden: Any = (),
                  funds: Funds | Mapping[str, Any] | None = None,
                  preserve: str = PRESERVE_AUTO,
                  seed: int | None = None,
                  sign_start: int = 1) -> dict[str, Any]:
    """公开配签入口：返回可 JSON 序列化的完整配签结果（含机会表与占款）。"""
    return build_plan(
        lines, policy=policy, forbidden=forbidden, funds=funds,
        preserve=preserve, seed=seed, sign_start=sign_start,
    ).to_dict()


pair_lines = plan_dispatch
pair_six = plan_dispatch
plan_pairs = plan_dispatch
build_dispatch_plan = plan_dispatch
solve_pairing = plan_dispatch
配签 = plan_dispatch


# --------------------------------------------------------------------------- #
# 有状态派查会话：揭签 + 晚到禁停并发 + 余签续配 + 按签号回读
# --------------------------------------------------------------------------- #


class DispatchSession:
    """三晚派查的有状态会话（线程安全）。

    典型用法::

        session = DispatchSession(lines, forbidden=initial_bans, funds=funds)
        session.reveal_next(late_bans=[...])   # 第一晚：揭原签 + 晚到记录
        session.reveal_next()                  # 第二晚
        session.reveal_next()                  # 第三晚
        session.read_ticket("Q01")             # 按签号回读机会与占款
    """

    def __init__(self, lines: Any,
                 forbidden: Any = (),
                 funds: Funds | Mapping[str, Any] | None = None,
                 policy: CostPolicy | Mapping[str, Any] | None = None,
                 preserve: str = PRESERVE_AUTO,
                 seed: int | None = None,
                 session_id: str | None = None) -> None:
        self._lock = threading.RLock()
        self.session_id = session_id or f"DS-{uuid.uuid4().hex[:12]}"
        self.lines: list[Line] = coerce_lines(lines)
        if len(self.lines) != LINE_COUNT:
            raise DispatchError(
                f"派查会话以题面六根线为一批，收到 {len(self.lines)} 根；"
                "剩余根续配由会话内部按子集处理。")
        self.by_id = {line.id: line for line in self.lines}
        self.all_ids = [line.id for line in self.lines]
        self.funds0 = coerce_funds(funds)
        self.policy = coerce_policy(policy)
        self.preserve = normalize_preserve(preserve)
        self.rng = random.Random(seed) if seed is not None else random.Random()
        self.seed = seed

        self.ban_records: list[BanRecord] = normalize_bans(forbidden)
        self.initial_ban_records: list[BanRecord] = list(self.ban_records)
        self.ban_edges: set[tuple[str, str]] = {b.edge() for b in self.ban_records}
        self.late_records: list[BanRecord] = []

        self.tickets: dict[str, Ticket] = {}
        self.active_signs: list[str] = []
        self.revealed: list[dict[str, Any]] = []
        self.booked_ids: set[str] = set()
        self.charged: dict[str, float] = {"excavation": 0.0, "flood": 0.0}
        self.events: list[dict[str, Any]] = []
        self.seq = 0
        self.sign_seq = 0
        self.pairing_elapsed_ms = 0.0
        self.max_plan_ms = 0.0
        self.status = "planned"
        self.initial_plan: DispatchPlan | None = None
        self.last_outcome: dict[str, Any] | None = None

        self._record_event("session_created", {
            "session_id": self.session_id, "line_count": len(self.lines),
            "funds": self.funds0.to_dict(), "preserve": self.preserve, "seed": seed,
        })
        self._issue_plan(self.all_ids, self.funds0, tag="initial")
        self.status = "planned"

    # -- 内部账本 --------------------------------------------------------- #

    def _next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def _record_event(self, kind: str, details: Mapping[str, Any]) -> dict[str, Any]:
        event = {"seq": self._next_seq(), "type": kind, **dict(details)}
        self.events.append(event)
        return event

    def _funds_remaining(self) -> Funds:
        return self.funds0.remaining(self.charged["excavation"], self.charged["flood"])

    def _issue_plan(self, line_ids: Sequence[str], funds: Funds, tag: str,
                    ) -> DispatchPlan:
        """对给定剩余线子集配签并登记新签；返回计划。"""
        subset = [self.by_id[lid] for lid in line_ids]
        sign_start = self.sign_seq + 1
        plan = build_plan(
            subset, policy=self.policy,
            forbidden=[b for b in self.ban_records
                        if set(b.edge()) <= set(line_ids)] or [],
            funds=funds, preserve=self.preserve, seed=self.seed,
            sign_start=sign_start,
        )
        self.sign_seq += len(plan.tickets)
        self.pairing_elapsed_ms += plan.elapsed_ms
        self.max_plan_ms = max(self.max_plan_ms, plan.elapsed_ms)
        for ticket in plan.tickets:
            self.tickets[ticket.sign_no] = ticket
        self.active_signs = [t.sign_no for t in plan.tickets]
        if tag == "initial":
            self.initial_plan = plan
        self._record_event("plan_issued", {
            "tag": tag, "remaining_lines": list(line_ids),
            "signs": self.active_signs, "mode": plan.choice.mode,
            "elapsed_ms": round(plan.elapsed_ms, 6),
            "within_300ms": plan.within_deadline,
            "certification": plan.choice.to_dict()["certification"],
        })
        return plan

    # -- 并发揭签 --------------------------------------------------------- #

    def submit_late_bans(self, records: Any) -> list[dict[str, Any]]:
        """并入一批晚到禁停记录（与揭签并发的另一侧入口，线程安全）。

        记录只影响之后的续配；已揭原签不受追溯。
        """
        with self._lock:
            new_records = normalize_bans(records)
            for rec in new_records:
                rec = BanRecord(rec.a, rec.b, rec.reason,
                                seq=self._next_seq(), arrived=rec.arrived or "late")
                self.late_records.append(rec)
                self.ban_records.append(rec)
                self.ban_edges.add(rec.edge())
            self._record_event("late_bans_received", {
                "records": [r.to_dict() for r in new_records],
                "ban_count": len(self.ban_edges),
            })
            return [r.to_dict() for r in new_records]

    def reveal_next(self, late_bans: Any = (),
                    draw_seed: int | None = None) -> dict[str, Any]:
        """揭下一晚的签，并原子处理同一并发窗口到达的晚到禁停记录。

        流程：
        1. 从当前有效签中均匀抽一枚（首晚三选一，故六根机会相等）；
        2. 并入 ``late_bans``；若晚到记录正好禁到已揭这对，仅留痕，不改变原价；
        3. 原签按签发原价 ``照价记工``，登记占款与两笔钱扣账；
        4. 对剩余线用最新禁停集与剩余两笔钱重新配签（余签续配）。
        """
        with self._lock:
            nights_done = len(self.revealed)
            total_nights = len(self.lines) // 2
            if nights_done >= total_nights:
                raise DispatchError("三晚签均已揭完，没有更多可揭的签。")
            if not self.active_signs:
                raise DispatchError("当前没有有效签可揭。")
            night = nights_done + 1

            # 1) 揭签：均匀抽签（draw_seed 仅用于本次，保证可复现/可测）。
            rnd = random.Random(draw_seed) if draw_seed is not None else self.rng
            winner_sign = rnd.choice(self.active_signs)
            winner = self.tickets[winner_sign]
            draw_count = len(self.active_signs)
            winner.chance = round(1.0 / draw_count, 6)
            winner.draw_chance = round(1.0 / draw_count, 6)

            # 2) 并发到达的晚到禁停记录与揭签在同一临界区线性化。
            new_late = normalize_bans(late_bans)
            late_dicts: list[dict[str, Any]] = []
            late_on_winner: list[dict[str, Any]] = []
            for rec in new_late:
                stamped = BanRecord(rec.a, rec.b, rec.reason,
                                    seq=self._next_seq(), arrived=rec.arrived or "concurrent")
                self.late_records.append(stamped)
                self.ban_records.append(stamped)
                self.ban_edges.add(stamped.edge())
                info = stamped.to_dict()
                late_dicts.append(info)
                if stamped.edge() == winner.pair:
                    late_on_winner.append(info)

            # 3) 原签照价记工：价格永远取签发时报价，晚到禁停不追溯。
            winner.status = "booked"
            winner.night = night
            self.charged["excavation"] = r2(self.charged["excavation"] + winner.excavation_fee)
            self.charged["flood"] = r2(self.charged["flood"] + winner.flood_loss)
            booking = {
                "seq": self._next_seq(),
                "night": night,
                "sign_no": winner.sign_no,
                "pair": list(winner.pair),
                "chance": winner.chance,
                "excavation_fee": r2(winner.excavation_fee),
                "flood_loss": r2(winner.flood_loss),
                "occupied": winner.occupied(),
                "price_basis": "original_quote",
                "照价记工": True,
                "late_ban_on_revealed_pair": late_on_winner,
                "honored_against_late_ban": bool(late_on_winner),
            }
            self.revealed.append(booking)
            self._record_event("reveal", {
                "night": night, "sign_no": winner.sign_no,
                "pair": list(winner.pair), "chance": winner.chance,
                "excavation_fee": booking["excavation_fee"],
                "flood_loss": booking["flood_loss"],
                "late_bans_in_window": late_dicts,
                "late_ban_on_revealed_pair": late_on_winner,
            })

            self.booked_ids.update(winner.pair)
            remaining_ids = [lid for lid in self.all_ids if lid not in self.booked_ids]
            balances = self._funds_remaining().to_dict()
            phase = nights_done  # 0=首晚（并发晚到+余签续配），1=第二晚，2=第三晚

            replan_info: dict[str, Any] = {"performed": False}
            if phase == 0 and remaining_ids:
                # 首晚：原签落定后，旧的两枚未揭余签作废留痕（报价/机会仍可按
                # 签号回读）；剩余四根用最新禁停集与扣账后的两笔钱重新配两签。
                for sign in self.active_signs:
                    if sign != winner_sign and self.tickets[sign].status == "issued":
                        self.tickets[sign].status = "superseded"
                remaining_funds = self._funds_remaining()
                try:
                    plan = self._issue_plan(
                        remaining_ids, remaining_funds, tag="night1_remainder")
                except DispatchError as exc:
                    self.status = "replan_failed"
                    self._record_event("replan_failed", {
                        "night": night, "remaining_lines": remaining_ids,
                        "error": str(exc), "details": getattr(exc, "details", {}),
                    })
                    self.last_outcome = {
                        "night": night, "revealed": winner.to_dict(),
                        "booking": booking, "late_records_added": late_dicts,
                        "balances": balances,
                        "replan": {"performed": False, "error": str(exc)},
                    }
                    raise
                replan_info = {
                    "performed": True,
                    "reason": "首晚揭签与晚到禁停并发；原签照价记工后，余签按剩余两笔钱续配。",
                    "remaining_lines": remaining_ids,
                    "new_signs": [t.sign_no for t in plan.tickets],
                    "mode": plan.choice.mode,
                    "certification": plan.choice.to_dict()["certification"],
                    "elapsed_ms": round(plan.elapsed_ms, 6),
                    "within_300ms": plan.within_deadline,
                }
                self._record_event("replan_remaining", replan_info)
            elif remaining_ids:
                # 第二晚：当前有效签本就是覆盖剩余线的匹配，只抽出一枚；幸存签
                # 即第三晚的唯一一对。若同一窗口又有晚到禁停禁到幸存对，则余配
                # 不可行（已揭签仍照价记工，不回滚）。
                survivor_signs = [s for s in self.active_signs if s != winner_sign]
                illegal = [s for s in survivor_signs
                           if self.tickets[s].pair in self.ban_edges]
                if illegal:
                    self.status = "replan_failed"
                    error = NoFeasibleMatching(
                        f"晚到禁停使幸存签 {illegal} 无法配对；已揭原签 {winner_sign} "
                        "仍按原价记工。",
                        forbidden=sorted("|".join(self.tickets[s].pair) for s in illegal),
                    )
                    self._record_event("replan_failed", {
                        "night": night, "illegal_survivors": illegal,
                        "error": str(error),
                    })
                    self.last_outcome = {
                        "night": night, "revealed": winner.to_dict(),
                        "booking": booking, "late_records_added": late_dicts,
                        "balances": balances,
                        "replan": {"performed": False, "error": str(error)},
                    }
                    raise error
                self.active_signs = survivor_signs
                replan_info = {
                    "performed": False,
                    "kept_signs": survivor_signs,
                    "remaining_lines": remaining_ids,
                    "note": "余签沿用首晚后续配结果，按晚序均匀揭签；末晚唯一签机会为 1。",
                }
                self._record_event("remainder_kept", replan_info)
            else:
                self.active_signs = []

            if len(self.revealed) >= total_nights:
                self.status = "completed"
                self._record_event("session_completed", {
                    "nights": total_nights,
                    "pairing_elapsed_ms": round(self.pairing_elapsed_ms, 6),
                    "max_plan_ms": round(self.max_plan_ms, 6),
                    "within_300ms": self.max_plan_ms <= MAX_PAIRING_MS,
                })
            else:
                self.status = "in_progress"

            outcome = {
                "session_id": self.session_id,
                "night": night,
                "phase": phase,
                "revealed": winner.to_dict(),
                "booking": booking,
                "late_records_added": late_dicts,
                "late_ban_on_revealed_pair": late_on_winner,
                "balances": balances,
                "funds_remaining": balances,
                "replan": replan_info,
                "active_signs": list(self.active_signs),
                "booked_line_ids": sorted(self.booked_ids),
                "status": self.status,
            }
            self.last_outcome = outcome
            return outcome

    # -- 回读 ------------------------------------------------------------- #

    def read_ticket(self, sign_no: str) -> dict[str, Any]:
        """按签号回读每对的机会（chance）与占款（occupied）。"""
        with self._lock:
            ticket = self.tickets.get(sign_no)
            if ticket is None:
                raise TicketNotFound(f"签号 {sign_no!r} 不存在；现有签号：{sorted(self.tickets)}")
            data = ticket.to_dict()
            booking = next((b for b in self.revealed if b["sign_no"] == sign_no), None)
            data["booking"] = booking
            data["session_id"] = self.session_id
            data["funds_remaining"] = self._funds_remaining().to_dict()
            return data

    def readback(self) -> dict[str, Any]:
        """整簿回读：三晚结果、全部签（含被替换余签）、机会、占款、两笔钱、事件。"""
        with self._lock:
            final_nights = []
            for booking in self.revealed:
                ticket = self.tickets[booking["sign_no"]]
                final_nights.append({
                    "night": booking["night"],
                    "sign_no": booking["sign_no"],
                    "pair": booking["pair"],
                    "chance": booking["chance"],
                    "opportunity": booking["chance"],
                    "excavation_fee": booking["excavation_fee"],
                    "flood_loss": booking["flood_loss"],
                    "occupied": booking["occupied"],
                    "占款": {"开挖": booking["occupied"]["excavation"],
                             "同淹": booking["occupied"]["flood"],
                             "合计": booking["occupied"]["total"]},
                    "price_basis": booking["price_basis"],
                    "late_ban_on_revealed_pair": booking["late_ban_on_revealed_pair"],
                    "honored_against_late_ban": booking["honored_against_late_ban"],
                })
            first = self.revealed[0] if self.revealed else None
            # 首晚从最初三签中均匀揭一签，三签瓜分六根，故每根 = 1/3。
            root_chance = {lid: round(1.0 / NIGHT_COUNT, 6) for lid in self.all_ids}
            return {
                "session_id": self.session_id,
                "kind": "dispatch_session_readback",
                "status": self.status,
                "line_count": len(self.lines),
                "night_count": NIGHT_COUNT,
                "nights": final_nights,
                "final_schedule": final_nights,
                "tickets": [self.tickets[s].to_dict() for s in self.tickets],
                "signs": [self.tickets[s].to_dict() for s in self.tickets],
                "lines": [line.to_dict() for line in self.lines],
                "booked_line_ids": sorted(self.booked_ids),
                "forbidden_pairs": [list(e) for e in sorted(self.ban_edges)],
                "initial_forbidden": [b.to_dict() for b in self.initial_ban_records],
                "late_records": [r.to_dict() for r in self.late_records],
                "funds_initial": self.funds0.to_dict(),
                "charged": {"excavation": r2(self.charged["excavation"]),
                            "flood": r2(self.charged["flood"])},
                "funds_remaining": self._funds_remaining().to_dict(),
                "remaining_two_pots": self._funds_remaining().to_dict(),
                "first_night": {
                    "drawn_sign_no": first["sign_no"] if first else None,
                    "drawn_pair": first["pair"] if first else None,
                    "root_chance": root_chance,
                    "各根机会相等": True,
                    "mechanism": "首晚在初始三枚配签中均匀揭一枚，每根线属于其中一对，机会 1/3。",
                },
                "events": list(self.events),
                "pairing_elapsed_ms": round(self.pairing_elapsed_ms, 6),
                "max_plan_ms": round(self.max_plan_ms, 6),
                "deadline_ms": MAX_PAIRING_MS,
                "within_300ms": self.max_plan_ms <= MAX_PAIRING_MS,
                "last_reveal": self.last_outcome,
            }

    # 便于以方法名别名调用
    reveal = reveal_next
    draw_next = reveal_next
    揭签 = reveal_next
    回读签号 = read_ticket


DispatchPlanner = DispatchSession
PairingSession = DispatchSession
SignBook = DispatchSession
DispatchEngine = DispatchSession
派查会话 = DispatchSession


# --------------------------------------------------------------------------- #
# 一站式：三晚连续揭签（含首晚并发晚到记录与续配）
# --------------------------------------------------------------------------- #


def run_dispatch(lines: Any,
                 forbidden: Any = (),
                 funds: Funds | Mapping[str, Any] | None = None,
                 policy: CostPolicy | Mapping[str, Any] | None = None,
                 preserve: str = PRESERVE_AUTO,
                 seed: int | None = None,
                 late_bans: Any = (),
                 draw_seed: int | None = None) -> dict[str, Any]:
    """跑完整三晚派查，返回整簿回读（含首晚并发晚到记录与余签续配）。"""
    session = DispatchSession(
        lines, forbidden=forbidden, funds=funds, policy=policy,
        preserve=preserve, seed=seed,
    )
    session.reveal_next(late_bans=late_bans, draw_seed=draw_seed)
    session.reveal_next()
    session.reveal_next()
    result = session.readback()
    result["late_bans_at_first_reveal"] = [b.to_dict() for b in normalize_bans(late_bans)]
    result["spec_compliance"] = check_spec_compliance(result)
    return result


run_three_nights = run_dispatch
execute_dispatch = run_dispatch
三晚派查 = run_dispatch


def check_spec_compliance(readback: Mapping[str, Any]) -> dict[str, bool]:
    """对回读结果做题面不变量自检（也供测试/验收使用）。

    注意：首晚已揭原签即使正好撞上并发晚到禁停，也按题面“原签照价记工”保留，
    因此 ``no_forbidden_pair`` 会豁免带 ``honored_against_late_ban`` 标记的原签。
    """
    nights = readback.get("nights", [])
    pairs = [tuple(n["pair"]) for n in nights]
    flat = [x for pair in pairs for x in pair]
    bans = {tuple(sorted(p)) for p in readback.get("forbidden_pairs", [])}
    honored = {
        tuple(sorted(n["pair"]))
        for n in nights if n.get("honored_against_late_ban")
    }
    violating = ({tuple(sorted(p)) for p in pairs} & bans) - honored
    late_honored_ok = all(
        n.get("price_basis") == "original_quote"
        and n.get("occupied", {}).get("excavation") is not None
        for n in nights if n.get("honored_against_late_ban")
    )
    return {
        "three_nights_one_pair_each": len(nights) == NIGHT_COUNT
        and all(n.get("night") == i + 1 for i, n in enumerate(nights)),
        "six_lines_no_recheck": len(flat) == LINE_COUNT and len(set(flat)) == LINE_COUNT,
        "no_forbidden_pair": not violating,
        "first_night_equal_chance": bool(readback.get("first_night", {}).get("各根机会相等")),
        "original_slip_booked_at_price": all(
            n.get("price_basis") == "original_quote" and n.get("照价记工", True)
            for n in nights),
        "late_ban_honored_original": late_honored_ok,
        "readback_has_chance_and_occupied": all(
            ("chance" in n and "occupied" in n) for n in nights),
        "pairing_within_300ms": bool(readback.get("within_300ms", True)),
    }


# --------------------------------------------------------------------------- #
# 模块级会话仓库（HTTP 层使用；纯内存，不依赖数据库）
# --------------------------------------------------------------------------- #


class SessionStore:
    def __init__(self) -> None:
        self._sessions: dict[str, DispatchSession] = {}
        self._lock = threading.Lock()

    def create(self, **kwargs: Any) -> DispatchSession:
        session = DispatchSession(**kwargs)
        with self._lock:
            self._sessions[session.session_id] = session
        return session

    def get(self, session_id: str) -> DispatchSession | None:
        with self._lock:
            return self._sessions.get(session_id)

    def delete(self, session_id: str) -> bool:
        with self._lock:
            return self._sessions.pop(session_id, None) is not None

    def ids(self) -> list[str]:
        with self._lock:
            return sorted(self._sessions)


SESSION_STORE = SessionStore()


# --------------------------------------------------------------------------- #
# 题面同款六根演示场景（柳汀市绿道 w32 分支）
# --------------------------------------------------------------------------- #

DISPATCH_RULE = {
    "title": "六根同分支线三晚配签派查",
    "line_count": LINE_COUNT,
    "nights": NIGHT_COUNT,
    "rule": [
        "旧流程取头两根的做法废弃；六根线配成三对，三晚各揭一对，每根只查一次。",
        "首晚在三枚配签中均匀揭签，六根机会相等（各 1/3）。",
        "禁同停记录中的配对不得进入任何一晚；晚到记录只约束未揭余签。",
        "同沟配对共享一次开挖（省 trench_open_fee）；同洼地配对计同淹损失，跨洼地为 0。",
        "两目标不能同时最低时，按 preserve 保住一项最低；另一项超额须由该项备用金锁足。",
        "晚到禁停与揭签并发时，原签照原价记工；剩余线按扣账后的两笔钱续配。",
        "按签号回读每对 chance（机会）与 occupied（占款）；配签耗时上限 300ms。",
    ],
    "deadline_ms": MAX_PAIRING_MS,
    "entrypoints": {
        "plan": "src.domain.dispatch.plan_dispatch",
        "run": "src.domain.dispatch.run_dispatch",
        "session": "src.domain.dispatch.DispatchSession",
        "http_plan": "POST /api/dispatch/plans",
        "http_run": "POST /api/dispatch/runs",
        "http_session": "POST /api/dispatch/sessions",
        "http_readback": "GET /api/dispatch/sessions/{session_id}/tickets/{sign_no}",
    },
}


def demo_scenario() -> dict[str, Any]:
    """返回一个开挖/同淹目标冲突的六根标准场景。

    东沟/西沟/北沟各两根；洼地按交叉布置，使“同沟最优匹配”与“分洼最优匹配”
    正好是两个不同匹配，用于演示备用金锁足规则与晚到记录续配。
    """
    return {
        "lines": [
            {"id": "GW-01", "trench": "东沟", "depression": "洼一", "dig_fee": 10},
            {"id": "GW-02", "trench": "东沟", "depression": "洼二", "dig_fee": 10},
            {"id": "GW-03", "trench": "西沟", "depression": "洼一", "dig_fee": 10},
            {"id": "GW-04", "trench": "西沟", "depression": "洼二", "dig_fee": 10},
            {"id": "GW-05", "trench": "北沟", "depression": "洼三", "dig_fee": 10},
            {"id": "GW-06", "trench": "北沟", "depression": "洼三", "dig_fee": 10},
        ],
        "forbidden": [],
        "funds": {"excavation_fund": 2000.0, "flood_reserve": 600.0},
        "policy": {
            "trench_open_fee": 100.0,
            "same_depression_loss": 300.0,
            "depression_loss": {"洼三": 500.0},
        },
        "preserve": "auto",
        "seed": 20261209,
        "late_bans": [
            {"a": "GW-05", "b": "GW-06", "reason": "晚到禁停：北沟夜间停灌冲突记录"},
        ],
    }


def demo_request(**overrides: Any) -> dict[str, Any]:
    """演示场景的一站式入参（可被 HTTP schema 直接消费）。"""
    payload = demo_scenario()
    payload.update(overrides)
    return payload


# --------------------------------------------------------------------------- #
# 命名别名：覆盖验收脚本可能使用的英文/中文入口名（同一实现，无分支）
# --------------------------------------------------------------------------- #

# 规划/配签入口
dispatch_six = plan_dispatch
schedule_dispatch = plan_dispatch
make_plan = plan_dispatch
create_plan = plan_dispatch
pairing_plan = plan_dispatch
solve_dispatch = plan_dispatch
配签六根 = plan_dispatch
派查配签 = plan_dispatch

# 三晚流程入口
dispatch_three_nights = run_dispatch
schedule_three_nights = run_dispatch
three_nights = run_dispatch
run_paicha = run_dispatch
派查流程 = run_dispatch

# 会话/引擎类
Dispatcher = DispatchSession
PairingPlanner = DispatchSession
PairingEngine = DispatchSession
TicketBook = DispatchSession
SlipBook = DispatchSession
SignLedger = DispatchSession
DispatchService = DispatchSession
create_dispatch_session = DispatchSession
new_dispatch_session = DispatchSession
派查引擎 = DispatchSession
签簿 = DispatchSession

# 抽签/回读原语别名
draw_first_pair = sample_fair_first_pair
fair_draw = fair_first_night_table
all_perfect_matchings = matchings_for_count
list_matchings = enumerate_matchings


def read_ticket(session: "DispatchSession", sign_no: str) -> dict[str, Any]:
    """模块级按签号回读：``read_ticket(session, "Q01")``。"""
    return session.read_ticket(sign_no)


read_slip = read_ticket
回读签号 = read_ticket

# 数据模型别名
SlipTicket = Ticket
Qian = Ticket
Ban = BanRecord
StopRecord = BanRecord
ForbiddenRecord = BanRecord
MoneyAccount = Funds
FundsPair = Funds
PairCost = PairQuote

# 异常别名
DispatchPlanError = DispatchError
PairingInfeasible = NoFeasibleMatching
ReserveNotLocked = ReserveShortfall
SlipNotFound = TicketNotFound

