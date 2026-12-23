"""由 tools/gen_types.py 生成，不手改。

contracts/*.schema.json 的 Python 映像：闭集枚举、主要结构的 TypedDict、内嵌的 schema 原文、
以及 validate()。改 schema 后重新运行 python3 tools/gen_types.py。
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from enum import Enum
from functools import cache
from typing import Any, Literal, NotRequired, TypedDict, Union

from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from jsonschema_specifications import REGISTRY as _SPECS
from referencing import Registry, Resource

# ---- 闭集枚举 ----
class Kind(str, Enum):
    """loop.schema.json#/$defs/kind"""
    AGENT = 'agent'
    MODEL = 'model'
    PROGRAM = 'program'
    CHECK = 'check'
    JUDGE = 'judge'
    GATE = 'gate'
    NOTIFY = 'notify'

class EventType(str, Enum):
    """event.schema.json#/$defs/type"""
    RUN_STARTED = 'run_started'
    ROUND_STARTED = 'round_started'
    NODE_STARTED = 'node_started'
    EXECUTOR_SELECTED = 'executor_selected'
    NODE_PROGRESS = 'node_progress'
    NODE_FINISHED = 'node_finished'
    NODE_FAILED = 'node_failed'
    NODE_SKIPPED = 'node_skipped'
    RETRY_SCHEDULED = 'retry_scheduled'
    BOUNDARY_VIOLATION = 'boundary_violation'
    BOUNDARY_RESOLVED = 'boundary_resolved'
    PAUSED = 'paused'
    HUMAN_ACTION = 'human_action'
    RESUMED = 'resumed'
    ROUND_FINISHED = 'round_finished'
    ROUND_CANDIDATE = 'round_candidate'
    RULE_EVALUATED = 'rule_evaluated'
    PUBLISHED = 'published'
    DECISION = 'decision'
    BRANCH_CREATED = 'branch_created'
    BRANCH_PRUNED = 'branch_pruned'
    RUN_FINISHED = 'run_finished'

class PauseReason(str, Enum):
    """event.schema.json#/$defs/pause_reason"""
    PLAN_REVIEW = 'plan_review'
    ACTION_PERMISSION = 'action_permission'
    BLOCKED = 'blocked'
    MERGE_REVIEW = 'merge_review'
    SELECT_FRONTIER = 'select_frontier'
    BOUNDARY_VIOLATION = 'boundary_violation'
    BUDGET_EXCEEDED = 'budget_exceeded'
    NO_PROGRESS = 'no_progress'

class StopReason(str, Enum):
    """result.schema.json#/$defs/stop_reason"""
    GOAL_REACHED = 'goal_reached'
    BUDGET = 'budget'
    ROUNDS = 'rounds'
    NO_PROGRESS = 'no_progress'
    HUMAN = 'human'
    UNRECOVERABLE = 'unrecoverable'

class HumanAction(str, Enum):
    """event.schema.json#/$defs/human_action_kind"""
    APPROVE = 'approve'
    REJECT = 'reject'
    STOP = 'stop'
    SELECT = 'select'
    ALLOW = 'allow'
    REVERT_FILES = 'revert_files'
    REJECT_ROUND = 'reject_round'
    NOTE = 'note'
    CONTINUE = 'continue'
    RESTART = 'restart'

class CheckStatus(str, Enum):
    """checker.schema.json#/properties/status"""
    PASS = 'pass'
    WARN = 'warn'
    FAIL = 'fail'

class Severity(str, Enum):
    """checker.schema.json#/properties/findings/items/properties/severity"""
    INFO = 'info'
    WARN = 'warn'
    ERROR = 'error'

class JudgeVerdict(str, Enum):
    """result.schema.json#/$defs/out_judge/properties/verdict"""
    PASS = 'pass'
    BLOCK = 'block'
    NEEDS_HUMAN = 'needs_human'

class GateVerdict(str, Enum):
    """result.schema.json#/$defs/out_gate/properties/verdict"""
    PASS = 'pass'
    FAIL = 'fail'
    NEEDS_HUMAN = 'needs_human'

class GateBy(str, Enum):
    """result.schema.json#/$defs/out_gate/properties/by"""
    AUTO = 'auto'
    HUMAN = 'human'

class ResultStatus(str, Enum):
    """result.schema.json#/properties/status"""
    OK = 'ok'
    FAILED = 'failed'

class ErrorKind(str, Enum):
    """result.schema.json#/properties/error/properties/kind"""
    EXIT_CODE = 'exit_code'
    TIMEOUT = 'timeout'
    IDLE_TIMEOUT = 'idle_timeout'
    INVALID_OUTPUT = 'invalid_output'
    BACKEND_ERROR = 'backend_error'
    PROVIDER_ERROR = 'provider_error'
    KILLED = 'killed'
    BOUNDARY_VIOLATION = 'boundary_violation'
    INTERRUPTED = 'interrupted'
    QUOTA_EXHAUSTED = 'quota_exhausted'

class SubloopStatus(str, Enum):
    """result.schema.json#/$defs/out_loop/properties/outcome/properties/status"""
    SUCCESS = 'success'
    FAILURE = 'failure'
    STOPPED = 'stopped'
    PAUSED = 'paused'

class Decision(str, Enum):
    """event.schema.json#/$defs/p_decision/properties/action"""
    CONTINUE = 'continue'
    PAUSE = 'pause'
    STOP = 'stop'
    RESTART = 'restart'

class DecisionBy(str, Enum):
    """event.schema.json#/$defs/p_decision/properties/by"""
    BUILTIN = 'builtin'
    PROGRAM = 'program'
    JUDGE = 'judge'

class AcceptedBy(str, Enum):
    """event.schema.json#/$defs/p_round_finished/properties/accepted_by"""
    BUILTIN = 'builtin'
    PROGRAM = 'program'
    JUDGE = 'judge'
    NONE = 'none'

class RoundOutcome(str, Enum):
    """event.schema.json#/$defs/p_round_finished/properties/outcome"""
    SUCCESS = 'success'
    FAILURE = 'failure'

class RunStatus(str, Enum):
    """event.schema.json#/$defs/p_run_finished/properties/status"""
    SUCCESS = 'success'
    FAILURE = 'failure'
    STOPPED = 'stopped'

class Resolution(str, Enum):
    """event.schema.json#/$defs/p_boundary_resolved/properties/resolution"""
    ALLOW = 'allow'
    REVERT_FILES = 'revert_files'
    REJECT_ROUND = 'reject_round'

class Resolver(str, Enum):
    """event.schema.json#/$defs/p_boundary_resolved/properties/resolver"""
    HUMAN = 'human'
    JUDGE = 'judge'
    POLICY = 'policy'

class ViolationRule(str, Enum):
    """event.schema.json#/$defs/p_violation/properties/violations/items/properties/rule"""
    WRITE_PATHS = 'write_paths'
    FORBID_PATHS = 'forbid_paths'
    COMMANDS = 'commands'
    NETWORK = 'network'

class ViolationAction(str, Enum):
    """event.schema.json#/$defs/p_violation/properties/violations/items/properties/action"""
    REVERTED = 'reverted'
    FLAGGED = 'flagged'

class Join(str, Enum):
    """loop.schema.json#/$defs/node/properties/join"""
    ALL = 'all'
    ANY = 'any'

class Ends(str, Enum):
    """loop.schema.json#/$defs/node/properties/ends"""
    SUCCESS = 'success'
    FAILURE = 'failure'

class GateMode(str, Enum):
    """loop.schema.json#/$defs/params_gate/properties/mode"""
    ALL_PASS = 'all_pass'
    HUMAN = 'human'

class GateOnWarn(str, Enum):
    """loop.schema.json#/$defs/params_gate/properties/on_warn"""
    PASS = 'pass'
    FAIL = 'fail'
    NEEDS_HUMAN = 'needs_human'

class GateReason(str, Enum):
    """loop.schema.json#/$defs/params_gate/properties/reason"""
    PLAN_REVIEW = 'plan_review'
    ACTION_PERMISSION = 'action_permission'
    MERGE_REVIEW = 'merge_review'

class SelectStrategy(str, Enum):
    """loop.schema.json#/$defs/iteration/properties/select/oneOf/0"""
    BEST = 'best'
    ALL = 'all'
    ASK = 'ask'

class RestartFrom(str, Enum):
    """loop.schema.json#/$defs/iteration/properties/restart/properties/from/oneOf/0"""
    BEST = 'best'
    SEED = 'seed'

class MetricGoal(str, Enum):
    """loop.schema.json#/$defs/iteration/properties/metrics/items/properties/goal"""
    MAX = 'max'
    MIN = 'min'

class OnViolation(str, Enum):
    """loop.schema.json#/$defs/boundary/properties/on_violation"""
    ASK = 'ask'
    REVERT = 'revert'

class SkipReason(str, Enum):
    """executors.schema.json#/$defs/skip_reason"""
    NOT_LOGGED_IN = 'not_logged_in'
    COOLING_DOWN = 'cooling_down'
    WINDOW_EXHAUSTED = 'window_exhausted'
    CAPABILITY_MISMATCH = 'capability_mismatch'
    NOT_IN_ANY_SUBSCRIPTION = 'not_in_any_subscription'


# ---- 结构 ----
# design.schema.json#/$defs/design
Design = TypedDict('Design', {
    'schema': Union[Literal['pulseloop.design/1'], dict[str, Any]], 'goal': Union[str, dict[str, Any]],
    'verify': Union[str, dict[str, Any]], 'steps': Union[list[Union['DesignStep', dict[str, Any]]], dict[str, Any]],
    'stop': Union['DesignStop', dict[str, Any]], 'boundary': Union['DesignBoundary', dict[str, Any]],
    'approve_before_publish': Union[bool, dict[str, Any]],
    'publish': NotRequired[Union['DesignPublish', dict[str, Any]]],
    'vars': NotRequired[Union[list[Union['DesignVar', dict[str, Any]]], dict[str, Any]]],
})

# design.schema.json#/$defs/step
DesignStep = TypedDict('DesignStep', {
    'id': Union[str, dict[str, Any]], 'kind': Union['Kind', dict[str, Any]], 'does': Union[str, dict[str, Any]],
    'on_fail': NotRequired[Union['DesignFailure', dict[str, Any]]],
    'after': NotRequired[Union[list[Union['DesignAfter', dict[str, Any]]], dict[str, Any]]],
    'ends': NotRequired[Union['RoundOutcome', dict[str, Any]]],
    'program': NotRequired[Union['DesignProgram', dict[str, Any]]], 'with': NotRequired[dict[str, Any]],
    'timeout': NotRequired[Union[str, dict[str, Any]]], 'idle': NotRequired[Union[str, dict[str, Any]]],
    'write': NotRequired[Union[list[Union[str, dict[str, Any]]], dict[str, Any]]],
})

# design.schema.json#/$defs/on_fail
DesignFailure = TypedDict('DesignFailure', {
    'means': Union[str, dict[str, Any]], 'back_to': Union[str, dict[str, Any]], 'max': Union[int, dict[str, Any]],
    'mode': NotRequired[Union[Literal['redo', 'continue'], dict[str, Any]]],
    'exhausted': Union[Literal['failure', 'ask'], dict[str, Any]],
    'when': NotRequired[Union['DesignCondition', dict[str, Any]]],
})

# design.schema.json#/$defs/condition
DesignCondition = TypedDict('DesignCondition', {
    'field': Union[str, dict[str, Any]], 'equals': NotRequired[Union[Union[str, float, bool], dict[str, Any]]],
    'in': NotRequired[Union[list[Union[Union[str, float, bool], dict[str, Any]]], dict[str, Any]]],
})

# design.schema.json#/$defs/after
DesignAfter = TypedDict('DesignAfter', {
    'step': Union[str, dict[str, Any]], 'when': NotRequired[Union['DesignCondition', dict[str, Any]]],
})

# design.schema.json#/$defs/program
DesignProgram = TypedDict('DesignProgram', {'node_file': Union[str, dict[str, Any]]})

# design.schema.json#/$defs/stop
DesignStop = TypedDict('DesignStop', {
    'rounds': Union[int, dict[str, Any]], 'progress': NotRequired[Union[str, dict[str, Any]]],
    'stall': NotRequired[Union[int, dict[str, Any]]], 'budget': NotRequired[Union['DesignBudget', dict[str, Any]]],
})

# design.schema.json#/$defs/budget
DesignBudget = TypedDict('DesignBudget', {
    'cost': NotRequired[Union[float, dict[str, Any]]], 'minutes': NotRequired[Union[float, dict[str, Any]]],
})

# design.schema.json#/$defs/boundary
DesignBoundary = TypedDict('DesignBoundary', {
    'write': Union[list[Union[str, dict[str, Any]]], dict[str, Any]],
    'forbid_paths': NotRequired[Union[list[Union[str, dict[str, Any]]], dict[str, Any]]],
    'forbid_commands': NotRequired[Union[list[Union[str, dict[str, Any]]], dict[str, Any]]],
    'network': Union[bool, dict[str, Any]], 'on_violation': NotRequired[Union['OnViolation', dict[str, Any]]],
    'human_before': Union[list[Union[str, dict[str, Any]]], dict[str, Any]],
})

# design.schema.json#/$defs/publish
DesignPublish = TypedDict('DesignPublish', {
    'to': Union[str, dict[str, Any]], 'fast_forward_only': NotRequired[Union[bool, dict[str, Any]]],
})

# design.schema.json#/$defs/var
DesignVar = TypedDict('DesignVar', {
    'name': Union[str, dict[str, Any]], 'default': NotRequired[Union[Union[str, float, bool], dict[str, Any]]],
    'required': NotRequired[Union[bool, dict[str, Any]]],
})

# loop.schema.json#：一个 loop 的完整定义：节点、边、迭代、边界
Loop = TypedDict('Loop', {
    'schema': Literal['pulseloop.loop/2'], 'name': str, 'title': NotRequired[str], 'description': NotRequired[str],
    'template': NotRequired[str], 'vars': NotRequired[dict[str, 'VarDecl']], 'nodes': dict[str, 'Node'],
    'edges': list['Edge'], 'iteration': NotRequired['Iteration'], 'publish': NotRequired['Publish'],
    'boundary': NotRequired['Boundary'],
})

# loop.schema.json#/properties/vars/additionalProperties
VarDecl = TypedDict('VarDecl', {
    'description': NotRequired[str], 'required': NotRequired[bool], 'default': NotRequired[Union[str, float, bool]],
})

# loop.schema.json#/$defs/node
Node = TypedDict('Node', {
    'kind': 'Kind', 'title': NotRequired[str], 'timeout_seconds': NotRequired[int],
    'idle_timeout_seconds': NotRequired[int], 'infra_retries': NotRequired[int], 'retry': NotRequired['Retry'],
    'join': NotRequired['Join'], 'ends': NotRequired['Ends'], 'params': NotRequired[dict[str, Any]],
})

# loop.schema.json#/$defs/node/properties/retry：业务判决失败时回到 from 重跑，最多 max 次：check status=fail、judge verdict=block、gate verdict=fail、program 等业务退出码，或 when 给出的输出条件命中
Retry = TypedDict('Retry', {
    'from': str, 'max': int, 'when': NotRequired['Condition'], 'mode': NotRequired[Literal['redo', 'continue']],
})

# loop.schema.json#/$defs/params_agent
ParamsAgent = TypedDict('ParamsAgent', {
    'task': str, 'backend': NotRequired[str], 'model': NotRequired[str], 'system': NotRequired[str],
    'session_from': NotRequired[str], 'write_paths': NotRequired[list[str]], 'env': NotRequired[list[str]],
    'effort': NotRequired[Literal['low', 'medium', 'high', 'max']], 'executors': NotRequired[list['Executor']],
    'pool': NotRequired[str],
})

# loop.schema.json#/$defs/params_model
ParamsModel = TypedDict('ParamsModel', {
    'prompt': str, 'output_schema': dict[str, Any], 'provider': NotRequired[str], 'backend': NotRequired[str],
    'effort': NotRequired[Literal['low', 'medium', 'high', 'max']], 'web_search': NotRequired[dict[str, Any]],
    'model': NotRequired[str], 'temperature': NotRequired[float], 'system': NotRequired[str],
    'env': NotRequired[list[str]],
})

# loop.schema.json#/$defs/params_program/oneOf/0
ParamsProgramNodeFile = TypedDict('ParamsProgramNodeFile', {
    'node_file': str, 'args': NotRequired[dict[str, Any]], 'idempotent': NotRequired[bool],
})

# loop.schema.json#/$defs/params_program/oneOf/1
ParamsProgramArgv = TypedDict('ParamsProgramArgv', {
    'argv': list[str], 'cwd': NotRequired[str], 'args': NotRequired[dict[str, Any]],
    'output_schema': NotRequired[dict[str, Any]], 'env': NotRequired[list[str]], 'network': NotRequired[bool],
    'idempotent': NotRequired[bool],
})

# loop.schema.json#/properties/publish：发布不是节点
Publish = TypedDict('Publish', {'to': str, 'fast_forward_only': NotRequired[bool], 'require_human': NotRequired[bool]})

# event.schema.json#/$defs/p_published：被接纳的轮发布到目标分支
PublishedPayload = TypedDict('PublishedPayload', {'to': str, 'source': str, 'commit': str, 'previous': str})

# loop.schema.json#/$defs/params_check
ParamsCheck = TypedDict('ParamsCheck', {
    'provider': str, 'args': NotRequired[dict[str, Any]], 'cwd': NotRequired[str], 'env': NotRequired[list[str]],
})

# loop.schema.json#/$defs/params_judge：provider（API 型）与 backend（CLI 型）二选一，都不填用配置里的默认 provider
ParamsJudge = TypedDict('ParamsJudge', {
    'prompt': str, 'provider': NotRequired[str], 'model': NotRequired[str], 'temperature': NotRequired[float],
    'system': NotRequired[str], 'env': NotRequired[list[str]], 'backend': NotRequired[str],
    'effort': NotRequired[Literal['low', 'medium', 'high', 'max']], 'executors': NotRequired[list['Executor']],
    'pool': NotRequired[str],
})

# loop.schema.json#/$defs/params_gate
ParamsGate = TypedDict('ParamsGate', {
    'mode': NotRequired['GateMode'], 'on_warn': NotRequired['GateOnWarn'], 'reason': NotRequired['GateReason'],
    'prompt': NotRequired[str],
})

# loop.schema.json#/$defs/params_notify
ParamsNotify = TypedDict('ParamsNotify', {
    'channel': NotRequired[str], 'message': str, 'args': NotRequired[dict[str, Any]], 'env': NotRequired[list[str]],
})

# loop.schema.json#/$defs/edge
Edge = TypedDict('Edge', {'from': str, 'to': str, 'when': NotRequired['Condition']})

# loop.schema.json#/$defs/condition/oneOf/0
ConditionEquals = TypedDict('ConditionEquals', {'field': str, 'equals': Union[str, float, bool]})

# loop.schema.json#/$defs/condition/oneOf/1
ConditionIn = TypedDict('ConditionIn', {'field': str, 'in': list[Union[str, float, bool]]})

# loop.schema.json#/$defs/condition/oneOf/2
ConditionElse = TypedDict('ConditionElse', {'else': Literal[True]})

# loop.schema.json#/$defs/condition/oneOf/3
ConditionOnFailure = TypedDict('ConditionOnFailure', {'on_failure': Literal[True]})

# loop.schema.json#/$defs/rule/oneOf/1
RuleProgram = TypedDict('RuleProgram', {'program': 'UserProgram'})

# loop.schema.json#/$defs/rule/oneOf/2
RuleJudge = TypedDict('RuleJudge', {'judge': str})

# loop.schema.json#/$defs/iteration：每轮结束后的判定顺序固定：先 accept（本轮收不收），再 exit（任一满足即 stop），再 pause（任一满足即暂停），再 restart.when（任一满足即 restart），再 decide（有则调用，其返回可为四动作之一），都没有则 continue
Iteration = TypedDict('Iteration', {
    'max_rounds': NotRequired[int], 'metrics': NotRequired[list['Metric']],
    'accept': NotRequired[Union['Rule', list['Rule']]], 'exit': NotRequired[list['Rule']],
    'pause': NotRequired[list['Rule']], 'decide': NotRequired['UserProgram'],
    'select': NotRequired[Union['SelectStrategy', 'SelectTop', 'SelectIds']], 'review_every': NotRequired[int],
    'prune': NotRequired['Prune'], 'restart': NotRequired['Restart'], 'reentry': NotRequired['Reentry'],
})

