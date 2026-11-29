# 批量管道链接与路径优化

`e3d_piping_batch_route_plan` 一次接收多组管道头尾 P-point，按原生 WORLD 位置和 PDIR 方向计算候选中心线，并在每条路线的候选中排序。最多读取 16 个 P-point、规划 8 条路线；同一设备上的多个 P-point 会合并成一次原生读取。规划过程只读，不创建 PIPE/BRAN，也不连接头尾。

## 输入示例

`head_endpoint_index` 和 `tail_endpoint_index` 是 `endpoints` 中从 0 开始的索引。每个 P-point 在一次批次中只能分配到一条路线；多个路线 ID 必须唯一。公共弯曲半径、最短直管长度和容差为必填项，可在单条路线中覆盖。`lead_length_mm` 可选；省略时使用“弯曲半径 + 最短直管长度”作为弯曲候选两端的切线引出长度，并在结果里回显来源。无弯头的端点直连单独计算，不要求容纳两段引出长度，但仍须满足最短直管和端点方向约束。

```json
{
  "endpoints": [
    {"refno": "=1/410", "expected_type": "NOZZ", "point_number": 1},
    {"refno": "=1/520", "expected_type": "NOZZ", "point_number": 2},
    {"refno": "=1/630", "expected_type": "NOZZ", "point_number": 1},
    {"refno": "=1/740", "expected_type": "NOZZ", "point_number": 1}
  ],
  "routes": [
    {"route_id": "P-101", "head_endpoint_index": 0, "tail_endpoint_index": 1,
     "head_direction_sense": 1, "tail_direction_sense": -1},
    {"route_id": "P-102", "head_endpoint_index": 2, "tail_endpoint_index": 3,
     "bend_radius_mm": 125}
  ],
  "bend_radius_mm": 100,
  "minimum_straight_mm": 50,
  "position_tolerance_mm": 0.01,
  "direction_tolerance_degrees": 1
}
```

`head_direction_sense`、`tail_direction_sense` 分别可选，严格接受整数 `1` 或 `-1`：`1` 表示从头到尾的行进切线与该端点原生 PDIR 同向，`-1` 表示反向。尾端描述进入终点的方向；若已通过原生观察确认两端 PDIR 都朝设备外，常见连接选择是头 `1`、尾 `-1`，不能仅由 NOZZ 类型推断。省略的一端搜索两个方向，显式指定的一端不会回退到反向。结果的 `direction_constraints` 回显允许的方向集合，草案保留选中路线的实际方向。

工具按组件分组读取所选连接点，逐个校验类型、REF、P-point 编号和 E3D 会话上下文，然后搜索无引出点的端点直连，以及引出点间的直接路径和 WORLD XYZ 六种轴顺序路径。候选按中心线长度、弯头数量、折线长度排序；对外每条路线最多显示五个单路线预览，批级 beam search 则组合完整的受限可行候选池（每条路线最多 32 个），最多保留 64 个组合状态。全局选择可能不在五个预览中，结果通过 `single_route_rank` 给出其单路线排名。搜索先减少路线输入折线相交/接触，再比较总长度、弯头数和折线长度。90°弯曲角度才会保留，以符合当前原生落模工具支持的固定 90° ELBO 模板。

组合搜索在同一次调用内缓存候选对的接触计数，避免不同组合状态重复计算同一几何关系；缓存不会跨请求复用原生端点证据。

## 显式障碍物绕行

可在上述请求中追加 `obstacles_world_mm`、`clearance_mm` 和可选 `pipe_outer_radius_mm`：

```json
{
  "obstacles_world_mm": [
    {"min": [400, -100, -100], "max": [600, 1100, 100]}
  ],
  "clearance_mm": 25,
  "pipe_outer_radius_mm": 65
}
```

这些是调用方明确提供的 WORLD 毫米轴对齐包围盒，最多 16 个；每轴必须 `min < max`，坐标范围为 ±1e9 mm。`clearance_mm` 和 `pipe_outer_radius_mm` 可省略，缺省为 0，各自范围 0–1e6 mm；显式提供任一项时必须同时提供非空障碍物。外半径应是已知需要包络的实际尺寸；规划器不把标称口径 PPBO 当作管外径，也不自动推断保温厚度。布尔、非有限数、额外字段和越界输入会在读取模型前拒绝。

