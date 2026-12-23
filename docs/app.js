'use strict'
const {events,replay,run}=window.PulseDemo
const $=id=>document.getElementById(id)
const tabNames=['首次修改','程序通过','审计退回','继续返修','再次修改','复验通过','审计通过','人工批准','交付通过','本轮接纳']
const selected=[0,1,2,0,0,1,2,3,3,3]
let index=2, timer=null, paused=false
const steps=events.map((e,i)=>{
  const item=document.createElement('button')
  item.title=tabNames[i]
  item.setAttribute('aria-label','第 '+(i+1)+' 步 '+item.title)
  item.onclick=()=>jump(i)
  $('steps').append(item)
  return item
})
function draw(i){
  const state=replay(events.slice(0,i+1)),e=events[i]
  index=i
  $('seq').textContent='事件 '+state.seq
  $('tag').textContent=tabNames[i]
  $('cycle').textContent='第 '+state.attempt+' 次修改'
  $('eventTitle').textContent=e.title
  $('detail').textContent=e.detail
  $('counter').textContent=String(i+1).padStart(2,'0')+' / '+events.length
  $('prev').disabled=i===0
  $('next').disabled=i===events.length-1
  const rejected=state.phase==='rejected'||state.phase==='returned'
  document.querySelector('.console').classList.toggle('returning',rejected)
  for(let j=0;j<4;j++){
    const active=selected[i]===j
    $('node'+j).setAttribute('class',active?(rejected?'warn':'current'):j<selected[i]?'done':'pending')
  }
  $('node3').querySelector('text').textContent=state.accepted?'本轮已接纳':state.approved?'人工已批准':'04 人工审批'
  $('good').style.opacity=i < 6 ? .22 : 1
  $('reject').style.opacity=rejected?1:.3
  steps.forEach((el,k)=>{
    el.classList.toggle('seen',k<i)
    el.setAttribute('aria-current',String(k===i))
  })
}
function stop(resumable){
  clearInterval(timer);timer=null
  paused=resumable
  $('play').textContent=paused?'▶  继续回放':index===9?'↻  从头回放':'▶  播放完整过程'
}
function jump(i){draw(i);stop(false)}
$('prev').onclick=()=>jump(Math.max(0,index-1))
$('next').onclick=()=>jump(Math.min(events.length-1,index+1))
$('play').onclick=()=>{
  if(timer){stop(true);return}
  if(!paused) draw(0)
  $('play').textContent='Ⅱ  暂停回放'
  if(matchMedia('(max-width:960px)').matches) $('play').scrollIntoView({block:'start'})
  timer=setInterval(()=>{
    draw(index+1)
    if(index===events.length-1) stop(false)
  },2800)
}
document.addEventListener('visibilitychange',()=>{if(document.hidden&&timer)stop(true)})
draw(index)
const explain={
  original:'提交会先清空输入框。系统忙碌时拒绝命令，却没有把用户刚输入的文字放回来。',
  fixed:'拒绝命令时，仅在输入框仍为空、没有面板接管时恢复文字，避免覆盖用户新写的内容。',
  removed:'保留相同的测试，只撤销恢复逻辑。原来的失败再次出现，说明这段改动对修复有实际作用。'
}
function choose(version){
  const rows=run(version)
  for(const el of document.querySelectorAll('[data-v]'))el.setAttribute('aria-pressed',String(el.dataset.v===version))
  $('score').textContent=rows.filter(x=>x.ok).length+' / '+rows.length+' 通过'
  $('reason').textContent=explain[version]
  $('checks').replaceChildren(...rows.map(x=>{
    const row=document.createElement('div'),tag=document.createElement('span')
    row.className=x.ok?'check':'check fail'
    row.textContent=x.label
    tag.textContent=x.ok?'✓ 通过':'× 失败'
    row.append(tag)
    return row
  }))
  $('prompt').textContent=rows[0].actual||'（空）'
}
document.querySelectorAll('[data-v]').forEach(btn=>btn.onclick=()=>choose(btn.dataset.v))
choose('original')
if(location.hostname==='loongzb01.github.io' && location.pathname.startsWith('/PulseLoop/')){
  $('repo').href='https://github.com/loongzb01/PulseLoop'
  $('repo').textContent='GitHub ↗'
}
