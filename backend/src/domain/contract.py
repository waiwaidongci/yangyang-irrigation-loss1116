"""Input contract for 灌溉支线漏损筛查."""
from pydantic import BaseModel, ConfigDict, Field


SLUG = 'yangyang-irrigation-loss'
TITLE = '灌溉支线漏损筛查'
METHOD = '直方图梯度提升'
TEAM = '柳汀市园林节水小组'
WORKFLOW = '结合停灌末端压差、夜间基流和表龄，将稀少的核实漏损工单用于支线核查排序。'
DOWNSTREAM = '向养护班下发阀区优先序及漏损预测的召回和精确率。'
RESOURCE = 'valve-zones'
SAMPLE_FILE = 'greenway-valves-w32.csv'
MIN_ROWS = 35


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False, strict=True)
    id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    night_flow: float = Field(ge=0, le=50)
    pressure_drop: float = Field(ge=0, le=90)
    soil_delta: float = Field(ge=-20, le=60)
    meter_age: float = Field(ge=0, le=20)
    confirmed_loss: int = Field(ge=0, le=1)


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    iterations: int = Field(40, ge=12, le=100)


def normalize(rows):
    identifiers = {row["id"] for row in rows}
    if len(identifiers) != len(rows):
        raise ValueError("Observation IDs must be unique within a batch.")
    return rows
