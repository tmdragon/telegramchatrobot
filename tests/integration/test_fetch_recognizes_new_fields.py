"""Tests for SheetRepo.fetch_all recognizing new field candidates for /info."""
from unittest.mock import MagicMock
from src.sheets.repo import SheetRepo
from src.config import SpreadsheetConfig


def test_fetch_all_tags_class_name_field():
    """fetch_all 应该把'主activity类名'列标记为 recognized_as='class_name'。"""
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    fake_ws.get_all_values.return_value = [
        ["项目编号", "状态", "项目名称", "主activity类名"],
        ["WW-001", "已上架", "Tower up up", "com.gggame.towerup.game1.MainActivity"],
    ]

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    projects = repo.fetch_all([
        SpreadsheetConfig(id="ss1", name="项目主表", role="master"),
    ])

    p = projects[0]
    class_name_field = next((f for f in p.sheets[0].fields if f.recognized_as == "class_name"), None)
    assert class_name_field is not None
    assert class_name_field.value == "com.gggame.towerup.game1.MainActivity"


def test_fetch_all_tags_sha_fields():
    """fetch_all 应该把 SHA-1 / SHA-256 / hash值 列标记。"""
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    fake_ws.get_all_values.return_value = [
        ["项目编号", "SHA-1", "SHA-256", "hash值"],
        [
            "WW-001",
            "A1:83:FC:CE:B0:A2:EC:1B:19:41:A2:98:A9:90:4D:7C:54:54:1F:6A",
            "B5:96:58:56:34:46:CE:B9:5F:8D:41:27:E3:D2:04:AF:0A:0D:3D:9E:98:95:B2:DB:2E:72:0F:88:1F:A6:E4:F9",
            "13WJI9zm7iPkPGX8tUceqfrFP9k=",
        ],
    ]

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    projects = repo.fetch_all([
        SpreadsheetConfig(id="ss1", name="项目主表", role="master"),
    ])

    fields = {f.recognized_as: f.value for f in projects[0].sheets[0].fields}
    assert fields["sha1"] == "A1:83:FC:CE:B0:A2:EC:1B:19:41:A2:98:A9:90:4D:7C:54:54:1F:6A"
    assert fields["sha256"] == "B5:96:58:56:34:46:CE:B9:5F:8D:41:27:E3:D2:04:AF:0A:0D:3D:9E:98:95:B2:DB:2E:72:0F:88:1F:A6:E4:F9"
    assert fields["hash_value"] == "13WJI9zm7iPkPGX8tUceqfrFP9k="


def test_fetch_all_tags_privacy_policy_field():
    """fetch_all 应该把'隐私政策'列标记为 recognized_as='privacy_policy'。"""
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    fake_ws.get_all_values.return_value = [
        ["项目编号", "隐私政策"],
        ["WW-001", "https://www.freeprivacypolicy.com/..."],
    ]

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    projects = repo.fetch_all([
        SpreadsheetConfig(id="ss1", name="项目主表", role="master"),
    ])

    fields = {f.recognized_as: f.value for f in projects[0].sheets[0].fields}
    assert fields["privacy_policy"] == "https://www.freeprivacypolicy.com/..."


def test_append_row_writes_ww_extra_fields():
    """append_row 应该把 WW 项目的特殊字段(开关服地址/ADJUST KEY/B 入口名称/A包)
    写到对应列。"""
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    fake_ws.row_values.return_value = [
        "项目编号", "开关服地址", "ADJUST KEY", "B 入口名称", "A包",
    ]

    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    repo.append_row(
        "1ABC_spreadsheet_id",
        "项目主表",
        values={
            "project_id": "WW-900",
            "open_service_url": "https://example.com/activate",
            "adjust_key": "tk_abc123",
            "b_entry_name": "B-Entry-Default",
            "a_package": "A",
        },
    )

    fake_ws.append_row.assert_called_once()
    written_row = fake_ws.append_row.call_args[0][0]
    assert written_row[0] == "WW-900"
    assert written_row[1] == "https://example.com/activate"   # 开关服地址
    assert written_row[2] == "tk_abc123"                       # ADJUST KEY
    assert written_row[3] == "B-Entry-Default"                  # B 入口名称
    assert written_row[4] == "A"                                 # A包

def test_fetch_all_tags_check_mode_field():
    """fetch_all 应该把"检测方式"列标记为 recognized_as='check_mode',值映射到 Project.check_mode。"""
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    fake_ws.get_all_values.return_value = [
        ["项目编号", "状态", "检测方式", "代理国家"],
        ["WW-001", "已上架", "代理", "JP"],
    ]
    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    from src.sheets.repo import SheetRepo
    from src.config import SpreadsheetConfig
    repo = SheetRepo(fake_client)
    projects = repo.fetch_all([
        SpreadsheetConfig(id="ss1", name="项目主表", role="master"),
    ])
    p = projects[0]
    assert p.check_mode == "proxy"
    assert p.proxy_country == "JP"
    # 字段也标记为 recognized
    cm_field = next(f for f in p.sheets[0].fields if f.recognized_as == "check_mode")
    assert cm_field.value == "代理"


def test_fetch_all_tags_ww_base_fields():
    """fetch_all 应该识别 WW 基础列(开关服地址/ADJUST KEY/B 入口名称/A包),
    标记 recognized_as,并把值挂到 Project 上。"""
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    fake_ws.get_all_values.return_value = [
        ["项目编号", "项目名称", "包名", "开关服地址", "ADJUST KEY", "B 入口名称", "A包"],
        [
            "WW-001", "塔防", "com.gggame.towerup",
            "https://example.com/activate", "tk_abc123", "B-Entry-Default", "A",
        ],
    ]
    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    p = repo.fetch_all([
        SpreadsheetConfig(id="ss1", name="项目主表", role="master"),
    ])[0]

    fields = {f.recognized_as: f.value for f in p.sheets[0].fields}
    assert fields["open_service_url"] == "https://example.com/activate"
    assert fields["adjust_key"] == "tk_abc123"
    assert fields["b_entry_name"] == "B-Entry-Default"
    assert fields["a_package"] == "A"

    assert p.open_service_url == "https://example.com/activate"
    assert p.adjust_key == "tk_abc123"
    assert p.b_entry_name == "B-Entry-Default"
    assert p.a_package == "A"


def test_fetch_all_ww_base_fields_default_none():
    """表里没有 WW 基础列时,Project 上对应属性是 None(不是空串)。"""
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    fake_ws.get_all_values.return_value = [
        ["项目编号", "项目名称"],
        ["WW-001", "塔防"],
    ]
    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    repo = SheetRepo(fake_client)
    p = repo.fetch_all([
        SpreadsheetConfig(id="ss1", name="项目主表", role="master"),
    ])[0]

    assert p.open_service_url is None
    assert p.adjust_key is None
    assert p.b_entry_name is None
    assert p.a_package is None


def test_fetch_all_defaults_check_mode_to_direct():
    """'检测方式'列缺失或空时,project.check_mode 默认 'direct'。"""
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    fake_ws.get_all_values.return_value = [
        ["项目编号", "状态"],
        ["WW-001", "已上架"],
    ]
    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws
    from src.sheets.repo import SheetRepo
    from src.config import SpreadsheetConfig
    repo = SheetRepo(fake_client)
    p = repo.fetch_all([SpreadsheetConfig(id="ss1", name="项目主表", role="master")])[0]
    assert p.check_mode == "direct"
    assert p.proxy_country is None
