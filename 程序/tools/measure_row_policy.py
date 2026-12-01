"""Pack complete measures at their final printed size."""
MINIMUM_NOTE_MM = 2.0
MAXIMUM_BARS_PER_ROW = 6

class RowSpaceError(ValueError):
    pass


def plan_measure_rows(count, fit, row_cost=None):
    # A suffix must also admit complete rows; among equally short paths fill
    # the earlier row first. Each renderer measures at its own physical scale.
    path = {count: ((0, 0), None)}
    for start in range(count-3, -1, -1):
        for stop in range(start+3, min(count,start+MAXIMUM_BARS_PER_ROW)+1):
            result = fit(start, stop)
            if result is None:
                break
            if stop not in path:
                continue
            suffix, penalty = path[stop][0]
            length = (1 + suffix, penalty + (row_cost(start,stop) if row_cost else 0))
            if start not in path or length <= path[start][0]:
                path[start] = length, (stop, result[0])
    if not count or 0 not in path:
        raise RowSpaceError(f"当前纸宽不能同时满足每行至少三个完整小节和 {MINIMUM_NOTE_MM:g} 毫米起音间距。")
    result = []
    start = 0
    while start < count:
        stop, row = path[start][1]
        result.append((start, stop, row))
        start = stop
    return result

def require_three(counts):
    if not counts or any(not 3<=n<=MAXIMUM_BARS_PER_ROW for n in counts):
        rows='、'.join(str(i) for i,n in enumerate(counts,1) if not 3<=n<=MAXIMUM_BARS_PER_ROW)
        raise ValueError(f'正式谱要求每行三到六个完整小节，未通过的行号 {rows or "无谱行"}。')
