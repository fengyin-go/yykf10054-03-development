# 诊断模型版本发布/回退与带版本推断的领域测试。
# 覆盖：A/B 版本切换、在途推断版本固化、短时失败回退、推断与研判的版本留痕。
import pytest

from app.seed import SEED_ROWS
from app.services import SERVICES
from app.services.base import DomainError
from app.store import store

RESET_MODULES = ("model", "prediction", "review")
HOWL = "巡检现场听到啸叫"


@pytest.fixture()
def reset_domain():
    """每个用例前把模型/预测/研判三张表恢复到示例数据，避免用例间相互污染。"""
    for module in RESET_MODULES:
        with store.edit(module):
            store.rows(module)[:] = [dict(row) for row in SEED_ROWS[module]]
    yield


@pytest.fixture()
def svc(reset_domain):
    return {
        "model": SERVICES["model"],
        "prediction": SERVICES["prediction"],
        "review": SERVICES["review"],
    }


def make_prediction(pred_svc, code: str, phenomenon: str = HOWL):
    entry, missing = pred_svc.create_entry(
        {"预测编号": code, "设备编号": f"DEV-{code}", "故障现象": phenomenon}
    )
    assert not missing
    return entry


def test_seed_versions_are_runnable(svc):
    models = {row["模型版本"]: row for row in svc["model"].list_entries(size=10)[0]}
    assert models["diag-v1.0-A"]["部署状态"] == "服务中"
    assert models["diag-v1.1-B"]["部署状态"] == "未发布"


def test_publish_b_switches_new_inference_but_keeps_inflight_on_a(svc):
    model_svc, pred_svc = svc["model"], svc["prediction"]

    # A 服务中时受理 T1，版本 A 在受理瞬间被固化。
    t1 = make_prediction(pred_svc, "PRED-S1")
    _, msg = pred_svc.run_action(t1["id"], "受理诊断")
    assert "diag-v1.0-A" in msg

    # 发布 B：A 转入待机，B 成为新的服务版本。
    entry, msg = model_svc.run_action(3, "发布模型")
    assert entry["部署状态"] == "服务中"
    assert model_svc.get_entry(2)["部署状态"] == "待机"

    # T1 在 B 启用后才完成，仍由版本 A 执行：啸叫 -> 轴承故障。
    pred_svc.run_action(t1["id"], "完成推断")
    done = pred_svc.get_entry(t1["id"])
    assert done["模型版本"] == "diag-v1.0-A"
    assert done["模型记录"] == 2
    assert done["预测故障"] == "轴承故障"
    assert done["status"] == "已完成"

    # B 发布后新受理的 T2 由版本 B 执行：啸叫 -> 电气故障。
    t2 = make_prediction(pred_svc, "PRED-S2")
    pred_svc.run_action(t2["id"], "受理诊断")
    pred_svc.run_action(t2["id"], "完成推断")
    later = pred_svc.get_entry(t2["id"])
    assert later["模型版本"] == "diag-v1.1-B"
    assert later["模型记录"] == 3
    assert later["预测故障"] == "电气故障"


def test_short_failure_then_rollback_keeps_one_version_per_inference(svc):
    model_svc, pred_svc = svc["model"], svc["prediction"]

    # 先发布 B，并让 T3 在 B 下处于推断中。
    model_svc.run_action(3, "发布模型")
    t3 = make_prediction(pred_svc, "PRED-S3")
    pred_svc.run_action(t3["id"], "受理诊断")

    # B 短时运行失败，算法员办理回退 -> 最近的健康待机版本 A 重新服务。
    model_svc.run_action(3, "标记失败")
    target, msg = model_svc.run_action(3, "回退版本")
    assert target["模型版本"] == "diag-v1.0-A"
    assert target["部署状态"] == "服务中"
    assert model_svc.get_entry(3)["部署状态"] == "待机"

    # T3 完成时仍记录它实际执行的唯一版本 B，结论与 B 同源（电气故障）。
    pred_svc.run_action(t3["id"], "完成推断")
    done = pred_svc.get_entry(t3["id"])
    assert done["模型版本"] == "diag-v1.1-B"
    assert done["预测故障"] == "电气故障"

    # 回退后新受理的推断回到版本 A。
    t4 = make_prediction(pred_svc, "PRED-S4")
    pred_svc.run_action(t4["id"], "受理诊断")
    pred_svc.run_action(t4["id"], "完成推断")
    assert pred_svc.get_entry(t4["id"])["模型版本"] == "diag-v1.0-A"
    assert pred_svc.get_entry(t4["id"])["预测故障"] == "轴承故障"


