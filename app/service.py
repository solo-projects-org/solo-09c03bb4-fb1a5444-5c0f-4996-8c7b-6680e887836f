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
    dropped_forest: "DroppedForest"  # 抽查用的森林索引（常驻 O(|V|+|E|)）


@dataclass
class DroppedForest:
    """丢弃管段组成的森林索引（叶消元）。

    丢弃列在约化关联矩阵中线性无关 ⇒ 丢弃管段在管网图上构成森林，且每个
    连通分量至多含一个边界节点（含边界的以边界为根，不含的任选根，根节点
    方程只作一致性校验）。森林只保存树边/父子关系，整体常驻空间随节点数与
    管段数之和线性增长，不保存任何稠密矩阵或"每只表的依赖集合"。
    """

    adjacency: dict        # node_id -> [(neighbor_node, meter_id)]，仅含丢弃管段
    parent: dict           # node_id -> (parent_node, meter_id)；根不在字典中
    children: dict         # node_id -> [(child_node, meter_id)]
    edge_child: dict       # meter_id -> 该树边连接的子节点（反向映射，线性常驻）
    roots: list            # 每个分量的根节点
    postorder: list        # 叶 -> 根的节点遍历顺序（保证子先于父）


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


def build_dropped_forest(meters, internal, dropped):
    """由丢弃管段构建叶消元森林索引。

    丢弃列线性无关 ⇒ 丢弃管段子图是森林，且每个连通分量至多含一个边界节点。
    所有结构（邻接表、父子表、遍历序）的总量是 O(|V|+|E|)。
    """
    dropped_set = set(dropped)
    adjacency = {}
    for m in meters:
        if m["meter_id"] not in dropped_set:
            continue
        adjacency.setdefault(m["from_node"], []).append((m["to_node"], m["meter_id"]))
        adjacency.setdefault(m["to_node"], []).append((m["from_node"], m["meter_id"]))

    internal_set = set(internal)
    parent, children, edge_child, roots, postorder = {}, {}, {}, [], []
    visited = set()
    # 节点按固定顺序遍历，保证索引确定
    for start in sorted(adjacency):
        if start in visited:
            continue
        visited.add(start)
        # 分量内若含边界节点，以（唯一的）边界为根；否则任选起点为根
        boundary_root = start if start not in internal_set else None
        stack = [start]
        component = []
        while stack:
            n = stack.pop()
            component.append(n)
            for nbr, _mid in adjacency.get(n, []):
                if nbr not in visited:
                    visited.add(nbr)
                    stack.append(nbr)
                    if nbr not in internal_set:
                        boundary_root = nbr
        root = boundary_root if boundary_root is not None else start
        roots.append(root)
        # 以根定向：BFS 定父子
        queue = [root]
        seen = {root}
        children.setdefault(root, [])
        order = []
        while queue:
            n = queue.pop(0)
            order.append(n)
            for nbr, mid in adjacency.get(n, []):
                if nbr in seen:
                    continue
                seen.add(nbr)
                parent[nbr] = (n, mid)
                edge_child[mid] = nbr
                children.setdefault(n, []).append((nbr, mid))
                children.setdefault(nbr, [])
                queue.append(nbr)
        postorder.extend(reversed(order))
    return DroppedForest(adjacency=adjacency, parent=parent, children=children,
                         edge_child=edge_child, roots=roots, postorder=postorder)


def _target_subtrees(forest, internal, selected_dropped):
    """把每个被选丢弃表映射到它对应的完整内部子树节点集合。

    丢弃表 mid 是子节点 c 到父节点的树边，其推算子树 T(c) 沿 children 向下
    收集（不含边界根）。整体 O(|V|+|E|)：节点一旦归入某个子树即标记复用。
    """
    internal_set = set(internal)
    subtrees = []
    for mid in selected_dropped:
        child = forest.edge_child.get(mid)
        if child is None or child not in internal_set:
            continue
        subtree = set()
        stack = [child]
        while stack:
            n = stack.pop()
            if n in subtree:
                continue
            subtree.add(n)
            stack.extend(nbr for nbr, _e in forest.children.get(n, []))
        subtrees.append((mid, subtree))
    return subtrees


def required_kept_meters(meter_lookup, internal, forest, selected_dropped, kept_set):
    """求推算所选丢弃表确实需要的留存表集合（最小闭包）。

    对每个目标子树 T 做整体流量守恒：T 内部管段在节点方程求和时两两抵消，
    目标丢弃表的读数只由【跨过 T 边界】的留存管段（恰有一端在 T 内）决定。
    所需留存表 = 各目标子树跨边界留存管段的并集；几只表共用的值只取一次。
    不预存每表依赖集，索引常驻空间仍为 O(|V|+|E|)。
    返回 (所需留存表集合, 全部目标子树节点的并集)。
    """
    subtrees = _target_subtrees(forest, internal, selected_dropped)
    needed_nodes = set()
    for _mid, subtree in subtrees:
        needed_nodes |= subtree

    required = set()
    for mid, m in meter_lookup.items():
        if mid not in kept_set:
            continue  # 只回收留存表；丢弃管段走子树守恒，不读库
        for _tid, subtree in subtrees:
            if (m["from_node"] in subtree) ^ (m["to_node"] in subtree):
                required.add(mid)  # 跨过某个目标子树边界
                break
    return required, needed_nodes


