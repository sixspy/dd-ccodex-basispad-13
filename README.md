# 永续纸面基差台（basispad）

**所属领域：其它垂类行业 · 子方向：web3 区块链 量化交易**

全栈产品：永续标的台账 → 策略纸面簿 → 委托与撮合 → 成交回写 → 资金费率计提 → 标记价盯市 → 保证金与强平队列 → 结算封批 → 链上出入金纸面台账 → 风控限额。

## 骨架一句话

量化纸面台按永续标的与策略簿下单撮合，资金费率与标记价同源入账，结算封批与强平队列互锁，链上出入金只记账不直连主网。

## H3 切口候选（写路径互斥 · 须择一）

1. **结算封批**：同事务写入正式结算批次并锁住费率/盯市快照，或只写影子结算草案、升正时原子落正式区（正式区升正前零改）。
2. **强平执行**：同事务立即写正式强平成交并扣减保证金，或影子强平草案确认后原子落正式强平。
3. **资金费率计提**：同事务写正式费率台账行，或影子计提草案升正。

正确性口径只能走甲乙中的一种且两边不得混用。

## basispad-13「限价买单成交价不得高于限价」

**口径：甲路径（越价整笔拒写）。** 乙路径（只落影子成交草案）在此案中**不采用**，
也不与之混用；成交写边不存在双轨。

- **拒成条件**：限价买成交价 > 限价、限价卖成交价 < 限价，一律 409 整笔拒写。
- **正式成交零增**：越价路径不写 fills、不动 positions / margin_states / 钱包，委托保持 `open` / `partial`。
- **拒成可见**：审计册落 `reject_fill`，同一行同时记 `limit_price`（限价点）与 `breach_price`（越价点），
  并显式声明 `official_fill_delta: 0`。
- **限价与成交价同册**：成交行带 `limit_price` 快照；读边用同一 `legal_fill_sql()` 判定合法性，
  成交回报、委托详情、总览共用，杜绝某条路径假绿。
- **tick 保护性取整**：成交价对齐 tick 时买单向下、卖单向上取整，绝不把 147.5 的买单凑成 148.0 成交；
  建单时限价必须对齐 tick，不再入库静默改价。
- **限价越价互斥**：协作锁（按会话判持有者）+ `write_guards` 单条 UPSERT 原子票。
  争用败方不得成功落库；越价请求在抢互斥**之前**就拒，不会挡住同簿并发的价内撮合。
- **历史数据**：修复前写入的越价正式成交不做静默改写，迁移时标记 `quarantined=1` 保留可审计，
  不再计入正式成交回报与总览。

## 验证

```bash
python -m pytest                       # 含三轨红测与冒烟
python scripts/race_limit_px_cap.py    # 压锁：并发越价/价内混合，跨进程
```

- 轨道甲 `tests/feat_limit_px_write.py`：越价仍插入正式成交
- 轨道乙 `tests/feat_limit_fill_fake.py`：成交回报把影子越价单当合法成交
- 轨道丙 `tests/feat_limit_race.py`：两路「限价越价互斥」无锁双成

## 一键起环境

```bash
docker compose up -d --build
```

浏览器：http://localhost:11740

- `admin` / `admin123`（管理员）
- `trader` / `trader123`（交易员）
- `viewer` / `viewer123`（只读）

## 本地开发

```powershell
cd projects/19-basispad
$env:PYTHONPATH="backend"
python -m uvicorn app:app --app-dir backend --reload --port 8040
python -m pytest
python scripts/count_loc.py
```

## 空桩

- 链上预言机桥（`chain_oracle`）
- 中心化所行情桥（`cex_bridge`）

接口固定返回 501，题面可点名。
