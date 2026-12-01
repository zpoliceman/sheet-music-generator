"""Set shared TAB, vocal and chord columns from the space the actual ink needs."""
from collections import defaultdict
from math import sqrt
from .proportional import boundary_padding
from .vocal_spacing import word_shifts


def measured_row(units, paper_width, font, word_width=1.):
    # Positions and clearances are unscaled SVG units. Store the musical clock independently.
    maximum=paper_width/font-36.
    weights=[];previous={};marks=[];margin=18.
    used=0.;tail=0.;weight=0.
    for i,unit in enumerate(units):
        clock=unit.get('source_clock_points',unit['clock_points'])
        ink=defaultdict(dict)
        for band,entries in unit['bands'].items():
            for x,(lo,hi) in entries.items():
                t=clock[x];prior=ink[t].get(band,(lo,hi))
                ink[t][band]=(min(lo,prior[0]),max(hi,prior[1]))
        left_pad=boundary_padding(units[i-1] if i else {},unit)[1]
        right_pad=boundary_padding(unit,units[i+1] if i+1<len(units) else {})[0]
        edge=used
        positions={};fraction={};before=None;end_guard=edge
        for t in sorted({0,unit['time_duration'],*clock.values()}):
            dt=t-before if before is not None else 0
            interval=sqrt(dt/480) if dt else 0.
            x=max(used+22.*interval,edge+(18. if before is None else 0.))
            weight+=interval
            for band,(lo,hi) in ink[t].items():
                if band.endswith('_lyric'):
                    lo,hi=lo*word_width,hi*word_width
                    shift=max(0.,min(-lo,hi)-4.)
                    x=max(x,6.-lo+shift,previous.get(band,-1e10)+4.5-lo-shift)
                else:
                    x=max(x,6.-lo)
                    if band in previous:x=max(x,previous[band]+4.5-lo)
                if 'string' in band or band.endswith('_note'):
                    x=max(x,edge+left_pad-lo)
            for band,(lo,hi) in ink[t].items():
                if band.endswith('_lyric'):
                    lo,hi=lo*word_width,hi*word_width
                    shift=max(0.,min(-lo,hi)-4.)
                    previous[band]=max(x-shift+hi,previous.get(band,-1e10)+4.5+hi-lo)
                    tail=max(tail,x+hi+shift+6.)
                else:
                    previous[band]=x+hi
                    tail=max(tail,x+hi+6.)
                if 'string' in band or band.endswith('_note'):
                    end_guard=max(end_guard,x+hi+right_pad)
            positions[t]=x;fraction[t]=weight
            used=x;before=t
        marks.append((edge,positions,fraction,weights[-1] if weights else 0.))
        used=max(end_guard,used+3.)
        weights.append(weight)
    required=max(used+margin,tail)
    if required>maximum or weight<=0:return None
    extra=(maximum-required)/weight
    rows=[]
    origins=[points[0]+scale[0]*extra for edge,points,scale,w in marks]
    for i,(edge,points,scale,w) in enumerate(marks):
        unit=units[i]
        clock=unit.get('source_clock_points',unit['clock_points'])
        start=origins[i]
        width=(origins[i+1] if i+1<len(units) else used+weight*extra)-start
        by_tick={t:x+scale[t]*extra-start for t,x in points.items()}
        positions={col:by_tick[t] for col,t in clock.items()}
        rows.append({**unit,'width':width,'time_scale':width/unit['time_duration'],
                     'row_left_gutter':origins[0],'row_right_gutter':required-used,
                     'packed_columns':True,'packed_edge':edge+w*extra-start,
                     'packed_ticks':by_tick,'positions':positions,
                     'horizontal_ratio':1.,'printed_x_scale':font})
    voices=defaultdict(list)
    for i,u in enumerate(rows):
        u['word_layout']={};u['bands']=u['bands'].copy()
        for band,items in u['bands'].items():
            if band.endswith('_lyric'):
                for col,(lo,hi) in items.items():
                    voices[band].append((origins[i]+u['positions'][col],i,col,lo,hi))
    for band,words in voices.items():
        words.sort()
        shifts=word_shifts(words,word_width)
        if shifts is None:return None
        for (_,i,col,lo,hi),shift in zip(words,shifts):
            if word_width==1 and abs(shift)<1e-6:continue
            u=rows[i]
            if band not in u['word_layout']:
                u['word_layout'][band]={}
                u['bands'][band]=u['bands'][band].copy()
            u['word_layout'][band][col]=(word_width,shift)
            u['bands'][band][col]=(lo*word_width+shift,hi*word_width+shift)
    return rows
