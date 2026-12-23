'use strict'
const {test}=require('node:test')
const assert=require('node:assert/strict')
const {events,replay,run,afterRejection}=require('../docs/loop.js')

test('the first successful test does not accept the work',()=>{
  assert.deepEqual(replay(events.slice(0,2)),{seq:115,phase:'checked',attempt:1,approved:false,accepted:false})
})
test('audit rejection returns to implementation with a second attempt',()=>{
  assert.equal(replay(events.slice(0,3)).phase,'rejected')
  assert.equal(replay(events.slice(0,4)).phase,'returned')
  assert.equal(replay(events.slice(0,5)).attempt,2)
})
test('only the last event accepts the reviewed delivery',()=>{
  events.forEach((_,i)=>assert.equal(replay(events.slice(0,i)).accepted,false))
  assert.deepEqual(replay(events),{seq:257,phase:'accepted',attempt:2,approved:true,accepted:true})
})
test('review and human approval cannot be skipped in this recorded flow',()=>{
  for (const kind of ['approve','pass','handoff','verify']) {
    assert.throws(()=>replay(events.filter(e=>e.kind!==kind)))
  }
})
test('rejects malformed and out-of-order input',()=>{
  assert.throws(()=>replay([{kind:'implement',seq:2},{kind:'verify',seq:1}]))
  assert.throws(()=>replay([{kind:'unexpected',seq:1}]))
  assert.throws(()=>replay([{kind:'__proto__',seq:1}]))
})
test('rewind reconstructs the earlier state without carrying an approval back',()=>{
  const base=replay(events.slice(0,3))
  replay(events)
  assert.deepEqual(replay(events.slice(0,3)),base)
})
test('only the patch fixes the original failure',()=>{
  assert.deepEqual(['original','fixed','removed'].map(v=>run(v).map(c=>c.ok)),
    [[false,true,true],[true,true,true],[false,true,true]])
})
test('restoring a command never overwrites a newer draft or a panel',()=>{
  for(const command of ['/new','/clear']){
    for(const draft of ['','新的提问','  ']) for(const panel of [true,false]){
      assert.equal(afterRejection('fixed',{command,draft,panel}),draft || (panel?'':command))
    }
  }
})
