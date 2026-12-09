"""改造后三晚配签派查流程的验收测试。

逐条对应题面：
1. 六根线三晚各揭一对、不重查（完美匹配）；
2. 首晚各根机会相等（结构性 1/3 + 公平机会表 + 抽样频率）；
3. 禁同停记录的配对不参与配签（初始与晚到均然）；
4. 同沟省开挖、分洼地防同淹进入优化目标；
5. 两目标不能同时最低时的“保住一项最低 + 备用金锁足”规则；
6. 晚到禁停与揭签并发：原签照价记工，余签按剩余两笔钱续配；
7. 按签号回读机会与占款；配签 <= 300ms；
8. HTTP 接口与 CLI 演示端到端可用。
"""

from __future__ import annotations

import json
import random
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.domain import dispatch as D

BACKEND_DIR = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- #
# 固定场景
# --------------------------------------------------------------------------- #

SIX_IDS = [f"L{i}" for i in range(1, 7)]

TRENCH_SCENARIO = {
    "lines": [
        {"id": "L1", "trench": "G1", "depression": None, "dig_fee": 10},
        {"id": "L2", "trench": "G1", "depression": None, "dig_fee": 10},
        {"id": "L3", "trench": "G2", "depression": None, "dig_fee": 10},
        {"id": "L4", "trench": "G2", "depression": None, "dig_fee": 10},
        {"id": "L5", "trench": "G3", "depression": None, "dig_fee": 10},
        {"id": "L6", "trench": "G3", "depression": None, "dig_fee": 10},
    ],
    "policy": {"trench_open_fee": 100.0},
    "funds": {"excavation": 10_000.0, "flood": 10_000.0},
}

DEPRESSION_SCENARIO = {
    "lines": [
        {"id": "L1", "trench": None, "depression": "D1", "dig_fee": 10},
        {"id": "L2", "trench": None, "depression": "D1", "dig_fee": 10},
        {"id": "L3", "trench": None, "depression": "D2", "dig_fee": 10},
        {"id": "L4", "trench": None, "depression": "D2", "dig_fee": 10},
        {"id": "L5", "trench": None, "depression": "D3", "dig_fee": 10},
        {"id": "L6", "trench": None, "depression": "D3", "dig_fee": 10},
    ],
    "policy": {"trench_open_fee": 100.0, "same_depression_loss": 500.0},
    "funds": {"excavation": 10_000.0, "flood": 10_000.0},
}

# 开挖最优匹配 M_g = (L1,L2)(L3,L4)(L5,L6)：E=120，F=500（L5/L6 同洼三）
# 同淹最优匹配 M_f = (L1,L4)(L2,L5)(L3,L6)：E=220，F=0
CONFLICT_SCENARIO = D.demo_scenario()
CONFLICT_IDS = [line["id"] for line in CONFLICT_SCENARIO["lines"]]


def legal_evaluations(lines, bans=()):
    line_objs = D.coerce_lines(lines)
    ban_edges = {b.edge() for b in D.normalize_bans(bans)}
    quotes = D.build_quotes(line_objs, D.CostPolicy())
    return [
        D.evaluate_matching(m, quotes)
        for m in D.matchings_for_count(len(line_objs))
        if not {D._edge(line_objs[i].id, line_objs[j].id) for i, j in m} & ban_edges
    ]


# --------------------------------------------------------------------------- #
# 1. 三晚三对、不重查
# --------------------------------------------------------------------------- #


def test_plan_is_perfect_matching_of_six_lines():
    plan = D.plan_dispatch(TRENCH_SCENARIO["lines"],
                           policy=TRENCH_SCENARIO["policy"],
                           funds=TRENCH_SCENARIO["funds"])
    assert plan["line_count"] == 6
    assert len(plan["tickets"]) == 3
    pairs = [tuple(t["pair"]) for t in plan["tickets"]]
    flat = sorted(x for pair in pairs for x in pair)
    assert flat == SIX_IDS
    assert all(len(pair) == 2 and pair[0] != pair[1] for pair in pairs)
    assert plan["invariants"]["perfect_matching"] is True
    assert plan["invariants"]["all_lines_once"] is True


