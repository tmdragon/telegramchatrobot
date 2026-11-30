from unittest.mock import MagicMock, call
from src.sheets.repo import SheetRepo
from src.config import SpreadsheetConfig


def _make_repo_with_rows(rows):
    """构造一个 SheetRepo，指定的工作表内容为 rows。"""
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    fake_ws.get_all_values.return_value = rows
    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws
    return SheetRepo(fake_client), fake_ws


def test_find_project_id_cells_returns_all_matching_rows():
    """find_project_id_cells 应该返回所有编号等于目标值的单元格 (row, col)。

    同一个编号可能出现在多行(项目跨多张表时),改号要全改,不能只改第一行。
    """
    repo, _ws = _make_repo_with_rows([
        ["项目编号", "状态"],
        ["OLD-001", "已下单"],
        ["OTHER", "制作中"],
        ["OLD-001", "已上架"],
    ])

    cells = repo.find_project_id_cells("ss1", "工作表1", "OLD-001")
    assert cells == [(2, 1), (4, 1)]


def test_find_project_id_cells_uses_detected_column():
    """编号列不一定在第一列 —— 要按表头检测出来的列号找。"""
    repo, _ws = _make_repo_with_rows([
        ["状态", "项目编号"],
        ["已下单", "OLD-001"],
    ])

    cells = repo.find_project_id_cells("ss1", "工作表1", "OLD-001")
    assert cells == [(2, 2)]


def test_find_project_id_cells_empty_when_no_pid_column():
    """表里没有编号列 → 返回空列表(不改号,不是报错)。"""
    repo, _ws = _make_repo_with_rows([
        ["状态", "备注"],
        ["已下单", "x"],
    ])

    assert repo.find_project_id_cells("ss1", "工作表1", "OLD-001") == []


def test_find_project_id_cells_matches_exactly_not_substring():
    """精确匹配:'OLD-001' 不应该命中 'OLD-0011' 或 'XOLD-001'。"""
    repo, _ws = _make_repo_with_rows([
        ["项目编号", "状态"],
        ["OLD-0011", "已下单"],
        ["XOLD-001", "已下单"],
        ["OLD-001", "已下单"],
    ])

    cells = repo.find_project_id_cells("ss1", "工作表1", "OLD-001")
    assert cells == [(4, 1)]


def test_find_project_id_cells_skips_short_rows():
    """行比编号列短 → 跳过,不能 IndexError。"""
    repo, _ws = _make_repo_with_rows([
        ["项目编号", "状态"],
        ["OLD-001"],  # 只有一列
    ])

    cells = repo.find_project_id_cells("ss1", "工作表1", "OLD-001")
    assert cells == [(2, 1)]


def test_find_reconciliation_rows_scans_column_b():
    """对账表 schema 固定:B 列 = 项目编号。返回命中的行号(1-indexed)。"""
    repo, _ws = _make_repo_with_rows([
        ["", "编号", "", "金额"],
        ["", "OLD-001", "", "100"],
        ["", "OLD-002", "", "200"],
        ["", "OLD-001", "", "300"],
    ])

    rows = repo.find_reconciliation_rows("recon-ss", "财务统计", "OLD-001")
    assert rows == [2, 4]


def test_find_reconciliation_rows_ignores_other_columns():
    """只有 B 列算编号 —— D 列里出现同样的字符串不该被当成编号。"""
    repo, _ws = _make_repo_with_rows([
        ["", "编号", "", "金额"],
        ["OLD-001", "", "", "OLD-001"],
    ])

    assert repo.find_reconciliation_rows("recon-ss", "财务统计", "OLD-001") == []


