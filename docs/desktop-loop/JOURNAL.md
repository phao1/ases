# DSH 本机决策与记账

从原仓库根执行，使用 Python 3.12 和标准库。工具只读写本机事件账本，不会读取源码之外的用户配置，也不操作 Git、平台、模型或浏览器。先由 DSH 按 [启动步骤](DSH-START.md) 核实事实。只有用户指定的一处原工作区、一份账本和一个调度者，禁止切换副本重新分配额度。

```powershell
$env:PYTHONPATH="$PWD\src"
$env:PYTHONUTF8="1"
py -3.12 -m scripts.desktop_loop --cycle quality-v1 status
py -3.12 -m scripts.desktop_loop --cycle quality-v1 record runs/desktop-loop/v2-input.json
```

- `status` 不写文件。 `record` 读取一个 UTF-8 JSON 对象（允许 BOM），核对并重放历史，使用排他锁和原子替换更新 `runs/desktop-loop/v2/quality-v1/journal.json`。输入文件可在每步重新生成。旧版 session 只用于核对与迁移，不覆盖。原始资料、证据表和预登记另存本机，与账本按 A 或 N 关联。
- 每个事件恰含 `event`、`at` 和下表指定的全部字段。`at` 必须为刚读到的整数 revision，首次为 0。成功时退出码 0，单行 JSON 含 `recorded:true`、新 revision、phase、verdict、remaining 等。status 总是 `recorded:false`。失败返回 2 和固定错误码，先读状态，检查输入与回执，不改历史、不重置。
- `verdict` 为最近一次结果，`report_job` 绑定其报告，`phase` 给出下一步。base=B，head=P，candidate=C，rules=R，plan=D，job=A，nonce=N。Git ID 为 40 位、D 为 64 位，A 和 N 为 32 位，均为小写十六进制。N 由 DSH 新生成，A 和 D 只从 Portal 预览读取。手机号、地址、任意文本、路径和日志都不进入事件。
- `ask`、`develop`、`launch` 是发出动作前的意图。提交意图占用一个提交名额；下单意图立即占用一批和 10 份作答。结果不明时保持预留。失败或 partial 不返还已使用额度，提交不因未部署而退款。

## 初始事件

| event | 附加字段 | 规则 |
|---|---|---|
| adopt | rules, previous, base, plan, history_verified, jobs, reference, rows | 仅 quality-v1。按 RECOVERY 第 1 节核实后，rules 填新 R，previous 填旧规则提交，base 填原 B。history_verified 为 true 表示两批归属、计量结论、时间顺序、无在途和预算均已核清。jobs 是 EXP-002、003 的 A 数组，reference 来自 EXP-001，rows 来自已审计的 EXP-003。须实际存在 p2p 回归。自动导入已用额度并进入 DIAGNOSE |
| start | rules, head, base, plan, reference, batches, commits | 仅用户另行授权的 quality-v2 或后续新周期。batches、commits 为 1 到 10 的整型上限。先核实最近接受版本和它的五题参考，核对未接受差异清理方案。新周期不继承候选成绩 |

旧状态曾出现但 journal 缺失、账本损坏、出现不明的 A 或最新远端与预期不符时，先从本机只读对账恢复。禁止借 EMPTY 清空历史。迁移后核实 `verdict=REGRESSION`、`phase=DIAGNOSE`、`remaining={batches:1,attempts:10,commits:2}`。不消费第三批去重跑 EXP-003。

### 五题事实表

reference、rows 各含五行，id 为 T1 到 T5，各一次。示例只是字段格式。

```json
{"id":"T1","f2p":[3,3],"p2p":[4,4],"passed":true,"verified":false,"timeout":true,"paired":false,"chain":false}
```

- 测试分组为 [通过数, 总数]。passed 是平台原判题，verified 是 ASES 本次执行核验，timeout 是证实的 ASES 执行超时，paired 是同题两组都通过执行核验。核验成功不能与超时并存。控制组不同步时保留分母。基准已有 p2p 失败时还需按用例身份核实本次是否出现新失败，填 `p2p_new_failure` 布尔值。
- chain 由 DSH 依据原始终态和回执计算。要能核实同一具名用例、同一命令、真实失败、其后修改、修改后通过，且 current_pass_step 大于 last_change_step。静默汇总、模型自述或历史通过都不算。只有 reference 可省略 chain。缺证据不填 false 或 0，走回读。
- 所有布尔值必须是真实 JSON 布尔值。不得把字符串或数字充当布尔值。各行和回执只允许约定字段。