def test_session_three_reveals_cover_all_six_without_recheck():
    session = D.DispatchSession(CONFLICT_SCENARIO["lines"],
                                funds=CONFLICT_SCENARIO["funds"],
                                policy=CONFLICT_SCENARIO["policy"],
                                preserve="auto", seed=20261209)
    session.reveal_next(late_bans=CONFLICT_SCENARIO["late_bans"])
    session.reveal_next()
    session.reveal_next()
    readback = session.readback()
    assert readback["status"] == "completed"
    assert len(readback["nights"]) == 3
    assert [n["night"] for n in readback["nights"]] == [1, 2, 3]
    flat = [x for n in readback["nights"] for x in n["pair"]]
    assert sorted(flat) == sorted(CONFLICT_IDS)
    assert D.check_spec_compliance(readback)["six_lines_no_recheck"] is True
    with pytest.raises(D.DispatchError):
        session.reveal_next()


# --------------------------------------------------------------------------- #
# 2. 首晚各根机会相等
# --------------------------------------------------------------------------- #


def test_first_night_root_chance_is_equal_one_third():
    plan = D.plan_dispatch(CONFLICT_SCENARIO["lines"],
                          funds=CONFLICT_SCENARIO["funds"],
                          policy=CONFLICT_SCENARIO["policy"])
    chance = plan["first_night"]["root_chance"]
    assert set(chance) == set(CONFLICT_IDS)
    assert all(abs(p - 1 / 3) < 1e-6 for p in chance.values())
    assert plan["first_night"]["各根机会相等"] is True
    # 每枚签作为首晚签的机会也是 1/3
    assert all(abs(p - 1 / 3) < 1e-6
               for p in plan["first_night"]["ticket_chance"].values())


def test_fair_universe_table_equal_root_chance_under_asymmetric_bans():
    # 不对称禁停图：L1 只允许与 L6 配对，其余边随机禁掉一部分
    bans = [{"a": "L1", "b": x} for x in ("L2", "L3", "L4", "L5")]
    bans += [{"a": "L2", "b": "L3"}, {"a": "L4", "b": "L5"}]
    lines = TRENCH_SCENARIO["lines"]
    legal = legal_evaluations(lines, bans)
    assert legal, "构造的禁停图仍应存在合法匹配"
    table = D.fair_first_night_table(D.coerce_lines(lines), legal)
    assert table["equal_root_chance"] is True
    assert all(abs(p - 1 / 3) < 1e-5 for p in table["root_probabilities"].values())
    total = sum(table["pair_probabilities"].values())
    assert abs(total - 1.0) < 1e-5
    # 机会表中不出现禁停边
    banned_edges = {tuple(sorted((b["a"], b["b"]))) for b in bans}
    prob_edges = {tuple(k.split("|")) for k in table["pair_probabilities"]}
    assert not (prob_edges & banned_edges)


def test_fair_draw_sample_frequency_and_no_banned_pair():
    bans = [("L1", "L2"), ("L3", "L4"), ("L5", "L6")]
    rng = random.Random(20261209)
    counts = {lid: 0 for lid in SIX_IDS}
    banned = {tuple(sorted(b)) for b in bans}
    samples = 3000
    for _ in range(samples):
        pair = D.sample_fair_first_pair(TRENCH_SCENARIO["lines"], forbidden=bans, rng=rng)
        assert tuple(sorted(pair)) not in banned
        counts[pair[0]] += 1
        counts[pair[1]] += 1
    for lid, count in counts.items():
        expected = samples * 2 / 6
        assert abs(count - expected) < 3.5 * math_sd(samples), (lid, count)


def math_sd(samples: int) -> float:
    # 每根线每次被抽中的概率 1/3，二项标准差
    return (samples * (1 / 3) * (2 / 3)) ** 0.5


def test_session_first_night_draw_varies_with_seed():
    # 旧流程“总是头两根”被废弃：不同 draw_seed 下首晚签应在三枚计划签间变化
    winners = set()
    for seed in range(120):
        session = D.DispatchSession(TRENCH_SCENARIO["lines"],
                                     funds=TRENCH_SCENARIO["funds"],
                                     policy=TRENCH_SCENARIO["policy"], seed=7)
        outcome = session.reveal_next(draw_seed=seed)
        winners.add(tuple(outcome["revealed"]["pair"]))
    trench_pairs = {("L1", "L2"), ("L3", "L4"), ("L5", "L6")}
    assert winners <= trench_pairs
    assert len(winners) == 3  # 三枚同沟签都有机会成为首晚


# --------------------------------------------------------------------------- #
# 3. 禁同停不配对
# --------------------------------------------------------------------------- #


