# 项目架构文档（Architecture）

> 前端样式与页面设计约定见 [UI_COMPONENTS.md](./UI_COMPONENTS.md)（共享类清单 + 四条硬标准：弹窗不超屏、信息密度、分断点适配、边界情况）。

> 描述 KHAN PERFUME 库存管理系统的技术架构：技术栈、目录结构、分层设计、核心数据模型与关键业务模式。配合 [PRD.md](./PRD.md)（功能需求与验收标准）一起阅读。

---

## 1. 技术栈

| 层 | 技术 |
|---|---|
| 后端框架 | Django 5.2.4（单体应用，无 DRF / 无前后端分离） |
| 数据库 | SQLite（`db.sqlite3`，单文件）；`OPTIONS`: `transaction_mode="IMMEDIATE"`、`timeout=20`（2026-11-22，见 5.0 并发写入）；`CONN_MAX_AGE=600` + `CONN_HEALTH_CHECKS`（2026-12-22，每个 worker 复用连接）；`init_command`: `PRAGMA cache_size=-65536`（`SQLITE_CACHE_KB`）+ `temp_store=MEMORY`（2026-12-22） |
| 前端 | Django Template + Bootstrap 5（本地静态资源，非 CDN）+ `django-widget-tweaks` |
| 扫码 | `html5-qrcode.min.js`（浏览器端摄像头扫码） |
| 图表 | Chart.js（jsDelivr CDN，未锁定版本；调色板经 `window.CHART_PALETTE` 读 CSS 令牌） |
| 报表/导出 | `openpyxl`（Excel）、`reportlab`（PDF）、`csv`（Shopify 导出）、`qrcode`（二维码生成） |
| 图片处理 | `Pillow` |
| 外部集成 | `requests`（Shopify Admin GraphQL）、`cloudinary`（图床镜像）；均由环境变量门控，默认关闭 |
| 认证 | Django 内建 `django.contrib.auth`（User + Group "Managers"） |
| 配置 | `settings.py` 顶部自带 `.env` 加载器（读 `BASE_DIR/.env`，真实环境变量优先），无 `python-dotenv` 依赖 |
| 部署形态 | **PythonAnywhere 欧盟区**（WSGI，用户 `scentory`，virtualenv `inventory`，代码 `/home/scentory/InventoryApp`），SQLite；静态文件 WhiteNoise + `collectstatic`（`{% static_v %}` 按文件修改时间加版本号）。本地开发 `manage.py runserver`。步骤见 [DEPLOY.md](./DEPLOY.md)、备份见 [BACKUP.md](./BACKUP.md) |
| 日志 | `settings.LOGGING`：500 崩溃、`django.security` 警告与 `stock.*` 警告/错误同时写 stderr（PA 错误日志）和 `ErrorLog`（Settings → Audit → Errors，`stock/system_log.py`） |

---

## 2. 目录结构

```
InventoryApp/
├── manage.py
├── requirements.txt
├── db.sqlite3                        # SQLite（git 已忽略；线上以 PythonAnywhere 上的为准）
├── docs/                             # PRD / 架构 / 状态 / 部署 / 备份 / 专题说明
├── scripts/pa_deploy.sh              # PA 上的部署脚本，由专用 SSH 密钥触发：check / stats（只读日志汇总）/ deploy <sha>（见 DEPLOY.md）
├── scripts/pull_backup_from_pa.py    # 本机把 PA 每日快照拉到 U 盘（见 BACKUP.md）
│
├── inventory_system/                 # Django 项目配置包
│   ├── settings.py                   # .env 加载、生产安全加固（if not DEBUG）、LOGGING、集成开关
│   ├── urls.py                       # 根路由：'/admin/' 与 include('stock.urls')
│   └── wsgi.py / asgi.py
│
└── stock/                            # 唯一的业务应用（模块化单体：一个 app、一条迁移历史）
    ├── models/                       # 按域拆分，__init__ 重导出全部模型（from .models import X 不变）
    │   ├── core.py                   # Store, StoreProfile, PrintProfile, BusinessSettings
    │   ├── catalog.py                # Category, Brand, ProductSeries, Product, ProductImage, 香水属性
    │   ├── partners.py               # Supplier, Customer
    │   ├── inventory.py              # InboundOrder, InboundPendingItem, Purchase, StockAdjustmentLog
    │   ├── sales.py                  # SaleOrder, Sale, SaleOrderChangeLog, SaleOrderPayment, SaleOrderCharge, PedidoDraft
    │   ├── finance.py                # ARInvoice, ARItem, ARPayment
    │   ├── reporting.py              # DailySalesSummary, SalesTarget
    │   ├── hr.py                     # AttendanceRecord
    │   ├── submissions.py            # FormSubmission（表单只记一次）
    │   ├── transfers.py              # StockTransfer / StockTransferLine / StoreSettlement（两店之间的货与钱）
    │   ├── expenses.py               # ExpenseCategory / Expense / ExpenseTemplate / SupplierPayment / OwnerFunding / FinanceLog
    │   └── system.py                 # ErrorLog（错误日志）
    ├── inbound_views.py / transfer_views.py / stock_adjust_views.py / supplier_views.py   # 进货、调货、改库存、供应商
    ├── sell_views.py / order_detail_views.py / correction_views.py   # 收银、单张订单、订单修正
    ├── product_views.py / export_views.py                            # 产品；Excel 与 Shopify CSV 导出
    ├── customer_views.py / iou_views.py / team_views.py              # 客户、IOU、员工与考勤
    ├── dashboard_views.py / audit_views.py / settings_views.py       # Today 与 Dashboard、审计、设置与店铺
    ├── views.py                      # 只剩首页、Tools、数据库备份、Shopify 按钮
    ├── view_helpers.py               # 几个页面模块共用的小函数，不引用任何页面模块
    ├── orders_views.py               # 经理 Orders 页：Sales | Purchases | Analysis
    ├── pedido_views.py               # 报价单：表单 → PDF + 本店草稿 PedidoDraft
    ├── forms.py / admin.py / urls.py
    ├── permissions.py                # 角色判定 + 装饰器（login / manager / admin）
    ├── stores.py                     # 当前店铺（会话）与按店过滤
    ├── context_processors.py
    ├── system_log.py                 # 日志 handler：错误/警告写入 ErrorLog（同类合并计次）；失败登录记录
    ├── signals.py                    # Sale → 每日汇总重算；Purchase → 香水定价；登录/登出 → 考勤；图片 → Cloudinary/Shopify（门控）
    ├── apps.py                       # ready()：注册 signals 与失败登录记录
    ├── tests.py                      # 全部测试（Django TestCase）
    │
    ├── services/                     # 业务逻辑（视图之外可复用、可单测的部分）
    │   ├── profit.py                 # FIFO 利润重放 sale_profit_map_for_sale_ids（扣除刷卡手续费）
    │   ├── stock_ops.py              # FIFO 库存原子条件更新：consume_stock_fifo / restore_stock_fifo（按店）
    │   ├── finance_trend.py          # Finance 总览的图：6 个月趋势、库存占用、待付供应商
    │   ├── finance.py                # Finance 的数字：费用、月费模板、供应商欠款、两店分配、月度利润、现金流、老板资金、现值
    │   ├── wholesale_discount.py     # discount_applies（哪些产品能打折）、last_discount（客人比批发价便宜多少：手动值 Customer.wholesale_discount 与上次成交谁新用谁）
    │   ├── store_stock.py            # 按店库存：各店数量、拆批调货、收银自动调货、收货分配、两店余额与结账
    │   ├── stock_ledger.py           # 单品库存流水（入库 / 销售 / 手动调整合并成一条时间线，只读）
    │   ├── inventory.py              # 库存快照
    │   ├── low_stock.py              # 低库存清单（Dashboard 摘要与提醒侧栏共用，缓存 5 分钟；取整行，查询数与商品数无关）
    │   ├── pricing.py                # 香水自动定价：按当前 FIFO 成本得出批发/零售价
    │   ├── lead_time.py              # 供应商到货时效（下单 → 收货）
    │   ├── inbound_receipt.py        # 分批收货、关闭剩余、到货进度
    │   ├── inbound_rollback.py       # 撤销最后一次到货
    │   ├── catalog_prune.py          # 没有产品的品牌、系列自动删除
    │   ├── barcodes.py               # 无条码商品的内部条码
    │   ├── order_corrections.py      # 历史订单修正/删除 + SaleOrderChangeLog
    │   ├── order_charges.py          # 运费/费用；客户上次售价 last_prices()
    │   ├── card_fees.py              # 刷卡手续费：成交时按订单所在店的费率记在订单上（Store.card_fee_pct）
    │   ├── submissions.py            # 一次性提交令牌：在记录的同一事务里写入 FormSubmission
    │   ├── summaries.py              # DailySalesSummary 重算
    │   ├── dashboard.py              # 月度快照、环比、销售目标、多店对比
    │   ├── sales_bars.py             # 小柱状图的数据：by_day（近 14 天）、by_week（近 12 周）；由 _bars.html 画成纯 HTML
    │   ├── audit.py                  # Settings → Audit 各页面的数据
    │   ├── names.py                  # 品牌 / 系列 / 名称的统一写法（每词首字母大写，缩写与代码保留）
    │   ├── sell_through.py           # 看板 Sell-through：近 90 天到货 → 跌破低库存线用了几天
    │   ├── quick_import.py           # 快速识别：粘贴文字 / 文字 PDF → 行 → 匹配产品
    │   ├── note_parser.py            # 从已有描述里读出香调三层
    │   ├── scent_text.py             # 描述里的香调标签行：快速导入、保存清理、迁移 0096
    │   ├── scent_info.py             # 有货香水缺描述 / 香调 / 家族（产品列表提醒）
    │   ├── contacts.py               # 电话同号判定、WhatsApp 链接
    │   ├── pedido.py / pedido_drafts.py / pedido_pdf.py   # 报价单金额、草稿 → Sell 购物车、PDF
    │   ├── doc_pdf.py                # 对外 PDF 共用版式
    │   ├── receipt_pdf.py / sales_report_pdf.py / catalog_pdf.py   # 收据、销售报表、客户产品清单 PDF
    │   ├── shopify_client.py / shopify_sync.py / shopify_push.py   # Shopify：按 barcode=SKU 建品挂图、库存推送（门控）
    │   └── cloudinary_client.py / cloudinary_sync.py / cloudinary_urls.py   # 产品主图镜像到 Cloudinary（门控）
    │
    ├── management/commands/          # 运维命令：backup_db、rebuild_dailysummary、Shopify/Cloudinary 同步
    │                                 # tidy_product_names（统一大小写、合并同名品牌）、remove_categories（删除停用分类）：默认预览，--apply 执行
    │                                 #（默认 dry-run，加 --apply 才写）、数据清理与回填脚本
    ├── migrations/
    ├── templates/stock/              # 页面模板，全部继承 base.html
    ├── templatetags/                 # access_tags（角色）、contact_tags（WhatsApp）、math_extras、
    │                                 # static_version（{% static_v %}）、submissions（{% submit_token %}）
    └── static/                       # Bootstrap 5、html5-qrcode、app.css（设计令牌，见 UI_COMPONENTS.md）
```

**架构特点**：这是一个**单 App（`stock`）的 Django 单体应用**，没有按业务域拆分成多个 Django app；分层主要靠 `*_views.py`（每个业务一个文件）+ `services/`（部分抽出的纯逻辑函数）+ `models/`（数据与少量模型方法）+ `forms.py`（输入校验）实现。

**模块化进展（Modular Monolith）**：保留单一 `stock` app 与单一迁移历史，内部按业务域拆分代码包。models 拆包已完成（跨域外键用字符串引用 `ForeignKey('Product')`）；视图已按业务拆完（2026-12-16，原 `views.py` 7026 行，函数体未改）；`services/`、`models/` 不得引用页面模块，由 `test_structure.py` 检查。作为产品销售的模块化分析见 [MODULES.md](MODULES.md)。

---

## 3. 路由与请求流

```
浏览器请求
  → inventory_system/urls.py
      '/admin/...'   → Django Admin
      '/...'         → include('stock.urls')
  → stock/urls.py  (按功能分组：登录/首页/进出库/产品/客户/供应商/团队/考勤/
                     订单修正/打印/IOU/Settings/Audit/JSON API)
  → stock/*_views.py 中对应视图函数
      - 权限装饰器：@login_required / @manager_required / @admin_required
      - 登录页 `LoginView(redirect_authenticated_user=True)`：已登录者访问 `/login/` 直接转到安全的 `?next=` 或 `home`
      - 读取/写入 stock/models.py
      - 复杂计算委托给 stock/services/*
      - 表单校验委托给 stock/forms.py
  → 渲染 stock/templates/stock/*.html（继承 base.html）
     或返回 JsonResponse（AJAX API）/ 文件流（导出）
```

---

## 4. 数据模型概览（ER 关系）

```
Category (自引用 parent)
  ├─< Brand (M2M categories)
  │     └─< ProductSeries (FK brand)
  └─< Product (FK category, FK brand_master→Brand, FK series_master→ProductSeries)
          ├─< ProductImage (FK product)
          ├─< Purchase (FK product, FK supplier→Supplier, FK inbound_order→InboundOrder)
          │       —— FIFO 批次：remaining ≤ quantity，remaining ≥ 0（CheckConstraint）
          ├─< Sale (FK product, FK order→SaleOrder, FK customer→Customer)
          └─< StockAdjustmentLog (FK product, FK purchase→Purchase nullable, FK user→AUTH_USER nullable)
                  —— 库存调整审计：记录 api_adjust_purchase_stock / api_adjust_total_stock 的旧值/新值

Supplier (M2M product_types→Category)
  └─< InboundOrder (FK supplier, nullable；status=pending_receipt/received，received_at)
          ├─< InboundPendingItem (FK inbound_order；暂定行项目，确认收货后转 Purchase)
          └─< Purchase (FK inbound_order)

Customer
  ├─< SaleOrder (FK customer, nullable)
  │       ├─< Sale (FK order)
  │       ├─< SaleOrderPayment (FK order；订单级拆分支付 method+amount，related_name payments；= 货 + 费用)
  │       ├─< SaleOrderCharge (FK order；运费/费用 label+amount+payment_method，related_name charges；不进 Sale)
  │       └─< PedidoDraft.sale_order (草稿卖出后指向订单)
  │       └─< SaleOrderChangeLog (FK order, nullable；order_id_snapshot 始终保留)
  └─< ARInvoice (FK customer, PROTECT)
          ├─< ARItem (FK invoice)
          └─< ARPayment (FK invoice)

AUTH_USER (Django User)
  ├─< AttendanceRecord (FK user)
  ├─< SaleOrderChangeLog.changed_by (FK user, nullable)
  └─< StockAdjustmentLog.user (FK user, nullable)

DailySalesSummary  —— 独立汇总表，date 唯一，无外键，由 Sale 信号驱动重算
SalesTarget        —— 每店每分类月度销售目标（store FK + category FK，二者唯一；monthly_amount）
PrintProfile       —— 单例配置表（固定 pk=1）
```

