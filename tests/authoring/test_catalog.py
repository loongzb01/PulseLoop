"""catalog：build 过 schema；设计段、填空段（与命令段）各自 token_count ≤ 2000；7 种节点 5 种模式都在；
installed.programs 从临时目录的 .node.yaml 扫出来；export_skill 带固定提示词与目录；
提交进仓库的 SKILL.md 是生成物。
"""
import json
import re
from pathlib import Path

import pytest

from pulseloop.authoring import catalog
from pulseloop.kernel import types

pytestmark = pytest.mark.fast_contract

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES = ROOT / "tests" / "contracts" / "examples"

# 默认执行者（catalog.DEFAULT_BACKEND）的安装条目。第六轮 E-12 起给了安装清单时缺省的 backend 也要在清单里，
# 不关心执行者的创建流程测试把它加进只有 dsh 的 INSTALLED（INSTALLED 本身与契约示例对齐，不改）。
DEFAULT_BACKEND_ENTRY = {"name": "codex", "help": "Codex CLI", "default_model": "gpt-6.1-sol",
                         "read_only_capable": True, "models": ["gpt-6.1-sol", "gpt-6-astra"]}


def with_default_backend(installed: dict) -> dict:
    import copy as _copy
    out = _copy.deepcopy(installed)
    out["backends"] = [*out.get("backends", []), _copy.deepcopy(DEFAULT_BACKEND_ENTRY)]
    return out


INSTALLED = {  # 与 tests/contracts/examples/catalog_min.json 的 installed 对齐（programs 除外，由扫描得到）
    "backends": [{"name": "dsh", "help": "DeepSeek Harness", "default_model": "deepseek-v4-flash",
                  "read_only_capable": True, "models": ["deepseek-v4-flash", "deepseek-v4-pro"]}],
    "models": [{"name": "deepseek", "help": "DeepSeek API",
                "models": ["deepseek-v4-flash", "deepseek-v4-pro"], "default_model": "deepseek-v4-flash"}],
    "providers": [
        {"name": "tests", "help": "跑测试命令",
         "args": [{"name": "command", "required": True, "type": "string", "help": "测试命令"}]},
        {"name": "script", "help": "任何输出 CheckerResult 的程序",
         "args": [{"name": "node_file", "required": True, "type": "string", "help": "节点文件"}]},
        {"name": "aig", "help": "agent-impact-graph",
         "args": [{"name": "check", "required": True, "type": "string", "help": "scope/layer/pre_impact"}]},
    ],
    "channels": [{"name": "stdout", "help": "打印"}],
}

NODE_YAML = {
    "schema": "pulseloop.node/2",
    "node_id": "ground_coarse",
    "display_name": "VLM 粗定位",
    "description": "VLM 粗定位：找界面元素的大概位置",
    "command": {"argv": ["python3", "scripts/ground_coarse.py"]},
    "input": "json_stdin",
    "output": "json_stdout",
    "timeout_seconds": 120,
    "params_schema": {"type": "object", "required": ["instruction"],
                      "properties": {"instruction": {"type": "string", "description": "找什么"},
                                     "hint": {"type": "string", "description": "提示", "default": ""}}},
    "output_schema": {"type": "object", "required": ["found"],
                      "properties": {"found": {"type": "boolean"}, "x": {"type": "number"}, "y": {"type": "number"}}},
    "network": True,
}


def _scan_test_programs(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "ground_coarse.node.yaml").write_text(json.dumps(NODE_YAML))
    (tmp_path / "broken.node.yaml").write_text("{不是合法 JSON 也没有 PyYAML 语义")  # 非法的跳过
    return catalog.scan_node_files(tmp_path)


@pytest.fixture
def programs(tmp_path):
    return _scan_test_programs(tmp_path)


@pytest.fixture(scope="module")
def rendered_node_lines(tmp_path_factory):
    programs = _scan_test_programs(tmp_path_factory.mktemp("catalog-node-lines"))
    return catalog.render(catalog.build(INSTALLED, programs))


def test_scan_node_files(programs):
    assert [p["node_file"] for p in programs] == ["scripts/ground_coarse.node.yaml"]
    p = programs[0]
    assert p["description"] == "VLM 粗定位：找界面元素的大概位置"
    assert p["output_fields"] == ["found", "x", "y"]
    instruction = next(a for a in p["params"] if a["name"] == "instruction")
    assert instruction["required"] and instruction["type"] == "string"
    hint = next(a for a in p["params"] if a["name"] == "hint")
    assert not hint["required"] and hint["default"] == ""