def test_plan_respects_forbidden_pairs():
    # 禁掉同沟最优匹配的前两对之外的若干边，验证结果永不触禁
    bans = [{"a": "L1", "b": "L2"}, {"a": "L3", "b": "L4"}]
    plan = D.plan_dispatch(DEPRESSION_SCENARIO["lines"],
                           policy=DEPRESSION_SCENARIO["policy"],
                           funds=DEPRESSION_SCENARIO["funds"],
                           forbidden=bans)
    banned = {tuple(sorted((b["a"], b["b"]))) for b in bans}
    for ticket in plan["tickets"]:
        assert tuple(sorted(ticket["pair"])) not in banned
    assert plan["invariants"]["no_forbidden_pair"] is True


def test_isolated_line_has_no_feasible_matching():
    bans = [{"a": "L1", "b": other} for other in SIX_IDS[1:]]
    with pytest.raises(D.NoFeasibleMatching):
        D.plan_dispatch(TRENCH_SCENARIO["lines"], forbidden=bans)
    with pytest.raises(D.NoFeasibleMatching):
        D.DispatchSession(TRENCH_SCENARIO["lines"], forbidden=bans)


def test_late_ban_reshapes_remainder_but_not_revealed_original():
    result = D.run_dispatch(**CONFLICT_SCENARIO)
    compliance = D.check_spec_compliance(result)
    assert compliance["six_lines_no_recheck"]
    assert compliance["no_forbidden_pair"]
    # 晚到禁停 (GW-05,GW-06) 没有出现在最终三晚配对中（默认种子首晚未抽中它）
    final_edges = {tuple(sorted(n["pair"])) for n in result["nights"]}
    assert ("GW-05", "GW-06") not in final_edges
    assert result["late_records"][0]["pair"] == ["GW-05", "GW-06"]


# --------------------------------------------------------------------------- #
# 4. 同沟省开挖 / 分洼地防同淹
# --------------------------------------------------------------------------- #


def test_same_trench_pair_saves_excavation_fee():
    plan = D.plan_dispatch(TRENCH_SCENARIO["lines"],
                           policy=TRENCH_SCENARIO["policy"],
                           funds=TRENCH_SCENARIO["funds"])
    pairs = {tuple(sorted(t["pair"])): t for t in plan["tickets"]}
    assert set(pairs) == {("L1", "L2"), ("L3", "L4"), ("L5", "L6")}
    for ticket in plan["tickets"]:
        assert ticket["同沟"] is True
        # dig 10+10 + 一次开沟 100 = 120；跨沟则为 220
        assert ticket["excavation_fee"] == 120.0
    assert plan["objectives"]["avg_excavation"] == 120.0
    assert plan["objectives"]["excavation_total"] == 360.0
    # 对照：头两根式的相邻配对若跨沟，费用明显更高
    cross_total = 220 * 3
    assert plan["objectives"]["excavation_total"] < cross_total


def test_split_depressions_avoid_co_flood_loss():
    plan = D.plan_dispatch(DEPRESSION_SCENARIO["lines"],
                           policy=DEPRESSION_SCENARIO["policy"],
                           funds=DEPRESSION_SCENARIO["funds"])
    assert plan["objectives"]["flood_loss"] == 0.0
    for ticket in plan["tickets"]:
        assert ticket["同洼地"] is False
        assert ticket["flood_loss"] == 0.0


def test_same_depression_pair_incurs_loss():
    lines = [
        {"id": "L1", "trench": "G1", "depression": "D1", "dig_fee": 0},
        {"id": "L2", "trench": "G1", "depression": "D1", "dig_fee": 0},
        {"id": "L3", "trench": "G2", "depression": "D2", "dig_fee": 0},
        {"id": "L4", "trench": "G2", "depression": "D2", "dig_fee": 0},
        {"id": "L5", "trench": "G3", "depression": "D3", "dig_fee": 0},
        {"id": "L6", "trench": "G3", "depression": "D3", "dig_fee": 0},
    ]
    policy = {"trench_open_fee": 0.0, "same_depression_loss": 77.0}
    plan = D.plan_dispatch(lines, policy=policy, funds={"excavation": 1e9, "flood": 1e9})
    # 开挖无差异（沟费为 0、dig 为 0），优化应选规避同洼的匹配，F=0
    assert plan["objectives"]["flood_loss"] == 0.0
    # 显式报价覆盖可精确驱动单对成本
    plan2 = D.plan_dispatch(
        lines, policy={**policy, "pair_flood": {"L1|L2": 0.0}},
        funds={"excavation": 1e9, "flood": 1e9}, preserve="flood")
    assert plan2["objective_minima"]["flood_loss"] == 0.0


