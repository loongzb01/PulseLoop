# PulseLoop 的设计与扩展

## 1. 用户决定目标

用户描述需求，模型选择步骤和工具。交互模式下，先确认设计，再确认编译和回读后的实际执行顺序。

## 2. 程序决定流程

普通依赖边构成有向无环图。失败时可回到声明过的步骤，使用有限的返工次数。

## 3. 验证与接纳

执行者交付候选结果，检查器验证明确的规则，独立评审检查业务意图。显式配置审批步骤时，流程暂停等待人作决定。

## 4. 恢复与回放

每个步骤记录输入和结果。重放事件可以查看原有记录，无需调用模型。恢复运行会重新执行未完成的工作。

## 5. 外部程序节点

以下示例对应 UI 定位评测中的程序接口。命令从标准输入读取 JSON，并向标准输出写入结果。仅在可信项目中运行经过检查的命令。

```yaml
node_id: ground_coarse
display_name: "VLM 粗定位"
command: {argv: ["python3", "scripts/ground_coarse.py"]}
input: json_stdin
output: json_stdout
timeout_seconds: 120
output_schema:
  required: [found]
  properties: {found: {type: boolean}, x: {type: number}, y: {type: number}}
```

完整的工具配置见 [UI 定位示例](../../evals/fixtures/ui-locate/scripts/ground_coarse.node.yaml)。