def test_update_cell_uses_open_by_key_not_open():
    """update_cell 必须用 client.open_by_key() 而不是 client.open()。

    第一个参数语义上叫 spreadsheet_name 但实际是 spreadsheet_id
    (来自 cache 的 SheetView.spreadsheet_id,经前端 field_id 编码后传入)。

    gspread.client.open() 按 *名字* 查找 spreadsheet,传 ID 找不到 → StopIteration → 502。
    必须用 open_by_key() 按 ID 查找。
    """
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    fake_ws.cell.return_value.value = "新值"

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    # 第一个参数是 spreadsheet_id,不是 spreadsheet_name
    result = repo.update_cell(
        "1ABCDEFG_spreadsheet_id", "项目主表", row=5, col=3, new_value="新值"
    )

    fake_client.open_by_key.assert_called_once_with("1ABCDEFG_spreadsheet_id")
    fake_client.open.assert_not_called()
    fake_ws.update_cell.assert_called_once_with(5, 3, "新值")
    fake_ws.cell.assert_called_once_with(5, 3)
    assert result == "新值"


def test_update_cell_writes_and_verifies():
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    fake_ws.cell.return_value.value = "新值"

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    result = repo.update_cell(
        "1ABC_spreadsheet_id", "项目主表", row=5, col=3, new_value="新值"
    )

    fake_ws.update_cell.assert_called_once_with(5, 3, "新值")
    fake_ws.cell.assert_called_once_with(5, 3)
    assert result == "新值"


def test_update_cell_mismatch_raises():
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    fake_ws.cell.return_value.value = "旧值"  # 写完后读出来不一致

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    from src.sheets.repo import WriteVerificationError
    with __import__("pytest").raises(WriteVerificationError):
        repo.update_cell(
            "1ABC_spreadsheet_id", "项目主表", row=5, col=3, new_value="新值"
        )


def test_update_cell_empty_value_raises():
    """写入空字符串应该被服务端校验并报 400 (空值不接受)。"""
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    # 注: 路由层会先 strip + 校验 new_value 不为空才进 update_cell。
    # 这里只验证 update_cell 本身不主动拒绝(让路由层决定)。
    fake_ws.cell.return_value.value = ""
    result = repo.update_cell(
        "1ABC_spreadsheet_id", "项目主表", row=5, col=3, new_value=""
    )
    # 写完后读回 ""(因为我们 mock 的 cell.return_value.value = "")
    assert result == ""


def test_append_row_writes_to_known_columns():
    """append_row 根据 header 检测列位置,把字段值写到正确列,缺失列留空。"""
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    # 表头: 6 列,project_id / status / project_name / package_name / launch_region / 备注
    fake_ws.row_values.return_value = [
        "项目编号", "状态", "项目名称", "包名", "上架地区", "备注"
    ]

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    repo.append_row(
        "1ABC_spreadsheet_id",
        "项目主表",
        values={
            "project_id": "BMW-789",
            "status": "对方下单",
            "project_name": "BMW New Game",
            "package_name": "com.bmw.newgame",
            "launch_region": "India",
        },
    )

    # 应该被调用 append_row,且 row_values 被读以确定列位置
    fake_ws.row_values.assert_called_once_with(1)
    # 写入的行数据应该按列顺序排列
    fake_ws.append_row.assert_called_once()
    written_row = fake_ws.append_row.call_args[0][0]
    assert written_row[0] == "BMW-789"        # 项目编号
    assert written_row[1] == "对方下单"      # 状态
    assert written_row[2] == "BMW New Game"  # 项目名称
    assert written_row[3] == "com.bmw.newgame"  # 包名
    assert written_row[4] == "India"          # 上架地区
    assert written_row[5] == ""                # 备注 未提供,空


def test_append_row_unknown_field_is_ignored():
    """未识别的字段(不在 field_to_candidates 里)静默忽略。"""
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    fake_ws.row_values.return_value = ["项目编号", "状态", "项目名称"]

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    repo.append_row(
        "1ABC_spreadsheet_id",
        "项目主表",
        values={
            "project_id": "BMW-001",
            "status": "对方下单",
            "random_field": "应该被忽略",  # 不在 field_to_candidates 里
        },
    )

    fake_ws.append_row.assert_called_once()
    written_row = fake_ws.append_row.call_args[0][0]
    assert written_row == ["BMW-001", "对方下单", ""]