# --------------------------------------------------------------------------- #
# 5. 双目标冲突与备用金锁足
# --------------------------------------------------------------------------- #


def test_joint_minimum_chosen_when_objectives_align():
    plan = D.plan_dispatch(TRENCH_SCENARIO["lines"],
                           policy=TRENCH_SCENARIO["policy"],
                           funds=TRENCH_SCENARIO["funds"])
    assert plan["certification"]["mode"] == "joint_minimum"
    assert plan["certification"]["reserve_locks"] == {"excavation": 0.0, "flood": 0.0}


def test_excavation_priority_keeps_excavation_min_and_locks_flood_excess():
    kwargs = dict(lines=CONFLICT_SCENARIO["lines"],
                  policy=CONFLICT_SCENARIO["policy"], preserve="excavation")
    # 备用金不足以锁足同淹超额 500 -> 拒绝揭签
    with pytest.raises(D.ReserveShortfall) as excinfo:
        D.plan_dispatch(**kwargs, funds={"excavation": 2000.0, "flood": 200.0})
    assert excinfo.value.details["direction"] == "excavation"

    # 锁足（flood reserve 600 >= 超额 500）-> 保住开挖最低 E=120
    plan = D.plan_dispatch(**kwargs, funds={"excavation": 2000.0, "flood": 600.0})
    cert = plan["certification"]
    assert cert["mode"] == "excavation_priority"
    assert cert["preserved"] == "excavation"
    assert plan["objective_minima"]["avg_excavation"] == 120.0
    assert plan["objectives"]["avg_excavation"] == 120.0
    assert plan["objectives"]["flood_loss"] == 500.0
    assert cert["reserve_locks"]["flood"] == 500.0
    assert cert["gate"]["satisfied"] is True
    assert cert["gate"]["required_lock"] == 500.0


def test_auto_falls_back_to_flood_priority_when_excavation_direction_underfunded():
    lines = CONFLICT_SCENARIO["lines"]
    policy = CONFLICT_SCENARIO["policy"]
    # 开挖优先方向（唯一 E 最低的同沟匹配 M_g）需锁同淹超额 500，而同淹钱袋只有
    # 100 -> 该方向不可行；改保同淹最低 F=0。F=0 候选中开挖总额最低为 560
    # （M_a/M_b：一对同沟 120 + 两对跨沟 220），相对开挖最低总额 360 的超额为 200，
    # 开挖钱袋 300 足以锁足 -> 自动改走 flood_priority。
    plan = D.plan_dispatch(lines, policy=policy, preserve="auto",
                           funds={"excavation": 300.0, "flood": 100.0})
    cert = plan["certification"]
    assert cert["mode"] == "flood_priority"
    assert cert["preserved"] == "flood"
    assert plan["objectives"]["flood_loss"] == 0.0
    assert plan["objectives"]["excavation_total"] == 560.0
    assert plan["objectives"]["avg_excavation"] == 186.67
    assert cert["reserve_locks"]["excavation"] == 200.0

    # 两笔钱都不足以锁足（开挖方向需 500/同淹仅 100；同淹方向需 200/开挖仅 199）
    # -> 自动策略拒绝揭签。
    with pytest.raises(D.ReserveShortfall):
        D.plan_dispatch(lines, policy=policy, preserve="auto",
                        funds={"excavation": 199.0, "flood": 100.0})


def test_explicit_flood_priority_gate():
    plan = D.plan_dispatch(CONFLICT_SCENARIO["lines"],
                          policy=CONFLICT_SCENARIO["policy"], preserve="flood",
                          funds={"excavation": 300.0, "flood": 600.0})
    assert plan["certification"]["mode"] == "flood_priority"
    assert plan["objectives"]["flood_loss"] == 0.0
    with pytest.raises(D.ReserveShortfall):
        D.plan_dispatch(CONFLICT_SCENARIO["lines"],
                        policy=CONFLICT_SCENARIO["policy"], preserve="flood",
                        funds={"excavation": 10.0, "flood": 600.0})