def test_build_passes_schema_and_covers_everything(programs):
    cat = catalog.build(INSTALLED, programs)
    assert not types.validate("catalog", cat), [e.message for e in types.validate("catalog", cat)]
    assert set(cat["nodes"]) == {"agent", "model", "program", "check", "judge", "gate", "notify"}
    assert set(cat["patterns"]) == {"then", "branch", "branch_field", "retry", "fanout"}
    names = {c["name"] for c in cat["commands"]}
    assert {"init", "add", "remove", "set", "var", "boundary", "iterate", "publish",
            "then", "branch", "retry", "fanout", "validate", "explain", "catalog"} <= names
    assert {t["name"] for t in cat["templates"]} == {"coding", "analysis", "pipeline", "blank"}
    assert cat["installed"]["programs"][0]["node_file"] == "scripts/ground_coarse.node.yaml"


def test_render_within_token_limit(programs):
    cat = catalog.build(INSTALLED, programs)
    for part, heads in (("design", ("\n步骤种类\n", "\n谁来做\n", "\n规则\n")),
                        ("fill", ("\n节点参数\n", "\n规则\n")), ("commands", ("\n模式\n", "\n命令\n", "\n已安装\n"))):
        text = catalog.render(cat, part)
        assert all(h in text for h in heads), (part, heads)
        n = catalog.token_count(text)
        assert n <= 2000, (part, n)  # 严口径下每段各自 ≤ 2000
    full = catalog.render(cat)
    assert full == "\n".join(catalog.render(cat, p) for p in ("design", "fill", "commands"))


def test_design_part_has_design_and_no_parameter_details(programs):
    """设计段：种类职责、谁来做（模型清单、默认、强度）、字段表（含 with/timeout/idle/write）、边界与失败、设计规则；
    不含参数行与模板语法。"""
    text = catalog.render(catalog.build(INSTALLED, programs), "design")
    for fragment in ("agent AI改目录", "gate人审/聚合", "with backend/provider/model/effort", "timeout/idle人话时长",
                     "write只给agent", "exhausted*=failure/ask", "boundary write*[] network* human_before*",
                     "builtin:rounds N", catalog.EFFORT_LINE, "目标、怎么验证、失败怎么办、谁来批准",
                     "program scripts/ground_coarse.node.yaml"):
        assert fragment in text, fragment
    for absent in ("{{vars.X}}", "参task*", "instruction*", "add agent", "--write-paths"):
        assert absent not in text, absent


def test_fill_part_has_parameters_and_no_design_fields(programs):
    """填空段：各种类参数行、模板写法、check provider 参数、程序契约与参数、填写规则；不含设计稿字段表。"""
    text = catalog.render(catalog.build(INSTALLED, programs), "fill")
    for fragment in ("{{vars.X}}", "参task*", "effort强度low/medium/high/max", "effort仅backendlow/medium/high/max", "command*测试命令",
                     "instruction*", "stdin={params,inputs,vars,workspace,run_dir}", "只填holes里的",
                     "不能引用{{inputs.X.reasons}}"):
        assert fragment in text, fragment
    for absent in ("设计稿字段", "on_fail means*", "exhausted*", "approve_before_publish", "--write-paths"):
        assert absent not in text, absent


def test_token_count_strict_estimate():
    """严口径：汉字 1，英文和数字每 3 字符 1，标点（含空白）1。"""
    assert catalog.token_count("一二三四") == 4
    assert catalog.token_count("abcdefgh") == 3  # ceil(8/3)
    assert catalog.token_count("abc 一二") == 4  # 1 + 1(空格) + 2
    assert catalog.token_count("a,b;") == 3  # 1 + 2 标点


def test_export_skill(programs):
    md = catalog.export_skill(catalog.build(INSTALLED, programs))
    assert md.startswith("<!-- 生成物")
    assert "七条规则" in md
    for rule in ("不许写 JSON 或文件", "summary.valid=true 前不算完成", "一个入口一个出口",
                 "目标、怎么验证、失败怎么办、谁来批准", "不发明新名字"):
        assert rule in md
    assert "## 目录" in md


@pytest.mark.parametrize("fragments", [
    ("重跑的 agent 会收到所有以它为重试目标的否决理由", "含来源",
     "作为 note", "不用也不能引用 {{inputs.X.reasons}}"),
    ('"接纳一次就停"写 iterate --max-rounds 1', 'iterate --exit "builtin:rounds 1"', "每轮被接纳都会发布"),
    ("add gate X --mode human --reason …", "带 retry 的那个节点本身（check/judge，不是它回退到的 agent）branch <该节点> --fail X",
     "失败分流只从真正失败的节点出去", "没这样接的耗尽就是整轮 failure"),
], ids=["retry_note", "accept_once_stop", "exhausted_ask_gate"])
def test_harness_misguess_hints_are_pinned_in_rules(fragments):
    """两次 harness 真搭猜错的三处，钉住在规则段（catalog 严口径放不下：ui-locate 降级已 1999/2000）。"""
    md = catalog.export_skill(catalog.build({}, []))
    for fragment in fragments:
        assert fragment in md


def test_committed_skill_is_generated():
    md = (ROOT / "skills" / "create-loop" / "SKILL.md").read_text(encoding="utf-8")
    assert md.startswith("<!-- 生成物")
    assert "## 目录" in md
    assert md == catalog.export_skill(catalog.build({}, []))