def reconstruct_subset(meter_lookup, internal, forest, selected, kept_readings):
    """只复原 selected 中的丢弃表，读数只从 kept_readings 取（最小留存集）。

    子树整体守恒：把 T(c) 内全部节点的平衡方程
        Σ(入射系数 × 读数) = 0（流入 +1 / 流出 -1）
    相加，T(c) 内部管段成对抵消，只剩 c 的父边（目标丢弃表）与跨 T(c) 边界
    的留存管段。每个目标按各自子树独立求和，纯整数运算；只触碰最小闭包内的
    留存读数，闭包外的值缺失也不影响。
    返回 {meter_id: int}（只含 selected 里的丢弃表）。
    """
    internal_set = set(internal)
    subtrees = dict(_target_subtrees(forest, internal, selected))
    solved = {}
    for mid in selected:
        child = forest.edge_child.get(mid)
        if child is None or child not in internal_set:
            continue
        subtree = subtrees[mid]
        total = 0  # 跨该子树边界留存管段的左端贡献之和
        for rid, v in kept_readings.items():
            m = meter_lookup[rid]
            in_from = m["from_node"] in subtree
            in_to = m["to_node"] in subtree
            if not (in_from ^ in_to):
                continue  # 两端都在内（抵消）或都在外（无关）
            coef = (1 if in_to else 0) - (1 if in_from else 0)
            total += coef * v
        pm = meter_lookup[mid]
        # 父边在 child 的系数：方向 child -> parent 为 -1，parent -> child 为 +1
        parent_coef = (1 if pm["to_node"] == child else 0) - (
            1 if pm["from_node"] == child else 0
        )
        # 子树守恒：parent_coef × 父边值 + total = 0；parent_coef ∈ {+1,-1}，
        # 乘其本身即逆元，结果精确为整数，无浮点/取整误差
        solved[mid] = -total * parent_coef
    return solved


def spot_check_archive(conn, ctx: NetworkContext, archive_id, selected_ids):
    """抽查档：只取所选表所需的最少留存值，返回读数与留存/推算标记。

    - 所选留存表：直取当档留存值；
    - 所选丢弃表：叶消元推算，只读取确实参与其推算的留存值；
    - 几只表共用的留存值只取一次；
    - 无关留存值缺失不影响出数；所需留存值缺失则列出缺失表号、整次不出数。
    返回 (meta, readings, source_flags, required_kept)。
    """
    meta = conn.execute(
        "SELECT * FROM archives WHERE archive_id = ?", (archive_id,)
    ).fetchone()
    if meta is None:
        raise DomainError({"error": f"archive {archive_id} not found"}, status_code=404)
    meta = dict(meta)

    kept_set = set(ctx.kept)
    dropped_set = set(ctx.dropped)
    selected_kept = [m for m in selected_ids if m in kept_set]
    selected_dropped = [m for m in selected_ids if m in dropped_set]

    needed_kept, _needed_nodes = required_kept_meters(
        {m["meter_id"]: m for m in ctx.meters}, ctx.internal, ctx.dropped_forest,
        selected_dropped, kept_set,
    )
    needed_kept.update(selected_kept)

    # 只从库里读取这一次抽查真正需要的留存行（无关留存值不读、缺失也无妨）
    if needed_kept:
        rows = conn.execute(
            "SELECT meter_id, value FROM archive_readings "
            "WHERE archive_id = ? AND meter_id IN ({})".format(
                ",".join("?" for _ in needed_kept)
            ),
            [archive_id, *sorted(needed_kept)],
        ).fetchall()
        kept_readings = {r["meter_id"]: r["value"] for r in rows}
    else:
        kept_readings = {}  # 空选择（如 meter_ids=,,）：无需读库，返回空抽查结果
    missing = sorted(needed_kept - kept_readings.keys())
    if missing:
        raise DomainError(
            {
                "error": "required retained readings missing; spot check cannot produce results",
                "missing_meter_ids": missing,
            },
            status_code=404,
        )

    meter_lookup = {m["meter_id"]: m for m in ctx.meters}
    readings = {mid: kept_readings[mid] for mid in selected_kept}
    if selected_dropped:
        readings.update(
            reconstruct_subset(
                meter_lookup, ctx.internal, ctx.dropped_forest,
                selected_dropped, kept_readings,
            )
        )
    source = {
        mid: ("stored" if mid in kept_set else "reconstructed")
        for mid in readings
    }
    return meta, readings, source, sorted(needed_kept)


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
