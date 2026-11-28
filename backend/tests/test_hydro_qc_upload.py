# -*- coding: utf-8 -*-
"""水文剖面上传资格与质控创单链路测试。

覆盖：
- 空站位、待确认站位、异航次同号三类剖面的上传拦截与资格回执；
- 已测量才能提交质控（录入参数/创建行不等于已完成测量）；
- 凭回执创单并保留站位确认与源剖面关联，一次有效测量只建一份任务；
- 网络重试沿原申请核对已创质控单，被拒上传不留空单占位；
- 坐标更正撤销站位确认后：原剖面、已派任务签发阻断、测量组重办。
"""
from __future__ import annotations

import pytest

from app.store import store


@pytest.fixture(autouse=True)
def reset_store():
    """每个测试前重置store到初始种子状态。"""
    store.reset()


def _qc_rows() -> list:
    return [r for r in store.rows("data_qc") if r.get("triggered_by") == "hydro_measure"]


def _make_station(*, idx=0, code="STAT-A", cruise="CRUI-0003", status="已布设"):
    row = store.rows("station_deploy")[idx]
    row["站位编号"] = code
    row["航次编号"] = cruise
    row["status"] = status
    row["confirmation_revoked"] = False
    return row


def _make_profile(*, idx=0, code="STAT-A", cruise="CRUI-0003", status="已测量"):
    row = store.rows("hydro_measure")[idx]
    row["测量站位"] = code
    row["航次编号"] = cruise
    row["status"] = status
    return row


# ============================================================
# 三类无效剖面：空站位、待确认站位、异航次同号
# ============================================================
def test_upload_rejected_for_empty_station():
    """空站位剖面：回执指出缺站位，不创质控单。"""
    from app.services.hydro_measure import HydroMeasureService
    svc = HydroMeasureService()

    profile = _make_profile(code="", status="已测量")
    qc_before = len(_qc_rows())

    entry, msg = svc.run_action(profile["id"], "上传剖面")
    assert entry is None, f"空站位应拒绝上传: {msg}"
    assert "站位" in msg

    # 回执落在测量记录上，指出实际缺的是站位
    receipt = profile.get("upload_receipt")
    assert receipt is not None and receipt["eligible"] is False
    assert receipt["missing"] == ["station"]
    # 未创单的上传仍可在测量记录核对，且不留空单占位
    assert profile["status"] == "已测量"
    assert len(_qc_rows()) == qc_before


def test_upload_rejected_for_unconfirmed_station():
    """待确认站位：站位已登记但未确认，不能提供上传资格。"""
    from app.services.hydro_measure import HydroMeasureService
    svc = HydroMeasureService()

    _make_station(status="待布设")
    profile = _make_profile(status="已测量")
    qc_before = len(_qc_rows())

    entry, msg = svc.run_action(profile["id"], "上传剖面")
    assert entry is None, f"待确认站位应拒绝上传: {msg}"
    assert "确认" in msg

    receipt = profile["upload_receipt"]
    assert receipt["missing"] == ["station"]
    assert len(_qc_rows()) == qc_before


def test_upload_rejected_for_cross_cruise_same_code():
    """异航次同号：别的航次的确认站位不能提供本航次上传资格。"""
    from app.services.hydro_measure import HydroMeasureService
    svc = HydroMeasureService()

    # 同名站位在另一个航次已确认，本航次没有该站位
    _make_station(code="STAT-SAME", cruise="CRUI-0002", status="已布设")
    profile = _make_profile(code="STAT-SAME", cruise="CRUI-0003", status="已测量")
    qc_before = len(_qc_rows())

    entry, msg = svc.run_action(profile["id"], "上传剖面")
    assert entry is None, f"异航次同号应拒绝上传: {msg}"
    assert "异航次" in msg or "航次" in msg

    receipt = profile["upload_receipt"]
    assert receipt["missing"] == ["station"]
    assert len(_qc_rows()) == qc_before

    # 本航次补登并确认同名站位后，按本航次身份核验通过
    store.rows("station_deploy").append({
        "id": 900, "站位编号": "STAT-SAME", "航次编号": "CRUI-0003",
        "经纬度坐标": "120.1E/30.2N", "水深数据": "50m",
        "status": "已布设", "pending": True, "abnormal": False,
    })
    entry, msg = svc.run_action(profile["id"], "上传剖面")
    assert entry is not None, f"本航次站位确认后应放行: {msg}"
    assert entry["status"] == "已上传"


# ============================================================
# 已测量才能提交质控
# ============================================================
def test_upload_requires_completed_measurement():
    """待测量剖面即使录入了参数，也不等于已完成测量。"""
    from app.services.hydro_measure import HydroMeasureService
    svc = HydroMeasureService()

    _make_station(status="已布设")
    profile = _make_profile(status="待测量")
    # 参数已录入不代表测量完成
    profile["温度剖面"] = "已录入参数"
    profile["盐度剖面"] = "已录入参数"

    entry, msg = svc.run_action(profile["id"], "上传剖面")
    assert entry is None, f"未测量应拒绝上传: {msg}"
    receipt = profile["upload_receipt"]
    assert receipt["missing"] == ["measurement"]
    assert receipt["measurement_done"] is False


