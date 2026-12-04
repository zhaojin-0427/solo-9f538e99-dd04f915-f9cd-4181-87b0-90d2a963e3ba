"""请求/响应数据模型。

所有毫米字段均使用 ``StrictInt``：只接受 JSON 整数（``120``），
拒绝 ``120.0``、``"120"`` 等，落实“均用整数毫米”。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

# 允许的编号字符：字母数字、下划线、短横、中文
_CODE_PATTERN = r"^[0-9A-Za-z_\-一-鿿]{1,64}$"


class DefectIn(BaseModel):
    """疵段：半开区间 ``[start_mm, end_mm)``，距卷头的整数毫米坐标。"""

    model_config = ConfigDict(extra="forbid")

    start_mm: StrictInt = Field(ge=0, description="疵段起点（含），距卷头的毫米数")
    end_mm: StrictInt = Field(gt=0, description="疵段终点（不含），须大于起点")
    note: str | None = Field(default=None, max_length=200, description="疵段备注")

    @model_validator(mode="after")
    def _check_interval(self) -> "DefectIn":
        if self.end_mm <= self.start_mm:
            raise ValueError("疵段 end_mm 必须大于 start_mm（半开区间 [start, end)）")
        return self


class PatchIn(BaseModel):
    """一片缺片：长度 + 起边在花纹周期内的位置。"""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(pattern=_CODE_PATTERN, description="缺片编号，同卷内唯一，如 CP-01")
    length_mm: StrictInt = Field(gt=0, description="缺片长度（整数毫米），通幅裁剪不涉及幅宽")
    phase_mm: StrictInt = Field(ge=0, description="起边在花纹周期内的位置 s（0 <= s < 周期）")


class RollCreate(BaseModel):
    """录入一卷布及其疵段、最多 10 片缺片。"""

    model_config = ConfigDict(extra="forbid")

    code: str | None = Field(
        default=None, pattern=_CODE_PATTERN, description="布卷编号；省略则自动生成"
    )
    length_mm: StrictInt = Field(gt=0, description="布卷总长（整数毫米）")
    period_mm: StrictInt = Field(gt=0, description="花纹周期（整数毫米）")
    head_mm: StrictInt = Field(
        default=0, ge=0, description="初始卷头位置（毫米）；新卷一般为 0"
    )
    defects: list[DefectIn] = Field(
        default_factory=list, description="录入时已知的疵段列表（半开区间）"
    )
    patches: list[PatchIn] = Field(
        default_factory=list, max_length=10, description="缺片列表，最多 10 片"
    )

    @model_validator(mode="after")
    def _cross_check(self) -> "RollCreate":
        if self.head_mm > self.length_mm:
            raise ValueError("head_mm（卷头位置）不能超过 length_mm（卷长）")
        for d in self.defects:
            if d.end_mm > self.length_mm:
                raise ValueError(
                    f"疵段 [{d.start_mm},{d.end_mm}) 超出布卷长度 {self.length_mm}"
                )
        codes: set[str] = set()
        for p in self.patches:
            if p.phase_mm >= self.period_mm:
                raise ValueError(
                    f"缺片 {p.code} 的 phase_mm={p.phase_mm} 必须满足 0 <= phase < period "
                    f"({self.period_mm})"
                )
            if p.length_mm > self.length_mm - self.head_mm:
                raise ValueError(
                    f"缺片 {p.code} 长度 {p.length_mm} 超过卷头之后的剩余长度 "
                    f"{self.length_mm - self.head_mm}"
                )
            if p.code in codes:
                raise ValueError(f"缺片编号重复：{p.code}")
            codes.add(p.code)
        defect_keys = {(d.start_mm, d.end_mm) for d in self.defects}
        if len(defect_keys) != len(self.defects):
            raise ValueError("疵段列表中存在完全相同的区间")
        return self


class DefectCreate(BaseModel):
    """发单后补报疵段（针对尚未入账的布段；若覆盖已裁片会触发缺片回退）。"""

    model_config = ConfigDict(extra="forbid")

    start_mm: StrictInt = Field(ge=0, description="疵段起点（含）")
    end_mm: StrictInt = Field(gt=0, description="疵段终点（不含），须大于起点")
    note: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def _check_interval(self) -> "DefectCreate":
        if self.end_mm <= self.start_mm:
            raise ValueError("疵段 end_mm 必须大于 start_mm（半开区间 [start, end)）")
        return self


class OrderCreate(BaseModel):
    """排单/发单请求。默认对卷内所有未完成缺片排齐；也可指定子集。"""

    model_config = ConfigDict(extra="forbid")

    patch_codes: list[str] | None = Field(
        default=None,
        max_length=10,
        description="要排入本单的缺片编号；省略=卷内全部待补片。同卷同时只能有一张未交回单。",
    )


class ReportIn(BaseModel):
    """裁工交回：凭单号报告按序列裁下了前 ``cut_count`` 片。"""

    model_config = ConfigDict(extra="forbid")

    cut_count: StrictInt = Field(
        ge=0, description="本次离线已裁下的前几片数量（按裁单 lines[].seq 顺序）；0 表示一片未裁"
    )
    idempotency_key: str | None = Field(
        default=None,
        max_length=128,
        pattern=r"^[0-9A-Za-z_\-:]{1,128}$",
        description="客户端幂等键（如 UUID）；相同键重放返回首次结果",
    )
    note: str | None = Field(default=None, max_length=200, description="交回备注")


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict | list | None = None


# 仅用于 OpenAPI 文档的响应示例类型别名（实际响应为普通 dict）
CutStatus = Literal["planned", "cut_ok", "spoiled"]
