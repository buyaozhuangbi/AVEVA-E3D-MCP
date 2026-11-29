# BRAN 头尾的原生连接观察

`e3d_piping_connectivity_snapshot` 可选接收 `include_branch_endpoints: true`，在原有单次 E3D UI 回调中追加读取每条 BRAN 的头尾。它直接读取 BRAN 属性，不把 PH/PT 解释为普通 P-point 编号，也不执行 CONNECT。

```json
{
  "branches": [{"refno": "=1/123", "expected_type": "BRAN"}],
  "include_branch_endpoints": true,
  "member_limit": 64
}
```

将示例 REF 换成当前工程中明确存在的 BRAN，也可使用 `/NAME`。最多选择 8 条分支；开启此选项必须至少选择一条 BRAN。省略或设为 `false` 保留原观察范围。需要构建并加载支持该选项的新版 Addin；旧 bridge 不支持时不回退成其他分散读取，也不从格式化文本推算坐标。

## 返回内容

每项原生 `branches[i].data.endpoint_state` 保留以下证据：

| 字段 | 内容 |
| --- | --- |
| `frame` | 本次明确核实的 Design WORLD 数字 REF、类型及解析方式。 |
| `endpoints.head.position` / `tail.position` | 显式 WORLD 限定的 HPOS / TPOS，毫米坐标。 |
| `endpoints.head.direction` / `tail.direction` | 同一 WORLD 下的 HDIR / TDIR，有限单位方向。 |
| `endpoints.head.bore` / `tail.bore` | HBOR / TBOR 的原生量纲、原始单位、显式毫米转换及验证信息。 |
| `endpoints.head.connection_type` / `tail.connection_type` | HCON / TCON 原生字符串。 |
| `endpoints.head.connection_reference` / `tail.connection_reference` | HREF / TREF 的原生文本、SDK 引用状态、数字 REF，以及已解析对象的类型和名称。 |
| `specification` | PSPEC 的类型化原生引用证据。 |
| `read_complete` / `errors` | 本组字段的读取覆盖及错误；各端另有独立读取状态。 |

当前 WORLD 解析沿目标的 OWNER 链检查同一 Design 数据库的原生身份，最多检查 1024 层。链缺失、重复、跨库或未到达明确 WORL 时，空间字段保留未知；某些多数据库工程把 OWNER 链终点呈现为另一数据库的选定 WORLD，这类情况目前也保留未知。

WORLD 解析、坐标读取、单位转换和引用读取均受原生故障屏障保护。普通字段失败保留部分数据；原生数据库故障立即停止后续 SDK 读取，不重试、不继续观察其他目标。成员、端点和 trace 的预算分别公开；追加部分最多读取 16 组头尾属性和 8 个 PSPEC。

## 如何使用结果

Python 层在 `result.report.items.branches[i].endpoint_state` 给出核验摘要。摘要核对数字 REF、WORLD、毫米单位、单位方向、口径转换证据和字段错误，并继承本次 branch / batch 的 session、build、project、MDB、CE 绑定。绑定失败、字段矛盾或缺失时，相关摘要保持未知，原始数据仍在原生回执中。

`read_complete` 或摘要 `complete` 只代表指定字段已读到并通过核验。未解析引用、空连接类型、未设置的 PSPEC、零或负口径都可能是完整观察到的模型状态；它们不表示可连接、路线可执行或工程兼容。已有 HREF/TREF 也不单独证明双方引用互相对应，或证明它指向另一条 BRAN 的哪一端。

比较已有 BRAN 与设备喷嘴时，先检查各次观察是否绑定到同一上下文和同一坐标框架；可使用返回的 `frame.refno` 作为 `e3d_connection_points` 的显式 `wrt` 重新读取喷嘴。不能仅因两份结果都标记 WORLD 就忽略其 frame REF 的差异。此能力补充[批量路线规划](piping-batch-routing.md)与[原生落模复查](piping-native-route.md)，当前不自动产生端点图边，不修改连接，不验证净距或规格适用性。单次 UI 回调与前后上下文一致也不是数据库锁。
