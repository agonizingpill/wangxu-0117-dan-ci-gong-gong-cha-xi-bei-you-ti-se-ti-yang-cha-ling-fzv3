# 换卡后的限量复测排产

换色卡后一天测不了几只杯，旧版样杯不能直接上席。复测排产用配对读数估计换版偏差，再按对展示空位的补位把握排队，并由两班共享的当日额度约束实际开工数。

## 配对偏差与校准杯

- `recheck.bias` 汇总同釉系已提交复测单的新/旧配对：开单时把杯的旧版读数快照进 `spare_cup_baselines`，交单后以「新版读数 − 旧版读数」在 L、a、b 三轴取均值，得到换版偏差与平均偏差量级。
- 没有任何配对读数时不产出偏差，`calibration_cup` 推荐旧读数离现行空位最近的杯作为校准杯，先测它拿到第一对样本。
- `recheck.plan` 在有偏差时才给每只待复测杯投影新读数、计算对每个未满足空位的 ΔE、高度差与 `fill_confidence`，并按「能否补位 → 把握度 → 杯号」排队。
- 投影估值只用于排产：响应固定带 `estimates_are_planning_only` 与 `estimates_excluded_from_checkout_candidates`。实际领用候选仍只由 `match.rank` 基于真实复测转正的库存生成，估值永远进不了候选池。

## 当日额度与派单

- `recheck.quota`（admin）按釉系和工作日发布共享容量，`recheck.quota_status` 查已用与剩余。
- `recheck.dispatch`（operator）只接受台账在架、未被保留或签领的旧版杯；`(cup, target_revision)` 唯一约束保证同一杯同一版只派一次，两班重复派单返回 `order_duplicate`。
- `recheck.start` 才占用额度。两班（`day`/`night`）同一工作日共用一条计数，开工时容量耗尽返回 `quota_exhausted`；未发布额度返回 `quota_missing`。排队、撤下的单不占额度。

## 再换卡与晚到记录

- `stock.chart` 建立更新版色卡时，自动把该釉系所有 `queued` 复测单置为 `withdrawn`，响应里的 `withdrawn_recheck_orders` 给出撤单数。
- 已经 `started`（含已交 `submitted`）的单不撤，继续占用当日额度；其目标版次于新卡之后，`recheck.start`/提交按订单自身版次处理。
- `recheck.submit` 校验实物底标与订单指向的色卡号。若订单版次仍是当前版，读数转正并更新杯库存；若色卡已再换，读数只归档到原复测单（`stock_effect=archived_under_original_order`）并留 `late_recheck_archived` 事件，**绝不覆盖新版库存**，杯仍处于待复测状态。被撤下的单不能补交。

## 重试与记工

`recheck.dispatch`、`recheck.start`、`recheck.submit` 都不走免重放名单，携带相同 `Idempotency-Key` 的补交重试返回首次结果，不新增工单、不重复占额度、不重复写服务事件；同一键换 body 仍按通用幂等规则拒绝。
