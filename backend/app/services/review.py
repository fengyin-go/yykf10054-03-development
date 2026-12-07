"""人工研判领域服务：复核低置信度预测，并固化研判当时关联的模型部署版本。

研判登记时按「原预测项（预测编号）」回查诊断预测，把该预测实际执行的模型版本与
故障结论快照到研判记录上。此后模型发布或回退都不会改写历史研判，重新打开详情时
两处（诊断预测详情、人工研判历史）看到的部署版本与故障结论始终同源，不会出现
「标成版本 B 却给出版本 A 的轴承结果」的错配。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService, DomainError
from app.store import store


class ReviewService(BaseModuleService):
    MODULE = "review"
    ENTITY = "研判"
    OPERATION_TERM = "研判确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "研判编号", "原预测项", "研判意见", "最终结论",
        "关联模型版本", "模型记录", "原预测故障", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["研判编号", "原预测项", "研判意见"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"研判确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def validate_create(self, values: dict[str, Any]) -> None:
        编号 = str(values.get("研判编号") or "").strip()
        if 编号 and any(row.get("研判编号") == 编号 for row in store.rows(self.MODULE)):
            raise DomainError(f"研判编号「{编号}」已存在")
        prediction = self._find_prediction(str(values.get("原预测项") or "").strip())
        if prediction is None:
            raise DomainError("原预测项不存在，请填写已受理的诊断预测编号")
        if not prediction.get("模型版本"):
            raise DomainError("该诊断预测尚未受理推断，没有可关联的模型版本，暂不能研判")

    def after_create(self, entry: dict[str, Any]) -> None:
        # validate_create 已在 review 事务外完成跨模块回查；这里再取一次做快照。
        prediction = self._find_prediction(str(entry.get("原预测项") or "").strip())
        if prediction is not None:
            # 快照：研判与当时的预测、模型版本、故障结论绑定，后续回退不改写历史。
            entry["关联模型版本"] = prediction.get("模型版本", "")
            entry["模型记录"] = prediction.get("模型记录")
            entry["原预测故障"] = prediction.get("预测故障", "")
            if not entry.get("最终结论"):
                entry["最终结论"] = prediction.get("预测故障", "")
        entry.setdefault("关联模型版本", "")
        entry.setdefault("模型记录", None)
        entry.setdefault("原预测故障", "")

    def _find_prediction(self, prediction_code: str) -> dict[str, Any] | None:
        if not prediction_code:
            return None
        return next(
            (row for row in store.rows("prediction") if row.get("预测编号") == prediction_code),
            None,
        )
