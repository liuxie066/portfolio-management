# PM 运行与数据质量文档

本目录只负责 Portfolio Management 本地质量实现和操作入口。

- [PM 检查实现映射](pm-check-implementation.md)
- [PM Quality Producer 操作契约](pm-operator.md)
- [跨系统正式架构](https://github.com/liuxie066/investment-quality/blob/main/docs/quality-monitoring/architecture.md)
- [跨系统检查矩阵](https://github.com/liuxie066/investment-quality/blob/main/docs/quality-monitoring/check-matrix.md)
- [公共 API 契约](https://github.com/liuxie066/investment-quality/blob/main/docs/quality-monitoring/api-contract.md)
- [Phase 5 跨仓 Runbook](https://github.com/liuxie066/investment-quality/blob/main/docs/quality-monitoring/phase5-runbook.md)

跨系统语义以 `investment-quality` 为唯一权威。本仓不得维护其完整副本。

本地 `pm.cost_basis` 的新可信证明要求同步回执显式声明
`pm.futu_holdings_digest.v3`，且股票、ETF 与期权都按当次采用的精确目标核对。
旧回执的成本 trusted 不能升级为新成本证明；质量 producer 将其标为 unavailable，
保留历史失败以及现金、货基等其他 dataset 的既有语义。最终读回已经证实的成本
不等会保留为 untrusted，不能仅将顶层同步置为失败而留下成本 trusted。
源处的一格浮点业务例外及恢复历史兼容边界见 [Runbook](../runbook.md#futu-native-float-adjacent-cost-exception)。

新版 producer 使用 `quality-policy-v2-exact-cost`。读取升级前已发布的本地
artifact 时，只把旧策略的成本 trusted 降为 unavailable，保留其他 dataset，
并更新返回视图的计数；不会修改原文件、读取外部服务或触发刷新。正常生成新
artifact 后按其中的 v3 成本证明返回。

旧缓存的成本降级同时重建不可用成本的完整视图：证据完整性为 false、检查
fail/blocking、消费者与 blocked_by、汇总计数和阻断集合、稳定的 incident。
复用 producer 的同一渲染规则，其他 dataset 与源文件保持不变。终局持仓精确
证明一次收集所有受管行的不符字段，相应返回、持久回执和 producer dataset
一致拒绝，避免先前数量/乘数的兼容浮点检查抢先抛错却留下 trusted。