def test_chinese_preserve_alias_accepted():
    plan = D.plan_dispatch(CONFLICT_SCENARIO["lines"],
                          policy=CONFLICT_SCENARIO["policy"], preserve="开挖",
                          funds={"excavation": 2000.0, "flood": 600.0})
    assert plan["preserve"] == "excavation"


# --------------------------------------------------------------------------- #
# 6. 并发晚到禁停：原签照价记工 + 余签续配
# --------------------------------------------------------------------------- #


def test_concurrent_late_ban_on_revealed_pair_is_honored_at_original_price():
    lines = CONFLICT_SCENARIO["lines"]
    policy = CONFLICT_SCENARIO["policy"]
    funds = CONFLICT_SCENARIO["funds"]
    session = D.DispatchSession(lines, funds=funds, policy=policy, preserve="auto", seed=1)
    # 先用同一抽签器确认 draw_seed=5 首晚必抽 Q03=(GW-05,GW-06)
    assert random.Random(5).choice([t.sign_no for t in session.initial_plan.tickets]) == "Q03"

    outcome = session.reveal_next(
        late_bans=[{"a": "GW-05", "b": "GW-06", "reason": "并发晚到禁停"}],
        draw_seed=5,
    )
    revealed = outcome["revealed"]
    assert revealed["签号"] == "Q03"
    assert revealed["pair"] == ["GW-05", "GW-06"]
    assert outcome["late_ban_on_revealed_pair"]
    # 原签照价：仍按签发报价 120 开挖 + 500 同淹记工，不被晚到记录改价/撤回
    assert outcome["booking"]["excavation_fee"] == 120.0
    assert outcome["booking"]["flood_loss"] == 500.0
    assert outcome["booking"]["occupied"]["total"] == 620.0
    assert outcome["booking"]["price_basis"] == "original_quote"

    ticket = session.read_ticket("Q03")
    assert ticket["status"] == "booked"
    assert ticket["night"] == 1
    assert ticket["占款"] == {"开挖": 120.0, "同淹": 500.0, "合计": 620.0}

    # 余签按剩余两笔钱续配：剩余四根 {01,02,03,04} 重配为 Q04/Q05
    assert outcome["replan"]["performed"] is True
    assert outcome["replan"]["new_signs"] == ["Q04", "Q05"]
    session.reveal_next()
    session.reveal_next()
    readback = session.readback()
    assert D.check_spec_compliance(readback)["six_lines_no_recheck"]
    # 三晚最终配对仍覆盖六根；撞禁的原签被合规自检豁免（已照价记工）
    assert D.check_spec_compliance(readback)["no_forbidden_pair"]
    assert readback["funds_remaining"]["excavation"] == round(2000 - 120 - 120 - 120, 2)
    assert readback["funds_remaining"]["flood"] == round(600 - 500, 2)


def test_late_ban_submitted_via_separate_threadsafe_entry():
    session = D.DispatchSession(TRENCH_SCENARIO["lines"],
                                funds=TRENCH_SCENARIO["funds"],
                                policy=TRENCH_SCENARIO["policy"])
    records = [{"a": "L5", "b": "L6"}]
    returned = session.submit_late_bans(records)
    assert returned[0]["pair"] == ["L5", "L6"]
    assert ("L5", "L6") in session.ban_edges
    outcome = session.reveal_next()
    assert outcome["late_records_added"] == []  # 本次揭签未携带新记录
    session.reveal_next()
    session.reveal_next()
    assert session.readback()["status"] == "completed"


def test_concurrent_late_records_thread_safety():
    session = D.DispatchSession(TRENCH_SCENARIO["lines"],
                                funds=TRENCH_SCENARIO["funds"],
                                policy=TRENCH_SCENARIO["policy"], seed=11)

    def add_ban():
        session.submit_late_bans([{"a": "L5", "b": "L6", "reason": "线程晚到记录"}])

    threads = [threading.Thread(target=add_ban) for _ in range(10)]
    for thread in threads:
        thread.start()
    session.reveal_next()  # 与晚到记录并发的首揭
    for thread in threads:
        thread.join()
    session.reveal_next()
    session.reveal_next()
    rb = session.readback()
    assert rb["status"] == "completed"
    assert len(rb["late_records"]) == 10
    assert D.check_spec_compliance(rb)["six_lines_no_recheck"]
    # 账本金额非负且与记工一致
    assert rb["funds_remaining"]["excavation"] >= 0