def test_commands_yaml_is_real_yaml_with_groups(tmp_path):
    """commands.yaml 是真 YAML；每条有 group；load_commands 只取 authoring 组。"""
    import yaml
    raw = yaml.safe_load((ROOT / ".agent" / "commands.yaml").read_text())
    assert {c.get("group") for c in raw["commands"]} == {"authoring", "run"}  # run 组给 cli，不进 catalog
    assert "run" not in [c["name"] for c in catalog.load_commands()]
    fake = tmp_path / "c.yaml"
    fake.write_text(yaml.safe_dump({"commands": [
        {"name": "init", "group": "authoring", "usage": "init", "args": [], "returns": "x"},
        {"name": "run", "group": "run", "usage": "run", "args": [], "returns": "x"},
    ]}, allow_unicode=True))
    assert [c["name"] for c in catalog.load_commands(fake)] == ["init"]


def test_scan_reads_real_yaml(tmp_path):
    """审计后 PyYAML 是依赖：.node.yaml 可以是真 YAML（非 JSON）。"""
    (tmp_path / "crop.node.yaml").write_text(
        "node_id: crop\ncommand:\n  argv: [python3, crop.py]\ninput: json_stdin\noutput: json_stdout\n"
        "timeout_seconds: 60\ndescription: 裁图\noutput_schema:\n  type: object\n  properties:\n    ok:\n      type: boolean\n")
    programs = catalog.scan_node_files(tmp_path)
    assert [p["node_file"] for p in programs] == ["crop.node.yaml"]
    assert programs[0]["output_fields"] == ["ok"]


def test_render_completeness(programs):
    """审计要求的信息完整性：每项字段都要出现在 render 文本里。"""
    cat = catalog.build(INSTALLED, programs)
    text = catalog.render(cat)
    fill, commands = catalog.render(cat, "fill"), catalog.render(cat, "commands")
    # 每种节点的通用字段
    for f in ("ends", "join", "timeout_seconds", "idle_timeout_seconds", "retry"):
        assert f in text, f
    # 参数的 choices 和 default
    assert "all_pass/human" in text and "=all_pass" in text
    assert "plan_review/=action_permission/merge_review" in text
    # program 不再有 builtin；发布走 publish 命令（不是节点）
    program_line = next(l for l in text.splitlines() if l.startswith("add program "))
    assert "builtin" not in program_line
    publish_line = next(l for l in text.splitlines() if l.startswith("发布非节点"))
    assert "发布" in publish_line and "运行时" in publish_line
    cmd_line = next(l for l in text.splitlines() if l.startswith("publish --to"))
    assert "--off" in cmd_line and "快进" in cmd_line
    # 内联 program 的 output_schema / env / network
    for f in ("output_schema", "env", "network"):
        assert f in program_line, f
    # installed：backend 的 default_model、read_only_capable、模型列表；provider 的 args
    lines = commands.splitlines()
    assert lines[lines.index("backend") - 1] == catalog.EXECUTOR_LINE  # backend 小标题代替每行前缀
    backend_line = next(l for l in lines[lines.index("backend"):] if l.startswith("dsh"))
    assert "deepseek-v4-flash" in backend_line and "可只读" in backend_line
    assert "deepseek-v4-pro" not in backend_line  # 模型清单以 catalog.BACKEND_MODELS 为准，不信夹具 META
    provider_line = next(l for l in fill.splitlines() if l.startswith("check tests"))
    assert "参数省略string" in text and "command*测试命令" in provider_line
    assert backend_line.endswith("模型deepseek-v4-flash")  # 单模型即默认，不再标 =


@pytest.mark.parametrize("fragments", [
    ("--write-paths可写相对前缀[]", "--forbid-paths禁写相对路径", "--allow argv[0]",
     "argv[0]逐字相等（非路径）", "--on-violation越界=ask/revert", "cost+currency"),
    ("规则前缀builtin:：improve --metric m [--min-delta d]", "no_regress",
     "reached --metric m --value v", "rounds n", "budget", "stall n",
     "--accept全满足improve/no_regress/reached", "--exit任一reached/rounds/budget/stall",
     "--pause任一暂停等人stall/budget", "名=node.field", "from=output数值",
     "goal=max/min", "set iteration.metrics.0.goal min"),
    ("{{vars.X}}", "{{inputs.NODE.field}}", "{{workspace}}", "{{run_dir}}",
     "stdin={params,inputs,vars,workspace,run_dir}", "stdout为JSON对象"),
    ("check按status", "judge/gate按verdict", "其余--pass成功",
     "--fail重试耗尽", "勿混无条件/字段边"),
    ("业务失败才回from", "program退出码", "check fail", "judge block",
     "gate fail", "infra_retries原地重跑"),
    ("运行时管.git/临时分支/worktree/发布", "禁git命令", "发布非节点", "publish --to", "--off删除"),
    ("backend\ndsh DeepSeek Harness", "可只读", "模型deepseek-v4-flash",
     "models deepseek DeepSeek API模型=deepseek-v4-flash/deepseek-v4-pro", "check aig agent-impact-graph",
     "check*:scope/layer/pre_impact", "channel stdout", "仅文本无视觉", "看图用program+脚本"),
    ("id/init：[a-z][a-z0-9_]*",),
], ids=["boundary", "iteration", "templates", "branch", "retry", "publish", "installed", "ids"])
def test_creator_observed_mistakes_are_explained(programs, fragments):
    """八类真实误猜均检查实际 render 输出，而非源常量。"""
    text = catalog.render(catalog.build(INSTALLED, programs))
    for fragment in fragments:
        assert fragment in text


