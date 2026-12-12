"""多区间右手配置与网页完整成品：区间编辑、命名方案和当前页完整谱。"""
# 多区间右手配置与网页完整成品：新增页面，继续使用既有候选与真实谱面／声音接口。
import hashlib
import json
import re
from pathlib import Path


def editor_page(token):
    # 多区间右手配置与网页完整成品：新增多行范围、整套配置载入及实际完整导出内嵌区域。
    return '''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>吉他右手演奏型</title><link rel="stylesheet" href="/editor.css"><link rel="stylesheet" href="/ranges.css"></head><body><main>
<header><div><p class="eyebrow">吉他弹唱 · 4/4拍</p><h1>按小节安排右手演奏</h1><p class="subtitle">为不同小节设置演奏方式，点击谱面可以从对应位置试听。</p></div><a id="original-link" target="_blank" rel="noopener">查看原谱 ↗</a></header>
<section class="song-panel"><label>当前曲谱<select id="project" aria-label="当前曲谱"></select></label><span id="source-note" role="status">正在读取曲谱…</span><button id="retry-load" type="button" hidden>重新读取</button>
<details id="draft-note" hidden><summary>底稿标记为待校对</summary>这份工程在自动制谱时留下了校对标记。你可以直接选择右手型、试听和保存。</details></section>
<section class="configuration-panel" aria-label="配置方案"><div class="configuration-fields">
<label>已保存的配置<select id="configuration" aria-label="已保存的配置"><option value="">新配置</option></select></label>
<button id="load-configuration" class="secondary" disabled>载入配置</button><button id="new-configuration" class="secondary" disabled>新建配置</button>
<label>本套配置名称<input id="configuration-name" maxlength="80" placeholder="例如：主歌分解，副歌扫弦" aria-label="本套配置名称"></label>
</div><p id="configuration-note" class="help">同一首歌可以记住多套右手配置。保存 PDF 或 JPG 时会一并记住你的选法。</p></section>
<section class="ranges-panel"><div class="section-heading"><h2>应用小节与演奏配置</h2><button id="add-range" class="secondary" disabled>＋ 添加小节区间</button></div>
<p class="help">按谱面小节号填写，包含起始和结束小节。点击一行编辑其右手型和时值；未选的范围沿用原奏。</p>
<div id="ranges" class="range-list" aria-label="小节区间列表"></div><p id="range-error" role="alert"></p></section>
<p id="applied-summary" class="application-summary" role="status">尚未选择右手型，沿用原奏。</p>
<div class="workspace"><aside><p id="active-range" class="active-range">选中一条区间</p>
<label>演奏方式<select id="family" aria-label="演奏方式"><option value="all">全部</option><option value="arpeggio">分解</option><option value="pinch">合拨</option><option value="strum">扫弦</option></select></label>
<div class="pattern-control"><label for="pattern-trigger">右手型</label><select id="pattern" aria-label="右手型" hidden tabindex="-1" aria-hidden="true"><option value="">保持原有演奏</option></select>
<button id="pattern-trigger" class="pattern-trigger" type="button" aria-haspopup="dialog" aria-expanded="false" aria-controls="pattern-popup" disabled><span>保持原有演奏</span><b aria-hidden="true">⌄</b></button><p class="pattern-hint">展开后移到名称上，先看六线谱。</p></div><p id="pattern-note" class="help">未选择时沿用当前曲谱。</p>
<div id="pattern-popup" class="pattern-popup" role="dialog" aria-label="右手候选和六线谱预览" hidden>
<div class="pattern-list-panel"><div class="pattern-list-heading">移到名称上预览，点击名称应用。<br>触屏可先点名称，再点“应用此手型”。</div><div id="pattern-options" class="pattern-options" role="listbox" aria-label="右手候选"></div></div>
<section class="pattern-example" aria-labelledby="pattern-example-name"><div class="pattern-example-top"><span id="pattern-example-family" class="pattern-example-family">候选示意</span><button id="pattern-close" class="pattern-close" type="button" aria-label="关闭候选预览">×</button></div><h3 id="pattern-example-name">保持原有演奏</h3><p id="pattern-example-description" class="pattern-example-description"></p><div id="pattern-example-drawing" class="pattern-example-drawing"></div><p id="pattern-example-help" class="pattern-example-help"></p><button id="pattern-apply" class="pattern-apply" type="button">应用此手型</button></section></div>
<label>音符时值<select id="note-value" aria-label="音符时值"><option value="original">候选原节奏</option><option value="quarter">每格四分音符</option><option value="eighth">每格八分音符</option><option value="sixteenth">每格十六分音符</option></select></label>
<label>低音弦<select id="bass-mode" aria-label="低音弦"><option value="adaptive">随当前和弦低音</option><option value="fixed_5">B格固定拨第5弦</option></select></label>
<label>空位的演奏<select id="silence" aria-label="空位的演奏"><option value="ring">不拨／空扫，前音自然延续</option><option value="stop">消音休止</option></select></label>
<button id="reset" class="secondary">清空区间，恢复原奏</button><p class="help">仅改完整4/4演唱小节；器乐、真实停顿、弱起与短小节保留。重叠区间需要先调整。</p></aside>
<article><section id="default-score-panel" class="score-card default-score-panel" aria-label="当前曲谱与歌词">
<div class="section-heading"><h2>当前曲谱与歌词</h2><a id="default-score-link" target="_blank" rel="noopener">单独打开原谱对照 ↗</a></div>
<div class="default-score-controls"><label>定位小节<select id="default-measure" aria-label="定位默认谱小节" disabled></select></label><span id="default-score-status" role="status">正在读取默认曲谱…</span></div>
<p class="help">初始沿用默认演奏；选择手型或时值后，这份谱面会直接更新。完整曲谱可在框内滚动查看。</p>
<p id="visible-status" class="visible-status" role="status" aria-live="polite">正在读取当前曲谱…</p>
<details id="chord-conflicts" hidden><summary></summary><ul></ul></details>
<section id="song-player" aria-label="全曲试听"><div class="transport"><button id="play" disabled>播放全曲</button><button id="restart" class="secondary" disabled>从头播放</button><output id="audio-time">0:00 / 0:00</output></div>
<label>试听进度<input type="range" id="song-seek" min="0" max="0" step="0.01" value="0" disabled></label>
<div class="mix-controls"><label>原曲人声 <output>70%</output><input type="range" id="gain-vocals" min="0" max="100" value="70"></label><label>原曲 <output>0%</output><input type="range" id="gain-mix" min="0" max="100" value="0"></label><label>谱子伴奏 <output>85%</output><input type="range" id="gain-guitar" min="0" max="100" value="85"></label></div>
<p id="player-status" role="status"></p></section>
<iframe id="default-score" title="当前完整吉他谱、歌词与小节号" src="about:blank"></iframe></section>
<section class="rhythm-card"><div class="section-heading"><h2>这条区间的动作节奏</h2><span id="cycle">沿用原演奏</span></div><p class="help">数字为弦号，B为当前低音，+表示合拨；下／上表示扫弦。谱中↑为下扫、↓为上扫，箭头跨过扫到的弦。各格时值可单独修改。</p><div id="beat-grid" class="beat-grid"></div><p id="grid-error" role="alert"></p></section>
<details class="score-card local-score-details"><summary>展开局部放大与拍子定位</summary><div class="section-heading"><h2>当前片段</h2><span id="status" role="status" aria-live="polite">准备中</span></div>
<div class="preview-controls"><label>从小节预览<select id="preview-measure" aria-label="从小节预览"></select></label><span id="preview-range"></span></div>
<div id="preview" class="score-view" aria-label="曲谱预览"></div>
<details><summary>本次应用与保留范围</summary><p id="scope-result"></p></details></details>
</article></div>
<section class="score-library" aria-label="保存吉他伴奏谱"><h2>保存吉他伴奏谱</h2>
<div id="export-actions"><button type="button" data-format="pdf" disabled>保存 PDF</button><button type="button" data-format="jpg" disabled>保存 JPG</button><button type="button" data-format="all" disabled>全部保存</button></div>
<p id="save-directory"></p><p id="export-status" role="status"></p><div id="export-links"></div></section>
<link rel="stylesheet" href="/pattern-picker.css"><script src="/pattern-picker.js"></script>
</main><script>window.EDITOR_TOKEN='''+json.dumps(token)+''';</script><script src="/right-song-player.js"></script><script src="/ranges.js"></script><script src="/right-score-downloads.js"></script></body></html>'''