**关键约束**：
- `Purchase`：`CheckConstraint(remaining >= 0)`、`CheckConstraint(quantity >= remaining)`，并建有 `(product, date)`、`(product, remaining)` 复合索引，支撑 FIFO 查询性能。
- `ARInvoice.customer` 为 `on_delete=PROTECT`：存在发票时不可删除客户。
- `Product.brand` / `Product.model` 为字符串字段，与 `brand_master` / `series_master` 结构化外键并存（历史兼容设计，`save()` 中做自动同步，见 PRD F2.5.2.2）。

---

## 5. 核心业务模式

### 5.1 FIFO 库存成本
- `Purchase` 表中的每条记录代表一个"入库批次"，`remaining` 字段随销售/调整递减。
- 出货（`outbound_view`）、库存调整（`api_adjust_total_stock`）、订单修正（`order_corrections.py`）均按 `Purchase.date` 升序（最早批次优先）扣减/归还 `remaining`。
- `Product.current_fifo_cost_price()` 取最早一条 `remaining > 0` 的批次成本价；若无库存则回退到 `last_known_cost_price()`（最近一条历史批次）。
- `Product.fifo_cost_prices(ids)`（2026-12-22）：同样的结果，一次给多个产品，两条查询；Prices 页 50 行用它（以前每行 2–3 条，共 154 条查询，现在 15 条）。
- 利润计算（`services/profit.py::sale_profit_map_for_sale_ids`）：有 `cost_basis` 的行直接用；没有的按时间顺序重放 `Purchase`+`Sale`，逐笔还原每个 `Sale` 当时消耗的批次成本 → `profit = revenue - cost`。2026-12-22 起只重放这些行涉及的商品（FIFO 按商品分开算，结果不变；本地 4541 条无成本行、51 天逐行对比相同），以前每次读开店以来所有商品。
- **按日期筛选用 `services/days.py`**（2026-12-22）：`on_days(field, first, last)` 给出 `field__gte=当天 0 点, field__lt=次日 0 点`（本地时区，`day_start`）。`field__date=…` 在 SQLite 里对每一行调用一次 Python 函数、用不上 `created_at` / `date` 的索引（一天的销售 22 ms → 0.7 ms）。Today、Orders、Dashboard、Finance、日汇总、利润已改；其余 `__date` 写法（供应商、团队、修正等页面）还没改，新代码一律用 `on_days`。测试 `test_days.py` 在午夜和夏令时切换日与 `__date` 逐行对比。
- **并发安全的批次更新**（`services/stock_ops.py::consume_stock_fifo` / `restore_stock_fifo`）：扣减/归还均通过 `Purchase.objects.filter(pk=..., remaining__gte=/lte=...).update(remaining=F('remaining') ± n)` 的条件更新实现乐观并发控制；若 `update()` 影响行数为 0，说明该批次自读取后已被并发修改，抛出 `StockConflictError`（`ValidationError` 子类，fail-fast，要求调用方提示用户重试）。`outbound_view` 与 `order_corrections.py` 的 `_consume_current_stock`/`_restore_current_stock` 均委托给这两个函数。**不依赖 `select_for_update()`**——该方法在本项目使用的 SQLite 后端上是 no-op（`has_select_for_update = False`），不会加行锁。

### 5.1b 香水自动定价（Perfume auto-pricing，`services/pricing.py`）
- **公式**：`wholesale = ⌈current_fifo_cost + 10⌉`（向上取整为整数）、`retail(default_price) = wholesale + 12`。例：成本 12.34 → 批发 23、零售 35。
- **仅限 Perfumes 分类**（`is_perfume(product)` 按 `category.name` 大小写不敏感等于 `"Perfumes"` 判定）；以下情况跳过（不写入）：产品 `price_locked=True`、非 Perfumes 分类、或 `current_fifo_cost_price() <= 0`。
- **`sync_perfume_price(product)`**：幂等——先比较算出的 `wholesale`/`retail` 与产品当前值是否相同，相同则不写、返回 `False`；仅当价格确实变化时才 `Product.objects.filter(pk=product.pk).update(wholesale_price=..., default_price=...)`（**从不调用 `save()`**，避免触发 `Product.save()` 里其它字段同步逻辑或递归信号）。
- **触发点**（凡是"当前 FIFO 成本"可能变化之处）：
  - `stock/signals.py::reprice_perfume_on_purchase`——`Purchase` 的 `post_save` 信号（新增/编辑批次，即进货入库触发）；异常被捕获记录日志，不让定价失败影响入库主流程。
  - `services/stock_ops.py::consume_stock_fifo` / `restore_stock_fifo` 末尾各调用一次——出货/归还消耗的是最早批次，走的是批量 `.update()`（不产生 `post_save` 信号），因此需要显式调用。
  - `stock_adjust_views.py` 中的 `api_adjust_purchase_stock`、`api_adjust_total_stock` 两个库存调整 API（调整某批次或总库存后可能换到另一批次作为"当前"批次）。
  - 因为 `sync_perfume_price` 幂等且仅在价格真正变化时写入，**并非每次入库都会改价**——只有当"当前正在卖的那个批次"的成本变化时（如原批次卖空、切到下一批次，或调整的正是当前批次）才会重算出新值。
- **`Product.price_locked`**（`BooleanField`，默认 `False`，迁移 `0034_product_price_locked.py`）：新增/编辑产品表单上的 **"Lock price"** 复选框，勾选后该产品的手动定价被锁定，`sync_perfume_price` 对其永远跳过（即使成本继续变化）。
- **员工只读价格（Task 7）**：`ProductForm.__init__(..., can_edit_prices=True)` 在 `can_edit_prices=False`（非经理）时把 `default_price`/`wholesale_price`/`price_locked` 三个字段设为 Django `disabled=True`——服务端强制：即使篡改 POST 带上这些字段的值，Django 表单在 `disabled=True` 时会忽略提交值、改用 `initial`/实例原值，不会被写入。适用于**全部产品**（不限于 Perfumes）。视图层调用处按 `has_manager_access` 传入 `can_edit_prices`。
- **`sync_perfume_prices` 管理命令**（`management/commands/sync_perfume_prices.py`）：对全部 `category__name__iexact='Perfumes'` 的产品批量调用 `sync_perfume_price`，用于给已存量的香水产品补算价格；支持 `--dry-run`（仅打印将处理的产品，不写入）。

### 5.2 幂等提交（Idempotency）
- 进货（`inbound_view`）、出货（`outbound_view`）等高频表单提交对请求体做 SHA256 摘要，调用 `cache.add(digest, True, timeout=8)`。
- `cache.add` 仅在 key 不存在时写入并返回 `True`；8 秒内的重复提交会因 key 已存在而被识别为重复请求并拒绝，防止双击/网络重试导致的重复入库/出货。

### 5.3 每日汇总的异步重算
- `stock/signals.py` 监听 `Sale` 的 `pre_save`/`post_save`/`post_delete`。
- `pre_save` 记录变更前的日期，`post_save`/`post_delete` 对比变更前后日期，调用 `services/summaries.py::schedule_summary_recalc()`。
- `schedule_summary_recalc` 通过 `transaction.on_commit(..., robust=True)` 注册回调，确保**事务成功提交后**才重算 `DailySalesSummary`（避免在回滚的事务中计算出错误汇总）。2026-11-22 起回调是 `_SummaryRecalc` 对象：同一事务里同一天只排一个（检查 `connection.run_on_commit` 里还没执行的同类回调），执行时自己捕获异常并写日志，绝不抛回请求。原因：每行商品各排一次全量重放，其中一次撞上 "database is locked" 就让 Sell 页把已入账的销售报成失败、让手动建单页 500。
- `recalc_summary_for_date(day)` 只重放**当天卖过的商品**的进货和销售（2026-12-22）：FIFO 按商品各自计算，当天成本只取决于这些商品自己的历史，结果与重放全部历史相同（本地 357 天逐日核对无差异），但不再在收银请求里读出所有历史行（线上每笔销售约 5 秒）。`rebuild_all_daily_summaries` 因此也只按天读当天商品。
- `rebuild_all_daily_summaries()` + Django Admin 批量 action 提供全量重建能力。

### 5.4 权限分层（见 `stock/permissions.py`）
```
has_manager_access(user)        → is_staff or in "Managers" group or is_superuser
has_sales_sensitive_access(user) → 等价于 has_manager_access（成本/利润可见性）
has_order_reconciliation_access(user) → 任意已登录用户（订单金额对账，非"敏感数据"）
has_admin_access(user)          → is_superuser only
```
- 装饰器 `manager_required` / `admin_required` 用于视图级拦截（未授权时重定向到 dashboard）。
- 模板级通过 `access_tags.py::is_manager_user` 过滤器 + 视图传入的 `show_sensitive`/`show_sales_sensitive`/`show_profit`/`show_order_financials` 等布尔上下文变量控制字段显隐。
- AJAX/JSON API（如 `api_adjust_purchase_stock`/`api_adjust_total_stock`）的权限校验不使用 `manager_required` 装饰器——该装饰器在未授权时 `redirect("dashboard")`，会破坏 JSON 响应契约；这类视图改为手动 `if not has_manager_access(request.user): return JsonResponse({...}, status=403)`。

### 5.4.1 员工界面收窄（Employee interface restriction，2026-07-16）
员工（`has_manager_access(user)` 为 False，即非 `is_staff`/非 "Managers" 组/非超管）的可用界面被收窄为一个精简子集，而非完整功能的隐藏字段版本。

- **对货单**:`inbound_checklists_view` / `inbound_checklist_view` 只要求登录(员工可用),上下文只含图、名、EAN、数量,不把订单对象(供应商、发票、进价)传给模板。
- **侧边栏**：员工仅看到 Dashboard / Outbound（POS）/ Products / Deliveries / Sales / Customers 入口（`base.html` 用 `{% if user|is_manager_user %}` 包裹其余分组/条目）。隐藏：Today（daily_summary）、Inbound、Attendance、Catalog View、Suppliers、IOU/AR、Admin 分组。
- **视图级拦截（`@manager_required`，员工 GET 直接 302 到 dashboard）**：`daily_summary_view`、`inbound_view`/`inbound_receive_view`、`catalog_view`、`ar_list_view`/`ar_detail_view`（连同 AR 全部写操作视图）、`attendance_view`。产品的 `delete_product_view`/`delete_product_image`、以及 Shopify CSV 导出仍仅经理。
- **Products 对员工重新开放（查看/搜索/新增/编辑/导出）**：`product_list_view`/`product_detail_view`/`add_product_view`/`edit_product_view`/`export_product_list_excel` 均**已移除** `@manager_required`（只保留 `@login_required`）——员工可查看/搜索产品、看详情、**新增并编辑**产品（改字段 + 加图），并下载**面向顾客的产品 Excel**（列仅 图片/产品/分类/零售价/批发价/库存，无成本/供应商/利润）。**仍仅经理**：进货（inbound）、删除产品/图片（`edit_product.html` 中这两处删除控件对员工 `{% if user|is_manager_user %}` 隐藏）、Shopify CSV 导出。敏感产品信息（成本、"Suppliers & cost" 比价、批次成本、销售历史/指标）继续由既有 `show_sensitive`/`show_sales_sensitive` 模板门控隐藏。无审批/待定工作流，无 schema 变更。
- **Sales（员工）**：`record_view` 首行分支——非经理调用 `_employee_sales_day_view(request)`，渲染 `sales_records_employee.html`：单日订单列表（GET `date`，缺省今天）+ € 金额，无图表/年度总览/采购，按活动店铺（`scope_sales_by_store`）过滤。**订单号搜索**（GET `order`，`.isdigit()` 校验、店铺范围内命中即 302 到 `sale_order_detail`）。每个订单行提供 **View**（Bootstrap 弹窗内联显示该单明细：商品/数量/单价/小计/合计，**不含利润成本**）+ **Print**（链到 `sale_order_detail`）两个按钮。经理保留完整 `record_view` 页面。
- **Customers（员工）**：`customer_search_view` 首行分支——`_employee_customer_search_view`：无查询词不出列表，有词（name/phone/email/nif icontains）仅出姓名/电话/邮箱（上限 50），保留"Add customer"（`add_customer_ajax`，模态框 AJAX）。`customer_detail_view` 首行分支——`_employee_customer_orders_view`：该客户订单列表（日期/订单号/件数/支付/金额，按店铺过滤）供对账，每行同样是 **View 弹窗 + Print 按钮**，无分析图表/余额/时间线。经理保留完整客户页。
- **订单详情店铺隔离**：`sale_order_detail_view` 对非经理用 `scope_sales_by_store` 过滤——员工只能打开本店订单（越店 id 直接 404）；经理及无 `StoreProfile` 的用户不过滤（安全缺省）。
- **员工页样式**：三个精简模板（`sales_records_employee`/`customer_search_employee`/`customer_orders_employee`）已套用与经理页一致的共享设计骨架（`page-shell`/`page-card pad`/`page-head`/`page-title`/`strip-head`/`toolbar`/`table-wrap`），视觉与经理页统一。
- **自动考勤（Auto-attendance）**：`stock/signals.py` 新增 `user_logged_in`/`user_logged_out` 的 `@receiver`：`open_attendance_on_login` 对非经理用户在登录时开一条 `AttendanceRecord` 班次——若当天已有未打卡下班的班次则复用（不重复开），若存在**前一天**未关闭的班次则先自动补 23:59:59 打卡下班（`note` 追加 `auto-closed: no logout`）再开新班次；`close_attendance_on_logout` 对非经理用户在登出时关闭最近一条未下班的班次（`note` 追加 `auto: logout`）。经理登录/登出不产生任何 `AttendanceRecord`（`has_manager_access` 早退）。`AttendanceRecord` 模型与迁移历史均无变化，纯签入既有信号机制（`apps.py.ready()` 已注册 `signals` 模块，无需额外接线）。`attendance_view` 现为 `@manager_required`（团队考勤汇总视图，见上）。
- **既往"已审查决策"作废说明**：此前本节记录 `ar_list_view`/`ar_detail_view` 仅 `@login_required`（任意登录用户可访问、靠模板隐藏金额）为"已审查、维持现状"的设计决策；该决策已被本次改动**取代**——两个视图现均加了 `@manager_required`，员工完全无法访问 AR 列表/详情（302 到 dashboard），不再依赖模板隐藏金额。

