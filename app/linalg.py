"""有理数域上的精确线性代数。

平衡方程的系数矩阵是 0/±1 的关联矩阵，读数又都是整数立方米，
因此全程用 fractions.Fraction 精确计算：复原结果必须是精确的整数，
不接受浮点近似。
"""

from fractions import Fraction


def select_independent_columns(columns, candidate_ids):
    """从 candidate_ids 中贪心选出一个极大线性无关列组。

    columns: dict，列 id -> 列向量（数字序列）。
    返回被选中的列 id 列表（按选中顺序）。

    每加入一列都先对已选主元做消元，剩余非零才说明它与已选列线性无关；
    因此结果是极大无关组：任何未被选中的候选列都落在已选列的张成空间内，
    其大小等于这些候选列张成空间的秩。
    """
    pivots = []  # [(主元行号, 已消元的向量)]
    chosen = []
    for cid in candidate_ids:
        v = [Fraction(x) for x in columns[cid]]
        for row, pv in pivots:
            if v[row]:
                factor = v[row] / pv[row]
                v = [a - factor * b for a, b in zip(v, pv)]
        pivot_row = next((i for i, x in enumerate(v) if x), None)
        if pivot_row is not None:
            pivots.append((pivot_row, v))
            chosen.append(cid)
    return chosen


def solve_unique(rows, rhs, ncols):
    """精确求解 A x = b，要求 A 列满秩（解唯一）。

    rows: 系数矩阵的行列表，每行是长度为 ncols 的 Fraction 列表。
    rhs:  右端项，长度与 rows 相同。
    返回唯一解（Fraction 列表）；方程组矛盾或欠定时抛 ValueError。
    """
    # 对增广矩阵 [A | b] 做 Gauss-Jordan 消元
    aug = [list(row) + [rhs[i]] for i, row in enumerate(rows)]
    nrows = len(aug)
    pivot_row_of_col = {}
    r = 0
    for c in range(ncols):
        piv = next((i for i in range(r, nrows) if aug[i][c]), None)
        if piv is None:
            continue
        aug[r], aug[piv] = aug[piv], aug[r]
        inv = 1 / aug[r][c]
        aug[r] = [x * inv for x in aug[r]]
        for i in range(nrows):
            if i != r and aug[i][c]:
                factor = aug[i][c]
                aug[i] = [x - factor * y for x, y in zip(aug[i], aug[r])]
        pivot_row_of_col[c] = r
        r += 1
    for i in range(r, nrows):
        if aug[i][ncols]:
            raise ValueError("inconsistent system")
    if len(pivot_row_of_col) != ncols:
        raise ValueError("underdetermined system")
    return [aug[pivot_row_of_col[c]][ncols] for c in range(ncols)]
