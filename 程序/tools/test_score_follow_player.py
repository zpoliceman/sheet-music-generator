"""Real file:// tests. Set SMG_FOLLOW_FIXTURE to reuse an isolated score export."""
from collections import defaultdict
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import json
import os
import tempfile
import unittest

import pypdfium2 as pdfium
from playwright.sync_api import sync_playwright
from platform_runtime import CHROME
from score_follow_build import song_metadata, write_song, compose_song_html, read_parts
from score_follow_render import RUNTIME, render, export_part, replay
from score_follow_schema import song_id, assemble
from score_follow_sources import iter_sources

ROOT = Path(__file__).resolve().parents[2]
LIBRARY = ROOT/'成品乐谱/服务器回传'
SONGS = ['孙燕姿 - '+name for name in ('遇见','渴','银泰')]


def piano_fixture(s,d):
    # In the Windows test only, use actual PDF staves with synthetic
    # mid-measure ticks. No Verovio dependency or published fixture.
    d.mkdir(exist_ok=True)
    pdf = s.paths['piano_pdf']
    pages = render(pdf,d,s.files['piano_pdf']['pages'])
    doc = pdfium.PdfDocument(str(pdf))
    raw = []
    n = 0
    for page in doc:
        w,h = page.get_size()
        groups = defaultdict(list)
        for obj in page.get_objects():
            if obj.type==pdfium.raw.FPDF_PAGEOBJ_PATH:
                x,y,r,b = obj.get_bounds()
                if r-x>15 and .59<b-y<.72:
                    groups[round(x,2),round(r,2)].append(1-(y+b)/2/h)
        rows = defaultdict(list)
        for (x,r),ys in groups.items():
            ys.sort()
            for i in range(0,len(ys)-14,15):
                bands = [[ys[j],ys[j+4]] for j in range(i,i+15,5)]
                rows[round(ys[i],4)].append((x/w,r/w,bands))
        systems = []
        for _,items in sorted(rows.items()):
            bars = []
            for x,r,staff in sorted(items):
                bar = s.bars[n]
                n+=1
                tick = (bar['end_tick']-bar['start_tick'])//2
                bars.append(dict(number=n,plays=[n],rect=[x,staff[0][0],r,staff[2][1]],staves_y=staff,
                                 hits=[[tick,(x+r)/2,*staff[1],'right']]))
            systems.append(dict(bbox=[bars[0]['rect'][0],staff[0][0]-.018,r,staff[-1][1]+.023],bars=bars))
        raw.append(systems)
    doc.close()
    data = assemble(s,'piano',pages,raw)
    data['fixture'] = 'PDF staves with synthetic anchors'
    (d/'follow_piano.json').write_text(json.dumps(data))


def prepare(base):
    for source in iter_sources(songs=SONGS):
        folder = base/'scores'/source.song_id
        print('准备',source.title,flush=True)
        for part in ['guitar','vocal']:
            if not (folder/part/f'follow_{part}.json').exists():
                with tempfile.TemporaryDirectory(dir=RUNTIME) as temp:
                    trial = replay(source,part,Path(temp))
                    # Browser interaction tests use a single local print for both
                    # geometry and pixels. Never relabel a replay as an official PDF.
                    pdf, = trial.glob('*.pdf')
                    role = part+'_pdf'
                    with pdfium.PdfDocument(str(pdf)) as doc:
                        record = dict(source.files[role],pages=len(doc),sha256=sha256(pdf.read_bytes()).hexdigest())
                    local = replace(source,files={**source.files,role:record},paths={**source.paths,role:pdf})
                    export_part(local,part,folder/part,trial,exact=True)
        if not (folder/'piano/follow_piano.json').exists():
            piano_fixture(source,folder/'piano')
        meta = song_metadata(source)
        for part in ('guitar','vocal'):
            meta['files'][part+'_pdf']['sha256'] = json.loads(
                (folder/part/f'follow_{part}.json').read_bytes())['pdf_sha256']
        (folder/'meta.json').write_text(json.dumps(meta))
        build(folder)


def build(folder):
    return write_song(folder,json.loads((folder/'meta.json').read_bytes()),
                      library_prefix=os.path.relpath(LIBRARY/'乐谱',folder),
                      catalogue_href=os.path.relpath(LIBRARY/'全部乐谱.html',folder))