### 5.5 历史订单修正与审计（`services/order_corrections.py`）
- **与 POS 出货同构的购物车式编辑**：修正表单（`sale_order_correction_form.html`）改用与 `outbound.html` 一致的客户端购物车（产品自动补全 → 行项目弹窗：数量/零售批发切换/每行 € 折扣/每行支付方式或行内拆分），序列化为 `items_json`（`product_id` 标识）+ `payments_json`；视图 `_parse_correction_cart` 复用与出货相同的校验/支付汇总契约，编辑态用 `_build_correction_cart` 把现有行预载（`initial_cart` → `json_script`）。**旧的行项目 `formset` 已移除**（其隐藏 `DELETE` 字段 + JS `.checked` 不生效，导致"删除行"不回滚的缺陷一并消除）。
- 修正前调用 `snapshot_sale_order()` 生成订单当前状态的 JSON 快照（含 `payments`）。
- `_restore_current_stock()` 归还旧行项目占用的 FIFO 批次，随后删除全部旧 `Sale` 与旧 `SaleOrderPayment`，`_consume_current_stock()` 按新行项目重新消耗批次并重建 `Sale` + `SaleOrderPayment`（与出货一致的订单级支付权威记录，`Sale.payment_method` 取该行主方式）—— 全程在 `transaction.atomic()` 中执行；两者均委托给 `services/stock_ops.py`（见 5.1）。**因此移除某产品行会真正回滚（库存归还 + 销售记录删除）。**
- 修正/创建/删除均写入 `SaleOrderChangeLog`（`before_data`/`after_data`/`changed_by`/`reason`），形成可追溯的审计链。
- 订单修正保存时可改归属店铺：`save_sale_order_correction(store=...)` 显式所选店铺优先，盖到 `SaleOrder` 与重建的每条 `Sale`；`snapshot_sale_order` 记录 `store_id/store_name` 供审计。仅活跃店铺可选，缺失/非法回退原店铺。
- 补录订单可选「不影响库存」：`SaleOrder.affects_stock`（默认 True）门控创建/编辑/删除的库存扣减与归还；`sale_profit_map_for_sale_ids` 对 `affects_stock=False` 的销售跳过 FIFO 批次、成本/利润各取销售额 50%（`BACKFILL_MARGIN`）。

### 5.6 库存调整审计（`StockAdjustmentLog`）
- `api_adjust_purchase_stock`（调整单个批次 `remaining`）与 `api_adjust_total_stock`（调整产品总库存）均要求 `has_manager_access`，并在调整成功后写入一条 `StockAdjustmentLog`（字段：`adjustment_type`、`old_value`、`new_value`、`product`、`purchase`（可空，仅单批次调整时关联）、`user`、`created_at`）。
- 在 Django Admin 中只读展示（`StockAdjustmentLogAdmin` 禁止新增/修改，仅供审计查阅，`list_filter`/`search_fields`/`date_hierarchy` 支持按类型/时间/产品检索）。
- 并发安全：`api_adjust_purchase_stock` 使用与 5.1 相同的条件 `UPDATE`（`WHERE remaining = <旧值>`）防止并发覆盖；`api_adjust_total_stock` 的减库存路径直接复用 `consume_stock_fifo`。

### 5.7 仪表盘分析与缓存（`services/dashboard.py`）
- `build_monthly_dashboard_snapshot` 计算月度全量快照（销售/采购/AR/库存/资金占用/滞销品等）。
- **MoM 同期对比**用轻量函数 `compute_period_headline`（仅做销售头部聚合，DB 端 `Sum(unit_price*quantity)`，利润仅在 `show_profit` 时才触发 FIFO 重放）计算上月同期窗口，避免为对比而重复整份快照的库存/AR 开销；`build_period_comparison` 产出各 KPI 的带符号增减幅。
- **销售目标**：`build_target_progress(…, store)` 汇总所选分类的 `SalesTarget.monthly_amount`（选店时只取该店，否则各店之和），给出达成进度与（仅当月）日均跑率月末预测。
- **年度销售趋势**：`build_yearly_sales_overview(year, …)`（`resolve_year` 负责年份夹取）按月聚合全年销售为 12 行明细 + 支付占比 + 年度合计，供 `record_view`（`/sales-records/`）在**无区间**时渲染 12 月柱状图与明细表（Sales Trend 已并入该页，`yearly_sales_view` / `/sales-trend/` 仅保留为旧链接的重定向）；利润对全年 sale_ids 做一次 FIFO 重放。
- **当日支付方式统计**：`dashboard_view` 在遍历当日订单时顺带按 `payment_method` 累加金额/件数，产出 `today_payment_breakdown`（实时，不走快照缓存）。
- **缓存（cheap win）**：视图层对月度快照与 MoM 对比按 `(month, sorted category ids, show_profit, period_end)` 维度做 60s `LocMemCache` 缓存；"今日操作"区块（含当日支付统计）仍每次实时计算，故缓存仅影响月度总览的新鲜度（≤60s），不影响当日订单。AR 汇总已由 Python 循环改为 DB `aggregate`，低库存列表补 `prefetch_related('images')` 消除 N+1。

### 5.8b 进货暂定→确认收货（Inbound pending receipt）
- **有供应商的入库 = 暂定订单**：`inbound_view` 对选了供应商的提交创建 `InboundOrder(status='pending_receipt')` + `InboundPendingItem` 行（**不建 `Purchase`、不产生库存**，`invoice_date` 缺省取当天）；无供应商则维持即时 `Purchase` 入库。
- **分批收货（2026-12-15，迁移 0098，只加字段）**：`services/inbound_receipt.py`。
  - `InboundPendingItem.quantity` **永远是未到的件数**，所以只读待收行的代码（在途、低库存、Shopify 预告）不用改；到齐的行被删除。`Purchase.delivery` 是第几次到货（调货拆批时照抄）。
  - 运费按首次到货前的数量分摊：部分到货后把原数量存进 `shipping_units`，`unit_cost` 用它做除数，每批成本一致。IVA、运费在表单里以 `locked=True` 禁用（Django `disabled`，忽略提交值）。
  - `finance._order_lines` = 已到批次 + 未到行，所以 `order_due` 始终是整张发票；`business_value` 的在途只算 `order_coming`，不和库存重复。
  - `receive()` 在事务里重读行并校验；页面带 `submit_token`，重复提交不会收两次。
  - `inbound_receive_view`：`arrive` / `close`，以及 Edit order 表单的 `save` / `cancel` / `receive`（最后一个给部署前打开的旧页面用）。`inbound_pending_edit_view` 只渲染。
  - `_pending_lines` 复制待收行再改成本；以前直接改原对象，带 IVA 的在途单在 Purchases 里欠款被多算一次 IVA。
  - 相机扫码抽成 `_camera_scan.html`（`window.cameraScan(onCode, hint)`），Inbound 和 Receive 共用。
- **待收货列表 + modal 均展示在 Inbound 页面**；供应商搜索（创建页与各 modal）由 `suppliers_autocomplete` API 驱动。缩略图统一用 app.css 的 `.cart-product*` 类（48–56px），避免无内联样式时图片占满全屏。

