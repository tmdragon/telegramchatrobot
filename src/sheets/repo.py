"""SheetRepo：从 Google Sheets 读取并合并为 Project 列表。完整定义见 spec §2.3 读路径。

设计：
- 用 ss.id 通过 open_by_key 打开 spreadsheet（id 是唯一标识，与文件名无关）
- 用 ss.name 在 spreadsheet 内找同名 worksheet（默认 tab）
- 每行用 HeaderDetector 识别 project_id / status / project_name 列
- 同一 project_id 出现在多张表 → 合并到同一个 Project.sheets
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable

import gspread

from src.config import SpreadsheetConfig
from src.models.project import Field, Project, SheetView
from src.sheets.parser import (
    ADJUST_KEY_CANDIDATES,
    ARTIFACT_URL_CANDIDATES,
    A_PACKAGE_CANDIDATES,
    B_ENTRY_NAME_CANDIDATES,
    CHECK_MODE_CANDIDATES,
    CLASS_NAME_CANDIDATES,
    HeaderDetector,
    HASH_CANDIDATES,
    LAUNCH_REGION_CANDIDATES,
    OPEN_SERVICE_URL_CANDIDATES,
    PACKAGE_NAME_CANDIDATES,
    PAYMENT_CANDIDATES,
    PRIVACY_POLICY_CANDIDATES,
    PROJECT_ID_CANDIDATES,
    PROJECT_NAME_CANDIDATES,
    PROXY_COUNTRY_CANDIDATES,
    SHA1_CANDIDATES,
    SHA256_CANDIDATES,
    STATUS_CANDIDATES,
    STORE_URL_CANDIDATES,
    VPS_INFO_CANDIDATES,
    parse_package_name,
    parse_payment_status,
    parse_project_id,
    parse_status,
)
from src.sheets.sheet_writer import set_cells


class SheetRepo:
    def __init__(self, client: gspread.Client) -> None:
        self.client = client

    def fetch_all(self, spreadsheets: Iterable[SpreadsheetConfig]) -> list[Project]:
        """拉取所有 spreadsheets 的数据，按 project_id 合并。

        跳过 role == "reconciliation" 的 spreadsheet:它只用于 append_reconciliation
        写入路径(写 B/D 列),表头"编号"会跟 PROJECT_ID_CANDIDATES 撞上,
        把结算行误识别成假项目,污染 ProjectCache。
        """
        projects_by_id: dict[str, Project] = {}

        for ss in spreadsheets:
            if ss.role == "reconciliation":
                continue  # 对账表不入项目数据流,只用于 append_reconciliation 写入
            sh = self.client.open_by_key(ss.id)
            ws = sh.worksheet(ss.name)  # 默认用同名 worksheet
            rows = ws.get_all_values()
            if not rows:
                continue
            headers = rows[0]
            detector = HeaderDetector(headers)
            pid_col = detector.find_column(PROJECT_ID_CANDIDATES)
            status_col = detector.find_column(STATUS_CANDIDATES)
            name_col = detector.find_column(PROJECT_NAME_CANDIDATES)
            pkg_col = detector.find_column(PACKAGE_NAME_CANDIDATES)
            pay_col = detector.find_column(PAYMENT_CANDIDATES)
            store_col = detector.find_column(STORE_URL_CANDIDATES)
            region_col = detector.find_column(LAUNCH_REGION_CANDIDATES)
            class_name_col = detector.find_column(CLASS_NAME_CANDIDATES)
            privacy_col = detector.find_column(PRIVACY_POLICY_CANDIDATES)
            sha1_col = detector.find_column(SHA1_CANDIDATES)
            sha256_col = detector.find_column(SHA256_CANDIDATES)
            hash_col = detector.find_column(HASH_CANDIDATES)
            check_mode_col = detector.find_column(CHECK_MODE_CANDIDATES)
            proxy_country_col = detector.find_column(PROXY_COUNTRY_CANDIDATES)
            vps_info_col = detector.find_column(VPS_INFO_CANDIDATES)
            artifact_url_col = detector.find_column(ARTIFACT_URL_CANDIDATES)
            # === WW 项目基础列（对外 API 要暴露，读路径必须认出来）===
            open_service_url_col = detector.find_column(OPEN_SERVICE_URL_CANDIDATES)
            adjust_key_col = detector.find_column(ADJUST_KEY_CANDIDATES)
            b_entry_name_col = detector.find_column(B_ENTRY_NAME_CANDIDATES)
            a_package_col = detector.find_column(A_PACKAGE_CANDIDATES)

            if pid_col is None:
                continue  # 此表无项目编号列，跳过

            fetched_at = datetime.now(timezone.utc)
            for row_idx, row in enumerate(rows[1:], start=2):
                if len(row) < len(headers):
                    row = row + [""] * (len(headers) - len(row))

                pid = parse_project_id(row[pid_col - 1] if pid_col <= len(row) else None)
                if not pid:
                    continue

                fields = []
                for col_idx, (header, value) in enumerate(zip(headers, row), start=1):
                    recognized = None
                    if col_idx == pid_col:
                        recognized = "project_id"
                    elif status_col is not None and col_idx == status_col:
                        recognized = "status"
                    elif name_col is not None and col_idx == name_col:
                        recognized = "project_name"
                    elif pkg_col is not None and col_idx == pkg_col:
                        recognized = "package_name"
                    elif pay_col is not None and col_idx == pay_col:
                        recognized = "payment_status"
                    elif store_col is not None and col_idx == store_col:
                        recognized = "store_url"
                    elif region_col is not None and col_idx == region_col:
                        recognized = "launch_region"
                    elif class_name_col is not None and col_idx == class_name_col:
                        recognized = "class_name"
                    elif privacy_col is not None and col_idx == privacy_col:
                        recognized = "privacy_policy"
                    elif sha1_col is not None and col_idx == sha1_col:
                        recognized = "sha1"
                    elif sha256_col is not None and col_idx == sha256_col:
                        recognized = "sha256"
                    elif hash_col is not None and col_idx == hash_col:
                        recognized = "hash_value"
                    elif check_mode_col is not None and col_idx == check_mode_col:
                        recognized = "check_mode"
                    elif proxy_country_col is not None and col_idx == proxy_country_col:
                        recognized = "proxy_country"
                    elif vps_info_col is not None and col_idx == vps_info_col:
                        recognized = "vps_info"
                    elif artifact_url_col is not None and col_idx == artifact_url_col:
                        recognized = "artifact_url"
                    elif open_service_url_col is not None and col_idx == open_service_url_col:
                        recognized = "open_service_url"
                    elif adjust_key_col is not None and col_idx == adjust_key_col:
                        recognized = "adjust_key"
                    elif b_entry_name_col is not None and col_idx == b_entry_name_col:
                        recognized = "b_entry_name"
                    elif a_package_col is not None and col_idx == a_package_col:
                        recognized = "a_package"
                    fields.append(Field(
                        name=header,
                        value=value,
                        column_index=col_idx,
                        row_index=row_idx,
                        recognized_as=recognized,
                    ))

                sheet_view = SheetView(
                    spreadsheet_id=ss.id,
                    sheet_name=ss.name,
                    fields=fields,
                    fetched_at=fetched_at,
                )

                status = parse_status(row[status_col - 1]) if status_col and status_col <= len(row) else None
                # sheet 状态列原文本（strip；空 → None）
                raw_cell = row[status_col - 1] if status_col and status_col <= len(row) else None
                status_raw = raw_cell.strip() if raw_cell else None
                status_raw = status_raw or None
                name = (row[name_col - 1].strip() or None) if name_col and name_col <= len(row) else None
                pkg_name = parse_package_name(row[pkg_col - 1]) if pkg_col and pkg_col <= len(row) else None
                # 支付状态（独立列；找不到时为 None）
                pay_raw = row[pay_col - 1].strip() if pay_col and pay_col <= len(row) else None
                pay_raw = pay_raw or None
                payment = parse_payment_status(pay_raw)
                # 商店地址（GP/App Store URL）
                store_url = row[store_col - 1].strip() if store_col and store_col <= len(row) else None
                store_url = store_url or None
                # 上架地区
                launch_region = row[region_col - 1].strip() if region_col and region_col <= len(row) else None
                launch_region = launch_region or None
                # 在架监控配置(可空,空时用默认 direct)
                check_mode_raw = row[check_mode_col - 1].strip() if check_mode_col and check_mode_col <= len(row) else ""
                check_mode = "proxy" if check_mode_raw in ("代理", "proxy", "Proxy", "PROXY") else "direct"
                proxy_country_raw = row[proxy_country_col - 1].strip() if proxy_country_col and proxy_country_col <= len(row) else ""
                proxy_country = proxy_country_raw or None
                # WW 项目基础字段（对外 API 暴露的那几个）
                open_service_url = row[open_service_url_col - 1].strip() if open_service_url_col and open_service_url_col <= len(row) else ""
                open_service_url = open_service_url or None
                adjust_key = row[adjust_key_col - 1].strip() if adjust_key_col and adjust_key_col <= len(row) else ""
                adjust_key = adjust_key or None
                b_entry_name = row[b_entry_name_col - 1].strip() if b_entry_name_col and b_entry_name_col <= len(row) else ""
                b_entry_name = b_entry_name or None
                a_package = row[a_package_col - 1].strip() if a_package_col and a_package_col <= len(row) else ""
                a_package = a_package or None

                if pid not in projects_by_id:
                    projects_by_id[pid] = Project(
                        project_id=pid,
                        project_name=name,
                        package_name=pkg_name,
                        store_url=store_url,
                        launch_region=launch_region,
                        status=status,
                        status_raw=status_raw,
                        status_changed_at=fetched_at,  # 首次见到该状态的时间
                        payment_status=payment,
                        payment_raw=pay_raw,
                        payment_changed_at=fetched_at if payment else None,
                        check_mode=check_mode,
                        proxy_country=proxy_country,
                        open_service_url=open_service_url,
                        adjust_key=adjust_key,
                        b_entry_name=b_entry_name,
                        a_package=a_package,
                        sheets=[sheet_view],
                    )
                else:
                    p = projects_by_id[pid]
                    if name and not p.project_name:
                        p.project_name = name
                    if pkg_name and not p.package_name:
                        p.package_name = pkg_name
                    if store_url and not p.store_url:
                        p.store_url = store_url
                    if launch_region and not p.launch_region:
                        from src.country import normalize_country
                        p.launch_region = launch_region
                        p.launch_region_code = normalize_country(launch_region)
                    # 在架监控配置(首次见到或值更新时写入)
                    if check_mode_raw and p.check_mode == "direct" and check_mode == "proxy":
                        p.check_mode = check_mode
                    if proxy_country and not p.proxy_country:
                        p.proxy_country = proxy_country
                    # WW 基础字段：先到先得，空则补（与 package_name 同规则）
                    if open_service_url and not p.open_service_url:
                        p.open_service_url = open_service_url
                    if adjust_key and not p.adjust_key:
                        p.adjust_key = adjust_key
                    if b_entry_name and not p.b_entry_name:
                        p.b_entry_name = b_entry_name
                    if a_package and not p.a_package:
                        p.a_package = a_package
                    # 支付状态首次见到时写入；后续 sheet 可更新
                    if payment is not None:
                        if p.payment_status != payment:
                            if p.payment_status is not None:
                                p.payment_changed_at = fetched_at
                            p.payment_status = payment
                    if pay_raw and pay_raw != p.payment_raw:
                        p.payment_raw = pay_raw
                    if status:
                        if p.status != status:
                            # 状态变了，记录历史
                            if p.status is not None:
                                p.status_history.append((p.status, p.status_changed_at or fetched_at))
                            p.status = status
                            p.status_changed_at = fetched_at
                    # 状态没变也允许更新 status_raw（多 sheet 可能写不同原文本）
                    if status_raw and (p.status_raw != status_raw):
                        p.status_raw = status_raw
                    p.sheets.append(sheet_view)

        return list(projects_by_id.values())

    def update_cell(
        self,
        spreadsheet_name: str,
        worksheet_name: str,
        row: int,
        col: int,
        new_value: str,
    ) -> str:
        """写入单元格，重读校验，返回最终值。

        Args:
            spreadsheet_name: 语义上是 spreadsheet_id（来自 SheetView.spreadsheet_id，
                              经前端 field_id 编码透传）。参数名保留旧名以减少调用方改动，
                              实际语义在 src/models/project.py:SheetView 里有定义。
            worksheet_name: tab 名(worksheet title)。
            row, col: 1-indexed 单元格位置。
            new_value: 写入的新值。

        Raises:
            WriteVerificationError: 写后读出的值与 new_value 不一致。

        修复说明: 之前用 client.open() 按名字查 spreadsheet,但传入的是 ID 字串,
        gspread 按名字找不到 → StopIteration → API 返回 502 "transport error"。
        """
        sh = self.client.open_by_key(spreadsheet_name)
        ws = sh.worksheet(worksheet_name)
        ws.update_cell(row, col, new_value)
        verified = ws.cell(row, col).value
        if verified != new_value:
            raise WriteVerificationError(
                f"Write verification failed at {spreadsheet_name}!{worksheet_name} "
                f"({row},{col}): wrote {new_value!r}, read {verified!r}"
            )
        return verified

    def find_row_by_project_id(
        self,
        spreadsheet_id: str,
        worksheet_name: str,
        project_id: str,
    ) -> Optional[int]:
        """根据 project_id 列查找项目所在行号（1-indexed）。找不到返回 None。

        Phase 3 商店监测：检测到上架后用这个定位要 update_cell 的行。
        """
        sh = self.client.open_by_key(spreadsheet_id)
        ws = sh.worksheet(worksheet_name)
        rows = ws.get_all_values()
        for idx, row in enumerate(rows[1:], start=2):
            if row and row[0] == project_id:
                return idx
        return None

    def find_project_id_cells(
        self,
        spreadsheet_id: str,
        worksheet_name: str,
        project_id: str,
    ) -> list[tuple[int, int]]:
        """找出该表里所有「项目编号」列值等于 project_id 的单元格 (row, col)。

        编号列位置由 HeaderDetector 按表头检测 —— 不一定在第一列。
        同一个编号可能出现在多行（项目跨多张表），改号时要全改。
        表里没有编号列 → 返回空列表（不是报错）。
        """
        sh = self.client.open_by_key(spreadsheet_id)
        ws = sh.worksheet(worksheet_name)
        rows = ws.get_all_values()
        if not rows:
            return []
        pid_col = HeaderDetector(rows[0]).find_column(PROJECT_ID_CANDIDATES)
        if pid_col is None:
            return []
        out: list[tuple[int, int]] = []
        for row_idx, row in enumerate(rows[1:], start=2):
            if pid_col > len(row):
                continue
            if (row[pid_col - 1] or "").strip() == project_id:
                out.append((row_idx, pid_col))
        return out

    def find_reconciliation_rows(
        self,
        spreadsheet_id: str,
        worksheet_name: str,
        project_id: str,
    ) -> list[int]:
        """对账表里 B 列（编号列）值等于 project_id 的行号（1-indexed）。

        对账表 schema 固定：B 列 = 项目编号（见 append_reconciliation）。
        """
        sh = self.client.open_by_key(spreadsheet_id)
        ws = sh.worksheet(worksheet_name)
        rows = ws.get_all_values()
        out: list[int] = []
        for row_idx, row in enumerate(rows[1:], start=2):
            if len(row) < 2:
                continue
            if (row[1] or "").strip() == project_id:
                out.append(row_idx)
        return out

    def append_row(
        self,
        spreadsheet_id: str,
        worksheet_name: str,
        values: dict,
    ) -> None:
        """在 sheet 末尾追加一行,字段值按 HeaderDetector 自动定位列。

        Args:
            spreadsheet_id: spreadsheet 的 ID（不是 name）。
            worksheet_name: tab 名。
            values: 字段名到值的映射,例如
                {"project_id": "BMW-789", "status": "对方下单",
                 "project_name": "...", "package_name": "...", "launch_region": "..."}。
                支持的字段: project_id / status / project_name / package_name / launch_region。
                未识别的字段(不在 HeaderDetector 候选里)静默忽略;
                缺失的列(表里没有该字段)整列留空,不影响其他列写入。

        Raises:
            gspread.APIError: 网络/权限错误(由调用方 502 处理)。
        """
        sh = self.client.open_by_key(spreadsheet_id)
        ws = sh.worksheet(worksheet_name)
        headers = ws.row_values(1)
        if not headers:
            raise ValueError(f"sheet '{worksheet_name}' has no header row")
        detector = HeaderDetector(headers)

        field_to_candidates = {
            "project_id": PROJECT_ID_CANDIDATES,
            "status": STATUS_CANDIDATES,
            "project_name": PROJECT_NAME_CANDIDATES,
            "package_name": PACKAGE_NAME_CANDIDATES,
            "launch_region": LAUNCH_REGION_CANDIDATES,
            "store_url": STORE_URL_CANDIDATES,
            # === WW 项目新增字段(基础输入,总是出现在表单)===
            "open_service_url": OPEN_SERVICE_URL_CANDIDATES,
            "adjust_key": ADJUST_KEY_CANDIDATES,
            "b_entry_name": B_ENTRY_NAME_CANDIDATES,
            "a_package": A_PACKAGE_CANDIDATES,
            # === info 字段(新增项目表单可用,/info 命令也用)===
            "class_name": CLASS_NAME_CANDIDATES,
            "privacy_policy": PRIVACY_POLICY_CANDIDATES,
            "sha1": SHA1_CANDIDATES,
            "sha256": SHA256_CANDIDATES,
            "hash_value": HASH_CANDIDATES,
            # === 在架监控 ===
            "check_mode": CHECK_MODE_CANDIDATES,
            "proxy_country": PROXY_COUNTRY_CANDIDATES,
        }

        row_data = [""] * len(headers)
        for field_key, value in values.items():
            candidates = field_to_candidates.get(field_key)
            if candidates is None:
                continue
            col_idx = detector.find_column(candidates)
            if col_idx is not None and 1 <= col_idx <= len(row_data):
                row_data[col_idx - 1] = str(value)

        ws.append_row(row_data, value_input_option="USER_ENTERED")

    def get_info_field_columns(
        self,
        spreadsheet: SpreadsheetConfig,
    ) -> list[dict]:
        """读取 master 表头,返回表里实际存在的 info 字段列表(给前端"新增项目"表单用)。

        每条形如 {"key": "class_name", "label": "主activity类名", "header": "主activity类名"}。
        - key: 内部字段名(对应 NewProjectBody / append_row 的 values 键)
        - label: 中文标签(给 UI 表单 input 显示)
        - header: sheet 里实际的列名(展示用)
        表里没有的 info 列不会出现在结果中。
        """
        sh = self.client.open_by_key(spreadsheet.id)
        ws = sh.worksheet(spreadsheet.name)
        headers = ws.row_values(1)

        # info 字段定义(key, 中文 label, 候选列名)
        info_defs = [
            ("class_name", "主activity类名", CLASS_NAME_CANDIDATES),
            ("privacy_policy", "隐私政策", PRIVACY_POLICY_CANDIDATES),
            ("sha1", "SHA-1", SHA1_CANDIDATES),
            ("sha256", "SHA-256", SHA256_CANDIDATES),
            ("hash_value", "hash值", HASH_CANDIDATES),
        ]
        detector = HeaderDetector(headers)
        out: list[dict] = []
        for key, label, candidates in info_defs:
            col_idx = detector.find_column(candidates)
            if col_idx is None:
                continue
            # 找到的列索引对应的 header 文本(用于 UI 显示真实列名)
            header_text = headers[col_idx - 1].strip() if col_idx - 1 < len(headers) else label
            out.append({"key": key, "label": label, "header": header_text})
        return out

    def find_column_by_header(
        self,
        spreadsheet_id: str,
        worksheet_name: str,
        header_name: str,
    ) -> Optional[int]:
        """根据 header_name 找列号（1-indexed）。"""
        sh = self.client.open_by_key(spreadsheet_id)
        ws = sh.worksheet(worksheet_name)
        headers = ws.row_values(1)
        for idx, h in enumerate(headers, start=1):
            if h.strip() == header_name.strip():
                return idx
        return None

    def append_reconciliation(
        self,
        spreadsheet_id: str,
        worksheet_name: str,
        project_id: str,
        amount: float,
    ) -> None:
        """在对账表里追加一行。

        对账表 schema(B/D 列写值,其他列由用户管理):
        - B 列 = 项目编号
        - D 列 = 应结算金额

        用 update_cell 精确写入,避免覆盖其他列。
        """
        sh = self.client.open_by_key(spreadsheet_id)
        ws = sh.worksheet(worksheet_name)
        all_values = ws.get_all_values()
        next_row = len(all_values) + 1
        # B 列 = 2(项目编号),D 列 = 4(应结算金额);一次写完(2 次写请求也是配额)
        set_cells(ws, [(next_row, 2, project_id), (next_row, 4, amount)])

    def update_cell_by_header(
        self,
        spreadsheet_id: str,
        worksheet_name: str,
        row: int,
        header_name: str,
        new_value: str,
    ) -> str:
        """按 header 名定位列 + 行号，写入并校验。"""
        col = self.find_column_by_header(spreadsheet_id, worksheet_name, header_name)
        if col is None:
            raise ValueError(f"Header {header_name!r} not found in {worksheet_name}")
        # 调用底层的 update_cell（用 spreadsheet_id 重新打开）
        sh = self.client.open_by_key(spreadsheet_id)
        ws = sh.worksheet(worksheet_name)
        ws.update_cell(row, col, new_value)
        verified = ws.cell(row, col).value
        if verified != new_value:
            raise WriteVerificationError(
                f"Write verification failed at {worksheet_name} "
                f"({row},{header_name}={col}): wrote {new_value!r}, read {verified!r}"
            )
        return verified


class WriteVerificationError(RuntimeError):
    """写后重读校验失败。"""
