"""核心业务：平衡校验、最少留存策略、整表复原、归档与勘误。"""

from dataclasses import dataclass
from fractions import Fraction

from .linalg import select_independent_columns, solve_unique


class DomainError(Exception):
    """业务规则冲突，由上层转成对应 HTTP 响应。"""

    def __init__(self, detail, status_code=400):
        super().__init__(str(detail))
        self.detail = detail
        self.status_code = status_code


@dataclass
class NetworkContext:
    nodes: dict          # node_id -> kind
    meters: list         # [{meter_id, from_node, to_node, audit_keep}]
    internal: list       # 内部节点 id（排序后）
    kept: list           # 每档必须留存的 meter_id（含全部审计必留表）
    dropped: list        # 每档可丢弃、可由平衡等式复原的 meter_id


def load_network(conn):
    nodes = {r["node_id"]: r["kind"] for r in conn.execute("SELECT node_id, kind FROM nodes")}
    meters = [
        {
            "meter_id": r["meter_id"],
            "from_node": r["from_node"],
            "to_node": r["to_node"],
            "audit_keep": bool(r["audit_keep"]),
        }
        for r in conn.execute(
            "SELECT meter_id, from_node, to_node, audit_keep FROM meters ORDER BY meter_id"
        )
    ]
    return nodes, meters


def internal_nodes(nodes):
    return sorted(n for n, kind in nodes.items() if kind == "internal")


def balance_columns(meters, internal):
    """内部节点平衡方程的关联列：表尾（流入）为 +1，表头（流出）为 -1。

    方程含义：对每个内部节点 sum(流入) - sum(流出) = 0。
    两端都是边界节点的管段不出现在任何方程中（全零列），自然无法被丢弃。
    """
    idx = {n: i for i, n in enumerate(internal)}
    cols = {}
    for m in meters:
        col = [0] * len(internal)
        if m["to_node"] in idx:
            col[idx[m["to_node"]]] += 1
        if m["from_node"] in idx:
            col[idx[m["from_node"]]] -= 1
        cols[m["meter_id"]] = col
    return cols


def compute_retention_policy(meters, internal):
    """计算每档的 (kept, dropped) 划分。

    要求：仅凭留存读数 + 平衡等式唯一复原整表
    <=> 被丢弃列组成的子矩阵列满秩（方程对未知量有唯一解）。
    条数最少 <=> 丢弃列数最多 = 非必留列张成空间的秩。
    审计必留表不参与候选，因此全部落在 kept 中；
    由于丢弃集是极大无关组，kept 的条数 = |E| - rank，已是最少。
    """
    cols = balance_columns(meters, internal)
    candidates = sorted(m["meter_id"] for m in meters if not m["audit_keep"])
    dropped = select_independent_columns(cols, candidates)
    dropped_set = set(dropped)
    kept = [m["meter_id"] for m in meters if m["meter_id"] not in dropped_set]
    return kept, dropped


def check_balance(meters, internal, readings):
    """逐内部节点校验 流入 == 流出，返回失衡明细（空列表表示配平）。"""
    problems = []
    for n in internal:
        inflow = sum(readings[m["meter_id"]] for m in meters if m["to_node"] == n)
        outflow = sum(readings[m["meter_id"]] for m in meters if m["from_node"] == n)
        if inflow != outflow:
            problems.append(
                {
                    "node": n,
                    "inflow": inflow,
                    "outflow": outflow,
                    "deficit": inflow - outflow,
                }
            )
    return problems


def reconstruct_full(meters, internal, dropped, kept_readings):
    """仅凭留存读数 + 内部节点平衡等式，精确复原全部水表读数。"""
    pos = {mid: j for j, mid in enumerate(dropped)}
    rows, rhs = [], []
    for n in internal:
        row = [Fraction(0)] * len(dropped)
        b = Fraction(0)
        for m in meters:
            coef = (1 if m["to_node"] == n else 0) - (1 if m["from_node"] == n else 0)
            if not coef:
                continue
            mid = m["meter_id"]
            if mid in pos:
                row[pos[mid]] += coef
            else:
                b -= coef * kept_readings[mid]
        rows.append(row)
        rhs.append(b)
    solution = solve_unique(rows, rhs, len(dropped)) if dropped else []
    full = dict(kept_readings)
    for j, mid in enumerate(dropped):
        value = solution[j]
        if value.denominator != 1:
            raise DomainError(
                {"error": "reconstruction produced a non-integer reading", "meter_id": mid},
                status_code=500,
            )
        full[mid] = int(value)
    return full


def create_archive(conn, ctx: NetworkContext, archive_date, kind, full_readings, parent_id=None):
    """校验平衡后入档；只写留存读数。失衡则抛 DomainError，什么都不写。"""
    problems = check_balance(ctx.meters, ctx.internal, full_readings)
    if problems:
        raise DomainError(
            {"error": "flow imbalance at internal nodes; archive rejected", "imbalances": problems}
        )
    with conn:  # 事务：归档头与读数要么都写、要么都不写
        cur = conn.execute(
            "INSERT INTO archives(archive_date, kind, parent_id) VALUES (?, ?, ?)",
            (archive_date, kind, parent_id),
        )
        archive_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO archive_readings(archive_id, meter_id, value) VALUES (?, ?, ?)",
            [(archive_id, mid, full_readings[mid]) for mid in ctx.kept],
        )
    return archive_id


def get_archive(conn, archive_id):
    meta = conn.execute("SELECT * FROM archives WHERE archive_id = ?", (archive_id,)).fetchone()
    if meta is None:
        raise DomainError({"error": f"archive {archive_id} not found"}, status_code=404)
    kept = {
        r["meter_id"]: r["value"]
        for r in conn.execute(
            "SELECT meter_id, value FROM archive_readings WHERE archive_id = ? ORDER BY meter_id",
            (archive_id,),
        )
    }
    return dict(meta), kept
