"""把已定位的单题制成公共听审播放器所需的原声和示范围。"""

def listening_card(c,s):
    sid=c['sid'];qid=c['id'];topic=c['targets'][0]['f'];a,b=c['a'],c['b'];start,end=c['start'],c['end']
    melody=[[lo,hi,p,'melody'] for lo,hi,p,_ in s['melody'] if hi>start and lo<end]
    row=dict(id=qid,sid=sid,song=s['song'],topic=topic,a=a,b=b,start=start,end=end,options=c['options'],pdf=s['pdf'],bars=[z for z in s['bars'] if start<=z[0]<=end],printed=[z for z in s['printed'] if start-1.5<=z[0]<=end],phrase='',prompt=c['prompt'],variants={'A':melody},variantNames={},startScene='compare',demoFocus=[a,b],soloWindow=[start,end])
    if topic=='旋律细节':
        focus=s['melody'][c['note']];lo,hi,pc,_=focus
        row.update(demoFocus=[lo,hi],soloWindow=[max(start,lo-.7),min(end,hi+.75)],variantNames={'A':'A · 现谱旋律','B':'B · 另一音高'})
        assert pc==c['alternates'][0]
        row['variants']['B']=[[x,y,c['alternates'][1] if i==c['note'] else p,'melody'] for i,(x,y,p,_) in enumerate(s['melody']) if y>start and x<end]
    elif topic=='和弦性质':
        ch=next(h for h in s['chords'] if h[-1]==c['source']);lo,hi,root,quality,seventh,name,_=ch
        assert abs(lo-a)<.001 and abs(hi-b)<.001 and quality in ('','m') and seventh in ('7','m7','maj7')
        base=48+root;triad=[[a,b,base+n,'guitar'] for n in (0,3 if quality=='m' else 4,7)]
        extra=[[a,b,base+(11 if seventh=='maj7' else 10),'guitar']]
        row.update(startScene='solo',variants={'A':triad,'B':triad+extra,'difference':extra},soloWindow=[max(start,a-.065),min(end,b+.12)],variantNames={'A':'A · '+c['alternates'][0],'B':'B · '+c['alternates'][1]})
    else:
        row['startScene']='vocal'
        row['variants']['cue']=[[a,a+.065,83,'melody']]
    words=[w for w in s['words'] if w[4]>a and w[3]<b]
    if words:
        row['phrase']=''.join(w[1] for w in s['words'] if w[2]==words[0][2])
    return row