# --------------------------------------------------------------------------- #
# 7. 按签号回读 & 300ms
# --------------------------------------------------------------------------- #


def test_readback_by_sign_no_returns_chance_and_occupied():
    result = D.run_dispatch(**CONFLICT_SCENARIO)
    session = D.SessionStore  # 仅引用，确保仓库类可用
    assert session is not None
    # 一站式结果本身带全部签回读
    for night in result["nights"]:
        assert 0.0 <= night["chance"] <= 1.0
        assert set(night["occupied"]) == {"excavation", "flood", "total"}
    signs = {t["签号"]: t for t in result["tickets"]}
    night1_sign = result["nights"][0]["sign_no"]
    assert signs[night1_sign]["机会"] == result["nights"][0]["chance"]
    assert signs[night1_sign]["占款"]["合计"] == result["nights"][0]["occupied"]["total"]
    with pytest.raises(D.TicketNotFound):
        D.DispatchSession(TRENCH_SCENARIO["lines"]).read_ticket("NOPE")


def test_pairing_always_under_300ms():
    scenarios = [
        (TRENCH_SCENARIO["lines"], TRENCH_SCENARIO["policy"], TRENCH_SCENARIO["funds"], ()),
        (DEPRESSION_SCENARIO["lines"], DEPRESSION_SCENARIO["policy"],
         DEPRESSION_SCENARIO["funds"], [{"a": "L1", "b": "L2"}]),
        (CONFLICT_SCENARIO["lines"], CONFLICT_SCENARIO["policy"],
         CONFLICT_SCENARIO["funds"], CONFLICT_SCENARIO["forbidden"]),
    ]
    for lines, policy, funds, bans in scenarios:
        started = time.perf_counter()
        plan = D.plan_dispatch(lines, policy=policy, funds=funds, forbidden=bans)
        wall_ms = (time.perf_counter() - started) * 1000
        assert plan["elapsed_ms"] < D.MAX_PAIRING_MS
        assert wall_ms < 300.0
        assert plan["within_deadline"] is True
    result = D.run_dispatch(**CONFLICT_SCENARIO)
    assert result["max_plan_ms"] < 300.0
    assert result["within_300ms"] is True


def test_repeated_planning_latency_stable():
    for _ in range(100):
        plan = D.plan_dispatch(CONFLICT_SCENARIO["lines"],
                               policy=CONFLICT_SCENARIO["policy"],
                               funds=CONFLICT_SCENARIO["funds"])
        assert plan["elapsed_ms"] < 300


# --------------------------------------------------------------------------- #
# 8. 随机情景性质测试
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("trial", range(60))
def test_random_scenarios_always_satisfy_invariants(trial):
    rng = random.Random(1000 + trial)
    trenches = (["G1", "G2", "G3"] * 2) if trial % 2 else [f"G{rng.randint(1, 4)}" for _ in range(6)]
    depressions = ["D1", "D2", "D3"]
    lines = []
    for i in range(6):
        lines.append({
            "id": f"R{i+1}",
            "trench": trenches[i] if rng.random() < 0.8 else None,
            "depression": depressions[rng.randrange(3)] if rng.random() < 0.8 else None,
            "dig_fee": rng.randint(0, 30),
        })
    bans = [{"a": f"R{i+1}", "b": f"R{j+1}"}
            for i in range(6) for j in range(i + 1, 6) if rng.random() < 0.12]
    preserve = rng.choice(["auto", "excavation", "flood"])
    try:
        plan = D.plan_dispatch(
            lines, forbidden=bans,
            policy={"trench_open_fee": rng.randint(20, 200),
                    "same_depression_loss": rng.randint(50, 800)},
            funds={"excavation": 10**9, "flood": 10**9},
            preserve=preserve, seed=trial,
        )
    except D.NoFeasibleMatching:
        pytest.skip("随机禁停图导致无合法匹配，符合预期分支")
    banned = {tuple(sorted((b["a"], b["b"]))) for b in bans}
    assert len(plan["tickets"]) == 3
    flat = sorted(x for t in plan["tickets"] for x in t["pair"])
    assert flat == [f"R{i+1}" for i in range(6)]
    for ticket in plan["tickets"]:
        assert tuple(sorted(ticket["pair"])) not in banned
    cert = plan["certification"]
    if cert["mode"] == "excavation_priority":
        assert plan["objectives"]["avg_excavation"] == cert["minima"]["avg_excavation"]
    elif cert["mode"] == "flood_priority":
        assert plan["objectives"]["flood_loss"] == cert["minima"]["flood_loss"]
    else:
        assert cert["mode"] == "joint_minimum"