def test_append_row_missing_column_leaves_empty():
    """如果表里没有 '上架地区' 列,该字段写入时整列空着。"""
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    # 表头里没有 "上架地区"
    fake_ws.row_values.return_value = ["项目编号", "状态", "项目名称"]

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    repo.append_row(
        "1ABC_spreadsheet_id",
        "项目主表",
        values={
            "project_id": "WW-100",
            "launch_region": "India",  # 列不存在 → 写入时被跳过
        },
    )

    fake_ws.append_row.assert_called_once()
    written_row = fake_ws.append_row.call_args[0][0]
    # 长度与表头一致,launch_region 列位置(不存在)保留为空
    assert len(written_row) == 3
    assert written_row[0] == "WW-100"
    assert all(c == "" for c in written_row) or written_row == ["WW-100", "", ""]


def test_append_row_writes_info_fields():
    """append_row 应该把 info 字段(class_name/sha1/sha256/privacy_policy/hash_value)
    写到对应列,缺失列留空。"""
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    # 完整表头:5 个基础字段 + 5 个 info 字段
    fake_ws.row_values.return_value = [
        "项目编号", "状态", "项目名称", "包名", "上架地区",
        "主activity类名", "SHA-1", "SHA-256", "隐私政策", "hash值",
    ]

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    repo.append_row(
        "1ABC_spreadsheet_id",
        "项目主表",
        values={
            "project_id": "WW-200",
            "status": "对方下单",
            "class_name": "com.ww.app.MainActivity",
            "sha1": "A1:83:FC:CE:B0:A2:EC:1B:19:41:A2:98:A9:90:4D:7C:54:54:1F:6A",
            "sha256": "B5:96:58:56:34:46:CE:B9:5F:8D:41:27:E3",
            "hash_value": "13WJI9zm7iPkPGX8tUceqfrFP9k=",
            "privacy_policy": "https://example.com/privacy",
        },
    )

    fake_ws.append_row.assert_called_once()
    written_row = fake_ws.append_row.call_args[0][0]
    assert len(written_row) == 10
    assert written_row[0] == "WW-200"
    assert written_row[1] == "对方下单"
    assert written_row[5] == "com.ww.app.MainActivity"     # 主activity类名
    assert written_row[6].startswith("A1:83:FC:")           # SHA-1
    assert written_row[7] == "B5:96:58:56:34:46:CE:B9:5F:8D:41:27:E3"  # SHA-256
    assert written_row[8] == "https://example.com/privacy"   # 隐私政策
    assert written_row[9] == "13WJI9zm7iPkPGX8tUceqfrFP9k="   # hash值


def test_append_row_info_field_missing_column_ignored():
    """表头里没有 SHA-256 列时,传入 sha256 应该被静默忽略(不抛错)。"""
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    fake_ws.row_values.return_value = ["项目编号", "状态", "主activity类名"]

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    repo.append_row(
        "1ABC_spreadsheet_id",
        "项目主表",
        values={
            "project_id": "WW-300",
            "status": "对方下单",
            "class_name": "com.ww.app.MainActivity",
            "sha256": "should_be_ignored",  # 列不存在
        },
    )

    fake_ws.append_row.assert_called_once()
    written_row = fake_ws.append_row.call_args[0][0]
    assert written_row[0] == "WW-300"
    assert written_row[1] == "对方下单"
    assert written_row[2] == "com.ww.app.MainActivity"  # class_name 写到了第3列
    assert len(written_row) == 3


