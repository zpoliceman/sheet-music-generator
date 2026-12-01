"""Fit sung words at their common print size before reducing any system."""
from functools import lru_cache
from measure_row_policy import MAXIMUM_BARS_PER_ROW, RowSpaceError, plan_measure_rows

from .vertical_profile import NORMAL_LYRIC_PT as NORMAL_PT
STEPS = round(NORMAL_PT*20)  # physical font size in 0.05 point increments

def fit_lyric_rows(count, fit, *, preferred=(), row_cost=None, normal_fit=None):
    """fit(start, stop, points) returns printable data or None, never changes source."""
    @lru_cache(None)
    def probe(a,b,step):
        return fit(a,b,step/20)

    def normal(a,b):
        row=normal_fit(a,b) if normal_fit else probe(a,b,STEPS)
        return None if row is None else (row,0.)

    if preferred and sum(preferred)==count and all(3<=n<=MAXIMUM_BARS_PER_ROW for n in preferred):
        result=[]
        a=0
        for n in preferred:
            row=normal_fit(a,a+n) if normal_fit else probe(a,a+n,STEPS)
            if row is None:break
            result.append((a,a+n,row))
            a+=n
        if a==count:return result
    try:
        return plan_measure_rows(count,normal,row_cost)
    except RowSpaceError:
        pass

    # A complete route at normal size takes precedence over squeezing in an
    # extra measure. On unavoidable dense systems maximize the smallest type.
    paths={count:((0,0,0,0,0),None)}
    for a in range(count-3,-1,-1):
        for b in range(a+3,min(count,a+MAXIMUM_BARS_PER_ROW)+1):
            if b not in paths:continue
            step=STEPS
            if probe(a,b,step) is None:
                lo,hi=1,STEPS
                if probe(a,b,lo) is None:continue
                while hi-lo>1:
                    mid=(lo+hi)//2
                    if probe(a,b,mid) is None:hi=mid
                    else:lo=mid
                step=lo
            loss=STEPS-step
            worst,affected,total,lines,cost=paths[b][0]
            score=(max(worst,loss),affected+((b-a) if loss else 0),total+loss*(b-a),lines+1,cost+(row_cost(a,b) if row_cost else 0))
            if a not in paths or score<=paths[a][0]:
                paths[a]=(score,(b,step))
    if 0 not in paths:raise RowSpaceError('即使释放歌词占宽，谱行仍无法满足完整小节、起音间距及符号净空要求。')
    result=[]
    a=0
    while a<count:
        b,step=paths[a][1]
        result.append((a,b,probe(a,b,step)))
        a=b
    return result