规划器把每个盒子向各轴两侧扩张 `clearance_mm + pipe_outer_radius_mm`，先检查所有输入折线线段，再解析检查实际计算出的 90°圆角弧；触碰盒面或位于盒内也会被拒绝。圆弧检查按弧与六个盒面的交点划分角度区间，检查边界及区间内部，避免只采样折线弦段漏掉薄障碍物；数值舍入附近按保守接触处理。扩张后的坐标仍须位于 ±1e9 mm。新增候选尝试从全部扩张盒的整体包络六个外侧平面绕行，每面尝试两种轴顺序，仍须满足头尾方向、90°转弯、弯曲半径和最短直段。带障碍物时每条路线最多评估 80 个候选；未提供障碍物时保留原 32 个候选上限。

`supplied_obstacle_filter` 回显原始盒、扩张盒、外半径、净距及总扩张量；`filleted_arcs_checked` 表示实际进入圆弧检查阶段，`caller_pipe_envelope_checked` 表示按显式外半径检查了保守包络。`pipe_outside_diameter_checked=false` 表示未从原生规格核对实际外径。轴向扩盒会在盒角等处保守拒绝；原来被圆角替代的折线拐角仍参与检查。这不是精确表面间净距或完整 clash 判定。工具不自动扫描模型；输入模型外形变化后需提供新包围盒并重新规划。整体包络绕行是有界启发式搜索，未找到候选不证明空间中不存在路径。

`optimization_complete` 表示所有路线都找到了几何候选；`complete` 和 `success` 只表示本次原生端点读取完整且上下文一致。若原生读取完整但找不到几何候选，路线状态会指出原因，不能据此推断数据库读取失败。

## 路线之间的圆弧与包络间距

可独立追加 `route_pair_clearance`，不要求提供障碍物：

```json
{
  "route_pair_clearance": {
    "clearance_mm": 25,
    "pipe_outer_radius_mm": 50,
    "arc_chord_error_mm": 0.1
  }
}
```

三项均须显式提供；净距和外半径范围各为 0–1e6 mm，圆弧目标弦偏差范围为 0.001–1000 mm。这里的外半径统一应用于本批每条路线，独立于障碍检查的顶层同名参数；不从标称口径推断，也不核对管材目录。两条路线的中心线间距阈值是两个外半径之和再加净距，触碰阈值也会报告。

检查采用中心线实际圆角后的直段与圆弧。每条圆弧按弦高误差界转成包络弦段，圆弧细分最多 64 段；达到上限时仍保留实际更大的误差界，`route_envelopes` 会回显 `capped_arc_count`、`requested_arc_chord_error_mm` 和 `max_actual_chord_error_mm`。候选包络只构建一次，包围盒树先排除远离的段对，同次组合搜索缓存候选对结果。它检查曲线的保守外包络，不是无误差说明的点采样。

开启后，组合搜索先减少“潜在接触的路线对数”，再按原输入折线接触数、长度和弯头数量排序。一个路线对无论命中多少弦段都只计一次，避免细分密度改变目标权重。候选集、beam 和搜索上限保持不变；找不到无提示组合时仍返回候选和提示，不自动放宽净距或生成全空间新路线。

`optimization.route_pair_clearance` 独立返回所选路线对的检查结果。`status=potential_contacts_found`、`potential_contact_pair_count>0` 表示存在保守潜在接触，可能包含误差包络造成的保守提示；每条 `alerts` 提供涉及的路线、元素/弦段和该段对包络间距下界。`lower_bound_mm` 不是测得的整条路线最小净距，也不能证明实际碰撞。所有路线均选中且至少有一对时，`clearance_satisfied_for_supplied_envelopes` 才给出布尔结论；单条路线、读取失败或部分选路时不据此认定整批间距满足。

MCP 入口把该结论回显为 `route_pair_clearance_satisfied`。存在提示且原生读取与选路完整时，入口状态为 `route_candidates_need_clearance_review`；`optimization_complete=true` 仍仅表示选路完成。没有提示只说明本次明确给定的解析包络通过该有界检查，不代表真实模型、支吊架、规格或工程规则已验收。