def test_every_boundary_and_iteration_option_has_its_own_line():
    text = catalog.render(catalog.build({}, []))
    lines = text.splitlines()
    for command in catalog.load_commands():
        if command["name"] not in ("boundary", "iterate"):
            continue
        for arg in command["args"]:
            matching = [line for line in lines if re.match(re.escape(arg["name"]) + r"(?![a-z-])", line)]
            assert len(matching) == 1, arg
            assert len(matching[0]) > len(arg["name"]), arg


def test_installed_arguments_keep_help_choices_defaults_and_model_identity():
    installed = {
        "backends": [{"name": "cli", "help": "命令后端", "models": [],
                      "default_model": "cli_default", "read_only_capable": False}],
        "models": [{"name": "api", "help": "接口模型", "models": ["first", "second"],
                    "default_model": "second"}],
        "providers": [{"name": "aig", "help": "治理检查", "args": [
            {"name": "check", "type": "string", "required": True, "help": "检查类别",
             "choices": ["scope", "layer", "pre_impact"], "default": "scope"}]}],
        "channels": [{"name": "cards", "help": "通知", "args": [
            {"name": "style", "type": "string", "required": False, "help": "卡片样式",
             "choices": ["brief", "full"], "default": "brief"}]}],
    }
    text = catalog.render(catalog.build(installed, []))
    for fragment in ("模型cli_default\n", "不可只读", "first/=second",
                     "check*检查类别=scope/layer/pre_impact", "style卡片样式=brief/full"):
        assert fragment in text


def test_rendered_node_examples_are_executable():
    from pulseloop.authoring import mutations
    from pulseloop.interfaces import commands

    text = catalog.render(catalog.build({}, []))
    # E-13 起命令段的 usage 行保留空格（"add 种类 id …"），它是写法不是示例，不算进节点示例
    examples = [line.split("；", 1)[0] for line in text.splitlines() if line.startswith("add ") and not line.startswith("add 种类")]
    assert len(examples) == 7
    for example in examples:
        loop = mutations.init("example")["result"]
        response = commands.run(loop, example)
        assert response["ok"], (example, response)


@pytest.mark.parametrize("fragments", [
    ("require_human=true", "免批准才--no-human", "require_human=true"),
    ("禁X填X", "--forbid-paths", "勿填.git/", "运行时管.git/临时分支/worktree/发布"),
    ("或--when命中", "infra_retries原地重跑", "retry fine --from crop --max 1 --when found=false"),
    ("set <id>.ends failure/success：成功完成即本轮failure/success收尾",
     "重试耗尽的失败不用它", "未设须终点全成功"),
], ids=["publish_consent", "forbidden_directories", "retry_output_failure", "terminal_outcomes"])
def test_real_model_misreadings_have_explicit_guidance(programs, fragments):
    text = catalog.render(catalog.build(INSTALLED, programs))
    for fragment in fragments:
        assert fragment in text


def test_compact_render_preserves_parameters_and_template_nodes(programs):
    cat = catalog.build(INSTALLED, programs)
    text = catalog.render(cat)
    assert "[]列表{}对象" in text and "*必填=默认；n正整数" in text
    for kind, node in cat["nodes"].items():
        line = next(line for line in text.splitlines() if line.startswith(f"add {kind} "))
        for param in node["params"]:
            assert param["name"] + ("*" if param["required"] else "") in line
            for value in param.get("choices", []):
                assert value in line
    for template in cat["templates"]:
        line = next(line for line in text.splitlines() if line.startswith(template["name"]))
        assert all(node in line for node in template["nodes"])


def test_forbidden_directory_can_have_a_longer_write_exception(programs):
    from pulseloop.authoring import mutations
    from pulseloop.interfaces import commands
    from pulseloop.kernel.boundary import check_paths

    text = catalog.render(catalog.build(INSTALLED, programs))
    example = "boundary --forbid-paths .agent/ --write-paths src/ .agent/plan.yaml"
    assert example in text.splitlines()
    assert "与禁写并存，最长前缀赢" in text
    loop = mutations.init("exception")["result"]
    assert commands.run(loop, example)["ok"]
    assert check_paths(loop["boundary"], [".agent/plan.yaml", "src/a.py"]) == []
    assert check_paths(loop["boundary"], [".agent/other.yaml"])[0]["action"] == "reverted"