# loop.schema.json#/$defs/iteration/properties/metrics/items
Metric = TypedDict('Metric', {'name': str, 'from': str, 'goal': NotRequired['MetricGoal']})

# loop.schema.json#/$defs/iteration/properties/select/oneOf/1
SelectTop = TypedDict('SelectTop', {'top': int})

# loop.schema.json#/$defs/iteration/properties/select/oneOf/2
SelectIds = TypedDict('SelectIds', {'ids': list[str]})

# loop.schema.json#/$defs/iteration/properties/prune
Prune = TypedDict('Prune', {'stall': NotRequired[int]})

# loop.schema.json#/$defs/iteration/properties/restart：restart 动作的起点策略
Restart = TypedDict('Restart', {
    'from': NotRequired[Union['RestartFrom', 'RestartProgram']], 'when': NotRequired[list['Rule']],
})

# loop.schema.json#/$defs/iteration/properties/restart/properties/from/oneOf/1
RestartProgram = TypedDict('RestartProgram', {'program': 'UserProgram'})

# loop.schema.json#/$defs/iteration/properties/reentry：pause 后重新进入的前置条件
Reentry = TypedDict('Reentry', {'precondition': NotRequired[str]})

# loop.schema.json#/$defs/boundary
Boundary = TypedDict('Boundary', {
    'write_paths': NotRequired[list[str]], 'forbid_paths': NotRequired[list[str]], 'commands': NotRequired['Commands'],
    'network': NotRequired[bool], 'budget': NotRequired['Budget'], 'human_required_before': NotRequired[list[str]],
    'on_violation': NotRequired['OnViolation'],
})

# loop.schema.json#/$defs/boundary/properties/commands：program 的 argv 由内核在跑前核对
Commands = TypedDict('Commands', {'allow': NotRequired[list[str]], 'forbid': NotRequired[list[str]]})

# loop.schema.json#/$defs/boundary/properties/budget
Budget = TypedDict('Budget', {
    'cost': NotRequired[float], 'currency': NotRequired[str], 'minutes': NotRequired[float], 'rounds': NotRequired[int],
    'tokens': NotRequired[int],
})

# loop.schema.json#/$defs/user_program/oneOf/0
UserProgramNodeFile = TypedDict('UserProgramNodeFile', {'node_file': str, 'args': NotRequired[dict[str, Any]]})

# loop.schema.json#/$defs/user_program/oneOf/1
UserProgramArgv = TypedDict('UserProgramArgv', {
    'argv': list[str], 'cwd': NotRequired[str], 'args': NotRequired[dict[str, Any]], 'timeout_seconds': int,
    'env': NotRequired[list[str]],
})

# node.schema.json#：客制化程序节点的 .node.yaml
ProgramNode = TypedDict('ProgramNode', {
    'schema': NotRequired[Literal['pulseloop.node/2']], 'node_id': str, 'display_name': NotRequired[str],
    'description': NotRequired[str], 'command': 'NodeCommand', 'input': Literal['json_stdin'],
    'output': Literal['json_stdout'], 'timeout_seconds': int, 'idle_timeout_seconds': NotRequired[int],
    'params_schema': NotRequired[dict[str, Any]], 'output_schema': dict[str, Any], 'env': NotRequired[list[str]],
    'network': NotRequired[bool],
})

# node.schema.json#/properties/command
NodeCommand = TypedDict('NodeCommand', {'argv': list[str], 'cwd': NotRequired[str]})

# event.schema.json#：运行事件
Event = TypedDict('Event', {
    'schema': Literal['pulseloop.event/2'], 'id': str, 'seq': int, 'ts': str, 'run_id': str, 'type': 'EventType',
    'round': int, 'branch': str, 'node': NotRequired[str], 'attempt': NotRequired[int], 'because': str,
    'payload': dict[str, Any],
})

# event.schema.json#/$defs/p_empty
EmptyPayload = TypedDict('EmptyPayload', {})

# event.schema.json#/$defs/p_run_started
RunStartedPayload = TypedDict('RunStartedPayload', {
    'loop_name': str, 'loop_digest': str, 'vars': dict[str, Any], 'workspace': str, 'baseline_commit': str,
    'resumed_from_seq': NotRequired[int],
})

# event.schema.json#/$defs/p_round_started
RoundStartedPayload = TypedDict('RoundStartedPayload', {
    'base_commit': str, 'base_tree': str, 'parent_round': NotRequired[int],
})

# event.schema.json#/$defs/p_node_started
NodeStartedPayload = TypedDict('NodeStartedPayload', {
    'input_digest': str, 'session_id': NotRequired[str], 'tree_before': NotRequired[str],
})

# event.schema.json#/$defs/p_node_progress
NodeProgressPayload = TypedDict('NodeProgressPayload', {
    'usage': NotRequired['Usage'], 'note': NotRequired[str], 'session_id': NotRequired[str], 'lines': NotRequired[int],
    'bytes': NotRequired[int],
})

# event.schema.json#/$defs/p_node_result：外层 node/attempt 必须等于 result.node/attempt，reducer 必检
NodeResultPayload = TypedDict('NodeResultPayload', {'result': 'NodeResult', 'charge_id': NotRequired[str]})

# event.schema.json#/$defs/p_retry：业务重试：外层 node = retry.from 目标；基础设施重试：外层 node = trigger = 失败节点自身；换执行者重跑（switch=true）：外层 node = trigger = 失败节点自身
RetryPayload = TypedDict('RetryPayload', {
    'next_attempt': int, 'remaining': int, 'note': NotRequired[str], 'trigger': str, 'restored_tree': NotRequired[str],
    'restored_paths': NotRequired[list[str]], 'kept_writers': NotRequired[list[str]],
    'switch': NotRequired[Literal[True]],
})

# event.schema.json#/$defs/p_violation
ViolationPayload = TypedDict('ViolationPayload', {'diff_digest': str, 'violations': list['ViolationItem']})

# event.schema.json#/$defs/p_violation/properties/violations/items
ViolationItem = TypedDict('ViolationItem', {
    'rule': 'ViolationRule', 'path': NotRequired[str], 'command': NotRequired[str], 'action': 'ViolationAction',
})

# event.schema.json#/$defs/p_paused：暂停
PausedPayload = TypedDict('PausedPayload', {
    'reason': 'PauseReason', 'prompt': str, 'options': list['PauseOption'], 'frontier': NotRequired[list[str]],
    'no_executor': NotRequired[Literal[True]], 'earliest_recovery': NotRequired[str], 'after_seq': int,
})

# event.schema.json#/$defs/p_paused/properties/options/items
PauseOption = TypedDict('PauseOption', {'key': str, 'label': str, 'action': 'HumanAction'})

# event.schema.json#/$defs/p_human
HumanActionPayload = TypedDict('HumanActionPayload', {
    'pause_seq': NotRequired[int], 'action': 'HumanAction', 'by': str, 'via': NotRequired[str],
    'note': NotRequired[str], 'selection': NotRequired[list[str]], 'restart_from': NotRequired[str], 'after_seq': int,
})

# event.schema.json#/$defs/p_resumed
ResumedPayload = TypedDict('ResumedPayload', {'pause_seq': int})

# event.schema.json#/$defs/p_round_finished
RoundFinishedPayload = TypedDict('RoundFinishedPayload', {
    'outcome': 'RoundOutcome', 'tree': str, 'commit': NotRequired[str], 'metrics': NotRequired[dict[str, float]],
    'accepted': bool, 'accepted_by': 'AcceptedBy', 'ended_by': NotRequired[str],
})

# event.schema.json#/$defs/p_decision
DecisionPayload = TypedDict('DecisionPayload', {
    'action': 'Decision', 'by': 'DecisionBy', 'rule': NotRequired[str], 'stop_reason': NotRequired['StopReason'],
    'restart_from': NotRequired[str], 'pause_reason': NotRequired['PauseReason'],
})

# event.schema.json#/$defs/p_branch_created
BranchCreatedPayload = TypedDict('BranchCreatedPayload', {
    'from_branch': str, 'from_round': NotRequired[int], 'commit': str,
})

# event.schema.json#/$defs/p_run_finished
RunFinishedPayload = TypedDict('RunFinishedPayload', {
    'status': 'RunStatus', 'stop_reason': 'StopReason', 'outcome': NotRequired[dict[str, Any]], 'totals': 'RunTotals',
    'reason': NotRequired[str],
})

# event.schema.json#/$defs/p_run_finished/properties/totals
RunTotals = TypedDict('RunTotals', {
    'rounds': int, 'usage': 'Usage', 'per_branch': NotRequired[dict[str, 'Usage']],
    'costs': NotRequired[dict[str, float]],
})

# event.schema.json#/$defs/p_boundary_resolved：boundary_violation 的裁决
BoundaryResolvedPayload = TypedDict('BoundaryResolvedPayload', {
    'pause_seq': NotRequired[int], 'resolver': 'Resolver', 'resolution': 'Resolution', 'reasons': list[str],
    'reverted': NotRequired[list[str]], 'violation_seq': int,
})

# result.schema.json#：一个节点一次尝试的结果
NodeResult = TypedDict('NodeResult', {
    'schema': NotRequired[Literal['pulseloop.result/2']], 'node': str,
    'kind': Literal['agent', 'model', 'program', 'check', 'judge', 'gate', 'notify', 'loop'], 'attempt': int,
    'status': 'ResultStatus', 'started_at': str, 'finished_at': str, 'input_digest': str,
    'output_digest': NotRequired[str], 'output': NotRequired[dict[str, Any]], 'error': NotRequired['ResultError'],
    'call': NotRequired['ModelCall'], 'usage': NotRequired['Usage'], 'workspace': NotRequired['WorkspaceTrees'],
    'artifacts': NotRequired[list[str]],
})

# result.schema.json#/properties/error
ResultError = TypedDict('ResultError', {
    'kind': 'ErrorKind', 'message': str, 'exit_code': NotRequired[int], 'stderr_digest': NotRequired[str],
    'reset_at': NotRequired[str], 'retry_after_seconds': NotRequired[int],
})

# result.schema.json#/properties/call：agent、model、judge 必有，成功失败都记：调用发起前就能确定 provider/model/prompt_digest，失败也要留下
ModelCall = TypedDict('ModelCall', {
    'provider': str, 'model': str, 'temperature': Union[float, None], 'prompt_digest': str,
    'system_digest': NotRequired[str], 'effort': NotRequired[Literal['low', 'medium', 'high', 'max', 'default']],
    'web_search': NotRequired[dict[str, Any]],
})

# result.schema.json#/$defs/usage：backend 报多少记多少
Usage = TypedDict('Usage', {
    'input_tokens': NotRequired[int], 'output_tokens': NotRequired[int], 'cache_read_tokens': NotRequired[int],
    'cache_write_tokens': NotRequired[int], 'total_tokens': NotRequired[int], 'seconds': NotRequired[float],
    'cost': NotRequired[float], 'currency': NotRequired[str],
})

# result.schema.json#/properties/workspace：会写工作区的节点（agent、program）跑完后内核记录的树
WorkspaceTrees = TypedDict('WorkspaceTrees', {
    'tree_before': str, 'tree_after': str, 'changed_files': NotRequired[list[str]],
})

# result.schema.json#/$defs/out_agent
AgentOutput = TypedDict('AgentOutput', {
    'summary': str, 'changed_files': list[str], 'session_id': str, 'remote_ref': NotRequired[dict[str, Any]],
})

# result.schema.json#/$defs/out_judge
JudgeOutput = TypedDict('JudgeOutput', {
    'verdict': 'JudgeVerdict', 'reasons': list[str], 'decision': NotRequired['JudgeDecision'],
})

# result.schema.json#/$defs/out_judge/properties/decision：作为 iteration 判定者时才有
JudgeDecision = TypedDict('JudgeDecision', {'accept': bool, 'exit': bool, 'reason': str})

# result.schema.json#/$defs/out_gate
GateOutput = TypedDict('GateOutput', {
    'verdict': 'GateVerdict', 'by': 'GateBy', 'decided_by': NotRequired[str], 'note': NotRequired[str],
})

# result.schema.json#/$defs/out_notify
NotifyOutput = TypedDict('NotifyOutput', {'delivered': bool, 'channel': str, 'message_id': NotRequired[str]})

# result.schema.json#/$defs/out_loop
LoopOutput = TypedDict('LoopOutput', {'outcome': 'SubloopOutcome'})

# result.schema.json#/$defs/out_loop/properties/outcome
SubloopOutcome = TypedDict('SubloopOutcome', {
    'status': 'SubloopStatus', 'run_id': str, 'output': NotRequired[dict[str, Any]],
    'stop_reason': NotRequired['StopReason'],
})

# checker.schema.json#：check 节点的固定输出，也是任何 provider 和 script 程序必须吐出的形状
CheckerResult = TypedDict('CheckerResult', {
    'schema': NotRequired[Literal['pulseloop.checker/2']], 'status': 'CheckStatus', 'summary': NotRequired[str],
    'findings': list['Finding'], 'data': NotRequired[dict[str, Any]], 'checker': NotRequired['CheckerInfo'],
})

# checker.schema.json#/properties/findings/items
Finding = TypedDict('Finding', {
    'severity': 'Severity', 'message': str, 'code': NotRequired[str], 'path': NotRequired[str],
    'line': NotRequired[int], 'data': NotRequired[dict[str, Any]],
})

# checker.schema.json#/properties/checker
CheckerInfo = TypedDict('CheckerInfo', {'name': NotRequired[str], 'version': NotRequired[str]})

# catalog.schema.json#：给模型看的目录，由 authoring/catalog.py 生成，不手写
Catalog = TypedDict('Catalog', {
    'schema': Literal['pulseloop.catalog/2'], 'pulseloop_version': str, 'generated_at': NotRequired[str],
    'nodes': 'CatalogNodes', 'patterns': 'CatalogPatterns', 'commands': list['CatalogCommand'],
    'templates': list['CatalogTemplate'], 'installed': 'CatalogInstalled', 'executors': NotRequired[dict[str, Any]],
    'skipped': NotRequired[list[str]],
})

# catalog.schema.json#/properties/nodes：按 kind 索引，7 种各恰好一条
CatalogNodes = TypedDict('CatalogNodes', {
    'agent': 'CatalogNode', 'model': 'CatalogNode', 'program': dict[str, Any], 'check': 'CatalogNode',
    'judge': 'CatalogNode', 'gate': 'CatalogNode', 'notify': 'CatalogNode',
})

# catalog.schema.json#/properties/nodes/properties/agent
CatalogNode = TypedDict('CatalogNode', {'question': str, 'output': str, 'params': list['CatalogParam'], 'example': str})

# catalog.schema.json#/properties/nodes/properties/agent/properties/params/items
CatalogParam = TypedDict('CatalogParam', {
    'name': str, 'required': bool, 'type': str, 'help': str, 'default': NotRequired[Any],
    'choices': NotRequired[list[str]],
})

# catalog.schema.json#/properties/patterns
CatalogPatterns = TypedDict('CatalogPatterns', {
    'then': 'CatalogPattern', 'branch': 'CatalogPattern', 'branch_field': 'CatalogPattern', 'retry': 'CatalogPattern',
    'fanout': 'CatalogPattern',
})

# catalog.schema.json#/properties/patterns/properties/then
CatalogPattern = TypedDict('CatalogPattern', {'usage': str, 'meaning': str})

# catalog.schema.json#/properties/commands/items
CatalogCommand = TypedDict('CatalogCommand', {'name': str, 'usage': str, 'help': str})

# catalog.schema.json#/properties/templates/items
CatalogTemplate = TypedDict('CatalogTemplate', {'name': str, 'summary': str, 'nodes': NotRequired[list[str]]})

# catalog.schema.json#/properties/installed：本机已注册的 entry point 和当前目录里的客制化程序，模型只能从这里选
CatalogInstalled = TypedDict('CatalogInstalled', {
    'backends': list['InstalledBackend'], 'models': list['InstalledModels'], 'providers': list['InstalledProvider'],
    'channels': list['InstalledChannel'], 'programs': list['InstalledProgram'],
})

# catalog.schema.json#/properties/installed/properties/backends/items
InstalledBackend = TypedDict('InstalledBackend', {
    'name': str, 'help': str, 'default_model': str, 'read_only_capable': bool, 'no_tools_capable': NotRequired[bool],
    'models': NotRequired[list[str]],
})

# catalog.schema.json#/properties/installed/properties/models/items
InstalledModels = TypedDict('InstalledModels', {
    'name': str, 'help': str, 'models': list[str], 'default_model': str,
    'efforts': NotRequired[list[Literal['low', 'medium', 'high', 'max']]], 'web_search': NotRequired[bool],
})

# catalog.schema.json#/properties/installed/properties/providers/items
InstalledProvider = TypedDict('InstalledProvider', {'name': str, 'help': str, 'args': list['CatalogParam']})

# catalog.schema.json#/properties/installed/properties/channels/items
InstalledChannel = TypedDict('InstalledChannel', {'name': str, 'help': str, 'args': NotRequired[list['CatalogParam']]})

# catalog.schema.json#/properties/installed/properties/programs/items
InstalledProgram = TypedDict('InstalledProgram', {
    'node_file': str, 'description': str, 'params': list['CatalogParam'], 'output_fields': list[str],
    'params_schema': NotRequired[dict[str, Any]],
})

# catalog.schema.json#/$defs/response：每条 authoring 命令的返回
CommandResponse = TypedDict('CommandResponse', {
    'ok': bool, 'result': Any, 'errors': list['ResponseError'], 'next': list['NextStep'],
    'summary': NotRequired['ResponseSummary'],
})

# catalog.schema.json#/$defs/response/properties/errors/items
ResponseError = TypedDict('ResponseError', {
    'code': str, 'message': str, 'at': str, 'fix': str, 'hint': NotRequired[str],
})

# catalog.schema.json#/$defs/response/properties/next/items
NextStep = TypedDict('NextStep', {'command': str, 'why': NotRequired[str]})

# catalog.schema.json#/$defs/response/properties/summary：每步后的全量校验摘要
ResponseSummary = TypedDict('ResponseSummary', {
    'nodes': int, 'edges': int, 'valid': bool, 'unreachable': NotRequired[list[str]],
})

# executors.schema.json#：执行者调度器的本机配置（~/.pulseloop/executors.json，schema=pulseloop.executors/1）：额度源 subscriptions 与执行者池 pools
ExecutorsConfig = TypedDict('ExecutorsConfig', {
    'schema': Literal['pulseloop.executors/1'], 'note': NotRequired[str], 'subscriptions': dict[str, 'Subscription'],
    'pools': NotRequired[dict[str, list['Executor']]],
})

# executors.schema.json#/$defs/executor：执行者：能执行一个 agent/judge 步骤的 backend + model（+ 推理强度）
Executor = TypedDict('Executor', {
    'backend': str, 'model': str, 'effort': NotRequired[Literal['low', 'medium', 'high', 'max']],
})

# executors.schema.json#/$defs/subscription
Subscription = TypedDict('Subscription', {
    'backend': str, 'models': list[str], 'limits': NotRequired[list['QuotaLimit']], 'cooldown': NotRequired[str],
    'note': NotRequired[str], 'cooldown_scope': NotRequired[Literal['subscription', 'model']],
    'probe': NotRequired[dict[str, Any]],
})

# executors.schema.json#/$defs/limit：一条窗口上限：滑动窗口内（now - window < at <= now）按 unit 累计的消耗达到 max 就算用完
QuotaLimit = TypedDict('QuotaLimit', {
    'window': str, 'unit': Literal['usd', 'credits', 'calls', 'tokens'], 'max': float,
})

# executors.schema.json#/$defs/skipped：一个被跳过的候选
SkippedExecutor = TypedDict('SkippedExecutor', {
    'executor': 'Executor', 'subscription': NotRequired[str], 'reason': 'SkipReason', 'detail': str,
})

# executors.schema.json#/$defs/ledger_usage：一次调用的消耗
LedgerUsage = TypedDict('LedgerUsage', {
    'cost': NotRequired[float], 'currency': NotRequired[str], 'tokens': NotRequired[int], 'credits': NotRequired[float],
})

# executors.schema.json#/$defs/ledger_charge：一次调用的记账
LedgerCharge = TypedDict('LedgerCharge', {
    'schema': Literal['pulseloop.ledger/1'], 'kind': Literal['charge'], 'at': str, 'subscription': str,
    'executor': 'Executor', 'usage': 'LedgerUsage', 'calls': int, 'run_id': NotRequired[str], 'node': NotRequired[str],
    'branch': NotRequired[str], 'round': NotRequired[int], 'attempt': NotRequired[int], 'charge_id': NotRequired[str],
})

