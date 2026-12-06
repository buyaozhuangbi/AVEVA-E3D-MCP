# BRAN 与设备喷嘴连接

`e3d_piping_nozzle_connect` 对明确指定、已经就位的 BRAN 头或尾执行原生 CONNECT。它使用独立的预览、修订号和执行回执，不修改原生路线创建工具保持 HREF/TREF 未连接的合同。最多一次指定 8 项连接；同一 BRAN 可分别指定头尾，每个喷嘴只允许使用一次。

```json
{
  "links": [
    {"branch_refno": "=1/100", "branch_end": "head", "nozzle_refno": "=1/200"},
    {"branch_refno": "=1/100", "branch_end": "tail", "nozzle_refno": "=1/300"}
  ],
  "position_tolerance_mm": 0.01,
  "direction_tolerance_degrees": 0.1,
  "dry_run": true
}
```

REF 必须是规范数字引用，不接受名称、通配符或 PML。位置容差范围 0.01–1 mm，方向容差 0–1°；口径比较固定为 1e-6 mm。工具先读取 BRAN 原生 WORLD 头尾、PSPEC、NOZZ 的 P1 和 CREF，以及各目标数据库身份和可写状态。需要支持 BRAN 头尾观察的新版 Addin；旧 bridge 或字段缺失时拒绝准备，不回退成格式化空间文本解析。

只接受同一个实际 Design 数据库的 BRAN 与 NOZZ，并核实数据库号、extract、名称和类型，以及已知可写、未锁定和 SDK update permission。完整 MDB 身份扫描中目标数据库号必须唯一；重复数据库号或 extract 歧义会拒绝准备。只有所选 HREF/TREF、喷嘴 CREF/PCREF 明确为空，PSPEC 已解析、几何和标称口径匹配时才准备。HDIR/TDIR 均须与 NOZZ P1 的 PDIR 同向；管道从头到尾的尾端行进切线则与 TDIR 反向。连接工具不移动设备、不调整已建路线来就位。

成功预览提供生成的完整 PML、源码哈希、`revision` 和 `expected_session_id`。预览检查原生编码，不证明 PML 已在当前工程执行成功。保持相同参数执行时，追加：

```json
{
  "dry_run": false,
  "expected_revision": "预览返回的64位小写十六进制修订号",
  "expected_session_id": "预览返回的会话ID",
  "request_id": "调用方生成的规范UUID"
}
```

执行还需要 `E3D_MCP_ALLOW_COMMANDS=true`。重新读取并核对修订号后，生成宏在第一条 CONNECT 前重新检查整个批次，在各条连接前再次检查项目/MDB、数据库名称/类型、可写属性及占用引用。喷嘴 `PCREF[1]` 必须仍为四值数组且前两个 DBREF 整数为零。使用原生 `CONNECT PHEAD/PTAIL TO P1 OF 数字REF`，不直接改写连接引用。CONNECT 本身会更新头尾属性及双方引用，Head 还可能自动选择首段管材；不自动补法兰、垫片、保存或调整视图。

宏执行完成后，工具重新读取双方，核对 BRAN 的 HREF/TREF、喷嘴 CREF/CEND、NOZZ P1 PCREF 已赋值且可解析、WORLD 几何、口径及连接代码。每个链接同时返回 `nozzle_pcref_state=resolved` 和原生 PCREF 四整数、解码目标；PCREF 是独立的点级引用，不会假设它必须直接指向 BRAN，因为有效连接可能经过 GASK 或隐式 TUBI。PCREF 解析成功不表示其目标符合目录或工程要求。工具还比较未选端点、PSPEC、成员身份和顺序，并报告 HSTU 前后变化；HSTU 改变时 `side_effect_review.review_required=true`。只有独立读回通过才返回连接已核实；宏完成消息本身不能替代读回。完整观察后比较失败仍保留 `readback`，便于恢复分析。`route_geometry_verified=false`，因为不验证所有组件姿态、隐式管材目录和长度。原生数据库故障立即停止后续观察。

观察中途失败时，`readback_diagnostics` 保留已经返回的原始回执、已读 BRAN、已检查链接、当前阶段和上下文边界。它的 `complete`、`context_consistency_verified`、`execution_history_verified` 为 false；已检查链接不证明提交顺序或整批连接状态。根据该证据和原 UUID 查询执行日志，再做独立只读核验，不自动重放。

批次顺序执行，不能原子回滚。后续项失败时，前序连接可能已经生效；返回提交状态、原生回执和残留未知信息，不自动断开或重放。提交超时或断连时保留 `outcome_uncertain` 和原 UUID/session，先使用 `e3d_pml_script_status` 查询原执行，不用新 UUID 自动重试。进程内请求表和会话内原生日志防止重复提交，但不提供跨 E3D 会话永久幂等。

`e3d_piping_nozzle_connection_verify` 使用相同的 `links`、容差和必填 `expected_session_id`，独立只读检查当前双向连接；可附加原预览的 `expected_plan_revision` 绑定计划中的端点几何、匹配的 BRAN/NOZZ 连接代码、PSPEC 和完整数据库身份（名称、数据库号、extract 号、类型）。上述任一绑定字段变化都会使计划绑定失败。它不重放 CONNECT，也不证明连接由某次历史请求创建。只读核验不需要命令权限。

在[建模工作流](modeling-team-workflows.md)中可使用 `operation=piping_nozzle_connect`。已有元素传显式数字 REF；依赖前序路线创建的 BRAN，可在链接条目中用 `branch_task_id` 替代 `branch_refno`。协调器从已核实的输出中选择 BRAN，再独立刷新连接预览和修订号。连接完成使用本工具的专用核验，不复用要求 HREF/TREF 为空的路线创建核验。

此版本不支持 BRAN→BRAN、任意组件 P-point、改接已有连接、跨数据库连接或 inter-DB 宏。读取和宏内保护均不是数据库锁，连接核验也不等同于目录适用性、压力等级、管外径净距或设计标准审核。

原生命令和引用语义依据 AVEVA E3D 2.1 的 [CONNECT 手册](https://help.aveva.com/AVEVA_E3D_Design/2.1/DRMPGC/DRMPCM24.09.04.html)、[连接一致性检查](https://help.aveva.com/AVEVA_E3D_Design/2.1/DRMPGC/DRMPU33.13.17.html)及[数字 GID 引用](https://help.aveva.com/AVEVA_E3D_Design/2.1/DRMPGC/DRMPGC13.03.08.html)，并结合本机厂商 PMLLIB 和 SDK 核对。离线契约测试不能替代目标工程的实机执行验收。