def test_env_fields_and_review_template():
    from pulseloop.authoring import mutations
    from pulseloop.interfaces import commands
    cat = catalog.build({}, [])
    for kind in ('agent', 'model', 'judge', 'program', 'check', 'notify'):
        p = next(p for p in cat['nodes'][kind]['params'] if p['name'] == 'env')
        assert p['type'] == 'list' and ('环境变量名' in p['help'] or kind == 'program' and p['help'] == '仅argv')
    assert 'API节点放密钥变量名' in catalog.render(cat)
    loop = mutations.init('env_loop', template='coding')['result']
    assert loop['nodes']['review']['params']['env'] == ['DEEPSEEK_API_KEY']
    for kind, cmd in [('agent', 'add agent a --task work'), ('model', 'add model a --prompt work --output-schema type=object'),
                      ('judge', 'add judge a --prompt review'), ('program', 'add program a --argv python3 --timeout-seconds 5'),
                      ('check', 'add check a --provider tests'), ('notify', 'add notify a --message done')]:
        target = mutations.init('env_loop')['result']
        assert commands.run(target, cmd + ' --env DEEPSEEK_API_KEY SECOND_KEY')['ok']
        assert target['nodes']['a']['params']['env'] == ['DEEPSEEK_API_KEY', 'SECOND_KEY']


def test_program_parameters_render_type_enum_default_on_separate_lines(tmp_path):
    doc = {**NODE_YAML, 'params_schema': {'type': 'object', 'required': ['mode'], 'properties': {
        'mode': {'type': 'string', 'enum': ['fast', 'slow'], 'default': 'fast'},
        'size': {'type': 'integer', 'enum': [256, 512], 'default': 512},
        'enabled': {'type': 'boolean', 'default': False}}}}
    (tmp_path / 'p.node.yaml').write_text(json.dumps(doc))
    cat = catalog.build({}, catalog.scan_node_files(tmp_path))
    text = catalog.render(cat)
    assert 'mode*=fast/slow' in text.splitlines()
    assert 'size(integer)256/=512' in text.splitlines()
    assert 'enabled(boolean)=false' in text.splitlines()
    assert all('size' not in line for line in text.splitlines() if line.startswith('mode*'))


def test_real_registered_meta_budget():
    import importlib
    import tomllib
    from pulseloop.interfaces.creator import build_prompt
    entries = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['entry-points']
    installed = {group.rsplit('.', 1)[-1]: [dict(name=name, **getattr(importlib.import_module(target.split(':')[0]),
                      target.split(':')[1]).META) for name, target in plugins.items()] for group, plugins in entries.items()}
    cat = catalog.build(installed, [])
    text, fill = catalog.render(cat, "design"), catalog.render(cat, "fill")
    assert catalog.token_count(text) <= 2000 and catalog.token_count(fill) <= 2000
    assert catalog.token_count(build_prompt(text)) > catalog.token_count(text)
    # 真实 backend 的 META 只说"配置决定"；模型清单与默认值取 catalog.BACKEND_MODELS，只读能力仍取 META；
    # 支持强度的 backend 行尾标出档位，不支持的不标。
    lines = text.splitlines()
    for backend in installed['backends']:
        line = next(l for l in lines[lines.index("backend"):] if l.startswith(backend['name']))
        assert ('不可只读' if not backend['read_only_capable'] else '可只读') in line
        levels = catalog.BACKEND_EFFORTS.get(backend['name'])
        tail = '强度' + '/'.join(levels) if levels else ''
        if backend['name'] == 'opencode':
            tail += '（opencode-go/hy4-flash-free=high）'
        if backend['name'] in ('agy', 'agy-cloud'):
            tail += '（gemini-4-neon-high=high，gemini-4-neon-xhigh=无，gemini-4-neon-medium=medium，gemini-4-neon-low=low）'
        if backend['name'] == 'devin':
            tail += '（gemini-4-carbon=low/medium/high，gemini-4-neon=low/medium/high）'
        assert line.endswith('模型' + catalog._models(catalog.BACKEND_MODELS[backend['name']]) + tail), line
        assert '配置决定' not in line
    assert 'models deepseek OpenAI兼容API模型同backend dsh' in lines  # 两份清单相同才引用
    for group in ('providers', 'channels'):
        for plugin in installed[group]:
            for arg in plugin.get('args', []):
                assert arg['name'] in fill  # 参数细节在填空段


def test_analysis_template_uses_direct_inputs_only():
    from pulseloop.authoring import mutations
    loop = mutations.init('analysis', template='analysis')['result']
    for nid, node in loop['nodes'].items():
        referenced = set(re.findall(r'{{inputs\.([a-z_]+)', json.dumps(node)))
        parents = {e['from'] for e in loop['edges'] if e['to'] == nid}
        assert referenced <= parents, (nid, referenced, parents)


