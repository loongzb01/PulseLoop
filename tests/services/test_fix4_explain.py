"""字段失败分流与多入边等待策略必须出现在人话回读中。"""
import asyncio
import copy

import pytest
from pulseloop.authoring import patterns
from pulseloop.services.explain import explain
from pulseloop.services.simulate import simulate

pytestmark=pytest.mark.fast_contract


@pytest.mark.parametrize('kind,params,field,value',[
    ('check',{'provider':'tests','args':{'command':'true'}},'status','fail'),
    ('judge',{'prompt':'review'},'verdict','block'),
    ('gate',{},'verdict','fail'),
    ('program',{'argv':['true']},None,None),
])
@pytest.mark.parametrize('retry',[False,True])
def test_compiled_failure_edges_are_recovery_not_round_failure(kind,params,field,value,retry):
    node={'kind':kind,'params':params}
    if kind=='program':node['timeout_seconds']=5
    if retry:node['retry']={'from':'work','max':2}
    loop={'schema':'pulseloop.loop/2','name':'routes','nodes':{
        'work':node,'recover':{'kind':'notify','params':{'message':'recovered'},'ends':'success'}},'edges':[]}
    assert patterns.branch(loop,'work',fail_to='recover')['ok']
    out=asyncio.run(explain(loop,node='work'))
    assert out.status=='success'
    text='\n'.join(out.data['lines'])
    if kind in ("check", "judge", "gate"):
        assert f"失败分流：输出 {field} = {value} 时 → recover" in text
    else:
        assert '失败分流：重试配额用完仍失败时 → recover（on_failure 边）' in text
    assert '则本轮失败' not in text
    if kind=='check':
        sim=asyncio.run(simulate(loop,outputs={'work':{field:value,'findings':[]}}))
        assert sim.status=='success'


def test_join_all_any_explains_wait_policy():
    loop={'schema':'pulseloop.loop/2','name':'join','nodes':{
        'left':{'kind':'gate'},'right':{'kind':'gate'},'joined':{'kind':'gate'}},
        'edges':[{'from':'left','to':'joined'},{'from':'right','to':'joined'}]}
    all_text='\n'.join(asyncio.run(explain(loop,node='joined')).data['lines'])
    other=copy.deepcopy(loop);other['nodes']['joined']['join']='any'
    any_text='\n'.join(asyncio.run(explain(other,node='joined')).data['lines'])
    assert 'join=all' in all_text and '等待所有入边来源终结' in all_text
    assert 'join=any' in any_text and '任一入边被选中即可开始' in any_text
    assert all_text!=any_text


def test_retry_without_recovery_edge_says_round_fails_after_exhaustion():
    """用户首次验收：模型把失败分支挂在被回退的 agent 上，check 自己耗尽后整轮失败，回读没抓住。
    原因是 explain 对带 retry 的节点只说"重跑最多 N 次"，不说用完之后怎样。"""
    import asyncio
    from pulseloop.interfaces import commands as K
    from pulseloop.services.explain import explain
    loop = {}
    K.run(loop, "init t")
    for line in ("add agent write --task 写 --write-paths README.md",
                 'add check lines --provider tests --args command="test -s README.md"',
                 "add gate ask_me --mode human --prompt 继续吗",
                 "then write lines", "branch write --fail ask_me", "retry lines --from write --max 3"):
        assert K.run(loop, line)["ok"], (line, K.run(loop, line))
    text = "\n".join(asyncio.run(explain(loop)).data["lines"])
    assert "lines：检查" in text and "重试配额用完仍失败则本轮失败" in text
    assert "write：智能体" in text and "重试用完仍失败 → ask_me" in text  # agent 自己的失败分支还在
