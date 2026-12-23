"""设计 → 人确认 → 确定性编译 → 模型填空 → 校验 → 人回读确认。"""
from __future__ import annotations

import copy
import inspect
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from ..authoring import catalog as C, mutations as M, programs
from ..kernel.executors import label as executor_label
from ..services.explain import CONTINUE_WORDS, DEFAULT_TIMEOUT, OTHER_TIMEOUT, default_idle, duration
from . import commands, creation

AUTO_ASK_LIMIT = 2
BAD_JSON_LIMIT = 3
TEMPERATURE = 0.2
AUTO_REPLY_DESIGN = ('（自动模式，没有人回答）按描述设计，补充或假设写进 notes，'
                     '假设值标 {"value": ..., "assumed": true}，完整后 ready=true')
AUTO_REPLY_BUILD = "按 holes 的 hint 和 prefill 填写；需要改结构请 revise_spec"
EXHAUSTED_LABEL = {"failure": "整轮失败", "ask": "停下来问人"}

DESIGN_GUIDE = """形状：{"schema":"pulseloop.design/1", "goal":"目标", "verify":"验收标准",
"steps":[{"id":"write", "kind":"agent", "does":"具体任务", "on_fail":{"means":"失败含义", "back_to":"write", "max":2, "exhausted":"failure"}},
{"id":"lines", "kind":"check", "does":"验收命令", "on_fail":{"means":"不通过", "back_to":"write", "max":2, "exhausted":"failure"}}],
"stop":{"rounds":1}, "boundary":{"write":["README.md"], "network":false, "human_before":[]}, "approve_before_publish":false}。
- draft 字段闭集：schema/goal/verify/steps/stop/boundary/approve_before_publish/publish/vars。
- verify 只是说明文字，不会执行：必须有 check/judge/program 步骤真正去验证，否则 VERIFY_NOT_A_STEP。
- 每个 step 字段闭集：id/kind/does/on_fail/after/ends/program/with/timeout/idle/write。with 可写 backend/provider/model 字符串：agent 用 backend，judge 用 provider 或 backend（二选一），model 用 provider 或无工具 backend（二选一），check 用 provider；取值来自 catalog.installed 对应列表。with.effort 是推理强度 low/medium/high/max，可配目录里声明该档位的 backend 或 model provider，不写用默认。model 可用 with.web_search={"max_calls":2}，只配声明搜索能力的 provider。目录列出本机池名时，agent/judge 可写 with.pool=池名代替 backend/model/effort（只能二选一；编译时展开成候选，额度用完依次换下一个）。timeout/idle 是人话时长（2h、15m、90s）：这一步最长跑多久、多久没输出算卡死，不写用默认（agent 4h，judge/check/program 1h；idle 只对 agent 与 CLI judge 默认 15m，check/program 默认等于总时限），没有“无限”；write 只给 agent，列这一步许写的路径，须在 boundary.write 之内。禁止 backend/provider/args/prompt/task/timeout_seconds 等运行参数出现在 step；任务细节写在 does，之后只填编译器返回的 holes。当前设计契约无法表达的要求记入 notes 并说明，不能自造字段。
- 描述里点名后端或模型（如“用 claude”）必须写进 with，不能当备注。
- kinds: agent/model/program/check/judge/gate/notify；每个非 gate 步骤必须 on_fail 四项，gate 禁止 on_fail。
- max=0 不重试；exhausted=failure 整轮失败，ask 由编译器生成从失败步骤出发的人工求助边。
- 只有用户明确要求“重试耗尽后问人”才用 exhausted=ask；“还不行就停下/清理/报告失败”必须 exhausted=failure。judge 的 needs_human 已由运行时自动暂停，不等于重试耗尽要问人，不要为此设 exhausted=ask。
- program 步骤必须 program:{"node_file":"catalog 里的路径"}，不允许内联 argv。
- 默认按 steps 顺序连接；并行入口 after:[]；指定依赖 after:[{"step":"id", "when":{"field":"found", "equals":true}}]。
  when 只能 field+equals 或 field+in；on_fail.when 是重试条件。分支终点必须 ends:success/failure。
- 重试用 on_fail.back_to/max/when 表达，不要复制同一套步骤来展开有限重试。
- means/does 是说明文本，不会被编译成额外失败条件。例如“found=false 要重试”须在 on_fail.when 写 {"field":"found","equals":false}。
- 每条正常结果分支都要有实际执行的收尾；要求“没找到返回 false 和原因”就用 after 条件接到能返回该结果的步骤，仅在说明里写失败或让后续全跳过不等于返回失败结果。
- 重试耗尽后仍需输出失败结论时，重试步骤也必须有对应结果条件的收尾边。例如 found=false 触发重试，耗尽后还要由该步骤的 found=false after 条件连到返回 false/原因的步骤。exhausted=failure 只决定整轮结果，不会自动产生返回失败内容的步骤；共享的失败收尾可有多个 after 来源。
- 没找到的收尾是 failure；发布审批由 approve_before_publish=true 生成，成功路径不要提前 ends=success。
- 可选 publish:{"to":"main","fast_forward_only":true}，vars:[{"name":"task","required":true}] 或 default。
- boundary 可加 forbid_paths/forbid_commands；human_before 只填步骤 id 或 publish。write 可空表示禁写。
- stop 可加 stall:正整数、budget:{cost:非负数,minutes:非负数}。progress 只接受 builtin 规则：
  builtin:rounds N / builtin:stall N / builtin:budget / builtin:no_regress /
  builtin:improve --metric m [--min-delta d] / builtin:reached --metric m --value v；不能写自然语言。
- 任意值可包 {"value":值,"assumed":true}。补充与假设写 notes，假设注明 assumed，不得隐瞒。
"""
PROTOCOL = """## 对话协议（第一段：设计）
每轮只输出 JSON：{"draft": {...}, "notes": [{"at":"/字段路径", "text":"补充或假设"}], "say":"", "ask":"", "ready":false}。
只设计，不执行命令。draft 须过 design.schema 和 compile errors，缺项、矛盾会打回。
""" + DESIGN_GUIDE + """- ask 一轮最多两问；问了要等待回答再发 ready。ready=true 后给人确认；随后代码编译骨架。
"""
PROTOCOL_FILL = """## 对话协议（第二段：填空）
你只填写 holes，骨架由代码编译。每轮 JSON：{"say":"", "ask":"", "fills":[{"node":"id", "path":"params.task", "value":"内容"}], "done":false}。
(node,path) 必须在 holes 中，否则 HOLE_ONLY；值必须符合节点参数 schema，有 choices 时只能从 choices 选择。prefill 也须明确用 fill 确认。
所有 holes 填完并 validate 通过才允许 done=true。结构命令不可用。
运行时变化的输入用 hint 中列出的 {{vars.变量名}} 整串模板填写，不要向用户索取本次运行的具体值。
如果需要修改结构，输出 {"revise_spec":true,"say":"需要改什么"}，回设计段改完整 draft，重新请人确认并编译；可复用的填写会保留。
ask 一轮最多两问。回读由代码 verify 后展示给人，不需要你做结构对照。
"""
# design_schema 工具返回的最小示例：一个 agent 改代码、一个 check 跑验证、指定执行者、发布前人审批。
DESIGN_EXAMPLE = {
    "schema": "pulseloop.design/1", "goal": "给 calc.py 加 power(a, b) 并补测试", "verify": "python3 -m unittest",
    "steps": [
        {"id": "engineer", "kind": "agent", "does": "在 calc.py 加 power(a, b)，在 test_calc.py 补测试",
         "with": {"backend": "claude", "model": C.BACKEND_MODELS["claude"]["default_model"]},
         "on_fail": {"means": "backend 报错", "back_to": "engineer", "max": 1, "exhausted": "failure"}},
        {"id": "tests", "kind": "check", "does": "python3 -m unittest",
         "on_fail": {"means": "测试不通过", "back_to": "engineer", "max": 2, "exhausted": "ask"}}],
    "stop": {"rounds": 1},
    "boundary": {"write": ["calc.py", "test_calc.py"], "network": False, "human_before": ["publish"]},
    "approve_before_publish": True, "publish": {"to": "main"}}
