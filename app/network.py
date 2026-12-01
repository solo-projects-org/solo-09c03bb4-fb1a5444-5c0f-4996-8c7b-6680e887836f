"""固定管网定义（启动时播种进 SQLite，之后以库内数据为准）。

每条管段恰好对应一只水表，管段登记了流向（from_node -> to_node）。
边界节点（source/sink）是管网对外的水量出入口，不参与平衡约束；
内部节点必须满足 流入量 == 流出量。
audit_keep=True 的水表是审计要求保留原值的，任何归档都不得丢弃其读数。
"""

NODES = [
    # (node_id, kind)  kind: source | sink | internal
    ("SRC_A", "source"),    # 水厂 A 出水边界
    ("SRC_B", "source"),    # 水厂 B 出水边界
    ("DST_C", "sink"),      # 对外供水边界 C
    ("DST_D", "sink"),      # 对外供水边界 D
    ("J1", "internal"),
    ("J2", "internal"),
    ("J3", "internal"),
    ("J4", "internal"),
]

METERS = [
    # (meter_id, from_node, to_node, audit_keep)
    ("M01", "SRC_A", "J1", False),
    ("M02", "SRC_B", "J2", False),
    ("M03", "J1", "J2", False),
    ("M04", "J1", "J3", False),
    ("M05", "J2", "J3", False),
    ("M06", "J3", "J4", False),
    ("M07", "J2", "J4", False),
    ("M08", "J4", "DST_C", True),    # 审计要求保留原值
    ("M09", "J4", "DST_D", True),    # 审计要求保留原值
    ("M10", "J3", "DST_D", False),
    ("M11", "SRC_A", "DST_D", False),  # 边界直达管段：不进任何平衡方程，必然始终保留
]