# executors.schema.json#/$defs/ledger_exhausted：后端报额度用完或限流
LedgerExhausted = TypedDict('LedgerExhausted', {
    'schema': Literal['pulseloop.ledger/1'], 'kind': Literal['exhausted'], 'at': str, 'subscription': str,
    'executor': 'Executor', 'reset_at': NotRequired[str], 'retry_after_seconds': NotRequired[int],
    'message_digest': str,
})

# executors.schema.json#/$defs/ledger_login：一次登录检查的结果
LedgerLogin = TypedDict('LedgerLogin', {
    'schema': Literal['pulseloop.ledger/1'], 'kind': Literal['login'], 'at': str, 'subscription': str, 'ok': bool,
    'message': NotRequired[str],
})

# executors.schema.json#/$defs/ledger_reset：人手动清冷却：清掉严格早于它的 exhausted
LedgerReset = TypedDict('LedgerReset', {
    'schema': Literal['pulseloop.ledger/1'], 'kind': Literal['reset'], 'at': str, 'subscription': str, 'by': str,
})

# executors.schema.json#/$defs/ledger_snapshot：一次额度探测的快照（source=usage_probe：后端的 quota_status，目前只有 commandcode 的 /usage 浮层，本地处理、不调模型）
LedgerSnapshot = TypedDict('LedgerSnapshot', {
    'schema': Literal['pulseloop.ledger/1'], 'kind': Literal['snapshot'], 'at': str, 'subscription': str,
    'source': Literal['usage_probe'], 'windows': list['LedgerSnapshotWindow'], 'credits_used_pct': NotRequired[float],
    'requests_this_period': NotRequired[int],
})

# executors.schema.json#/$defs/ledger_snapshot/properties/windows/items
LedgerSnapshotWindow = TypedDict('LedgerSnapshotWindow', {
    'window': Literal['5h', '7d', '1d'], 'used_pct': float, 'resets_at': NotRequired[str],
})

# event.schema.json#/$defs/p_executor_selected：执行者调度器为 node 的第 attempt 次尝试选定了执行者（node/attempt 在事件外层）
ExecutorSelectedPayload = TypedDict('ExecutorSelectedPayload', {
    'executor': 'Executor', 'subscription': str, 'pool': NotRequired[str], 'skipped': list['SkippedExecutor'],
})

# loop.schema.json#/$defs/params_program
ParamsProgram = Union[ParamsProgramNodeFile, ParamsProgramArgv]

# loop.schema.json#/$defs/condition
Condition = Union[ConditionEquals, ConditionIn, ConditionElse, ConditionOnFailure]

# loop.schema.json#/$defs/rule
Rule = Union[str, RuleProgram, RuleJudge]

# loop.schema.json#/$defs/user_program
UserProgram = Union[UserProgramNodeFile, UserProgramArgv]

# executors.schema.json#/$defs/ledger_entry
LedgerEntry = Union[LedgerCharge, LedgerExhausted, LedgerLogin, LedgerReset, LedgerSnapshot]


