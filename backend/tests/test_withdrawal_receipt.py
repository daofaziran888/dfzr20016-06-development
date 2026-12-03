"""样本撤回回执验收测试。

覆盖需求叙事中的全部状态流转：
- 撤回误标生成回执并停止该标注参与意图预测；
- 派生关键词核销、同文独立来源保留，两类来源不合并删除；
- 撤回请求幂等补发返回原回执且保留后来生效的来源；
- 原始标注与确认时类别可回查，归档回执不改写旧预测依据；
- 重新提交标注不能复活已核销关键词；
- 下一次预测按回执核对采用材料与来源归因；
- HTTP 动作/专用端点可用。
"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest


@pytest.fixture(autouse=True)
def isolated_store():
    with tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False) as tf:
        db_path = tf.name
    os.environ["WORKBENCH_DB"] = db_path
    for mod in [k for k in list(sys.modules) if k.startswith("app")]:
        del sys.modules[mod]
    yield
    try:
        os.unlink(db_path)
    except OSError:
        pass
    triage = os.path.join(os.path.dirname(db_path), "triage.sqlite3")
    try:
        os.unlink(triage)
    except OSError:
        pass


def _seed_row(module: str, **fields):
    from app.store import store

    with store.edit(module):
        rows = store.rows(module)
        nid = max((int(r.get("id", 0)) for r in rows), default=0) + 1
        entry = {"id": nid, "pending": False, "abnormal": False}
        entry.update(fields)
        rows.append(entry)
    return nid


def _seed_category_and_thresholds():
    _seed_row(
        "category", 类别名称="支付退款", 关键词集="退款,支付,到账",
        优先级="1", 启用状态="已启用", status="已确认", 登记编号="CATE-T1",
        负责人="t", 生效版本="v1", 备注说明="",
    )
    _seed_row(
        "threshold", 参数名称="min_confidence", 当前阈值="0.05", status="已确认",
        生效时间="2026-12-03", 调整原因="test", 登记编号="TH-T1",
        负责人="t", 生效版本="v1", 备注说明="",
    )
    _seed_row(
        "threshold", 参数名称="confidence_margin", 当前阈值="0.01", status="已确认",
        生效时间="2026-12-03", 调整原因="test", 登记编号="TH-T2",
        负责人="t", 生效版本="v1", 备注说明="",
    )


SAME_TEXT = "退款进度一直查不到"
QUERY_TEXT = "请问退款进度一直查不到怎么办"


def _build_label_with_derived():
    """创建并确认一条标注，得到一条已确认的派生关键词。"""
    from app.services.label_tool import LabelToolService
    from app.store import store
    from app.services.withdrawal import WithdrawalReceiptService

    _seed_category_and_thresholds()
    label_svc = LabelToolService()
    label, missing = label_svc.create_entry({
        "原始文本": SAME_TEXT,
        "标注类别": "支付退款",
        "标注人员": "标注员甲",
    })
    assert not missing and label is not None
    label, msg = label_svc.run_action(label["id"], "提交标注")
    assert label["status"] == "已确认", msg

    derived = WithdrawalReceiptService().find_derived_keywords(label)
    assert len(derived) == 1
    return label_svc, label, derived[0]


def _confirm_keyword(keyword_id: int):
    from app.services.keyword_lib import KeywordLibService

    updated, msg = KeywordLibService().run_action(keyword_id, "添加关键词")
    assert updated is not None, msg
    assert updated["status"] == "已确认"
    return updated


def _add_independent_same_text_keyword(operator="管理员乙"):
    """另一名管理员直接登记并确认同文的独立词库记录。"""
    from app.services.keyword_lib import KeywordLibService

    kw_svc = KeywordLibService()
    kw, missing = kw_svc.create_entry({
        "关键词": SAME_TEXT,
        "所属类别": "支付退款",
        "匹配权重": "1.0",
        "负责人": operator,
        "登记编号": "KEYW-INDEP-01",
    })
    assert not missing and kw is not None
    kw = _confirm_keyword(kw["id"])
    return kw


class TestWithdrawalReceiptFlow:

    def test_withdraw_creates_receipt_and_stops_label_training(self):
        from app.services.label_tool import LabelToolService
        from app.services.withdrawal import WithdrawalReceiptService
        from app.store import store

        _, label, _ = _build_label_with_derived()
        receipt, msg = WithdrawalReceiptService().withdraw_label(
            label["id"], request_id="REQ-001", operator="管理员甲", reason="误标"
        )
        assert receipt is not None, msg
        assert receipt["回执编号"]
        assert receipt["撤回请求号"] == "REQ-001"
        assert receipt["确认时类别"] == "支付退款"
        assert receipt["原始文本"] == SAME_TEXT

        stored = store.find("label_tool", label["id"])
        assert stored["status"] == "已撤回"
        assert stored["训练资格"] == "已停止"
        # 原始标注和它确认时的类别仍能回查，没有被删除或改写。
        assert stored["原始文本"] == SAME_TEXT
        assert stored["标注类别"] == "支付退款"

        dataset = LabelToolService().get_training_dataset()
        assert not any(
            item["text"] == SAME_TEXT and item["label"] == "支付退款"
            for item in dataset
        )
        assert label["id"] in WithdrawalReceiptService().withdrawn_label_ids()

    def test_derived_keyword_writeoff_keeps_independent_source(self):
        from app.services.withdrawal import WithdrawalReceiptService
        from app.store import store

        _, label, derived = _build_label_with_derived()
        _confirm_keyword(derived["id"])
        independent = _add_independent_same_text_keyword()

        receipt, msg = WithdrawalReceiptService().withdraw_label(
            label["id"], request_id="REQ-SPLIT", operator="管理员甲"
        )
        assert receipt is not None, msg

        derived_after = store.find("keyword_lib", derived["id"])
        independent_after = store.find("keyword_lib", independent["id"])

        # 来源一：标注派生关键词被核销。
        assert derived_after["status"] == "已撤回"
        assert derived_after["核销状态"] == "已核销"
        assert derived_after["核销回执编号"] == receipt["回执编号"]
        assert derived_after["来源类型"] == "标注派生"

        # 来源二：直接登记并确认的同文独立关键词原样保留。
        assert independent_after["status"] == "已确认"
        assert independent_after.get("核销状态") != "已核销"
        assert independent_after.get("来源类型") != "标注派生"

        # 回执把两个来源分别登记，没有合并成一个删除结果。
        assert [k["id"] for k in receipt["核销派生关键词"]] == [derived["id"]]
        assert [k["id"] for k in receipt["有效独立来源"]] == [independent["id"]]
        assert receipt["同词是否仍有独立来源"] is True
        same_text_rows = [
            r for r in store.rows("keyword_lib") if r.get("关键词") == SAME_TEXT
        ]
        assert len(same_text_rows) == 2
        assert {r["status"] for r in same_text_rows} == {"已撤回", "已确认"}

    def test_retry_same_request_returns_original_receipt_and_keeps_later_source(self):
        from app.services.withdrawal import WithdrawalReceiptService
        from app.store import store

        _, label, derived = _build_label_with_derived()
        _confirm_keyword(derived["id"])
        svc = WithdrawalReceiptService()

        first, msg1 = svc.withdraw_label(
            label["id"], request_id="REQ-NETWORK-1", operator="管理员甲"
        )
        assert first is not None, msg1
        first_id = first["id"]
        first_no = first["回执编号"]
        assert store.find("keyword_lib", derived["id"])["status"] == "已撤回"

        # 网络中断后，另一名管理员的独立同文来源才生效（后来生效的来源）。
        later_independent = _add_independent_same_text_keyword(operator="管理员乙")
        assert store.find("keyword_lib", later_independent["id"])["status"] == "已确认"

        # 同一撤回请求补发：返回原回执。
        replay, msg2 = svc.withdraw_label(
            label["id"], request_id="REQ-NETWORK-1", operator="管理员甲"
        )
        assert replay is not None
        assert replay["id"] == first_id
        assert replay["回执编号"] == first_no
        assert "原回执" in msg2

        # 没有产生第二份回执；后来生效的独立来源仍在且仍确认。
        receipts = svc.list_receipts()
        assert len(receipts) == 1
        assert store.find("keyword_lib", later_independent["id"])["status"] == "已确认"
        # 被核销的派生关键词也没有被补发流程重复处理或复活。
        assert store.find("keyword_lib", derived["id"])["status"] == "已撤回"

    def test_generic_withdraw_action_is_idempotent_per_label(self):
        from app.services.label_tool import LabelToolService
        from app.services.withdrawal import WithdrawalReceiptService

        label_svc, label, _ = _build_label_with_derived()
        entry1, msg1 = label_svc.run_action(
            label["id"], "撤回记录", request_id="REQ-ACTION-1", operator="管理员甲"
        )
        assert entry1 is not None and entry1["status"] == "已撤回", msg1
        # 通用动作返回的标注记录内联了样本撤回回执。
        assert entry1["回执编号"] == entry1["撤回回执"]["回执编号"]
        assert entry1["撤回回执"]["撤回请求号"] == "REQ-ACTION-1"
        entry2, msg2 = label_svc.run_action(
            label["id"], "撤回记录", request_id="REQ-ACTION-1"
        )
        assert entry2 is not None
        assert entry2["撤回回执"]["id"] == entry1["撤回回执"]["id"]
        assert len(WithdrawalReceiptService().list_receipts()) == 1

        # 「确认撤回」动作别名走同一状态流转，且无请求号时按标注幂等。
        label2, missing = label_svc.create_entry({
            "原始文本": "登录收不到验证码", "标注类别": "账户登录", "标注人员": "标注员乙",
        })
        assert not missing
        label2, _ = label_svc.run_action(label2["id"], "提交标注")
        entry3, msg3 = label_svc.run_action(label2["id"], "确认撤回")
        assert entry3 is not None and entry3["status"] == "已撤回", msg3
        entry4, _ = label_svc.run_action(label2["id"], "确认撤回")
        assert entry4 is not None
        assert len(WithdrawalReceiptService().list_receipts()) == 2

    def test_re_submit_label_does_not_restore_written_off_keyword(self):
        from app.services.label_tool import LabelToolService
        from app.store import store

        label_svc, label, derived = _build_label_with_derived()
        receipt, _ = label_svc.withdraw_label(label["id"], request_id="REQ-RESTORE")
        assert receipt is not None

        # 试图靠重新提交/恢复标注把关键词带回来。
        restored, msg = label_svc.run_action(label["id"], "提交标注")
        assert restored is not None, msg

        derived_row = store.find("keyword_lib", derived["id"])
        assert derived_row["status"] == "已撤回"
        assert derived_row["核销状态"] == "已核销"
        # 没有为同一标注生成第二条派生关键词。
        derived_rows = [
            r for r in store.rows("keyword_lib")
            if _is_derived_for(r, label["id"])
        ]
        assert len(derived_rows) == 1
        # 训练资格仍被回执停止。
        assert LabelToolService.is_training_eligible(store.find("label_tool", label["id"])) is False

    def test_archived_receipt_does_not_change_confirmed_prediction_basis(self):
        from app.services.intent_predict import IntentPredictService
        from app.services.withdrawal import WithdrawalReceiptService
        from app.store import store

        _, label, derived = _build_label_with_derived()
        materials_snapshot = [
            {"来源类型": "标注样本", "类别": "支付退款", "文本": SAME_TEXT,
             "来源id": label["id"], "来源编号": label["登记编号"]},
            {"来源类型": "词库关键词", "类别": "支付退款", "文本": SAME_TEXT,
             "来源id": derived["id"], "来源编号": derived["登记编号"],
             "来源类型": "标注派生"},
        ]
        pred_id = _seed_row(
            "intent_predict", 原始咨询=QUERY_TEXT, 预测分类="支付退款",
            置信度分数="0.88", 预测时间="2026-12-03 10:00", 登记编号="INTE-OLD-1",
            负责人="客服甲", 生效版本="v1.0", 备注说明="已确认旧预测",
            status="已确认", pending=False, abnormal=False,
            采用材料=materials_snapshot, 参考来源=materials_snapshot[0],
        )
        before = store.find("intent_predict", pred_id)
        snapshot_before = before["采用材料"]

        receipt, _ = WithdrawalReceiptService().withdraw_label(
            label["id"], request_id="REQ-ARCHIVE"
        )
        assert receipt is not None

        after = store.find("intent_predict", pred_id)
        assert after["status"] == "已确认"
        assert after["采用材料"] == snapshot_before
        assert after["登记编号"] == "INTE-OLD-1"


def _is_derived_for(keyword_row: dict, label_id: int) -> bool:
    from app.services.withdrawal import WithdrawalReceiptService

    return WithdrawalReceiptService.is_derived_keyword(keyword_row, label_id)


class TestPredictionMaterialReconciliation:

    def test_next_prediction_uses_independent_source_and_reconciles(self):
        from app.services.intent_predict import IntentPredictService
        from app.services.withdrawal import WithdrawalReceiptService

        _, label, derived = _build_label_with_derived()
        _confirm_keyword(derived["id"])
        independent = _add_independent_same_text_keyword()
        receipt, _ = WithdrawalReceiptService().withdraw_label(
            label["id"], request_id="REQ-PREDICT"
        )
        assert receipt is not None

        predictor = IntentPredictService()
        checked = predictor.predict_and_verify(QUERY_TEXT)
        result = checked["prediction"]
        recon = checked["reconciliation"]

        assert result["预测分类"] and result["预测分类"].startswith("支付退款")
        assert result["需人工复核"] is False, result

        materials = result["采用材料"]
        # 被撤回标注的样本不再被采用。
        assert not [
            m for m in materials
            if m.get("来源类型") == "标注样本" and m.get("来源id") == label["id"]
        ]
        # 已核销的派生关键词不再作为词库材料（按来源类型+记录 id 双重限定）。
        assert not [
            m for m in materials
            if m.get("来源类型") == "词库关键词" and m.get("来源id") == derived["id"]
        ]
        # 刚到的独立来源被实际采用，且归因到它自己的 KEYW 记录。
        independent_materials = [
            m for m in materials
            if m.get("来源类型") == "词库关键词" and m.get("来源id") == independent["id"]
        ]
        assert len(independent_materials) == 1
        used = independent_materials[0]
        assert used["来源编号"] == independent["登记编号"]
        assert used["关键词来源"] != "标注派生"
        assert used.get("派生自标注id") is None

        # 最佳参考样本归因于独立词库来源，而不是被撤回的标注。
        assert result["参考来源"]["来源id"] == independent["id"]
        assert result["参考来源"]["来源类型"] == "词库关键词"

        # 回执核对全部通过。
        assert recon["ok"] is True, recon["违规项"]
        assert recon["违规项"] == []
        attr = [c for c in recon["归因核对"] if c["同文词库材料"] == independent["登记编号"]]
        assert attr and attr[0]["核对通过"] is True
        assert attr[0]["归因"] == "独立词库来源"

    def test_reconcile_flags_material_reusing_withdrawn_label(self):
        from app.services.withdrawal import WithdrawalReceiptService

        _, label, _ = _build_label_with_derived()
        receipt, _ = WithdrawalReceiptService().withdraw_label(
            label["id"], request_id="REQ-FLAG"
        )
        assert receipt is not None

        bad_prediction = {
            "采用材料": [
                {"来源类型": "标注样本", "类别": "支付退款", "文本": SAME_TEXT,
                 "来源id": label["id"], "来源编号": label["登记编号"]},
                {"来源类型": "词库关键词", "类别": "支付退款", "文本": SAME_TEXT,
                 "来源id": 999, "来源编号": "KEYW-FAKE",
                 "派生自标注id": label["id"]},
            ]
        }
        recon = WithdrawalReceiptService().reconcile_prediction(bad_prediction)
        assert recon["ok"] is False
        assert len(recon["违规项"]) == 2
        problems = " ".join(v["问题"] for v in recon["违规项"])
        assert "已撤回标注" in problems or "复用被撤回的标注" in problems

    def test_confirm_prediction_stamps_correct_attribution(self):
        from app.services.intent_predict import IntentPredictService
        from app.services.withdrawal import WithdrawalReceiptService
        from app.store import store

        _, label, derived = _build_label_with_derived()
        _confirm_keyword(derived["id"])
        independent = _add_independent_same_text_keyword()
        WithdrawalReceiptService().withdraw_label(label["id"], request_id="REQ-CONFIRM")

        result = IntentPredictService().predict_intent(QUERY_TEXT)
        pred_id = _seed_row(
            "intent_predict", 原始咨询=QUERY_TEXT, 预测分类=result["预测分类"],
            置信度分数=str(result["置信度分数"]), 预测时间="2026-12-03 11:00",
            登记编号="INTE-CONF-1", 负责人="客服乙", 生效版本="v1.0",
            备注说明="客服确认结果", status="草稿", pending=True, abnormal=False,
            采用材料=result["采用材料"], 参考来源=result["参考来源"],
        )
        updated, msg = IntentPredictService().run_action(pred_id, "确认预测")
        assert updated is not None and updated["status"] == "已确认", msg
        assert updated["材料核对通过"] is True
        assert updated["材料核对结论"].startswith("预测实际采用材料与样本撤回回执核对一致")
        stored = store.find("intent_predict", pred_id)
        assert stored["材料核对通过"] is True

        # 客服确认后，独立来源的归因仍是它自己，没有被写成复用被撤回标注。
        ref = stored["参考来源"]
        assert ref["来源类型"] == "词库关键词"
        assert ref["来源id"] == independent["id"]


class TestWithdrawalHttpApi:

    def test_http_withdraw_idempotent_and_receipt_list_and_reconcile(self):
        from fastapi.testclient import TestClient
        from app.main import app
        from app.services.label_tool import LabelToolService
        from app.services.withdrawal import WithdrawalReceiptService

        _, label, derived = _build_label_with_derived()
        _confirm_keyword(derived["id"])
        independent = _add_independent_same_text_keyword()

        client = TestClient(app)
        resp = client.post(
            f"/api/label_tool/{label['id']}/withdrawal",
            json={"request_id": "HTTP-REQ-1", "operator": "管理员甲", "reason": "误标撤回"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["ok"] is True
        receipt = body["entry"]
        assert receipt["撤回请求号"] == "HTTP-REQ-1"
        receipt_id = receipt["id"]

        # 网络补发：同一请求号返回原回执。
        retry = client.post(
            f"/api/label_tool/{label['id']}/withdrawal",
            json={"request_id": "HTTP-REQ-1"},
        )
        assert retry.status_code == 200
        assert retry.json()["entry"]["id"] == receipt_id

        # /withdraw 与 /receipt 路径别名同样路由到幂等撤回流程。
        alias_withdraw = client.post(
            f"/api/label_tool/{label['id']}/withdraw",
            json={"request_id": "HTTP-REQ-1"},
        )
        assert alias_withdraw.status_code == 200
        assert alias_withdraw.json()["entry"]["id"] == receipt_id
        alias_receipt_post = client.post(
            f"/api/label_tool/{label['id']}/receipt", json={}
        )
        assert alias_receipt_post.status_code == 200
        assert alias_receipt_post.json()["entry"]["id"] == receipt_id

        # 专用回查端点。
        got = client.get(f"/api/label_tool/{label['id']}/withdrawal")
        assert got.status_code == 200
        assert got.json()["回执编号"] == receipt["回执编号"]
        # /receipt 路径别名同样可用。
        got_alias = client.get(f"/api/label_tool/{label['id']}/receipt")
        assert got_alias.status_code == 200
        assert got_alias.json()["id"] == receipt_id

        # 通用资源列表可以查到回执台账（主 key 与别名 key 同一台账）。
        listed = client.get("/api/label_withdrawal").json()
        assert listed["total"] == 1
        assert listed["items"][0]["回执编号"] == receipt["回执编号"]
        alias = client.get("/api/withdrawal_receipt").json()
        assert alias["total"] == 1

        # 动作端点携带中文请求号上下文也能触发幂等撤回。
        action = client.post(
            f"/api/label_tool/{label['id']}/actions",
            json={"action": "撤回记录", "撤回请求号": "HTTP-ACTION-2"},
        )
        assert action.status_code == 200
        assert action.json()["ok"] is True
        # 该标注已有回执，返回原回执流程下标注仍为已撤回，且回执不重复。
        assert len(WithdrawalReceiptService().list_receipts()) == 1

        # 预测核对端点。
        check = client.post(
            "/api/feature/predict-with-reconcile", json={"text": QUERY_TEXT}
        )
        assert check.status_code == 200, check.text
        payload = check.json()
        assert payload["reconciliation"]["ok"] is True
        used_ids = {
            m.get("来源id")
            for m in payload["prediction"]["采用材料"]
            if m.get("来源类型") == "词库关键词"
        }
        assert independent["id"] in used_ids
        assert derived["id"] not in used_ids

    def test_http_withdraw_missing_label_404(self):
        from fastapi.testclient import TestClient
        from app.main import app

        client = TestClient(app)
        resp = client.post("/api/label_tool/99999/withdrawal", json={})
        assert resp.status_code == 404