PROBE = 'window.__SMG_FOLLOW__'
SHOTS = ROOT/'maintained/score_follow_42'


class Player(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        reuse = os.getenv('SMG_FOLLOW_FIXTURE')
        if reuse:
            cls.base = Path(reuse).resolve()
            for song in SONGS:
                build(cls.base/'scores'/song_id(song))
        else:
            temp = tempfile.TemporaryDirectory(dir=RUNTIME)
            cls.addClassCleanup(temp.cleanup)
            cls.base = Path(temp.name)
            prepare(cls.base)
        cls.pw = sync_playwright().start()
        cls.addClassCleanup(cls.pw.stop)
        cls.browser = cls.pw.chromium.launch(executable_path=CHROME,headless=True,
                                             args=['--autoplay-policy=no-user-gesture-required'])
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.errors = []

    def tearDown(self):
        self.assertFalse(self.errors)

    def folder(self,index):
        return self.base/'scores'/song_id(SONGS[index])

    def open(self,index=0,init='',blocked=False,dpr=1):
        self.p = p = self.browser.new_page(viewport=dict(width=1440,height=900),device_scale_factor=dpr)
        self.addCleanup(p.close)
        p.set_default_timeout(7000)
        p.on('pageerror',lambda e:self.errors.append(str(e)))
        p.on('console',lambda m:self.errors.append(m.text) if m.type=='error' else None)
        p.on('request',lambda r:self.errors.append(r.url) if not r.url.startswith('file:') else None)
        if init:
            p.add_init_script(init)
        p.goto((self.folder(index)/'试听.html').as_uri())
        self.wait("s.state==='"+('autoplay_blocked' if blocked else 'playing')+"'")
        self.assertEqual((self.state()['part'],self.state()['preset']),('guitar','纯吉他'))
        return p

    def state(self):
        return self.p.evaluate(PROBE)

    def wait(self,expr):
        self.p.wait_for_function('()=>{const s='+PROBE+';return '+expr+'}')

    def pause(self):
        self.p.click('#play')
        self.wait("s.state==='ready' && s.tracks.every(a=>a.paused)")

    def seek(self,t):
        self.p.eval_on_selector('#seek',"(el,t)=>{el.value=t;el.dispatchEvent(new Event('input'))}",t)
        self.wait("s.state!=='seeking' && !s.tracks.some(a=>a.seeking)")

    def capture(self,name):
        self.wait("s.decodedImages===s.loadedImages && s.decodedImages>0")
        self.p.mouse.move(2,2)
        self.p.wait_for_timeout(110)
        self.assertTrue(self.p.evaluate('document.documentElement.scrollWidth<=innerWidth'))
        if os.getenv('SMG_CAPTURE_UI'):
            SHOTS.mkdir(parents=True,exist_ok=True)
            self.p.screenshot(path=str(SHOTS/name))

    def test_composition(self):
        d = self.folder(0)
        parts = read_parts(d)
        meta = json.loads((d/'meta.json').read_bytes())
        meta['title']='</script><script>throw 1</script>'
        html = compose_song_html(meta,parts)
        self.assertNotIn(meta['title'],html)
        self.assertEqual(html.lower().count('</script>'),2)
        self.assertEqual(json.loads(html.split('id="score-data">')[1].split('</script>')[0])['parts'],parts)
        hashes = {k:sha256((d/k/f'follow_{k}.json').read_bytes()).hexdigest() for k in parts}
        read_parts(d,hashes)
        with self.assertRaises(ValueError):
            read_parts(d,dict(hashes,piano='bad'))
        parts['piano']['pdf_sha256']='0'*64
        with self.assertRaises(ValueError):
            compose_song_html(meta,parts)

    def test_autoplay_and_storage(self):
        deny = """const play=HTMLMediaElement.prototype.play
        let calls=0
        HTMLMediaElement.prototype.play=function(){
          const i=++calls
          if(CONDITION)return new Promise((ok,no)=>setTimeout(()=>no(new DOMException('blocked','NotAllowedError')),DELAY))
          return play.call(this)
        }"""
        for condition,delay in [('i<=5',0),('i===2',0),('i===4',260)]:
            with self.subTest(condition=condition):
                p=self.open(init=deny.replace('CONDITION',condition).replace('DELAY',str(delay)),blocked=True)
                self.wait("s.tracks.every(a=>a.paused && a.time===0)")
                self.assertTrue(p.is_visible('#recover'))
                p.click('#recover')
                self.wait("s.state==='playing' && s.tracks.every(a=>!a.paused && a.time>0)")
                p.close()
        for init in ["Object.defineProperty(window,'localStorage',{get(){throw new DOMException('no','SecurityError')}})",
                     "localStorage.setItem('smg-follow-v1','bad{')",
                     "Storage.prototype.setItem=()=>{throw new DOMException('no','SecurityError')}"]:
            p=self.open(init=init)
            self.assertEqual(self.state()['offsetMs'],0)
            p.click('#drawerToggle')
            p.click('#link')
            p.click('#zero')
            p.close()

    def test_races_presets(self):
        p=self.open()
        initial=self.state()
        for i in range(7):
            p.locator('#presets button').nth(i).click()
            s=self.state()
            self.assertEqual(s['master'],'guitar')
            self.assertTrue(all(not a['paused'] for a in s['tracks']))
            self.assertEqual(s['pauseCount'],0)
            self.assertEqual(s['seekCount'],0)
        p.wait_for_timeout(350)
        s=self.state()
        self.assertGreater(s['audioTime'],initial['audioTime'])
        self.assertLess(max(abs(a['drift']) for a in s['tracks']),.06)
        self.assertGreaterEqual(min(a['volume'] for a in s['tracks']),1e-8)
        self.assertAlmostEqual(s['tracks'][4]['volume'],1)
        p.evaluate("""()=>{
          const seek=document.querySelector('#seek')
          for(let i=0;i<20;i++){seek.value=i*5;seek.dispatchEvent(new Event('input'))}
          document.querySelector('#play').click()
        }""")
        self.wait("s.state==='ready' && s.tracks.every(a=>a.paused && !a.seeking)")
        self.assertAlmostEqual(self.state()['audioTime'],95,places=2)
        p.click('#play')
        p.evaluate("""()=>{
          const seek=document.querySelector('#seek'), speed=document.querySelector('#speed')
          seek.value=60;seek.dispatchEvent(new Event('input'))
          speed.value='1.5';speed.dispatchEvent(new Event('change'))
          for(let i=0;i<30;i++) document.querySelectorAll('#presets button')[i%7].click()
        }""")
        self.wait("s.state==='playing' && s.rate===1.5 && s.audioTime>=60")
        self.assertTrue(all(a['preservesPitch'] for a in self.state()['tracks']))
        self.assertEqual(self.state()['preset'],'吉他＋人声')

    def test_loops_and_return(self):
        p=self.open()
        data=read_parts(self.folder(0))['guitar']
        visits=data['visits']
        back=next(v['start_sec'] for i,v in enumerate(visits) if i and v['page']<visits[i-1]['page'])
        forward=next(v['start_sec'] for i,v in enumerate(visits) if i and v['page']>visits[i-1]['page'])
        end=data['clock']['duration_seconds']
        for rate,left,right in [('0.5',forward-.3,forward+.25),('1',back-.4,back+.45),('1.5',end-.85,end)]:
            self.pause()
            p.click('#clear')
            p.select_option('#speed',rate)
            self.seek(left)
            p.click('#a')
            self.seek(right)
            p.click('#b')
            self.seek(left)
            count=self.state()['loopCount']
            p.click('#play')
            if right==back+.45:
                self.wait("s.page===1 && s.pass===2")
                self.assertIn('返回共用段',p.inner_text('#notice'))
            self.wait(f"s.loopCount>={count+2} && s.state==='playing'")
            self.assertTrue(self.state()['loop'])
            self.assertLess(abs(self.state()['audioTime']-left),.42)
        p.click('#clear')
        self.wait("s.state==='ended'")
        self.assertEqual(self.state()['page'],len(data['pages']))

    def click_box(self,v,key,fraction=.45):
        page=self.p.locator('.sheet').nth(v['page']-1).bounding_box()
        l,t,r,b=v[key]
        self.p.mouse.click(page['x']+page['width']*(l+(r-l)*fraction),page['y']+page['height']*(t+b)/2)
        self.wait("s.state==='ready'")

    def test_repeat(self):
        p=self.open()
        self.pause()
        self.seek(1)
        self.assertIn('· G',p.inner_text('#status'))
        self.assertIn('间奏 1',p.inner_text('#sections'))
        p.click('[data-part=piano]')
        self.assertIn('· Ab',p.inner_text('#status'))
        p.click('[data-part=guitar]')
        rows=read_parts(self.folder(0))['guitar']['visits']
        second=next(v for v in rows if v['pass_index']==2)
        first=rows[second['display_measure']-1]
        self.seek(second['start_sec']+.25)
        self.click_box(first,'vocal_bbox')
        self.assertEqual(self.state()['measure'],first['play_measure'])
        self.click_box(second,'vocal_bbox')
        self.assertEqual(self.state()['measure'],second['play_measure'])
        self.click_box(second,'tab_bbox')
        self.assertEqual(self.state()['pass'],2)
        self.assertEqual(p.locator('#choices button:visible').count(),2)
        p.locator('#choices button').first.click()
        self.wait("s.pass===1")
        self.seek(second['start_sec']+.65)
        p.click('#play')
        self.wait("s.pass===2 && s.state==='playing'")
        self.capture('ui_yujian_repeat.png')
        self.assertTrue(self.state()['follow'])
        p.mouse.move(730,450)
        p.mouse.wheel(0,800)
        self.wait("!s.follow")
        p.click('#resume')
        self.wait("s.follow")
        self.assertEqual(p.eval_on_selector('#stage','el=>getComputedStyle(el).scrollBehavior'),'auto')

    def test_geometry_zoom_and_drag(self):
        p=self.open(0,dpr=1.5)
        self.pause()
        self.seek(76)
        p.click('#plus')
        self.assertEqual(p.inner_text('#scale'),'110%')
        for width in (1440,1050,768,390,1440):
            p.set_viewport_size(dict(width=width,height=900))
            self.wait("s.decodedImages>0 && s.follow && s.decodedImages===s.loadedImages")
            self.assertTrue(p.evaluate('document.documentElement.scrollWidth===innerWidth'))
            self.assertTrue(p.evaluate("""()=>[...document.querySelectorAll('.sheet img')].every(img=>{
                const a=img.getBoundingClientRect(),b=img.parentNode.querySelector('svg').getBoundingClientRect()
                return a.width===b.width && a.height===b.height && a.x===b.x && a.y===b.y
            })"""))
        p.click('#fit')
        p.click('#scale')
        p.click('#full')
        p.wait_for_function("document.fullscreenElement && document.body.classList.contains('closed')")
        p.keyboard.press('Escape')
        p.wait_for_function("!document.fullscreenElement")
        p.click('#help')
        self.assertTrue(p.is_visible('dialog'))
        p.keyboard.press('Escape')
        self.assertFalse(p.is_visible('dialog'))
        time=self.state()['audioTime']
        p.mouse.move(760,500)
        p.mouse.down()
        p.mouse.move(760,350,steps=4)
        p.mouse.up()
        self.wait('!s.follow')
        self.assertAlmostEqual(time,self.state()['audioTime'],places=2)
        p.click('#resume')
        self.wait('s.follow')

    def test_offset_bounds_and_layout(self):
        p = self.open(init="localStorage.setItem('smg-follow-v1',JSON.stringify({offsetMs:-500}))")
        self.pause()
        p.click('#drawerToggle')
        self.assertEqual(self.state()['offsetMs'],-500)
        self.assertIn('负值让刻度线滞后，正值让刻度线提前',p.inner_text('#drawer'))
        self.assertEqual(p.eval_on_selector('#offset','e=>[e.min,e.max,e.step]'),['-500','500','5'])
        for w in (1440,1050,768,390):
            p.set_viewport_size(dict(width=w,height=900))
            self.assertTrue(p.is_visible('#drawer'))
            widths = p.evaluate("""()=>['html','footer','#drawer','.adjust'].map(k=>{
              const e=document.querySelector(k);return [e.scrollWidth,e.clientWidth]
            })""")
            self.assertTrue(all(a<=b for a,b in widths),(w,widths))
        p.set_viewport_size(dict(width=1440,height=900))
        p.select_option('#speed','1.5')
        self.seek(0)
        self.assertEqual(self.state()['page'],1)
        self.assertAlmostEqual(self.state()['visualTime'],-.5)
        p.eval_on_selector('#offset',"e=>{e.value=500;e.dispatchEvent(new Event('input'))}")
        self.assertAlmostEqual(self.state()['visualTime'],.5)
        data=read_parts(self.folder(0))['guitar']
        self.seek(data['clock']['duration_seconds']-.2)
        self.assertEqual(self.state()['page'],len(data['pages']))
        self.seek(10)
        p.click('#play')
        for rate in (1.5,0.5):
            p.select_option('#speed',str(rate))
            self.wait("s.state==='playing'")
            s=self.state()
            self.assertAlmostEqual(s['visualTime']-s['audioTime'],rate*.5,delta=.002)
        self.pause()
        s=self.state()
        self.assertAlmostEqual(s['visualTime']-s['audioTime'],.5,delta=.002)

    def test_slow_start_and_timeouts(self):
        for action in ('canplay','manual','speed','seek','failure','timeout','stuck'):
            with self.subTest(action=action):
                p=self.p=self.browser.new_page()
                self.addCleanup(p.close)
                p.set_default_timeout(6000)
                p.on('pageerror',lambda e:self.errors.append(str(e)))
                p.add_init_script("""window.media=[];window.calls=[]
                const Orig=window.Audio
                window.Audio=function(){const a=new Orig();media.push(a);return a}
                const play=HTMLMediaElement.prototype.play
                HTMLMediaElement.prototype.play=function(){calls.push(window.inClick);return play.call(this)}
                window.addEventListener('click',()=>window.inClick=true,true)
                window.addEventListener('click',()=>window.inClick=false)
                Object.defineProperty(HTMLMediaElement.prototype,'readyState',{get(){return window.go?3:2}})
                const timer=window.setTimeout
                window.setTimeout=(f,ms,...args)=>timer(f,ms===DEADLINE?600:ms,...args)
                """.replace('DEADLINE',str(15000 if action=='timeout' else 10000)))
                p.goto((self.folder(0)/'试听.html').as_uri())
                self.assertEqual(self.state()['state'],'loading')
                self.assertEqual(p.evaluate('calls'),[])
                if action=='timeout':
                    self.wait("s.state==='error'")
                elif action=='failure':
                    p.evaluate("media[2].onerror()")
                    self.wait("s.state==='error' && s.tracks.every(a=>a.paused)")
                elif action=='stuck':
                    p.evaluate("Object.defineProperty(media[1],'seeking',{value:true})")
                    p.eval_on_selector('#seek',"e=>{e.value=10;e.dispatchEvent(new Event('input'))}")
                    self.wait("s.state==='error'")
                else:
                    if action=='manual':
                        p.click('#play')
                        self.wait("s.state==='playing'")
                        self.assertEqual(p.evaluate('calls'),[True]*5)
                        self.pause()
                    elif action=='speed':
                        p.select_option('#speed','1.5')
                    elif action=='seek':
                        self.seek(12)
                    p.evaluate("window.go=true;media[0].dispatchEvent(new Event('canplaythrough'))")
                    if action=='canplay':
                        self.wait("s.state==='playing'")
                    else:
                        self.wait("s.state==='ready'")
                    self.assertEqual(p.evaluate('calls.length'),5 if action in ('manual','canplay') else 0)
                p.close()

    def test_mixer_and_sync(self):
        p=self.open()
        p.click('#drawerToggle')
        for i in range(5):
            p.locator('#gains input').nth(i).evaluate(
                "(el,v)=>{el.value=v;el.dispatchEvent(new Event('input'))}",10*(i+1))
        self.wait("s.tracks.every((a,i)=>Math.abs(a.volume-(i+1)*.1)<.001)")
        self.assertEqual(self.state()['preset'],'自定义')
        self.pause()
        second=read_parts(self.folder(0))['guitar']['visits'][1]
        self.seek(second['start_sec']-.07)
        p.eval_on_selector('#offset',"(e)=>{e.value=150;e.dispatchEvent(new Event('input'))}")
        s=self.state()
        self.assertEqual(s['measure'],2)
        self.assertAlmostEqual(s['audioTime'],second['start_sec']-.07,places=3)
        p.click('#zero')
        self.assertEqual(self.state()['measure'],1)
        p.click('#play')
        for rate in ['0.5','1','1.5']:
            p.select_option('#speed',rate)
            self.wait("s.state==='playing'")
            p.wait_for_timeout(550)
            peak=max(abs(a['drift']) for a in self.state()['tracks'])
            print(rate,'× drift ms',round(peak*1000,3),flush=True)
            self.assertLess(peak,.06)

    def test_intro_and_piano(self):
        p=self.open(1)
        self.pause()
        self.seek(10)
        p.click('[data-part=vocal]')
        self.assertAlmostEqual(self.state()['audioTime'],10,places=2)
        self.assertIn('自由引子',p.inner_text('#notice'))
        self.assertIn('10.5',p.inner_text('#notice'))
        self.assertEqual(p.locator('.playhead').count(),0)
        p.click('#drawerToggle')
        self.capture('ui_ke_intro.png')
        p.click('#link')
        p.click('#drawerToggle')
        for part in ('vocal','piano'):
            p.click('[data-part='+part+']')
            row=read_parts(self.folder(1))[part]['visits'][3]
            self.seek(row['start_sec']+.1)
            self.click_box(row,'measure_bbox')
            self.assertEqual(self.state()['measure'],4)
            self.assertGreater(self.state()['audioTime'],row['start_sec'])
            self.assertLess(self.state()['audioTime'],row['end_sec'])
        self.assertEqual(self.state()['preset'],'纯钢琴')
        self.assertAlmostEqual(float(p.get_attribute('.playhead','y1'))/1000,row['staves_y'][0][0])
        self.assertAlmostEqual(float(p.get_attribute('.playhead','y2'))/1000,row['staves_y'][2][1])

    def test_tail_memory_shortcuts(self):
        p=self.open(2)
        self.pause()
        self.seek(262.6)
        self.assertIn('余音',p.inner_text('#notice'))
        for _ in range(3):
            for part,last in [('piano',13),('vocal',5),('guitar',7)]:
                p.click('[data-part='+part+']')
                self.wait(f"s.page==={last} && s.decodedImages>0")
                self.assertLessEqual(self.state()['loadedImages'],4)
                self.assertEqual(p.locator('.sheet img').count(),self.state()['loadedImages'])
                self.assertAlmostEqual(self.state()['audioTime'],262.6,places=2)
        p.click('#single')
        self.assertEqual(p.locator('.sheet:visible').count(),1)
        p.click('#continuous')
        p.click('#drawerToggle')
        p.focus('#offset')
        p.keyboard.press('ArrowRight')
        self.assertEqual(self.state()['offsetMs'],5)
        self.assertAlmostEqual(self.state()['audioTime'],262.6,places=2)
        p.focus('#speed')
        p.keyboard.press('1')
        p.select_option('#speed','1')
        p.focus('#zero')
        p.keyboard.press('Space')
        self.assertFalse(self.state()['playing'])
        p.click('#drawerToggle')
        p.evaluate('document.activeElement.blur()')
        p.keyboard.press('3')
        self.assertEqual(self.state()['part'],'vocal')
        p.keyboard.press('1')
        p.keyboard.press('ArrowLeft')
        self.wait("s.state==='ready'")
        self.assertAlmostEqual(self.state()['audioTime'],257.6,places=2)
        rows=read_parts(self.folder(2))['guitar']['visits']
        self.seek(rows[16]['start_sec'])
        p.click('#a')
        self.seek(rows[20]['end_sec'])
        p.click('#b')
        self.seek(rows[17]['start_sec']+.65)
        p.click('#play')
        self.wait("s.state==='playing' && s.loop")
        self.capture('ui_yintai_guitar.png')


if __name__=='__main__':
    unittest.main()
