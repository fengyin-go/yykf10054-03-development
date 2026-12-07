"""诊断模型领域服务：登记模型版本，并办理发布、回退与短时失败的运行操作。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.engine import (
    DEPLOY_DRAFT,
    DEPLOY_STANDBY,
    RUN_FAILED,
    RUN_HEALTHY,
    registry,
)
from app.services.base import BaseModuleService, DomainError
from app.store import store


class ModelService(BaseModuleService):
    MODULE = "model"
    ENTITY = "模型"
    OPERATION_TERM = "模型确认"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "模型版本", "训练日期", "准确率值", "部署状态", "运行状态",
        "故障判定规则", "停用时间", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["模型版本", "训练日期", "准确率值", "故障判定规则"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"模型确认": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录", "标记失败"]
    # 运行操作不走通用状态机，由引擎按部署状态办理。
    DEPLOY_ACTIONS = ("发布模型", "回退版本", "标记失败", "恢复运行")

    def after_create(self, entry: dict[str, Any]) -> None:
        # 部署/运行状态只能经发布、回退等动作改变，登记时一律重置，忽略表单注入值。
        entry["部署状态"] = DEPLOY_DRAFT
        entry["运行状态"] = RUN_HEALTHY
        entry["停用时间"] = ""
        entry["abnormal"] = False

    def after_action(self, entry: dict[str, Any], action: str) -> None:
        if action == "撤回记录":
            # 撤回后不再是可运行版本：退出部署、清除失败标记，后续推断不会再选到它。
            entry["部署状态"] = DEPLOY_DRAFT
            entry["运行状态"] = RUN_HEALTHY
            entry["停用时间"] = _now()
            entry["abnormal"] = False

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        # 部署类动作由注册表在 model 模块自己的事务里办理，不能再套一层通用写事务，
        # 否则同模块嵌套事务会争抢 SQLite 写锁。
        if action in self.DEPLOY_ACTIONS:
            return self._run_action(entry_id, action)
        return super().run_action(entry_id, action)

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action in self.DEPLOY_ACTIONS:
            engine_call = {
                "发布模型": registry.publish,
                "回退版本": registry.rollback,
                "标记失败": registry.mark_failed,
                "恢复运行": registry.recover,
            }[action]
            entry, message = engine_call(entry_id)
            if entry is None:
                # 部署规则不满足：按领域错误回执，不改变任何记录。
                raise DomainError(message)
            return entry, message
        return super()._run_action(entry_id, action)

    def active_version(self) -> dict[str, Any] | None:
        """供诊断预测等模块读取当前实际承接推断的模型版本。"""
        return registry.active_model()

    def domain_snapshot(self) -> dict[str, Any]:
        snapshot = super().domain_snapshot()
        rows = store.rows(self.MODULE)
        active = registry.active_model()
        snapshot.update(
            {
                "artifact": "模型部署状态记录",
                "abnormal": sum(1 for row in rows if row.get("运行状态") == RUN_FAILED),
                "active_version": active["模型版本"] if active else "",
                "standby_versions": [
                    row["模型版本"]
                    for row in rows if row.get("部署状态") == DEPLOY_STANDBY
                ],
            }
        )
        return snapshot


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
