# Loop v4 · 本机事件表与独立验收

只用 [v4 启动流程](V4.md) 打开原工作区。命令前缀为 `py -3.12 -m scripts.desktop_loop_v4`。v3 事件留在原账本，不能用 v3 客户端记 v4 事件。

## 真实版本与工作区

- R4 是首次工作流发布的完整提交号，固定不动。P 是本次研发的唯一父提交，初始为 R4。B 是上一接受版本。C 是本次实际测试的候选。研发后可能 P=C 且 B≠P。提交号均为 40 位小写十六进制。
- D 为预览的 64 位计划摘要，不能证明包版本。A 是网页预览给出的 32 位下单编号，N 是每次正式委托单独生成的 32 位随机编号。均为小写十六进制。跨周期禁用已消耗的标识。仅在本机保存 A 和 D。
- v4 在 `runs/desktop-loop/v4/journal.json` 独立追加事件。保存旧账本的规范化摘要，重放时检测旧历史漂移。禁止重新建账领额度。原始 ZIP、题面、代码、模型输入和日志不进入事件。
- `status` 只读，查看 phase、revision、v3、head、base、initial_base、next_technique、proof_fields、remaining、active、launchable、slots 和 history。旧技术名可能仍在 technique，下一次 develop 只用 next_technique。`watch` 只读原 A，不写账或启动任务。可显式附原 A。状态和网页必须相互核实。
- `draft <R4>` 仅在 v3 已结案且 v4 为空时生成草案。脚本继承两个同 D 槽位上各自的 B 参考，禁止手填替代。签发授权由用户启动词决定。单次启动的上限为 2 个槽、3 次研发提交、6 批、60 份作答。孤立计量复核也扣批。一个工程修复占一次提交。下一组双槽放不下时收齐在途后结案。
- `record <本机JSON路径>` 使用 UTF-8，输入一个事件对象，恰含 event、at 和下表字段。at 为最新整数 revision。核对退出码 0、recorded=true 和新 revision 才能执行对应动作一次。其他命令均 recorded=false。写失败先 status、查原意图及真实回执，禁止直接用新 revision 重放。文件锁和原子写入保护本地账本，外部动作仍需核对。
- `prompt` 只读待发 N。仅当刚成功登记 develop 或 ask 且尚未发出时，按[交接说明](V4-PROMPTS.md)补证据并发送。已发或状态未知时不重发。

## 事件定义

| event | 另需字段 | 核对 |
|---|---|---|
| start | rules, head, previous, previous_revision, base, parallel, batches, commits, authorized, idle | 用原 draft 对象。只将 authorized 和 idle 在核实后设为 true。整个 v4 只允许一次 |
| develop | parent, nonce, technique, target | parent=P，nonce=新 N，technique=next_technique，target 固定 completion。先占一个研发提交 |
| code | receipt, remote, parents, scope_verified | receipt 为回复末行原对象。成功要求 READY_FOR_RETEST、remote=C、parents=[P]、scope_verified=true。实际检查提交和两份差异后记账 |
| code（未产出） | receipt, remote, no_pending | 只接受 BLOCKED、commit=null、remote=P、确认无在途提交 no_pending=true。仅允许补证后修订一次，用新 N、同技术同目标。第二次失败进入 HOLD |
| launch | slot, job, head, loaded, plan, tested, exclusive | slot 是 launchable 内的整数 1 或 2，job=新 A，head=loaded=C，plan=D。tested=true 且 exclusive=true 表示预检通过、Portal 仅由本 DSH 调度，可与同版另一槽并行。预留即扣一批十份作答 |
| received | job, head, plan | 已核 A、C、D 后转 TRACK。不能由请求丢失推断未下单 |
| readback | job, head, plan, missing | 仅原作答回读确有缺失时 missing=true。每 A 一次，记账后只补取原记录，不换 A。保留原结果 |
| report | job, head, plan, audited, rows, proof, comparable | job=A，head=C，plan=D。终态与计量均核验才 audited=true，独立填可比性。技术门槛由 proof 计算，拒收手填 evidence |
| fault（预检） | head, cause | 尚未下单时发现可复现缺陷，head=C，cause=preflight |
| fault（终态） | job, head, plan, cause, terminal | 已核 terminal=true。cause 为 local_defect、external 或 isolated_meter。孤立计量另须 other_nine_ok、later_healthy、isolated、no_independent_regression 都有证据且为 true |
| undelivered | job, confirmed_unsent | 仅 RESERVED，已从本机和平台确认未发出。true 时只一次原 A 送达。研发或诊断未送达用 id=N 替代 job，仍需 confirmed_unsent=true |
| ask | parent, nonce | DIAGNOSE 或 SUPPLEMENT。parent=P，新 N。两槽已终态后联合诊断，或尚未下单的预检故障 |
| advice | receipt | 原回复最后一行。DIAGNOSED、对应 N、base=P、commit=null。按下节处理 |

