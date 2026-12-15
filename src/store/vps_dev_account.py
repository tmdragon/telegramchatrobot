"""机器 ↔ 谷歌开发者账号的企业信息：邮箱 / 公司名字 / 地址。

这三列挂在机器表 ``vps_machine`` 上，语义是「这台机器对应的那个谷歌开发者账号的
联系邮箱 / 公司名 / 注册地址」，以后生成 APP 隐私政策时直接读机器信息，不用每次问人。
对应隐私政策生成器（freeprivacypolicy.com）表单：``dev_company`` → business name、
``dev_address`` → address、``dev_email`` → 接收政策的邮箱。

口径：

- **三个字段全部可以留空**（库里现有机器没有这三项，不补数据、不做回填）。
- **只做首尾空格清理，不做格式校验**：邮箱不校验格式（生成器自己会校验）、地址是自由文本
  不拆分（国家由用户自己写进地址里），避免把用户挡在外面。
- **不加国家 / 州（邦）字段**：生成器那边的州/邦固定取下拉第一项，不需要我们存。
- **老库没有这三列时读取不能报错**：:func:`ensure_dev_account_columns` 幂等补列
  （``ALTER TABLE ... ADD COLUMN ... TEXT``，可空、无默认值、不动已有数据）。

单独放一个模块，是为了不把 ``src/store/vps_machine.py`` 撑过项目约定的 200 行。
"""
from __future__ import annotations

import sqlite3

DEV_ACCOUNT_COLUMNS = ("dev_email", "dev_company", "dev_address")


def clean(value: str | None) -> str | None:
    """只去首尾空格；空串按「没填」处理（存 NULL）。不做任何格式校验。"""
    text = (value or "").strip()
    return text or None


def ensure_dev_account_columns(conn: sqlite3.Connection) -> None:
    """老库缺列就补上（幂等；表还没建时什么都不做，交给 init_schema 建表）。"""
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(vps_machine)")}
    if not existing:
        return
    added = False
    for name in DEV_ACCOUNT_COLUMNS:
        if name in existing:
            continue
        try:
            conn.execute(f"ALTER TABLE vps_machine ADD COLUMN {name} TEXT")
            added = True
        except sqlite3.OperationalError:
            # 并发下另一个进程刚补上同一列：再查一次确认，不吞掉别的错误。
            if name not in {r["name"] for r in conn.execute("PRAGMA table_info(vps_machine)")}:
                raise
    if added:
        conn.commit()