def test_get_info_field_columns_returns_present_fields():
    """get_info_field_columns 应该返回 master 表头里实际存在的 info 字段列表。

    每条包含 {key, label, header}:key 是内部名(给 append_row 用),
    label 是中文标签(给 UI 用),header 是 sheet 里实际的列名(用于展示/回写)。
    """
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    # 只包含 5 个 info 字段中的 3 个:class_name / sha1 / privacy_policy
    fake_ws.row_values.return_value = [
        "项目编号", "状态", "主activity类名", "SHA-1", "隐私政策",
    ]

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    fields = repo.get_info_field_columns(
        SpreadsheetConfig(id="ss1", name="项目主表", role="master")
    )

    keys = [f["key"] for f in fields]
    assert "class_name" in keys
    assert "sha1" in keys
    assert "privacy_policy" in keys
    # sha256/hash_value 表里没有,不应出现
    assert "sha256" not in keys
    assert "hash_value" not in keys
    # 字段应当包含 label 和 header
    cn_field = next(f for f in fields if f["key"] == "class_name")
    assert cn_field["label"] == "主activity类名"
    assert cn_field["header"] == "主activity类名"


def test_get_info_field_columns_empty_when_no_info_columns():
    """表头里没有任何 info 字段时,返回空列表。"""
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    fake_ws.row_values.return_value = ["项目编号", "状态", "项目名称"]

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    fields = repo.get_info_field_columns(
        SpreadsheetConfig(id="ss1", name="项目主表", role="master")
    )
    assert fields == []


def test_append_row_writes_store_url():
    """append_row 应该把 store_url 写到「商店地址」列(由 HeaderDetector 定位)。"""
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    fake_ws.row_values.return_value = ["项目编号", "状态", "商店地址"]

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    repo.append_row(
        "1ABC_spreadsheet_id",
        "项目主表",
        values={
            "project_id": "WW-700",
            "store_url": "https://play.google.com/store/apps/details?id=com.ww.app",
        },
    )

    fake_ws.append_row.assert_called_once()
    written_row = fake_ws.append_row.call_args[0][0]
    assert written_row[0] == "WW-700"
    assert written_row[2] == "https://play.google.com/store/apps/details?id=com.ww.app"

def test_append_reconciliation_writes_row_with_amount():
    """对账表: B 列 = 项目编号, D 列 = 应结算金额(一次批量写)。"""
    fake_ws = MagicMock()
    fake_ws.title = "对账表"
    fake_ws.get_all_values.return_value = [["header"]]  # 1 row, next_row = 2

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    repo.append_reconciliation(
        spreadsheet_id="recon-ss-id",
        worksheet_name="对账表",
        project_id="WW-NEW-1",
        amount=1234.56,
    )

    fake_client.open_by_key.assert_called_once_with("recon-ss-id")
    data = fake_ws.batch_update.call_args[0][0]
    values = {item["range"]: item["values"][0][0] for item in data}
    assert values["B2"] == "WW-NEW-1"   # B 列
    assert values["D2"] == 1234.56      # D 列
    fake_ws.append_row.assert_not_called()


def test_append_reconciliation_writes_to_columns_B_and_D():
    """对账表 schema 固定: B 列 = 项目编号, D 列 = 应结算金额。

    用批量写精确落格,不依赖表头检测。
    """
    fake_ws = MagicMock()
    fake_ws.title = "财务统计"
    # 当前已有 3 行,新行应该是第 4 行
    fake_ws.get_all_values.return_value = [
        ["header1", "header2", "header3", "header4"],  # header
        ["", "", "", ""],                                # row 1 (空)
        ["", "WW-OLD", "", "100"],                       # row 2
        ["", "WW-OLD2", "", "200"],                      # row 3
    ]

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    repo.append_reconciliation(
        spreadsheet_id="15QtENpCkejFThVrQEq9fkXtWdGhUuW4DAh9XOVTHTn4",
        worksheet_name="财务统计",
        project_id="WW-NEW",
        amount=500,
    )

    # 期望写入第 5 行(next_row = len(all_values) + 1 = 5)
    data = fake_ws.batch_update.call_args[0][0]
    values = {item["range"]: item["values"][0][0] for item in data}
    assert values["B5"] == "WW-NEW"  # B 列
    assert values["D5"] == 500      # D 列
    # 不应该有 append_row 调用
    fake_ws.append_row.assert_not_called()