## 从原始回执到 report

每槽 rows 沿用[五题事实表](JOURNAL.md#五题事实表)，题号 T1–T5 各一次。passed 是平台原判，verified 是执行核验，timeout 需核对真实退出，paired 是双方执行核验。保留原 T6 的 chain 字段，**它不参与 v4 技术计数**。在本机按用例身份核实 p2p_new_failure。终态、来源、原生表现、未计量和窗口拒绝逐一核实，不能把超时后平台判过当作正常完成。工程异常按 fault 处理。

proof 为同槽五个对象，按 id 匹配，不按数组位置。数字均为整数，布尔值不能用 0、1 或字符串代替。步号使用 1–400，0 仅表示确认未发生。技术证据未知写 null，保留原分母，不能补造或改成 false。缺字段、额外字段和重复题号均拒收。

| 项 | 必需字段 | 形成有效链的条件 |
|---|---|---|
| 每题公共字段 | id, eligible, last_change_step, verified_test_step, done_step | 本题适用，双组执行核验均通过，0 < 末改 < 当前补丁整套通过 < 合法交卷 ≤ 400 |
| 技术 T3 | plan_step, first_change_step, adopt_step, source_verified | 0 < 实际送达计划 ≤ 首改 ≤ 可证实的采用 ≤ 末改，公开入口与跨模块依赖经原文核实 |
| 技术 T7 | answer_step, adopt_step, claim_verified | 0 < 追问答复交付 < 修改采用 ≤ 末改，采用时跨区声明已核实、无冲突且仍有效 |
| 技术 T1 | archive_step, reuse_step, version_verified, saved_input_tokens | 0 < 已完整送达并登记 < 同版复用并用于修改 ≤ 末改。按方案核实版本与回读地址，同请求估计毛差 1–200000，不能当作账单或净节省 |

示例仅展示技术 T3 的一行格式，实际填写必须回到同一作答、同一条证据链。不得沿用示例数字。

```json
{"id":"T1","eligible":true,"plan_step":2,"first_change_step":5,"adopt_step":8,"source_verified":true,"last_change_step":20,"verified_test_step":22,"done_step":23}
```

按 [V4-PLAN](V4-PLAN.md) 核实真实投递、原文版本和采用关系。不能因启用功能或改到同名文件就填 true。proof_fields 显示本轮完整字段表。每槽 report.capability 展示 eligible、unknown、chains、linked_gains、chain_ids、gain_ids、reasons 等。t6_chains 和 t6_linked_gains 仅供历史对照。

## 验收与恢复

1. 每槽单独要求十份回收、原始身份核验通过、未计量和窗口拒绝均为零、数据可比。每题原判过保持，无新增 p2p 失败，超时不增且最多 2/5，有效配对不减且至少 2/5，**正常且整题通过比该槽最近接受的 B 至少多 1 题**。逐题 f2p 下降单独列为风险。
2. 该槽还须有至少 2/5 条有效技术链，且其中至少一题相对同槽 B 的同题 f2p 通过数增加（分母不变），或该题从未正常完成并判过变为正常完成且判过。无链、无关联或对照不可比均不能推进 B。两个槽独立过关才接受。history 保留各次判定和当时的 before、after，不能把拒绝的提交当成下一轮比较基线。
3. IMPROVED 自动推进 B 和路线。REGRESSION 或 INCONCLUSIVE 保留 B，先诊断，收到 RESELECT 转入下一项。禁止降门槛、把失败槽剔除、重跑碰运气或回到原策略。v4 不使用旧 CORRECT 动作。最后一轮额度用尽则直接 FINALIZE，按同样口径写复盘。
4. READ 只允许从原材料补证一次，随后重新 ask。FIX 只对已定位的本仓故障作一次 REPAIR，维持技术和验收条件。RETEST 只对一个孤立原生计量异常槽，参考[恢复要求](RECOVERY.md)，本槽另取全新 A 且同 C 同 D，独立保留原结果。已经完成的另一个槽不能重跑。不得用复核消除独立确认的质量回归。STOP、重复未解决故障或无法确认的外部问题进入 HOLD，保留现场。任何恢复都不能突破额度。