def test_upload_receipt_distinguishes_measurement_and_station():
    """回执要给出实际缺的是测量还是站位；两者都缺时都应列出。"""
    from app.services.hydro_measure import HydroMeasureService
    svc = HydroMeasureService()

    profile = _make_profile(code="", status="待测量")
    receipt = svc.check_upload_eligibility(profile["id"])
    assert receipt is not None
    assert receipt["eligible"] is False
    assert set(receipt["missing"]) == {"measurement", "station"}

    # 只缺测量
    _make_station(status="已布设")
    profile2 = _make_profile(status="待测量")
    receipt2 = svc.check_upload_eligibility(profile2["id"])
    assert receipt2["missing"] == ["measurement"]


# ============================================================
# 凭回执创单：保留站位确认与源剖面关联，一次测量一份任务
# ============================================================
def test_upload_creates_qc_with_station_linkage():
    from app.services.hydro_measure import HydroMeasureService
    svc = HydroMeasureService()

    station = _make_station(status="已布设")
    profile = _make_profile(status="已测量")

    entry, msg = svc.run_action(profile["id"], "上传剖面")
    assert entry is not None, f"上传失败: {msg}"
    assert entry["status"] == "已上传"

    qc_list = _qc_rows()
    assert len(qc_list) == 1, "一次有效测量只建立一份质控任务"
    qc = qc_list[0]
    assert qc["status"] == "待质控"
    assert qc["source_entry_id"] == profile["id"]
    assert qc["station_entry_id"] == station["id"]
    assert qc["航次编号"] == "CRUI-0003"
    assert qc["upload_receipt_id"] == profile["upload_receipt"]["receipt_id"]
    assert qc["station_basis_valid"] is True
    # 测量记录可核对到质控单
    assert profile["qc_entry_id"] == qc["id"]


def test_retry_after_network_failure_finds_existing_qc():
    """网络失败重试：沿原申请核对到已创质控单，不重复创单。"""
    from app.services.hydro_measure import HydroMeasureService
    svc = HydroMeasureService()

    _make_station(status="已布设")
    profile = _make_profile(status="已测量")

    entry, msg = svc.run_action(profile["id"], "上传剖面")
    assert entry is not None, f"首次上传失败: {msg}"
    qc_id = _qc_rows()[0]["id"]

    # 模拟网络失败后重试同一动作
    entry2, msg2 = svc.run_action(profile["id"], "上传剖面")
    assert entry2 is None, "重复上传不应再次执行"
    assert "重复" in msg2 and f"质控单#{qc_id}" in msg2
    assert len(_qc_rows()) == 1, "重试不得重复创单"


def test_rejected_upload_leaves_no_placeholder_qc():
    """先前拒绝的上传不得留空单占位。"""
    from app.services.hydro_measure import HydroMeasureService
    svc = HydroMeasureService()

    _make_station(status="待布设")
    profile = _make_profile(status="已测量")

    entry, msg = svc.run_action(profile["id"], "上传剖面")
    assert entry is None
    assert not _qc_rows(), "被拒上传不得留下质控空单"

    # 站位确认后同一剖面可重新上传（被拒不消耗幂等键）
    store.rows("station_deploy")[0]["status"] = "已布设"
    entry, msg = svc.run_action(profile["id"], "上传剖面")
    assert entry is not None, f"站位确认后重传应成功: {msg}"
    assert len(_qc_rows()) == 1


# ============================================================
# 坐标更正撤销站位确认：原剖面、已派任务、重办方
# ============================================================
def _upload_and_dispatch():
    """准备：站位确认 -> 剖面已测量 -> 上传 -> 组长派工（开始质控）。"""
    from app.services.hydro_measure import HydroMeasureService
    from app.services.data_qc import DataQcService
    hydro_svc = HydroMeasureService()
    qc_svc = DataQcService()

    station = _make_station(status="已布设")
    profile = _make_profile(status="已测量")
    entry, msg = hydro_svc.run_action(profile["id"], "上传剖面")
    assert entry is not None, f"上传失败: {msg}"
    qc = _qc_rows()[0]

    # 派工前查询：可以派工，撤销后由测量组重办
    check = qc_svc.assignment_check(qc["id"])
    assert check["dispatchable"] is True
    assert check["redo_owner"] == "测量组"

    entry, msg = qc_svc.run_action(qc["id"], "开始质控")
    assert entry is not None, f"派工失败: {msg}"
    return station, profile, qc, hydro_svc, qc_svc