def page_bundle(token):
    """让入口页面和它要运行的播放器、编辑器在同一次 HTTP 响应里交付。"""
    tools = Path(__file__).resolve().parent
    web = tools.parent/'HTML/web'
    assets = {'editor.css':tools/'guitar_pattern_editor.css', 'ranges.css':tools/'guitar_pattern_ranges.css',
              'pattern-picker.css':tools/'guitar_pattern_picker.css', 'pattern-picker.js':tools/'guitar_pattern_picker.js',
              'right-song-player.js':web/'right-song-player.js', 'ranges.js':tools/'guitar_pattern_ranges_editor.js',
              'right-score-downloads.js':web/'right-score-downloads.js'}
    page = editor_page('__EDITOR_SESSION__')
    def script(match):
        code = assets[match[1]].read_text(encoding='utf-8').replace('</script', r'<\/script')
        return '<script>'+code+'</script>'
    page = re.sub(r'<script src="/([^"]+)"></script>', script, page)
    page = re.sub(r'<link rel="stylesheet" href="/([^"]+)">', lambda m:
                  '<style>'+assets[m[1]].read_text(encoding='utf-8')+'</style>', page)
    digest = hashlib.sha256(page.encode())
    for name in ('guitar_pattern_preview.py','right_hand_audition.py','right_hand_delivery.py','guitar_pattern_selection.py'):
        digest.update((tools/name).read_bytes())
    return digest.hexdigest(), page.replace(json.dumps('__EDITOR_SESSION__'),json.dumps(token),1)