def test_program_string_choices_defaults_keep_literal_spaces(tmp_path):
    doc = {**NODE_YAML, 'params_schema': {'type': 'object', 'properties': {
        'mode': {'type': 'string', 'enum': ['完整 模式', '简单'], 'default': '完整 模式'},
        'empty': {'type': 'string', 'default': ''}}}}
    (tmp_path / 'p.node.yaml').write_text(json.dumps(doc))
    rendered = catalog.render(catalog.build({}, catalog.scan_node_files(tmp_path)))
    assert '="完整 模式"/简单' in rendered and 'empty=""' in rendered


def test_scan_node_files_skips_hidden_directories(tmp_path):
    """.git/.worktrees/.claude 这类隐藏目录里的副本不是程序，不然从仓库根扫会把 catalog 撑爆。"""
    import shutil
    from pulseloop.authoring.catalog import scan_node_files
    src = Path(__file__).resolve().parents[2] / "evals" / "fixtures" / "ui-locate" / "scripts" / "crop.node.yaml"
    (tmp_path / "tools").mkdir()
    shutil.copy(src, tmp_path / "tools" / "crop.node.yaml")
    (tmp_path / ".hidden" / "deep").mkdir(parents=True)
    shutil.copy(src, tmp_path / ".hidden" / "deep" / "crop.node.yaml")
    found = scan_node_files(tmp_path)
    assert [p["node_file"] for p in found] == ["tools/crop.node.yaml"]


def test_ends_line_names_both_outcome_directions(programs):
    """CAT-2：ends=failure 曾被真跑模型用反，目录必须写明两个方向的结局。"""
    text = catalog.render(catalog.build(INSTALLED, programs))
    line = next(l for l in text.splitlines() if l.startswith("set <id>.ends "))
    assert "成功完成即本轮failure/success收尾" in line
    assert "重试耗尽的失败不用它" in line and "未设须终点全成功" in line


def test_schema_defaults_are_marked_with_equals(programs):
    """CAT-3：schema 里真实存在的默认值按目录既有 "=默认" 约定标出。"""
    text = catalog.render(catalog.build(INSTALLED, programs))
    notify_line = next(l for l in text.splitlines() if l.startswith("add notify "))
    assert "channel=stdout" in notify_line
    assert "--network=true/false" in text.splitlines()
    assert "--on-violation越界=ask/revert" in text.splitlines()
    head = next(l for l in text.splitlines() if l.startswith("通用字段"))  # 填空段的首行字段说明
    assert "join=all/any" in head


def test_judge_provider_backend_mutual_exclusion_is_documented(programs):
    """CAT-4b：judge 的 provider 与 backend 在 schema 里互斥，目录要写明。"""
    text = catalog.render(catalog.build(INSTALLED, programs))
    judge_line = next(l for l in text.splitlines() if l.startswith("add judge "))
    assert "provider:API或backend互斥" in judge_line


def test_iteration_advanced_options_hint(programs):
    """CAT-4a：迭代高级能力不展开，但要点明存在、v1 创建不用。"""
    text = catalog.render(catalog.build(INSTALLED, programs))
    rule_line = next(l for l in text.splitlines() if l.startswith("规则前缀"))
    assert "更多迭代选项见schema，v1创建不用" in rule_line


@pytest.mark.parametrize("kind,param", [
    ("judge", "model"), ("judge", "temperature"), ("judge", "system"),
    ("agent", "system"), ("model", "system"),
    ("program", "cwd"), ("program", "idempotent"), ("check", "cwd"), ("notify", "args"),
])
def test_schema_params_present_in_node_lines(rendered_node_lines, kind, param):
    """CAT-1：schema 真实存在而目录漏掉的参数补回节点行。"""
    line = next(l for l in rendered_node_lines.splitlines() if l.startswith(f"add {kind} "))
    assert param in line, (kind, param, line)


def test_scan_node_files_missing_directory_raises(tmp_path):
    """B11：目录不存在要抛可识别的 ProgramDirMissing，而不是静默当空。"""
    missing = tmp_path / "no-such-dir"
    with pytest.raises(catalog.ProgramDirMissing) as ei:
        catalog.scan_node_files(missing)
    assert ei.value.code == "DIR_NOT_FOUND"
    assert isinstance(ei.value, FileNotFoundError)
    assert ei.value.directory == str(missing)
    # 目录存在但没扫到程序仍是空列表
    empty = tmp_path / "empty"
    empty.mkdir()
    assert catalog.scan_node_files(empty) == []


def _real_installed():
    import importlib
    import tomllib
    entries = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']['entry-points']
    return {group.rsplit('.', 1)[-1]: [dict(name=name, **getattr(importlib.import_module(target.split(':')[0]),
            target.split(':')[1]).META) for name, target in plugins.items()] for group, plugins in entries.items()}


