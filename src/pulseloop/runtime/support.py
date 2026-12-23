"""插件发现、契约校验与小文件 IO。"""
import json
import math
import re
from contextvars import ContextVar
from pathlib import Path
from importlib.metadata import entry_points

from jsonschema import Draft202012Validator, ValidationError, validators
from referencing.exceptions import Unresolvable
from pulseloop.kernel import types
from pulseloop.kernel.events import digest
from .redaction import redactor
from .supervisor import BASELINE_NAMES


class RuntimeFailure(Exception):
    def __init__(self, kind, message, **details):
        super().__init__(message)
        self.error = {"kind": kind, "message": message, **details}


def plugin(group, name):
    matches = list(entry_points(group=f"pulseloop.{group}", name=name))
    if len(matches) != 1:
        raise RuntimeFailure("provider_error", f"插件未安装或名字重复：{group}/{name}")
    return matches[0].load()()


def validate(name, value):
    errors = types.validate(name, value)
    if errors:
        raise RuntimeFailure("invalid_output", f"不符合 {name} 契约；详情 {digest([e.message for e in errors])}")


# 节点执行期间由公共入口设成列表：object_output 记下（返回的对象, 用来校验它的 schema），
# 脱敏改了输出里的数值时，公共入口按对象身份找到节点声明的 output_schema 重新核对。
validated_outputs = ContextVar("pulseloop_validated_outputs", default=None)


# 节点声明的 schema（output_schema、程序的 params_schema）里的 $ref 用与创建层相同的离线注册表解析（A-01）：
# 八份契约按 $id 与 "<名>.schema.json" 两种写法都认，没有 retrieve，不联网；解析不了就是 invalid_output。
# kernel.types 是生成物，没有公开的注册表入口，与 authoring/programs.py 同取校验器上的注册表。
SCHEMA_REGISTRY = types.validator("node")._registry


def _json_key(value):
    """JSON Schema 的对象键序无关、数组有序、布尔与数字不同、数值按相等性比较。"""
    kind = type(value)
    if kind is dict and all(type(key) is str for key in value):
        return frozenset((key, _json_key(item)) for key, item in value.items())
    if kind is list:
        return tuple(_json_key(item) for item in value)
    if kind is bool:
        return (bool, value)
    if value is None or kind in (str, int) or kind is float and math.isfinite(value):
        # 标量也用类型标记，避免与两个元素的 JSON 数组混淆。
        return (str if kind is str else None, value)
    raise TypeError("非标准 JSON 值")


def _unique_items(validator, required, instance, schema):
    if not required or not validator.is_type(instance, "array"):
        return
    if any(type(item) is dict for item in instance):
        try:
            keys = {_json_key(item) for item in instance}
        except (TypeError, RecursionError):
            pass  # Python 插件值或过深对象走上游校验
        else:
            if len(keys) != len(instance):
                yield ValidationError(f"{instance!r} has non-unique elements")
            return
    yield from Draft202012Validator.VALIDATORS["uniqueItems"](validator, required, instance, schema)


NodeSchemaValidator = validators.extend(Draft202012Validator, {"uniqueItems": _unique_items})


def _evolve_node_schema(self, **changes):
    schema = changes.setdefault("schema", self.schema)
    chosen = self.__class__
    # 普通子 Schema 直接沿用当前类。只有显式声明方言时才查询 jsonschema 的注册表。
    if schema is not True and schema is not False and "$schema" in schema:
        chosen = validators.validator_for(schema, default=chosen)
        if chosen is Draft202012Validator:
            chosen = NodeSchemaValidator
    # 与 jsonschema evolve 一样保留当前引用与格式检查上下文，除非调用方显式覆盖。
    changes.setdefault("resolver", self._ref_resolver)
    changes.setdefault("format_checker", self.format_checker)
    changes.setdefault("registry", self._registry)
    changes.setdefault("_resolver", self._resolver)
    return chosen(**changes)


NodeSchemaValidator.evolve = _evolve_node_schema


def _schema_validator(schema):
    return NodeSchemaValidator(schema, registry=SCHEMA_REGISTRY)


