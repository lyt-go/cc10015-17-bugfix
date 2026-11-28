"""水文测量领域服务：上传水文剖面前核验上传资格，凭资格回执触发数据质控流程。

上传资格（回执）核验两件事，缺一不可：
1. 测量确已完成——只有「已测量」状态才算，录入参数或创建行不等于已完成测量；
2. 站位依据有效——按本航次身份核验站位已确认（已布设/已作业），
   空站位、待确认站位、异航次同号站位都不能提供上传资格。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store

# 质控任务的“打开”状态：这些状态下同一剖面不得重复创单
OPEN_QC_STATUSES = ("待质控", "质控中")
# 站位确认有效状态
CONFIRMED_STATION_STATUSES = ("已布设", "已作业")


class HydroMeasureService(BaseModuleService):
    MODULE = "hydro_measure"
    ENTITY = "水文剖面"
    OPERATION_TERM = "开始测量"
    LIST_FIELDS = ["测量站位", "航次编号", "温度剖面", "盐度剖面", "溶解氧", "叶绿素浓度", "测量时间", "仪器型号", "备注说明"]
    REQUIRED_FIELDS = ["测量站位", "温度剖面", "盐度剖面"]
    STATUS_ORDER = ["待测量", "已测量", "已上传", "数据异常"]
    ACTION_RULES = {"开始测量": "已测量", "上传剖面": "已上传", "标记异常": "数据异常"}
    NEGATIVE_ACTIONS = ["标记异常"]

    # ------------------------------------------------------------------
    # 上传资格回执
    # ------------------------------------------------------------------
    def check_upload_eligibility(self, entry_id: int) -> dict[str, Any] | None:
        """生成上传资格回执：给出实际缺的是测量还是站位。

        回执本身只读，不改动任何数据；上传动作会把同一份回执落到剖面上备查。
        """
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None

        missing: list[str] = []
        reasons: list[str] = []

        # 1) 测量是否完成：创建行/录入参数都不算，必须走到「已测量」
        measured = entry.get("status") in ("已测量", "已上传")
        if not measured:
            missing.append("measurement")
            reasons.append(
                f"剖面尚未完成测量（当前状态：{entry.get('status')}），录入参数或创建行不等于已完成测量"
            )

        # 2) 站位依据：按本航次身份核验，且站位确认未被撤销
        station, station_reason = self._match_station(entry, for_upload=True)
        if station is None:
            missing.append("station")
            reasons.append(station_reason or "站位依据缺失")

        confirmation = None
        if station is not None:
            confirmation = {
                "station_entry_id": station.get("id"),
                "站位编号": station.get("站位编号"),
                "航次编号": station.get("航次编号"),
                "status": station.get("status"),
            }

        open_qc = self._find_open_qc(entry_id)
        return {
            "receipt_id": None,  # 正式回执号在上传动作时生成
            "profile_id": entry_id,
            "航次编号": entry.get("航次编号", ""),
            "测量站位": entry.get("测量站位", ""),
            "eligible": not missing,
            "measurement_done": measured,
            "missing": missing,
            "reasons": reasons,
            "station_confirmation": confirmation,
            "existing_qc_id": open_qc.get("id") if open_qc else None,
        }

    def _match_station(self, entry: dict[str, Any], *, for_upload: bool) -> tuple[dict[str, Any] | None, str | None]:
        """按本航次身份匹配站位。

        同名站位在两个航次可能有不同编号，只有本航次的站位记录才算数；
        上传场景下还要求站位确认有效（已布设/已作业且未被坐标更正撤销）。
        """
        code = str(entry.get("测量站位") or "").strip()
        if not code:
            return None, "测量站位为空，空站位剖面无法核验站位身份"
        cruise = str(entry.get("航次编号") or "").strip()
        candidates = store.find_by("station_deploy", "站位编号", code)
        if cruise:
            same_cruise = [s for s in candidates if str(s.get("航次编号") or "").strip() == cruise]
            if not same_cruise:
                if candidates:
                    return None, f"站位「{code}」仅在其他航次登记，异航次同号站位不能提供本航次上传资格"
                return None, f"测量站位「{code}」未在本航次站位布设中登记"
            candidates = same_cruise
        elif for_upload:
            return None, "剖面未登记航次身份，无法按本航次身份核验站位"

        if not for_upload:
            return candidates[0], None
        confirmed = [
            s for s in candidates
            if s.get("status") in CONFIRMED_STATION_STATUSES and not s.get("confirmation_revoked")
        ]
        if not confirmed:
            return None, f"站位「{code}」尚未确认或确认已被撤销，待确认站位不能提供上传资格"
        return confirmed[0], None

    def _find_open_qc(self, profile_id: int) -> dict[str, Any] | None:
        """查找本剖面处于打开状态的质控单（一次有效测量只对应一份）。"""
        for row in store.rows("data_qc"):
            if (
                row.get("triggered_by") == "hydro_measure"
                and row.get("source_entry_id") == profile_id
                and row.get("status") in OPEN_QC_STATUSES
            ):
                return row
        return None

    def _find_any_qc(self, profile_id: int) -> dict[str, Any] | None:
        """查找本剖面最近一份质控单（用于重试时沿原申请核对是否已创单）。"""
        found = None
        for row in store.rows("data_qc"):
            if row.get("triggered_by") == "hydro_measure" and row.get("source_entry_id") == profile_id:
                found = row
        return found

    # ------------------------------------------------------------------
    # 动作
    # ------------------------------------------------------------------
    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        # 幂等检查：网络失败重试时沿原申请核对是否已创质控单
        idempotent_key = f"{self.MODULE}:{entry_id}:{action}"
        if store.is_idempotent(idempotent_key):
            if action == "上传剖面":
                qc = self._find_any_qc(entry_id)
                if qc is not None:
                    return None, (
                        f"动作「{action}」已执行，请勿重复操作；"
                        f"原申请已创质控单#{qc.get('id')}（当前状态：{qc.get('status')}）"
                    )
            return None, f"动作「{action}」已执行，请勿重复操作"

        # 测量前置：确认站位已在本航次布设登记
        if action == "开始测量":
            _, station_reason = self._match_station(entry, for_upload=False)
            if station_reason is not None:
                return None, station_reason

        # 上传前置：核验上传资格，回执落到剖面备查；不合格不留空单占位
        receipt: dict[str, Any] | None = None
        station: dict[str, Any] | None = None
        if action == "上传剖面":
            receipt = self.check_upload_eligibility(entry_id)
            attempt = int(entry.get("upload_attempts", 0)) + 1
            entry["upload_attempts"] = attempt
            receipt["receipt_id"] = f"UP-{entry_id}-{attempt}"
            entry["upload_receipt"] = receipt
            if not receipt["eligible"]:
                return None, (
                    f"上传资格核验未通过（回执{receipt['receipt_id']}）："
                    + "；".join(receipt["reasons"])
                )
            station = store.find("station_deploy", int(receipt["station_confirmation"]["station_entry_id"]))

        entry["status"] = target
        entry["pending"] = target in ("待测量", "已测量")
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS

        store.mark_idempotent(idempotent_key)

        # 上传剖面后凭资格回执触发数据质控流程
        if action == "上传剖面":
            qc = self._trigger_qc(entry, station, receipt)
            entry["qc_entry_id"] = qc.get("id") if qc else None
            entry["station_entry_id"] = station.get("id") if station else None

        return entry, f"{self.ENTITY}已{action}"

    def _trigger_qc(
        self,
        entry: dict[str, Any],
        station: dict[str, Any] | None,
        receipt: dict[str, Any],
    ) -> dict[str, Any] | None:
        """凭上传资格回执创建质控记录，保留站位确认与源剖面的关联。

        一次有效测量只建立一份有实际来源的质控任务：已有打开中的质控单时
        直接复用，不重复创单。
        """
        existing = self._find_open_qc(int(entry.get("id", 0)))
        if existing is not None:
            return existing

        qc_rows = store.rows("data_qc")
        new_id = max((int(r.get("id", 0)) for r in qc_rows), default=0) + 1
        qc_entry = {
            "id": new_id,
            "数据来源": f"水文测量-{entry.get('测量站位', '')}",
            "质控标准": "CTD剖面标准质控",
            "异常值个数": "0",
            "质控结论": "待评估",
            "修正措施": "",
            "质控人": "",
            "质控日期": entry.get("测量时间", ""),
            "备注说明": f"由水文剖面{entry.get('id')}上传自动触发",
            "status": "待质控",
            "pending": True,
            "abnormal": False,
            "triggered_by": "hydro_measure",
            "source_entry_id": entry.get("id"),
            "station_entry_id": station.get("id") if station else None,
            "航次编号": entry.get("航次编号", ""),
            "upload_receipt_id": receipt.get("receipt_id"),
            "station_basis_valid": True,
        }
        qc_rows.append(qc_entry)
        return qc_entry