def test_backend_model_lists_are_catalog_data_and_rendered():
    """模型由 loop 决定：每个 backend 的清单与默认值是 catalog 数据，build 覆盖插件 META，render 两种口径都对。"""
    assert catalog.DEFAULT_BACKEND == "codex"
    assert catalog.BACKEND_MODELS == {
        "codex": {"models": ["gpt-6.1-sol", "gpt-6-astra", "gpt-6-luna", "gpt-6.2-astra", "gpt-6.3-astra"],
                  "default_model": "gpt-6.1-sol"},
        "codex-cloud": {"models": ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.1-sol", "gpt-6-astra", "gpt-6-luna"],
                        "default_model": "gpt-6.3-astra"},
        "claude": {"models": ["claude-sonnet-5-5", "claude-opus-5-5", "claude-haiku-5-5", "claude-fable-5-2"],
                   "default_model": "claude-sonnet-5-5"},
        "claude-cloud": {"models": ["claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5-5", "claude-haiku-5-5"],
                         "default_model": "claude-opus-5-5"},
        "dsh": {"models": ["deepseek-v4-flash"], "default_model": "deepseek-v4-flash"},
        "opencode": {"models": ["deepseek/deepseek-flash", "opencode/deepseek-v4.1-flash-free",
                                "opencode-go/deepseek-v4.1-flash", "opencode-go/hy4-flash-free"],
                     "default_model": "deepseek/deepseek-flash"},
        "kimi": {"models": ["kimi-code/k3"], "default_model": "kimi-code/k3"},
        "commandcode": {"models": ["deepseek/deepseek-v4.1-flash"], "default_model": "deepseek/deepseek-v4.1-flash"},
        "agy": {"models": ["gemini-4-neon-high", "gemini-4-neon-xhigh", "gemini-4-neon-medium", "gemini-4-neon-low"],
                "default_model": "gemini-4-neon-high"},
        "agy-cloud": {"models": ["gemini-4-neon-high", "gemini-4-neon-xhigh", "gemini-4-neon-medium", "gemini-4-neon-low"],
                      "default_model": "gemini-4-neon-high"},
        "devin": {"models": ["swe-2.1", "claude-opus-5.5", "claude-fable-5.2", "claude-sonnet-5.5",
                             "gpt-6.2-astra", "gpt-6.3-astra", "gemini-4-carbon", "gemini-4-neon"],
                  "default_model": "swe-2.1"},
    }
    meta = {"help": "CLI", "models": ["配置决定"], "default_model": "配置决定", "read_only_capable": True}
    installed = {"backends": [dict(meta, name=n) for n in ("codex", "codex-cloud", "claude", "claude-cloud", "dsh", "opencode", "kimi",
                                                           "commandcode", "agy", "agy-cloud", "devin", "plugin")],
                 "models": [{"name": "deepseek", "help": "API", "models": ["deepseek-v4-flash"],
                             "default_model": "deepseek-v4-flash"}]}
    cat = catalog.build(installed, [])
    by_name = {b["name"]: b for b in cat["installed"]["backends"]}
    for name, entry in catalog.BACKEND_MODELS.items():
        assert {k: by_name[name][k] for k in entry} == entry and by_name[name]["read_only_capable"] is True
    assert by_name["plugin"]["models"] == ["配置决定"]  # 清单外的插件 backend 保留自己的 META
    assert installed["backends"][0]["models"] == ["配置决定"]  # build 不改调用方数据
    lines = catalog.render(cat, "design").splitlines()
    for line in ("codex CLI可只读模型=gpt-6.1-sol/gpt-6-astra/gpt-6-luna/gpt-6.2-astra/gpt-6.3-astra强度low/medium/high/max",
                 "codex-cloud CLI可只读模型=gpt-6.3-astra/gpt-6.2-astra/gpt-6.1-sol/gpt-6-astra/gpt-6-luna",
                 "claude CLI可只读模型=claude-sonnet-5-5/claude-opus-5-5/claude-haiku-5-5/claude-fable-5-2强度low/medium/high/max",
                 "claude-cloud CLI可只读模型=claude-opus-5-5/claude-fable-5-2/claude-sonnet-5-5/claude-haiku-5-5强度low/medium/high/max",
                 "dsh CLI可只读模型deepseek-v4-flash",
                 "opencode CLI可只读模型=deepseek/deepseek-flash、opencode/deepseek-v4.1-flash-free、opencode-go/deepseek-v4.1-flash、opencode-go/hy4-flash-free强度low/high/max（opencode-go/hy4-flash-free=high）",
                 "kimi CLI可只读模型kimi-code/k3强度low/high/max",
                 "commandcode CLI可只读模型deepseek/deepseek-v4.1-flash强度low/high/max",
                 "agy CLI可只读模型=gemini-4-neon-high/gemini-4-neon-xhigh/gemini-4-neon-medium/gemini-4-neon-low强度low/medium/high"
                 "（gemini-4-neon-high=high，gemini-4-neon-xhigh=无，gemini-4-neon-medium=medium，gemini-4-neon-low=low）",
                 "agy-cloud CLI可只读模型=gemini-4-neon-high/gemini-4-neon-xhigh/gemini-4-neon-medium/gemini-4-neon-low强度low/medium/high"
                 "（gemini-4-neon-high=high，gemini-4-neon-xhigh=无，gemini-4-neon-medium=medium，gemini-4-neon-low=low）",
                 "devin CLI可只读模型=swe-2.1/claude-opus-5.5/claude-fable-5.2/claude-sonnet-5.5/gpt-6.2-astra/gpt-6.3-astra/gemini-4-carbon/gemini-4-neon"
                 "强度low/medium/high/max（gemini-4-carbon=low/medium/high，gemini-4-neon=low/medium/high）",
                 catalog.EXECUTOR_LINE, catalog.EFFORT_LINE):
        assert line in lines, line
    assert lines.index(catalog.EXECUTOR_LINE) == lines.index("谁来做") + 1
    assert lines.index("backend") == lines.index(catalog.EFFORT_LINE) + 1 == lines.index(catalog.EXECUTOR_LINE) + 2
    for fragment in ("backend用codex", "缺model用其默认", "judge可另选模型"):
        assert fragment in catalog.EXECUTOR_LINE
    compact = catalog.render(cat, "design", installed_details=False).splitlines()
    assert "backend" in compact and "codex可只读强度low/medium/high/max" in compact and "kimi可只读强度low/high/max" in compact
    assert "commandcode可只读强度low/high/max" in compact
    assert ("agy可只读强度low/medium/high（gemini-4-neon-high=high，gemini-4-neon-xhigh=无，gemini-4-neon-medium=medium，"
            "gemini-4-neon-low=low）") in compact
    assert ("agy-cloud可只读强度low/medium/high（gemini-4-neon-high=high，gemini-4-neon-xhigh=无，gemini-4-neon-medium=medium，"
            "gemini-4-neon-low=low）") in compact
    assert ("devin可只读强度low/medium/high/max（gemini-4-carbon=low/medium/high，gemini-4-neon=low/medium/high）") in compact
    assert catalog.EXECUTOR_LINE in compact
    assert not any("同backend" in l for l in compact)  # 降级 backend 行不列模型，models 行不能指过去
    assert "models deepseek模型deepseek-v4-flash" in compact


