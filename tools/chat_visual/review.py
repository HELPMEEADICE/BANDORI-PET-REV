"""Make a local, offline comparison viewer next to a directory comparison report."""
import argparse
import json
import os
import re
from pathlib import Path
from urllib.parse import quote

PAGE = r"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>聊天窗口 · 像素对照</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#10141e;color:#edf1fa;font:15px system-ui,"Microsoft YaHei UI",sans-serif}
main{max-width:1440px;margin:auto;padding:22px clamp(14px,4vw,60px)}
h1{font-size:24px;margin:0 0 8px}p{line-height:1.6;margin:6px 0;color:#c3cddd}
nav,.stats{display:flex;gap:9px;align-items:center;flex-wrap:wrap;margin:18px 0}
select,button,.stats span{background:#212837;color:inherit;border:1px solid #3f4a5c;
border-radius:8px;padding:9px 13px;font:inherit}select,button{cursor:pointer}
button:hover{border-color:#fc749e}.stats span.good{color:#85e7c5}.stats span.fail{color:#ff9abb}
input{accent-color:#ef447b}#split{flex:1;min-width:100px}
#scroll{overflow:auto;border:1px solid #444c61;border-radius:10px;background:#262d3c}
#stage{position:relative;margin:auto;width:max-content}
img{display:block;width:100%;height:auto}#new,#diff,#line{position:absolute;top:0;left:0}
#line{height:100%;border-left:2px solid #ec2765;pointer-events:none}
[hidden]{display:none}#errors{color:#ffc68c;white-space:pre-wrap}
</style>
<main><h1>聊天窗口 · 像素对照</h1><p id="total"></p>
<nav><label>缩放与主题 <select id="mode"></select></label>
<label>场景 <select id="scene"></select></label>
<button id="prev">上一张</button><button id="next">下一张</button>
<label><input id="actual" type="checkbox"> 原始尺寸</label>
<label><input id="mask" type="checkbox"> 差异图</label></nav>
<div class="stats" id="stats"></div><p id="errors"></p>
<nav>左侧 PySide6 <input type="range" id="split" aria-label="左右对照分界" value="50" min="0" max="100"> 右侧 Rust + Slint</nav>
<div id="scroll"><div id="stage">
<img id="old" alt="PySide6"><img id="new" alt="Rust + Slint"><img id="diff" hidden alt="逐像素差异"><div id="line"></div>
</div></div>
<p>拖动滑块查看同一区域。差异图中红色表示不符合阈值的像素，黄色表示允许的边缘差异。布局只统计报告中已测量的关键控件。原始尺寸按图像像素显示，浏览器缩放与系统缩放会影响屏幕观感。</p>
</main>
<script>
const {report:r,qt,slint}=__DATA__;
const $=id=>document.getElementById(id), keys=Object.keys(r.results);
const fmt=n=>Number(n).toLocaleString('zh-CN');
$('total').textContent='关键布局通过 '+r.geometry_matched+' / '+r.geometry_checked+
'　完整通过 '+(r.total-r.failed)+' / '+r.total+'　不同像素 '+fmt(r.changed)+' / '+fmt(r.pixels)+'　边缘阈值 '+r.options.aa_delta;
for(const m of new Set(keys.map(k=>k.split('/')[0]))) $('mode').add(new Option(m,m));
$('mode').value=keys.includes('100-light/messages.png')?'100-light':keys[0].split('/')[0];
function layout(){
 const stage=$('stage'), w=$('old').naturalWidth;
 stage.style.width=($('actual').checked?w:Math.min(w,$('scroll').clientWidth))+'px';
 const d=$('split').value+'%';
 $('new').style.clipPath='inset(0 0 0 '+d+')'; $('line').style.left=d;
 for(const id of ['line','new']) $(id).hidden=$('mask').checked;
 $('diff').hidden=!$('mask').checked;
}
function show(){
 const name=$('mode').value+'/'+$('scene').value, row=r.results[name];
 $('old').src=qt+'/'+name; $('new').src=slint+'/'+name;
 $('mask').disabled=!row.changed;
 if(row.changed)$('diff').src=name.replace(/\.png$/,'.diff.png');else $('mask').checked=false;
 $('stats').replaceChildren();
 for(const [text,ok] of [[row.geometry_matches?'已测布局一致':'布局待检查',row.geometry_matches],
 ['不同像素 '+fmt(row.changed)+' / '+fmt(row.pixels),!row.changed],
 ['超出阈值 '+fmt(row.rejected),row.passed]]){
   const span=document.createElement('span');span.textContent=text;span.className=ok?'good':'fail';$('stats').append(span);
 }
 $('errors').textContent=row.errors.join('\n');layout();
}
function list(){
 const prev=$('scene').value||'messages.png';$('scene').replaceChildren();
 for(const k of keys.filter(k=>k.startsWith($('mode').value+'/'))){
   const name=k.split('/')[1];$('scene').add(new Option(name.replace(/\.png$/,''),name,false,name===prev));
 }
 show();
}
$('old').onload=layout;window.onresize=layout;
for(const id of ['actual','mask','split'])$(id).oninput=layout;
$('mode').onchange=list;$('scene').onchange=show;
for(const [id,step] of [['prev',-1],['next',1]])$(id).onclick=()=>{
 const sel=$('scene');sel.selectedIndex=(sel.selectedIndex+step+sel.length)%sel.length;show();
};
list();
</script></html>"""


def generate(reference: Path, candidate: Path, report: Path) -> Path:
    data = json.loads(report.read_text(encoding="utf-8"))
    for key in data["results"]:
        if not re.fullmatch(r"[0-9]+-(dark|light)/[a-z0-9_-]+\.png", key):
            raise ValueError("Expected a multi-scene chat visual report")

    def relative(root):
        return quote(Path(os.path.relpath(root, report.parent)).as_posix())

    output = report.with_name("index.html")
    payload = json.dumps(dict(report=data, qt=relative(reference), slint=relative(candidate))).replace("<", "\\u003c")
    output.write_text(PAGE.replace("__DATA__", payload), encoding="utf-8")
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("reference", "candidate", "report"):
        parser.add_argument(field, type=Path)
    print(generate(**vars(parser.parse_args())))
