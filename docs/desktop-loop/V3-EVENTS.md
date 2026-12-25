# Loop v3 事件表

先读 [启动与续跑](V3.md)。使用 `py -3.12 -m scripts.desktop_loop_v3`。本机唯一账本位于 `runs/desktop-loop/v3/journal.json`。只有 record 追加事件。使用排他锁、完整历史重放、版本号检查和原子写入。禁止手改、删除、复制到另一目录重新分配额度。旧版文件只读。

## 身份和额度

- R3 是本次工作流提交。P 为当前实际远端头。B 为最后接受的质量基线。C 为本轮唯一候选。三者有可能不同，均使用 40 位小写十六进制完整值。
- 每项计划 D 是 Portal 预览的 64 位小写十六进制摘要，不能代替 C。A 为一次独立下单的 32 位小写十六进制请求编号。N 为另行随机生成的同长度研发或诊断编号。A 和 N 不能重用。仅在本机保存 A、D 和平台回执。
- `plans` 是每轮固定的有序数组，每个元素只有 `plan`、`reference`，分别为 D 和[五题事实表](JOURNAL.md#五题事实表)。`slot` 从 1 开始。每轮最多 10 个槽，每槽 1 个 paired5 批次。初次同 D 重复必须使用同一参考。接受后按槽更新各自参考，保留各次独立波动。若没有不同 D 对应的真实参考，请只用已核对的 D。
- `parallel` 是同时在途的独立 A 上限，1 到槽数。每周期 `batches`、`commits` 各为 1 到 10，按授权填写。每次 launch 立即扣 1 批和 10 份作答。RESERVED 同样占并发位，失败和中断不返还。允许的孤立计量复核也计一批。开始研发前须有足够额度验证整轮。每次 develop 先占一个提交，核实未产生任何提交才可解除。没有自动续期。
- 同一轮内只有 `launchable` 中的槽可预留。每次点击前重新读取 revision 和计划，不用上次的旧列表并发写账。active 包含全部 RESERVED 和 TRACK 的 A。每次写成功按返回的新 revision 继续。
- status、watch、draft 成功均为 `recorded=false`。record 成功为 `recorded=true`。错误返回退出码 2 和固定码，先查 status 与真实回执。过期事件不用新 revision 直接重放。只有确认未发出时才可按下表处理。

## 事件

所有输入恰好包含 `event`、`at` 和下表列出的字段，布尔类型用 JSON true 或 false。不要把任意文本、路径、题面或日志写入账本。

| event | 必填的其他字段 | 执行与核对 |
|---|---|---|
| start | rules, head, base, plans, parallel, batches, commits, authorized, idle | 仅首个 EMPTY 或上一周期 FINALIZE 且用户另行授权时用。首次优先用 draft。已完成 v2 的 B 与同 D 参考不能被改写。authorized 和 idle 均须核实为 true |
| develop | parent, nonce, technique, target | PLAN、CORRECT、REPAIR、RESELECT 或 SUPPLEMENT_CODE。parent=P。技术 T1 至 T8。目标 T6、completion 或 observation，按原单变量规则预登记。等待 WAIT_CODE，禁止并行研发 |
| code | receipt, remote, parents, scope_verified | 按 [CODEX 模板](CODEX.md) 核唯一回复及新提交。remote=C，parents=[P]，scope_verified=true。P 更新为 C。进入 PREFLIGHT，各槽重新排队。若仓库未产出，改用 v2 的 receipt, remote, no_pending 形式 |
| launch | slot, job, head, plan, loaded, tested, exclusive | 该槽预览的全新 A 和 D，head=loaded=C。tested=true 表示离线通过。exclusive=true 表示当前 Portal 归唯一 DSH，只有本轮登记的同 C 在途任务，不要求同轮其他 A 先完成。进入 RESERVED，记账成功才提交 |
| received | job, head, plan | 返回的 A 和原 A 相符或原 A 可查，已核 C、D。只表示 Portal 已接收。转 TRACK，立即推进其他槽 |
| readback | job, head, plan, missing | 仅原作答回读材料缺失，missing=true。每个 A 最多一次，先记再补取，不新下单。等待原回执更新后再审核 |
| report | job, head, plan, audited, rows, evidence, comparable | 已核实终态、A/C/D、10 份作答归属、计量、窗口和原始归档，audited=true。rows 为该 A 的五题事实，evidence 与 comparable 分别标技术证据和可归因性。每个 A 仅交一次。证据不足不得编造分数 |
| fault | job, head, plan, cause, terminal | 仅已回收的终态工程异常，terminal=true。cause 可为 local_defect、external 或 isolated_meter。最后一种还须 other_nine_ok、later_healthy、isolated、no_independent_regression 全为 true。单个 GET 失败、长时间无变化均不能证明终态 |
| fault（预检） | head, cause | 尚未开始本轮下单且预检本身失败时用，cause=preflight |
| undelivered（任务） | job, confirmed_unsent | 仅 RESERVED。以本机和平台两端证明原 A 未发出，确认 true 后至多一次原 A 原请求送达。身份不明时保留预留。页面生成了不同 A 时禁止改用新 A |
| ask / advice | parent, nonce / receipt | 同轮终态收齐再联合诊断。DIAGNOSE 或 SUPPLEMENT 记 ask。WAIT_DIAGNOSIS 记 advice。研发和诊断的 undelivered 用 v2 的 id, confirmed_unsent |

允许交付给仓库的正式文字沿用 [CODEX](CODEX.md) 的保密边界与末行 JSON。开发阶段仅有一个 N。不得同时给两个仓库会话提交代码请求。

## 轮次判定与恢复

- 每个槽各自调用原质量规则。任一 REGRESSION 保留回归，任何 BLOCKED 或 INCONCLUSIVE 都不允许接受。只有各槽都通过各自预登记门槛，最后一份终态回执才能使 B 变为 C。观测任务只接受观测价值。提前收齐的单槽结果不得驱动代码更改。
- 例如 3 槽、并发 2 时，先为 1 和 2 分别登记并提交。2 先完成就交 2 的 report，给 3 下单。1 和 3 继续跟踪。旧回执不能写入新槽。3 先出现回归也要收完 1 的原任务，再统一诊断。
- 恢复动作遵守 [RECOVERY](RECOVERY.md) 的工程条件。单项缺失回读在 TRACK 内执行 readback。单个孤立计量问题经联合诊断允许 RETEST 时，仅原问题槽预留新 A，先前 A 留在事件历史，复核不与旧作答拼接。其余已审核槽不能重新下单。复核未解除、多个独立阻塞或外部故障按 HOLD 保存现场。
- 研发回执 BLOCKED 先核实 Git 和在途状态，再执行 SUPPLEMENT_CODE。质量不达标由诊断提出一次 CORRECT，连续两次纠正不成功时 RESELECT 换方向，不能降低原目标。无足够下一轮额度时 FINALIZE，保留所有已扣名额并归档。
- 在同一个工作区使用同一份账本恢复，先处理在途操作。watch 只反映 Portal 当时返回的数据。判题、执行核验和是否使用 Worker 必须另外核对。模型和工具计数、日志字节未知时保持 null。原始材料不得发出或入 Git。