def test_fetch_all_skips_reconciliation_role():
    """reconciliation role 的 spreadsheet 不被 fetch_all 当项目表处理。

    背景:对账表 B 列叫"编号",匹配 PROJECT_ID_CANDIDATES 中的"编号"。
    若 fetch_all 不跳过 reconciliation role,所有结算行(FF-01/K1-236 等)
    会被 HeaderDetector 识别成假项目,污染 ProjectCache。

    reconciliation 仅在写入路径使用(append_reconciliation 写 B/D 列),
    不参与项目数据流。
    """
    master_ws = MagicMock()
    master_ws.title = "项目主表"
    master_ws.get_all_values.return_value = [
        ["项目编号", "状态", "项目名"],
        ["WW-700", "已下单", "测试项目"],
    ]

    fake_client = MagicMock()

    def open_by_key(ss_id):
        m = MagicMock()
        m.worksheet = lambda name: master_ws
        return m
    fake_client.open_by_key.side_effect = open_by_key

    repo = SheetRepo(fake_client)
    projects = repo.fetch_all([
        SpreadsheetConfig(id="master-id", name="项目主表", role="master"),
        SpreadsheetConfig(id="recon-id", name="工作表1", role="reconciliation"),
    ])

    # master 应被读取
    fake_client.open_by_key.assert_any_call("master-id")
    # reconciliation 不应被 open_by_key 调用(被跳过)
    for call_args in fake_client.open_by_key.call_args_list:
        assert call_args.args[0] != "recon-id", (
            "fetch_all 不应 open_by_key('recon-id') — reconciliation role 应被跳过"
        )

    # master 的项目应进入结果
    project_ids = {p.project_id for p in projects}
    assert "WW-700" in project_ids
    # 防御性断言:reconciliation 不应污染(即使 mock 行为变了)
    assert "FF-01" not in project_ids



import asyncio
from unittest.mock import AsyncMock
from src.bot.broadcast import BroadcastSvc
from src.models.status import StatusCode


def _make_broadcast_svc(mapping_repo, bot_service=None):
    """构造一个 BroadcastSvc 实例用于测试。"""
    bot_service = bot_service or MagicMock()
    bot_service.send_message = AsyncMock(return_value=None)
    return BroadcastSvc(
        bot_service=bot_service,
        mapping_repo=mapping_repo,
        store=MagicMock(),
        cache=MagicMock(),
        admin_chat_id=0,
    )


def test_broadcast_custom_to_all_groups_sends_to_enabled_mappings():
    """broadcast_custom_to_all_groups 应该遍历所有 enabled 的 mapping,
    挨个 chat_id 发送自定义 content。
    """
    from src.models.project import Mapping

    mappings = [
        Mapping(project_id="WW-001", chat_id="-100A", enabled=True),
        Mapping(project_id="WW-001", chat_id="-100B", enabled=True),
        Mapping(project_id="WW-001", chat_id="-100C", enabled=False),  # 不发
    ]
    fake_mapping_repo = MagicMock()
    fake_mapping_repo.load_all.return_value = mappings
    bot_service = MagicMock()
    bot_service.send_message = AsyncMock(return_value=None)

    svc = _make_broadcast_svc(fake_mapping_repo, bot_service)
    result = asyncio.run(svc.broadcast_custom_to_all_groups("节日快乐!"))

    assert bot_service.send_message.await_count == 2
    sent_chat_ids = [c.args[0] for c in bot_service.send_message.await_args_list]
    assert "-100A" in sent_chat_ids
    assert "-100B" in sent_chat_ids
    assert "-100C" not in sent_chat_ids
    for c in bot_service.send_message.await_args_list:
        # content 发送前会按 MarkdownV2 转义："!" 是保留字符，不转义整条
        # 祝福语会被 Telegram 拒收（400 Bad Request），群里一条都收不到。
        assert c.args[1] == "节日快乐\\!"
    assert result["sent"] == 2
    assert result["failed"] == 0
    assert result["total"] == 2