def test_failed_active_model_auto_reroutes_so_inference_stays_available(svc):
    model_svc, pred_svc = svc["model"], svc["prediction"]

    model_svc.run_action(3, "发布模型")  # B 服务中，A 待机且健康
    model_svc.run_action(3, "标记失败")  # B 短时失败

    t5 = make_prediction(pred_svc, "PRED-S5")
    _, msg = pred_svc.run_action(t5["id"], "受理诊断")
    assert "自动切换到模型版本" in msg
    pred_svc.run_action(t5["id"], "完成推断")
    done = pred_svc.get_entry(t5["id"])
    assert done["模型版本"] == "diag-v1.0-A"  # 最近健康待机为 A
    assert done["预测故障"] == "轴承故障"
    assert model_svc.active_version()["模型版本"] == "diag-v1.0-A"


def test_low_confidence_goes_to_manual_review(svc):
    pred_svc = svc["prediction"]
    # 润滑与电气各命中 2 个关键词，置信度 0.5 < 阈值 0.6。
    entry = make_prediction(pred_svc, "PRED-S6", "粘度下降并出现泡沫，现场还观察到跳闸和短路")
    pred_svc.run_action(entry["id"], "受理诊断")
    pred_svc.run_action(entry["id"], "完成推断")
    done = pred_svc.get_entry(entry["id"])
    assert done["置信度值"] == 0.5
    assert done["status"] == "待人工研判"
    assert done["是否人工研判"] == "是"


def test_review_snapshots_version_and_survives_rollback(svc):
    model_svc, pred_svc, review_svc = svc["model"], svc["prediction"], svc["review"]

    # B 下完成一条推断，再登记研判，研判固化 B 的版本与电气故障结论。
    model_svc.run_action(3, "发布模型")
    entry = make_prediction(pred_svc, "PRED-S7")
    pred_svc.run_action(entry["id"], "受理诊断")
    pred_svc.run_action(entry["id"], "完成推断")

    review, missing = review_svc.create_entry(
        {"研判编号": "REVI-S1", "原预测项": "PRED-S7", "研判意见": "人工复核"}
    )
    assert not missing
    saved = review_svc.get_entry(review["id"])
    assert saved["关联模型版本"] == "diag-v1.1-B"
    assert saved["原预测故障"] == "电气故障"
    assert saved["模型记录"] == 3

    # 回退到 A 后，研判历史与预测详情仍是 B，不会出现「标 B 却给 A 的轴承结果」。
    model_svc.run_action(3, "回退版本")
    assert review_svc.get_entry(review["id"])["关联模型版本"] == "diag-v1.1-B"
    assert review_svc.get_entry(review["id"])["原预测故障"] == "电气故障"
    assert pred_svc.get_entry(entry["id"])["模型版本"] == "diag-v1.1-B"
    assert pred_svc.get_entry(entry["id"])["预测故障"] == "电气故障"


def test_review_requires_existing_accepted_prediction(svc):
    review_svc = svc["review"]
    with pytest.raises(DomainError):
        review_svc.create_entry(
            {"研判编号": "REVI-S2", "原预测项": "NOT-EXIST", "研判意见": "x"}
        )