REMIND = {"design": '只输出 draft/notes/say/ask/ready JSON。', "fill": '只输出 say/ask/fills/done JSON。'}
CLOSER = {"design": "输出你这一轮的 JSON 对象（draft / notes / say / ask / ready）。",
          "fill": "输出你这一轮的 JSON 对象（say / ask / fills / done）。"}


def build_prompt(catalog_text: str) -> str:
    """设计段 system：设计段目录 + 设计协议。"""
    return "## 设计段目录（目录命令不用于本创建流程）\n" + catalog_text + "\n" + PROTOCOL


def build_fill_prompt(catalog_text: str) -> str:
    """填空段 system：填空段目录 + 填空协议；不带设计稿字段表与设计对话。"""
    return "## 填空段目录\n" + catalog_text + "\n" + PROTOCOL_FILL


# with 里执行者字段的显示顺序（按键名固定，与设计稿里的书写顺序无关）；不在表里的键排在后面按名字排
WITH_ORDER = ("pool", "backend", "provider", "model", "effort")


def canonical(value: Any) -> Any:
    """确认表与令牌的输入规范化（E-07）：对象按键名排序，列表保持原顺序（步骤、notes、池成员的先后有意义）。"""
    if isinstance(value, dict):
        return {k: canonical(value[k]) for k in sorted(value)}
    return [canonical(x) for x in value] if isinstance(value, list) else value