# ---- schema 原文（紧凑 JSON，键序与源文件一致） ----
_SCHEMA_TEXT: dict[str, str] = {
    'loop': '{"$schema":"https://json-schema.org/draft/2020-12/schema","$id":"https://pulseloop.dev/contracts/loop.schema.json","title":"Loop","description":"一个 loop 的完整定义：节点、边、迭代、边界。普通 run 就是 max_rounds=1 的 loop。参数里的字符串可以用模板引用运行时数据：{{vars.NAME}}（运行时变量）、{{inputs.NODE_ID.path}}（上游节点的 output）、{{workspace}}、{{run_dir}}。模板独占整个字符串时保留原值类型（数字、布尔、对象），否则做字符串插值。所有读节点输出的地方（条件边、retry.when、metrics.from、模板）读的都是该节点的 output：program 和 model 的 output 就是 stdout JSON 本身，check 是 CheckerResult，judge/gate 有 verdict，agent 有 summary/changed_files。","type":"object","required":["schema","name","nodes","edges"],"additionalProperties":false,"properties":{"schema":{"const":"pulseloop.loop/2"},"name":{"$ref":"#/$defs/id"},"title":{"type":"string","description":"给人看的名字"},"description":{"type":"string","description":"一句话说这个 loop 干什么"},"template":{"type":"string","description":"从哪个模板起步，仅供记录"},"vars":{"type":"object","description":"运行时变量的声明。值在 run 时由 --var 或创建层给出，参数里用 {{vars.NAME}} 引用","propertyNames":{"$ref":"#/$defs/id"},"additionalProperties":{"type":"object","additionalProperties":false,"properties":{"description":{"type":"string"},"required":{"type":"boolean","default":false},"default":{"type":["string","number","boolean"]}}}},"nodes":{"type":"object","propertyNames":{"$ref":"#/$defs/id"},"additionalProperties":{"$ref":"#/$defs/node"},"description":"可以为空：init 刚建出来就是空 loop，过 schema 但 graph.check 报 EMPTY，summary.valid 为 false"},"edges":{"type":"array","items":{"$ref":"#/$defs/edge"}},"iteration":{"$ref":"#/$defs/iteration"},"publish":{"type":"object","required":["to"],"additionalProperties":false,"description":"发布不是节点。每轮被接纳（round_finished accepted=true）之后，services 把该轮被接纳的 commit 发布到 to 分支，并发 published 事件。两种结果：fast_forward_only=true（默认）时只做快进，目标得到被接纳的提交本身，不能快进就失败；允许非快进（false）时目标得到一个合并提交，本轮只验证过 source（被接纳的提交），合并结果没经本轮检查。require_human 为 true 时 graph 要求每条到达本轮成功的路径都经过 mode=human 的 gate。发布失败以 run_finished(failure, unrecoverable) 结束","properties":{"to":{"type":"string","minLength":1,"description":"目标分支"},"fast_forward_only":{"type":"boolean","default":true,"description":"true（默认）：只快进，目标分支得到被接纳的提交；不能快进即发布失败。false：不能快进时构造合并提交，目标得到的是合并提交，合并结果不经本轮检查（本轮只验证 source）"},"require_human":{"type":"boolean","default":true}}},"boundary":{"$ref":"#/$defs/boundary"}},"$defs":{"id":{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$","description":"小写字母开头，字母数字下划线"},"templated":{"type":"string","description":"可含 {{vars.*}} {{inputs.*}} {{workspace}} {{run_dir}} 模板"},"kind":{"type":"string","enum":["agent","model","program","check","judge","gate","notify"],"description":"7 种固定节点，闭集。加一种要在 docs/decisions/ 记一条（方向文档 §17 已冻结）"},"node":{"type":"object","required":["kind"],"additionalProperties":false,"properties":{"kind":{"$ref":"#/$defs/kind"},"title":{"type":"string","description":"给人看的名字"},"timeout_seconds":{"type":"integer","minimum":1,"description":"总时限（秒），超时算失败。不填用种类默认：agent 4 小时，judge/check/program 1 小时，其余 2 分钟；node_file 程序用程序自己声明的 timeout，节点上写了两者取短。没有无限"},"idle_timeout_seconds":{"type":"integer","minimum":1,"description":"stdout/stderr 多久没有非空白输出算卡死。不填用种类默认：agent 与带 backend 的 CLI judge 15 分钟（不超过总时限）；check、program（含 node_file 程序，程序自己声明的优先）、API 型 judge 等于总时限，写了才收紧"},"infra_retries":{"type":"integer","minimum":0,"default":1,"description":"节点自身基础设施失败时原地重跑的次数，缺省 1；backend_error/provider_error/invalid_output/timeout/idle_timeout/killed 只消耗这份配额，不走 retry.from；interrupted 不计任何配额；quota_exhausted（额度用完/限流，同一执行者重跑无意义）不消耗它也不原地重跑（带 executors 的节点除外：换下一个执行者原地重跑，上限为候选数，按轮内节点累计，见 event 的 retry_scheduled.switch）。与 retry.max 独立，0 表示不原地重跑"},"retry":{"type":"object","description":"业务判决失败时回到 from 重跑，最多 max 次：check status=fail、judge verdict=block、gate verdict=fail、program 等业务退出码，或 when 给出的输出条件命中。基础设施失败只消耗 infra_retries 并原地重跑，不走这里；quota_exhausted 既不原地重跑也不走这里，直接终结该节点（带 executors 的节点除外：换下一个执行者原地重跑，上限为候选数，按轮内节点累计）。两类配额独立；当前失败对应的配额耗尽后才走 --fail 边，没有失败边则本轮以 failure 结束","required":["from","max"],"additionalProperties":false,"properties":{"from":{"$ref":"#/$defs/id","description":"回到哪个节点重跑：本节点自己，或本节点的祖先"},"max":{"type":"integer","minimum":1},"when":{"$ref":"#/$defs/condition","description":"额外的失败条件，如 {field: found, equals: false}"},"mode":{"type":"string","enum":["redo","continue"],"description":"业务重试的方式，不写等同 redo。redo：重跑前把工作区撤回到被否尝试开始前，重跑开新会话、带全文与否决历史。continue：不撤回改动，在被否 agent 本轮最近一次已结束尝试的会话里只发最近一次否决意见；from 必须是 agent。基础设施原地重跑与换执行者照旧恢复，与 mode 无关"}}},"join":{"type":"string","enum":["all","any"],"default":"all","description":"多条入边时：all 等全部上游完成；any 第一个完成就跑"},"ends":{"type":"string","enum":["success","failure"],"description":"本节点成功完成即本轮以此结果结束。不填时：所有可达节点都成功或因条件被跳过则 success；任一节点重试耗尽且没有失败边则 failure；needs_human 和 pause 不算完成，暂停优先于结束"},"params":{"type":"object"}},"allOf":[{"if":{"properties":{"kind":{"const":"agent"}}},"then":{"properties":{"params":{"$ref":"#/$defs/params_agent"}},"required":["params"]}},{"if":{"properties":{"kind":{"const":"model"}}},"then":{"properties":{"params":{"$ref":"#/$defs/params_model"}},"required":["params"]}},{"if":{"properties":{"kind":{"const":"program"}}},"then":{"properties":{"params":{"$ref":"#/$defs/params_program"}},"required":["params"]}},{"if":{"properties":{"kind":{"const":"check"}}},"then":{"properties":{"params":{"$ref":"#/$defs/params_check"}},"required":["params"]}},{"if":{"properties":{"kind":{"const":"judge"}}},"then":{"properties":{"params":{"$ref":"#/$defs/params_judge"}},"required":["params"]}},{"if":{"properties":{"kind":{"const":"gate"}}},"then":{"properties":{"params":{"$ref":"#/$defs/params_gate"}}}},{"if":{"properties":{"kind":{"const":"notify"}}},"then":{"properties":{"params":{"$ref":"#/$defs/params_notify"}},"required":["params"]}},{"if":{"properties":{"kind":{"const":"program"},"params":{"required":["argv"]}},"required":["params"]},"then":{"required":["timeout_seconds"]}}]},"params_agent":{"type":"object","required":["task"],"additionalProperties":false,"properties":{"task":{"$ref":"#/$defs/templated","description":"交给 agent 的任务"},"backend":{"type":"string","description":"entry point 名，CLI 型 agent。不填用默认"},"model":{"type":"string"},"system":{"$ref":"#/$defs/templated"},"session_from":{"$ref":"#/$defs/id","description":"续接另一个 agent 节点的 session，而不是新开"},"write_paths":{"type":"array","items":{"type":"string","minLength":1,"pattern":"^(?!/)(?!\\\\.\\\\.(/|$))(?!.*/\\\\.\\\\.(/|$)).*$","description":"相对 workspace，不许绝对路径和 .."},"description":"本节点允许写的路径，必须是 boundary.write_paths 的子集。不填继承 boundary"},"env":{"type":"array","items":{"type":"string","pattern":"^[A-Z][A-Z0-9_]*$"}},"effort":{"enum":["low","medium","high","max"],"description":"推理强度，交给 CLI backend；不填由后端默认。不支持的 backend 运行时报 backend_error，不静默忽略"},"executors":{"type":"array","minItems":1,"items":{"$ref":"executors.schema.json#/$defs/executor"},"description":"候选执行者，按顺序，调度器取第一个可用的（见 executors.schema.json 与 kernel/executors.py）。与 backend/model 二选一，同时出现是错；没有 executors 的老 loop 行为完全不变。通常由池在编译时展开并冻结进来"},"pool":{"$ref":"executors.schema.json#/$defs/name","description":"executors 来自哪个池，只作记录（运行时不按池名去本机查）。必须与 executors 同时出现"}},"not":{"required":["executors"],"anyOf":[{"required":["backend"]},{"required":["model"]}]},"dependentRequired":{"pool":["executors"]}},"params_model":{"type":"object","required":["prompt","output_schema"],"additionalProperties":false,"properties":{"prompt":{"$ref":"#/$defs/templated"},"output_schema":{"allOf":[{"$ref":"https://json-schema.org/draft/2020-12/schema"},{"type":"object"}],"description":"JSON Schema。模型输出不过它就算节点失败。output 就是这个 JSON 本身"},"provider":{"type":"string"},"backend":{"type":"string","minLength":1,"description":"支持无工具模式的 CLI 后端名。与 provider 或 temperature 互斥"},"effort":{"enum":["low","medium","high","max"],"description":"推理强度：CLI backend 或声明了强度的 provider（如 openai，按原值发给接口的 reasoning.effort）；缺省不发送，取后端或接口默认值"},"web_search":{"type":"object","additionalProperties":false,"properties":{"max_calls":{"type":"integer","minimum":1,"maximum":100,"description":"一次调用里最多几次搜索类工具调用（发给接口的 max_tool_calls）；不写不设上限"}},"description":"联网搜索：只开服务商托管的网页搜索，不给本机工具；只配声明了联网搜索的 provider。搜索痕迹记在结果的 call.web_search"},"model":{"type":"string"},"temperature":{"type":"number","minimum":0,"maximum":2},"system":{"$ref":"#/$defs/templated"},"env":{"type":"array","items":{"type":"string","pattern":"^[A-Z][A-Z0-9_]*$"}}},"not":{"required":["backend"],"anyOf":[{"required":["provider"]},{"required":["temperature"]},{"required":["web_search"]}]}},"params_program":{"type":"object","description":"二选一：node_file 指向 .node.yaml；argv 内联","oneOf":[{"required":["node_file"],"additionalProperties":false,"properties":{"node_file":{"type":"string","description":"相对 loop 文件的 .node.yaml 路径，按 node.schema.json 校验"},"args":{"type":"object","description":"传给节点的参数，进 stdin JSON 的 params 字段"},"idempotent":{"type":"boolean","default":true,"description":"重跑是否安全。false 时宿主崩溃窗口里中断的尝试不自动重跑，暂停 blocked 等人确认"}}},{"required":["argv"],"additionalProperties":false,"properties":{"argv":{"type":"array","minItems":1,"items":{"$ref":"#/$defs/templated"}},"cwd":{"$ref":"#/$defs/templated","description":"相对 workspace。不填就是 workspace"},"args":{"type":"object"},"output_schema":{"allOf":[{"$ref":"https://json-schema.org/draft/2020-12/schema"},{"type":"object"}],"description":"stdout JSON 的 JSON Schema，不填只要求是 JSON 对象"},"env":{"type":"array","items":{"type":"string","pattern":"^[A-Z][A-Z0-9_]*$"}},"network":{"type":"boolean","default":false,"description":"声明需要联网。boundary.network 为 false 时 validate 拒绝"},"idempotent":{"type":"boolean","default":true,"description":"重跑是否安全。false 时宿主崩溃窗口里中断的尝试不自动重跑，暂停 blocked 等人确认"}}}]},"params_check":{"type":"object","required":["provider"],"additionalProperties":false,"properties":{"provider":{"type":"string","description":"entry point 名。内置：tests（跑测试命令，退出码转 status）、script（任何输出 CheckerResult 的程序）、aig（agent-impact-graph）"},"args":{"type":"object","description":"provider 自己定义的参数，如 tests 的 command、script 的 argv 或 node_file"},"cwd":{"$ref":"#/$defs/templated"},"env":{"type":"array","items":{"type":"string","pattern":"^[A-Z][A-Z0-9_]*$"}}}},"params_judge":{"type":"object","required":["prompt"],"additionalProperties":false,"properties":{"prompt":{"$ref":"#/$defs/templated","description":"要判什么。上游输出自动附上；工作区 diff 在 API 型 provider 下附上，CLI 型 backend 下由它自己看"},"provider":{"type":"string"},"model":{"type":"string"},"temperature":{"type":"number","minimum":0,"maximum":2},"system":{"$ref":"#/$defs/templated"},"env":{"type":"array","items":{"type":"string","pattern":"^[A-Z][A-Z0-9_]*$"}},"backend":{"type":"string","description":"CLI 型 backend（entry point 名），能读工作区、跑命令来验证。与 provider 互斥。跑完内核核对 tree_before == tree_after，改了工作区就是 boundary_violation"},"effort":{"enum":["low","medium","high","max"],"description":"推理强度，交给 CLI backend；不填由后端默认。不支持的 backend 运行时报 backend_error，不静默忽略"},"executors":{"type":"array","minItems":1,"items":{"$ref":"executors.schema.json#/$defs/executor"},"description":"候选执行者，按顺序，调度器取第一个可用的（见 executors.schema.json 与 kernel/executors.py）。与 backend/model 二选一，同时出现是错；没有 executors 的老 loop 行为完全不变。通常由池在编译时展开并冻结进来。judge 用 executors 时即 CLI 型，与 provider/backend/model 都互斥"},"pool":{"$ref":"executors.schema.json#/$defs/name","description":"executors 来自哪个池，只作记录（运行时不按池名去本机查）。必须与 executors 同时出现"}},"not":{"required":["provider","backend"]},"description":"provider（API 型）与 backend（CLI 型）二选一，都不填用配置里的默认 provider。verdict=needs_human 是固定转换：内核以 reason=blocked 暂停，人 approve 视为 pass，reject 视为 block。","allOf":[{"not":{"required":["executors"],"anyOf":[{"required":["provider"]},{"required":["backend"]},{"required":["model"]}]}}],"dependentRequired":{"pool":["executors"]}},"params_gate":{"type":"object","additionalProperties":false,"properties":{"mode":{"type":"string","enum":["all_pass","human"],"default":"all_pass","description":"all_pass：所有上游 check/judge/gate 都 pass 才 pass；human：暂停等人"},"on_warn":{"type":"string","enum":["pass","fail","needs_human"],"default":"pass","description":"all_pass 模式下上游有 warn 时怎么算"},"reason":{"type":"string","enum":["plan_review","action_permission","merge_review"],"default":"action_permission","description":"human 模式下的暂停原因，决定 TUI 提示和飞书按钮"},"prompt":{"$ref":"#/$defs/templated","description":"human 模式下给人看的一句话"}}},"params_notify":{"type":"object","required":["message"],"additionalProperties":false,"properties":{"channel":{"type":"string","default":"stdout","description":"entry point 名，如 stdout；可用通道以 catalog 为准"},"message":{"$ref":"#/$defs/templated"},"args":{"type":"object","description":"通道自己的参数"},"env":{"type":"array","items":{"type":"string","pattern":"^[A-Z][A-Z0-9_]*$"}}}},"edge":{"type":"object","required":["from","to"],"additionalProperties":false,"properties":{"from":{"$ref":"#/$defs/id"},"to":{"$ref":"#/$defs/id"},"when":{"$ref":"#/$defs/condition"}}},"condition":{"type":"object","description":"由连接模式编译出来，模型不手写。四选一：字段等于、字段属于、其余情况、节点失败（重试耗尽后）","oneOf":[{"required":["field","equals"],"additionalProperties":false,"properties":{"field":{"$ref":"#/$defs/field_path"},"equals":{"type":["string","number","boolean"]}}},{"required":["field","in"],"additionalProperties":false,"properties":{"field":{"$ref":"#/$defs/field_path"},"in":{"type":"array","minItems":1,"items":{"type":["string","number","boolean"]}}}},{"required":["else"],"additionalProperties":false,"properties":{"else":{"const":true,"description":"同一 from 的其他条件边都不满足时走这条"}}},{"required":["on_failure"],"additionalProperties":false,"properties":{"on_failure":{"const":true,"description":"from 节点失败（重试耗尽后）走这条。branch --fail 对 program/agent/model 编译成它；对 check/judge/gate 编译成 status/verdict 条件"}}}]},"field_path":{"type":"string","pattern":"^[a-zA-Z_][a-zA-Z0-9_]*(\\\\.[a-zA-Z_][a-zA-Z0-9_]*)*$","description":"from 节点 output 里的字段路径。program/model 直接是 stdout JSON 的字段，如 found、score；check 用 status；judge/gate 用 verdict"},"rule":{"description":"判定规则：内置原语字符串、用户程序、或 judge 节点。程序返回 {decision, reason, data}；judge 返回 {accept, exit, reason}","oneOf":[{"type":"string","pattern":"^builtin:(improve --metric [a-z][a-z0-9_]*( --min-delta -?[0-9]+(\\\\.[0-9]+)?)?|no_regress|reached --metric [a-z][a-z0-9_]* --value -?[0-9]+(\\\\.[0-9]+)?|rounds [1-9][0-9]*|budget|stall [1-9][0-9]*)$","description":"builtin:improve --metric m [--min-delta d] | builtin:no_regress | builtin:reached --metric m --value v | builtin:rounds n | builtin:budget | builtin:stall n。参数由 schema 正则把关"},{"type":"object","required":["program"],"additionalProperties":false,"properties":{"program":{"$ref":"#/$defs/user_program"}}},{"type":"object","required":["judge"],"additionalProperties":false,"properties":{"judge":{"$ref":"#/$defs/id"}}}]},"iteration":{"type":"object","additionalProperties":false,"properties":{"max_rounds":{"type":"integer","minimum":1,"default":1},"metrics":{"type":"array","items":{"type":"object","required":["name","from"],"additionalProperties":false,"properties":{"name":{"$ref":"#/$defs/id"},"from":{"type":"string","pattern":"^[a-z][a-z0-9_]*\\\\.[a-zA-Z_][a-zA-Z0-9_.]*$","description":"node_id.field.path，从该节点 output 里读数值，如 backtest.sharpe、sanity.data.yield"},"goal":{"type":"string","enum":["max","min"],"default":"max"}}}},"accept":{"description":"本轮产出是否成为下一轮起点。单条规则或列表（全部成立才接纳）。不填：所有节点成功即接纳","oneOf":[{"$ref":"#/$defs/rule"},{"type":"array","minItems":1,"items":{"$ref":"#/$defs/rule"}}]},"exit":{"type":"array","items":{"$ref":"#/$defs/rule"},"description":"任一满足即停。max_rounds 总是隐含"},"pause":{"type":"array","items":{"$ref":"#/$defs/rule"},"description":"任一满足即暂停等人，原因按规则定：stall → no_progress，budget → budget_exceeded，其余 → plan_review。人可 continue/stop/restart。exit 比 pause 先判"},"decide":{"$ref":"#/$defs/user_program","description":"可选的统一决策程序，返回 {decision: continue|pause|stop|restart, reason, data}"},"select":{"description":"下一轮从前沿里选谁。best 默认；all 全部；ask 暂停等人选；{top: k}；{ids: [...]}","oneOf":[{"type":"string","enum":["best","all","ask"]},{"type":"object","required":["top"],"additionalProperties":false,"properties":{"top":{"type":"integer","minimum":1}}},{"type":"object","required":["ids"],"additionalProperties":false,"properties":{"ids":{"type":"array","items":{"type":"string"}}}}]},"review_every":{"type":"integer","minimum":1,"description":"每 n 轮暂停一次等人看，原因 plan_review"},"prune":{"type":"object","additionalProperties":false,"properties":{"stall":{"type":"integer","minimum":1,"description":"某条支线连续 n 轮无进展就剪它，不停整个 loop"}}},"restart":{"type":"object","additionalProperties":false,"description":"restart 动作的起点策略。账本保留，轮次不归零","properties":{"from":{"oneOf":[{"type":"string","enum":["best","seed"]},{"type":"object","required":["program"],"additionalProperties":false,"properties":{"program":{"$ref":"#/$defs/user_program"}}}]},"when":{"type":"array","items":{"$ref":"#/$defs/rule"},"description":"任一满足即 restart"}}},"reentry":{"type":"object","additionalProperties":false,"description":"pause 后重新进入的前置条件","properties":{"precondition":{"$ref":"#/$defs/id","description":"一个 check 节点，pass 才继续"}}}},"description":"每轮结束后的判定顺序固定：先 accept（本轮收不收），再 exit（任一满足即 stop），再 pause（任一满足即暂停），再 restart.when（任一满足即 restart），再 decide（有则调用，其返回可为四动作之一），都没有则 continue。先命中者生效，后面不再判"},"boundary":{"type":"object","additionalProperties":false,"properties":{"write_paths":{"type":"array","items":{"type":"string","minLength":1,"pattern":"^(?!/)(?!\\\\.\\\\.(/|$))(?!.*/\\\\.\\\\.(/|$)).*$","description":"相对 workspace，不许绝对路径和 .."},"description":"节点可以写的路径前缀（按路径分量匹配），相对 workspace。节点跑完内核 diff，越界报 boundary_violation。与 forbid_paths 冲突时最长前缀赢，同长则 forbid 赢，所以 write_paths 可以给 forbid_paths 下的某个文件开例外"},"forbid_paths":{"type":"array","items":{"type":"string","minLength":1,"pattern":"^(?!/)(?!\\\\.\\\\.(/|$))(?!.*/\\\\.\\\\.(/|$)).*$","description":"相对 workspace，不许绝对路径和 .."},"description":"硬禁区，写了直接回滚。与 write_paths 冲突时最长前缀赢"},"commands":{"type":"object","additionalProperties":false,"properties":{"allow":{"type":"array","items":{"type":"string"},"description":"program 的 argv[0] 必须在列表里。不填不限制"},"forbid":{"type":"array","items":{"type":"string"},"description":"argv 拼起来含有这些就拒绝"}},"description":"program 的 argv 由内核在跑前核对。agent 内部的命令内核看不到，由 backend 尽力落实（传给它的权限模式），内核只事后核对 diff"},"network":{"type":"boolean","default":true,"description":"节点子进程能否联网的声明，与 program/node 的 network 声明对照，validate 拒绝矛盾。model/judge 走 API 的传输不算。内核不是沙箱，不信任的 loop 在容器里跑"},"budget":{"type":"object","additionalProperties":false,"properties":{"cost":{"type":"number","minimum":0,"description":"金额，币种见 currency"},"currency":{"type":"string","pattern":"^[A-Z]{3}$","default":"USD"},"minutes":{"type":"number","minimum":0},"rounds":{"type":"integer","minimum":1},"tokens":{"type":"integer","minimum":0}}},"human_required_before":{"type":"array","items":{"$ref":"#/$defs/id"},"description":"这些节点跑之前必须有一个 human gate 在路径上，否则 validate 拒绝"},"on_violation":{"type":"string","enum":["ask","revert"],"default":"ask","description":"ask 暂停等人；revert 只回滚越界文件继续。交模型裁决（judge）运行层未实现，实现时再进契约"}}},"user_program":{"type":"object","description":"iteration 里的用户程序槽位：node_file 或内联 argv（必须带 timeout_seconds）。不允许 builtin。返回形状见 $defs/user_program_returns","oneOf":[{"required":["node_file"],"additionalProperties":false,"properties":{"node_file":{"type":"string"},"args":{"type":"object"}}},{"required":["argv","timeout_seconds"],"additionalProperties":false,"properties":{"argv":{"type":"array","minItems":1,"items":{"$ref":"#/$defs/templated"}},"cwd":{"$ref":"#/$defs/templated"},"args":{"type":"object"},"timeout_seconds":{"type":"integer","minimum":1},"env":{"type":"array","items":{"type":"string","pattern":"^[A-Z][A-Z0-9_]*$"}}}}]},"user_program_returns":{"description":"iteration 用户程序 stdout JSON 的返回形状，按槽位不同。accept 规则：{accept: bool, reason?}；exit/pause/restart.when 规则：{decision: stop|pause|restart, reason?}；decide：{decision: continue|pause|stop|restart, reason?, stop_reason?（stop 必带）, restart_from?（restart 必带）}；restart.from 程序：{restart_from: best|seed|<commit>}","oneOf":[{"type":"object","required":["accept"],"additionalProperties":false,"properties":{"accept":{"type":"boolean"},"reason":{"type":"string"},"data":{"type":"object"}}},{"type":"object","required":["decision"],"additionalProperties":false,"properties":{"decision":{"type":"string","enum":["continue","pause","stop","restart"]},"reason":{"type":"string"},"stop_reason":{"type":"string","enum":["goal_reached","budget","rounds","no_progress","human","unrecoverable"]},"restart_from":{"type":"string"},"data":{"type":"object"},"pause_reason":{"type":"string","enum":["plan_review","action_permission","blocked","merge_review","select_frontier","budget_exceeded","no_progress"],"description":"decision=pause 时可给，不给用 plan_review。不许 boundary_violation：越界暂停只由引擎在有未裁决的越界事件时发出（2026-11-17 contracts-fix6 裁定 3）"}},"allOf":[{"if":{"properties":{"decision":{"const":"stop"}}},"then":{"required":["stop_reason"]}},{"if":{"properties":{"decision":{"const":"restart"}}},"then":{"required":["restart_from"]}}]},{"type":"object","required":["restart_from"],"additionalProperties":false,"properties":{"restart_from":{"type":"string"},"reason":{"type":"string"}}}]}}}',
    'node': '{"$schema":"https://json-schema.org/draft/2020-12/schema","$id":"https://pulseloop.dev/contracts/node.schema.json","title":"ProgramNode","description":"客制化程序节点的 .node.yaml。规则：进 JSON、出 JSON、退出码非零即失败、必须声明超时、不许交互输入、不许内部循环等待、一个入口一个出口。stdin 收到 {params, inputs, vars, workspace, run_dir}；stdout 必须是一个 JSON 对象，按 output_schema 校验。输出符合 checker.schema.json 的程序可以直接当 check 的 script provider 用。","type":"object","required":["node_id","command","input","output","timeout_seconds","output_schema"],"additionalProperties":false,"properties":{"schema":{"const":"pulseloop.node/2"},"node_id":{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$"},"display_name":{"type":"string"},"description":{"type":"string","description":"一句话，进 catalog 给模型看"},"command":{"type":"object","required":["argv"],"additionalProperties":false,"properties":{"argv":{"type":"array","minItems":1,"items":{"type":"string"},"description":"相对 .node.yaml 所在目录解析相对路径。内核按 boundary.commands 核对 argv[0]"},"cwd":{"type":"string","description":"相对 workspace。不填就是 workspace"}}},"input":{"const":"json_stdin"},"output":{"const":"json_stdout"},"timeout_seconds":{"type":"integer","minimum":1},"idle_timeout_seconds":{"type":"integer","minimum":1,"description":"stdout/stderr 多久没动静算挂死。不填用 timeout_seconds"},"params_schema":{"allOf":[{"$ref":"https://json-schema.org/draft/2020-12/schema"},{"type":"object"}],"description":"JSON Schema。params 的形状，catalog 用它告诉模型怎么填 args"},"output_schema":{"allOf":[{"$ref":"https://json-schema.org/draft/2020-12/schema"},{"type":"object"}],"description":"JSON Schema。stdout 必须通过，否则节点失败。字段可被条件边引用"},"env":{"type":"array","items":{"type":"string","pattern":"^[A-Z][A-Z0-9_]*$"},"description":"放行进子进程的环境变量名。秘密只能这样进"},"network":{"type":"boolean","default":false,"description":"声明需要联网。boundary.network 为 false 时 validate 拒绝"}}}',
    'event': '{"$schema":"https://json-schema.org/draft/2020-12/schema","$id":"https://pulseloop.dev/contracts/event.schema.json","title":"Event","description":"运行事件。事件日志是唯一真相，状态只能由它折叠得出。id 是 {run_id, type, round, branch, node, attempt, payload} 规范 JSON 的 sha256，不含 ts 和 seq，所以同一事件重复写入等价于写一次。可能被合法重复的事件（paused、human_action、rule_evaluated）在 payload 里带 after_seq（构造时日志的最后一个 seq），让两次相同动作身份不同。seq 由 store 追加时分配。每个事件带一句 because，TUI 原样显示。类型是闭集。","type":"object","required":["schema","id","seq","ts","run_id","type","round","branch","because","payload"],"additionalProperties":false,"properties":{"schema":{"const":"pulseloop.event/2"},"id":{"$ref":"#/$defs/digest"},"seq":{"type":"integer","minimum":1},"ts":{"type":"string","format":"date-time"},"run_id":{"type":"string","minLength":1},"type":{"$ref":"#/$defs/type"},"round":{"type":"integer","minimum":1},"branch":{"type":"string","minLength":1,"description":"支线名。单轮 run 只有一条，叫 main"},"node":{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$"},"attempt":{"type":"integer","minimum":1},"because":{"type":"string","minLength":1,"description":"事件构造时写入的一句确定性人话，随事件落盘；读日志时不重算，TUI 原样显示"},"payload":{"type":"object"}},"allOf":[{"if":{"properties":{"type":{"const":"run_started"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_run_started"}}}},{"if":{"properties":{"type":{"const":"round_started"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_round_started"}}}},{"if":{"properties":{"type":{"enum":["node_started","executor_selected","node_progress","node_finished","node_failed","node_skipped","retry_scheduled","boundary_violation"]}}},"then":{"required":["node","attempt"]}},{"if":{"properties":{"type":{"const":"node_started"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_node_started"}}}},{"if":{"properties":{"type":{"const":"executor_selected"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_executor_selected"}}}},{"if":{"properties":{"type":{"const":"node_progress"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_node_progress"}}}},{"if":{"properties":{"type":{"const":"node_finished"}}},"then":{"properties":{"payload":{"allOf":[{"$ref":"#/$defs/p_node_result"},{"properties":{"result":{"properties":{"status":{"const":"ok"}}}}}]}}}},{"if":{"properties":{"type":{"const":"node_failed"}}},"then":{"properties":{"payload":{"allOf":[{"$ref":"#/$defs/p_node_result"},{"properties":{"result":{"properties":{"status":{"const":"failed"}}}}}]}}}},{"if":{"properties":{"type":{"const":"node_skipped"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_empty"}}}},{"if":{"properties":{"type":{"const":"retry_scheduled"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_retry"}}}},{"if":{"properties":{"type":{"const":"boundary_violation"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_violation"}}}},{"if":{"properties":{"type":{"const":"paused"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_paused"}},"dependentRequired":{"node":["attempt"],"attempt":["node"]}}},{"if":{"properties":{"type":{"const":"human_action"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_human"}}}},{"if":{"properties":{"type":{"const":"resumed"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_resumed"}}}},{"if":{"properties":{"type":{"const":"round_finished"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_round_finished"}}}},{"if":{"properties":{"type":{"const":"decision"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_decision"}}}},{"if":{"properties":{"type":{"const":"branch_created"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_branch_created"}}}},{"if":{"properties":{"type":{"const":"branch_pruned"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_empty"}}}},{"if":{"properties":{"type":{"const":"boundary_resolved"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_boundary_resolved"}}}},{"if":{"properties":{"type":{"const":"rule_evaluated"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_rule_evaluated"}}}},{"if":{"properties":{"type":{"const":"published"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_published"}}}},{"if":{"properties":{"type":{"const":"round_candidate"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_round_candidate"}}}},{"if":{"properties":{"type":{"const":"run_finished"}}},"then":{"properties":{"payload":{"$ref":"#/$defs/p_run_finished"}}}}],"$defs":{"digest":{"type":"string","pattern":"^sha256:[0-9a-f]{64}$"},"git_oid":{"type":"string","pattern":"^[0-9a-f]{40}$"},"type":{"type":"string","enum":["run_started","round_started","node_started","executor_selected","node_progress","node_finished","node_failed","node_skipped","retry_scheduled","boundary_violation","boundary_resolved","paused","human_action","resumed","round_finished","round_candidate","rule_evaluated","published","decision","branch_created","branch_pruned","run_finished"]},"pause_reason":{"type":"string","enum":["plan_review","action_permission","blocked","merge_review","select_frontier","boundary_violation","budget_exceeded","no_progress"],"description":"六个介入时刻加两个预算类。每种在 TUI 上有不同提示，在飞书卡片上有不同按钮"},"stop_reason":{"$ref":"result.schema.json#/$defs/stop_reason"},"p_empty":{"type":"object","additionalProperties":false},"p_run_started":{"type":"object","required":["loop_name","loop_digest","vars","workspace","baseline_commit"],"additionalProperties":false,"properties":{"loop_name":{"type":"string"},"loop_digest":{"$ref":"#/$defs/digest","description":"loop 定义规范 JSON 的 sha256，运行中定义不许变"},"vars":{"type":"object"},"workspace":{"type":"string"},"baseline_commit":{"$ref":"#/$defs/git_oid"},"resumed_from_seq":{"type":"integer","minimum":1,"description":"resume 时指向上次最后一个事件"}}},"p_round_started":{"type":"object","required":["base_commit","base_tree"],"additionalProperties":false,"properties":{"base_commit":{"$ref":"#/$defs/git_oid"},"base_tree":{"$ref":"#/$defs/git_oid"},"parent_round":{"type":"integer","minimum":1}}},"p_node_started":{"type":"object","required":["input_digest"],"additionalProperties":false,"properties":{"input_digest":{"$ref":"#/$defs/digest"},"session_id":{"type":"string","description":"agent 续接时的目标 session。只读兼容：当前引擎不产生（续接的 session 由 node_progress.session_id 报），读取路径保留"},"tree_before":{"$ref":"#/$defs/git_oid","description":"尝试开始时的工作树。中断恢复按它回滚，不退到整轮起点"}}},"p_node_progress":{"type":"object","additionalProperties":false,"properties":{"usage":{"$ref":"result.schema.json#/$defs/usage"},"note":{"type":"string","description":"backend 吐出的阶段性一句话，如正在跑测试"},"session_id":{"type":"string","description":"backend 一拿到会话 id 就报，reducer 记到节点状态，续接用"},"lines":{"type":"integer","minimum":0,"description":"本次尝试至今的输出行数（累计）"},"bytes":{"type":"integer","minimum":0,"description":"本次尝试至今的输出字节数（累计）"}}},"p_node_result":{"type":"object","required":["result"],"additionalProperties":false,"properties":{"result":{"$ref":"result.schema.json"},"charge_id":{"$ref":"executors.schema.json#/$defs/digest","description":"这次结果已按该身份记进额度账本（或因账本写失败留在运行器内存待补写）。只有带 params.executors、真正交给 runtime 跑完的尝试才有；跑前失败、gate、中断收尾都没有。resume 按它把账本里缺的 charge 补上（执行者与额度源取同一尝试最近一次 executor_selected，用量取本 result.usage，at 取本事件 ts）"}},"description":"外层 node/attempt 必须等于 result.node/attempt，reducer 必检。node_finished 表示 result.status=ok（业务判决 fail/block 也算 ok），node_failed 表示 result.status=failed。charge_id 可选，旧日志没有"},"p_retry":{"type":"object","required":["trigger","next_attempt","remaining"],"additionalProperties":false,"properties":{"next_attempt":{"type":"integer","minimum":2},"remaining":{"type":"integer","minimum":0},"note":{"type":"string","description":"业务重试带人工留言与判决理由；基础设施重试写“<节点> 后端/输出失败，原地重跑第 N 次”"},"trigger":{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$","description":"触发重试的节点（失败的那个）。业务重试的外层 node 是 retry.from 目标；基础设施重试和换执行者重跑的外层 node 与 trigger 相同"},"restored_tree":{"$ref":"#/$defs/git_oid","description":"重跑前工作树已恢复成的实际树（2026-10-20；2026-10-29 改）：整树恢复时等于恢复点（被作废尝试里最早开始的碰树尝试的 tree_before），被否尝试及其后代写的文件不留给重跑；恢复点之后有不被这次重试作废的写者跑完时只按路径回滚（见 restored_paths），这时是回滚后的实际树，不等于任何 tree_before。没有被作废的碰树尝试时不给；中断恢复不经过这里"},"restored_paths":{"type":"array","items":{"type":"string","minLength":1},"description":"按路径回滚时才有（2026-10-29）：撤回到恢复点的路径（被作废尝试改过、kept_writers 没碰的）；没有这个字段即整树恢复"},"kept_writers":{"type":"array","items":{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$"},"description":"按路径回滚时才有（2026-10-29）：恢复点之后跑完、不被这次重试作废、结果保留的写者"},"switch":{"const":true,"description":"换执行者重跑：节点带 params.executors（有池），上一次尝试以 quota_exhausted 失败，且调度器选得出下一个候选，就换成它原地重跑自身（外层 node = trigger）。这是 quota_exhausted 唯一允许的重试，不消耗 infra_retries 也不消耗 retry.max，另记节点的 switches，上限是候选数；没有这个字段的 retry_scheduled 仍然拒绝以 quota_exhausted 为触发。另两种情形不经过这里：无池时 quota_exhausted 是终结失败，直接走 --fail 边；候选耗尽（一个都选不出）时是轮级暂停 paused(reason=budget_exceeded, no_executor=true)"}},"description":"业务重试：外层 node = retry.from 目标；基础设施重试：外层 node = trigger = 失败节点自身；换执行者重跑（switch=true）：外层 node = trigger = 失败节点自身。attempt 是它刚结束的尝试号"},"p_violation":{"type":"object","required":["diff_digest","violations"],"additionalProperties":false,"properties":{"diff_digest":{"$ref":"#/$defs/digest"},"violations":{"type":"array","minItems":1,"items":{"type":"object","required":["rule","action"],"additionalProperties":false,"properties":{"rule":{"type":"string","enum":["write_paths","forbid_paths","commands","network"]},"path":{"type":"string"},"command":{"type":"string"},"action":{"type":"string","enum":["reverted","flagged"],"description":"forbid_paths 直接 reverted；其他 flagged 等解决者"}}}}}},"p_paused":{"type":"object","required":["reason","prompt","options","after_seq"],"additionalProperties":false,"properties":{"reason":{"$ref":"#/$defs/pause_reason"},"prompt":{"type":"string","description":"给人看的一句话"},"options":{"type":"array","minItems":1,"items":{"type":"object","required":["key","label","action"],"additionalProperties":false,"properties":{"key":{"type":"string","minLength":1,"description":"选项键；前沿较大时允许多位数字，例如 10"},"label":{"type":"string"},"action":{"$ref":"#/$defs/human_action_kind"}}}},"frontier":{"type":"array","items":{"type":"string"},"description":"select_frontier 时的候选支线"},"no_executor":{"const":true,"description":"reason=budget_exceeded 且带此标记时，这是执行者调度器选不出候选的轮级暂停（没有可用的执行者），不是预算超了；旧日志没有此字段，按选项里的固定继续写法区分"},"earliest_recovery":{"type":"string","format":"date-time","description":"no_executor 暂停中，某个候选自己会恢复的最早时刻（UTC）；没有候选会自己恢复时不给，要人处理"},"after_seq":{"type":"integer","minimum":0,"description":"构造此事件时日志的最后一个 seq，用于区分内容相同的两次事件"}},"description":"暂停。human gate、judge needs_human、boundary_violation 这类挂在节点上的暂停，外层带 node/attempt；budget_exceeded、no_progress、plan_review、select_frontier 这类轮级暂停不带。外层 node 与 attempt 成对：同时出现或同时缺席，schema 强制（2026-11-17 A-16）"},"human_action_kind":{"type":"string","enum":["approve","reject","stop","select","allow","revert_files","reject_round","note","continue","restart"]},"p_human":{"type":"object","required":["action","by","after_seq"],"additionalProperties":false,"properties":{"pause_seq":{"type":"integer","minimum":1,"description":"回答哪个 paused 事件。只有 stop、note 可以主动发出，不必引用；restart 只能回答暂停，必带（2026-11-17 裁定 4）"},"action":{"$ref":"#/$defs/human_action_kind"},"by":{"type":"string","description":"用户名或通道身份"},"via":{"type":"string","description":"回答从哪个入口来，如 tui、cli、mcp；开放字符串，历史日志里的其他来源照读"},"note":{"type":"string"},"selection":{"type":"array","items":{"type":"string"}},"restart_from":{"type":"string","description":"restart 时的起点：best、seed 或 commit"},"after_seq":{"type":"integer","minimum":0,"description":"构造此事件时日志的最后一个 seq，用于区分内容相同的两次事件"}},"allOf":[{"if":{"properties":{"action":{"enum":["approve","reject","select","allow","revert_files","reject_round","continue","restart"]}}},"then":{"required":["pause_seq"]}},{"if":{"properties":{"action":{"const":"select"}}},"then":{"required":["selection"],"properties":{"selection":{"minItems":1}}}},{"if":{"properties":{"action":{"const":"note"}}},"then":{"required":["note"]}},{"if":{"properties":{"action":{"const":"restart"}}},"then":{"required":["restart_from"]}}]},"p_resumed":{"type":"object","required":["pause_seq"],"additionalProperties":false,"properties":{"pause_seq":{"type":"integer","minimum":1}}},"p_round_finished":{"type":"object","required":["outcome","tree","accepted","accepted_by"],"additionalProperties":false,"properties":{"outcome":{"type":"string","enum":["success","failure"],"description":"failure 轮永不接纳：outcome=failure 时 accepted 只能是 false（2026-11-17 A-16）"},"tree":{"$ref":"#/$defs/git_oid"},"commit":{"$ref":"#/$defs/git_oid","description":"被接纳才有：支线上的新 commit"},"metrics":{"type":"object","additionalProperties":{"type":"number"}},"accepted":{"type":"boolean"},"accepted_by":{"type":"string","enum":["builtin","program","judge","none"],"description":"judge 接纳在账本里标为模型接纳，与程序验证接纳区分"},"ended_by":{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$","description":"真正让本轮结束的节点（带 ends 的那个）；outcome 的输出取它"}},"allOf":[{"if":{"properties":{"accepted":{"const":true}}},"then":{"required":["commit"],"properties":{"accepted_by":{"enum":["builtin","program","judge"]}}}},{"if":{"properties":{"accepted":{"const":false}}},"then":{"properties":{"accepted_by":{"const":"none"}},"not":{"required":["commit"]}}},{"if":{"properties":{"outcome":{"const":"failure"}},"required":["outcome"]},"then":{"properties":{"accepted":{"const":false}}}}]},"p_decision":{"type":"object","required":["action","by"],"additionalProperties":false,"properties":{"action":{"type":"string","enum":["continue","pause","stop","restart"]},"by":{"type":"string","enum":["builtin","program","judge"]},"rule":{"type":"string","description":"触发的规则原文"},"stop_reason":{"$ref":"#/$defs/stop_reason"},"restart_from":{"type":"string","description":"best、seed 或 program 给的 commit"},"pause_reason":{"$ref":"#/$defs/pause_reason","description":"action=pause 时必带，崩在 decision 和 paused 之间也能恢复"}},"allOf":[{"if":{"properties":{"action":{"const":"stop"}}},"then":{"required":["stop_reason"]}},{"if":{"properties":{"action":{"const":"restart"}}},"then":{"required":["restart_from"]}},{"if":{"properties":{"action":{"const":"pause"}}},"then":{"required":["pause_reason"]}}]},"p_branch_created":{"type":"object","required":["from_branch","commit"],"additionalProperties":false,"properties":{"from_branch":{"type":"string"},"from_round":{"type":"integer","minimum":1},"commit":{"$ref":"#/$defs/git_oid"}}},"p_run_finished":{"type":"object","required":["status","stop_reason","totals"],"additionalProperties":false,"properties":{"status":{"type":"string","enum":["success","failure","stopped"]},"stop_reason":{"$ref":"#/$defs/stop_reason","description":"每个退出都有原因。单轮成功就是 rounds"},"outcome":{"type":"object","description":"结束节点（round_finished.ended_by）的输出。历史兼容：子 loop 节点未实现（R74），result.schema 里保留的子 loop 结果形状 out_loop.outcome.output 曾取自这里"},"totals":{"type":"object","required":["rounds","usage"],"additionalProperties":false,"properties":{"rounds":{"type":"integer","minimum":0},"usage":{"$ref":"result.schema.json#/$defs/usage"},"per_branch":{"type":"object","additionalProperties":{"$ref":"result.schema.json#/$defs/usage"},"description":"按支线分的用量。只读兼容：当前引擎不产生，读取路径保留"},"costs":{"type":"object","description":"按币种分账：{CNY: 12.5, USD: 0.3}","propertyNames":{"pattern":"^[A-Z]{3}$"},"additionalProperties":{"type":"number","minimum":0}}}},"reason":{"type":"string","description":"人话原因，尤其 unrecoverable 时写具体异常，如\'发布目标工作树不干净\'"}}},"p_boundary_resolved":{"type":"object","required":["violation_seq","resolver","resolution","reasons"],"additionalProperties":false,"description":"boundary_violation 的裁决。resolver=human 时必须在同一暂停内、人的 human_action 之后、resumed 之前；resolver=judge/policy 时这是唯一记录","properties":{"pause_seq":{"type":"integer","minimum":1},"resolver":{"type":"string","enum":["human","judge","policy"],"description":"policy 指 on_violation=revert 的自动处理"},"resolution":{"type":"string","enum":["allow","revert_files","reject_round"]},"reasons":{"type":"array","items":{"type":"string"}},"reverted":{"type":"array","items":{"type":"string"},"description":"被回滚的路径"},"violation_seq":{"type":"integer","minimum":1,"description":"被裁决的 boundary_violation 事件的 seq"}}},"p_rule_evaluated":{"type":"object","required":["slot","key","output_digest","output","after_seq"],"additionalProperties":false,"description":"iteration 用户程序跑了一次。让轮末判定在日志里看得见","properties":{"slot":{"type":"string","enum":["accept","exit","pause","restart","decide","restart_from"]},"key":{"type":"string","description":"该程序在 loop 定义里的 JSON pointer"},"output":{"type":"object","description":"程序返回，已过 user_program_returns"},"output_digest":{"$ref":"#/$defs/digest"},"usage":{"$ref":"result.schema.json#/$defs/usage"},"after_seq":{"type":"integer","minimum":0,"description":"构造时日志的最后一个 seq，让两次相同的程序调用身份不同"},"invalidated":{"type":"boolean","default":false,"description":"程序改了树或越界，输出作废；仍记录以便日志里看得见原因"}}},"p_published":{"type":"object","required":["to","source","commit","previous"],"additionalProperties":false,"description":"被接纳的轮发布到目标分支。只发生在 round_finished accepted=true 之后。reducer 核对 source 等于该轮接纳的 commit；loop.publish.fast_forward_only 不为 false 时还要求 commit 等于 source","properties":{"to":{"type":"string"},"source":{"$ref":"#/$defs/git_oid","description":"被接纳的轮的 commit，必须等于该轮 round_finished.commit"},"commit":{"$ref":"#/$defs/git_oid","description":"目标分支实际得到的 commit：快进时等于 source，非快进时是合并 commit"},"previous":{"$ref":"#/$defs/git_oid","description":"目标分支发布前的 commit"}}},"p_round_candidate":{"type":"object","required":["tree"],"additionalProperties":false,"description":"本轮节点工作全部结束、轮末判定（用户程序、accept）开始前，工作区的树。判定程序改了树或崩溃后重跑，都以它为准恢复；它让崩溃恢复不需要日志之外的状态文件","properties":{"tree":{"$ref":"#/$defs/git_oid"},"changed_files":{"type":"array","items":{"type":"string"},"description":"相对本轮 base_tree 的改动"},"after_seq":{"type":"integer","minimum":0,"description":"构造时日志的最后一个 seq（2026-10-20）。只在候选树回到本轮先前出现过的树（重试恢复工作树后 A→B→A）时带上，否则与先前那条 id 相同会被去重吞掉"}}},"p_executor_selected":{"type":"object","required":["executor","subscription","skipped"],"additionalProperties":false,"description":"执行者调度器为 node 的第 attempt 次尝试选定了执行者（node/attempt 在事件外层）。skipped 按候选顺序列出排在被选者前面、被跳过的候选及原因；全部不可用时不发本事件，轮级暂停 budget_exceeded。只记录选择，不改变节点状态","properties":{"executor":{"$ref":"executors.schema.json#/$defs/executor"},"subscription":{"$ref":"executors.schema.json#/$defs/name"},"pool":{"$ref":"executors.schema.json#/$defs/name","description":"候选来自哪个池，只作记录"},"skipped":{"type":"array","items":{"$ref":"executors.schema.json#/$defs/skipped"}}}}}}',
    'result': '{"$schema":"https://json-schema.org/draft/2020-12/schema","$id":"https://pulseloop.dev/contracts/result.schema.json","title":"NodeResult","description":"一个节点一次尝试的结果。output 的形状由 kind 决定：7 种可运行节点，另保留子 loop 的历史结果形状。结果绑定 input_digest：输入变了结果就不能复用。模型调用记录在 call 里：provider、model、温度、prompt digest，这样才解释得了为什么这次不一样。","type":"object","required":["node","kind","attempt","status","started_at","finished_at","input_digest"],"additionalProperties":false,"properties":{"schema":{"const":"pulseloop.result/2"},"node":{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$"},"kind":{"type":"string","enum":["agent","model","program","check","judge","gate","notify","loop"]},"attempt":{"type":"integer","minimum":1},"status":{"type":"string","enum":["ok","failed"],"description":"ok 才有 output；failed 必有 error"},"started_at":{"type":"string","format":"date-time"},"finished_at":{"type":"string","format":"date-time"},"input_digest":{"$ref":"#/$defs/digest","description":"输入身份：{node 定义, 展开后的 params, inputs, vars, tree_before, env 值} 规范 JSON 的 sha256。工作区变了身份就变"},"output_digest":{"$ref":"#/$defs/digest"},"output":{"type":"object"},"error":{"type":"object","required":["kind","message"],"additionalProperties":false,"properties":{"kind":{"type":"string","enum":["exit_code","timeout","idle_timeout","invalid_output","backend_error","provider_error","killed","boundary_violation","interrupted","quota_exhausted"],"description":"boundary_violation：节点违反边界，包括改了不该改的树，以及 argv/network 声明在跑前被拒；interrupted：宿主崩溃窗口里没跑完的尝试，resume 时以此收尾，不计入重试配额，下一尝试号继续；quota_exhausted：订阅额度用完或被限流，与 backend_error（后端崩了）、provider_error（凭据缺失/不可用）分开；同一执行者原地重跑没有意义，所以不消耗 infra_retries，也不触发 retry.from，是一次终结的节点失败（带 executors 的节点除外：换下一个执行者原地重跑，上限为候选数，按轮内节点累计，见 event 的 retry_scheduled.switch）"},"message":{"type":"string"},"exit_code":{"type":"integer"},"stderr_digest":{"$ref":"#/$defs/digest"},"reset_at":{"type":"string","format":"date-time","description":"仅 quota_exhausted：后端告诉我们额度何时恢复，ISO 8601 时间"},"retry_after_seconds":{"type":"integer","minimum":0,"description":"仅 quota_exhausted：后端建议多少秒后再试"}}},"call":{"type":"object","description":"agent、model、judge 必有，成功失败都记：调用发起前就能确定 provider/model/prompt_digest，失败也要留下","required":["provider","model","prompt_digest","temperature"],"additionalProperties":false,"properties":{"provider":{"type":"string","description":"backend 或 provider 的 entry point 名"},"model":{"type":"string"},"temperature":{"type":["number","null"],"description":"backend 不暴露时显式写 null"},"prompt_digest":{"$ref":"#/$defs/digest"},"system_digest":{"$ref":"#/$defs/digest"},"effort":{"type":"string","enum":["low","medium","high","max","default"],"description":"仅声明了强度的 API provider（如 openai）：这次实际发给接口的推理强度；没发送记 default（接口缺省）"},"web_search":{"type":"object","required":["calls","actions","cited"],"additionalProperties":false,"description":"仅开了联网搜索的 model 调用：服务商一侧执行的搜索痕迹，接口返回多少记多少（已按节点放行的环境值脱敏）。失败的调用拿到响应的也记","properties":{"max_calls":{"type":"integer","minimum":1,"description":"这次发给接口的上限（max_tool_calls）；没设不写"},"calls":{"type":"integer","minimum":0,"description":"返回里 web_search_call 项的个数（搜索、打开网页、页内查找各算一次）"},"requests":{"type":"integer","minimum":0,"description":"接口 tool_usage.web_search.num_requests 报的搜索次数；接口没报不写"},"actions":{"type":"array","items":{"type":"object","required":["type"],"additionalProperties":false,"properties":{"type":{"type":"string","description":"search（搜索）、open_page（打开网页）、find_in_page（页内查找），接口给什么记什么"},"status":{"type":"string"},"queries":{"type":"array","items":{"type":"string"},"description":"search：这次搜的词"},"sources":{"type":"array","items":{"type":"string"},"description":"search：接口列出的来源网址"},"url":{"type":"string","description":"open_page、find_in_page：打开的网址"},"pattern":{"type":"string","description":"find_in_page：查找的文字"}}},"description":"每个 web_search_call 项一条，按返回顺序"},"cited":{"type":"array","items":{"type":"object","required":["url"],"additionalProperties":false,"properties":{"url":{"type":"string"},"title":{"type":"string"}}},"description":"回答里 url_citation 标注引用的网址，按出现顺序去重"}}}}},"usage":{"$ref":"#/$defs/usage"},"workspace":{"type":"object","description":"会写工作区的节点（agent、program）跑完后内核记录的树","required":["tree_before","tree_after"],"additionalProperties":false,"properties":{"tree_before":{"$ref":"#/$defs/git_oid"},"tree_after":{"$ref":"#/$defs/git_oid"},"changed_files":{"type":"array","items":{"type":"string"}}}},"artifacts":{"type":"array","items":{"type":"string"},"description":"运行目录 nodes/r<round>/<node>.<attempt>/ 下的文件名：stdout、stderr、prompt 等"}},"allOf":[{"if":{"properties":{"status":{"const":"ok"}}},"then":{"required":["output","output_digest"],"not":{"required":["error"]}}},{"if":{"properties":{"status":{"const":"failed"}}},"then":{"required":["error"],"not":{"required":["output"]}}},{"if":{"properties":{"kind":{"enum":["program","check","gate","notify","loop"]}}},"then":{"not":{"required":["call"]}}},{"if":{"properties":{"kind":{"enum":["agent","model","judge"]}}},"then":{"required":["call"]}},{"if":{"properties":{"kind":{"enum":["agent","program","check"]},"status":{"const":"ok"}}},"then":{"required":["workspace"]}},{"if":{"properties":{"kind":{"const":"agent"},"status":{"const":"ok"}},"required":["output"]},"then":{"properties":{"output":{"$ref":"#/$defs/out_agent"}}}},{"if":{"properties":{"kind":{"const":"model"},"status":{"const":"ok"}},"required":["output"]},"then":{"properties":{"output":{"$ref":"#/$defs/out_model"}}}},{"if":{"properties":{"kind":{"const":"program"},"status":{"const":"ok"}},"required":["output"]},"then":{"properties":{"output":{"$ref":"#/$defs/out_program"}}}},{"if":{"properties":{"kind":{"const":"check"},"status":{"const":"ok"}},"required":["output"]},"then":{"properties":{"output":{"$ref":"checker.schema.json"}}}},{"if":{"properties":{"kind":{"const":"judge"},"status":{"const":"ok"}},"required":["output"]},"then":{"properties":{"output":{"$ref":"#/$defs/out_judge"}}}},{"if":{"properties":{"kind":{"const":"gate"},"status":{"const":"ok"}},"required":["output"]},"then":{"properties":{"output":{"$ref":"#/$defs/out_gate"}}}},{"if":{"properties":{"kind":{"const":"notify"},"status":{"const":"ok"}},"required":["output"]},"then":{"properties":{"output":{"$ref":"#/$defs/out_notify"}}}},{"if":{"properties":{"kind":{"const":"loop"},"status":{"const":"ok"}},"required":["output"]},"then":{"properties":{"output":{"$ref":"#/$defs/out_loop"}}}}],"$defs":{"digest":{"type":"string","pattern":"^sha256:[0-9a-f]{64}$"},"git_oid":{"type":"string","pattern":"^[0-9a-f]{40}$"},"usage":{"type":"object","description":"backend 报多少记多少。不报 token 的 backend 只有 seconds，TUI 按时间显示","additionalProperties":false,"properties":{"input_tokens":{"type":"integer","minimum":0},"output_tokens":{"type":"integer","minimum":0},"cache_read_tokens":{"type":"integer","minimum":0},"cache_write_tokens":{"type":"integer","minimum":0},"total_tokens":{"type":"integer","minimum":0},"seconds":{"type":"number","minimum":0},"cost":{"type":"number","minimum":0},"currency":{"type":"string","pattern":"^[A-Z]{3}$"}},"dependentRequired":{"cost":["currency"]}},"out_agent":{"type":"object","required":["summary","changed_files","session_id"],"additionalProperties":false,"properties":{"summary":{"type":"string","description":"agent 自述干了什么。不是判决依据"},"changed_files":{"type":"array","items":{"type":"string"},"description":"相对 workspace，由内核 diff 得出，不信 agent 自报"},"session_id":{"type":"string","description":"backend 的会话 id，续接用"},"remote_ref":{"type":"object","required":["branch","base_sha","commit_sha"],"additionalProperties":false,"description":"纯云端接力模式下 agent 推送到远端 Git 的提交引用：本机不拉回工作树，下游云端节点直接按此 branch/commit_sha 拉取","properties":{"origin":{"type":"string","minLength":1},"branch":{"type":"string","minLength":1},"base_sha":{"$ref":"#/$defs/git_oid"},"commit_sha":{"$ref":"#/$defs/git_oid"}}}}},"out_model":{"type":"object","description":"就是模型输出的 JSON 本身，已通过 params.output_schema"},"out_program":{"type":"object","description":"就是程序 stdout 的 JSON 本身，已通过 output_schema（如有）"},"out_judge":{"type":"object","required":["verdict","reasons"],"additionalProperties":false,"properties":{"verdict":{"type":"string","enum":["pass","block","needs_human"]},"reasons":{"type":"array","items":{"type":"string"}},"decision":{"type":"object","required":["accept","exit","reason"],"additionalProperties":false,"description":"作为 iteration 判定者时才有","properties":{"accept":{"type":"boolean"},"exit":{"type":"boolean"},"reason":{"type":"string"}}}}},"out_gate":{"type":"object","required":["verdict","by"],"additionalProperties":false,"properties":{"verdict":{"type":"string","enum":["pass","fail","needs_human"]},"by":{"type":"string","enum":["auto","human"]},"decided_by":{"type":"string","description":"human 时是谁"},"note":{"type":"string","description":"人留下的一句话，会塞给下游 agent"}},"allOf":[{"if":{"properties":{"by":{"const":"human"}}},"then":{"required":["decided_by"]}}]},"out_notify":{"type":"object","required":["delivered","channel"],"additionalProperties":false,"properties":{"delivered":{"type":"boolean"},"channel":{"type":"string"},"message_id":{"type":"string"}}},"out_loop":{"type":"object","required":["outcome"],"additionalProperties":false,"properties":{"outcome":{"type":"object","required":["status","run_id"],"additionalProperties":false,"properties":{"status":{"type":"string","enum":["success","failure","stopped","paused"],"description":"与 run_finished.status 同一套，再加 paused"},"run_id":{"type":"string"},"output":{"type":"object","description":"子 loop 结束节点的输出"},"stop_reason":{"$ref":"#/$defs/stop_reason"}},"allOf":[{"if":{"properties":{"status":{"enum":["success","failure","stopped"]}}},"then":{"required":["stop_reason"]}}]}}},"stop_reason":{"type":"string","enum":["goal_reached","budget","rounds","no_progress","human","unrecoverable"],"description":"停必须带原因，闭集"}}}',
    'checker': '{"$schema":"https://json-schema.org/draft/2020-12/schema","$id":"https://pulseloop.dev/contracts/checker.schema.json","title":"CheckerResult","description":"check 节点的固定输出，也是任何 provider 和 script 程序必须吐出的形状。判决只来自 status 字段，findings 给人看和给 judge 看。","type":"object","required":["status","findings"],"additionalProperties":false,"properties":{"schema":{"const":"pulseloop.checker/2"},"status":{"type":"string","enum":["pass","warn","fail"]},"summary":{"type":"string","description":"一句话，TUI 节点旁显示"},"findings":{"type":"array","items":{"type":"object","required":["severity","message"],"additionalProperties":false,"properties":{"severity":{"type":"string","enum":["info","warn","error"]},"message":{"type":"string"},"code":{"type":"string","description":"稳定的短标识，如 TEST_FAILED、SCOPE_OUT"},"path":{"type":"string","description":"相对 workspace"},"line":{"type":"integer","minimum":1},"data":{"type":"object"}}}},"data":{"type":"object","description":"provider 自己的结构化数据，如测试计数、指标值。iteration.metrics 可以从这里读"},"checker":{"type":"object","additionalProperties":false,"properties":{"name":{"type":"string"},"version":{"type":"string"}}}}}',
    'catalog': '{"$schema":"https://json-schema.org/draft/2020-12/schema","$id":"https://pulseloop.dev/contracts/catalog.schema.json","title":"Catalog","description":"给模型看的目录，由 authoring/catalog.py 生成，不手写。创建层只看这个，不看 schema 不看源码。按阶段分设计、填空、命令三段，每段渲染成文本后各不超过 2000 token。$defs/response 是每条 authoring 命令的返回形状。","type":"object","required":["schema","pulseloop_version","nodes","patterns","commands","templates","installed"],"additionalProperties":false,"properties":{"schema":{"const":"pulseloop.catalog/2"},"pulseloop_version":{"type":"string"},"generated_at":{"type":"string","format":"date-time"},"nodes":{"type":"object","required":["agent","model","program","check","judge","gate","notify"],"additionalProperties":false,"description":"按 kind 索引，7 种各恰好一条","properties":{"agent":{"type":"object","required":["question","output","params","example"],"additionalProperties":false,"properties":{"question":{"type":"string"},"output":{"type":"string"},"params":{"type":"array","items":{"type":"object","required":["name","required","type","help"],"additionalProperties":false,"properties":{"name":{"type":"string"},"required":{"type":"boolean"},"type":{"type":"string"},"help":{"type":"string"},"default":{},"choices":{"type":"array","items":{"type":"string"}}}}},"example":{"type":"string","description":"一条完整的 add 命令"}}},"model":{"type":"object","required":["question","output","params","example"],"additionalProperties":false,"properties":{"question":{"type":"string"},"output":{"type":"string"},"params":{"type":"array","items":{"type":"object","required":["name","required","type","help"],"additionalProperties":false,"properties":{"name":{"type":"string"},"required":{"type":"boolean"},"type":{"type":"string"},"help":{"type":"string"},"default":{},"choices":{"type":"array","items":{"type":"string"}}}}},"example":{"type":"string","description":"一条完整的 add 命令"}}},"program":{"type":"object","required":["question","output","params","example"],"additionalProperties":false,"properties":{"question":{"type":"string"},"output":{"type":"string"},"params":{"type":"array","items":{"type":"object","required":["name","required","type","help"],"additionalProperties":false,"properties":{"name":{"type":"string"},"required":{"type":"boolean"},"type":{"type":"string"},"help":{"type":"string"},"default":{},"choices":{"type":"array","items":{"type":"string"}}}},"description":"program 只有 node_file 或 argv 两种，没有内置命令；发布用顶层 publish"},"example":{"type":"string","description":"一条完整的 add 命令"}}},"check":{"type":"object","required":["question","output","params","example"],"additionalProperties":false,"properties":{"question":{"type":"string"},"output":{"type":"string"},"params":{"type":"array","items":{"type":"object","required":["name","required","type","help"],"additionalProperties":false,"properties":{"name":{"type":"string"},"required":{"type":"boolean"},"type":{"type":"string"},"help":{"type":"string"},"default":{},"choices":{"type":"array","items":{"type":"string"}}}}},"example":{"type":"string","description":"一条完整的 add 命令"}}},"judge":{"type":"object","required":["question","output","params","example"],"additionalProperties":false,"properties":{"question":{"type":"string"},"output":{"type":"string"},"params":{"type":"array","items":{"type":"object","required":["name","required","type","help"],"additionalProperties":false,"properties":{"name":{"type":"string"},"required":{"type":"boolean"},"type":{"type":"string"},"help":{"type":"string"},"default":{},"choices":{"type":"array","items":{"type":"string"}}}}},"example":{"type":"string","description":"一条完整的 add 命令"}}},"gate":{"type":"object","required":["question","output","params","example"],"additionalProperties":false,"properties":{"question":{"type":"string"},"output":{"type":"string"},"params":{"type":"array","items":{"type":"object","required":["name","required","type","help"],"additionalProperties":false,"properties":{"name":{"type":"string"},"required":{"type":"boolean"},"type":{"type":"string"},"help":{"type":"string"},"default":{},"choices":{"type":"array","items":{"type":"string"}}}}},"example":{"type":"string","description":"一条完整的 add 命令"}}},"notify":{"type":"object","required":["question","output","params","example"],"additionalProperties":false,"properties":{"question":{"type":"string"},"output":{"type":"string"},"params":{"type":"array","items":{"type":"object","required":["name","required","type","help"],"additionalProperties":false,"properties":{"name":{"type":"string"},"required":{"type":"boolean"},"type":{"type":"string"},"help":{"type":"string"},"default":{},"choices":{"type":"array","items":{"type":"string"}}}}},"example":{"type":"string","description":"一条完整的 add 命令"}}}}},"patterns":{"type":"object","required":["then","branch","branch_field","retry","fanout"],"additionalProperties":false,"properties":{"then":{"type":"object","required":["usage","meaning"],"additionalProperties":false,"properties":{"usage":{"type":"string"},"meaning":{"type":"string"}}},"branch":{"type":"object","required":["usage","meaning"],"additionalProperties":false,"properties":{"usage":{"type":"string"},"meaning":{"type":"string"}}},"branch_field":{"type":"object","required":["usage","meaning"],"additionalProperties":false,"properties":{"usage":{"type":"string"},"meaning":{"type":"string"}}},"retry":{"type":"object","required":["usage","meaning"],"additionalProperties":false,"properties":{"usage":{"type":"string"},"meaning":{"type":"string"}}},"fanout":{"type":"object","required":["usage","meaning"],"additionalProperties":false,"properties":{"usage":{"type":"string"},"meaning":{"type":"string"}}}}},"commands":{"type":"array","items":{"type":"object","required":["name","usage","help"],"additionalProperties":false,"properties":{"name":{"type":"string"},"usage":{"type":"string"},"help":{"type":"string"}}},"description":"从 .agent/commands.yaml 生成。至少含 init、add、remove、set、then、branch、retry、fanout、validate、explain","allOf":[{"contains":{"properties":{"name":{"const":"init"}}}},{"contains":{"properties":{"name":{"const":"add"}}}},{"contains":{"properties":{"name":{"const":"remove"}}}},{"contains":{"properties":{"name":{"const":"set"}}}},{"contains":{"properties":{"name":{"const":"then"}}}},{"contains":{"properties":{"name":{"const":"branch"}}}},{"contains":{"properties":{"name":{"const":"retry"}}}},{"contains":{"properties":{"name":{"const":"fanout"}}}},{"contains":{"properties":{"name":{"const":"validate"}}}},{"contains":{"properties":{"name":{"const":"explain"}}}}]},"templates":{"type":"array","items":{"type":"object","required":["name","summary"],"additionalProperties":false,"properties":{"name":{"type":"string"},"summary":{"type":"string"},"nodes":{"type":"array","items":{"type":"string"},"description":"模板里已有的节点 id，让模型知道从哪接"}}}},"installed":{"type":"object","required":["backends","models","providers","channels","programs"],"additionalProperties":false,"description":"本机已注册的 entry point 和当前目录里的客制化程序，模型只能从这里选","properties":{"backends":{"type":"array","items":{"type":"object","required":["name","help","default_model","read_only_capable"],"additionalProperties":false,"properties":{"name":{"type":"string"},"help":{"type":"string"},"default_model":{"type":"string"},"read_only_capable":{"type":"boolean","description":"能否以只读模式跑，judge 用"},"no_tools_capable":{"type":"boolean","description":"明确为 true 才可用作订阅 CLI model，缺省视为未声明"},"models":{"type":"array","items":{"type":"string"}}}}},"models":{"type":"array","items":{"type":"object","required":["name","help","models","default_model"],"additionalProperties":false,"properties":{"name":{"type":"string"},"help":{"type":"string"},"models":{"type":"array","items":{"type":"string"}},"default_model":{"type":"string"},"efforts":{"type":"array","items":{"enum":["low","medium","high","max"]},"description":"这个 provider 接受的 with.effort 档；不写就是不支持强度"},"web_search":{"type":"boolean","description":"明确为 true 才可在 model 步骤写 with.web_search"}}}},"providers":{"type":"array","items":{"type":"object","required":["name","help","args"],"additionalProperties":false,"properties":{"name":{"type":"string"},"help":{"type":"string"},"args":{"type":"array","items":{"type":"object","required":["name","required","type","help"],"additionalProperties":false,"properties":{"name":{"type":"string"},"required":{"type":"boolean"},"type":{"type":"string"},"help":{"type":"string"},"default":{},"choices":{"type":"array","items":{"type":"string"}}}}}}}},"channels":{"type":"array","items":{"type":"object","required":["name","help"],"additionalProperties":false,"properties":{"name":{"type":"string"},"help":{"type":"string"},"args":{"type":"array","items":{"type":"object","required":["name","required","type","help"],"additionalProperties":false,"properties":{"name":{"type":"string"},"required":{"type":"boolean"},"type":{"type":"string"},"help":{"type":"string"},"default":{},"choices":{"type":"array","items":{"type":"string"}}}}}}}},"programs":{"type":"array","description":"当前目录下扫到的 .node.yaml","items":{"type":"object","required":["node_file","description","params","output_fields"],"additionalProperties":false,"properties":{"node_file":{"type":"string"},"description":{"type":"string"},"params":{"type":"array","items":{"type":"object","required":["name","required","type","help"],"additionalProperties":false,"properties":{"name":{"type":"string"},"required":{"type":"boolean"},"type":{"type":"string"},"help":{"type":"string"},"default":{},"choices":{"type":"array","items":{"type":"string"}}}}},"output_fields":{"type":"array","items":{"type":"string"},"description":"output_schema 顶层字段名，条件边能用"},"params_schema":{"$ref":"https://json-schema.org/draft/2020-12/schema","description":"完整程序参数契约，供纯函数设计编译器生成 holes；扫描时保留，文本 catalog 不展开"}}}}}},"executors":{"type":"object","required":["path"],"additionalProperties":false,"description":"本机执行者配置的读取结果，由调用方（interfaces）读好传进来；编译把设计稿 with.pool 按这里的 pools 展开。没有这个键等于没有读配置。authoring 不读文件、不碰 runtime","properties":{"path":{"type":"string","minLength":1,"description":"配置文件路径，只用来在错误里提示用户去哪里改"},"pools":{"type":"object","description":"池名 → 有序候选；没有配置文件时没有这个键","propertyNames":{"$ref":"executors.schema.json#/$defs/name"},"additionalProperties":{"type":"array","minItems":1,"items":{"$ref":"executors.schema.json#/$defs/executor"}}},"error":{"type":"string","description":"配置文件存在但不能用时的原因（含逐条问题）；此时 pools 缺失，用到池的设计稿报 EXECUTORS_CONFIG"}}},"skipped":{"type":"array","items":{"type":"string"}}},"$defs":{"response":{"title":"CommandResponse","description":"每条 authoring 命令的返回。ok 表示这条命令本身成功，summary.valid 表示整个 loop 此刻能否通过 validate，两者独立。ok=true 则 errors 为空；ok=false 则 errors 非空且 result 为 null。错误必须说在哪、怎么改。next 列出此刻合法的下一步。summary 只在命令作用于某个 loop 时给；与 loop 无关的命令（CLI 的 gc、executors）不带","type":"object","required":["ok","result","errors","next"],"additionalProperties":false,"properties":{"ok":{"type":"boolean"},"result":{},"errors":{"type":"array","items":{"type":"object","required":["code","message","at","fix"],"additionalProperties":false,"properties":{"code":{"type":"string","description":"稳定的短标识，如 UNKNOWN_NODE、MISSING_GATE、CYCLE"},"message":{"type":"string","description":"一句人话说错在哪"},"at":{"type":"string","description":"loop 定义里的位置，JSON pointer 风格，如 /edges/1/to"},"fix":{"type":"string","description":"怎么改：只放能直接执行的命令（多步用\'，再 \'连接），不放解释；没有可执行命令时为空串"},"hint":{"type":"string","description":"给人或模型看的解释，不是命令"}}}},"next":{"type":"array","items":{"type":"object","required":["command"],"additionalProperties":false,"properties":{"command":{"type":"string"},"why":{"type":"string"}}}},"summary":{"type":"object","description":"每步后的全量校验摘要","additionalProperties":false,"properties":{"nodes":{"type":"integer","minimum":0},"edges":{"type":"integer","minimum":0},"valid":{"type":"boolean"},"unreachable":{"type":"array","items":{"type":"string"}}},"required":["nodes","edges","valid"]}},"allOf":[{"if":{"properties":{"ok":{"const":true}}},"then":{"properties":{"errors":{"maxItems":0}}}},{"if":{"properties":{"ok":{"const":false}}},"then":{"properties":{"errors":{"minItems":1},"result":{"type":"null"}}}}]}}}',
    'design': '{"$schema":"https://json-schema.org/draft/2020-12/schema","$id":"https://pulseloop.dev/contracts/design.schema.json","title":"Design","description":"设计源码。每个值（包括数组项、对象和整份设计）均可包成 {value: X, assumed: true}；该二键形状保留为标注。means/does/goal/verify 不解析人话；条件只能用结构化 when。","anyOf":[{"$ref":"#/$defs/design"},{"type":"object","additionalProperties":false,"properties":{"value":{"$ref":"#/$defs/design"},"assumed":{"const":true}},"required":["value","assumed"]}],"$defs":{"design":{"type":"object","additionalProperties":false,"properties":{"schema":{"anyOf":[{"const":"pulseloop.design/1"},{"type":"object","additionalProperties":false,"properties":{"value":{"const":"pulseloop.design/1"},"assumed":{"const":true}},"required":["value","assumed"]}]},"goal":{"anyOf":[{"type":"string"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string"},"assumed":{"const":true}},"required":["value","assumed"]}]},"verify":{"description":"验收标准的说明文字。它本身不执行：必须至少有一个 kind=check/judge/program 的步骤真正去验证，否则编译报 VERIFY_NOT_A_STEP。","anyOf":[{"type":"string"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string"},"assumed":{"const":true}},"required":["value","assumed"]}]},"steps":{"anyOf":[{"type":"array","minItems":1,"items":{"anyOf":[{"$ref":"#/$defs/step"},{"type":"object","additionalProperties":false,"properties":{"value":{"$ref":"#/$defs/step"},"assumed":{"const":true}},"required":["value","assumed"]}]}},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"array","minItems":1,"items":{"anyOf":[{"$ref":"#/$defs/step"},{"type":"object","additionalProperties":false,"properties":{"value":{"$ref":"#/$defs/step"},"assumed":{"const":true}},"required":["value","assumed"]}]}},"assumed":{"const":true}},"required":["value","assumed"]}]},"stop":{"anyOf":[{"$ref":"#/$defs/stop"},{"type":"object","additionalProperties":false,"properties":{"value":{"$ref":"#/$defs/stop"},"assumed":{"const":true}},"required":["value","assumed"]}]},"boundary":{"anyOf":[{"$ref":"#/$defs/boundary"},{"type":"object","additionalProperties":false,"properties":{"value":{"$ref":"#/$defs/boundary"},"assumed":{"const":true}},"required":["value","assumed"]}]},"approve_before_publish":{"anyOf":[{"type":"boolean"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"boolean"},"assumed":{"const":true}},"required":["value","assumed"]}]},"publish":{"anyOf":[{"$ref":"#/$defs/publish"},{"type":"object","additionalProperties":false,"properties":{"value":{"$ref":"#/$defs/publish"},"assumed":{"const":true}},"required":["value","assumed"]}]},"vars":{"anyOf":[{"type":"array","items":{"anyOf":[{"$ref":"#/$defs/var"},{"type":"object","additionalProperties":false,"properties":{"value":{"$ref":"#/$defs/var"},"assumed":{"const":true}},"required":["value","assumed"]}]}},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"array","items":{"anyOf":[{"$ref":"#/$defs/var"},{"type":"object","additionalProperties":false,"properties":{"value":{"$ref":"#/$defs/var"},"assumed":{"const":true}},"required":["value","assumed"]}]}},"assumed":{"const":true}},"required":["value","assumed"]}]}},"required":["schema","goal","verify","steps","stop","boundary","approve_before_publish"]},"step":{"type":"object","additionalProperties":false,"properties":{"id":{"anyOf":[{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$","description":"小写字母开头，字母数字下划线"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$","description":"小写字母开头，字母数字下划线"},"assumed":{"const":true}},"required":["value","assumed"]}]},"kind":{"anyOf":[{"enum":["agent","model","program","check","judge","gate","notify"]},{"type":"object","additionalProperties":false,"properties":{"value":{"enum":["agent","model","program","check","judge","gate","notify"]},"assumed":{"const":true}},"required":["value","assumed"]}]},"does":{"anyOf":[{"type":"string"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string"},"assumed":{"const":true}},"required":["value","assumed"]}]},"on_fail":{"anyOf":[{"$ref":"#/$defs/on_fail"},{"type":"object","additionalProperties":false,"properties":{"value":{"$ref":"#/$defs/on_fail"},"assumed":{"const":true}},"required":["value","assumed"]}]},"after":{"anyOf":[{"type":"array","items":{"anyOf":[{"$ref":"#/$defs/after"},{"type":"object","additionalProperties":false,"properties":{"value":{"$ref":"#/$defs/after"},"assumed":{"const":true}},"required":["value","assumed"]}]}},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"array","items":{"anyOf":[{"$ref":"#/$defs/after"},{"type":"object","additionalProperties":false,"properties":{"value":{"$ref":"#/$defs/after"},"assumed":{"const":true}},"required":["value","assumed"]}]}},"assumed":{"const":true}},"required":["value","assumed"]}]},"ends":{"anyOf":[{"enum":["success","failure"]},{"type":"object","additionalProperties":false,"properties":{"value":{"enum":["success","failure"]},"assumed":{"const":true}},"required":["value","assumed"]}]},"program":{"anyOf":[{"$ref":"#/$defs/program"},{"type":"object","additionalProperties":false,"properties":{"value":{"$ref":"#/$defs/program"},"assumed":{"const":true}},"required":["value","assumed"]}]},"with":{"description":"谁来做：执行者只写在这里，不写在 step 顶层。例：{\\"backend\\": \\"claude\\", \\"model\\": \\"claude-sonnet-5-5\\"}；judge 用 provider 或 backend，model 用 provider 或支持无工具模式的 backend；effort 是推理强度 low/medium/high/max（配标了强度的 backend，或标了强度的 provider，如 openai）；web_search 是联网搜索（只给 model 步骤，配标了联网搜索的 provider，如 openai）。pool 是本机执行者池名（只给 agent 和 judge，池名见目录里的池清单）：编译时展开成候选列表冻结进 loop，额度用完依次换下一个；与 backend/provider/model/effort 互斥，模型和强度在池成员里定。","anyOf":[{"type":"object","additionalProperties":false,"properties":{"backend":{"anyOf":[{"type":"string","minLength":1},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","minLength":1},"assumed":{"const":true}},"required":["value","assumed"]}]},"provider":{"anyOf":[{"type":"string","minLength":1},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","minLength":1},"assumed":{"const":true}},"required":["value","assumed"]}]},"model":{"anyOf":[{"type":"string","minLength":1},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","minLength":1},"assumed":{"const":true}},"required":["value","assumed"]}]},"effort":{"anyOf":[{"enum":["low","medium","high","max"]},{"type":"object","additionalProperties":false,"properties":{"value":{"enum":["low","medium","high","max"]},"assumed":{"const":true}},"required":["value","assumed"]}],"description":"推理强度，四档统一名；不写不传，由后端默认。只有 catalog 标了强度的 backend 或 provider 支持，否则编译报 EFFORT_UNSUPPORTED"},"web_search":{"anyOf":[{"type":"object","additionalProperties":false,"properties":{"max_calls":{"anyOf":[{"type":"integer","minimum":1,"maximum":100},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"integer","minimum":1,"maximum":100},"assumed":{"const":true}},"required":["value","assumed"]}],"description":"一次调用里最多几次搜索类工具调用（OpenAI 的 max_tool_calls：搜索、打开网页、页内查找都算）；不写不设上限"}}},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"object","additionalProperties":false,"properties":{"max_calls":{"anyOf":[{"type":"integer","minimum":1,"maximum":100},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"integer","minimum":1,"maximum":100},"assumed":{"const":true}},"required":["value","assumed"]}],"description":"一次调用里最多几次搜索类工具调用（OpenAI 的 max_tool_calls：搜索、打开网页、页内查找都算）；不写不设上限"}}},"assumed":{"const":true}},"required":["value","assumed"]}],"description":"联网搜索：只开服务商托管的网页搜索（在服务商一侧执行），不给任何本机工具。只给 model 步骤、只配 catalog 标了联网搜索的 provider；写了 {} 就开，不写不开。搜索痕迹记在结果的 call.web_search"},"pool":{"anyOf":[{"type":"string","pattern":"^[a-z0-9][a-z0-9_-]{0,63}$"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","pattern":"^[a-z0-9][a-z0-9_-]{0,63}$"},"assumed":{"const":true}},"required":["value","assumed"]}],"description":"本机执行者池名（~/.pulseloop/executors.json 的 pools 键）；与 backend/provider/model/effort 互斥"}},"not":{"required":["pool"],"anyOf":[{"required":["backend"]},{"required":["provider"]},{"required":["model"]},{"required":["effort"]}]}},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"object","additionalProperties":false,"properties":{"backend":{"anyOf":[{"type":"string","minLength":1},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","minLength":1},"assumed":{"const":true}},"required":["value","assumed"]}]},"provider":{"anyOf":[{"type":"string","minLength":1},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","minLength":1},"assumed":{"const":true}},"required":["value","assumed"]}]},"model":{"anyOf":[{"type":"string","minLength":1},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","minLength":1},"assumed":{"const":true}},"required":["value","assumed"]}]},"effort":{"anyOf":[{"enum":["low","medium","high","max"]},{"type":"object","additionalProperties":false,"properties":{"value":{"enum":["low","medium","high","max"]},"assumed":{"const":true}},"required":["value","assumed"]}],"description":"推理强度，四档统一名；不写不传，由后端默认。只有 catalog 标了强度的 backend 或 provider 支持，否则编译报 EFFORT_UNSUPPORTED"},"web_search":{"anyOf":[{"type":"object","additionalProperties":false,"properties":{"max_calls":{"anyOf":[{"type":"integer","minimum":1,"maximum":100},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"integer","minimum":1,"maximum":100},"assumed":{"const":true}},"required":["value","assumed"]}],"description":"一次调用里最多几次搜索类工具调用（OpenAI 的 max_tool_calls：搜索、打开网页、页内查找都算）；不写不设上限"}}},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"object","additionalProperties":false,"properties":{"max_calls":{"anyOf":[{"type":"integer","minimum":1,"maximum":100},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"integer","minimum":1,"maximum":100},"assumed":{"const":true}},"required":["value","assumed"]}],"description":"一次调用里最多几次搜索类工具调用（OpenAI 的 max_tool_calls：搜索、打开网页、页内查找都算）；不写不设上限"}}},"assumed":{"const":true}},"required":["value","assumed"]}],"description":"联网搜索：只开服务商托管的网页搜索（在服务商一侧执行），不给任何本机工具。只给 model 步骤、只配 catalog 标了联网搜索的 provider；写了 {} 就开，不写不开。搜索痕迹记在结果的 call.web_search"},"pool":{"anyOf":[{"type":"string","pattern":"^[a-z0-9][a-z0-9_-]{0,63}$"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","pattern":"^[a-z0-9][a-z0-9_-]{0,63}$"},"assumed":{"const":true}},"required":["value","assumed"]}],"description":"本机执行者池名（~/.pulseloop/executors.json 的 pools 键）；与 backend/provider/model/effort 互斥"}},"not":{"required":["pool"],"anyOf":[{"required":["backend"]},{"required":["provider"]},{"required":["model"]},{"required":["effort"]}]}},"assumed":{"const":true}},"required":["value","assumed"]}]},"timeout":{"anyOf":[{"type":"string","pattern":"^(?=[0-9])([0-9]+h)?([0-9]+m)?([0-9]+s)?$","description":"人话时长：数字加 h/m/s，可组合，如 2h、15m、90s、1h30m；必须大于 0，没有“无限”"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","pattern":"^(?=[0-9])([0-9]+h)?([0-9]+m)?([0-9]+s)?$","description":"人话时长：数字加 h/m/s，可组合，如 2h、15m、90s、1h30m；必须大于 0，没有“无限”"},"assumed":{"const":true}},"required":["value","assumed"]}],"description":"这一步最长跑多久（编译成节点 timeout_seconds）。不写用种类默认：agent 4h，judge/check/program 1h，model/notify 2m；gate 不收。超时算这一步失败，按 on_fail 处理。整轮总时长由 stop.budget 管"},"idle":{"anyOf":[{"type":"string","pattern":"^(?=[0-9])([0-9]+h)?([0-9]+m)?([0-9]+s)?$","description":"人话时长：数字加 h/m/s，可组合，如 2h、15m、90s、1h30m；必须大于 0，没有“无限”"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","pattern":"^(?=[0-9])([0-9]+h)?([0-9]+m)?([0-9]+s)?$","description":"人话时长：数字加 h/m/s，可组合，如 2h、15m、90s、1h30m；必须大于 0，没有“无限”"},"assumed":{"const":true}},"required":["value","assumed"]}],"description":"多久没有输出算卡死（编译成 idle_timeout_seconds）。不写时：agent 与带 backend 的 CLI judge 默认 15m（不超过 timeout），check/program/API 型 judge 默认等于 timeout（安静跑的测试、编译不算卡死），写了才收紧；只给 agent/judge/check/program，不能超过 timeout，不能关"},"write":{"anyOf":[{"type":"array","items":{"anyOf":[{"type":"string","minLength":1,"pattern":"^(?!/)(?!\\\\.\\\\.(/|$))(?!.*/\\\\.\\\\.(/|$)).*$","description":"相对 workspace，不许绝对路径和 .."},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","minLength":1,"pattern":"^(?!/)(?!\\\\.\\\\.(/|$))(?!.*/\\\\.\\\\.(/|$)).*$","description":"相对 workspace，不许绝对路径和 .."},"assumed":{"const":true}},"required":["value","assumed"]}]}},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"array","items":{"anyOf":[{"type":"string","minLength":1,"pattern":"^(?!/)(?!\\\\.\\\\.(/|$))(?!.*/\\\\.\\\\.(/|$)).*$","description":"相对 workspace，不许绝对路径和 .."},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","minLength":1,"pattern":"^(?!/)(?!\\\\.\\\\.(/|$))(?!.*/\\\\.\\\\.(/|$)).*$","description":"相对 workspace，不许绝对路径和 .."},"assumed":{"const":true}},"required":["value","assumed"]}]}},"assumed":{"const":true}},"required":["value","assumed"]}],"description":"只给 agent：这一步只许写这些路径（编译成 params.write_paths），每项必须在 boundary.write 之内；不写就是 boundary.write 全部。空数组表示这一步禁写"}},"required":["id","kind","does"],"allOf":[{"if":{"properties":{"kind":{"anyOf":[{"const":"model"},{"type":"object","properties":{"value":{"const":"model"}},"required":["value"]}]}}},"then":{"properties":{"with":{"not":{"anyOf":[{"required":["backend","provider"]},{"required":["value"],"properties":{"value":{"required":["backend","provider"]}}}]}}}}},{"if":{"properties":{"kind":{"anyOf":[{"const":"gate"},{"type":"object","additionalProperties":false,"properties":{"value":{"const":"gate"},"assumed":{"const":true}},"required":["value","assumed"]}]}}},"then":{"not":{"required":["on_fail"]}},"else":{"required":["on_fail"]}},{"if":{"properties":{"kind":{"anyOf":[{"const":"program"},{"type":"object","additionalProperties":false,"properties":{"value":{"const":"program"},"assumed":{"const":true}},"required":["value","assumed"]}]}}},"then":{"required":["program"]},"else":{"not":{"required":["program"]}}}]},"on_fail":{"type":"object","additionalProperties":false,"properties":{"means":{"anyOf":[{"type":"string","minLength":1},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","minLength":1},"assumed":{"const":true}},"required":["value","assumed"]}]},"back_to":{"anyOf":[{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$","description":"小写字母开头，字母数字下划线"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$","description":"小写字母开头，字母数字下划线"},"assumed":{"const":true}},"required":["value","assumed"]}]},"max":{"anyOf":[{"type":"integer","minimum":0},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"integer","minimum":0},"assumed":{"const":true}},"required":["value","assumed"]}]},"mode":{"anyOf":[{"enum":["redo","continue"]},{"type":"object","additionalProperties":false,"properties":{"value":{"enum":["redo","continue"]},"assumed":{"const":true}},"required":["value","assumed"]}],"description":"重试方式，不写等同 redo（撤回改动、新会话重做）；continue 在被否 agent 原来的会话里接着改，不撤回改动，back_to 须是 agent 步骤"},"exhausted":{"anyOf":[{"enum":["failure","ask"]},{"type":"object","additionalProperties":false,"properties":{"value":{"enum":["failure","ask"]},"assumed":{"const":true}},"required":["value","assumed"]}]},"when":{"anyOf":[{"$ref":"#/$defs/condition"},{"type":"object","additionalProperties":false,"properties":{"value":{"$ref":"#/$defs/condition"},"assumed":{"const":true}},"required":["value","assumed"]}]}},"required":["means","back_to","max","exhausted"]},"condition":{"type":"object","additionalProperties":false,"properties":{"field":{"anyOf":[{"type":"string","pattern":"^[a-zA-Z_][a-zA-Z0-9_]*(\\\\.[a-zA-Z_][a-zA-Z0-9_]*)*$","description":"from 节点 output 里的字段路径。program/model 直接是 stdout JSON 的字段，如 found、score；check 用 status；judge/gate 用 verdict"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","pattern":"^[a-zA-Z_][a-zA-Z0-9_]*(\\\\.[a-zA-Z_][a-zA-Z0-9_]*)*$","description":"from 节点 output 里的字段路径。program/model 直接是 stdout JSON 的字段，如 found、score；check 用 status；judge/gate 用 verdict"},"assumed":{"const":true}},"required":["value","assumed"]}]},"equals":{"anyOf":[{"type":["string","number","boolean"]},{"type":"object","additionalProperties":false,"properties":{"value":{"type":["string","number","boolean"]},"assumed":{"const":true}},"required":["value","assumed"]}]},"in":{"anyOf":[{"type":"array","minItems":1,"items":{"anyOf":[{"type":["string","number","boolean"]},{"type":"object","additionalProperties":false,"properties":{"value":{"type":["string","number","boolean"]},"assumed":{"const":true}},"required":["value","assumed"]}]}},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"array","minItems":1,"items":{"anyOf":[{"type":["string","number","boolean"]},{"type":"object","additionalProperties":false,"properties":{"value":{"type":["string","number","boolean"]},"assumed":{"const":true}},"required":["value","assumed"]}]}},"assumed":{"const":true}},"required":["value","assumed"]}]}},"required":["field"],"oneOf":[{"required":["equals"],"not":{"required":["in"]}},{"required":["in"],"not":{"required":["equals"]}}]},"after":{"type":"object","additionalProperties":false,"properties":{"step":{"anyOf":[{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$","description":"小写字母开头，字母数字下划线"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$","description":"小写字母开头，字母数字下划线"},"assumed":{"const":true}},"required":["value","assumed"]}]},"when":{"anyOf":[{"$ref":"#/$defs/condition"},{"type":"object","additionalProperties":false,"properties":{"value":{"$ref":"#/$defs/condition"},"assumed":{"const":true}},"required":["value","assumed"]}]}},"required":["step"]},"program":{"type":"object","additionalProperties":false,"properties":{"node_file":{"anyOf":[{"type":"string","minLength":1},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","minLength":1},"assumed":{"const":true}},"required":["value","assumed"]}]}},"required":["node_file"]},"stop":{"type":"object","additionalProperties":false,"properties":{"rounds":{"anyOf":[{"type":"integer","minimum":1},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"integer","minimum":1},"assumed":{"const":true}},"required":["value","assumed"]}]},"progress":{"anyOf":[{"type":"string","pattern":"^builtin:(improve --metric [a-z][a-z0-9_]*( --min-delta -?[0-9]+(\\\\.[0-9]+)?)?|no_regress|reached --metric [a-z][a-z0-9_]* --value -?[0-9]+(\\\\.[0-9]+)?|rounds [1-9][0-9]*|budget|stall [1-9][0-9]*)$","description":"builtin:improve --metric m [--min-delta d] | builtin:no_regress | builtin:reached --metric m --value v | builtin:rounds n | builtin:budget | builtin:stall n。参数由 schema 正则把关"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","pattern":"^builtin:(improve --metric [a-z][a-z0-9_]*( --min-delta -?[0-9]+(\\\\.[0-9]+)?)?|no_regress|reached --metric [a-z][a-z0-9_]* --value -?[0-9]+(\\\\.[0-9]+)?|rounds [1-9][0-9]*|budget|stall [1-9][0-9]*)$","description":"builtin:improve --metric m [--min-delta d] | builtin:no_regress | builtin:reached --metric m --value v | builtin:rounds n | builtin:budget | builtin:stall n。参数由 schema 正则把关"},"assumed":{"const":true}},"required":["value","assumed"]}]},"stall":{"anyOf":[{"type":"integer","minimum":1},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"integer","minimum":1},"assumed":{"const":true}},"required":["value","assumed"]}]},"budget":{"anyOf":[{"$ref":"#/$defs/budget"},{"type":"object","additionalProperties":false,"properties":{"value":{"$ref":"#/$defs/budget"},"assumed":{"const":true}},"required":["value","assumed"]}]}},"required":["rounds"]},"budget":{"type":"object","additionalProperties":false,"properties":{"cost":{"anyOf":[{"type":"number","minimum":0},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"number","minimum":0},"assumed":{"const":true}},"required":["value","assumed"]}]},"minutes":{"anyOf":[{"type":"number","minimum":0},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"number","minimum":0},"assumed":{"const":true}},"required":["value","assumed"]}]}},"required":[]},"boundary":{"type":"object","additionalProperties":false,"properties":{"write":{"anyOf":[{"type":"array","items":{"anyOf":[{"type":"string","minLength":1,"pattern":"^(?!/)(?!\\\\.\\\\.(/|$))(?!.*/\\\\.\\\\.(/|$)).*$","description":"相对 workspace，不许绝对路径和 .."},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","minLength":1,"pattern":"^(?!/)(?!\\\\.\\\\.(/|$))(?!.*/\\\\.\\\\.(/|$)).*$","description":"相对 workspace，不许绝对路径和 .."},"assumed":{"const":true}},"required":["value","assumed"]}]}},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"array","items":{"anyOf":[{"type":"string","minLength":1,"pattern":"^(?!/)(?!\\\\.\\\\.(/|$))(?!.*/\\\\.\\\\.(/|$)).*$","description":"相对 workspace，不许绝对路径和 .."},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","minLength":1,"pattern":"^(?!/)(?!\\\\.\\\\.(/|$))(?!.*/\\\\.\\\\.(/|$)).*$","description":"相对 workspace，不许绝对路径和 .."},"assumed":{"const":true}},"required":["value","assumed"]}]}},"assumed":{"const":true}},"required":["value","assumed"]}]},"forbid_paths":{"anyOf":[{"type":"array","items":{"anyOf":[{"type":"string","minLength":1,"pattern":"^(?!/)(?!\\\\.\\\\.(/|$))(?!.*/\\\\.\\\\.(/|$)).*$","description":"相对 workspace，不许绝对路径和 .."},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","minLength":1,"pattern":"^(?!/)(?!\\\\.\\\\.(/|$))(?!.*/\\\\.\\\\.(/|$)).*$","description":"相对 workspace，不许绝对路径和 .."},"assumed":{"const":true}},"required":["value","assumed"]}]}},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"array","items":{"anyOf":[{"type":"string","minLength":1,"pattern":"^(?!/)(?!\\\\.\\\\.(/|$))(?!.*/\\\\.\\\\.(/|$)).*$","description":"相对 workspace，不许绝对路径和 .."},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","minLength":1,"pattern":"^(?!/)(?!\\\\.\\\\.(/|$))(?!.*/\\\\.\\\\.(/|$)).*$","description":"相对 workspace，不许绝对路径和 .."},"assumed":{"const":true}},"required":["value","assumed"]}]}},"assumed":{"const":true}},"required":["value","assumed"]}]},"forbid_commands":{"anyOf":[{"type":"array","items":{"anyOf":[{"type":"string","minLength":1},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","minLength":1},"assumed":{"const":true}},"required":["value","assumed"]}]}},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"array","items":{"anyOf":[{"type":"string","minLength":1},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","minLength":1},"assumed":{"const":true}},"required":["value","assumed"]}]}},"assumed":{"const":true}},"required":["value","assumed"]}]},"network":{"anyOf":[{"type":"boolean"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"boolean"},"assumed":{"const":true}},"required":["value","assumed"]}]},"on_violation":{"description":"越出 write 时怎么办，缺省 ask：ask 暂停等人；revert 只回滚越界文件继续","default":"ask","anyOf":[{"enum":["ask","revert"]},{"type":"object","additionalProperties":false,"properties":{"value":{"enum":["ask","revert"]},"assumed":{"const":true}},"required":["value","assumed"]}]},"human_before":{"anyOf":[{"type":"array","items":{"anyOf":[{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$","description":"小写字母开头，字母数字下划线"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$","description":"小写字母开头，字母数字下划线"},"assumed":{"const":true}},"required":["value","assumed"]}]}},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"array","items":{"anyOf":[{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$","description":"小写字母开头，字母数字下划线"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$","description":"小写字母开头，字母数字下划线"},"assumed":{"const":true}},"required":["value","assumed"]}]}},"assumed":{"const":true}},"required":["value","assumed"]}]}},"required":["write","network","human_before"]},"publish":{"type":"object","additionalProperties":false,"properties":{"to":{"anyOf":[{"type":"string","minLength":1},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","minLength":1},"assumed":{"const":true}},"required":["value","assumed"]}]},"fast_forward_only":{"anyOf":[{"type":"boolean"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"boolean"},"assumed":{"const":true}},"required":["value","assumed"]}]}},"required":["to"]},"var":{"type":"object","additionalProperties":false,"properties":{"name":{"anyOf":[{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$","description":"小写字母开头，字母数字下划线"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"string","pattern":"^[a-z][a-z0-9_]{0,63}$","description":"小写字母开头，字母数字下划线"},"assumed":{"const":true}},"required":["value","assumed"]}]},"default":{"anyOf":[{"type":["string","number","boolean"]},{"type":"object","additionalProperties":false,"properties":{"value":{"type":["string","number","boolean"]},"assumed":{"const":true}},"required":["value","assumed"]}]},"required":{"anyOf":[{"type":"boolean"},{"type":"object","additionalProperties":false,"properties":{"value":{"type":"boolean"},"assumed":{"const":true}},"required":["value","assumed"]}]}},"required":["name"]}}}',
    'executors': '{"$schema":"https://json-schema.org/draft/2020-12/schema","$id":"https://pulseloop.dev/contracts/executors.schema.json","title":"Executors","description":"执行者调度器的本机配置（~/.pulseloop/executors.json，schema=pulseloop.executors/1）：额度源 subscriptions 与执行者池 pools。额度账本条目的形状在 $defs/ledger_entry（schema=pulseloop.ledger/1，~/.pulseloop/quota/ledger.jsonl 一行一条）；两者同属本机额度文件，放在一份 schema 里一起演进。调度完全由程序决定：给定候选执行者、本配置、账本与当前时间，纯函数选出一个，不引入 LLM。形状在这里，跨字段约束（一个池成员恰好落在一个额度源、池内不重复、窗口与冷却大于 0）在 kernel/executors.py 的 check_config。","type":"object","required":["schema","subscriptions"],"additionalProperties":false,"properties":{"schema":{"const":"pulseloop.executors/1"},"note":{"type":"string","description":"给人看，调度不读"},"subscriptions":{"type":"object","description":"额度源：键是额度源 id（如 opencode-zen-free、opencode-go、commandcode-goat）。一个额度源覆盖一个 backend 下按精确 id 或 * 通配匹配的一组模型，声明窗口上限与默认冷却","propertyNames":{"$ref":"#/$defs/name"},"additionalProperties":{"$ref":"#/$defs/subscription"}},"pools":{"type":"object","description":"执行者池：键是池名（如 cheap-agent、strong-judge），值是有序候选。顺序就是优先级，调度取第一个可用的。池在编译时展开并冻结进 loop 的 params.executors，运行时不按池名来本机查","propertyNames":{"$ref":"#/$defs/name"},"additionalProperties":{"type":"array","minItems":1,"items":{"$ref":"#/$defs/executor"}}}},"$defs":{"name":{"type":"string","pattern":"^[a-z0-9][a-z0-9_-]{0,63}$"},"digest":{"type":"string","pattern":"^sha256:[0-9a-f]{64}$"},"utc":{"type":"string","format":"date-time","pattern":"^\\\\d{4}-\\\\d{2}-\\\\d{2}T\\\\d{2}:\\\\d{2}:\\\\d{2}(\\\\.\\\\d+)?Z$","description":"UTC 时间，RFC 3339，必须以 Z 结尾。已发生的时刻（账本各条目的 at）按产生时的精度原样记（服务时钟是毫秒），不向上取整——取整到下一秒会让刚记的账在这一秒内被窗口当成未来条目漏算；未来时刻（reset_at、resets_at、恢复时间）才保守地向上取整到秒"},"duration":{"type":"string","pattern":"^(?=[0-9])([0-9]+d)?([0-9]+h)?([0-9]+m)?([0-9]+s)?$","description":"人话时长：数字加 d/h/m/s，可组合，如 5h、1d、7d、30d、1h30m；必须大于 0 且不超过 366d（schema 不查，check_config 查）"},"executor":{"type":"object","required":["backend","model"],"additionalProperties":false,"description":"执行者：能执行一个 agent/judge 步骤的 backend + model（+ 推理强度）。额度源按 backend 和 model 认领执行者，effort 不参与认领；同一池里 backend+model+effort 三者全同才算重复","properties":{"backend":{"type":"string","minLength":1,"description":"backend 的 entry point 名，如 opencode、commandcode、codex、claude"},"model":{"type":"string","minLength":1,"pattern":"^[^\\\\s*?\\\\[\\\\]{}]+$","description":"精确模型 id（含 provider 前缀时照写，如 opencode/deepseek-v4.1-flash-free）。执行者里不许通配"},"effort":{"enum":["low","medium","high","max"],"description":"推理强度。出现时优先于步骤自己的 effort"}}},"model_pattern":{"type":"string","pattern":"^[^\\\\s?\\\\[\\\\]{}]+$","description":"模型 id 的精确写法，或只含 * 的简单通配：* 匹配任意字符（含 /，含空串），没有别的元字符。例：opencode/*-free 是 Zen 的免费模型，opencode-go/* 是 Go 的全部模型，* 是该 backend 的全部模型。? [ ] { } 与空白在这里不合法，免得有人以为它们是通配"},"limit":{"type":"object","required":["window","unit","max"],"additionalProperties":false,"description":"一条窗口上限：滑动窗口内（now - window < at <= now）按 unit 累计的消耗达到 max 就算用完。窗口是滑动的，不是自然日","properties":{"window":{"$ref":"#/$defs/duration","description":"窗口长度。常见写法 5h、1d、7d、30d，也可以是别的人话时长"},"unit":{"enum":["usd","credits","calls","tokens"],"description":"计量单位，对应账本 charge 的记账字段：usd 只累加 usage.currency 为 USD 的 usage.cost（别的币种、缺 cost 或缺 currency 的条目对这个 unit 不适用，不累加、不当 0，调度器会给出提醒）；credits 累加 usage.credits；tokens 累加 usage.tokens；calls 累加 calls。没有 cost 字段的后端（如 Command Code 只报 token）只能声明 tokens 或 calls；cost 恒为 0 的免费模型（opencode Zen）可以不声明 limits，只靠冷却"},"max":{"type":"number","exclusiveMinimum":0,"description":"上限，已用量达到它（>=）就算用完"}}},"subscription":{"type":"object","required":["backend","models"],"additionalProperties":false,"properties":{"backend":{"type":"string","minLength":1},"models":{"type":"array","minItems":1,"items":{"$ref":"#/$defs/model_pattern"},"description":"这个额度源覆盖的模型：精确 id 或只含 * 的通配"},"limits":{"type":"array","items":{"$ref":"#/$defs/limit"},"description":"窗口上限，可空。空表示没有可声明的数量上限，只靠“额度用完”信号加冷却（如 opencode Zen 免费模型：cost 恒为 0，只有提供方限流）"},"cooldown":{"$ref":"#/$defs/duration","default":"1h","description":"后端报额度用完却没给任何恢复信息（ledger exhausted 既没有 reset_at 也没有 retry_after_seconds）时，默认冷却多久。缺省 1h，不超过 366d"},"note":{"type":"string","description":"给人看，调度不读"},"cooldown_scope":{"enum":["subscription","model"],"default":"subscription","description":"额度用完的冷却范围。subscription（缺省）：整个额度源一起冷却，适合订阅共享额度（如 opencode Go 的美元窗口）；model：只冷却报错的那个 backend+model，别的模型照用，适合按模型限额（如 Command Code 的 today\'s limit on <模型>）。窗口累计（limits）无论怎么设都按额度源算"},"probe":{"type":"object","additionalProperties":false,"description":"用量探测：只对实现了 quota_status 的后端有效（目前只有 commandcode：交互模式的 /usage 浮层，本地处理、不调模型）。配了之后：executors check 与运行时每次选择前（快照过期时）会探测一次，结果作为 snapshot 条目进账本；select 在快照年龄不超过 every 时，任一探测窗口 used_pct 达到 threshold_pct 就以 window_exhausted 跳过这个额度源。没配 probe 的额度源不探测，已有的 snapshot 也只用于显示、不参与跳过。写 {} 与把两个字段都写成缺省值等价（照样探测、照样按缺省阈值跳过）；只有不写 probe 键才是不探测","properties":{"every":{"$ref":"#/$defs/duration","default":"30m","description":"探测间隔与快照保鲜期：快照年龄不超过它就信任它，超过则忽略（调度回到原有规则），运行时选择前会重新探测。缺省 30m"},"threshold_pct":{"type":"number","exclusiveMinimum":0,"maximum":100,"default":95,"description":"任一探测窗口的已用百分比达到它（>=）就跳过这个额度源。缺省 95"}}}}},"skip_reason":{"type":"string","enum":["not_logged_in","cooling_down","window_exhausted","capability_mismatch","not_in_any_subscription"],"description":"候选被跳过的原因，闭集。kernel 判断的顺序固定：not_in_any_subscription、capability_mismatch（调用方给）、not_logged_in、cooling_down、window_exhausted，取第一个命中的"},"skipped":{"type":"object","required":["executor","reason","detail"],"additionalProperties":false,"description":"一个被跳过的候选","properties":{"executor":{"$ref":"#/$defs/executor"},"subscription":{"type":"string","description":"候选归属的额度源；不属于任何额度源或同时属于多个时没有"},"reason":{"$ref":"#/$defs/skip_reason"},"detail":{"type":"string","minLength":1,"description":"确定性的一句中文，如“opencode-go 5 小时窗口已用 $11.80 / $12”"}}},"ledger_usage":{"type":"object","additionalProperties":false,"description":"一次调用的消耗。后端报多少记多少，没报的字段不写，不能写 0 冒充。cost 与 currency 成对出现（金额必须知道币种）","properties":{"cost":{"type":"number","minimum":0},"currency":{"type":"string","pattern":"^[A-Z]{3}$","description":"ISO 4217。unit=usd 的上限只累加 USD"},"tokens":{"type":"integer","minimum":0,"description":"这次调用的 token 总数（输入加输出，缓存读按后端口径，记账方负责一致）"},"credits":{"type":"number","minimum":0,"description":"后端直接报 credits 时才写"}},"dependentRequired":{"cost":["currency"],"currency":["cost"]}},"ledger_charge":{"type":"object","required":["schema","kind","at","subscription","executor","usage","calls"],"additionalProperties":false,"description":"一次调用的记账。带 charge_id 的条目以它为身份：同一 charge_id 只算一次（补写、重放、写入报错其实已落盘都不重复计），不同 charge_id 即使用量与时刻完全相同也分别累计；没有 charge_id 的旧条目每条单独累计，不按内容合并","properties":{"schema":{"const":"pulseloop.ledger/1"},"kind":{"const":"charge"},"at":{"$ref":"#/$defs/utc","description":"调用结束的时刻：取该尝试结果事件（node_finished/node_failed）的 ts，保留原精度，补记时同样取它"},"subscription":{"$ref":"#/$defs/name"},"executor":{"$ref":"#/$defs/executor"},"usage":{"$ref":"#/$defs/ledger_usage"},"calls":{"type":"integer","minimum":1,"description":"这条记账代表几次调用，通常是 1"},"run_id":{"type":"string","minLength":1,"description":"运行目录名（只作显示；跨仓库可能重名，身份靠 charge_id）"},"node":{"type":"string","minLength":1},"branch":{"type":"string","minLength":1,"description":"支线名，与 charge_id 同时出现"},"round":{"type":"integer","minimum":1,"description":"轮号，与 charge_id 同时出现"},"attempt":{"type":"integer","minimum":1,"description":"该节点在这一轮的尝试号，与 charge_id 同时出现"},"charge_id":{"$ref":"#/$defs/digest","description":"消费身份：digest({run: 首条 run_started 的 id 与 ts, branch, round, node, attempt})。首条 run_started 的 id 含运行的工作区路径，ts 到毫秒，所以不同仓库同名运行、删掉重建的同名运行都不撞；同一运行内每个尝试一个。结果事件 payload.charge_id 记同一个值，resume 据此按日志补记"}},"dependentRequired":{"charge_id":["run_id","node","branch","round","attempt"]}},"ledger_exhausted":{"type":"object","required":["schema","kind","at","subscription","executor","message_digest"],"additionalProperties":false,"description":"后端报额度用完或限流。冷却到期点优先级：reset_at（须晚于 at，不晚于 at 的视为没给）> at + retry_after_seconds（须 > 0，0 视为没给；封顶 30 天）> at + 额度源的 cooldown。同一额度源有多条未被 reset 清掉的 exhausted 时，取各自到期点的最大值。executor 决定 cooldown_scope=model 时冷却谁","properties":{"schema":{"const":"pulseloop.ledger/1"},"kind":{"const":"exhausted"},"at":{"$ref":"#/$defs/utc"},"subscription":{"$ref":"#/$defs/name"},"executor":{"$ref":"#/$defs/executor"},"reset_at":{"type":"string","format":"date-time"},"retry_after_seconds":{"type":"integer","minimum":0,"description":"后端建议的等待秒数。0 视为没给；超过 30 天按 30 天算"},"message_digest":{"$ref":"#/$defs/digest","description":"后端原话的摘要。日志里只记 digest，不记原文"}}},"ledger_login":{"type":"object","required":["schema","kind","at","subscription","ok"],"additionalProperties":false,"description":"一次登录检查的结果。最近一次 ok=false 的额度源整体被跳过，直到之后有 ok=true","properties":{"schema":{"const":"pulseloop.ledger/1"},"kind":{"const":"login"},"at":{"$ref":"#/$defs/utc"},"subscription":{"$ref":"#/$defs/name"},"ok":{"type":"boolean"},"message":{"type":"string","maxLength":500,"description":"简短说明，调用方先脱敏"}}},"ledger_reset":{"type":"object","required":["schema","kind","at","subscription","by"],"additionalProperties":false,"description":"人手动清冷却：清掉严格早于它的 exhausted。不清 login 失败，不清窗口累计","properties":{"schema":{"const":"pulseloop.ledger/1"},"kind":{"const":"reset"},"at":{"$ref":"#/$defs/utc"},"subscription":{"$ref":"#/$defs/name"},"by":{"type":"string","minLength":1}}},"ledger_snapshot":{"type":"object","required":["schema","kind","at","subscription","source","windows"],"additionalProperties":false,"description":"一次额度探测的快照（source=usage_probe：后端的 quota_status，目前只有 commandcode 的 /usage 浮层，本地处理、不调模型）。select 只在额度源配了 probe 且快照年龄不超过 probe.every 时用它：任一窗口 used_pct >= probe.threshold_pct 就以 window_exhausted 跳过，恢复时间取该窗口的 resets_at（没有就取快照 at + 额度源 cooldown）；快照过期就忽略。credits_used_pct 与 requests_this_period 只用于显示，不参与跳过（月度 credits 用完时后端自己会报 quota_exhausted）。快照只记百分比与计数，不含用户名与链接","properties":{"schema":{"const":"pulseloop.ledger/1"},"kind":{"const":"snapshot"},"at":{"$ref":"#/$defs/utc","description":"探测时刻（UTC）"},"subscription":{"$ref":"#/$defs/name"},"source":{"const":"usage_probe","description":"探测来源。闭集，目前只有 usage_probe"},"windows":{"type":"array","description":"探测到的各用量窗口，按浮层里的顺序","items":{"type":"object","required":["window","used_pct"],"additionalProperties":false,"properties":{"window":{"enum":["5h","7d","1d"],"description":"规范窗口名：5h（浮层的 5-hour）、7d（Weekly）、1d（Daily）"},"used_pct":{"type":"number","minimum":0,"description":"已用百分比，探测原样记录"},"resets_at":{"$ref":"#/$defs/utc","description":"该窗口的重置时刻：探测只给相对时间（resets in 6d 4h），由探测方按当前时刻换算成 UTC 并向上取整到分钟；探测没报就没有这个字段"}}}},"credits_used_pct":{"type":"number","minimum":0,"description":"月度 credits 已用百分比；只用于显示，不参与跳过"},"requests_this_period":{"type":"integer","minimum":0,"description":"本计费周期已用请求数；只用于显示，不参与跳过"}}},"ledger_entry":{"description":"额度账本的一行（~/.pulseloop/quota/ledger.jsonl）。全局只追加，跨运行跨仓库共享，多个运行器会同时追加。每条带 schema 版本与 UTC 的 at；kind 区分种类（charge/exhausted/login/reset/snapshot）","oneOf":[{"$ref":"#/$defs/ledger_charge"},{"$ref":"#/$defs/ledger_exhausted"},{"$ref":"#/$defs/ledger_login"},{"$ref":"#/$defs/ledger_reset"},{"$ref":"#/$defs/ledger_snapshot"}]}}}',
}

