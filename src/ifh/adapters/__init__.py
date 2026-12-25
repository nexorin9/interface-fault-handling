"""取数适配层：三种真实取数形态产出同一个 FaultEvent 结构。

- 文件投递（本轮先落地 CSV）→ `file_drop.py`
- Oracle 只读视图 → `db_view.py`（任务 17）
- 正式接口 / 前置机 → `api_pull.py`（任务 18）
- 人工补录 → `manual.py`（任务 19）
"""