# 像对象开头的花括号：后面（隔空白）是引号、右括号、"键:"，或文本就此结束（刚写出 { 就被截断）。
# 尾注里的 {x}、{{vars.x}}、f() { return 1; } 不算，它们不会被当成写坏的判决。
OBJECT_START = re.compile(r"""\{\s*(?:\Z|["'}]|[A-Za-z_$][\w$-]*\s*:)""")
# CLI model 还识别数字键和 Unicode 标识符键，并将无引号写法判为明确的坏对象。
NUMERIC_OBJECT_KEY = re.compile(r"\{\s*[+-]?(?:[0-9][\w.+-]*|\.[0-9][\w.+-]*)\s*:")
UNQUOTED_OBJECT_KEY = re.compile(r"""\{\s*([^\s:{}\[\],"']+)\s*:""")
JSON_VALUE_START = re.compile(r'[{"\[]')
QUOTED_SPAN = re.compile(r'"(?:[^"\\]|\\[\s\S])*(?:"|\\?\Z)')


def _container_end(text, start, *, top_level_only=False):
    """按 JSON 字符串规则配对括号。judge 仍只配对花括号。"""
    pairs = {"{": "}", "[": "]"} if top_level_only else {"{": "}"}
    closing = pairs.values()
    expected, in_string, index = [], False, start
    while index < len(text):
        char = text[index]
        if in_string:
            if char == "\\":
                index += 1
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in pairs:
            expected.append(pairs[char])
        elif char in closing:
            if char != expected.pop():
                return None
            if not expected:
                return index + 1
        index += 1
    return None


def final_json_object(text, *, top_level_only=False):
    """CLI judge 的回答常带 ```json 围栏或前后说明：取最后一个完整的顶层 JSON 对象。
    返回 (对象或 None, 最后是否写坏/截断)。最后一个像对象的片段解不开时一律不回退到前面的旧对象（R2）：
    截断（文本在对象里结束）、配平但不是合法 JSON（如 Python 字典）都算写坏；写坏片段里嵌着的完整对象不算顶层。
    model 模式即使遇到畸形数组、花括号或字符串，也按其整体边界跳过，仅在顶层选对象。
    明确坏掉的最后一个对象候选不回退。judge 保留原花括号识别口径。"""
    def next_start(start):
        if not top_level_only:
            return text.find("{", start)
        match = JSON_VALUE_START.search(text, start)
        return match.start() if match else -1

    decoder, found, broken, index = json.JSONDecoder(), None, False, next_start(0)
    while index != -1:
        try:
            value, end = decoder.raw_decode(text, index)
            if isinstance(value, dict):
                found, broken = value, False
        except ValueError:
            opening = text[index]
            if opening == '"':
                # 即使引号内转义有误或截断，也不能把其中的花括号当顶层对象。
                index = next_start(QUOTED_SPAN.match(text, index).end())
                continue
            object_candidate = opening == "{" and (
                OBJECT_START.match(text, index) or (top_level_only and NUMERIC_OBJECT_KEY.match(text, index))
            )
            if top_level_only and opening == "{" and not object_candidate:
                key = UNQUOTED_OBJECT_KEY.match(text, index)
                object_candidate = key is not None and key[1].isidentifier()
            if not top_level_only and not object_candidate:
                index = next_start(index + 1)
                continue
            end = _container_end(text, index, top_level_only=top_level_only)
            if object_candidate:
                found, broken = None, True
            if end is None:
                break
        index = next_start(end)
    return found, broken


def object_output(value, schema=None):
    if isinstance(value, str):
        value = json.loads(value, parse_constant=lambda s: (_ for _ in ()).throw(ValueError(s)))
    if not isinstance(value, dict):
        raise RuntimeFailure("invalid_output", "输出必须是 JSON 对象")
    if schema is not None:
        Draft202012Validator.check_schema(schema)
        try:
            failed = any(True for _ in _schema_validator(schema).iter_errors(value))
        except Unresolvable as e:
            raise RuntimeFailure("invalid_output", f"schema 引用解析不了（只认仓库自带契约）：{str(e)[:200]}") from None
        if failed:
            raise RuntimeFailure("invalid_output", "输出未通过 output_schema")
    seen = validated_outputs.get()
    if seen is not None:
        seen.append((value, schema))
    return value