def test_completed_inference_records_exactly_one_version(svc):
    pred_svc = svc["prediction"]
    entry = make_prediction(pred_svc, "PRED-S8")
    pred_svc.run_action(entry["id"], "受理诊断")
    pred_svc.run_action(entry["id"], "完成推断")
    done = pred_svc.get_entry(entry["id"])
    # 同一条推断上只允许出现一个实际执行版本，版本号与内部记录必须一致。
    assert done["模型版本"]
    assert done["模型记录"] is not None
    model_row = svc["model"].get_entry(int(done["模型记录"]))
    assert model_row["模型版本"] == done["模型版本"]


def test_publish_guard_without_rules_and_rollback_without_standby(svc):
    model_svc = svc["model"]
    # 清掉待机版本的规则后不允许发布。
    with store.edit("model"):
        model_svc.get_entry(1)["故障判定规则"] = ""
    with pytest.raises(DomainError):
        model_svc.run_action(1, "发布模型")

    # 不存在的版本不能办理回退。
    with pytest.raises(DomainError):
        model_svc.run_action(999, "回退版本")


def test_duplicate_prediction_code_rejected(svc):
    pred_svc = svc["prediction"]
    make_prediction(pred_svc, "PRED-DUP")
    with pytest.raises(DomainError):
        pred_svc.create_entry(
            {"预测编号": "PRED-DUP", "设备编号": "DEV-X", "故障现象": "啸叫"}
        )


def test_create_ignores_injected_runtime_fields(svc):
    model_svc, pred_svc = svc["model"], svc["prediction"]

    # 登记模型时即使伪造部署/运行状态，也会被重置为未发布、正常。
    m, missing = model_svc.create_entry({
        "模型版本": "diag-fake", "训练日期": "2026-12-01", "准确率值": 0.7,
        "故障判定规则": "轴承故障=磨损",
        "部署状态": "服务中", "运行状态": "短时失败", "停用时间": "x",
    })
    assert not missing
    assert m["部署状态"] == "未发布" and m["运行状态"] == "正常" and m["停用时间"] == ""
    assert m["abnormal"] is False

    # 登记预测时伪造模型版本与结论会被清空，只能走受理/完成推断。
    p, missing = pred_svc.create_entry({
        "预测编号": "PRED-FAKE", "设备编号": "DEV-F", "故障现象": "啸叫",
        "模型版本": "diag-fake", "预测故障": "电气故障", "置信度值": 0.99,
        "模型记录": 99, "是否人工研判": "是",
    })
    assert not missing
    assert p["模型版本"] == "" and p["模型记录"] is None and p["预测故障"] == ""
    assert p["置信度值"] == "" and p["是否人工研判"] == "否"


def test_failure_sets_abnormal_and_recover_clears_it(svc):
    model_svc = svc["model"]
    model_svc.run_action(3, "发布模型")
    b = model_svc.run_action(3, "标记失败")[0]
    assert b["abnormal"] is True
    recovered = model_svc.run_action(3, "恢复运行")[0]
    assert recovered["abnormal"] is False
    assert recovered["运行状态"] == "正常"


def test_withdrawn_model_is_excluded_and_inflight_reroutes(svc):
    model_svc, pred_svc = svc["model"], svc["prediction"]

    # B 服务中时受理 T9（固化 B），随后撤回 B，B 退出部署且不再可选。
    model_svc.run_action(3, "发布模型")
    t9 = make_prediction(pred_svc, "PRED-S9")
    pred_svc.run_action(t9["id"], "受理诊断")
    withdrawn = model_svc.run_action(3, "撤回记录")[0]
    assert withdrawn["部署状态"] == "未发布"
    # 撤回服务版本后没有其它自动晋升，当前无服务中版本，A 仍是健康待机候选。
    assert model_svc.active_version() is None

    # T9 完成时因固化版本已撤回而改派，自动提升 A，仍能取到可用推断结果。
    _, msg = pred_svc.run_action(t9["id"], "完成推断")
    done = pred_svc.get_entry(t9["id"])
    assert done["模型版本"] == "diag-v1.0-A"
    assert "改派" in msg
    assert model_svc.active_version()["模型版本"] == "diag-v1.0-A"