## 结果范围

默认批内组合会优先减少所选输入折线之间的相交或接触，再比较路线长度、弯头数和折线长度。`batch_interactions` 始终只检查所选 WORLD 输入折线；可选圆弧与管道包络结果位于单独的 `route_pair_clearance` 报告，不能混用二者的结论。工具不读取支吊架、周边模型或实际管外径；接触提示不是碰撞判定。

批量几何草案会给出两端原生 `PCREF` 指派状态：`unset`、`resolved`、`assigned_unresolved` 或 `unknown`。只有端点存在性已核实、PCREF 无读取错误、原始四整数与引用和解码状态一致时才给出已知状态；缺字段、矛盾或该字段/存在性错误均保留 `unknown`。这是链接引用的预检证据，不是端点可连接或工程适用性的结论；`PCREF=unset` 也不能替代 PPCO、口径、规格和数据库连接规则核验。

候选集包括直接路径、有限的轴顺序组合以及启用障碍物后的外包络绕行，因此“最优”是所搜索候选中的排序结果，不是全空间搜索或工程最优证明。工具不验证规格、口径、目录可用性、压力等级或设计标准，也不执行 CONNECT。每次调用都重新读取端点；跨请求不是数据库锁，读过程也不是原子快照。读取中出现原生数据库故障时立即停止后续端点和上下文读取，不继续优化。

## 后续落模

选中路线的 `native_route_create_geometry` 会把端点索引重映射成两端版本，并输出中心线参数，便于后续单条落模请求复用。输入使用 `/NAME` 时，草案 `endpoints` 使用本次绑定的原生数字 REF，`link_preflight.targets.requested_refno` 保留原始输入；无法取得规范数字 REF 时不生成草案。它只是 geometry draft，缺少目标 ZONE、名称、模板 BRAN/ELBO，也没有原生 revision。通过 `e3d_piping_route_create` 预览时，原生创建工具会重新核对端点、规格、模板半径、弯头几何和 TUBI 读回。批量规划不会自动执行这些单条创建，也不会把现有端点连接到新 BRAN；创建后 HREF/TREF 仍保持未连接状态。

需要观察已建 BRAN 的头尾时，可在连接快照中启用[原生头尾观察](piping-branch-endpoints.md)，读取 WORLD 下的 HPOS/TPOS、HDIR/TDIR、毫米口径和类型化 HREF/TREF/PSPEC。它提供独立观察，不把 BRAN 的 PH/PT 当作本批量工具的普通 P-point 索引，也不自动 CONNECT。

已创建且头尾几何匹配的 BRAN 可使用独立的[设备喷嘴连接工具](piping-nozzle-connect.md)预览并提交显式连接。`native_route_create_geometry.nozzle_connect_handoff` 对两个 NOZZ P1、头行进方向 `1` / 尾行进方向 `-1` 且兼容原生落模的选中路线提供 `link_templates`；创建后必须在每项补入明确的新 BRAN 数字 REF，再做独立连接预览。其他 P-point 或方向不会生成链接模板。交接信息不证明端点可连接，也不授权写入。新建路线的未连接状态核验与连接后的核验分别使用相应工具。

也可以把落模和连接作为[建模工作流](modeling-team-workflows.md)中的相邻任务：先提交 `piping_route`，再提交 `piping_nozzle_connect`，通过每项 `links[].branch_task_id` 绑定前序路线。工作流从创建回执中精确选择唯一 BRAN，拿到真实引用后重新预览连接；不会把 PIPE 的引用当作 BRAN。批量规划只给出该交接方式，不自动提交工作流，也不在写入时重新核实障碍盒是否仍符合模型。

提供障碍或路线对约束时，草案旁的 `planning_constraints_summary` 保留本次约束报告、所选障碍检查和明确的 `model_write_constraints_bound=false` / `native_spatial_revalidation_supported=false`。摘要不是 native create/connect 参数，不要塞进 `centerline` 或把它当作写入净距保护；模型或端点变化后应重新观察与规划。