def _with_text(key: str, value: Any) -> str:
    """确认表"谁来做"一格里的一项；联网搜索念成人话（含次数上限），其它照 k=v。"""
    if key == "web_search" and isinstance(value, Mapping):
        n = value.get("max_calls")
        return f"联网搜索（服务商托管，{'每次调用最多 ' + str(n) + ' 次' if n else '不设次数上限'}）"
    return f"{key}={value}"


def _with_items(selected: Mapping) -> list[tuple[str, Any]]:
    rank = {k: i for i, k in enumerate(WITH_ORDER)}
    return sorted(selected.items(), key=lambda kv: (rank.get(kv[0], len(WITH_ORDER)), kv[0]))


def program_limits(spec: Mapping, directory: str | Path) -> dict:
    """设计稿里每个 program.node_file 的自带时限 {timeout_seconds, idle_timeout_seconds}（与运行层读同一文件、同一严格 YAML）；
    读不到或不是对象记 None。确认表用它显示有效时限，MCP 也把它算进确认表的输入指纹（程序改了时限不是编译器的错）。"""
    out: dict = {}
    for ref in creation.program_refs(spec):
        if ref in out:
            continue
        try:
            doc = programs.load_yaml((Path(directory) / ref).read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            doc = None
        out[ref] = ({k: doc[k] for k in ("timeout_seconds", "idle_timeout_seconds") if isinstance(doc.get(k), int)}
                    if isinstance(doc, dict) else None)
    return out


def write_scope(nd: Mapping, boundary: Mapping) -> str:
    """这一步有效的可写范围，与运行层跑后核对越界的口径相同：agent 用自己的 write_paths，没写就是边界；
    check/judge 不许写；其余种类按边界。"""
    kind = nd["kind"]
    if kind in ("check", "judge"):
        return "不许写"
    own = (nd.get("params") or {}).get("write_paths") if kind == "agent" else None
    if own is not None:
        return "只许写 " + ("、".join(own) or "（空）")
    return "可写 边界内（" + ("、".join(boundary.get("write_paths") or []) or "无") + "）"


def effective_limits(nd: Mapping, program: Mapping | None) -> tuple[int | None, int | None, bool]:
    """(总时限秒, 空闲时限秒, 总时限是否来自程序定义)，与运行层 NodeContext.timeout/idle_timeout 及 program 节点
    取 min(程序定义, 节点) 的规则相同；gate 等人没有时限，node_file 程序读不到定义时两项都是 None。"""
    kind, p = nd["kind"], nd.get("params") or {}
    if kind == "gate":
        return None, None, False
    timeout = nd.get("timeout_seconds")
    if kind == "program" and "node_file" in p:
        own = (program or {}).get("timeout_seconds")
        known = [t for t in (own, timeout) if t is not None]
        if program is None or not known:
            return None, None, False
        total = min(known)
        idle = program.get("idle_timeout_seconds", nd.get("idle_timeout_seconds", total))
        return total, idle, own is not None and (timeout is None or own < timeout)
    total = timeout if timeout is not None else DEFAULT_TIMEOUT.get(kind, OTHER_TIMEOUT)
    return total, nd.get("idle_timeout_seconds", default_idle(kind, p, total)), False


def time_limits(nd: Mapping, program: Mapping | None) -> str:
    """这一步有效的总时限与空闲时限的人话（含种类默认与程序定义的值）；model/notify 不看输出，只念总时限。"""
    if nd["kind"] == "gate":
        return "等人回答，不限时"
    total, idle, from_program = effective_limits(nd, program)
    if total is None:
        return "时限按程序定义（读不到程序文件）"
    text = f"最长 {duration(total)}" + ("（来自程序定义）" if from_program else "")
    return text if nd["kind"] in ("model", "notify") else text + f"，{duration(idle)}无输出算卡死"


def render_spec(spec: Mapping, catalog: Mapping | None = None, *, loop: Mapping | None = None,
                programs_limits: Mapping | None = None) -> list[str]:
    """完整设计表；假设位置由 render_design 单列，避免表格隐藏结构决策。
    对象的键序不影响表（canonical），列表顺序照原样。最后一列是这一步有效的可写范围与时限（E-06）：
    从这份设计稿编出来的 loop（loop 不给就在这里编一次）与程序文件的自带时限（programs_limits 不给就按当前目录读）算出。"""
    def unwrap(v):
        if isinstance(v, dict):
            if set(v) == {"value", "assumed"} and v["assumed"] is True:
                return unwrap(v["value"])
            return {k: unwrap(x) for k, x in v.items()}
        return [unwrap(x) for x in v] if isinstance(v, list) else v
    def cell(v):
        return (v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)).replace("|", "\\|").replace("\n", "<br>")
    source = canonical(unwrap(spec))
    if loop is None:
        compiled = creation.compiler.compile(spec, catalog or {})
        loop = None if compiled.errors else compiled.loop
    if programs_limits is None:
        programs_limits = program_limits(spec, Path.cwd())
    nodes, bnd = (loop or {}).get("nodes") or {}, (loop or {}).get("boundary") or {}
    checks, verify = creation.compiler.verify_steps(source), str(source.get('verify') or '').strip()
    lines = [f"目标：{source.get('goal', '')}",
             f"验证：{verify or '（未写）'}" + (f"（对应步骤：{'、'.join(checks)}）" if checks
                                              else "（没有步骤，不会执行）" if verify else ""),
             "| 步骤 | 类型 | 谁来做 | 做什么 | 失败与回退 | 重试/耗尽 | 前置/条件 | 收尾 | 可写与时限 |",
             "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for step in source.get('steps', []):
        selected = step.get('with', {})
        if 'pool' in selected:   # 池：成员在配置里，设计确认表也写出来，让人看见额度用完会换谁
            members = (((catalog or {}).get('executors') or {}).get('pools') or {}).get(selected['pool'])
            who = f"池 {selected['pool']}" + (f"（{' → '.join(executor_label(m) for m in members)}）" if members else "")
        else:
            defaults = creation.compiler.executor_defaults(step['kind'], catalog or {}, selected)
            who = '；'.join([_with_text(k, v) for k, v in _with_items(selected)] +
                           [f'默认 {k}={v}' for k, v in defaults.items() if k not in selected])
        if not who:
            who = {'gate': '人', 'notify': '默认 stdout', 'program': step.get('program', {}).get('node_file', '')}.get(step['kind'], '')
        fail = step.get('on_fail')
        failure = f"{fail['means']} → {fail['back_to']}" if fail else '人拒绝即失败'
        retry = f"{fail['max']} / {EXHAUSTED_LABEL[fail['exhausted']]}" if fail else '无'
        if fail and 'when' in fail:
            failure += '；when=' + cell(fail['when'])
        if fail and fail.get('mode') == 'continue':   # redo（默认）不写，表格与改前逐字相同
            failure += '；' + CONTINUE_WORDS
        does = step['does'] + ('；' + step['program']['node_file'] if 'program' in step else '')
        nd = nodes.get(step['id'])
        limits = ('；'.join([write_scope(nd, bnd), time_limits(nd, programs_limits.get((nd.get('params') or {}).get('node_file')))])
                  if nd else '（编译未通过，看不到）')
        lines.append('| ' + ' | '.join(cell(v) for v in (step['id'], step['kind'], who, does, failure,
                     retry, step.get('after', '按顺序'), step.get('ends', '默认'), limits)) + ' |')
    for key, label in [('stop', '停止'), ('boundary', '边界'), ('vars', '变量'),
                       ('approve_before_publish', '发布前审批'), ('publish', '发布')]:
        if key in source:
            lines.append(label + '：' + cell(source[key]))
    return lines


@dataclass
class CreateOutcome:
    ok: bool
    loop: dict
    turns: int
    usage: dict
    transcript: list[dict] = field(default_factory=list)
    reason: str = ""
    prompt_tokens: dict = field(default_factory=dict)
    spec: dict = field(default_factory=dict)      # 定稿的设计稿（没定稿时是最近一份 draft）
    explain: list[str] = field(default_factory=list)
    notes: list[dict] = field(default_factory=list)
    fills: list[dict] = field(default_factory=list)


Hooks = Mapping[str, Callable[..., Any]]


async def _emit(hooks: Hooks | None, name: str, *args: Any) -> None:
    """hooks：{"turn": f(entry), "fill": f(item, errors), "say": f(text)}，同步异步都行。"""
    fn = (hooks or {}).get(name)
    if fn is not None:
        out = fn(*args)
        if inspect.isawaitable(out):
            await out


def _add_usage(total: dict, usage: Mapping | None) -> None:
    for k, v in (usage or {}).items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            total[k] = total.get(k, 0) + v
        elif k not in total:
            total[k] = v


def _tokens(usage: Mapping) -> int:
    return int(usage.get("total_tokens") or usage.get("input_tokens", 0) + usage.get("output_tokens", 0))


def render_design(spec, notes, catalog=None, *, loop=None, programs_limits=None):
    """固定确认文案；遍历所有 assumed，避免嵌套标注在人话里丢失。loop、programs_limits 见 render_spec。"""
    additions = [f"- {n['at']}：{n['text']}" for n in notes]
    def visit(value, at):
        if isinstance(value, dict):
            if set(value) == {"value", "assumed"} and value["assumed"] is True:
                additions.append(f"- {at or '/'}（assumed，默认）：" + json.dumps(value['value'], ensure_ascii=False))
                visit(value['value'], at)
            else:
                for k, v in value.items():
                    visit(v, at + '/' + str(k))
        elif isinstance(value, list):
            for i, v in enumerate(value):
                visit(v, at + '/' + str(i))
    visit(canonical(spec), '')
    return ['按描述设计了以下 loop', *render_spec(spec, catalog, loop=loop, programs_limits=programs_limits), '不严谨的地方与我的补充：',
            *(additions or ['- 无']), '认可就开始创建；要改哪里直接说']


def parse_reply(raw: Any, phase: str) -> tuple[dict | None, str]:
    if isinstance(raw, dict):
        raw = json.dumps(raw, ensure_ascii=False)
    text = str(raw).strip()
    fence = re.fullmatch(r'```(?:json)?\s*(.*?)\s*```', text, re.S)
    try:
        obj = commands.strict_json(fence.group(1) if fence else text)
    except ValueError:
        return None, '不是合法 JSON（数值必须有限）'
    if not isinstance(obj, dict):
        return None, '顶层不是 JSON 对象'
    for k in ('say', 'ask'):
        if k in obj and not isinstance(obj[k], str):
            return None, f'{k} 必须是字符串'
        obj.setdefault(k, '')
    if phase == 'design':
        if obj.get('draft') is not None and not isinstance(obj['draft'], dict):
            return None, 'draft 必须是对象'
        if not isinstance(obj.get('ready', False), bool):
            return None, 'ready 必须是 true/false'
        obj.setdefault('draft', None)
        obj.setdefault('ready', False)
        obj.setdefault('notes', [])
        if creation.check_notes(obj['notes']):
            return None, creation.check_notes(obj['notes'])[0]['message']
    else:
        if 'revise_spec' in obj and not isinstance(obj['revise_spec'], (bool, dict)):
            return None, 'revise_spec 必须是 true 或完整 draft'
        if not isinstance(obj.get('done', False), bool):
            return None, 'done 必须是 true/false'
        fills = obj.get('fills', [])
        if not isinstance(fills, list) or any(not isinstance(f, dict) or set(f) != {'node', 'path', 'value'}
            or not isinstance(f['node'], str) or not isinstance(f['path'], str) for f in fills):
            return None, 'fills 必须是 [{node, path, value}]'
        obj.setdefault('done', False)
        obj.setdefault('fills', [])
    return obj, ''


def _render(description, history, phase):
    return '\n'.join(['## 用户的描述', description.strip(), '## 对话记录',
                      *[f'【{who}】{text}' for who, text in history], CLOSER[phase]])


async def create(description: str, *, model_client: Any, catalog: dict | str,
                 answer: Callable[[str], Awaitable[str | None]] | None = None,
                 confirm: Callable[[dict], Awaitable[str | None]] | None = None,
                 max_turns: int = 40, max_tokens: int = 200_000, hooks: Hooks | None = None,
                 env: Mapping[str, str] | None = None, model: str | None = None,
                 program_dir: str | Path | None = None) -> CreateOutcome:
    """预算不变；confirm=None 显式自动模式，None 回答表示 EOF 取消。"""
    env = dict(os.environ) if env is None else dict(env)
    directory = Path(program_dir or Path.cwd())
    cat = catalog if isinstance(catalog, dict) else C.build({}, C.scan_node_files(directory))
    loop = M.init('loop')['result']
    history, fill_history, transcript = [], [], []
    usage, prompt_tokens = {}, {}
    draft, spec, notes, holes, records, explain_lines = {}, {}, [], [], [], []
    turns = bad_json = 0
    asks = {'design': 0, 'fill': 0}
    phase = 'design'
    skeleton_lines = []

    def outcome(ok, reason):
        return CreateOutcome(ok, loop, turns, usage, transcript, reason, prompt_tokens,
                             copy.deepcopy(spec or draft), list(explain_lines), copy.deepcopy(notes), copy.deepcopy(records))

    async def note(role, content):
        who = {'system': '系统', 'user': '用户'}[role]
        history.append((who, content))
        if phase == 'fill':
            fill_history.append((who, content))
        entry = {'role': role, 'turn': turns, 'content': content}
        transcript.append(entry)
        await _emit(hooks, 'turn', entry)

    async def cancelled():
        await note('system', '输入结束，取消创建。')
        return outcome(False, 'CANCELLED')

    texts = {}
    # 设计段与填空段各用自己那份目录（各 ≤2000）；字符串 catalog 当作已渲染的设计段目录，填空段按结构目录渲染。
    for part in ('design', 'fill'):
        try:
            text = catalog if isinstance(catalog, str) and part == 'design' else C.render(cat, part)
            if C.token_count(text) > C.TOKEN_LIMIT:
                raise C.CatalogBudgetError(f'{part} 段目录超过 2000 token')
        except C.CatalogBudgetError as first:
            message = f'{first}；降级为省略 installed 参数细节。'
            await _emit(hooks, 'say', message)
            await note('system', message)
            try:
                if isinstance(catalog, str) and part == 'design':
                    raise C.CatalogBudgetError('请提供结构化 catalog 以便降级')
                text = C.render(cat, part, installed_details=False)
            except C.CatalogBudgetError as exc:
                reason = f'目录超限，无法创建：{exc}'
                await _emit(hooks, 'say', reason)
                await note('system', reason)
                return outcome(False, reason)
        texts[part] = text
    system_design, system_fill = build_prompt(texts['design']), build_fill_prompt(texts['fill'])
    prompt_tokens.update(catalog=C.token_count(texts['design']), system=C.token_count(system_design),
                         fill_catalog=C.token_count(texts['fill']), fill_system=C.token_count(system_fill))

    while True:
        if turns >= max_turns:
            return outcome(False, f'超过轮数上限 {max_turns}')
        if _tokens(usage) >= max_tokens:
            return outcome(False, f'超过 token 上限 {max_tokens}')
        if phase == 'design':
            system, prompt = system_design, _render(description, history, phase)
        else:
            # 不把设计稿、设计段目录或设计对话带进填空上下文；填空段目录给参数、模板与程序契约。
            system = system_fill
            prompt = json.dumps({'holes': holes, 'explain': skeleton_lines}, ensure_ascii=False)
            prompt += '\n' + '\n'.join(f'【{who}】{text}' for who, text in fill_history) + '\n' + CLOSER['fill']
        kwargs = {'env': env, 'system': system, 'temperature': TEMPERATURE}
        if model is not None:
            kwargs['model'] = model
        try:
            result = await model_client.complete(prompt, **kwargs)
        except Exception as exc:
            return outcome(False, f'模型调用失败：{getattr(exc, "error", None) or exc}')
        turns += 1
        _add_usage(usage, result.usage)
        raw = result.content if isinstance(result.content, str) else json.dumps(result.content, ensure_ascii=False)
        entry = {'role': 'model', 'turn': turns, 'content': raw, 'usage': dict(result.usage or {})}
        transcript.append(entry)
        history.append(('你', raw))
        if phase == 'fill':
            fill_history.append(('你', raw))
        await _emit(hooks, 'turn', entry)
        msg, why = parse_reply(raw, phase)
        if msg is None:
            bad_json += 1
            if bad_json >= BAD_JSON_LIMIT:
                return outcome(False, f'连续 {BAD_JSON_LIMIT} 次输出不合协议：{why}')
            await note('system', why + '。' + REMIND[phase])
            continue
        bad_json = 0
        if msg['say'] and not (phase == 'design' and msg.get('ready') and not msg['ask']):
            await _emit(hooks, 'say', msg['say'])
        if msg['ask']:
            if msg['ask'].count('?') + msg['ask'].count('？') > 2:
                await note('system', '一轮最多问两个问题，精简后重问。')
                continue
            if answer:
                reply = await answer(msg['ask'])
                if reply is None:
                    return await cancelled()
            else:
                asks[phase] += 1
                if asks[phase] > AUTO_ASK_LIMIT:
                    return outcome(False, f'自动模式下 ask 超过上限 {AUTO_ASK_LIMIT}')
                reply = AUTO_REPLY_DESIGN if phase == 'design' else AUTO_REPLY_BUILD
            await note('user', reply)
            await note('system', '本轮未执行填写或转段，请根据回答重新发送。')
            continue
        if phase == 'design':
            if msg['draft'] is not None:
                draft, notes = copy.deepcopy(msg['draft']), copy.deepcopy(msg['notes'])
            if msg.get('fills'):
                await note('system', '设计段不执行命令或填写；先给完整 draft。')
                continue
            checked = creation.design_check(draft, cat, directory)   # 程序没进目录时说明原因（如 YAML 重复键）
            if checked.errors:
                await note('system', '设计稿未通过（还缺字段或存在矛盾）：' + json.dumps(checked.errors, ensure_ascii=False))
                continue
            if not msg['ready']:
                await note('system', '设计稿已通过检查，定稿请 ready=true。')
                continue
            lines = render_design(draft, notes, cat, loop=checked.loop, programs_limits=program_limits(draft, directory))
            await _emit(hooks, 'say', '\n'.join(lines))
            reply = await confirm({'stage': 'spec', 'spec': copy.deepcopy(draft), 'notes': copy.deepcopy(notes), 'lines': lines}) if confirm else ''
            if reply is None:
                return await cancelled()
            if reply.strip():
                await note('user', '设计稿的修正：' + reply.strip())
                continue
            spec = copy.deepcopy(draft)
            # 人确认后再次编译，骨架从未交给模型修改。
            compiled = creation.design_check(spec, cat, directory)
            if compiled.errors:
                return outcome(False, 'COMPILER_BUG: ' + json.dumps(compiled.errors, ensure_ascii=False))
            loop, holes = compiled.loop, compiled.holes
            records = creation.restore(loop, holes, records, cat)
            skeleton = await creation.explain(copy.deepcopy(loop), program_dir=directory)
            if skeleton.errors:
                return outcome(False, 'COMPILER_BUG: ' + json.dumps(skeleton.errors, ensure_ascii=False))
            skeleton_lines = skeleton.data['lines']
            phase, fill_history = 'fill', []
            await note('system', '已确认并编译，进入填空段。已保留填写：' + json.dumps(records, ensure_ascii=False))
            continue
        if msg.get('revise_spec') or msg.get('draft'):
            phase = 'design'
            explain_lines = []
            await note('system', '改结构请 revise_spec：已回设计段；给完整 draft 和 notes，重新确认后编译。')
            continue
        errors = []
        for f in msg['fills']:
            current = creation.fill(loop, holes, records, f['node'], f['path'], f['value'], cat)
            errors += current
            await _emit(hooks, 'fill', f, current)
        if errors:
            await note('system', json.dumps(errors, ensure_ascii=False))
            continue
        if not msg['done']:
            await note('system', '填写已收到；继续 fills，齐全后 done=true。')
            continue
        errors = creation.validate(loop, holes, records, directory, catalog=cat)
        if errors:
            await note('system', '还没过 validate，不能 done：' + json.dumps(errors, ensure_ascii=False))
            continue
        back = await creation.readback(spec, loop, records, cat.get("executors"), directory=directory, holes=holes, catalog=cat)
        if back['errors']:
            if back['errors'][0]['code'] == 'COMPILER_BUG':
                return outcome(False, 'COMPILER_BUG: ' + json.dumps(back['errors'], ensure_ascii=False))
            await note('system', '回读前重新校验未通过，继续填空：' + json.dumps(back['errors'], ensure_ascii=False))
            continue
        explain_lines = back['explain']
        await _emit(hooks, 'say', '填写内容与 explain 回读：\n' + '\n'.join(back['lines']))
        reply = await confirm({'stage': 'readback', **copy.deepcopy(back)}) if confirm else ''
        if reply is None:
            return await cancelled()
        if not reply.strip():
            return outcome(True, 'done')
        phase, explain_lines = 'design', []
        await note('user', '回读的修正：' + reply.strip())
        await note('system', '回到设计段：给完整 draft 和 notes，重新确认后编译。')