## 事件顺序

| event | 附加字段 | 独立核实后记录 |
|---|---|---|
| ask | parent, nonce | parent=P。先预检和记意图，再发只读诊断 |
| advice | receipt | 原诊断末行 JSON 对象。READ 只补一次再 ask；CORRECT 进入同目标纠正，连续两次纠正不成功转 RESELECT；FIX 一次工程修复；RETEST 一次同代码计量复核；RESUME 补取原作答；STOP 进入 HOLD |
| develop | parent, nonce, technique, target | 新 N，parent=P。technique 为 T1 至 T8，target 为 T6、completion 或 observation。首周期本次固定两者都是 T6。CORRECT、REPAIR 和补证后的修订委托不得更换目标。RESELECT 换技术，不能用观测替代质量 |
| code | receipt, remote, parents, scope_verified | 正常推送后，原研发回执对象，远端完整新 SHA，唯一父提交数组 [P]，核对 P 和 B 两份差异后填 true。预留转已用，P 移动，B 不动 |
| code | receipt, remote, no_pending | 仅研发回执为 BLOCKED、commit 为 null、远端仍为 P 且确认没有在途提交时填 true，解除该预留，允许一次补证后新 N |
| launch | job, head, plan, loaded, tested, idle | job 为新 A，head 和 loaded 分别为远端和已加载的完整提交，均应为 C，plan=D，离线测试通过和无冲突均为 true。记录成功才点击一次 |
| report | job, head, plan, audited, rows, evidence, comparable | 原 A、实测 C、原 D。audited=true 表示已终态、10 份作答身份、归档、窗口和计量审核完成，无未解除工程阻塞。evidence 表示预登记的附加技术指标和反例均获证据支持，comparable 表示归因条件成立。按 README 的规则判定，只有接受才移动 B |
| fault | 见下表 | 在预检或跟踪中遇可核实的工程问题，保留旧批次。不能用来覆盖可信质量回归 |
| undelivered | id, confirmed_unsent | 仅 WAIT_DIAGNOSIS、WAIT_CODE 或 TRACK。若能从本机动作记录和目标侧共同证明动作从未发出、无在途，使用原 N 或 A 记一次 true 后按原内容送达，不能换标识或重复占额。仅查不到记录不构成证明。仍有歧义不得重发 |

### 工程事件

| cause | 与 cause 一起填写 | 适用条件 |
|---|---|---|
| preflight | head | 候选 C 尚未下单，预检有可复现的离线问题 |
| readback | job | 同一 A 回读缺失，可在最后一批补取一次，不消耗新批次。恢复后仍用原 A 交 report |
| local_defect | job | 确定性工程故障，需最小反例 |
| isolated_meter | job, terminal, other_nine_ok, later_healthy, isolated, no_independent_regression | RECOVERY 的孤立原生计量例外。五个布尔值必须逐项核实且全为 true，孤立包括无持续故障、无其他阻塞。不得用于普通质量问题 |
| external | job | 未消除的外部阻塞，保留现场 |

### 当前交接示例

以下仅示意完成 adopt 后的顺序。将 P 和 N 换成已核实的完整值，at 逐次从实际输出取得。第二项必须使用真实回复。第一个 N 与第二个 N 不同。

```json
{"event":"ask","at":1,"parent":"<P>","nonce":"<N1>"}
```
```json
{"event":"advice","at":2,"receipt":{"nonce":"<N1>","state":"DIAGNOSED","base":"<P>","action":"CORRECT","commit":null}}
```
```json
{"event":"develop","at":3,"parent":"<P>","nonce":"<N2>","technique":"T6","target":"T6"}
```

等候期间只读 status 与对应外部进度。收到代码且完成核验才记录 code。回复丢失时不能用示例代填。可参考 `tests/test_desktop_policy.py` 的全流程合成回放，禁止将测试数据用于真实预算。
