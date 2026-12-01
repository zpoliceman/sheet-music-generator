"""Try alternate complete-measure breaks when the first plan leaves a short page."""
from functools import lru_cache
from measure_row_policy import MAXIMUM_BARS_PER_ROW


def full_pages(count, height, budget, page_limit):
    height = lru_cache(None)(height)
    # For the same start, endpoint and system count, the shortest stack is
    # sufficient to establish whether the page fits. Preserve source order.
    best = {0: ((0, 0, 0), ())}
    for start in range(count):
        if start not in best or best[start][0][0] >= page_limit:
            continue
        available = budget(0 if start == 0 else 1) - 2
        stacks = {start: (0., 0, ())}
        for systems in range(1, 6):
            following = {}
            for left, (used, imbalance, path) in stacks.items():
                for right in range(min(count, left+MAXIMUM_BARS_PER_ROW), left+2, -1):
                    size = height(left, right)
                    if size is None:
                        continue
                    total = used + size + (6 if path else 0)
                    if total > available:
                        continue
                    score = total, imbalance+(MAXIMUM_BARS_PER_ROW-(right-left))**2
                    if right not in following or score < following[right][:2]:
                        following[right] = (*score, path + ((left,right),))
            stacks = following
            if systems < 3:
                continue
            for end, (_, imbalance, path) in stacks.items():
                (pages, lines, cost), prior = best[start]
                rank = pages+1, lines+systems, cost+imbalance
                if rank[0] <= page_limit and (end not in best or rank < best[end][0]):
                    best[end] = rank, prior+(path,)
    return best[count][1] if count in best else ()