SCHEMAS: dict[str, dict] = {name: json.loads(text) for name, text in _SCHEMA_TEXT.items()}
SCHEMA_IDS: dict[str, str] = {name: schema["$id"] for name, schema in SCHEMAS.items()}
# 不是独立文件、但常单独校验的子 schema
SUBSCHEMAS: dict[str, tuple[str, str]] = {"response": ("catalog", "/$defs/response")}

FORMAT_CHECKER = FormatChecker()


@FORMAT_CHECKER.checks("date-time")
def _rfc3339(value: object) -> bool:
    """RFC 3339 date-time：日期与时刻由 fromisoformat 核对；时区偏移的小时 00–23、分钟 00–59 单独核对。"""
    if not isinstance(value, str):
        return True
    m = re.fullmatch(r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d+)?(?:[Zz]|[+-](\d{2}):(\d{2}))", value)
    if not m:
        return False
    if m.group(2) is not None and (int(m.group(2)) > 23 or int(m.group(3)) > 59):
        return False
    try:
        datetime.fromisoformat(value.upper().replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _registry() -> Registry:
    reg = _SPECS
    for name, schema in SCHEMAS.items():
        res = Resource.from_contents(schema)
        reg = reg.with_resource(schema["$id"], res).with_resource(f"{name}.schema.json", res)
    return reg


_REGISTRY = _registry()
_VALIDATORS: dict[str, Draft202012Validator] = {}


# 这三份契约引用 draft 2020-12 元模式；仅它们的动态锚点查询需要预遍历离线资源。
@cache
def _meta_registry() -> Registry:
    return _REGISTRY.crawl()


def validator(schema_name: str) -> Draft202012Validator:
    """schema_name：八份之一（loop node event result checker catalog design executors），或 response，或 "loop#/$defs/edge" 形式。"""
    if schema_name not in _VALIDATORS:
        if schema_name in SUBSCHEMAS:
            base, pointer = SUBSCHEMAS[schema_name]
        else:
            base, _, pointer = schema_name.partition("#")
        if base not in SCHEMA_IDS:
            raise KeyError(f"未知 schema：{schema_name}")
        schema = {"$ref": f"{SCHEMA_IDS[base]}#{pointer}"} if pointer else SCHEMAS[base]
        registry = _meta_registry() if base in ("node", "loop", "catalog") else _REGISTRY
        _VALIDATORS[schema_name] = Draft202012Validator(schema, registry=registry, format_checker=FORMAT_CHECKER)
    return _VALIDATORS[schema_name]


def validate(schema_name: str, obj: object) -> list[ValidationError]:
    """返回全部错误，按位置排序；空列表表示通过。"""
    errors = validator(schema_name).iter_errors(obj)
    return sorted(errors, key=lambda e: ("/".join(str(p) for p in e.absolute_path), e.message))
