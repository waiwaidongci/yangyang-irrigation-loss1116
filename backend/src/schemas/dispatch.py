"""派查配签接口的请求校验模型（与 ``src.domain.dispatch`` 的入参对齐）。"""

from pydantic import BaseModel, ConfigDict, Field


class DispatchLineIn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._\-]+$")
    trench: str | None = Field(default=None, max_length=64)
    depression: str | None = Field(default=None, max_length=64)
    dig_fee: float = Field(default=0.0, ge=0, le=1_000_000_000)


class BanIn(BaseModel):
    """一条禁同停记录（初始或晚到）。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    a: str = Field(min_length=1, max_length=64)
    b: str = Field(min_length=1, max_length=64)
    reason: str | None = Field(default=None, max_length=300)


class FundsIn(BaseModel):
    """两笔钱：开挖费钱袋与同淹损失备用金。"""

    model_config = ConfigDict(extra="forbid")

    excavation_fund: float = Field(default=10_000.0, ge=0, le=1e12)
    flood_reserve: float = Field(default=10_000.0, ge=0, le=1e12)


class CostPolicyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trench_open_fee: float = Field(default=100.0, ge=0, le=1e12)
    same_depression_loss: float = Field(default=300.0, ge=0, le=1e12)
    depression_loss: dict[str, float] = Field(default_factory=dict)
    # 键形如 "GW-01|GW-02"，值为该对的显式报价（覆盖属性推导）。
    pair_excavation: dict[str, float] = Field(default_factory=dict)
    pair_flood: dict[str, float] = Field(default_factory=dict)


class DispatchRequest(BaseModel):
    """六根同分支线的配签/三晚派查请求。"""

    model_config = ConfigDict(extra="forbid")

    lines: list[DispatchLineIn] = Field(min_length=6, max_length=6)
    forbidden: list[BanIn] = Field(default_factory=list)
    late_bans: list[BanIn] = Field(default_factory=list)
    funds: FundsIn = Field(default_factory=FundsIn)
    policy: CostPolicyIn | None = None
    preserve: str = Field(default="auto", max_length=32)
    seed: int | None = Field(default=None, ge=0, le=2**63 - 1)


class RevealRequest(BaseModel):
    """一次揭签请求，可携带同一并发窗口晚到的禁停记录。"""

    model_config = ConfigDict(extra="forbid")

    late_bans: list[BanIn] = Field(default_factory=list)
    draw_seed: int | None = Field(default=None, ge=0, le=2**63 - 1)


class LateBanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    records: list[BanIn] = Field(min_length=1, max_length=200)
