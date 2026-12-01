"""Reserve minimum ink clearance inside a beat while all staves retain common beat columns."""
from bisect import bisect_left


def spread_subdivisions(unit, beat):
    from .vocal_spacing import MIN_FIGURE_WIDTH
    unit['minimum_figure_width']=MIN_FIGURE_WIDTH
    original=unit['clock_points']
    duration=unit['time_duration']
    ticks=sorted({0,duration,*original.values(),*range(0,int(duration),int(beat))})
    bands=[{original[x]:v for x,v in values.items()} for band,values in unit['bands'].items()
           if band.endswith('_note') or 'string' in band or band.endswith('_lyric')]
    moved={}
    for left in range(0,int(duration),int(beat)):
        right=min(duration,left+beat)
        seq=[t for t in ticks if left<=t<=right]
        if not any(b-a<=60 for a,b in zip(seq,seq[1:])):continue
        # Use final ink widths to reserve a local interval. Scaling every beat to the
        # shortest written rest produces single-bar rows with large empty stretches.
        intervals=[b-a for a,b in zip(seq,seq[1:])]
        lower=[min(dt,15.) for dt in intervals]
        for band in bands:
            points=[(i,t) for i,t in enumerate(seq) if t in band]
            for (i,a),(j,b) in zip(points,points[1:]):
                if b-a>120:continue
                need=(band[a][1]-band[b][0]+4.)/.24
                if need<=b-a:continue
                for k in range(i,j):
                    lower[k]=max(lower[k],need*intervals[k]/(b-a))
        if not any(lo>dt for lo,dt in zip(lower,intervals)):continue
        available=right-left-sum(lower)
        if available<0:continue
        spare=[max(0.,dt-lo) for dt,lo in zip(intervals,lower)]
        total=sum(spare)
        if not total:continue
        x=left
        for idx,(lo,extra) in enumerate(zip(lower,spare)):
            x+=lo+available*extra/total
            if idx+1<len(seq)-1:moved[seq[idx+1]]=x
    if not moved:return
    unit['source_clock_points']=original
    unit['source_barline_ink']=unit['barline_ink']
    unit['spacing_by_tick']={t:moved.get(t,t) for t in ticks}
    unit['clock_points']={x:moved.get(t,t) for x,t in original.items()}
    unit['barline_ink']=[(moved.get(t,t),lo,hi) for t,lo,hi in unit['barline_ink']]


def layout_tick(unit,tick):
    grid=unit.get('spacing_by_tick')
    if not grid:return tick
    if tick in grid:return grid[tick]
    keys=sorted(grid)
    i=bisect_left(keys,tick)
    if not 0<i<len(keys):return tick
    a,b=keys[i-1:i+1]
    return grid[a]+(grid[b]-grid[a])*(tick-a)/(b-a)