### 5.8 收银（Outbound POS）交互与支付模型
- **前端购物车为客户端数据模型**（`outbound.html` 内 JS：`cart[]` 数组），扫码/搜索命中后弹出行项目弹窗设置数量/价格（零售/批发切换）/固定额折扣/**支付方式**（3 圆球单选，记忆上次为默认；或 **Split this line** 在行内按金额拆分多方式，校验之和=该行小计），加入即为**独立一行**（同款不合并），每行可重开弹窗编辑或删除。折扣**计入折后单价**，不单独持久化。
- **支付按行选择（可行内拆分）、按方式汇总**：每行带自己的支付方式或拆分金额（`item.isSplit`/`item.paymentSplit`）；订单 Payments 明细 = 各行支付按方式聚合（前端 `linePaymentMap()`/`linePayments()`）。提交前要求每行支付完整（`linePayComplete()`）。
- **提交契约**：`items_json=[{barcode,qty,price(折后),discount,payment}]`（`payment`=该行主方式 `linePrimaryMethod()`）+ `payments_json=[{method,amount}]`（全单按方式汇总，**含运费/费用**）+ `charges_json=[{label,amount,payment}]`（运费/费用，`services/order_charges.parse_charges` 校验）+ 可选 `pedido_draft_id`（从 Pedido 草稿卖出；同一事务内以 `filter(status=open).update(status=sold)` 标记，影响 0 行即回滚）。校验 付款总额 = 货 + 费用。错误页经 `_sell_error()` 渲染，草稿购物车会被重新装回。
- **统计口径**：`order_tender_amounts()`（services/dashboard.py）在整单可见时返回完整付款（货 + 费用），按品类过滤时按比例缩到过滤后的货值；调用方须 prefetch `payments` 与 `charges`。销售额/利润只来自 `Sale`，因此天然不含费用。`outbound_view` 于单一 `transaction.atomic` 内 FIFO 扣减（`consume_stock_fifo`）、创建 `Sale`（`payment_method`=该行主方式）与 `SaleOrderPayment`（按方式汇总）。**向后兼容**：`outbound_view` 同时接受订单级 `payments_json`（按其汇总并校验总额一致）；缺省时回退按行 `payment` 聚合。

### 5.8a 录入页的共用部件（2026-12-17）
- `stock/templates/stock/_line_modal.html`：Sell 与 Correct order 唯一的行弹窗，`lineDialog({onSave, room, refuse, lastPrice, startsAsSample})` 返回 `{open(product, line), scanned(code), method}`。弹窗只管输入和校验，不知道购物车；库存上限、上次售价由页面回答。
- `stock/static/js/entry.js`：
  - `scanGuard({own, onScan, dialogs})`：捕获阶段监听按键，8 位以上数字、间隔 ≤50ms、以回车或 Tab 结束即判定为扫码，还原输入框并交给页面；没有登记处理的弹窗里，文本框照常收下扫码（如 Quick import 搜索）。
  - `entryDraft(name)`：`sessionStorage` 草稿。提交时标记 `sent`；**只有服务器渲染了错误页（`error`）才会恢复已标记的草稿**，否则丢弃，避免同一单记两次。
- `_photo_modal.html`：全站唯一的大图弹窗。

### 5.9 多店铺（Multi-store）
- **模型**：`Store`（core：`name`/`code`/`is_active`/`is_default`）+ `StoreProfile`（用户→home store 的 OneToOne）。`SaleOrder`/`Sale`/`ARInvoice` 新增可空 `store` FK（迁移 0028），迁移 0029 播种默认店铺（`code='MAIN'`）并回填全部历史销售/AR + 为所有已有用户建 `StoreProfile`。
- **共享 vs 按店铺**：库存按店铺分开（2026-11-01，见 5.9c）；入库单（`InboundOrder`）、供应商、产品档案**全店共享**；销售、AR、员工、报表**按店铺**。客户档案全局共享（NIF 全局唯一），但"该店铺客户"由销售归属派生（决策：shared customers, per-store sales）。
- **活动店铺解析**（`stock/stores.py`）：会话键 `active_store_id`。员工（非经理）**锁定**在 `StoreProfile.store`；经理/管理员可切换任意在营店铺或 **All stores**（聚合），未显式选择时**默认 All stores**。`resolve_active_store(request) -> (store|None, is_all)`；`store_for_new_sale(request)` 返回落账的具体店铺（All 时回退 home/默认店）；`scope_sales_by_store(qs, store, is_all)` 过滤（All 或 store 为 None 时不过滤）。
- **注入**：`stock/context_processors.py::store_context` 向所有模板暴露 `active_store`/`active_store_is_all`/`store_can_switch`/`available_stores`（在 settings 注册）；`base.html` 侧栏渲染店铺切换下拉（经理）或只读店名（员工）。切换端点 `set_active_store`（`stores/switch/`，仅经理，写会话后回退来源页）。
- **落账/过滤点**：出货 `outbound_view` 与订单修正 `save_sale_order_correction(store=...)` 写 `SaleOrder.store`+`Sale.store`（修正编辑时**保留原店铺**）；`ar_new_view` 写 `ARInvoice.store`。读侧按活动店铺过滤：销售记录 `record_view`（销售侧）、`ar_list_view`、员工列表 `employee_list_view`（按 `store_profile__store`），新建员工自动分配 `StoreProfile`。
- **读侧全量过滤（Phase 2 已完成）**：**仪表盘** `dashboard_view` + `services/dashboard.py`（`compute_period_headline`/`build_period_comparison`/`build_monthly_dashboard_snapshot`/`build_yearly_sales_overview` 均加 `store=None` 参数，经 `_apply_store()` 过滤销售与 AR；库存/采购/滞销分析保持全店共享；快照缓存键加入 store 维度）；**销售趋势**（并入 `record_view` 的无区间态）；**订单修正中心** `sale_order_correction_center_view` 列表；**客户详情** `customer_detail_view`（该客户的订单与 AR 按店铺）；**客户列表** `customer_search_view`（统计子查询按店铺 + 指定店铺时仅显示"本店客户"；2026-12-22 起每个客户的四个统计——单数、消费、欠款、最后下单——只在一条查询里算一次，类型 / 状态计数、筛选、排序、分页在 Python 里做，`_customer_in_status` / `_sort_customers` 与原来的 SQL 顺序一致：以前同样的子查询要跑 5–6 遍，线上一页约 3 秒；1803 种筛选 / 排序 / 翻页组合新旧结果相同）；**考勤** `attendance_view` 团队区（按 `user__store_profile__store`）。所有过滤 All stores 时不生效。
- **店铺管理页**（Admin）：`store_list_view`/`store_create_view`/`store_edit_view`/`store_delete_view`（`/stores/*`，`@admin_required`）+ `StoreForm`，模板 `store_list.html`/`store_form.html`，侧栏 Admin 分组入口。保存时强制"恰有一个默认店铺"；删除仅在店铺无销售/发票/员工且非默认时允许。`Store`/`StoreProfile` 亦注册进 Django Admin。
- **打印小票抬头按店铺**：`PrintProfile` 加 `store` OneToOne（迁移 0030/0031：原单例抬头挂到默认店铺，其余店铺各建一份，从默认抬头 + 店名播种）。`PrintProfile.get_for_store(store)` 按店铺取/建；`get_solo()` 退化为默认店铺抬头。小票（`sale_order_detail`）用**该订单店铺**的抬头；抬头编辑页（`print_profile_edit_view`）编辑**当前活动店铺**的抬头（All stores 时编辑默认店铺）。
- **仍待接入**：员工创建/编辑表单增加显式店铺选择（当前新建按活动/默认店铺自动分配）。

### 5.9c 按店库存（2026-11-01）

**每批货属于一家店**：`Purchase.store`（可空：新建时 `save()` 落到默认店；只有根本没有店铺时才为空）。
迁移 0068 把现有批次全部归默认店，并给所有店铺打开 `Store.keeps_samples`。

**调货 = 拆批**（`services/store_stock.move_units`）：源批次的 `quantity` 和 `remaining` 同时减去调走的件数，
目标店新建一批：同产品、同供应商、同进货单、同成本、**同日期**（`date` 是 auto_now_add，创建后再 update 回原日期），
`transfer_line` 指向这次调货。整批未动过的货直接改 `store`。
这样所有批次的进货数量之和不变——进货金额、供应商统计、FIFO 利润回溯、库存流水、进货单回滚都不用改；
列表里用 `merge_batches(batches, by='store'|'received')` 把同一进货单（直接入库：同一秒）、同产品、同供应商、同成本的批次合并成一行
（第一批的副本，`quantity` / `remaining` 求和，`parts` 是原批次，`by_shop` = `{店铺id: 件数}`，`shops` 是各店的部分；
`by='store'` 按批次现在所在的店——编辑页改库存用；`by='received'` 按 `Purchase.received_store`——进货记录用）。
`received_store`（迁移 0070）是货送到的店：新建时等于 `store`，`_split` 复制它，所以调货不改变一家店的入库量；
迁移回填：没有 `transfer_line` 的批次 = 现在的店，调货产生的批次 = 那次调货的调出店。
`load_purchases(…, store)`：选店时用 `_scope_to_shop` 把每行裁成这家店收到的部分（没有就整单不显示），
全部店铺时 `_shop_totals` 给每张单列出每家活动店铺的件数和金额。
Orders → Purchases（`orders_views.load_purchases`）、供应商页、产品详情页都用它；`receive_batches` 把同一行各店批次的 `date` 对齐，
直接入库才合得上。直接入库合并后的 "Adjust" 由 `_direct_edit_links` 给每批一个链接。进货单编辑页和产品编辑页仍按批次（标了店名）。

**加价只记在调货账上**：移过去的批次保留真实成本，所以公司总利润与哪家店卖出无关；
`StockTransferLine.amount = cost_total + markup_per_unit × quantity`（期初调拨为 0）。
`balances()` 把双向调货金额与 `StoreSettlement` 相抵，得出"谁欠谁多少"。

**免费调货与撤销**（迁移 0069）：`StockTransfer.FREE = (OPENING, COUNT)` 的调货行加价和金额都是 0（`COUNT` = "Stock count"，产品编辑页和 Transfers 页勾 No charge 时用）。`undo_transfer(transfer)` 只接受 `UNDOABLE = (MANUAL, OPENING, COUNT)`：先检查调入店每款还有足够件数（不够整笔拒绝），再用 `_split(batch, n, from_store, None)` 退回——先退 `transfer_line` 指向这笔的批次，再退调入店最新的批次——最后删除调货（行级联删除，批次的 `transfer_line` 置空）。`waive_transfer` 只接受 `SALE`：行的 `amount` 和 `markup_per_unit` 置 0，记 `waived_at`。结账记录直接删除。视图 `stock_transfers_view` 的 action：`move`（`free=1` → COUNT；`next` 经 `url_has_allowed_host_and_scheme` 校验后跳回）、`undo`、`waive`、`unsettle`。

**单店利润**：`transfer_margins(start, end, *, category_ids, channel)` 返回 `[(store_id, 日期, 金额)]`——
每条调货行（期初除外）在调货当天给调出店 `+markup_per_unit × quantity`、给调入店同额的负数，合计为 0。
`transfer_margin(store, …)` 是一家店的净额（`store=None` 为 0）。看板：`compute_period_headline`（环比）、
`build_monthly_dashboard_snapshot`（选店时加进 `month_sales_profit` 与渠道卡片，`month_transfer_margin` 给毛利卡片；
店铺对比每家店都加）、`build_yearly_sales_overview`（选店时按月加）。选了渠道时只算 `sale_order` 属于该渠道的调货。
销售行自身的利润（`Sale.cost_basis`）仍是真实成本，产品排行等按产品的利润不含加价。

**扣库存**（`consume_stock_fifo(product, qty, store, *, sample, own_only, user, sale_order)`）：
- `store=None`：所有批次一个池（没有店铺时 / 旧调用）。
- 正价销售：`bring_in_for_sale` 先确保本店有足够的**正价件数**——本店库存减去样品（`keeps_samples` 且有货时 1 件），
  缺的从其它店的正价件数调过来（`StockTransfer.SALE`，同一订单同一方向复用一张调货单），再按本店批次先进先出扣。
  其它店也只剩样品时报 "Only the shop samples are left … sell it as a sample"。
- `sample=True`：只扣本店（不跨店调货），本店没有就报错。
- `own_only=True`：修正库存用，只动本店，不调货。
- **归还**（`restore_stock_fifo(product, qty, store)`）：先填本店批次的空位；不够时填别店批次的空位再拆过来（不记欠款，原调货照旧）。
- 调用点：`outbound_view`（`active_store`）、`order_corrections`（归还用订单原店铺，扣用目标店铺；改单时原来按样品卖的产品继续按样品）、
  `api_adjust_total_stock`（当前店铺，`own_only`）。

**收货分配**：`InboundPendingItem.allocation`（`{"店铺id": 件数}` JSON）。`clean_allocation()` 清洗，
`split_for_receipt()` 要求合计等于数量（只有一家店时全给它），`receive_batches()` 每家店建一批。
直接入库（无供应商）在提交时校验；暂定单在"保存"时保存分配、在"确认收货"时校验，不合格则保存后拒绝收货。

**收银台**：`till_stock(product, store)` → `stock`（本店可正价卖的件数 = 各店库存减各自样品之和）、
`sample_here`、`shops`（每家店的数量和是否有样品）；`check_barcode`（`?scope=stock` 时给合计）和 Pedido 草稿行都用它。

**列表与页面**：`shop_split(product_ids, here=None)` 给每家店的 `name` / `label` / `initial` / `units` / `here`（只有一家店时为空）。
产品列表用 `_stock_badge.html`：在某一家店里，彩色数字 = 本店件数（`p.shop_here`），下面小字 = 其它店（`p.shop_others`）；
全部店铺时彩色数字 = 合计，下面写各店（手机用首字母）。`get_filtered_product_list_state(…, stock_store)` 给出 `list_stock`
（选店时 = 该店件数，否则 = `total_stock`），库存筛选、排序和 "in stock" 计数都用它；导出不传 `stock_store`，仍按合计。
侧栏 / 详情页显示"Khan 3 · Scentory 2"。编辑页 Stock batches 用 `merge_batches(by='store')`，每格一家店，
`api_adjust_batch_group` 把一格（同一店同一产品的几个批次）改成一个总数。

**销售渠道**（2026-11-02）：`orders_views.resolve_params` 读 `?ch=`（`dashboard.normalise_channel`），`load_orders` 给每单
`kind`（客户类型 revenda / retail），`filter_channel` 在 Sales 列表和 Export PDF 里筛；Today 页模板直接看 `order.customer.kind`。
Today 的 `?ch=`（2026-12-22）：`daily_summary_view` 用 `services/dashboard.orders_in_channel`（SaleOrder，按订单客户）和 `sales_in_channel`（Sale，同 `_apply_channel`）筛订单、利润、14 天柱、上周同日；入库不筛。`day_url()` 让前后一天、日期框、柱子、Full records 都带 `ch`。每行 `line_margin`、Top 产品的 `profit` / `margin` 由 `_margin(profit, revenue)` 算（收入 ≤ 0 为 None），只在 `is_superuser` 时填。
看板选了一家店时库存部分（库存总量、Capital locked、Slow movers、香水库存）只算这家店。

**Shopify 不变**：推送的仍是两店合计（`shopify_sync._inventory_targets`，有分装的 100ml 款 = 合计 − `DECANT_RESERVE`(2)，
正好是两家店各一瓶样品）。调货不改变合计，所以不推送。

**Shopify 分装售价（2026-11-17）**：`shopify_sync.decant_price` 同时服务建品和价格同步；10ml = 正装价 × 10% + €2.00，5ml = 正装价 × 5% + €2.50，沿用 HALF_UP 到分。两个固定费用各增加 €2.00，库存目标与预售保护独立于此定价规则。

**期初**：`manage.py split_opening_stock --to Scentory --units 2 [--apply]`：每款从默认店给目标店 N 件（不足 N 件全给，
已归档产品不动），一张 `OPENING` 调拨，不记欠款；第二次执行被拒绝。

### 5.9d 财务（Finance，2026-11-04）

视图在 `stock/finance_views.py`（全部 `admin_required`），数字都在 `services/finance.py`。
净利润 = `compute_period_headline(start, end, [], True, store)` 的毛利 + `SaleOrderCharge` − 按 `period` 的 `Expense`；
不读看板快照，因为看板默认只筛香水。现金流按实际日期：`SaleOrderPayment`（旧订单用 `Sale.payment_method`）、`ARPayment`、
`SaleOrder.card_fee`、`OwnerFunding`、`Expense.paid_on`、`SupplierPayment.paid_on`、`StoreSettlement`（只在单店时）。
`method='owner'` 不进现金和银行，算进 `owner_summary`。

**总览的图（2026-12-15）**：数字在 `services/finance_trend.py`，用 HTML/CSS 画（`_finance_columns.html`、`.fin-hbar`），不用外部图表库。`month_trend` 一次读完 6 个月的销售再按月分，结果必须和 `month_profit`、`month_cash` 一致（`test_finance_overview.TrendTests`）；`payables_from` 之前的月份 `tracked=False`，`net` 和现金是 None。总览只读一次 `payables()`，传给 `unpaid`、`business_value`、预测和待付列表。

**付款面板**：`finance_views.payment_panel`（`finance/suppliers/<id>/panel/?next=`）返回侧边面板，付款单状态统一来自 `finance.bill(order)`；是否还欠用 `finance.owing()`（差额 ≥ €1），Purchases 也用它。`payment_add` 按 `next` 回到原页。

**各店付各的（2026-12-16，不存表，没有迁移）**：`SupplierPayment.store` 是付款的店。`finance._covers(order, goods)` 按付款日期先把每笔付款抵付款店自己的货，
多出的再抵其它店，最后剩下的算付款店多付；所有按店的数字都从它来。`bill(order)['shops']` 是每家的应付、已付、`ask`、到期表，整单的到期表是各店相加；
`shop_bill(bill, store)` 取一家，键相同；`payables(store)`、`unpaid(store)`、`owes(order, store)` 同理。`pay_rows()` 给付款面板的每一行，
`payment_add` 收多个 `store` 和 `amount_<店 id>`，在一个事务里各记一笔。`split_payment()`（`finance/payments/<id>/split/`）把一笔拆成每家一笔。

`purchase_shares(payment)` 就是这笔付款在 `_covers` 里的结果，加起来等于付款；有一行没分配时返回空。`share_debts()` 并入 `store_stock.balances()`（返回 `parts`），
`share_margins()` 并入 `transfer_margins()`，所以加价走和调货一样的路径。`store_stock` 里这两处是函数内导入，避免和 `dashboard` 循环。

### 5.8b2 入库成本：IVA、运费、发票（2026-11-04）

`InboundPendingItem.cost_price` 始终是**报价**（不含 IVA），`InboundOrder.iva_rate` / `shipping` 和行上的 `shipping_share` 分开存，
未收货时可以随便改；`InboundPendingItem.unit_cost` 用 `services/inbound_costs.py::unit_cost` 现算。

确认收货时批次 `Purchase.cost_price` 写**最终成本**，`net_cost` 写报价，`iva_rate` 写税率。这样 FIFO、利润、财务不用知道 IVA 的存在；
`_split`（调货拆批）会带上这两个字段。`_last_net` 读「上次进价」时优先用 `net_cost`，所以价格提醒比较的是报价，不会因 IVA 误报。

- **运费校验**：`check_shipping` 在创建暂定单和确认收货时都跑，总和不等就拒绝；只存草稿（Save）不校验，方便分几次填。
- **回滚**：`inbound_rollback` 按（产品，报价）重建暂定行并恢复 `shipping_share`，最后一行拿余数，保证总和等于 `order.shipping`。
- **财务**：`finance._order_lines` 用 `unit_cost`，运费随行分到各店，所以欠款和两店分摊都已含 IVA 和运费。`payables()` 忽略不足 €1 的差额（`ROUNDING`），分到分的四舍五入不会留下「欠 0.01」。
- **发票**：`InboundOrder.invoice_file` 用 `PrivateStorage`，文件在 `settings.PRIVATE_MEDIA_ROOT`（`private_media/`，已 gitignore），不走 `/media/`，只能经 `@manager_required` 的 `inbound_invoice` 视图读取。`check_invoice` 限格式和 10 MB。

### 5.8c 撤销收货（Inbound rollback）

确认收货是一下点击，点错了就凭空多出一批库存。
供应商详情页每张**已收货**的入库单旁边有 **Undo receipt**，
把收货那一步整个反过来做（`services/inbound_rollback.py`）：

1. 删掉这张单产生的 `Purchase` 批次 → 库存跟着回退
2. 按产品和单价合并重建 `InboundPendingItem`，`allocation` 取各批次的 `received_store`（2026-11-02 起）→ 单子回到「待收货」，重新确认时不用再分店
3. `status='pending_receipt'`、`received_at=None` → 同时**退出供应商时效统计**（本来就没到货）

**唯一的硬规则：这批货一件都不能卖过。**
卖掉一件，它的成本就写进了那笔销售的 `cost_basis`；删掉批次会让那笔销售
描述一批 app 认为不存在的库存。所以只要有任何批次 `remaining != quantity`，
**整个操作直接拒绝**（而不是做一半），页面上把按钮换成 "Cannot undo"
并在 tooltip 里说明原因。事务内会**重新检查一次**——页面打开期间可能刚好卖掉一件。

**批次是一条一条删的**，不是 queryset 批量删：批量删不触发 per-row signal，
而那个 signal 正是通知 Shopify 库存减少、以及重算香水价格的地方。

限经理操作（删库存的动作，不该和误点收货的是同一个人随手完成）。

**入口与直接入库**（2026-11-02）：Orders → Purchases 的记录面板底部也有 **Roll back**（`load_purchases` 给每组 `rollback_url` / `rollback_ids` / `can_rollback` / `rollback_reason`）。没有供应商的直接入库（2026-11-02 起不能再建，`inbound_view` 拒绝）按"同一次保存"分组：按时间排序，相邻批次相差 ≤ 10 秒算同一次；`roll_back_direct(ids)` → `direct_stock_in_rollback` 视图。`_untouched()` 是两者共用的规则：有批次卖过（`remaining != quantity`）或带 `transfer_line`（调到了另一家店，调货单还记着欠款）就整体拒绝。

### 5.9b 供应商到货时效（Supplier lead time）

时效 = `InboundOrder.placed_at`（下单给供应商）→ `received_at`（确认收货）。
**两个时间戳都由 model 自己打**（`save()` 里给新单打 `placed_at`，`mark_received()` 打
`received_at`），不是靠某个 view 记得去写 —— 漏打一次，这一单的时效就永久丢了。

**原来的做法是错的**：靠 `received_at > created_at` 猜"这行有没有真实数据"。
后果是 212 张已收货的单里只有 16 张被统计：
156 张 `received_at == created_at`、**40 张 `received_at` 干脆是 NULL**
（`status` 默认值就是 `'received'`，直接建单就不会有收货时间）。
同一天下单同一天到货的单也会被这个过滤悄悄丢掉。

现在的规则很直白：**`placed_at` 和 `received_at` 都有 = 统计；缺一个 = 不统计**。
没有 `placed_at` 的历史单**永远不参与**——没有诚实的办法凭空造出下单时间。
迁移 0049 只回填两种确定的情况：还没收货的暂定单（`created_at` 就是下单时间），
以及原本就被统计的那 16 张（否则店里现在看到的平均值会全部消失）。

所以数字是**从少到多、越来越准**的，供应商列表和详情页都显示 `n=样本数`。

**查为什么某一单没被统计**：`python manage.py lead_time_report --supplier PERFUME`
会逐单打印 计入/跳过 和跳过的原因（只读）。

**手工补一单**：Django admin → Inbound orders 里 `status` / `placed_at` / `received_at`
是**可编辑**的，列表还有一列直接显示时效或跳过原因。
在这两个字段存在之前收的货，只有店里知道真实日期 —— 让店里填是诚实的，代码去猜不是。
跳过原因只有一个定义（`lead_time.why_not_measured()`），admin 和命令共用，不会两边说法不一致。

### 5.10 门店可售分类（Store sellable categories）

库存、进货、供应商是全公司共享的；**卖什么**才是分门店的。
`Store.sellable_categories` (M2M → Category) 为空 = 该店销售全部分类。

| 门店 | 定位 | 可售 |
|------|------|------|
| Khan Perfume (90A) | 仓库 + 门店 | 全部（香水 + 手机配件/电子） |
| Scentory (SHOP2) | 纯香水店 | Perfumes |

生效范围由 `stock/stores.py::scope_products_by_store()` 统一实现，调用点：

- `product_list_view` —— 按当前门店过滤目录（All stores 不过滤）
- `check_barcode` / `products_autocomplete` —— 收银台查询默认按门店过滤

**例外：进货必须看到全部目录。** 库存是全公司共享的，Scentory 的账号收货时
也可能收到别家店卖的货，所以 `inbound.html` 在请求上带 `?scope=stock`，
由 `view_helpers.py::_lookup_scope()` 放行。改动这两个端点时不要丢掉这个参数。

调整门店可售分类不需要改代码：Django admin → Store → Sellable categories。

### 5.11 配件代码已移除（2026-11-01）

店里只录香水（2026-10-29 删除了 Accessories / Shisha 分类）。之后把只为配件存在的代码一起删掉，
迁移 `0067_remove_accessory_models` 删表：

- 机型适配：`DeviceModel` / `DeviceAlias` / `CompatibilityGroup`，以及 `Product.universal_fit`、
  `device_models`、`compatibility_groups`；收银搜索不再按机型并入结果。
- 货架图（Shelf 页面）：`ShelfAxis` / `ShelfOption` / `ShelfStyle` / `ShelfStock` / `ModelShelfNote`。
- 分类自定义属性：`CategoryAttribute` / `AttributeOption` / `ProductAttributeValue`。
- 内部条码：`services/barcodes.py` 与 `Product.barcode_is_internal`。新产品必须扫 EAN，
  老产品上已有的 `29…` 条码照常可用（它们就是普通条码）。
- 种子命令 `seed_phone_models` / `seed_accessory_attributes` / `seed_shelf`；`Category.form_kind`
  只剩 `general` / `perfume`。

### 5.13b 产品列表的分类筛选

列表页的分类 chips **只显示顶级分类**（十二个 chip 不是筛选器，是一堵墙）。
点顶级分类会带出**它下面所有子分类的产品** —— `category_with_descendants()`
逐层展开整棵子树（不假设只有一层），并**带环检测**。

### 5.14b 模板里的两个坑

**`{# ... #}` 只支持单行。** 跨行写的注释**不会被当成注释**，会原样渲染到页面上
（店里看到的就是一堆乱码）。多行注释必须用 `{% comment %}`。
`stock/tests.py::TemplateHygieneTests` 会扫描所有模板拦截这个问题——
`manage.py check` 不编译模板，只有测试能发现。

**`{% render_field %}`（widget_tweaks）不接受带过滤器的属性值。**
`id=x|add:"_id"` 会抛 `add requires 2 arguments`。用 `field.id_for_label`。

### 5.13y 产品类型（`ProductType`，2026-11-05）

`models/product_types.py`。Type 是表，规则是行上的开关；`Product.product_type` 是指向 `code` 的外键，所以字符串筛选
`filter(product_type='coffret')` 仍然可用，代码里要原始值就读 `product_type_id`。`code` 创建后不变，改名只改文字。

产品名称每行都要读 Type，为了不在所有页面加 `select_related`，`ProductType.for_code()` 读一份进程内副本，
有效期 30 秒（`TTL`）。同一进程保存时立刻清空，其它 worker 最多晚 30 秒。测试改了行要 `addCleanup(clear_type_cache)`。

管理页在 `catalog_views.py`，逻辑在 `services/catalog_admin.py`。

**改名和合并**（`rename_brand`、`rename_line`、`merge_brands`、`merge_lines`）在同一事务里重写 `Product.brand`、`Product.model`，包括已归档产品，
因为名称和报表读的是文字。名字被占用抛 `NameTaken`，页面提示合并。`tidy_product_names` 用同一组函数。

**品牌 logo**：`services/brand_logo.py::clean_logo` 用 Pillow 打开校验（不信扩展名，不收 SVG），转成最长边 256px 的 PNG，存 `media/brand_logos/`。
模板用 `{% load brands %}{% brand_logo brand size=28 fallback=name %}`，`brand` 可以是 None，样式写在标签里，不需要 `collectstatic`。
PDF 的 `_brand_logo` 文件缺失时跳过。`empty_brands` 默认不包括有 logo 的品牌，手动删除传 `keep_logos=False`。

### 5.13y1 产品名称和搜索（2026-11-05）

名称都经过 `Product._with_type()`：`name_word` 放在型号和名称前面，品牌仍在最前（`display_name`、`list_name`、`title_parts`）。Shopify 标题走 `shopify_sync` 自己的拼法，不受影响。

搜索统一用 `services/product_search.py::product_search_q`：按空格拆词，每个词必须出现在某个字段里，字段包括 Type 的 `name_word`、`name`。

`services/availability.py` 放“客人能买到什么”：`SAMPLE_RESERVE`、`product_ids_on_order()`、`offerable_ids()`，导出和 PDF 共用一个规则。

### 5.13y1b 批发目录投影（`services/wholesale_catalog.py`，2026-11-05）

为客户门户准备的数据层，现在由内部样板页 `catalog_view` 使用（架构见 2026-11-05 的 wholesale portal 设计文档第 6、7 节）。
`catalog_rows()` 返回白名单字典：没有件数、成本、零售价，页面拿不到就泄露不了。这个模块不能 import `stock.views`，
所以 `customer_catalog_case` 移到了 `services/names.py`，`LOW_STOCK_BELOW` 移到了 `services/availability.py`。

`catalog_rows()` 取产品时 `select_related('brand_master', 'concentration', 'category')`（2026-12-22）：名称里的浓度（EDP）以前每个产品一条查询，127 个产品 153 条，现在 26 条；测试 `ListQueryCountTests` 固定 Catalog / Prices / Products 的查询数不随产品数增长。

可售量 `sellable_units()`：有效门店逐店扣样品，加未分配门店的批次；停用门店不算。客户只看到 `availability()` 的三种状态，在途不算第四种。

型号顺序：`units_sold()` 取累计销量，同一品牌、同一 Type 内按型号合计排序，PDF 和目录规则相同。销量只用来排序，不输出。

`services/restock_requests.py`：`RestockRequest` 在下一次到货前有效，“有效”是算出来的（`created_at` 晚于最后一批 `Purchase.date`），不写状态字段。
一个周期内按客户去重，没有客户时按用户去重；客户账号上线后传 `customer` 即可。有货的产品拒绝申请。申请数只在后台显示，`catalog_rows` 只给当前用户一个 `requested` 布尔值。

### 5.13y1c 批发下单流程（`wholesale_views.py`，2026-11-06）

客户门户的样板：页面只有经理能进，用 Django User 代替客户账号，`Ver como` 把预览客户存在 session。`stock/models/wholesale.py` 有 `CartLine`、`OrderRequest`、`OrderRequestLine`。

- `services/wholesale_benefits.py`：纯计算，不读数据库。`build_quote(lines, destination)` 给出所有金额、运费状态、进度文案和指纹。先算 S 再定档位，所以优惠不会把订单拉回门槛以下。
- `services/wholesale_cart.py`：页面只传产品和数量，价格每次在服务器算。提交时比对 `fingerprint`，再由 `submissions.claim` 防重复，都在一个事务里。
- 路由名用 `wholesale_` 前缀；不要用 `catalog_` 开头，那是 Settings → Catalog。
- 选款：`services/wholesale_picks.py`。`pick_mode` 返回 list / perfume / 空，`CartLine.picks` 和 `OrderRequestLine.picks` 存 `{id, name, barcode, quantity}`，`id` 在 list 模式是 ProductContent，在 perfume 模式是 Product。有选款时数量只来自 picks，页面传的 quantity 不算。Pedido 也一样：每行一个隐藏的 `picks`（JSON，和 `product_id` 平行），`pedido_views._read_lines` 用 `clean_picks` 校验，存在 `PedidoDraft.lines[i]['picks']`；`pick_fields()` 给产品搜索和 Quick import 返回 `pick_mode` / `pick_options`；`pedido_pdf._product_cell` 把选择印在产品下方。线上订单转 Pedido 时 picks 随行带过去，`_follows_quote` 把店主改过的 picks 写回订单行。
- 订单状态：`services/wholesale_orders.py`。`OrderRequest.pedido` 一对一连 `PedidoDraft`。`pedido_view` 下载 PDF 时调 `confirm_from_pedido`，`views` 售出时调 `complete_from_sale`。客户改单用 session 的 `wholesale_editing` 记住订单；店里先确认的话，购物车里的修改被丢弃并提示，否则会发成第二张单。
- 在路上：`availability(units, on_way)` 只有 `out-stock` 不能下单，`product_ids_on_order` 是唯一来源。措辞和 PDF、Pedido 的 `incoming` 一致。
- 客户折扣：`wholesale_views._customer` 用 `last_discount` 算好放到 `customer.portal_discount`，一次请求只算一次，`customer_price` 读这个值。这和架构文档 6.1（只用明确设置的折扣）不同，接账号系统时要定下来。
- 运费：`SHIPPING_FEE` 在 `wholesale_benefits`。`OrderRequest.shipping_fee` 存下单时的金额，空值表示待确认；`total` = 货款 + 运费。`delivery` 取值 delivery / point / pickup，point 和 delivery 走同一套区域规则。
- 过去的销售：`sale_view` 只查 `customer` 等于当前预览客户的 `SaleOrder`，只把产品、数量、单价、金额传给模板，成本和付款都不传。
- Catálogo 的 tab 计数在 Python 里算：`catalog_rows` 取不含类型和品牌的全部行，先算类型计数，再算品牌计数，最后筛选分页。
- 接账号系统时：`CartLine.user`、`OrderRequest.submitted_by` 换成客户身份，`customer` 由账号绑定决定，不再读 session。`OrderRequest.customer` 现在是 SET_NULL，架构文档要求上线时改成 PROTECT。

### 5.13y1g B2B 总览（`services/b2b_overview.py`，2026-11-08）

- 所有数据按客户分组一次查出，只有购物车金额逐个客户算（`cart_quote`）。行为记录在 `PortalVisit`（客户 × 天，浏览次数、最多 20 个搜索词），由 `PortalGuard` 在客户打开目录页面时调用 `portal.record_visit` 写入；购物车汇总、香水搜索这类 fetch 请求不算。
- `CustomerAccount.last_seen_at` 最多每 5 分钟更新一次。

### 5.13y1f 客户账号（`services/portal.py`、`middleware.py`，2026-11-07）

- `CustomerAccount`（User 一对一、Customer PROTECT、规范化手机号唯一、状态）和 `AccountLink`（一次性链接，只存 SHA-256 摘要）。设计见 `docs/superpowers/specs/2026-11-07-customer-portal-design.md`。
- `RequestTiming` 中间件（`middleware.py`，排在最前，2026-12-22）：每个请求往 stderr（PA 上落在服务器日志 server.log）写一行 `timing GET /path/N/ 200 total= cpu= db= q=`（毫秒；路径里的数字换成 N，不带查询参数，跳过静态文件），只走 `inventory.timing` logger 的 StreamHandler，不写数据库；`pa_deploy.sh stats` 汇总。`.env` 设 `REQUEST_TIMING_LOG=False` 关闭。db 包括查询、提交（SQLite 在这里等读者放锁并同步文件）和建立连接（2026-12-22 起，在请求期间临时包住连接的 `_commit` / `connect`）。SQLite 在进程内执行，它的计算也算进 cpu：cpu 接近 total 是算得慢，远低于 total 是在等（磁盘、锁、网络或主机抢不到 CPU）。
- `stock/startup.py` 的 `WarmUp`（MIDDLEWARE 第一项，2026-12-22）：应用加载时导入全部视图（经 URL 表）并把全部模板编进缓存加载器，然后抛 `MiddlewareNotUsed` 退出请求链；每个进程一次，测试里关闭，`.env` 设 `WARM_UP_ON_START=False` 关闭。写一行 `timing GET /(warm-up)/ 200 total= cpu= db=0 q=<模板数>`，`stats` 把它当一个页面列出。任何错误只记警告，不影响启动。原因：重载后第一个请求等了 40 秒（从网络盘读代码和模板）。
- `SessionRefresh` 中间件（紧跟 SessionMiddleware，2026-12-22）：有数据的会话最多每 `SESSION_REFRESH_SECONDS`（默认 300）写一次，用会话里的 `_refreshed` 时间戳判断，12 小时闲置登出照样顺延；登录时由 `signals.stamp_session_on_login` 先盖戳。`SESSION_SAVE_EVERY_REQUEST=False`：以前每个登录请求都写一次 SQLite，网络盘上慢，还会让其他 worker 缓存的页全部作废。
- `PortalGuard` 中间件默认拒绝：客户账号只能打开 `CUSTOMER_PAGES` 里的页面名称。新增给客户用的页面必须加进这个集合，否则客户打不开；内部页面什么都不用做。
- 目录视图用 `@catalog_access`：客户账号（且 `may_enter`）直接进，其他人仍走 `login_required` + `manager_required`。`wholesale_views._customer` 对客户返回账号绑定的客户，忽略 Ver como。
- 客户页面用 `stock/portal_base.html`（`_shared` 里的 `base_template`），侧边面板在 `stock/_side_panel.html`，两个框架共用。

### 5.13y1e 规则设置（`services/rules.py`，2026-11-07）

- 规则是 `BusinessSettings` 的字段，`SECTIONS` 列出标签、单位、范围，页面和校验都从它生成。
- `BusinessSettings.current()` 每个请求只读一次（`request_started` 清空，`save()` 也清空），循环里调用不增加查询。测试里改了规则要 `addCleanup(forget_current)`。
- 批发规则通过 `rules.wholesale_policy()` 传进 `build_quote`；`build_quote` 不带参数时用 `DEFAULT_POLICY`，所以纯计算的测试不碰数据库。订单的 `policy` 快照保存下单时的规则。
- 各模块原来的常量（`MINIMUM`、`IVA_RATE`、`LOW_STOCK_BELOW` 等）只作为默认值保留，不要再直接拿来判断。

### 5.13y1d 供应商付款条件和 Orders 导出（2026-11-06）

- `InboundOrder.pay_instalments`、`pay_first_due` 只存计划，金额和日期由 `finance.schedule` 现算，所以改单不会留下过期金额。`pay_first_due` 为空表示默认 30 天，跟着发票日期走。
- `finance.order_terms` 是单张的到期信息，`supplier_forecast` 按月汇总，`received_by_shop` 按 `received_store` 算收到的货，调货不影响。
- Receive：`read_terms` 在写入前校验，`apply_terms` 和保存在同一事务；Paid 只付还欠的部分，重复保存不会重复付款。
- `orders_views.export_report` 按 `view` 分发到 `sales_report_pdf`、`inbound_report_pdf`、`analysis_report_pdf`。

### 5.13y2 产品之间的连接（`ProductContent`，2026-11-05）

`services/product_contents.py`。一行是一个名称，`linked` 可空；`name` 总是存着，所以被连接的产品归档或删除后名称还在。
`Product.lists_contents`（`is_mix` 或 Type 的 `has_contents`）决定这份清单是否显示。2026-11-16 起 `is_mix` 不再由表单勾选，而是 `save_contents` 写入：非礼盒、2 行以上为 True。

**只用于显示，任何地方都不看它来动库存。** 不能连接到自己或 Mix（`_clean_link`）。

客户 PDF 用 `pdf_links(products)` 一次取齐，`target_id` 只在目标也在这份 PDF 时才有值：reportlab 碰到不存在的锚点会直接抛错，导出失败。
锚点是 `p<id>`，名称过 `xml.sax.saxutils.escape`。

### 5.13y3 同款香味（`Product.scent_source`，2026-11-16，迁移 0095）

`scent_source` 是指向自己表的 FK（`SET_NULL`，反向 `scent_versions`），永远指向最初的香水：
- `save_contents`：非礼盒、只有 1 行且连接到产品时，把它（经 `scent_root` 上溯一层）写进 `scent_source` 并清掉这一行；表单已选了另一款时不覆盖，行照留。
- `ProductForm.clean_scent_source` 拒绝自己和自己的版本，选了版本就换成它的香水；`save` 之后 `adopt_versions` 把本产品原来的版本改指向它的新香水，所以只需上溯一层。表单字段的 queryset 是 `all_objects`，香水归档后编辑版本不会报错；`scent_source_choice` 让卡片在表单报错后显示刚提交的那一款。
- 继承属性：`scent_parent`（不看归档）、`scent_top` / `scent_heart` / `scent_base`、`scent_gender` / `scent_gender_label`、`scent_families()`、`inspiration_label`、`note_lines`、`composed_description`。筛选用 `Product.gender_q(g)`：`Q(gender=g) | Q(gender='', scent_source__gender=g)`。
- 读继承值的列表都要 `select_related('scent_source')`：`_build_product_queryset`（产品列表和导出）、`catalog_rows`（另外 prefetch `scent_source__fragrance_families`）。
- `also_in` 把 `scent_versions`（默认 manager，不含归档）排在清单所有者后面；`product_page_links` 返回 `scent_source`，版本标签用 `version_label`（Type + 容量）。
- `pdf_links` 把版本当作一行清单：版本 → 香水（香水归档时 `target_id` 为空），香水 → 能买到的版本。内容行和版本只调用一次 `offerable_ids`，查询数固定（`test_links_cost_a_fixed_number_of_queries`）。
- 迁移 0095 的 `forward` 规则同 `save_contents`，最后把连接链压平；两个产品互相连接时只转换先处理的那一个，不会成环。Shopify 文件没有改。

### 5.13y4 香调文字：快速导入、清理、提醒（2026-11-21，迁移 0096）

`services/scent_text.py` 只处理字符串，不碰 ORM（迁移用历史模型调用它），家族以 `(id, name, tag)` 传入。
- `read_scent_text(text, families, gender=False, phrases=False)` 逐行读：三层香调（`LAYER_LINE`，分隔符为冒号或破折号；`BARE_LAYER_LINE` 没有分隔符，值里必须有逗号）、`FAMILY_LINE`、`INSPIRED_LINE`（要有冒号或 `KNOWN_HOUSES` 里的品牌，"Inspirado na natureza" 不算）；`gender` / `phrases` 只给快速导入用。值要过 `_is_list`：不含句子标记（沿用 `note_parser` 的 `PROSE_MARKERS`、`TAIL_CLAUSE`）、不含带空格的破折号、不以冠词开头、每项不超过 40 字。带行内值、下一行紧跟普通文字的标签当作小标题，不读（`_runs_on`）。emoji 在写入字段前去掉。没删任何行时 `prose` 等于原文。
- 家族词：先对家族的 name / tag 分词匹配，再用 `FAMILY_STEMS`（葡语词干 → 英文家族词）；有一个词对不上，整行就不算（快速导入在句子里只取开头连续能认出的词）。
- `tidy(data, families)`：名称等于型号时清空；认出的行从描述删掉，字段空着才填，家族只在没有时填。`ProductForm._tidy_scent` 在 `clean()` 末尾调用它，迁移 0096 用 `values()` + `update()` 对每个产品调用一次，家族用 through 表 `bulk_create`。
- 快速导入：`catalog_views.parse_scent`（`api/parse-scent/`，经理权限，POST `text`）返回 `notes`、`families`、`inspiration`、`gender`、`description`；页面只替换返回了值的字段。
- `services/scent_info.py`：`incomplete_q()` = Perfume + 有剩余批次 +（描述为空 / 三层香调连同 `scent_source` 都空 / 自己和 `scent_source` 都没有家族，用 `Exists`）。产品列表的 `info=incomplete` 经 `product_list_extras` 进 `get_filtered_product_list_state`，所以导出也按它筛；经理看到 `incomplete_count()`；筛选时当前页 prefetch 家族，再用 `missing_parts` 写出每行缺哪几项。

### 5.0a 样品销售（2026-11-26，迁移 0097）

- `services/store_stock.py`：`full_price_obtainable(product, store)` = 本店"库存 − 样品" + 其它在用店铺各自的"库存 − 样品" + 未分店批次；`bring_in_any(product, qty, store)` 让本店持有 qty 件（样品算在内），缺的先拿别家的原价件、再拿别家的样品、再拿未分店批次，经 `move_units(..., reason=SALE)` 记调货（同一单复用 `_sale_transfer`）；合计不够才抛 "Not enough stock … both shops have m"。`till_stock` 多返回 `total`（在用店铺 + 未分店的全部件数），Sell 的 `_sell_line_ctx` / `check_barcode` 带出去。
- `services/stock_ops.py`：`split_for_sale(product, qty, store, sample=False) -> [(units, is_sample)]`；`consume_for_sale(...) -> [SalePart(quantity, is_sample, cost_basis)]` 逐段调用 `consume_stock_fifo`。`consume_stock_fifo(sample=True)` 改用 `bring_in_any`（不再要求本店自己有）。拆分在扣库存的事务里按当时库存算，所以同一单同一款两行时第二行看到的是第一行扣完后的库存。
- `outbound_view` 和 `order_corrections.save_sale_order_correction` 每行调 `consume_for_sale`，每段写一条 `Sale`；补录不扣库存时一行一条，`is_sample` 取勾选。补录的购物车 JSON 每行带 `sample`（`_correction_cart_item(..., sample)`），旧的 `sample_products` 集合和 `_consume_current_stock` 已删除；归还库存仍按产品汇总。
- Pedido：`_read_lines` 读平行数组 `sample`；草稿行 JSON 只有勾选时写 `sample: true`（缺省即 False）；`draft_lines_for_form` / `_form_rows` / `sell_payload` / `_pedido_cart` 一路带出；`pedido_pdf._product_cell` 在产品名下方写 "Tester"。`pedido.html` 的 `addRow` 不再合并同款。删除表单移到主表单外（`id="pd-del-form"`），Apagar 按钮用 `form` 属性提交它。
- `sell_payload` 返回 `discount_total`；Sell 页 `pedidoDiscount > 0` 时显示 `#pedido-discount-bar`，折扣列换成每件折扣输入框（`.line-disc-input`，表头 "Disc / un"），改动只改该行 `item.discount`，不拦提交。
- B2B：`OrderRequestLine.is_sample`（迁移 0097）；`_follows_quote` 比较和重建都带上 `sample`，按报价的行顺序逐行重建，选款取每行自己的 `picks`（原来按 product_id 查，同一款两行会串）；`_draft_line` 写 `sample`。
- Sell 购物车列：Unit = `item.base`，Disc / un = `item.discount`（Pedido 有整单折扣时是输入框），`.line-net` 写 `lineFinalUnit`（`base − discount`），Subtotal = 折后单价 × 数量；购物车没有任何折扣时表格加 `.no-disc`，`.line-net` 不占位。
- 显示：`app.css` 的 `.tag-sample`（员工 "Sample"，客户 "Tester"），每行都渲染，不是样品时加 `.is-off`（`visibility:hidden`）占位。收据 PDF 的样品行标题加 " (Tester)"。

### 5.0b 进货记录的付款状态（2026-11-27）

`orders_views.load_purchases(..., with_payments, unpaid_only)`：分组的录入日期叫 `ordered_on`（原 `paid_on`，它从来不是付款日）。`with_payments`（Admin，任何店铺视图）时，被跟踪的单（录入在 `payables_from` 之后或已有付款）带 `pay_state`（`'paid'` / `'unpaid'`，由 `finance.order_due` − `order_paid` 决定）和 `last_paid_on`（最后一笔 `SupplierPayment.paid_on`）；其余为 None。`unpaid_only`：入库单不按日期过滤，只留 `pay_state == 'unpaid'`，跳过直接入库，按 `next_due` 排序，`day` 换成到期日。URL 参数 `pay=unpaid` 经 `parse_params` / `page_url` 保留，导出 PDF（`_export_purchases`）同样传入。模板：`.op-row.is-unpaid` 淡红底；`.c-line` 弹性一行，名字 `.c-name` 截断、标签不截。

单个店（`store` 不为空）：状态、到期日和金额都是该店自己的（`finance.shop_bill`，2026-12-16 起；以前按整单比例分）。All stores 时 `owing_shops` 列出还欠款的店。`inbound_order_pdf` 和 `_export_purchases` 同样处理。

性能（2026-11-27）：Unpaid 不限日期，以前把所有历史单都建好明细再丢掉已付的（400 单约 1.2 秒、1236 条查询）。现在 `_owing_order_ids(cut_off)` 先只预取 items / pending_items / payments 找出还欠钱的单 id（3 条查询），再只为这些单建明细；店铺列表在 `load_purchases` 开头读一次，传给 `merge_batches(stores=, names=)` 和 `_shop_totals(stores=)`，`can_roll_back(order, batches)` 用已预取的批次。查询数不再随单数增长（测试 `test_paid_orders_cost_the_filter_nothing`、`test_more_rows_cost_no_more_queries`），同样的 400 单约 45 毫秒、23 条查询。

### 5.0 并发写入（SQLite，2026-11-22）

SQLite 同时只有一个写入者。默认 DEFERRED 事务"先读后写"时，遇到另一个连接正在写会**立即** `database is locked`（死锁检测，不等 `timeout`）。线上同时写库的有：两家店的收银、每笔销售后被唤醒的 Shopify 目录后台线程（`SHOPIFY_CATALOG_AUTOMATION=1`）、PA 定时 / 常驻任务。
- `settings.DATABASES.OPTIONS`：`transaction_mode="IMMEDIATE"`（每个 `atomic()` 在 BEGIN 就拿写锁，排队等待）+ `timeout=20`。不开 WAL：PA 的网络文件系统无法安全共享 `-shm`。
- `CONN_MAX_AGE=600`（`.env` 可改，0 = 每个请求新开连接）+ `CONN_HEALTH_CHECKS=True`（2026-12-22）：新连接要从文件重读表结构和用到的每一页，PA 网络盘上一个新连接的单条查询 100–170 ms（本地约 1 ms）。重载会关掉连接，所以恢复备份 + Reload 照常有效。
- `init_command`（2026-12-22）：`PRAGMA cache_size=-<SQLITE_CACHE_KB>`（默认 65536 KB，`.env` 设 0 = SQLite 自己的 2 MB）+ `PRAGMA temp_store=MEMORY`。库文件约 6 MB，默认缓存放不下，订单多的页面每条查询又从网络盘读一遍；缓存只长到实际读过的大小，别的连接写库后照样清空，所以不会读到旧数据。
- 副作用：`TestCase` 的外层事务从一开始就是写事务，在同一连接上做 SQLite 在线备份会一直 SQLITE_LOCKED，所以 `BackupDbCommandTests`、`DownloadDbBackupViewTests` 用 `TransactionTestCase`。线上 `backup_db` 和下载备份都在 autocommit 下运行，不受影响。
- 提交后的回调不得抛回请求：日汇总见 5.3；`outbound_view` 的兜底 `except` 走 `_sell_failed`：令牌已被认领 = 已入账 → 警告并跳转，否则 `OperationalError` → "NOT recorded"；`_sale_order_correction_view` 捕获 `OperationalError` → 表单错误，不再 500。
- `system_log`：同一条 WARNING（指纹相同）60 秒内只写一次库，期间的次数在下一次写入时补上；ERROR、`stock.auth`（失败登录）、`django.security` 不节流。跳过前先查这一行是否还在（回滚后会不在）。

### 5.0c 操作人与改库存原因（2026-12-16，迁移 0099，只加字段和一张表）

- `SaleOrder.created_by`：收银和补录时写入；旧单为空，页面不显示。
- `InboundLog`（`services/inbound_log.py` 的 `record(user, action, order, summary, ref)`）：`order` 外键 SET_NULL，另存 `order_ref` 编号，所以取消、删除后仍能按编号查到。
- `StockAdjustmentLog` 加 `reason`、`note`、`store`、`cost`（件数差 × 进价，存正数，Audit 按增减显示正负）。三个改库存接口都经过 `_adjust_reason(data)`，没有原因返回 400。`stock_ops.last_cost(product)` 给补回的件数定价。
- 侧栏图标是 `_nav_icons.html` 里的一组 SVG symbol，`base.html` 用 `<use href="#ni-...">` 引用，不加外部请求。

### 5.0d 退货与换货（2026-12-16，迁移 0100）

- 服务 `services/returns.py`，视图 `returns_views.py`。`SaleOrder.is_return`、`return_of`、`exchange_return`；`Sale.return_of`、`damaged`；`Sale.quantity` 改为可负的 `IntegerField`（SQLite 会重建 `stock_sale` 表），`SaleOrderPayment.amount` 可为负。
- 报表都是对 `Sale` / `SaleOrderPayment` 求和，负数行自动抵减。**新写的统计要注意**：数订单用 `is_return=False`，看"最后一次卖出 / 上次售价"用 `quantity__gt=0`。
- 退货行总有 `cost_basis`（负数；报废为 0）。没有 `cost_basis` 的旧单走 FIFO 重放时，退回的件数按退货成本插回队首（`profit.unit_costs_returned`），`DailySalesSummary` 同理。
- 换货：`settle_exchange` 把退款改记到新单的付款方式上，净额就是实收实付；`card_fees.record` 用抵扣后的金额。

### 5.0e 盘点（2026-12-16，迁移 0101，两张新表）

- `models/counts.py`：`StockCount`（店、品类、品牌、状态、应用后的缺/多件数与成本）、`StockCountLine`（每产品一行，`counted` 与点数时的 `expected`）。服务 `services/stocktake.py`，视图 `stocktake_views.py`。
- `line_api` 收 `add`（扫码、±，可并发累加）或 `units`（输入；空 = 删除该行）。前端同一产品的请求排队发送，以服务器返回的数为准。
- `apply` 先用条件 UPDATE 把状态改成 applied，重复提交会被拒绝。减少走 `consume_stock_fifo(own_only)`；增加先 `restore_stock_fifo`，超出部分建新批次。后者的日志类型是 `total_stock`，库存流水按它避免重复计数。

### 5.0f 现金清点（2026-12-16，迁移 0102，一张新表）

- `CashCount`（店 + 日期唯一），服务 `services/cash_count.py`，视图 `cash_views.py`。现金收入按时间取：上次 `counted_at` 到现在的 `order.created_at`，所以清点之后的销售算进第二天。各项金额在保存时写死，以后改单不影响已点的那天。

### 5.0g 补货建议（2026-12-16，迁移 0103，两个设置字段）

- `services/reorder.py` 的 `days_left(product_id)` 给产品页估算还能卖几天，与 `suggestions()` 用同一窗口和天数。`services/dashboard.py` 的 `payment_rows(totals)` 是付款占比条的唯一数据来源（Today、订单页）。
- `services/reorder.py` 的 `suggestions()` 只读，返回 `moves`（店 → 店）和 `buys`（按供应商）。常量 `WINDOW` 60、`SAFETY` 7、`MIN_DAYS` 14、`LONGEST` 45；`BusinessSettings.reorder_cover_days` / `reorder_lead_days` 在 Rules 改。
- 可卖数用 `full_price_units`（扣掉样品）；在途用 `InboundPendingItem.quantity`，有 `allocation` 的算到对应店铺，避免给快到货的店再调货。没有店铺的批次只算进总数，不能调。
- 调货表单直接 POST 到 `stock_transfers`（`action=move`，`next=/reorder/`）。买货由 `reorder_views.reorder_view` 存进 session `reorder_to_inbound`，转到 `/inbound/?reorder=1`；`inbound_prefill` 输出 `reorderLines`，页面触发和 Quick import 同一个 `quickimport:apply` 事件。下单成功后才清掉，所以刷新不丢。
- Inbound 页脚本里的 `const IVA` 必须保留：`recalcAndSave` 每一行都用它，缺了就无法确认入库（54abaaa 误删，这次补回，`test_reorder` 有检查）。

### 5.0h 公司信息（2026-12-16，迁移 0104）

- `BusinessSettings.company_name` / `company_logo`；模板变量 `company`（`name`、`first`、`rest`、`logo`）由 `context_processors.company` 提供，登录前也有。标志经 `brand_logo.clean_logo` 转成小 PNG，存 `media/company/`，换新时删旧文件。
- `PrintProfile` 的默认值全部清空。迁移 0104：已有订单的系统沿用默认店单据上的名称；空数据库清掉旧迁移写进去的第一家店资料。

### 5.13y5 Inspired by 批量填写（2026-11-21）

`management/commands/fill_inspirations.py` 读 `stock/data/inspirations.csv`（列 `brand,line,name,inspired_by`），按 `(brand, model, name)` 小写分组匹配在售 Perfume（`scent_source` 为空的）。同组已有值时取最常见的那个补给空着的容量，否则用清单的值；从不覆盖已有值。默认只打印计划，`--apply` 才在一个事务里 `update()`。按文字分组而不是按 id，所以清单在本机整理、到 PA 上执行也对得上；报告列出仍空着的产品和没对上产品的清单行。
显示：`product_detail.html` 在描述下方单独一行 `.pdp-insp`（在 5 行折叠之外，始终可见）；`wholesale_catalog._row` 用 `composed_description()`（带 Inspirado em）；`shopify_sync` 仍传 `include_inspiration=False`。

### 5.13z 空品牌、空系列自动删除（2026-11-05）

`services/catalog_prune.py`。`stock/signals.py` 在产品改品牌/系列、硬删除、归档时，只检查它**离开的那个**品牌和系列，
不做全表扫描：这样表单里刚新建、还没挂上产品的品牌不会被别的请求删掉。`Product.objects.update()` 不发信号，
所以 `remove_categories --archive-products` 自己调用一次全量 `prune()`。

- **已归档产品不算产品**：app 里没有恢复入口。它的 `brand_master`、`series_master` 变成空，但 `Product.brand`、`model` 文字还在，销售历史和报表读的都是文字。
- **只有文字、没有外键的在售产品算产品**，避免删掉老数据还在用的名字。
- 旧数据用 `manage.py prune_empty_brands`（默认只列出，`--apply` 才删）。

### 5.14 新增 / 编辑产品

`/add-product/` 先显示 Type 卡片（`add_product_type.html`），`?type=<code>` 进入表单。`add_product.html` 与 `edit_product.html` 共用 `_product_fields.html`，
浏览器按 `type_rules`（`pfTypeRules`）显示或隐藏字段。分类是隐藏字段，新增时由 `ProductType.default_category` 决定（`ProductForm(add_type=...)`）。
Scent 字段只隐藏不移除，所以切换 Type 不丢内容；浓度和容量由 `ProductForm.clean` 清空。

- **条码必填**（新增时）；编辑时留空保留原条码（`ProductForm.clean_barcode`）。
- **名称可空**：很多香水只靠系列名就能认出（"Khamrah"），强制填写会造成重复。
- 品牌、系列、名称一律 `services/names.title_case`（每个词首字母大写；EDP、YSL 这类缩写保持大写），
  新品牌 / 新系列按不区分大小写匹配已有的，不会再出现 "LATTAFA" 与 "Lattafa" 两个品牌。
- 页面顶部预览列表里显示的名称：系列 · 名称 · 类型 · 容量（`Product.list_name`）。

**分类仍可在页面上新建**（`create_category`，`POST`，manager 限定）：子分类继承父分类的
`form_kind` 与 Shopify 开关；同一父分类下同名会被拒绝（409）并返回已有的那个。

**注意**：隐藏字段仍在 DOM 里、仍会提交，改表单结构时要确认没有值被静默清掉；
`add_product` / `edit_product` 都有测试断言每个字段只渲染一次。

### 5.15 客户产品清单：Excel 与 PDF

**为什么 WhatsApp 发出去客户看不到图片**：Excel 里的照片是**浮动图形**
（openpyxl `ws.add_image` → `oneCellAnchor` 锚在单元格上）。
已验证文件本身没问题——`xl/media/` 里图片字节都在、`ext` 尺寸正确、
桌面 Excel 打开完全正常，这就是**你自己下载能看到**的原因。

问题在**打开方式**：WhatsApp 的文档预览、Google Sheets、手机上的表格 App
**导入 xlsx 时会丢弃浮动图片**。文件是一样的字节，改文件解决不了。

**所以给客户发用 PDF**（`services/catalog_pdf.py`，reportlab，已在 requirements）。
PDF 里图片是页面的一部分，任何手机、任何预览、打印都能显示，也不会被重新排版。
产品列表的导出框里 Excel / PDF 两个按钮并排，筛选条件完全一样。

Excel 留给需要排序筛选的人；**发给客户一律 PDF**。

### 5.15b 客户清单的语言与价格

清单是**发给葡萄牙客户**的，所以 Excel 和 PDF 内容**全部是欧洲葡萄牙语**
（app 界面仍然是英文——那是给店里用的）：
Foto / Produto / EAN / Categoria / **PVP** / Preco grossista / Disponibilidade。

| 价格 | 规则 |
|---|---|
| **PVP** | app 零售价 **+ €2**（`PVP_UPLIFT`）。给客户看的建议零售价高于收银台价。 |
| **Preço grossista** | app 批发价 **− 导出时填的折扣**（`discount`），不会低于 0。 |

**折扣只给「一瓶香水该有的容量」**（`discount_applies()`）：
香水分类 **且 Type 打开了批发折扣（现在只有 Perfume）** **且 60ml ≤ 容量 ≤ 120ml**。

**两端都要卡**，这不是「大瓶」而是「正常一瓶香水」：
50ml 本身就便宜，同样减几欧会把利润减掉大半；
150–250ml 是身体喷雾，按毫升卖的，不是按香味卖的。
容量这一关已经挡掉 200ml 的喷雾，浓度那一关是为了防 100ml 装的身体喷雾漏过去。

**没记录容量的产品不打折**。这是有意的：多打了折是悄悄少赚，
少打了折是看得见、也容易补。目前 238 个香水里**有 113 个没有容量**，
所以它们不会参与折扣——要让它们参与，把 `volume_ml` 填上即可。

**PVP 永远不打折**。建议零售价不是批发价，
批发让利不应该顺手把货架上的标价也改了。

折扣框在导出对话框里，**每次导出单独填**，不改动店里的任何数据——
同一批产品可以给不同客户报不同价格。支持 `2,50` 这种葡萄牙写法。

`PVP_UPLIFT` 是一个常量，改一次就全改，不用一个个产品去调。

### 5.16 库存状态与颜色

**货架上最后一件是样品，不算可售**（`SAMPLE_RESERVE = 1`）。
可售数 = 库存 − 1。清单上把样品当作可卖，要么丢了展示样，要么让下单的客户失望。

| 状态 | 实际库存 | 可售 | 颜色 |
|---|---|---|---|
| Available now | ≥ 4 | ≥ 3 | 淡绿 |
| Low stock | 2–3 | 1–2 | 淡黄 |
| In stock soon | 0–1 **且在途** | 0 | 淡蓝 |
| Currently unavailable | 0–1 且没在途 | 0 | 红 |

**只剩 1 件 = 只剩样品 = 显示无货**（有在途则显示在途）。
这条规则**不写进清单**——客户不需要知道我们留了几件样品，只需要知道能不能买到。

**低库存 + 有货在途 = 两行**：产品那一行照常写 `Stock reduzido`（黄），
紧接着**下面加一行** `Brevemente em stock`（蓝）。
这两件事都是真的，客户两件都想知道：现在架上还有一点，而且还有货在路上。
Excel 和 PDF 都是这样。
导出选项里的「只导出有库存的产品」也按**可售数**过滤（`total_stock > SAMPLE_RESERVE`），
否则会列出一行、旁边那一列却写着 Currently unavailable，自相矛盾。

**「在途」不需要新字段**：`InboundOrder` 状态是 `pending_receipt`（已下单未收货）
的订单里的产品**就是**在途——app 早就在记这件事。
所以这个状态**自己保持正确**，不会有第二个需要人工维护、迟早会失准的标记。

**库存 1–2 时不显示蓝色**：对今天要买的客户来说，重要的是货架上今天有几个。

Excel 和 PDF 用**同一套判断和同一组颜色**，两份文件不会互相矛盾。
颜色**不是唯一信息**——文字同时写出来，黑白打印或色盲也读得对。

原来第 2 行那句 `Sort: … | Export: … | Price: … | Images: yes` 已删除
（对客户没有意义），换成**颜色图例**，包含「低库存 = 少于 3 件」和
「在途一般 3–7 天」的说明。

## 6. 前端架构

### 6.0 共享设计系统（`static/css/app.css`）
- **单一设计令牌来源**：`stock/static/css/app.css` 在 `:root` 定义规范化的"密集型 ERP"设计令牌（中性色板 + 蓝色强调色、surface/border/text、半径与阴影、状态色 ok/warn/danger）。`base.html` 在 `bootstrap.min.css` 之后加载它。
- **风格方向**：密集、数据导向——以 1px 细边框替代厚重阴影、较小圆角（`--app-radius:.625rem`）、紧凑内距、更高信息密度的表格。
- **演进背景**：此前 27 个模板各自内联 `<style>`，其中 8 个各自重定义了一套 `:root` 令牌（数值已轻微漂移，如页面背景 `#edf3f8` vs `#eef4f9`），导致跨页视觉不一致 + 27× 维护成本。`app.css` 将令牌与共享组件（页头、卡片、KPI/指标块、数据表、pill/badge、工具栏、低库存块、缩略图等）收敛为单一来源。
- **迁移策略（模块化、低风险）**：`app.css` 以各页**已有的类名**承载组件规则，并提供别名令牌（如 `--bg`/`--pl-*` → 规范令牌），因此迁移一个页面只需**删除其内联 `<style>` 里重定义的令牌**、保持 HTML 标记不变即可（页内令牌会覆盖 `app.css`：内联 `<style>` 在 body、晚于 head 的 app.css，同优先级后者生效，故必须删除页内重定义才能继承系统）。
- **令牌统一（2026-06）**：`app.css` 别名补齐 `--radius`/`--radius-sm`/`--radius-xs`/`--shadow-md`/`--success`/`--success-soft`，使更多页面可直接继承。
- **ui-ux-pro-max 优化（2026-06）**：按 `ui-ux-pro-max` 技能推荐（本产品=零售库存+POS→"Data-Dense Dashboard / industrial slate + stock green"）。曾试"库存绿"强调色，经用户确认**回退为蓝 `#2563eb`**（规范强调色保持蓝；`--app-accent-line #cbdbf4` 供 chip/pill 边框，新增 `--app-primary #334155` slate 令牌备用）。**保留的交互打磨**（与颜色无关）：`.btn-primary`/`.btn-outline-primary`/`.text-primary` 绑定到 `--app-accent`（主按钮=强调蓝，统一原生 BS `#0d6efd`）；`~160ms` 状态过渡；数据表 `tbody tr:hover` 行高亮；`button/summary/[role=button]/label[for]` `cursor:pointer`；`.btn:active` 轻微下压。新增基础层：`--font-display`（页面大标题用精致衬线，克制使用）、`--chart-1..5` 图表调色板令牌、`.num`/金额单元格 `tabular-nums`、全局 `:focus-visible` 焦点环、`prefers-reduced-motion` 降级、`img/svg max-width`、**移动端强化**（`≤576px`：输入框 16px 防 iOS 聚焦缩放、按钮 ≥44px 触控目标、更宽边距、`overflow-x` 防溢出）。
- **已统一到系统**：`base.html`/`dashboard.html`/`product_list.html`（早期迁移）+ `customer_detail`/`customer_search`/`sales_records`/`ar_detail`/`ar_list`/`product_detail`（删除页内令牌重定义）+ `supplier_*`/`store_*`/`print_profile_form`/`sale_order_correction_form`/`employee_*`（字面重阴影/近黑色/`1.1rem` 圆角对齐到 `var(--app-*)`）+ **`inbound.html`/`outbound.html`（POS）**（删除 `:root --ds-*` 重定义，改由 `app.css` 的 `--ds-*` 别名统一供给，强调色 `#3b82f6→#2563eb`；重阴影→令牌）。`catalog.html`（面向顾客）**独立编辑式身份**——不并入内部 ERP 密集系统：瓷白画布 + 墨黑字 + 单一酒红强调 + `--font-display` 衬线（hero/品牌名/区标题）与系统 sans（价格/元信息）对比；产品为"标本卡"（瓶身白底 + `drop-shadow` 产品投影），按品牌（house）编排为排版索引。
- **出货/POS 视觉-工艺重设计（2026-07，impeccable `shape`）**：`outbound.html` 内联 `<style>` 全量硬编码色收敛到 `app.css` 令牌（`--app-accent*`/`--app-surface-2`/`--app-border*`/语义 `--app-warn/danger/good` + `-soft`），移除装饰渐变（`.review-stat.highlight` 渐变→纯 `--app-accent-soft`）；确认按钮 `btn-danger`→`btn-primary`（红仅留给破坏性删行）；移除 chrome emoji；Review 侧栏改收据式（label/value 单行 + `tabular-nums` + 放大 Total 锚点）；`.operation-card` 圆角对齐 `--app-radius`、字重从铺满 `900` 收敛为层级；购物车 `thead` 改小号大写数据表头；新增 `.pos-title`（`--font-display`）。**仅视觉层，交互/数据契约/校验/弹窗不变**。项目根新增 `PRODUCT.md`（impeccable `init`：register=product、品牌人格 sharp·data-confident、anti-ref、5 条设计原则、WCAG AA）作为设计决策锚点。
- **图表调色板令牌化**：`--chart-1..5` 定为易读分类色（`#2563eb/#10b981/#f59e0b/#7c3aed/#64748b`）；`base.html` 头部一次性读入 `window.CHART_PALETTE`（含硬编码回退），支付占比 doughnut（`sales_records`/`customer_detail`）改读之。
- **仍待**：部分页面其余 `border-radius` 字面值（`1rem`/`.85rem` 等，卡片外元素）、更多 Chart.js 单序列颜色改读 `window.CHART_PALETTE`、彻底消除内联 `<style>`（把共享片段收敛为 `app.css` 组件）。

**一致性由测试守住**（`stock/test_ui_consistency.py`，2026-12-16）：员工模板里写死颜色、字号小于 .85rem、用三种以外的按钮、金额不走 `|eur` 过滤器，测试都会失败。图表配色、WhatsApp 绿、小票灰度在测试的例外表里。客户页面（`wholesale_*`、`portal_*`、`catalog.html`）不受此约束。

### 6.1 整体布局：左侧固定侧边栏（经典 ERP 布局）
- `base.html` 采用左侧固定侧边栏（`.erp-sidebar`，深色，宽 `--sidebar-w:248px`）+ 右侧内容区（`.erp-content`，`margin-left:248px`）的经典 ERP 布局，替代原先的顶部水平导航栏。
- 侧边栏结构：顶部品牌 → 中部分组导航（Dashboard / Operations / Catalog / Sales & Clients / Admin，分组用大写小标签 `.erp-nav-group`，条目 `.erp-nav-link`，当前页高亮 `.active`）→ 底部用户信息 + 退出按钮。角色门控保持不变（Suppliers 仅经理；Admin 分组仅超管）。
- 响应式：`≤991.98px` 时侧边栏变为离屏抽屉（`transform:translateX(-100%)`），由顶部细条 `.erp-topbar` 的汉堡按钮通过切换 `body.erp-nav-open` 类滑入，并叠加半透明 `.erp-backdrop` 遮罩点击关闭（纯 CSS + 一行内联 JS，无新增依赖）。
- 因内容区被侧边栏占去 248px，仪表盘网格断点相应上移（snapshot 5→3 列断点 `1400→1650px`，summary/watch 单列断点 `1199→1450px`），避免侧栏存在时 KPI 列过窄。
- 当前页判定仍用 `request.resolver_match.url_name`，逐条 `.erp-nav-link` 各自判定 `.active`。

- 所有页面继承 `stock/templates/stock/base.html`：左侧固定侧边栏（深色品牌头部）、按角色动态显示菜单项、移动端离屏抽屉。
- 进货/出货页为"购物车式"交互：JS 维护本地商品列表，提交时序列化为 `items_json` 一并 POST。
- 扫码识别：`html5-qrcode.min.js` 调用摄像头扫码 → 调用 `check_barcode` API 联想填充商品信息。
- 自动补全：客户（`customers_autocomplete`）、产品（`products_autocomplete`）均为简单 JSON API + 前端下拉建议。
- 模板自定义过滤器：`math_extras.py` 提供 `mul`、`digits`（wa.me / tel 链接）、`absval`、`eur_pt`。
- B2B 新款 / 补货：`services/wholesale_collections.py` 的 `arrivals(ids)` 按非调货的 Purchase 算第一次和最后一次到货日期（30 天）；`catalog_view` 用 `col=new|restock` 过滤并给每行 `arrival`。
- 横向滚动栏：`wholesale_base.html` 的 `[data-wc-scroll]` 包住一个 `[data-wc-track]`，脚本按 scrollLeft 显示左右箭头和渐隐，选中的 `a.on` 滚到可见处；`app.css` 的 `.ftabs` 用 inset 阴影画底线并 `overflow-y:hidden`，不会上下晃动。
- 客户页面（`portal_base.html`）把 `--tabbar-h` / `--tabbar-live` 设为 0：没有底部导航栏。
- 菜单滚动位置：`base.html` 把 `#erpSidebar` 的 scrollTop 存在 sessionStorage（`navScroll`），换页后恢复；没有记录时把当前页面的链接滚到可见处。
- 测试速度：`settings.py` 在 `manage.py test` 时改用 MD5 密码哈希（生产仍是 PBKDF2），全量测试约 50 秒。
- 2026-11-08 清理：删除无人使用的 `BarcodeForm` / `PurchaseForm` / `SaleForm`、`charge_payments`、`build_customer_product_title`、`sum_list` / `map_attr` 过滤器、`_sales_order_entry.html`、Pedido 草稿列表的刷新接口 `pedido/drafts/`（列表已搬到 B2B → Pedidos），以及没引用的 Bootstrap CSS 变体；各文件没用到的 import 一并删掉。
- **图表（Chart.js）**：可视化页面通过 CDN `chart.js` 渲染。视图把数据预聚合为纯 Python 列表（金额转 `float`），用 Django `{{ data|json_script:"id" }}` 安全嵌入页面，前端 `JSON.parse(...textContent)` 后 `new Chart(...)`。采用页面：`dashboard.html`（月度趋势）、`customer_detail.html`（月度消费 bar + 支付占比 doughnut）、`customer_search.html`（活跃度 doughnut）、`sales_records.html`（**合并了原 Sales Trend**：无区间时显示年度 12 月柱状图 + 月度明细表 + 支付占比；选定区间时显示每日 money in/out 柱 + 利润折线、支付 doughnut、Top Products 条）。含金额的图表受 `has_order_reconciliation_access`/`has_sales_sensitive_access`/`is_superuser` 等与页面金额一致的门控才输出数据与 `<canvas>`。

### 6.2 返回键与导航轨迹（2026-10-28）

- `base.html` 在内容区顶部渲染 `a.erp-back[data-nav-back]`，服务器端 `href` 为上级页面（`context_processors.nav_back` 按 `BACK_PARENTS` 反解，用当前 URL 的 kwargs），没有上级时 `hidden`。
- 同文件的轨迹脚本（`sessionStorage['navTrail']`，最多 20 条 `{p 路径, u 路径+查询, t 标题, y 滚动}`）在 `pageshow` 时更新（bfcache 恢复也会触发）：已有同路径 → 截断到它并替换；`navReplace` → 替换最后一条；否则追加。菜单（`.erp-nav`、`.erp-tabbar`、品牌）点击设 `navReset`；`[data-nav-replace]` 链接设 `navReplace`；点 Back 设 `navBack`，到达后恢复记下的 `scrollY`。`pagehide` 记录当前滚动。
- 任何 `[data-nav-back]` 元素（Back 条、表单页的 Cancel）都被指向轨迹的上一条；但 Back 条带 `data-back-parent`（`context_processors.BACK_PARENTS` 定义的上级路径）时改为：轨迹里有这个上级就用它（加 `#锚点`），否则保留服务器给的地址（列表 + `?focus=<id>#<前缀>-<id>`）。列表视图用 `views.page_with_focus()` 打开包含该记录的那一页；行上的 `data-focus` 由 `focusRow()` 找到屏幕上可见的那一份，滚到中间并加 `.is-focus` 高亮。
- `form[data-return="back"|"here"]`：脚本补一个隐藏 `next`（上一条，或当前页本身）；`data-return-skip` 列出要跳过的路径前缀（被删除记录的页面）。服务器用 `views._back_to(request, default, avoid=...)` 跳转：`url_has_allowed_host_and_scheme` 校验，`avoid` 里的路径不去。

### 6.3 侧边详情面板（2026-10-28）

- `base.html` 里一个 Bootstrap offcanvas `#sidePanel`（标题 / 内容 / 底部操作三段），全站共用。点击委托在 document 上：`[data-panel="<url>"]` 取回片段，`[data-layer="<template id>"]` 用页面里的 `<template>`；两者都由 `data-part="title|body|foot"` 三段组成。可点击的整行里，内部的链接和按钮保持各自的行为；Ctrl/Shift/中键不拦截。请求带序号，快速连点只显示最后一次的结果。
- 片段视图在 `stock/panel_views.py`，权限与对应完整页面相同（供应商 `@manager_required`；金额、成本按 `has_manager_access` / `has_sales_sensitive_access`）。客户面板按当前店铺统计，与客户列表一致。
- 样式在 `app.css` 的 `.sp-*`：`sp-kpis`（指标格，`sp-kpis-2` 两列）、`sp-kv`（键值）、`sp-sec` + `sp-row`（短列表）、`sp-foot`（按钮平分宽度）。

### 6.4 列表筛选栏（2026-10-28）

- `templates/stock/_fbar.html` + `templatetags/filterbar.py`（`keep_params`：把当前 URL 里除搜索词与 `page` 外的参数写成隐藏字段）。所有筛选选项、标签、"去掉"链接都是普通 GET 链接，由 Django 5.1+ 内置的 `{% querystring %}` 在模板里生成，无需额外 JS；Filters 面板复用 6.3 的侧边面板（`data-layer`）。视图只多给一个 `filters_on`（面板里的筛选是否在用）。

---

## 7. 测试架构

`stock/tests.py`（Django `TestCase` + SQLite 测试库），按功能一类一个 `TestCase`，类名说明它守护的行为（如 `RecordedOnceTests`、`CardFeeTests`、`AuditPageTests`）。运行：`python manage.py test stock`。测试总数与最近一次结果见 [STATUS.md](./STATUS.md)。

约定：

- 外部集成（Shopify / Cloudinary）**全部 mock**，测试不发真实网络请求、不读密钥；涉及它们的测试用 `@override_settings` 钉死开关，不依赖本机 `.env`。
- 信号驱动的逻辑用 `self.captureOnCommitCallbacks(execute=True)` 同步触发 `transaction.on_commit` 回调。
- 提交前在**干净导出**（`git archive HEAD`）上跑全套，避免工作区里未提交的改动让结果失真。
- 修 bug 先写一个会失败的测试；改变行为的旧测试改断言、保留意图，并在提交说明里写明。

---

## 8. 模块化单体路线图（Modular Monolith Roadmap）

目标：在**不拆分为多个 Django app**（保持单一迁移历史、单一 `INSTALLED_APPS` 条目、`{% url %}` 名称全部不变）的前提下，把 `views/forms/admin/urls/templates/tests` 按与模型相同的域边界重组为子包，使代码结构与下方依赖图对齐。

**域依赖图（无环 DAG）**：
```
core         — permissions.py, PrintProfile, Store, StoreProfile, stores.py, context_processors.py, base.html, 模板标签, 认证路由（所有域依赖它）
catalog      — Category, Brand, ProductSeries, Product, ProductImage
partners     — Customer, Supplier（→ catalog：Supplier.product_types）
inventory    — Purchase, InboundOrder, InboundPendingItem, StockAdjustmentLog, stock_ops.py（→ catalog, partners）
sales        — SaleOrder, Sale, SaleOrderChangeLog, order_corrections.py（→ catalog, partners, inventory）
finance      — ARInvoice, ARItem, ARPayment（→ partners）
hr           — AttendanceRecord（→ core）
reporting    — DailySalesSummary, dashboard.py, profit.py, signals.py（→ sales, inventory, finance, catalog）
```

**分阶段实施**（每阶段独立提交，前置条件：全部测试通过 + `makemigrations --check --dry-run` 无变化）：

| 阶段 | 内容 | 风险 | 状态 |
|---|---|---|---|
| 1 | `models/` 拆包（跨域外键改字符串引用） | 低 | ✅ 已完成 |
| 2 | `admin/` 拆包（域子模块 + `__init__` 汇总注册） | 低 | ⬜ |
| 3 | `forms/` 拆包（同 re-export 模式） | 低 | ⬜ |
| 4 | `hr` 视图/模板/测试抽出（最独立，先行） | 低 | ✅ 视图已拆（2026-12-16）；模板、测试未动 |
| 5 | `finance`（AR）视图/模板/测试抽出 | 低 | ✅ 视图已拆（2026-12-16）；模板、测试未动 |
| 6 | `partners`（客户 + 供应商）抽出 | 中 | ✅ 视图已拆（2026-12-16）；模板、测试未动 |
| 7 | `catalog`（hub，含 Shopify/标签等共享 helper 下沉 `services/catalog.py`） | 中 | ✅ 视图已拆（2026-12-16）；模板、测试未动 |
| 8 | `inventory`（进货/批次/库存调整） | 中 | ✅ 视图已拆（2026-12-16）；模板、测试未动 |
| 9 | `sales`（出货/订单修正/订单详情） | 中 | ✅ 视图已拆（2026-12-16）；模板、测试未动 |
| 10 | `reporting`（dashboard / record_view / signals，牵涉面最广，最后做） | 中 | ✅ 视图已拆（2026-12-16）；模板、测试未动 |
| 11 | `tests.py` 按域拆为 `tests/test_<domain>.py`（可随各阶段并行） | 低 | ⬜ |

`urls.py` 最终形态为各域 `urlpatterns` 列表拼接（**不引入 namespace**），因此模板中的 `{% url '...' %}` 标签无需改动。该路线图不阻断未来若需升级为真正的多 app 拆分——届时这些子包边界即为天然的 app 边界。
