// Standalone teaching model for the public demo. No provider or network access.
(function (root) {
  'use strict'
  const events = [
    [108, 'implement', 'Claude Opus 完成第一轮修改', '修改 7 个文件，提交候选版本。此时结果还不能作为下一轮的基线。'],
    [115, 'verify', '现有检查全部通过', '程序没有报告问题。下一步由独立模型对照需求检查，寻找测试没覆盖的情况。'],
    [172, 'block', '审计发现，数据可能提前可见', '两份记录属于同一交易日，发布时间却不同。按日期合并，可能让历史查询读到稍后才发布的数据。'],
    [173, 'retry', '把具体反例交回原会话', '保留上一轮改动，带着审计理由返回实现步骤。本次允许返工 3 次，当前还剩 2 次。'],
    [207, 'implement', '执行模型修正时间条件', '第二次修改涉及 2 个文件。改动必须重新通过检查和审计。'],
    [214, 'verify', '修订后再次通过程序检查', '复验通过，等待审计模型复核那两份数据的可用时间。'],
    [247, 'pass', '独立模型通过复审', '修改后的时间条件通过复核。工作流在人工审批处暂停。'],
    [251, 'approve', '用户确认接纳', '用户对本次暂停作出批准。工作流将进入交付检查。'],
    [254, 'handoff', '交付检查通过', '本次交付已通过检查，等待引擎汇总本轮结果。'],
    [257, 'accepted', '本轮结果已接纳', '经过两轮实现与复核，候选版本成为新的起点。对外发布仍是单独的决定。']
  ].map(([seq, kind, title, detail]) => Object.freeze({seq,kind,title,detail}))
  Object.freeze(events)

  // One slice of the engine's behavior, specialized to the recorded workflow.
  // The current screen is derived from the selected prefix, including on rewind.
  const routes = {
    start: {implement:'written'}, written: {verify:'checked'},
    checked: {block:'rejected',pass:'reviewed'}, rejected:{retry:'returned'},
    returned:{implement:'written'}, reviewed:{approve:'approved'},
    approved:{handoff:'ready'}, ready:{accepted:'accepted'}
  }
  function replay(list) {
    let phase='start', seq=0, attempt=0, approved=false
    for (const event of list) {
      const next=routes[phase]?.[event.kind]
      if (!Number.isInteger(event.seq) || event.seq<=seq || typeof next!=='string') throw Error('事件顺序或前置条件不成立')
      if(event.kind==='implement') attempt++
      if(event.kind==='approve') approved=true
      phase=next
      seq=event.seq
    }
    return {seq,phase,attempt,approved,accepted:approved && phase==='accepted'}
  }

  // Minimal reproduction of the user-facing decision. No upstream source is bundled.
  function afterRejection(version,{command,draft,panel}) {
    if (!['original','fixed','removed'].includes(version)) throw Error('未知版本')
    if (version==='fixed' && draft==='' && !panel) return command
    return draft
  }
  const cases=[
    {label:'空输入框恢复 /new',command:'/new',draft:'',panel:false,expect:'/new'},
    {label:'保留用户的新草稿',command:'/new',draft:'下一条问题',panel:false,expect:'下一条问题'},
    {label:'其他面板打开时不写入',command:'/clear',draft:'',panel:true,expect:''}
  ]
  function run(version) {
    return cases.map(x=>{
      const actual=afterRejection(version,x)
      return {...x,actual,ok:actual===x.expect}
    })
  }
  const api={events,replay,afterRejection,run}
  if(typeof module==='object' && module.exports) module.exports=api
  else root.PulseDemo=api
})(globalThis)
