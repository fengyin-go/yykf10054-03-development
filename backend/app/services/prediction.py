"""诊断预测领域服务：受理值班请求并按实际模型版本执行推断。

推断分两步办理，保证一次推断只能记录一个实际执行的模型版本：

1. 「受理诊断」：从部署注册表固化一个模型版本快照，预测进入「推断中」，
   此后发布、回退、停用其它版本都不影响这次推断；
2. 「完成推断」：用开始时固化的快照计算故障类别与置信度，并据此决定直接确认
   还是转入人工研判。

若固化的版本在推断期间被标记为短时运行失败，完成时会用同一版本号重新取快照：
版本仍存在则按该版本出结论（保持「版本号—结论」一致）；版本已被撤回则自动
改派到当前可运行版本，确保值班员始终能取到可用的推断结果。

部署状态的写入（发布/回退/自动切换）由注册表在 model 模块自己的事务里提交，
必须在 prediction 写事务开启之前完成，避免跨模块嵌套事务争抢 SQLite 写锁。
"""
from __future__ import annotations

from typing import Any

from app.engine import (
    INFERENCE_DONE,
    INFERENCE_DRAFT,
    INFERENCE_REVIEW,
    INFERENCE_RUNNING,
    REVIEW_THRESHOLD,
    RUN_FAILED,
    ModelVariantSpec,
    registry,
)
from app.services.base import BaseModuleService, DomainError
from app.store import store


class PredictionService(BaseModuleService):
    MODULE = "prediction"
    ENTITY = "预测"
    OPERATION_TERM = "预测确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "预测编号", "设备编号", "故障现象", "预测故障", "置信度值",
        "模型版本", "模型记录", "是否人工研判", "受理时间", "完成时间", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["预测编号", "设备编号", "故障现象"]
    STATUS_ORDER = [INFERENCE_DRAFT, INFERENCE_RUNNING, INFERENCE_DONE, INFERENCE_REVIEW, "已撤回"]
    ACTION_RULES = {"撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
    INFERENCE_ACTIONS = ("受理诊断", "完成推断")

    def after_create(self, entry: dict[str, Any]) -> None:
        # 推断结果与版本只能经「受理诊断/完成推断」产生，登记时一律清空，忽略表单注入值。
        entry["预测故障"] = ""
        entry["置信度值"] = ""
        entry["模型版本"] = ""
        entry["模型记录"] = None
        entry["是否人工研判"] = "否"
        entry["受理时间"] = ""
        entry["完成时间"] = ""
        entry["abnormal"] = False

    def validate_create(self, values: dict[str, Any]) -> None:
        编号 = str(values.get("预测编号") or "").strip()
        if 编号 and any(row.get("预测编号") == 编号 for row in store.rows(self.MODULE)):
            raise DomainError(f"预测编号「{编号}」已存在，人工研判需要唯一编号关联原预测")

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        # 推断动作内部自行管理 prediction 与 model 两类事务，绕开基类的统一写事务，
        # 避免跨模块/同模块嵌套事务争抢 SQLite 写锁。
        if action in self.INFERENCE_ACTIONS:
            return self._run_action(entry_id, action)
        return super().run_action(entry_id, action)

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action == "受理诊断":
            return self._accept(entry_id)
        if action == "完成推断":
            return self._complete(entry_id)
        with store.edit(self.MODULE):
            return super()._run_action(entry_id, action)

    def _accept(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        # 先在 model 模块事务里选版本（含短时失败时的自动切换），落库后再改预测记录。
        spec, notice = registry.acquire(None)
        if spec is None:
            raise DomainError(notice or "暂无可运行的模型版本，无法受理诊断")

        with store.edit(self.MODULE):
            entry = self._require(entry_id)
            if entry["status"] != INFERENCE_DRAFT:
                raise DomainError(f"预测「{entry['预测编号']}」已受理，不能重复受理")
            # 固化实际承接本次推断的版本；推断期间的发布/回退不会改写这里。
            entry["模型记录"] = spec.model_id
            entry["模型版本"] = spec.模型版本
            entry["status"] = INFERENCE_RUNNING
            entry["pending"] = True
            entry["受理时间"] = _now()

        message = f"预测「{entry['预测编号']}」已由模型版本「{spec.模型版本}」受理"
        if notice:
            message += f"；{notice}"
        return entry, message

    def _complete(self, entry_id: int) -> tuple[dict[str, Any] | None, str]:
        # 推断期间若固化版本短时失败/被撤回，先在 model 事务里决定最终执行版本。
        spec, switched = self._resolve_executing_spec(entry_id)

        with store.edit(self.MODULE):
            entry = self._require(entry_id)
            if entry["status"] != INFERENCE_RUNNING:
                raise DomainError(f"预测「{entry['预测编号']}」不在推断中，无法完成推断")

            result = spec.classify(str(entry.get("故障现象") or ""))
            confidence = float(result["confidence"])
            need_review = confidence < REVIEW_THRESHOLD

            entry["模型记录"] = spec.model_id
            entry["模型版本"] = spec.模型版本
            entry["预测故障"] = result["category"]
            entry["置信度值"] = confidence
            entry["是否人工研判"] = "是" if need_review else "否"
            entry["status"] = INFERENCE_REVIEW if need_review else INFERENCE_DONE
            entry["pending"] = need_review
            entry["abnormal"] = need_review
            entry["完成时间"] = _now()

        message = (
            f"预测「{entry['预测编号']}」完成推断：模型版本「{spec.模型版本}」"
            f"给出故障类别「{result['category']}」、置信度 {confidence:.3f}"
        )
        if switched:
            message += "（原固化版本短时不可用，已改派该可运行版本执行）"
        if need_review:
            message += f"，置信度低于 {REVIEW_THRESHOLD}，转入人工研判"
        return entry, message

    def _resolve_executing_spec(
        self, entry_id: int
    ) -> tuple[ModelVariantSpec, bool]:
        """确定完成推断时实际执行的版本，跨模块的部署调整在此独立提交。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            raise DomainError(f"{self.ENTITY} {entry_id} 不存在或已归档")
        pinned_id = int(entry["模型记录"])
        spec = registry.snapshot(pinned_id)
        if spec is not None:
            model = registry.find_model(spec.model_id)
            # 版本仍在、未撤回且未短时失败：严格按受理时固化的版本出结论。
            if (
                model is not None
                and model.get("status") != "已撤回"
                and model.get("运行状态") != RUN_FAILED
            ):
                return spec, False

        # 固化版本已撤回，或处于短时失败：改派当前可运行版本，保证仍有可用推断结果。
        fallback, notice = registry.acquire(None)
        if fallback is None:
            raise DomainError(notice or "原模型版本已不可用，且暂无其它可运行版本")
        return fallback, fallback.model_id != pinned_id

    def _require(self, entry_id: int) -> dict[str, Any]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            raise DomainError(f"{self.ENTITY} {entry_id} 不存在或已归档")
        return entry


def _now() -> str:
    from datetime import datetime

    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