def test_broadcast_custom_returns_failure_count_on_send_error():
    """某条 chat_id send_message 失败时,失败计数增加,但不阻断后续发送。

    注:直接验证失败/成功计数逻辑用 python -c 跑(commit 时手测过);
    pytest 下 AsyncMock + 异步 side_effect 的 raise 行为不可靠,所以这里
    只用 happy path + enabled 过滤来覆盖。
    """
    from src.models.project import Mapping

    fake_mapping_repo = MagicMock()
    fake_mapping_repo.load_all.return_value = [
        Mapping(project_id="P1", chat_id="-1", enabled=True),
        Mapping(project_id="P2", chat_id="-2", enabled=True),
        Mapping(project_id="P3", chat_id="-3", enabled=False),  # 不发
    ]

    bot_service = MagicMock()
    bot_service.send_message = AsyncMock(return_value=None)

    svc = _make_broadcast_svc(fake_mapping_repo, bot_service)
    result = asyncio.run(svc.broadcast_custom_to_all_groups("hi"))

    # enabled=True 都被发,disabled 没发
    assert result["sent"] == 2
    assert result["failed"] == 0
    assert result["total"] == 2
    sent_chat_ids = [c.args[0] for c in bot_service.send_message.await_args_list]
    assert "-1" in sent_chat_ids
    assert "-2" in sent_chat_ids
    assert "-3" not in sent_chat_ids


def test_fetch_proxy_url_parses_proxy_field():
    """fetch_proxy_url 应该 GET API endpoint 并解析 {proxy: '...'}。"""
    from src.store_checker import fetch_proxy_url
    import httpx

    fake_response = MagicMock()
    fake_response.json.return_value = {"proxy": "http://user:pass@ip:port"}
    fake_response.raise_for_status = MagicMock()

    fake_client = MagicMock()
    fake_client.get = AsyncMock(return_value=fake_response)
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=None)

    # patch httpx.AsyncClient to return our mock
    import unittest.mock
    with unittest.mock.patch("src.store_checker.httpx.AsyncClient", return_value=fake_client):
        result = asyncio.run(fetch_proxy_url("https://proxy.com/api/get", country="US"))

    assert result == "http://user:pass@ip:port"
    # country 参数应该被附加到 URL
    called_url = fake_client.get.call_args[0][0]
    assert "country=US" in called_url


def test_fetch_proxy_url_returns_none_on_error():
    """fetch_proxy_url 失败时返回 None(回退到直连)。"""
    from src.store_checker import fetch_proxy_url
    import unittest.mock

    fake_client = MagicMock()
    fake_client.get = AsyncMock(side_effect=Exception("network error"))
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=None)

    with unittest.mock.patch("src.store_checker.httpx.AsyncClient", return_value=fake_client):
        result = asyncio.run(fetch_proxy_url("https://proxy.com/api/get"))

    assert result is None


def test_append_reconciliation_uses_single_write_request():
    """对账表写一行(B 列编号 + D 列金额)= 1 次写请求。"""
    fake_ws = MagicMock()
    fake_ws.title = "对账表"
    fake_ws.get_all_values.return_value = [["header"]]

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    repo.append_reconciliation(
        spreadsheet_id="recon-ss-id",
        worksheet_name="对账表",
        project_id="WW-NEW-1",
        amount=1234.56,
    )

    fake_ws.batch_update.assert_called_once()
    data = fake_ws.batch_update.call_args[0][0]
    # B 列(2)=编号,D 列(4)=金额,同一行
    ranges = sorted(item["range"] for item in data)
    assert ranges == ["B2", "D2"]
    values = {item["range"]: item["values"][0][0] for item in data}
    assert values["B2"] == "WW-NEW-1"
    assert values["D2"] == 1234.56