def test_coordinate_correction_revokes_confirmation_and_blocks_signing():
    """甲站确认并派工后更正坐标：原确认证据失效，已派任务不能签发。"""
    from app.services.station_deploy import StationDeployService
    station_svc = StationDeployService()
    station, profile, qc, hydro_svc, qc_svc = _upload_and_dispatch()

    # 更正该站坐标 -> 原确认证据失效
    entry, msg = station_svc.run_action(station["id"], "更正坐标")
    assert entry is not None, f"更正坐标失败: {msg}"
    assert entry["status"] == "待布设"
    assert entry["confirmation_revoked"] is True

    # 查原剖面：站位依据被撤销，可在测量记录核对
    assert profile.get("station_basis_revoked") is True

    # 已派任务被停，不能继续签发
    assert qc.get("station_basis_valid") is False
    assert qc.get("stopped") is True
    entry, msg = qc_svc.run_action(qc["id"], "签发报告")
    assert entry is None, f"失去站位依据的任务不能签发: {msg}"
    assert "站位" in msg

    # 派工查询：不可派工，由测量组接手重办
    check = qc_svc.assignment_check(qc["id"])
    assert check["dispatchable"] is False
    assert check["station_basis_valid"] is False
    assert check["redo_owner"] == "测量组"


def test_stopped_qc_handed_back_to_measurement_team_for_redo():
    """已开但因错误站位被停的质控交回测量组办更正，重测后重新上传创单。"""
    from app.services.station_deploy import StationDeployService
    station_svc = StationDeployService()
    station, profile, qc, hydro_svc, qc_svc = _upload_and_dispatch()

    station_svc.run_action(station["id"], "更正坐标")

    # 交回测量组办更正
    entry, msg = qc_svc.run_action(qc["id"], "退回重测")
    assert entry is not None, f"退回重测失败: {msg}"
    assert entry["status"] == "需重测"
    assert entry.get("returned_to") == "测量组"
    assert profile["status"] == "数据异常"

    # 测量组重办：站位重新确认（更正坐标后放行确认通道）
    entry, msg = station_svc.run_action(station["id"], "确认站位")
    assert entry is not None, f"重新确认站位失败: {msg}"
    assert entry["status"] == "已布设"

    # 剖面重新测量、重新上传（退回重测后放行重办通道）
    entry, msg = hydro_svc.run_action(profile["id"], "开始测量")
    assert entry is not None, f"重新测量失败: {msg}"
    entry, msg = hydro_svc.run_action(profile["id"], "上传剖面")
    assert entry is not None, f"重新上传失败: {msg}"

    # 一次有效测量一份任务：旧单已关闭（需重测），新单凭新回执创建
    qc_list = _qc_rows()
    assert len(qc_list) == 2
    new_qc = [r for r in qc_list if r["status"] == "待质控"]
    assert len(new_qc) == 1
    assert new_qc[0]["id"] != qc["id"]
    assert new_qc[0]["station_basis_valid"] is True

    # 新任务可派工、可签发
    entry, msg = qc_svc.run_action(new_qc[0]["id"], "开始质控")
    assert entry is not None, f"新任务派工失败: {msg}"
    entry, msg = qc_svc.run_action(new_qc[0]["id"], "签发报告")
    assert entry is not None, f"新任务签发失败: {msg}"
    assert entry["status"] == "已签发"


def test_revoked_basis_task_cannot_sign_even_after_station_reconfirmed():
    """已失去站位依据的任务不能继续签发，即使站位事后重新确认。"""
    from app.services.station_deploy import StationDeployService
    station_svc = StationDeployService()
    station, profile, qc, hydro_svc, qc_svc = _upload_and_dispatch()

    station_svc.run_action(station["id"], "更正坐标")
    # 站位重新确认，但原任务的依据已粘性失效
    entry, msg = station_svc.run_action(station["id"], "确认站位")
    assert entry is not None

    entry, msg = qc_svc.run_action(qc["id"], "签发报告")
    assert entry is None, f"失效任务不得因站位重新确认而恢复签发: {msg}"
    check = qc_svc.assignment_check(qc["id"])
    assert check["station_basis_valid"] is False


def test_pending_qc_cannot_dispatch_after_basis_revoked():
    """待质控任务在站位依据撤销后不能派工。"""
    from app.services.hydro_measure import HydroMeasureService
    from app.services.data_qc import DataQcService
    from app.services.station_deploy import StationDeployService
    hydro_svc = HydroMeasureService()
    qc_svc = DataQcService()
    station_svc = StationDeployService()

    station = _make_station(status="已布设")
    profile = _make_profile(status="已测量")
    entry, msg = hydro_svc.run_action(profile["id"], "上传剖面")
    assert entry is not None
    qc = _qc_rows()[0]

    station_svc.run_action(station["id"], "更正坐标")

    entry, msg = qc_svc.run_action(qc["id"], "开始质控")
    assert entry is None, f"依据撤销后不应派工: {msg}"
    assert "站位" in msg


# ============================================================
# 测量前置：开始测量也按本航次身份核验站位登记
# ============================================================
def test_start_measure_checks_station_in_same_cruise():
    from app.services.hydro_measure import HydroMeasureService
    svc = HydroMeasureService()

    _make_station(code="STAT-X", cruise="CRUI-0002", status="已布设")
    profile = _make_profile(code="STAT-X", cruise="CRUI-0003", status="待测量")

    entry, msg = svc.run_action(profile["id"], "开始测量")
    assert entry is None, f"异航次站位不应通过测量前置: {msg}"
    assert "航次" in msg