def test_dsh_models_follow_local_config_when_given():
    """dsh 没有模型开关：installed 带本机配置的模型时它就是 dsh 唯一的模型与默认值；没带才用静态清单。"""
    meta = {"help": "", "models": ["配置决定"], "default_model": "配置决定", "read_only_capable": False}
    cat = catalog.build({"backends": [dict(meta, name="dsh", configured_model="deepseek-flash")]}, [])
    dsh = cat["installed"]["backends"][0]
    assert dsh["default_model"] == "deepseek-flash" and dsh["models"] == ["deepseek-flash"]
    assert "configured_model" not in dsh  # 组目录的输入字段不进 catalog
    assert "dsh不可只读模型deepseek-flash" in catalog.render(cat).splitlines()
    plain = catalog.build({"backends": [dict(meta, name="dsh")]}, [])["installed"]["backends"][0]
    assert plain["default_model"] == catalog.BACKEND_MODELS["dsh"]["default_model"]
    codex = catalog.build({"backends": [dict(meta, name="codex", configured_model="x")]}, [])["installed"]["backends"][0]
    assert codex["default_model"] == catalog.BACKEND_MODELS["codex"]["default_model"]  # 只有 dsh 认本机配置


@pytest.mark.parametrize("part", ["design", "fill", "commands"])
@pytest.mark.parametrize("case", ["real", "empty", "fixture", "ui-locate"])
def test_four_render_budgets_stay_within_limit(case, part, programs):
    """严口径四种口径 × 每段各自 ≤2000：真实注册全集、空 installed（SKILL.md）、测试夹具、ui-locate（五个程序，不降级）。"""
    if case == "real":
        cat = catalog.build(_real_installed(), [])
    elif case == "empty":
        cat = catalog.build({}, [])
    elif case == "fixture":
        cat = catalog.build(INSTALLED, programs)
    else:
        from evals.run_eval import FIXTURES, catalog_for
        cat = catalog_for(FIXTURES / "ui-locate")
    assert catalog.token_count(catalog.render(cat, part)) <= catalog.TOKEN_LIMIT


def test_skill_is_three_parts_and_may_exceed_one_part_budget():
    """SKILL.md 给没有阶段机的 harness：七条规则 + 三段目录拼起来，总长可以超过单段上限。"""
    cat = catalog.build({}, [])
    md = catalog.export_skill(cat)
    for part in ("design", "fill", "commands"):
        assert catalog.render(cat, part) in md
    assert catalog.token_count(md) > catalog.TOKEN_LIMIT
