"""Offline clock, source, real repeat navigation and print regression checks."""
from collections import Counter
from copy import deepcopy
from io import BytesIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from PIL import Image
from types import SimpleNamespace

from score_follow_clock import SongClock, audio_seconds, midi_seconds
from score_follow_render import HTML, RUNTIME, encode, replay, render
from score_follow_schema import assemble, hit_test, song_id, timeline, validate, visit_at
from score_follow_sources import iter_sources
from score_follow_verify import check_binding, difference, compare


class Core(unittest.TestCase):
    def test_signed_origin(self):
        for origin,first in [(1.,1.5),(-2.,-2.),(0.,.5)]:
            project = dict(timing=dict(knots=[dict(seconds=first,quarter=0),dict(seconds=first+1,quarter=2)],
                                       score_start_quarter=0),statistics=dict(total_ticks=960,bar_ticks=960),
                           time_only_revision=dict(audio_origin_seconds=origin))
            clock = SongClock(project)
            self.assertEqual(audio_seconds(clock,480),first+.5-origin)
            self.assertEqual(midi_seconds(clock,480),.5)

    def test_stable_identity(self):
        self.assertEqual(song_id('É'),song_id('E\u0301'))
        self.assertEqual(song_id('abc'),'ba7816bf8f01cfea')

    def test_skipped_layer_and_variant(self):
        clock = SongClock(dict(timing=dict(knots=[dict(seconds=0,quarter=0),dict(seconds=3,quarter=3)],
                                           score_start_quarter=0),statistics=dict(total_ticks=1440,bar_ticks=480)))
        s = SimpleNamespace(clock=clock,bars=[dict(start_tick=i*480,end_tick=(i+1)*480) for i in range(3)],
                            files={'guitar_pdf':dict(sha256='1'*64,pages=1)},song_id=song_id('sample'),
                            timing=dict(midi={k:dict(max_error_ms=0) for k in ('piano','guitar')},
                                        chords=[],sections=[]))
        voices = [dict(play=n,rect=[.1,y,.9,y+.1],hits=[],**{'pass':None}) for n,y in [(1,.3),(3,.5)]]
        alt = dict(play=3,rect=[.1,.7,.9,.8],hits=[[1200,.55,.71,.79,'stem']],**{'pass':3})
        bar = dict(number=1,plays=[1,2,3],rect=[.1,.1,.9,.2],voices=voices,variants=[alt],
                   hits=[[240,.4,.11,.19,'stem']])
        d = assemble(s,'guitar',[{}],[[dict(bbox=[.1,.1,.9,.9],bars=[bar])]])
        self.assertEqual(hit_test(d,1,.4,.55),(3,[3]))
        self.assertEqual(hit_test(d,1,.4,.15,2),(2,[1,2,3]))
        self.assertEqual(hit_test(d,1,.4,.75),(3,[3]))
        self.assertIsNone(d['visits'][1]['vocal_bbox'])
        self.assertIn([240,.55],d['visits'][2]['anchors'])
        self.assertEqual(visit_at(d,1)['play_measure'],2)
        self.assertIsNone(visit_at(d,-.1))
        self.assertIsNone(visit_at(d,3))

    def test_lossless(self):
        image = Image.effect_noise((100,100),40).convert('RGB')
        copy = Image.open(BytesIO(encode(image))).convert('RGB')
        self.assertTrue(difference(image,copy)['exact'])
        copy.putpixel((1,2),(0,255,0))
        self.assertEqual(difference(image,copy)['strong_bbox'],[1,2,2,3])
        with self.assertRaises(ValueError):
            encode(Image.effect_noise((1100,1100),90).convert('RGB'))

    def test_piano_chord_spanning_tie(self):
        if str(HTML) not in sys.path:
            sys.path.insert(0,str(HTML))
        from piano_printing import browser
        from platform_runtime import CHROME
        from playwright.sync_api import sync_playwright

        # Use the real SVG text metrics, collision audit and final follow coordinates.
        scenario = """({mode,top}) => {
            const paper=document.createElement('section')
            paper.className='page'
            document.body.append(paper)
            const g=make(paper,'svg',{class:'row',viewBox:'0 0 184 82',style:'top:24mm'})
            const defs=make(g,'defs')
            make(defs,'circle',{id:'head',r:.5})
            const ink=make(g,'g',{class:'ink','data-staff':0})
            const head=make(make(ink,'g',{class:'note',id:'v'}),'g',{class:'notehead'})
            make(head,'use',{href:'#head',x:20.5,y:22.9})
            const right=mode==='blocked'?24:54
            for(const y of Y) {
                const staff=make(g,'g',{class:'staff'})
                for(let j=0;j<5;j++) make(staff,'path',{d:'M4 '+(y+j*H/4)+' H'+right})
            }
            stroke(g,right,9,right,15).setAttribute('class','vbar')
            stroke(g,right,43,right,68).setAttribute('class','pbar')
            const note={id:'v',staff:1,t:0}
            if(mode==='lyric'||mode==='blocked') note.lyric={text:'la'}
            const bars=[{number:1,l:4,r:right,start:0,end:1920,notes:[note],chords:[{id:'c',text:'D♭',at:0}],cues:[],pedals:[]}]
            if(mode==='legacy') {
                make(make(g,'g',{class:'stem'}),'path',{d:'M19 28 V'+(top+.1)})
            } else if(mode!=='clear') {
                const tie=make(g,'g',{class:'tie id-test spanning'})
                make(tie,'path',{d:'M17.841 33.527 L20.497 32.499'})
                make(make(g,'g',{class:'stem'}),'path',{d:'M19.5 35.1 V41'})
            }
            const stats={warnings:[],count:0,chords:0,lyrics:0,minWidthScale:1,maxShift:0,minStaff:100,barError:0}
            annotate(g,bars,stats)
            inspect(g,bars,stats)
            const hit=followRow(g,bars).bars[0].hits.find(h=>h[4]==='chord')
            const chord=g.querySelector('.chordName'), box=rect(chord,g.getBoundingClientRect())
            const transform=chord.getAttribute('transform')
            const screen=chord.getBoundingClientRect(), p=paper.getBoundingClientRect()
            const target=[0,((screen.left+screen.right)/2-p.left)/p.width,(screen.top-p.top)/p.height,(screen.bottom-p.top)/p.height,'chord']
            paper.remove()
            return {transform,box,hit,target,warnings:stats.warnings}
        }"""
        with sync_playwright() as pw:
            chromium = pw.chromium.launch(headless=True, executable_path=CHROME)
            page = chromium.new_page()
            page.emulate_media(media='print')
            page.set_content(browser.HTML)
            page.add_script_tag(path=str(HTML/'piano_printing/layout.js'))
            normal = page.evaluate(scenario, dict(mode='clear'))
            self.assertFalse(normal['warnings'])
            self.assertIsNone(normal['transform'])
            for mode in ('legacy', 'tie', 'lyric', 'blocked'):
                with self.subTest(mode=mode):
                    result = page.evaluate(scenario, dict(mode=mode, top=normal['box']['t']))
                    self.assertEqual(result['hit'], result['target'])
                    if mode=='blocked':
                        # A shift outside the bar would clear the tie. Keep the failure visible.
                        self.assertIn('chordName', [w[1] for w in result['warnings']])
                        self.assertIn('标记与音符相交', [w[1] for w in result['warnings']])
                        continue
                    self.assertEqual(result['warnings'], [])
                    if mode=='legacy':
                        self.assertEqual(result['transform'], 'translate(0 0.6)')
                    elif mode=='tie':
                        self.assertLess(result['box']['b']+.18, 32.499)
                        self.assertAlmostEqual(result['box']['l'], normal['box']['l'], places=2)
                    else:
                        self.assertGreater(result['box']['l'], 20.497+.18)
                        self.assertLessEqual(result['box']['r'], 54-.35)
            chromium.close()

    def test_piano_print(self):
        sys.path.insert(0,str(HTML))
        from piano_printing import browser
        from platform_runtime import CHROME
        from playwright.sync_api import sync_playwright
        nodes = []
        notes = []
        for k in range(3):
            top = k*2000
            lines = ''.join(f'<path d="M0 {top+i*180} L20000 {top+i*180}"/>' for i in range(5))
            nodes.append(f'<g class="staff">{lines}<g class="note" id="n{k}"><g class="notehead">'
                         f'<use href="#head" x="{5000+3000*k}" y="{top+360}"/></g></g></g>')
            notes.append(dict(id=f'n{k}',staff=k+1,t=480*k))
        svg = ('<svg xmlns="http://www.w3.org/2000/svg"><defs><circle id="head" r="95"/></defs>'
               '<g class="system"><g class="measure">'+''.join(nodes)+
               '<g class="barLine"><path d="M20000 0 L20000 4720"/></g></g></g></svg>')
        bar = dict(number=1,start=0,end=1920,notes=notes,cues=[],pedals=[],chords=[dict(id='c',at=480,text='C')])
        data = dict(song='演示',curves={},pages=[dict(svg=svg,rows=[[bar]])])
        with TemporaryDirectory(dir=RUNTIME) as tmp:
            folder = Path(tmp)
            (folder/'layout.json').write_text(json.dumps(data))
            browser.print_book(folder,executable_path=CHROME)
            raw = json.loads((folder/'follow_piano.json').read_bytes())
            actual = raw[0][0]['bars'][0]
            self.assertEqual(len(actual['staves_y']),3)
            self.assertEqual({h[-1] for h in actual['hits']},{'vocal','left','right','chord'})
            # Disable only the readback and compare both the stats and all PDF pixels.
            js = (HTML/'piano_printing/layout.js').read_text(encoding='utf8')
            with sync_playwright() as pw:
                chromium = pw.chromium.launch(headless=True,executable_path=CHROME)
                page = chromium.new_page(viewport={'width':900,'height':1200})
                page.emulate_media(media='print')
                page.set_content(browser.HTML)
                page.add_script_tag(content=js.replace('follow.push(', 'if(false) follow.push('))
                stats = page.evaluate('data=>window.engrave(data)',data)
                stats['chrome'] = chromium.version
                self.assertEqual(stats,json.loads((folder/'geometry.json').read_bytes()))
                page.pdf(path=str(folder/'reference.pdf'),print_background=True,prefer_css_page_size=True)
                chromium.close()
            report = compare(folder/'reference.pdf',folder/'钢琴弹唱谱.pdf','piano',raw)
            self.assertTrue(report[0]['exact'])
            self.assertLess(report[0]['residual_mm'],.25)

    def test_library(self):
        from piano_v2_source import ROOT, RECEIVED, manifest_path
        manifest = json.loads(manifest_path(ROOT/RECEIVED).read_bytes())
        total = manifest['songs']
        self.assertGreaterEqual(total, 24)
        counts = Counter()
        ids = set()
        midi = []
        for s in iter_sources():
            counts[s.mode]+=1
            ids.add(s.song_id)
            midi.extend(m['max_error_ms'] for m in s.timing['midi'].values())
            self.assertIs(type(s.clock),SongClock)
            self.assertAlmostEqual(s.timing['duration_seconds'],s.timing['total_frames']/s.timing['sample_rate'])
            if s.title=='孙燕姿 - 雨天':
                self.assertLess(s.clock.audio_origin_seconds,0)
                self.assertEqual(audio_seconds(s.clock,0),0)
            elif s.title=='孙燕姿 - 比较幸福':
                error = max(abs(audio_seconds(s.clock,b['start_tick'])-b['start_seconds']) for b in s.bars)
                self.assertAlmostEqual(error,.06)
            elif s.title=='孙燕姿 - 银泰':
                self.assertEqual(s.mode, 'release_v33')
                self.assertTrue(s.timing['full_recording'])
                self.assertAlmostEqual(s.timing['duration_seconds'],263.12)
                self.assertLess(s.timing['score_end_seconds'],s.timing['duration_seconds'])
                self._ordinary_words(s)
            elif s.title=='孙燕姿 - 渴':
                self.assertAlmostEqual(audio_seconds(s.clock,timeline(s,'vocal')[0]['start_tick']),20.46)
            elif s.title=='孙燕姿 - 遇见':
                self._navigation(s)
        self.assertIn(song_id('孙燕姿 - 银泰'), ids)
        self.assertEqual(counts,dict(installed=20,rebuilt=3,release_v33=total-23))
        self.assertGreaterEqual(counts['release_v33'], 1)
        self.assertEqual(len(ids),total)
        self.assertEqual(len(midi),2*total)
        self.assertLessEqual(max(midi),.1)

    def _ordinary_words(self,s):
        import os
        with TemporaryDirectory(dir=RUNTIME) as tmp:
            folder = replay(s,'guitar',Path(tmp),os.getenv('SMG_FOLLOW_FONTS'))
            raw = json.loads((folder/'follow_guitar.json').read_bytes())
            data = assemble(s,'guitar',[{} for _ in raw],raw)
            # The printed measure numbers exclude the pickup.
            first = data['visits'][16+int(s.bars[0].get('pickup',False))]
            self.assertEqual(first['paper_label'],'17')
            self.assertTrue(any(h[4]=='lyric' for h in first['note_hits']))
            for v in data['visits']:
                for t,x,y,z,kind in v['note_hits']:
                    if kind not in ('vocal','lyric'):
                        continue
                    l,top,r,bottom = v['vocal_bbox']
                    self.assertTrue(l<=x<=r and top<=y<z<=bottom)
                    if kind=='lyric':
                        self.assertEqual(hit_test(data,v['page'],x,(y+z)/2)[0],v['play_measure'])

    def _navigation(self,s):
        with TemporaryDirectory(dir=RUNTIME) as tmp:
            folder = replay(s,'guitar',Path(tmp))
            pdf = s.paths['guitar_pdf']
            raw = json.loads((folder/'follow_guitar.json').read_bytes())
            pages = render(pdf,folder,s.files['guitar_pdf']['pages'])
            data = assemble(s,'guitar',pages,raw)
            check_binding(data,pdf,folder)
            v = data['visits']
            self.assertTrue(any(a['page']>b['page'] for a,b in zip(v,v[1:])))
            second = next(row for row in v if row['pass_index']==2 and row['vocal_bbox'])
            for kind in ('tab','vocal'):
                l,t,r,b = second[kind+'_bbox']
                selected,options = hit_test(data,second['page'],(l+r)/2,(t+b)/2,2)
                self.assertEqual(selected,second['play_measure'])
                self.assertEqual(len(options),second['total_passes'] if kind=='tab' else 1)
            for mutate in (lambda d:d['visits'].pop(),lambda d:d['visits'][0]['anchors'].reverse(),
                           lambda d:d['visits'][0].update(end_sec=0),lambda d:d['hotspots'].clear(),
                           lambda d:d['systems_per_page'].append(1)):
                bad = deepcopy(data)
                mutate(bad)
                with self.assertRaises(ValueError):
                    validate(bad,s)
            pages[0]['sha256']='0'*64
            with self.assertRaises(ValueError):
                check_binding(data,pdf,folder)


if __name__=='__main__':
    unittest.main()
