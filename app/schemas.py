"""HTTP 请求体模型。

地址采用宽松但结构化的校验：接受 EVM 风格 ``0x`` + 十六进制，也接受
``alice``、``holder-1`` 这类离线演示地址；service 层会统一 trim + 小写归一。
装备号限定为字母数字与 ``_.:-``，避免路径/注入歧义。
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, AliasChoices, field_validator

_EQ_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$"
_ADDR_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$"
_TXN_NO_PATTERN = r"^[A-Za-z0-9_.:-]{1,32}$"


class SynthesizeIn(BaseModel):
    eq_id: str = Field(..., min_length=1, max_length=64, pattern=_EQ_ID_PATTERN,
                       description="装备号，全局唯一")
    name: str = Field(..., min_length=1, max_length=128, description="装备名称")
    initial_holder: str = Field(..., min_length=1, max_length=128, pattern=_ADDR_PATTERN,
                                description="期初持有人地址")
    operator: str = Field(..., min_length=1, max_length=128, pattern=_ADDR_PATTERN,
                          description="操作地址；合成时必须与期初持有人一致")


class AttachIn(BaseModel):
    child_eq_id: str = Field(..., pattern=_EQ_ID_PATTERN,
                             description="要装入的最外层装备（子件根）")
    parent_eq_id: str = Field(..., pattern=_EQ_ID_PATTERN,
                              description="接收它的容器装备")
    operator: str = Field(..., pattern=_ADDR_PATTERN, description="操作地址")


class DetachIn(BaseModel):
    eq_id: str = Field(..., pattern=_EQ_ID_PATTERN,
                        description="要拆出的装备；它及其下属装备一起成为新的最外层整包")
    operator: str = Field(..., pattern=_ADDR_PATTERN, description="操作地址")


class TransferIn(BaseModel):
    root_eq_id: str = Field(..., pattern=_EQ_ID_PATTERN,
                             description="要整包过户的最外层装备号")
    operator: str = Field(..., pattern=_ADDR_PATTERN, description="过户操作地址，须为入账时点持有人")
    to_address: str = Field(..., min_length=1, max_length=128, pattern=_ADDR_PATTERN,
                            description="受让方地址")
    royalty_amount: int | None = Field(
        default=None,
        ge=1,
        validation_alias=AliasChoices("royalty_amount", "royalty", "royalty_units", "pending_royalty"),
        description="可选：本笔整包出售的待分版税总额，代币最小单位的正整数；"
                    "按成交时点包内装备均分（根件算一份），尾差按装备号升序每件补一，"
                    "再按各件期初持有人地址合计。不填则为普通过户，不产生分账。",
    )

    @field_validator("royalty_amount", mode="before")
    @classmethod
    def _royalty_must_be_plain_int(cls, value: Any) -> Any:
        # 布尔是 int 的子类，显式拒绝 true/false，避免把 1/0 误当版税金额。
        if isinstance(value, bool):
            raise ValueError("royalty_amount 必须是正整数（代币最小单位），不能是布尔值")
        return value


class RoyaltyClaimIn(BaseModel):
    """版税领款请求：收款人凭自己的地址 + 成交流水号领款。"""

    txn_no: str = Field(
        ...,
        min_length=1,
        max_length=32,
        pattern=_TXN_NO_PATTERN,
        validation_alias=AliasChoices("txn_no", "transaction_no", "deal_txn_no", "txn"),
        description="带待分版税的成交流水号，如 TX-00000026",
    )
    address: str = Field(
        ...,
        min_length=1,
        max_length=128,
        pattern=_ADDR_PATTERN,
        validation_alias=AliasChoices("address", "payee", "payee_address", "claimant", "holder"),
        description="领款地址（各装备期初持有人地址之一；服务端 trim + 小写归一）",
    )