def schema_errors(value, schema):
    return list(_schema_validator(schema).iter_errors(value))


TOKEN_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "total_tokens")


def usable_number(value):
    """用量里"可用的数"的唯一判定（P1，2026-11-12）：非 bool 的 int/float、非负、有限。
    正无穷、NaN 不可用；超出 float 范围的超大整数（math.isfinite 会抛 OverflowError）也不可用。
    add_usage、usage() 与各后端的 cost 都走这里：不可用就丢弃并告警，不抛异常。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def usage(value):
    """宽松解析 backend 上报的 usage 遥测：数值取整，bool/负数/非有限数/未知键丢弃；
    cost 必须带合法 currency 才保留。不是对象返回 None。遥测不合规不该否决已完成的实际工作。"""
    if not isinstance(value, dict):
        return None
    out = {}
    for key in TOKEN_USAGE_KEYS:
        v = value.get(key)
        if not usable_number(v):
            continue
        out[key] = int(v)
    cost = value.get("cost")
    currency = value.get("currency")
    if (usable_number(cost)
            and isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency)):
        out["cost"], out["currency"] = cost, currency
    return out


def check_process(proc, kind="exit_code"):
    if proc.timed_out or proc.idle_timed_out:
        raise RuntimeFailure("timeout" if proc.timed_out else "idle_timeout", "子进程超时",
                             stderr_digest=digest(proc.stderr))
    if proc.killed or proc.exit_code < 0:
        message = "后代进程持有管道，已强制回收" if proc.killed else "子进程被信号终止"
        raise RuntimeFailure("killed", message, exit_code=proc.exit_code,
                             stderr_digest=digest(proc.stderr))
    if proc.exit_code:
        raise RuntimeFailure(kind, "子进程执行失败", exit_code=proc.exit_code,
                             stderr_digest=digest(proc.stderr))


def as_text(value):
    """模板展开后供文本接口使用；容器保留 JSON 结构。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")) if isinstance(value, (dict, list)) else str(value)


def _secrets(env):
    return tuple(sorted({v for k, v in env.items() if k not in BASELINE_NAMES and isinstance(v, str) and len(v) >= 8},
                        key=lambda s: (-len(s), s)))


def redact(value, env, *, numbers=True):
    """放行的长环境值转摘要；短值和宿主基线（PATH/LANG/TMPDIR/HOME/USER/LOGNAME）保留。
    按 JSON 解码语义认秘密（redaction.py）：JSON 行按结构解码、递归脱敏、改过才重新序列化；普通文本、半截行与
    解析不了的部分按逐层反转义的视图定位原文写法，嵌套 JSON 的混合转义（\\u005c 写出的转义反斜杠）也算（R3）。
    数字的写法里含秘密的换成摘要字符串（numbers=False 只给 progress 这类有类型的遥测：它们不来自节点输出）。"""
    secrets = _secrets(env)
    if not secrets:
        return value
    return redactor(secrets).value(value, numbers=numbers)


def drop_secret_numbers(mapping, env):
    """有类型的数字遥测（后端上报的用量）：写法里含秘密的项整项丢掉（不改类型、不破坏事件契约），返回 (留下的, 丢掉的键)。"""
    secrets = _secrets(env)
    if not secrets or not mapping:
        return mapping, []
    found = redactor(secrets)
    dropped = [key for key, value in mapping.items() if found.number_secret(value) is not None]
    return ({key: value for key, value in mapping.items() if key not in dropped}, dropped) if dropped else (mapping, [])


def redact_output(value, env):
    """节点输出脱敏，另外返回被换成摘要的数字所在的 JSON 路径（键已脱敏）；调用方据此提示并核对输出契约。"""
    secrets = _secrets(env)
    if not secrets:
        return value, []
    changes = []
    return redactor(secrets).value(value, changes=changes), changes


async def write_artifacts(directory, contents):
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    for name, text in contents.items():
        # 诊断文本保留代理项的可读转义，严格 UTF-8 的判决与结果通道不变。
        (root / name).write_text(text, encoding="utf-8", errors="backslashreplace")


async def remove_file(path):
    Path(path).unlink(missing_ok=True)