# --------------------------------------------------------------------------- #
# 9. HTTP 接口（不启动 lifespan，因此不依赖 PostgreSQL/Redis）
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="module")
def client():
    from src.app import app
    return TestClient(app)


def _http_payload(**overrides):
    payload = {
        "lines": CONFLICT_SCENARIO["lines"],
        "forbidden": CONFLICT_SCENARIO["forbidden"],
        "late_bans": CONFLICT_SCENARIO["late_bans"],
        "funds": {"excavation_fund": 2000.0, "flood_reserve": 600.0},
        "policy": CONFLICT_SCENARIO["policy"],
        "preserve": "auto",
        "seed": 20261209,
    }
    payload.update(overrides)
    return payload


def test_http_rule_and_demo(client):
    resp = client.get("/api/dispatch/rule")
    assert resp.status_code == 200
    assert resp.json()["deadline_ms"] == 300
    demo = client.get("/api/dispatch/demo")
    assert demo.status_code == 200
    assert demo.json()["spec_compliance"]["six_lines_no_recheck"] is True


def test_http_plan_and_run(client):
    resp = client.post("/api/dispatch/plans", json=_http_payload(late_bans=[]))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body["tickets"]) == 3
    assert body["invariants"]["within_300ms"] is True

    run = client.post("/api/dispatch/runs", json=_http_payload())
    assert run.status_code == 200, run.text
    data = run.json()
    assert data["spec_compliance"]["three_nights_one_pair_each"] is True
    assert len(data["nights"]) == 3


def test_http_session_reveal_and_ticket_readback(client):
    created = client.post("/api/dispatch/sessions", json=_http_payload(late_bans=[]))
    assert created.status_code == 201, created.text
    session_id = created.json()["session_id"]

    reveal = client.post(f"/api/dispatch/sessions/{session_id}/reveal",
                         json={"late_bans": [{"a": "GW-05", "b": "GW-06"}],
                               "draw_seed": 5})
    assert reveal.status_code == 200, reveal.text
    sign_no = reveal.json()["reveal"]["revealed"]["签号"]
    assert sign_no == "Q03"

    ticket = client.get(f"/api/dispatch/sessions/{session_id}/tickets/{sign_no}")
    assert ticket.status_code == 200
    tdata = ticket.json()["ticket"]
    assert tdata["机会"] == 0.333333
    assert tdata["占款"]["合计"] == 620.0

    missing = client.get("/api/dispatch/sessions/DS-nope/tickets/Q01")
    assert missing.status_code == 404
    bad_session = client.get("/api/dispatch/sessions/DS-nope")
    assert bad_session.status_code == 404

    for _ in range(2):
        assert client.post(f"/api/dispatch/sessions/{session_id}/reveal", json={}).status_code == 200
    done = client.get(f"/api/dispatch/sessions/{session_id}")
    assert done.status_code == 200
    assert done.json()["status"] == "completed"


def test_http_validation_errors(client):
    bad = _http_payload(lines=CONFLICT_SCENARIO["lines"][:5])
    resp = client.post("/api/dispatch/plans", json=bad)
    assert resp.status_code == 422
    shortfall = _http_payload(
        preserve="excavation",
        funds={"excavation_fund": 2000.0, "flood_reserve": 10.0},
        late_bans=[],
    )
    resp = client.post("/api/dispatch/plans", json=shortfall)
    assert resp.status_code == 409
    assert resp.json()["code"] == "reserve_shortfall"


def test_workflow_endpoint_exposes_dispatch_rule(client):
    resp = client.get("/api/workflow")
    assert resp.status_code == 200
    assert resp.json()["dispatch"]["deadline_ms"] == 300


# --------------------------------------------------------------------------- #
# 10. CLI 演示脚本
# --------------------------------------------------------------------------- #


def test_demo_script_runs_and_reports_compliance():
    script = BACKEND_DIR / "scripts" / "demo_dispatch.py"
    proc = subprocess.run(
        [sys.executable, str(script)],
        cwd=str(BACKEND_DIR), capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert all(payload["spec_compliance"].values())
    assert len(payload["nights"]) == 3
    assert payload["within_300ms"] is True
