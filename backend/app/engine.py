"""模型版本运行时：按具体部署版本执行推断，并管理可运行版本的发布/回退。

关键约定：

- 推断结果（故障类别、置信度）由实际执行的模型版本决定，同一段现象描述在不同版本下
  可以得到不同结论（例如「啸叫」在版本 A 判为轴承故障、在版本 B 判为电气故障）。
- 一次推断在开始时固化一个模型版本快照（``ModelVariantSpec``），推断过程中发布、
  回退或停用其它版本都不会改写该快照；同一次推断只能记录一个实际执行的模型版本。
- 版本的登记状态（草稿/待确认/已确认/已撤回）由模型服务维护，本模块只管理「可运行
  版本」的部署状态（待机/服务中）与运行状态（正常/短时失败），数据落在 model 模块的
  记录上，保证回退后历史推断仍能核对当时的版本与结论。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.store import store

# 登记后尚未发布的模型版本所处的部署状态。
DEPLOY_DRAFT = "未发布"
# 可运行但未对外提供服务的版本，回退目标从这一类版本中挑选。
DEPLOY_STANDBY = "待机"
# 正在承接新推断的版本，全量同一时刻只允许一个。
DEPLOY_ACTIVE = "服务中"

# 运行状态：正常 / 短时运行失败（可恢复，也可直接回退）。
RUN_HEALTHY = "正常"
RUN_FAILED = "短时失败"

# 推断生命周期。
INFERENCE_DRAFT = "草稿"
INFERENCE_RUNNING = "推断中"
INFERENCE_DONE = "已完成"
INFERENCE_REVIEW = "待人工研判"

# 低于该置信度的结论不直接采信，转入人工研判。
REVIEW_THRESHOLD = 0.6


@dataclass(frozen=True)
class ModelVariantSpec:
    """某个模型版本在推断开始瞬间的可执行快照。"""

    model_id: int
    模型版本: str
    判定规则: tuple[tuple[str, tuple[str, ...]], ...]

    def classify(self, text: str) -> dict[str, Any]:
        """按本版本的判定规则给出故障类别与置信度，结论与版本严格绑定。"""
        lowered = (text or "").lower()
        scores: dict[str, int] = {}
        for category, keywords in self.判定规则:
            hit = sum(1 for word in keywords if word.lower() in lowered)
            if hit:
                scores[category] = hit
        if not scores:
            return {"category": "未知", "confidence": 0.0}
        total = sum(scores.values())
        category = max(scores, key=scores.get)
        return {
            "category": category,
            "confidence": round(scores[category] / total, 3),
        }


def parse_rules(raw: Any) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """把登记时填写的判定规则文本解析成「故障类别 -> 关键词」表。

    每行形如 ``轴承故障=振动异常,磨损,啸叫``；解析失败或为空时返回空规则，
    该版本执行推断只会得到「未知」，因此发布前必须配置规则。
    """
    if not isinstance(raw, str):
        return ()
    rules: list[tuple[str, tuple[str, ...]]] = []
    for line in raw.replace("；", "\n").replace(";", "\n").splitlines():
        line = line.strip()
        if not line or "=" not in line:
            continue
        category, words = line.split("=", 1)
        category = category.strip()
        keywords = tuple(w.strip() for w in words.replace("，", ",").split(",") if w.strip())
        if category and keywords:
            rules.append((category, keywords))
    return tuple(rules)


def spec_from_model(row: dict[str, Any]) -> ModelVariantSpec:
    return ModelVariantSpec(
        model_id=int(row["id"]),
        模型版本=str(row["模型版本"]),
        判定规则=parse_rules(row.get("故障判定规则")),
    )


class DeploymentRegistry:
    """可运行诊断模型版本的发布、回退与推断路由，状态持久化在 model 模块记录中。"""

    MODULE = "model"

    # ---- 记录查询 -------------------------------------------------------

    def _models(self) -> list[dict[str, Any]]:
        return store.rows(self.MODULE)

    def _runnable(self) -> list[dict[str, Any]]:
        # 已撤回的登记记录不再是可运行版本，任何选择路径都要排除。
        return [row for row in self._models() if row.get("status") != "已撤回"]

    def find_model(self, model_id: int) -> dict[str, Any] | None:
        return store.find(self.MODULE, model_id)

    def active_model(self) -> dict[str, Any] | None:
        return next(
            (row for row in self._runnable() if row.get("部署状态") == DEPLOY_ACTIVE),
            None,
        )

    def latest_standby(self) -> dict[str, Any] | None:
        """最近一次被停用、当前仍可正常运行的待机版本，作为回退/自动切换首选。

        已撤回或短时运行失败的版本不会被选中，避免把不可用版本重新提升为服务版本。
        """
        candidates = [
            row for row in self._runnable()
            if row.get("部署状态") == DEPLOY_STANDBY and row.get("运行状态") == RUN_HEALTHY
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda row: (row.get("停用时间") or "", int(row["id"])))

    # ---- 发布 / 回退 / 运行状态 ----------------------------------------

    def _mutate(self, fn):
        """在 model 模块自己的写事务里执行变更。

        推断服务持有 prediction 事务时也会调用注册表，跨模块写入必须开独立事务，
        否则改动只落在只读快照上、提交时被丢弃。
        """
        with store.edit(self.MODULE):
            return fn()

    @staticmethod
    def _sync_abnormal(row: dict[str, Any]) -> None:
        # 概览按 abnormal 汇总异常量，模型异常即短时运行失败。
        row["abnormal"] = row.get("运行状态") == RUN_FAILED

    def publish(self, model_id: int) -> tuple[dict[str, Any] | None, str]:
        def change():
            row = self.find_model(model_id)
            if row is None:
                return None, f"模型 {model_id} 不存在或已归档"
            if row.get("部署状态") == DEPLOY_ACTIVE:
                return None, f"模型版本「{row['模型版本']}」已经是当前服务版本，无需重复发布"
            if row.get("运行状态") == RUN_FAILED:
                return None, (
                    f"模型版本「{row['模型版本']}」短时运行失败尚未恢复，"
                    "请先恢复运行或回退到其它可运行版本"
                )
            if not parse_rules(row.get("故障判定规则")):
                return None, f"模型版本「{row['模型版本']}」缺少可用的故障判定规则，不能发布"

            active = self.active_model()
            if active is not None:
                active["部署状态"] = DEPLOY_STANDBY
                active["停用时间"] = _now()
                self._sync_abnormal(active)
            row["部署状态"] = DEPLOY_ACTIVE
            row["运行状态"] = RUN_HEALTHY
            row["停用时间"] = ""
            self._sync_abnormal(row)
            return row, (
                f"模型版本「{row['模型版本']}」已发布，"
                + (f"原版本「{active['模型版本']}」转入待机" if active is not None
                   else "开始承接新的诊断推断")
            )

        return self._mutate(change)

    def rollback(self, model_id: int | None = None) -> tuple[dict[str, Any] | None, str]:
        """回退：停用当前服务版本，把最近可用的待机版本重新发布。

        - 在当前服务版本上办理（``model_id`` 指向服务中版本，或为空）：回退到最近一个
          健康的待机版本；
        - 在某个待机版本上办理（``model_id`` 指向待机版本）：把该版本指定为回退目标。

        正在使用旧版本执行的推断持有版本快照，不受回退影响；回退只改变此后新受理的
        推断所使用的版本。
        """

        def change():
            active = self.active_model()
            if active is None:
                return None, "当前没有服务中的模型版本，无法回退"

            if model_id is not None and model_id != int(active["id"]):
                target = self.find_model(model_id)
                if target is None:
                    return None, f"模型 {model_id} 不存在或已归档"
                if target.get("部署状态") != DEPLOY_STANDBY or target.get("运行状态") != RUN_HEALTHY:
                    return None, f"模型版本「{target['模型版本']}」当前不可运行，不能作为回退目标"
            else:
                target = self.latest_standby()
                if target is None:
                    return None, "没有可回退的待机模型版本"

            active_name = active["模型版本"]
            active["部署状态"] = DEPLOY_STANDBY
            active["运行状态"] = RUN_HEALTHY
            active["停用时间"] = _now()
            target["部署状态"] = DEPLOY_ACTIVE
            target["停用时间"] = ""
            self._sync_abnormal(active)
            self._sync_abnormal(target)
            return target, (
                f"已回退到模型版本「{target['模型版本']}」，"
                f"原版本「{active_name}」转入待机；已完成推断保留当时的实际版本记录"
            )

        return self._mutate(change)

    def mark_failed(self, model_id: int) -> tuple[dict[str, Any] | None, str]:
        def change():
            row = self.find_model(model_id)
            if row is None:
                return None, f"模型 {model_id} 不存在或已归档"
            if row.get("部署状态") != DEPLOY_ACTIVE:
                return None, "只有服务中的模型版本可以登记短时运行失败"
            row["运行状态"] = RUN_FAILED
            # 登记失败时间，供回退/自动切换时按停用先后挑选健康待机版本。
            row["停用时间"] = _now()
            self._sync_abnormal(row)
            return row, f"模型版本「{row['模型版本']}」已标记为短时运行失败"

        return self._mutate(change)

    def recover(self, model_id: int) -> tuple[dict[str, Any] | None, str]:
        def change():
            row = self.find_model(model_id)
            if row is None:
                return None, f"模型 {model_id} 不存在或已归档"
            if row.get("运行状态") != RUN_FAILED:
                return None, "该模型版本当前并未处于短时运行失败状态"
            row["运行状态"] = RUN_HEALTHY
            self._sync_abnormal(row)
            return row, f"模型版本「{row['模型版本']}」已恢复正常运行"

        return self._mutate(change)

    # ---- 推断路由 -------------------------------------------------------

    def acquire(self, preferred_id: int | None = None) -> tuple[ModelVariantSpec | None, str]:
        """为一次新受理的推断选定并固化模型版本快照。

        优先使用服务中且运行正常的版本；服务版本短时失败时，先把它降为待机，再自动
        路由到最近可用的健康待机版本并将其提升为服务版本，保证模型发布失败期间值班员
        仍能取到可用的推断结果。
        """
        active = self.active_model()
        if active is not None and active.get("运行状态") == RUN_HEALTHY:
            return spec_from_model(active), ""

        def change():
            current_active = self.active_model()
            standby = self.latest_standby()
            if standby is None:
                return None, "没有可运行的诊断模型版本，请先发布模型后再受理诊断"
            if current_active is not None:
                # 服务版本短时失败：先降为待机并登记停用时间，再提升健康待机版本。
                current_active["部署状态"] = DEPLOY_STANDBY
                current_active["停用时间"] = _now()
                self._sync_abnormal(current_active)
            standby["部署状态"] = DEPLOY_ACTIVE
            standby["停用时间"] = ""
            self._sync_abnormal(standby)
            reason = (
                f"服务版本「{current_active['模型版本']}」短时运行失败，"
                if current_active is not None else ""
            )
            return spec_from_model(standby), f"{reason}已自动切换到模型版本「{standby['模型版本']}」"

        return self._mutate(change)

    def snapshot(self, model_id: int) -> ModelVariantSpec | None:
        """按推断开始时记录的版本号取回快照；版本被撤回或删除则返回 None。"""
        row = self.find_model(model_id)
        if row is None:
            return None
        return spec_from_model(row)


def _now() -> str:
    from datetime import datetime

    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# 单例：服务层共享同一个注册表，状态本身仍持久化在 store 的 model 模块中。
registry = DeploymentRegistry()
