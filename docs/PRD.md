# KHAN PERFUME 库存管理系统 — 产品需求文档（PRD）

> 本文档基于现有代码库（Django 5.2.4 + SQLite）逆向整理，描述系统当前已实现的功能范围、业务规则与验收标准，作为后续维护、测试与迭代的基线参考。
>
> - 版本：随代码持续更新（最近 2026-11-17）；每个功能条目标注上线日期
> - 适用范围：`stock` 应用全部功能模块
> - 文档结构：第一部分为产品需求（PRD），第二部分为对应的验收标准（AC）

---

## 1. 产品概述

### 1.1 产品定位
面向小型零售门店（KHAN PERFUME，葡萄牙阿玛多拉香水零售店）的库存 + 收银（POS）+ 客户关系一体化管理系统。核心解决：

- 进货入库、库存批次（FIFO 成本）管理
- 销售收银（多商品购物车、多种支付方式）
- 客户、供应商档案与往来记录
- 应收账款（赊账/AR）跟踪
- 经营仪表盘（销售额、利润、库存预警、环比对比、年度销售趋势）
- 员工账号与考勤管理
- 历史订单修正与审计留痕
- 产品目录（对客展示）、报表导出（Excel/CSV/PDF）、小票打印

### 1.2 技术基线
- 后端：Django 5.2.4，数据库 SQLite（`db.sqlite3`）
- 前端：Django 模板 + Bootstrap，`django-widget-tweaks`
- 报表：openpyxl（Excel）、reportlab（PDF）、qrcode（二维码）、csv（Shopify 导出）
- 外部集成：Shopify Admin GraphQL（`requests`）、Cloudinary 图床（`cloudinary`），均由环境变量门控、默认关闭
- 时区：`Europe/Lisbon`
- 认证：Django 内建用户体系，登录页 `/login/`，登录后进 `home`（经理 → Today，员工 → 自己的 dashboard，见 F2.1.2）
- 部署：PythonAnywhere 欧盟区（见 [DEPLOY.md](./DEPLOY.md)）

### 1.3 角色与权限模型

| 角色 | 判定条件 | 典型权限 |
|---|---|---|
| **Employee（员工）** | 已登录的普通用户（非 `is_staff`/非 "Managers" 组/非超管） | 出货（POS）、查看/搜索/新增/编辑产品 + 下载客户产品 Excel（均不含成本等敏感数据）、当日销售查看+订单号查对账、客户搜索+新增+订单对账（每单 View 弹窗 / Print）、登录/登出自动打卡 |
| **Manager（经理）** | `is_staff=True` 或属于 "Managers" 组，或 `is_superuser` | 员工权限 + 查看成本/利润等敏感数据、进货、删除产品/图片、Shopify 导出、供应商管理、AR 管理、完整销售/客户分析页、团队考勤汇总、库存调整 API |
| **Admin（超级管理员）** | `is_superuser=True` | 经理权限 + 员工账号管理、历史订单修正中心、强制删除产品（含历史记录） |

权限判定集中在 `stock/permissions.py`：
- `has_manager_access()` — 经理及以上
- `has_sales_sensitive_access()` — 等价于经理及以上（销售敏感数据，如成本/利润）
- `has_order_reconciliation_access()` — 任意已登录用户（订单金额对账）
- `has_admin_access()` — 仅超级管理员

#### 1.3.1 员工界面收窄（Employee interface restriction）
员工登录后可见/可用的功能被收窄为一个精简子集，而非"完整页面隐藏字段"：

- **可见页面**:Today(员工的 `dashboard`)、Orders(`sales_records`)、Sell(POS)、Products(只看)、Deliveries(在途进货的对货单,见 F2.3.3a)、Customers。Today(daily_summary)、Pedido、Catalog View、IOU、Inbound、Suppliers 和整个 Settings 不在员工侧栏;对应视图也用 `@manager_required` / `@admin_required` 在视图层拦截(员工直接访问 URL 会被 302 回首页并看到原因),不仅仅是导航隐藏。
- **Products 对员工只读**:员工可搜索浏览列表、看详情,并下载**面向顾客的产品 Excel**(不含成本);**新增、编辑、删除产品仅经理**(2026-08-17 起,`add_product_view` / `edit_product` 为 `@manager_required`)。
- **Sales（销售，员工视图）**：单日订单列表（默认今天，可切换日期），展示时间/客户/件数/支付方式/金额，无图表、无年度总览、无采购数据，按登录用户所在店铺范围。新增**按订单号搜索**：输入订单号直接跳到该订单详情（`sale_order_detail`，与经理共用同一详情/小票页，员工只能开本店订单）。每个订单行提供 **View**（弹窗内联显示该单商品明细/合计，不含利润成本）+ **Print**（链到订单详情）两个按钮，供快速对账。经理登录仍看到完整的 `/sales-records/` 页面（含图表、年度趋势、采购对比）。
- **Customers（客户，员工视图）**：无查询词时不展示任何客户列表（避免整表暴露）；输入姓名/电话/邮箱/NIF 关键字后仅展示匹配客户的姓名/电话/邮箱（不含消费统计/分析）。保留"新增客户"（沿用既有 AJAX 新增接口，弹窗内完成，无需离开搜索页）。点击某客户进入的详情页仅展示**该客户的订单列表**（日期/订单号/件数/支付方式/金额，每行 **View 弹窗 + Print 按钮**）用于对账，不含消费分析图表、AR 余额、时间线。经理仍看到完整的客户详情页（图表/AR/时间线等）。员工的 Sales/Customers 页样式与经理页一致（共享设计骨架）。
- **自动考勤（Auto-attendance）**：员工不再需要手动打卡——登录时自动开一条考勤记录（若当天已有未下班记录则复用；若存在前一天未关闭的记录会先自动补下班），登出时自动关闭当前班次。经理/管理员账号登录登出不产生考勤记录。团队考勤汇总页（`/attendance/`）仅经理及以上可见。

---

## 2. 功能模块详述

### 模块 2.1 — 登录与导航

- **F2.1.1** 用户必须登录才能访问除登录页外的所有页面（`@login_required`）。
- **F2.1.2 起点(`home`)**：登录后、点品牌、点底部 Business、访问根路径 `/`,都进 `home_view`,由它按角色分流——**经理进 Today(`daily_summary`)**,先看当天的数字、订单和待办;**员工进 `dashboard`**(员工版本只显示当天工作)。`LOGIN_REDIRECT_URL = 'home'`。未登录访问受保护页面跳转到 `/login/`。
- **F2.1.3 侧栏按任务分组(2026-10-16 改版)**：原来 17 个按模块散排的入口,改为按"来做什么事"分组:
  | 组 | 入口 | 可见 |
  |---|---|---|
  | (顶部) | **Today**、**Dashboard**、**Orders** —— 三个独立页面 | Today、Orders 全部(员工的 Today = `dashboard` 的员工版);Dashboard 经理 |
  | Sell | Sell(收银)、Pedido | Sell 全部;Pedido 经理。**选 All stores 时整组隐藏**(2026-10-25):销售和 Pedido 草稿都必须落在某一家店;手机底栏的 Sell 位改为 **Orders**,选回具体店铺即恢复。Today 首屏的 Sell / Pedido 按钮同样隐藏 |
  | Products | Products、Catalog View | Products 全部;其余经理 |
  | Customers | Customers、IOU | Customers 全部;IOU 经理 |
  | Purchasing | Inbound、Suppliers | 经理 |
  | Settings(默认折叠,身处其中某页时展开) | Attendance、Tools(经理);Team、Stores、Print Header、Shop settings(原 Fees)、Correct orders(原 Order audit)、Audit(超管) | 见左 |

  **所有 URL 和权限不变**。同一天曾试过把 Today / Orders / Dashboard 合成一个 "Business" 入口加页内标签条,老板看过后改回三个独立入口——三个平铺的菜单项更直接。
- **F2.1.4 手机底部 5 个标签**:Today · Sell · Products · Customers · More(More 打开完整侧栏)。Today 标签只在 Today 页(员工:其 dashboard)亮起。
- **F2.1.5 手机二维码在侧栏**:侧栏底部 "Open on phone" 按钮打开对话框显示二维码,所有登录用户可用。二维码由 `/phone-qr.png`(`phone_qr`)在**打开对话框时**才请求,不在每个页面都生成。数据库备份在 Settings → Tools。
- **F2.1.6 当前店铺在手机顶栏常驻**:能切换店铺的人在顶栏直接看到下拉框;员工看到自己所属店铺名。以前店铺只在侧栏里,手机上要先点汉堡菜单。
- **F2.1.7 提示消息每页都显示,包括首页**:以前首页把所有 Django 消息隐藏;而员工点进无权限页面会被弹回首页、原因作为消息带回,于是被拒却看不到原因。
- **F2.1.8 一样东西一个名字**:收银统一叫 **Sell**(原 Outbound / Sell 混用);欠款统一叫 **IOU**(原 IOU / AR / Receivables 混用)。只改界面文字,URL 名、视图名、模型名不动。

---

- **F2.1.6 手机底部标签栏自动让位(2026-10-25)**:向下滚动时底栏滑走,内容占满全屏;稍微向上滚或回到页面顶部就回来;正在输入(键盘弹出)或打开对话框时也收起。顶部 ☰ 侧边栏按钮始终在。页面里的吸底条(保存栏、结账栏)跟着下移贴底,不留空隙(CSS 变量 `--tabbar-live`)。
- **F2.1.9 返回键(2026-10-28)**:每个页面内容区顶部一个 **← Back · 上一页标题**(base.html),回到**这个标签页里上一个页面**,并且是离开时的样子:同样的页码、搜索词、筛选条件和滚动位置。规则(`navTrail`,存在浏览器 sessionStorage,每个标签页各自一份):
  - 走过的页面依次记下;回到已走过的页面时,轨迹截到那里(列表 → 产品 → 编辑 → 保存回产品,Back 直接回列表,不会再经过编辑页);
  - 同一页面只换查询(翻页、筛选、搜索)不算新的一步,只更新这一步;Audit 的标签页互相替换;
  - 从侧栏、底部标签栏或品牌进入的页面是新的起点,没有 Back;登出清空;
  - 新标签页、书签、二维码打开的页面没有轨迹,Back 指向它的上级页面(产品 → Products、编辑产品 → 该产品、客户编辑 → 该客户、对货单 → Inbound / Deliveries 等,`context_processors.BACK_PARENTS`)。
  - **保存与删除回到来处**:供应商新增 / 编辑 / 删除、删除产品、删除客户、删除订单(修正页)的表单带上 `next`(Back 指向的那一页),服务器保存后跳回它(`views._back_to`,只接受本站地址);删除时跳过被删记录自己的页面。表单页上的 Cancel 与 Back 去同一个地方。
  - 原各页自带的 Back / Back to list / Back to suppliers 按钮删去,以免两个返回不一致。
- **F2.1.9b 返回到上级(2026-10-30)**:有上级的页面,Back 不再回"上一个页面",而是回**上级**:记录页回到所属列表并**停在这条记录**(产品 → 产品列表中它所在的那一页,客户 → 客户列表,供应商 → 供应商列表,订单 → 订单列表中它那一天,IOU → IOU 列表;该行滚到屏幕中间并短暂高亮);编辑页回到该记录。若这个标签页之前打开过那个列表,则回到当时的样子(同一页码、筛选、搜索),否则用服务器给的地址(列表视图支持 `?focus=<id>`,自动打开包含它的那一页)。没有上级的页面仍按 F2.1.9 回上一页。`context_processors.BACK_PARENTS`、行上的 `data-focus`。
- **F2.1.10 侧边详情面板(2026-10-28)**:列表里点一条记录,右侧滑出它的要点(手机全屏),列表不刷新,页码、筛选、滚动都留在原处;面板底部是操作和"打开完整页面"。与低库存提醒同一种面板,一套样式(`base.html #sidePanel`)。
  - **客户**(Customers,点行或姓名):订单数与最近一次、消费额(经理)、欠款(经理,大于 0 标红);WhatsApp、邮箱、NIF(经理)、地址;最近 5 张订单(可点开);最常买的 3 个产品。底部 WhatsApp / Profile / Pedido(Revenda)/ IOU。员工看不到金额。
  - **产品**(Products,点行或名称;**View 按钮直接进入产品页**,2026-10-30):照片、EAN、分类与规格、不再补货标记;库存(在途件数)、零售价、批发价、FIFO 成本(仅经理);近 30 天与累计销量和最近 5 笔销售(经理)。底部 Open / Edit / History(编辑与历史仅经理)。
  - **供应商**(Suppliers,点名称,仅经理):已收货单数、累计进货额、到货时效中位数;联系人、WhatsApp、邮箱、网站、国家;在途订单(点开即对货单);最近 5 次到货。底部 WhatsApp / Open / Edit。
  - **订单**(Orders):原来的居中弹窗改为同一个侧边面板,内容不变。Today 页每张订单本来就完整展开,不加面板。
  - 面板内容由 `stock/panel_views.py` 返回(`customer_panel` / `product_panel` / `supplier_panel`),权限与对应的完整页面一致;链接保留完整页面地址,Ctrl/中键点击仍在新标签页打开完整页面。
- **F2.1.11 统一的搜索与筛选(2026-10-28)**:Products、Customers、Suppliers、IOU 四个列表页同一种排列,三种控件三种样子,不会再和按钮混淆:
  - 第一行:带放大镜的搜索框(回车即搜,不再有 Search / Apply / Filter 大按钮)+ **Filters** 按钮;有筛选在用时按钮变蓝并带圆点。
  - 分类 / 类型 / 状态用**下划线标签**(Products:All / 各顶级分类;Customers:All / Retail / Revenda 带数量;IOU:All / Unpaid / Partial / Paid)。
  - 其余筛选在 Filters 打开的侧边面板里,一组一个选择,点一下立即生效(Products:库存、排序、品牌下拉;Customers:状态带数量、排序;Suppliers:国家;IOU:排序),底部 Clear all。
  - 正在用的筛选在搜索框下方显示为**可单独删除的小标签**(“关键词” ×、In stock ×、Sort: … ×)+ Clear all;删一个只去掉这一个。搜索时保留其他筛选,翻页回到第 1 页。
  - 页面顶部操作按钮(+ Add、+ New IOU、+ Add supplier、Sync Shopify)改为小号,手机上与标题同一行。Orders 的时间段与显示方式选中时改为浅蓝底,不再是实心蓝。
- **F2.6.x 客户详情页重排(2026-10-28,经理视角)**:去掉月度消费柱状图与付款方式环形图、10 个统计卡片、Top Products 进度条和三层折叠(月 → 日 → 订单 → 表格)。现在:
  - 头部:姓名与类型,一行联系方式(WhatsApp、邮箱、NIF、客户起始月份),地址与备注;小号 Edit / + IOU / Pedido(Revenda)/ Delete。
  - 时间段:All time / This year / This month 下划线标签 + 自选起止日期。
  - 最多 5 个数字:消费(含平均单额)、订单数(含件数)、净利润、最近一单(含平均每隔几天)、欠款(大于 0 才显示,含逾期数);付款方式占比改为一行文字。
  - 订单:一个按月分组的平铺列表(月份行带单数、金额、利润),每单一行:日期时间、单号、件数、前两个产品名、金额、付款方式;点一行在侧边面板看明细(每行数量 × 单价、付款方式、利润,合计,Print / Correct)。
  - 桌面右栏、手机下方:未结 IOU(逾期标红)与最常买(点开为产品面板)。员工视角的客户页不变。

### 模块 2.2 — 经营仪表盘（Dashboard → Business 下的 Trends）

> 2026-10-16 起:经理登录不再落在此页(改落 Today);此页保留名称 **Dashboard**,是侧栏的独立入口。"Where to focus next"(各类排行)与 "Capital lock and slow movers"(资金占用、滞销)改为**可折叠**,手机默认收起、桌面默认展开(无 JS 时保持展开)。**数据库备份下载移到 Settings → Tools(`/tools/`,仅经理),手机二维码移到侧栏**,首屏只留 "Open month history"。员工视角下此页仍是他们的 Today。

入口：`/dashboard/`，核心实现 `services/dashboard.py::build_monthly_dashboard_snapshot`

- **F2.2.1** 默认展示当前自然月（或用户通过月份选择器导航的月份）的经营快照，包含：
  - 月度累计销售额、毛利润、采购支出、AR 应收余额
  - 当日销售额、当日订单数、当日采购笔数
  - 每日销售趋势图表数据
- **F2.2.2** 支持按月切换查看历史快照（`resolve_dashboard_month`），不影响当月实时数据写入。
- **F2.2.3** Top 榜单：本月 Top 客户、Top 产品（按销量/销售额）、Top 供应商（按采购额）。
- **F2.2.4** 滞销品（slow movers）识别：长期无销售记录但有库存的产品列表。
- **F2.2.5** 资金占用（capital-locked）分析：按当前 FIFO 成本估算库存占用资金的产品排行。
- **F2.2.6** 低库存(2026-10-25 重做):Dashboard 只留一张摘要卡——Out / 1–2 left / 3–4 left 三个数字(点哪个就在对应分组打开提醒侧栏)+ 最紧急的 6 个产品(一行一个:缩略图、名称、品牌 · 累计销量、剩余件数);完整清单在**提醒侧栏**:每个经理页面都能打开(手机顶栏 🔔 带红色数字 = 已断货数,电脑侧栏顶部「Low stock」),右侧滑出,手机全屏;三个分组切换 + 品牌筛选,一行一个产品,点进产品详情;底部链到 Products 的缺货/低库存筛选。**只算真正经营过的产品**(进过货或卖过),从未进货的目录条目不算"缺货"(以前因此虚高)。数据由 `services/low_stock.py` 统一计算,缓存 5 分钟;侧栏内容在页面加载后异步获取,不拖慢任何页面。
- **F2.2.9 低库存只列"需要补货"的(2026-10-26)**:以下产品不进低库存清单(摘要卡、提醒侧栏、铃铛数字都一样),但仍在产品目录和所有分析里:
  - **补货铃铛关闭**的产品——产品列表**每行最左边**有铃铛按钮(经理),点一下关闭(铃铛带斜线 = 暂时不再进货),再点打开;只存在新字段 `Product.restock`(迁移 0062),不影响库存、销售和任何统计。**铃铛关闭且已卖完(库存 0)的那一行变灰,并排到整个列表最后**(不论哪种排序;点关闭时当页立即移到底部,刷新后在最后一页);**铃铛关闭但还有库存的产品留在原位、外观正常**,只有铃铛显示关闭(2026-10-26 老板调整)。变灰的行**产品照片保持彩色**,以便分辨产品。**该产品一旦入库(直接入库或确认收货),铃铛自动重新打开**。在途数量「+N on the way」显示在**库存数字下方**,不与其并排。
  - **在途**的产品——在未收货的 Inbound 单里。产品列表的库存旁显示「+N on the way」(手机上是货车图标 + 数量)。
  - 清单缓存 5 分钟;切换铃铛、新建/收货/取消 Inbound 单时立刻刷新。
  - 低库存缩略图:优先用 Cloudinary 镜像,**加载失败时自动改用本服务器上的照片**——没镜像到 Cloudinary 的产品以前显示空白。
- **F2.2.10 新设计(2026-10-26)**:参考 Seline 风格(暖白底 #fafaf9、石色灰阶、青蓝、胶囊按钮、发丝边框、Inter / Inter Tight 字体、细字重标题)。先在 Dashboard 试用,老板确认后**推广到全站**:令牌在 `:root`,`<body class="theme-stone">`,侧栏与手机底栏改为石黑 #1c1917,页面标题由衬线字改为 Inter Tight。**两个青蓝**:按钮和选中态用较深的 #1677bd(白字对比度 4.8:1,参考稿的 #3ba6f1 白字只有约 2.6:1,读不清),图表、色条、圆点等数据色仍用亮青蓝 #3ba6f1。保留:信息密度、红/橙/绿只用于状态(缺货、欠款、逾期)。销售额大卡用石黑 #1c1917,图表与色条用青蓝 + 石灰。
- **F2.2.11 手机端排查(2026-10-26)**:逐页在 390px 宽度截图检查 14 个主要页面。修:顶栏店铺下拉在所有页面撑出屏幕 2px(横向可滑动),改为可收缩;产品列表手机行去掉编辑铅笔列(编辑在产品页),名称有更多宽度,品牌单行;电脑端价格与销量各占一行不再折成四行;产品详情的长描述在手机上只显示 4 行 +「Show more」(页面 2490→1656px);客户详情的联系方式由四张大卡改为一个两列紧凑块。
- **F2.2.8 手机版 Dashboard(2026-10-26)**:原来约 4800px(6 屏)压到约 2900px。电脑端版式不变。
  - 顶部一行:‹ 月份 › + 品类下拉,**改了即生效**(不用 Apply);电脑仍是原来的筛选表单。
  - 顺序按要处理的先后:月份数字(Sales 深色整行 + 其余 4 个 2×2 小卡)→ Retail vs Revenda → 低库存(只列最紧急 3 个,View all 打开侧栏)→ 门店对比 → 销售趋势(付款构成改为一条比例色条 + 图例)→ 库存 / 重点商品 / 积压商品默认折叠。
  - 去重(电脑端同样生效):库存卡里与 Low stock 卡重复的低库存行删除;按 Perfumes 筛选时与"当前库存"完全相同的"香水库存"行不再显示;手机上隐藏与 IOU 卡重复的 Collection focus。
- **F2.2.7 零售 / 批发拆分(2026-10-25)**:Dashboard 月份卡下方新增「Retail vs Revenda」:一条按金额比例的色条 + 两张并排卡(手机上也并排,便于对比),各自显示销售额、占比、订单数、件数、客单价、命名客户数,有利润权限时再显示利润与毛利率。按**客户类型**拆分,**无客户的散客算零售**;与月份头条用同一批销售行计算,两者相加等于头条。
- **F2.2.8 按渠道看整个 Dashboard(2026-11-01)**:点 Retail 或 Revenda 卡(或顶栏的 All · Retail · Revenda),整页只算这个渠道:月份数字与环比、门店对比、销售趋势、付款构成、Products & customers 里的 Top products 与 Customers、Capital locked 的"本期卖出"、IOU(按客户类型)。库存、进货、供应商、Sell-through、Slow movers 是两个渠道共用的,保持全量,并标注 "both channels";销售目标是全店的,选了渠道时不显示。Retail vs Revenda 卡始终显示两边,选中的一张加框,另一张变淡,再点一次回到全部。渠道写在网址里(`?ch=retail|revenda`),换月、换分类都保留;缓存键带渠道。
- **F2.2.9 顶部筛选栏(2026-11-01)**:手机、平板、电脑同一条栏:‹ 月份 ›(点月份可直接选)、Category 下拉(勾选即生效)、All · Retail · Revenda 分段按钮,右侧 This month / Reset(只在有用时出现)。去掉了原来电脑端的 Previous / Current / Next / Apply / Reset 五个按钮(两行、和输入框对不齐)。
- **F2.2.8** 默认按分类筛选（默认分类为 "Perfumes"），用户可切换分类查看对应仪表盘数据。
- **F2.2.9** 页面内嵌二维码生成（用于快速分享/打印某个链接，如目录页）。
- **F2.2.10** 敏感财务数据（毛利润、成本类指标）仅对经理及以上角色展示；员工视图隐藏对应区块/数值。
- **F2.2.11 环比对比（MoM）**：销售额、毛利润（仅 `show_profit`）、平均客单价等头部 KPI 旁展示与上月**同期窗口**（上月第 1 天至同样天数）的增减幅徽标（▲/▼ 百分比）。同期窗口保证"本月至今 13 天 vs 上月前 13 天"的公平对比，而非拿"本月至今"与"上月整月"比较。
- **F2.2.12 月度销售目标与达成预测**：按店铺、按分类配置的 `SalesTarget`（见 F2.5.4.3）驱动；仪表盘汇总当前筛选分类（未筛选时为全部已配置分类）的目标额——选了一家店时只算这家店的目标，全部店铺时为各店之和，展示进度条（已达成 %）与基于当前日均跑率的月末预测额/预测达成率（仅当月有效）。无正向目标时不展示该控件。
- **F2.2.13 当日支付方式统计（Payment methods today）**：在"Today operations"区块按支付方式（cash/card/mbway 等）汇总当日销售额、件数与占当日销售比例，所有登录用户可见（与"当日销售额"同口径）。**支付金额从订单级 `SaleOrderPayment`（`_order_tender_amounts`）聚合**，以正确反映行内拆分支付（如刷卡+现金）；有分类过滤时按过滤后小计比例缩放，无 `SaleOrderPayment` 的旧单回退按行 `Sale.payment_method`。件数仍按行主方式归属（拆分无法拆件数）。
- **F2.2.14 年度销售趋势页（`/sales-trend/`）**：独立页面，从仪表盘"Sales trend"卡片的"Full year view"按钮或侧边栏"Sales Trend"进入。展示某年的 12 个月柱状图（点击柱跳到该月销售历史）、逐月明细表（订单数/件数/销售额/利润*/平均客单价，利润仅超管 `show_profit`）、年度合计与支付方式占比；支持上一年/本年/下一年导航。利润对全年销售做一次 FIFO 重放计算。
- **F2.2.15 店铺营业额对比（仅 All stores）**：当活动店铺为 **All stores**（跨店聚合）且在营店铺 ≥2 家时，仪表盘经营快照区展示 **Store comparison** 卡片——按当前月份与分类筛选，逐店展示营业额、订单数、件数、平均客单价、占全店销售比例与相对条形（利润列仅超管 `show_profit`），按营业额降序。数据由 `build_monthly_dashboard_snapshot` 对已加载销售按 `Sale.store` 分桶产出（`month_store_breakdown`，`select_related("store")` 避免 N+1）；选中单一店铺时该卡不显示。仅经理及以上可见。
- **F2.2.17 产品销售历史专页（`/sales-history/`，仅经理）**：从产品详情"View full sales history"或直接进入。顶部**按产品名/条码搜索**（`q`）→ 列出匹配产品（含累计销量）→ 选中（`?product=<id>`）后展示该产品**完整销售路径**：产品头(图/品牌/条码/在库/对账 chip)、日期区间+店铺过滤、KPI(销量/营业额/订单数/均单价/利润*/在库/首末销售日)、**按店铺**与**按月**两张汇总表、KPI，以及**销售明细与库存流水融合的单一时间线**——复用组件 `_stock_ledger.html`(`ledger_detailed=True`):在原有 Stock Ledger(采购+/销售−/调整± + 运行余额 + 对账横幅)基础上,销售行内联展示**店铺/客户(可点)/单价/小计/支付/利润***,订单#亦为链接;补录不影响库存的行半透明。这条完整时间线是**全量**的(上方过滤仅缩小汇总/KPI,不裁剪流水,以保证对账有效)。产品详情页 Sales History 相应精简为**仅最近 10 天**(按 `business_at`),超出部分显示条数并链接到本专页。仅经理可见（员工访问 302 回 `sales_records`）。
- **F2.2.16 (已由 F2.8.2 取代,2026-10-16)** 销售记录曾以月历为默认视图,现默认近 7 天列表,日历改为显式切换。原描述:：`/sales-records/` 无日期参数时**默认展示本月销售日历**（`calendar_mode`），而非之前的年度趋势。日历为月网格（周一起始），只有当天有销售的格子显示**订单数 + 当日销售额**（金额仅 `show_order_financials`）并可点击，弹出**当日销售详情弹窗**（复用共享片段 `_sales_order_entry.html`，逐单显示客户/**对应店铺**/时间/商品明细/支付/合计/利润*，含 Print 到订单详情）。顶部工具条支持 ◀/▶ 切月、"This month"、"Year view"（`?view=year` 进入原年度趋势），以及**按产品名/条码过滤整页**（`product_q`：日历/KPI/图表/Top 均只算该产品；带清除 chip）。月度 KPI、每日资金流/支付环形/Top 产品图表沿用现有实现，按选定月份口径。显式 `start_date`/`end_date` 区间仍走原有堆叠列表（`{% if not calendar_mode %}`）；年度趋势的月柱点击改为进入该月日历（`?month=YYYY-MM`）。仅经理及以上；员工页不变。

---
- **F2.2.x 经营看板重排(2026-10-29)**:**Low stock 不再出现在看板**(只在每页的铃铛面板里;算它占了看板一半的加载时间)。原"Inventory intelligence / Where to focus next / Capital lock and slow movers"的列表合并为一张 **Products & customers** 卡片,下划线标签一次只看一个列表(切换不刷新,记住上次选的标签):
  - **Sell-through(新)**:近 90 天到货的产品里,从到货到库存跌破低库存线(少于 5 件)用时最短的排前(到货时间、到货后库存、期间卖出件数、天数)。还没跌到线的不列,到货时就已低于线的不列。`services/sell_through.py`。
  - **Top products**、**Customers**(含 Walk-in)、**Capital locked** 内容不变。
  - **Slow movers(规则改)**:闲置天数 = 今天 −(最后一次销售、仍在库最早一批的到货)两者中较晚的那天;30 天内到货的库存不列;按闲置天数、再按库存成本排序。以前"从未卖出"的一律排最前,刚到货的新品因此占满列表。
  - 每行可点开产品 / 客户侧边面板。手机上这张卡片排在月度数字和零售 / 批发之后、图表之前。
  - **速度**:看板首次打开查询数从约 600 降到约 40;缓存改为**所有服务器进程共用的文件缓存**(`settings.CACHES`,目录 `cache/`,测试仍用内存),一个进程算好的月度快照其他进程直接用,低库存清单的失效也能通知到所有进程;已结束的月份缓存 6 小时,当月 5 分钟。

### 模块 2.3 — 进货管理（Inbound）

入口：`/inbound/`，核心实现 `views.py::inbound_view`

- **F2.3.1** 提供购物车式录入界面：扫码/搜索添加产品，逐行填写数量、进价（cost_price）。**供应商使用模糊搜索**（`suppliers_autocomplete` API + 文本框联想）替代下拉框；**Invoice Date 默认为当天**，可改选。
- **F2.3.2 两种入库路径**：
  - **有供应商 → 暂定订单（pending）**：因为只是向供应商下单、收到发票，货物运输需要时间。提交后创建 `InboundOrder(status='pending_receipt')`，行项目存为 **`InboundPendingItem`**（**不创建 `Purchase`、不产生库存**），`invoice_date` 缺省取当天。
  - **供应商必填（2026-11-02 起）**：以前不选供应商会直接入库（"散单"`Purchase`，`inbound_order=None`），点错了没地方撤销。现在 Inbound 页的 Supplier 标为必填，没选时确认弹窗里提示 "Choose the supplier" 并拦下，后端也拒绝。所有进货都走暂定单 → 确认收货。
  - **回滚（2026-11-02）**：Orders → Purchases 点开一条记录，底部 **Roll back**（经理，先弹确认）。已收货的进货单回到待收货（待收货明细按产品和单价合并、保留各店分配，重新收货不用再分）；以前不带供应商的直接入库（一次入库 = 同一次保存的那几批，10 秒内）整条删除。只要有一件卖掉了或调到了另一家店，就不能回滚，记录里写明原因。供应商页的 Undo receipt 照旧。
- **F2.3.3 待收货列表（展示在 Inbound 页面）**：Inbound 页面顶部列出所有 `pending_receipt` 订单（供应商/发票/行数/总额/创建时间 + "Review & Receive" 入口）。
- **F2.3.3a 对货单(2026-10-28)**:每张待收货订单有一份对货单,给员工在手机上核对到货:只显示**产品图、产品名、EAN、数量**(加总品种数/件数和下单日期),**不显示供应商、发票、进价、金额**。经理在 Inbound 待收货卡片点 "Check list" 打开;员工(进不了 Inbound)在侧栏 Products 组的 **Deliveries**(`inbound_checklists`,`/inbound/check/`)看到在途订单列表,点进 `/inbound/<id>/check/`(`inbound_checklist`)。只读,不打印;订单收货后对货单消失(404)。
- **F2.3.3b 待收货合计(2026-11-05)**:Awaiting receipt 标题旁显示所有待收货订单的总金额(含 IVA 和运费)。
- **F2.3.4 复核 / 编辑 / 确认收货 / 取消（弹窗）**：在 Inbound 页面点击某暂定单的"Review & Receive"打开**该订单的弹窗**（每张暂定单一个 modal，含小尺寸产品缩略图，不再跳转独立页面），**再次确认所有信息**，可改供应商（模糊搜索）/发票号/发票日期/备注、可改各行数量与进价、可删行；表单提交到 `inbound_receive_view`（`/inbound/<id>/receive/`，仅处理 POST：receive/save/cancel；GET 重定向回 Inbound）。
  - **Confirm receipt（确认收货）**：把每条 `InboundPendingItem` 转为 `Purchase`（`remaining=quantity`，`date=now`），订单置为 `received` 并记录 `received_at`，删除已转换的 pending 行 → **此时才正式入库产生库存**。
  - **Save changes**：仅保存编辑、保持 pending。**Cancel order**：删除该暂定单（货未到/订单取消）。
  - 删除全部行项目时自动移除空订单。
- **F2.3.5** **幂等性保护**：对提交内容（含商品明细、供应商、发票号等）计算 SHA256 摘要，使用 `cache.add()` 设置 8 秒幂等窗口；窗口内的重复提交会被识别并拒绝，避免重复创建订单。
- **F2.3.6** `InboundOrder.total_amount` 在创建暂定单与确认收货/编辑时均按 `Σ(quantity × 单位成本)` 自动回写(单位成本见 F2.3.8)。
- **F2.3.8 IVA 与运费(2026-11-04)**:
  - **IVA 23%**:葡萄牙本地供应商报价不含 IVA。Inbound 和收货弹窗都有 **Add IVA 23%**,开启后按报价 +23% 算成本;这批货标注带 IVA(Orders、产品批次、面板都显示)。供应商页面的 **Prices without IVA (add 23%)** 打勾后,选这家供应商时自动开启,仍可手动关。
  - **运费**:填一单的总运费,然后**每行手填这行分到多少**,或点 **Split by quantity** 按数量分(最后一行拿余数)。分配总和必须等于运费,差一分都不能提交。运费不加 IVA;运费付给供应商,算在欠供应商的金额里,不记支出。
  - **单位成本** = 报价 × (1 + IVA) + 这行运费 ÷ 数量,四舍五入到分。批次的 `cost_price` 存这个最终成本(利润按它算),`net_cost` 存报价;下次进货提示的「上次进价」和 30% 偏差比的都是报价。
  - 开启 IVA 时,购物车和收货弹窗多一列 **With IVA**,显示加税后的单价(不含运费)。
- **F2.3.9 发票文件(2026-11-04)**:每张入库单可选上传一份发票(PDF 或照片,10 MB 以内),在 Inbound、收货弹窗或编辑页都能传。之后从 Orders 面板、供应商页、编辑页打开。文件不公开,只有经理能看。
- **F2.3.10 收货时才分配店铺(2026-11-04)**:Inbound 购物车不再问分给哪家店,只在 **Confirm receipt** 时分配。收货弹窗按「单据 → 成本 → 产品」排版,实时显示每行单位成本和总价,手机上全屏。
- **F2.3.7** 入库操作要求登录（任意角色均可执行，无角色限制 — 即员工可录入进货与确认收货）。

---

- **F2.3.y 同名产品(2026-11-04)**:礼盒和香水常常同名。产品显示名对非普通香水带上类型("Lattafa - Yara Coffret 100ml"),Inbound、Quick import、Sell、单据都能分清。Quick import 按名称匹配时,文本里有 gift、set、coffret、kit、estojo、pack、box 优先匹配礼盒,没有就优先匹配普通香水。
- **F2.3.x 快速识别(Quick import,2026-10-26;Inbound、Sell、Pedido 共用)**:搜索框旁「Quick import」。**粘贴**发票 / 订单文字,或**上传 PDF**(电子版、能选中文字的;扫描件提示改为粘贴文字)。只用规则解析,不用 AI、不连外部服务:
  - 拆行:优先按发票自己的行号(行号必须出现在开头或紧跟上一行的价格之后,所以只复制几行、名称里的 "100 ml" 都不会拆错),其次按 EAN,最后按换行。文字里的乱换行、空格变成的 "?" 都能处理;发票末尾的 Total / IVA 汇总不会被当成商品价格。
  - 每行取:EAN、名称、数量(第一个价格前的整数,"100 ml" 不算)、单价、行总额;**数量 × 单价 = 行总额** 校验,对不上的行标"total differs"。
  - 匹配产品:先 EAN(也试补零/去零),再按名称词语;名称有多个相近产品时不自动选,列出 3 个候选。名称匹配容许:**拼写错误**(sabal → SABAH)、**首字母缩写**(cdn → Club De Nuit)、**型号数字**(Rouge 540);容量一致加分、写得略有出入(100 ml vs 105 ml)只轻微扣分。也支持只有名称和数量的简单清单("armaf cdn intense man 100ml - 6 units"、"momento 6 unis")。
  - **确认表**:每行显示匹配方式(EAN / by name / picked / not found)、识别到的原文、可改的数量和价格、删除;找不到的行可点候选或搜索产品。确认后一次性填入当前页面,**最终仍在原页面检查并提交**,识别本身不保存任何东西。
  - 价格:Inbound 用发票单价作进价(没有则用上次进价);Sell / Pedido 有粘贴价格就用,没有则用系统价(该客户上次成交价,否则 Sell 零售价 / Pedido 批发价)。
  - 发票里系统没有的产品(EAN 找不到):标红,手动选或跳过;新产品仍走正常的 Add Product。
  - 权限:Inbound、Pedido 仅经理;Sell 所有人。依赖 `pypdf`(已加入 requirements.txt)。

### 模块 2.4 — 销售/收银（Outbound / POS）

入口：`/outbound/`，核心实现 `views.py::outbound_view`

- **F2.4.1** 购物车式收银：扫码/搜索定位商品后**弹出行项目弹窗**设置数量、价格与折扣，再加入购物车。
- **F2.4.1.1 行项目弹窗**：选中商品后弹窗内可设置——数量；价格来源在**零售价/批发价**间切换（零售为默认；无批发价时该项禁用），并支持手动微调；**每行固定额折扣（€ off，按单位）**；**每行支付方式**——默认 3 个圆球 Cash/Card/MBWay 单选（记忆上次选择作为新行默认），或勾选 **Split this line** 在该行内按金额拆分多方式（各方式金额之和须等于该行折后小计，弹窗显示 Remaining/Balanced 校验）。弹窗实时显示折后单价与本行小计。
- **F2.4.1.2 单独成行、可重编辑**：每次加入都是**独立一行**（同款商品不合并），购物车中每行可点击 **Edit** 重新打开该弹窗修改、或删除；购物车每行展示其支付方式（拆分行显示各方式金额）。
- **F2.4.1.3 折扣处理**：折扣**直接计入最终单价**（`Sale.unit_price` 存折后价，不单独建字段），不影响既有利润/报表口径；购物车与复核区展示**折扣合计金额**。
- **F2.4.2** 提交内容：`items_json = [{barcode, qty, price(折后单价), discount, payment}]` + `payments_json = [{method, amount}]`（按行支付方式汇总），可选关联客户。
- **F2.4.2.1 按行支付（可行内拆分）、按方式汇总**：每行可单一方式或在行内拆分多方式金额；订单的 **Payments** 明细为各行支付**按方式汇总**（如 Cash €30 + Card €20），复核区与最终复核弹窗展示该明细。提交前要求**每行支付完整**（单一方式已选，或拆分金额之和等于该行小计）且购物车非空。`items_json` 的 `payment` 取该行**主方式**（金额最大者），`payments_json` 为全单按方式汇总。`outbound_view` 仍支持订单级 `payments_json`（向后兼容）：有 `payments_json` 时按其汇总并校验总额一致；缺省时按行内 `payment` 聚合。
- **F2.4.3** **库存校验**：提交前（前端按"同条码合计数量 ≤ 库存"校验）与提交时（FIFO 扣减失败即整单回滚）双重保证不超卖。
- **F2.4.4** **FIFO 扣减**：按批次创建时间顺序（`date` 升序）依次扣减 `Purchase.remaining`，直到满足销售数量；用于后续成本/利润核算。
- **F2.4.5** 创建一个 `SaleOrder`（订单头）+ 若干 `Sale`（行项目；`payment_method` = **该行支付方式**，拆分行取主方式=金额最大者）+ 若干 `SaleOrderPayment`（按方式汇总的支付记录，见 2.4.9）。
- **F2.4.6** **幂等性保护**：对提交内容（含 `payments_json`）计算 SHA256 摘要 + `cache.add()` 8 秒窗口，防止重复提交生成重复订单。
- **F2.4.7** 销售记录创建/更新/删除会触发 `DailySalesSummary` 异步重算（通过 Django signal + `transaction.on_commit`，见模块 2.10）。2026-11-22 起同一笔每天只算一次，算失败只记日志，不影响这笔销售。
- **F2.4.7a 数据库忙时的提示(2026-11-22)**:以前销售已经记上,收尾步骤撞上 SQLite 写锁时 Sell 页却显示 "Unexpected error: database is locked",Orders → 手动新建订单则直接 500。现在:提交后的步骤不再报错;万一提交后还有步骤失败,Sell 页显示 "The sale was recorded, but a step after it failed. Check it in Orders."(凭一次性令牌判断是否已入账);真的没记上时显示 "The database was busy, so this sale was NOT recorded. Please enter it again.";手动建单 / 删单页显示 "…was NOT saved / NOT deleted. Please try again.",不再 500。
- **F2.4.1.3 购物车的价格列(2026-11-26)**:Unit 显示原价(打折前);Disc / un 显示每件折扣,有折扣时下面写折后单价("= 22.58");Subtotal = 折后单价 × 数量。整个购物车都没有折扣时不显示折后单价那一行。提交和记录不变(销售单价仍是折后价)。
- **F2.4.10 样品：直接卖，只做标记(2026-11-26)**:
  - 任何卖货路径(Sell、Pedido 转 Sell、Orders 补录 / 修改订单)都不再因"只剩样品"被拦;只有两家店合起来件数不够时才拒绝("Not enough stock for X. Needed n, both shops have m.")。
  - **自动拆行**:普通行先用样品以外的库存(本店 + 别家店的"库存 − 样品"),超出的件数从样品瓶出,并拆成单独一行 `is_sample`,单价和付款方式同原行,紧跟原行。本店没有样品时可以调用另一家店的样品,照样记调货欠款。
  - **Sample 行**(手动勾):整行算样品,数量不限 1,价格照常选(Retail / Wholesale / Last),可改。Sell 弹窗里 Sample 从价格类型改成独立勾选;只剩样品时新加的行自动勾上。
  - Sell 购物车:普通行超出原价库存时显示提醒 "N from the shop samples"(黄色,可提交);只有合计件数不够才显示红色的 "Exceeds available stock"。
  - Orders 补录 / 修改订单:每行有 Sample 勾选,保存按同一规则拆行;不勾"扣库存"时不拆,只保留勾选的标记。
  - 标记显示:员工页面 "Sample"(订单详情的 A4 和小票、Orders 详情层、Today、员工销售记录、客户页、产品页的销售列表、B2B 订单列表);客户看到的 "Tester"(收据 PDF、Pedido PDF、B2B 订单页、B2B 历史购买)。标签在每行都占位,不是样品时隐藏,所以行高不变。
- **F2.4.8** 出货操作要求登录（任意角色均可执行）。
- **F2.4.9 `SaleOrderPayment`（按方式汇总的支付记录）**：`order`（FK→SaleOrder，related_name `payments`）、`method`（cash/card/mbway）、`amount`、`created_at`。记录订单按支付方式汇总的金额（一笔订单可有多行）。当前各行支付方式即 `Sale.payment_method`，故仪表盘/年度的分类口径"支付占比"按 `Sale.payment_method` 聚合即与之一致。

---


- **F2.4.w 刷卡手续费(2026-10-28)**:刷卡收款有手续费,默认 **1%**,在 **Settings → Shop settings** 修改,**每家店各自一个费率**(2026-11-01 起,`Store.card_fee_pct`;迁移时两家店都沿用原来的费率;仅管理员)。订单按它所在店的费率算。每个订单在成交时按当时费率记下自己的手续费(`SaleOrder.card_fee` = 订单刷卡金额 × 费率,迁移 0064),利润按商品金额比例摊到各行后扣除——所以 Dashboard、Orders、Today、客户页、报表里的利润**全部为扣除手续费后的数**。**只从 2026-10-28 起计**:之前的订单手续费为 0,订单修正也不会给旧订单补算;改费率只影响之后的新销售。拆分付款只按刷卡部分计;MB WAY 和现金没有手续费。
- **F2.4.x 从 Pedido 草稿卖出(2026-10-25)**:`/outbound/?pedido=<id>`(仅经理、草稿须属于当前店铺且未售)。顶部提示条写明草稿号与客户、可返回草稿。购物车按报价装入:数量、报价单价;**报价的整单折扣按金额比例摊到每件单价上**(每件折扣只能是整分,一行 3 件只能按 3 分一档调,剩下的几分放到某个单件行上,没有单件行时与报价可能差几分);**运费和每笔正数额外费用变成"运费/费用"行**,负数费用(抵扣)并入折扣。客户自动带上。各行和费用**不预设付款方式**,出现「N 项未付 — 全部用 Cash / Card / MBWay 支付」一键填上;库存不足的行标红并阻止提交。卖出成功后草稿标为已售。此模式下不再显示"低于零售价 25%"提示(Revenda 价永远远低于零售,满屏都是)。
- **F2.4.y 运费与费用(`SaleOrderCharge`,2026-10-25)**:订单可带任意条"运费/费用"(名称、金额 > 0、付款方式),Sell 上「+ Shipping / fee」添加(快捷名称 Transporte / Embalagem / Taxa),点行编辑,× 删除;Correct Order 可增删改。**口径(老板确认)**:不进 `Sale`,所以**销售额、利润、目标、畅销榜都只算货**;但它和货一起收钱,所以 `SaleOrderPayment` = 货 + 费用,**各付款方式的实收(Today 的现金等)包含运费**,与钱箱一致。提交时校验付款总额 = 货 + 费用。显示:Orders 与 Today 多一张「Shipping & fees」卡(仅当有),付款色条比例以实收为分母;订单详情层 / 详情页 / POS 小票 / A4 收据列出 货 → 各费用 → Total(货+费);销售报表 PDF 多一张卡、按日表多一列 Ship/fees、订单行在商品后列出费用。
- **F2.4.z 上次售价(2026-10-25)**:选定客户后读取 `/api/customer_last_prices/?customer=<id>`——**直接从该客户的销售记录取每个产品最近一次的成交单价(折后)**,不另存一张价格表,订单被修正或删除后自动随之变化;报价不算,只算真正卖出的。Sell 的行弹窗多一个「Last €x · 日期」价格选项,**新加入的行默认用它**;已在购物车里的行不会被改价。没有历史的产品照旧(Sell 默认零售,Pedido 默认批发)。

### 模块 2.5 — 产品管理

#### 2.5.1 产品列表
入口：`/products/`，核心实现 `views.py::product_list_view` + `get_filtered_product_list_state`

- **F2.5.1.1** 支持按关键字（名称/型号/品牌/规格/颜色/条码）、品牌、分类等条件筛选。
- **F2.5.1.2** 支持多字段排序（如库存量、价格、品牌等）。
- **F2.5.1.3** 分页展示，每页 10 条。
- **F2.5.1.4** 列表项展示当前库存合计（`total_stock()`）、FIFO 成本价、零售价、批发价等；**成本/利润相关字段仅经理及以上可见**，员工视图中对应列隐藏。
- **F2.5.1.5** 列表页提供导出入口：导出 Excel（`export_product_list_excel`）、导出 Shopify 库存 CSV（`export_shopify_inventory_csv`）。

#### 2.5.2 产品新增/编辑/详情/删除
入口：`/add-product/`、`/products/<pk>/`、`/products/<pk>/edit/`、`/products/<pk>/delete/`

- **F2.5.2.1** 新增/编辑产品（仅经理及以上）：表单字段包含分类、品牌（含级联"新增品牌"内联创建）、系列（级联"新增系列"内联创建）、名称、规格、颜色、条码（唯一）、描述、默认售价、批发价。
- **F2.5.2.2** 保存时自动规整：若选择了系列，则品牌自动与系列所属品牌同步、`model` 字段同步为系列名称；字符串字段自动 trim。
- **F2.5.2.3** 支持产品多图上传（`ProductImage`），编辑页兼容 `images` 与 `images[]` 两种表单字段名；上传后给出成功/警告提示。
- **F2.5.2.4** 产品详情页（任意登录用户可访问）展示：基础信息、当前库存、FIFO 成本价、采购批次历史（含供应商）、销售历史（含客户）。敏感数据按角色显隐。**经理及以上**额外展示"**Suppliers & cost**"区块：按供应商汇总该产品的最近成本、min/avg/max 成本与批次/件数，并在多个供应商有报价时标记**最低价（Cheapest）**供应商，用于比价/选源。
- **F2.5.2.5** **删除产品（仅经理及以上）**：
  - 若该产品**无任何采购记录且无任何销售记录** → 直接删除，同时清理其图片文件。
  - 若该产品**存在采购或销售记录**：
    - 普通经理：拒绝删除，提示存在 N 条采购记录 / M 条销售记录，无法删除。
    - **超级管理员可"强制删除"**（`force_delete=1`）：级联删除产品及其所有采购/销售记录与图片；同时清理因此变为空的 `SaleOrder` 与 `InboundOrder`（自动删除空订单，并重算受影响 `InboundOrder.total_amount`）。
- **F2.5.2.6** 编辑页展示"是否可删除"标志（`can_delete_product`）及"是否可强制删除"标志（`can_force_delete_product`，仅超级管理员为真），供前端控制按钮显隐。
- **F2.5.2.7 香水自动定价（Perfume auto-pricing）**：分类为 **Perfumes** 的产品，其批发价/零售价按当前 FIFO 成本自动计算——`批发价 = ⌈当前 FIFO 成本 + 10⌉`（向上取整）、`零售价 = 批发价 + 12`（例：成本 12.34 → 批发 23、零售 35）。每当该产品"当前正在售卖"的批次成本可能变化时（进货入库、出货/归还切换到下一批次、库存调整 API 改动批次）自动重新计算并写入；只有价格确实变化时才写入（幂等）。产品可勾选 **"Lock price"**（`price_locked`，仅经理及以上表单可见/可改）锁定手动设定的价格，锁定后自动定价对其永久跳过。已存量的香水产品可通过 `sync_perfume_prices` 管理命令批量补算（支持 `--dry-run` 预览）。
- **F2.5.2.8 员工价格只读**：`default_price`（零售价）、`wholesale_price`（批发价）与 `price_locked`（锁价勾选）三个字段对非经理角色（员工）在新增/编辑产品表单中均为**禁用只读**（可见其当前值，但不可修改）——服务端强制（`ProductForm` 对应字段 `disabled=True`，即使构造篡改的 POST 提交也会被表单忽略，不会写入），适用于全部产品，不限于 Perfumes。
- **F2.5.2.10 库存流水台账（Stock Ledger · 完整路径，Layer 1 重建账，仅经理）**：展示于**产品销售历史专页 F2.2.17**(与销售明细融合为一条时间线;产品详情页不再重复展示,仅通过"View full sales history"链接过去)。一条按时间倒序的库存变动流水,把三张表合并为统一台账并带**运行余额**——采购批次（**+quantity**,附成本/供应商/Inbound#/当前 remaining）、销售行（**−quantity**,尊重 `SaleOrder.affects_stock`；补录不影响库存的单标记为"did NOT affect stock"、delta 0）、手动 `StockAdjustmentLog`（**±(new−old)**,附操作人与 old→new）。台账末尾与**实际在库**（Σ `Purchase.remaining`）对账：一致时绿色"Reconciled",不一致时红色横幅给出**无法用已登记事件解释的差额**（`difference = 实际 − 重建`），提示多为批次数量编辑（[views.py inbound/direct edit](stock/views.py) 改 `remaining` 不留日志）或删除等未留痕路径。**双计防护**：`api_adjust_total_stock` 上调库存会既建批次又写 `total_stock` 日志,重建时该日志 delta 记 0（批次已计入）；下调走 FIFO 无批次,日志 delta 照计。纯只读、无迁移（服务 `services/stock_ledger.py`）；"销售消耗了哪个批次"的批次级归属需 forward-only 的 `StockMovement`（Layer 2），历史不可追溯。
- **F2.5.2.9 产品性别分类（gender）**：`Product.gender`（`men`/`women`/`unisex`，可留空），新增/编辑表单下拉可选。Shopify 导出（CSV 与 `productSet` 同步）自动携带对应葡语 tag：Homem / Mulher / Unissexo（`Product.GENDER_SHOPIFY_TAGS`），驱动 Shopify 侧按 tag 的性别智能 collection 自动归类。存量香水已按"标题关键词 > 描述关键词 > 已知产品线 > 默认 unisex"一次性回填（2026-07-23）。

#### 2.5.3 条码查询 / 自动补全 API
- **F2.5.3.1** `check_barcode`：按条码精确查询产品，返回展示名、品牌/型号/规格/颜色、当前库存、最近一次进价、零售价、批发价、首图 URL；用于进货/出货页扫码联想填充。
- **F2.5.3.2** `products_autocomplete`：产品名称模糊搜索补全 API。

#### 2.5.4 库存调整 API
- **F2.5.4.1** `api_adjust_purchase_stock`（经理及以上，`has_manager_access`）：调整单个采购批次的 `remaining` 数量。
  - 使用条件 `UPDATE ... WHERE remaining = <旧值>` 的乐观并发控制：若该批次在读取后已被其他请求修改，返回"Stock changed concurrently, please retry."，不写入任何数据。
  - 每次成功调整写入一条 `StockAdjustmentLog`（`adjustment_type='purchase_remaining'`，记录旧值/新值/操作人）。
- **F2.5.4.2** `api_adjust_total_stock`（经理及以上，`has_manager_access`）：将产品总库存调整为指定数值——
  - 若新值 > 当前总库存：创建一条 `cost_price=0` 的新批次，`remaining = 差值`。
  - 若新值 < 当前总库存：调用 `consume_stock_fifo()` 按 FIFO 顺序（最早批次优先）以条件 `UPDATE` 原子扣减各批次 `remaining`，直到达到目标值；若并发冲突或库存不足，整单失败且不修改任何数据。
  - 若新值 = 当前值：不做任何变更，直接返回当前库存快照。
  - 拒绝负数目标值。
  - 每次成功调整写入一条 `StockAdjustmentLog`（`adjustment_type='total_stock'`，记录旧值/新值/操作人）。
  - 返回 `inventory_snapshot`（最新批次明细）供前端刷新展示。

#### 2.5.5 月度销售目标配置
- **F2.5.4.3** `SalesTarget`（每店每分类一条：`store` + `category` 唯一 + `monthly_amount`）：配置每家店各分类的每月销售目标，供仪表盘 F2.2.12 计算达成进度与预测。在 **Settings → Shop settings** 的表格里填（每行一个分类、每列一家店；清空即删除该目标），Django Admin 也可改。目标按月通用（非按具体年月）。迁移 0069 把原有目标归默认店 Khan Perfume，Scentory 的目标需要另填。

---

- **F2.5.x 只录香水(2026-10-29)**:Accessories 与 Shisha 两个分类(含 Accessories 下 10 个子类)停用并删除(`manage.py remove_categories --name Accessories --name Shisha`,默认只预览;预览列出分类下在售产品的库存与销量;仍有在售产品时拒绝删除,加 `--archive-products` 则先把它们归档(同 App 里的删除:从目录、搜索、收银中消失,销售、进货与利润保留,照片不删);已归档产品保留历史、分类置空;分类属性随之删除,店铺 / 供应商 / 品牌 / 货架样式的关联解除)。新增产品页即香水表单,不再先选分类:
  - **条形码必填**(扫码或输入 EAN,8–13 位数字);编辑时保留原条码(旧的内部条码照旧有效)。**名称可空**。
  - **类型**(新字段 `Product.perfume_type`,迁移 0066):Perfume(默认)/ Mini / Oil perfume / Body mist / splash / Body spray(Deo)/ Air freshener / Coffret(礼盒)。
  - **Type 自己管理(2026-11-05,迁移 0075)**:Settings → Catalog → Types 可以添加、改名、排序、删除 Type,每个 Type 有开关:浓度、容量、Scent 区块、批发折扣、礼盒。新 Type 默认不打折、不显示 Scent。有产品的 Type 删除前要选一个 Type 转移产品;Perfume 是默认值,不能删。只有管理员能用。
  - **产品之间的连接(2026-11-05,迁移 0078)**:Mix(2026-11-16 起不再勾选,见下一条)、Coffret、Body mist、Body spray、Air freshener 有一份清单,每项连接到产品或只写名称。输入时提示产品,也可以一次粘贴多个名称,同品牌名称完全相同的自动连接。只用于显示:库存、进货、销售都按产品本身,卖出 Coffret 不扣香水库存,Mix 不分款式计库存。产品页互相显示("Also in: Body spray (Mix)")。系列名为 Mix 的现有产品自动标记为 Mix,清单由店主自己填。
  - **同款香味与自动 Mix(2026-11-16,迁移 0095)**:
    - 每个产品可以选一个 **Same scent as**:它是哪款香水的另一个版本(Body mist、Mini、小瓶)。版本的版本自动指向最初的香水;不能选自己,也不能选自己的版本。一款香水变成别人的版本时,它原来的版本改指向新的香水。
    - 去掉 **This is a mix** 勾选:非礼盒产品列了 2 款以上就是 Mix(标题旁显示 Mix 标签);非礼盒产品只列了 1 款且连接到产品,保存为 Same scent as,不留清单行(已经手动选了另一款香水时,这一行照旧留在清单里)。礼盒照旧是清单,不算 Mix。
    - 产品表单上的 **Linked products** 卡片总是显示。
    - **实时继承**:版本自己没填的香调家族、三层香调、灵感来源、性别读它的香水,自己填了的以自己为准;香水归档后照样继承。用到的地方:组合描述(B2B 目录详情、Shopify 同步的描述)、产品页、B2B 行和客户 PDF 的 Género、产品列表 / B2B 目录 / Amostra 选款的性别筛选。Shopify 的性别 tag 仍只看产品自己的性别。
    - 产品页:版本显示 "Same scent as: 香水",香水的 Also in 列出版本("Body mist 250ml"),带库存。客户 PDF:版本行下写 `Fragrâncias: 香水`,香水行的 `Também em:` 列出客人能买到的版本;香水已归档时只写名字,不跳转。
    - 迁移 0095 按同一规则转换现有数据:1 个连接行 → Same scent as;2 款以上 → Mix;勾了 Mix 但没有清单的取消 Mix;版本的版本改指向最初的香水。
  - **香调快速导入、描述清理、信息不全提醒(2026-11-21,迁移 0096)**:
    - **Quick import**(Scent 区块顶部):粘贴一段文字,点 Fill the form。读到的香调家族、三层香调、灵感来源、性别会替换表单上对应的内容,没读到的不动;剩下的文字放进 Description。家族只认写明的("Família olfativa: …" 一行,或句子里的 "família olfativa oriental frutada"),不按香调关键词去猜。保存前可以看、可以改。
    - **保存产品时自动清理**:名称和系列相同时清空名称;描述里能干净读出来的标签行(三层香调、Família、"Inspirado em")移出描述,字段空着就填进去,字段已有内容以字段为准,这一行照样删掉;标签上方只剩空标题的(如 "Notas da fragrância:")一起删。整句话写的标签行、带 "– 说明" 的行、有认不出的家族词的行(如 "Fougère")原样保留,其它文字不动。
    - **迁移 0096** 部署时对全部产品(含已归档)执行一次同样的清理,没有预览(店主的选择),部署命令里先 `backup_db`。
    - **信息不全提醒**(产品列表,只有经理看得到):有货的 Perfume 缺描述、缺香调(三层全空)或缺家族时,列表上方显示 "N perfumes in stock missing description, notes or families",点开就是筛选结果,每行写出缺哪几项。香调和家族会读原香水(Same scent as),描述只看自己。只是提醒,不是必填。导出跟着这个筛选走。
  - **Inspired by 显示与批量填写(2026-11-21)**:
    - 产品页描述下方显示 "Inspirado em: …"(所有员工可见,原来只在经理的资料栏里);B2B 目录详情的描述也带这一行。这是店主明知欧盟商标风险(L'Oréal v Bellure)后的选择。Shopify 描述仍不带:组装在 `shopify_sync.py` 里,按项目约定需店主另行确认。
    - 批量填写:网上查到的结果放在 `stock/data/inspirations.csv`(品牌、系列、名称、Inspired by,一种香味一行),`python manage.py fill_inspirations` 先预演,`--apply` 写入。只填空着的;同一香味的其它容量已有值时沿用它;设了 Same scent as 的版本不填(继承);来源说法不一时按最常见的填。
  - **禁止分装的 Type（2026-11-08，全局规则）**：所有品牌的 Coffret、Oil perfume、Mini perfume 都只整套／整件销售，不生成 5ml／10ml、不扣分装试香预留、不计算分装价格、不归入“仅分装有货”。历史误建分装规格停售并从前台选项和价格中排除；Mini 的不同香型保留为正常款式。该规则适用于现有商品和未来新增商品。
  - **产品名称带 Type(2026-11-05)**:除 Perfume 外,名称以 Type 开头("Lattafa - Body spray Yara 200ml"),没有名称的产品就叫它的 Type;名称里已经有这个词时不重复。Shopify 标题不变。
  - **搜索(2026-11-05)**:所有产品搜索框都能搜 Type,多个词可以来自不同字段("yara body spray")。Quick import 也读 Type。
  - **客户 PDF 排版(2026-11-05)**:Lattafa 排最前,其余品牌按这份 PDF 里的产品数从多到少;每个品牌先按 Type 分,同一 Type 内型号按累计销量从多到少,没有型号的放最后。EAN 放在名称上方,不再单独一列;增加性别列(Género)。香水行的 `Também em:` 只显示客人能买到的产品(库存多于样品,或在途)。Excel 除名称外不变。
  - **Catalog View 改为批发目录样板(2026-11-05)**:只有经理能看,页面标"Pré-visualização interna"。全部是列表,文字用葡语,显示批发价(没有批发价写 Sob consulta)、Tipo、Género 和三种库存状态,不显示件数和成本。平时只显示有货,可以切到 Todos,搜索时缺货产品也能找到(排在有货后面);可按品牌、Type、性别筛选;每页 24 个;没有图片的产品也显示。排序:有货优先,然后 Lattafa、品牌大小、Type,同一 Type 内型号按累计销量从多到少。点一行打开详情。这是客户门户的样板,还没有客户入口、购物车和客户专属价。
  - **供应商付款条件(2026-11-06,迁移 0084)**:未付入库单默认从发票日期起 30 天到期(没有发票日期用收货日,还没收货用下单日)。库存照常入库,和付款无关。Admin 在 Receive 选 Paid / Pay later / Instalments,经理看不到这部分。分期填期数,每月等额,订单金额改了自动跟着变;付款先冲最早一期。Finance → Payables 显示到期日、逾期金额、每家货款,可以改到期日和期数;总览有 Supplier payments due 和 Goods received。
  - **B2B 只给 Scentory(2026-11-08,迁移 0093)**:批发订单进 Scentory 的 Pedido,客户页面显示 Scentory 的电话(Print Header);Shop settings 原来没选或选的是默认店的,迁移改成 Scentory,之后仍可在 Shop settings 改。名称或系列含 "decant" 却登记成 Perfume 的产品改为 Amostra,客户在 B2B 搜索有货香水来选(不用像 Mix 那样预先列款式)。
  - **Dashboard 按店铺(2026-11-16)**:选一家店时,Purchase Spend、进货件数和单数、Top suppliers、进货/销售比都只算送到这家店的货(按收货店铺;调货保留原店和原日期,所以调货不改变任何一家的进货额);积压产品的“最后卖出”、45 天销量和 Sell-through 也只看这家店。All stores 时是两家合计。
  - **B2B 新款和补货、交互和外观(2026-11-08)**:
    - 目录最上面加 Tudo / Novidades / Reposição。Novidades:第一次从供应商到货在 30 天内;Reposição:以前到过货、30 天内又到货。店间调货不算到货。选了之后最新到的排最前,行内产品名前有 Novo / Reposto 标签。没有新款或补货时不显示这一排。
    - 可以左右滑动的栏(Type、品牌、筛选)两边有渐隐和箭头按钮,点箭头滑动;滑动时不再上下晃动;选中的项自动滑到看得见的位置。品牌在桌面也只占一行。
    - 购物车栏改成一行贴在屏幕底部:购物袋图标和件数、金额、离最低金额的提示,右边 Ver carrinho,底边一条进度线。客户页面没有底部导航栏,所以不再留出导航栏的空位(原来在 iPhone 上浮到屏幕中间)。
    - 对齐(2026-11-08 第二次):Novo / Reposto 在桌面放在 EAN 那一行,手机放在产品图右下角的小图标(和顶部分类同一个图标),不再推动产品名;库存状态列加宽,"Brevemente em stock" 在桌面一行放下,手机上可以换成两行,不会碰到右边的按钮;平板宽度(768–1099px)不显示 Tipo、Género 两列;筛选栏所有控件同高(38px)、同为胶囊形,已选的下拉框加深色边框,"Limpar" 一次清除排序、容量、浓度和性别,不再另起一排标签。
    - 外观:深色(墨色)主按钮,金色用于新款和计数,软阴影卡片,分段式页签(Catálogo / Carrinho / Os meus pedidos,手机上写 Pedidos),搜索框更大,库存状态带圆点。
  - **菜单记住位置(2026-11-08)**:点侧边栏换页后,菜单停在原来滚动的位置,不再回到最上面。
  - **第三轮 B2B(2026-11-08)**:
    - Restock requests 分两块:Back in stock(已到货或手上有货,等着通知)和 Still missing。有货的申请自动离开缺货列表;每条申请可删除,每个产品可 Clear all。列出谁申请的:客户名、电话、来源(B2B / 员工代申请)和时间。通知一次会把这个客户对这个产品的申请都标记为已通知。菜单 Restock requests 显示等待通知的产品数;收货成功的提示里会说有几个产品被客户申请过。
    - Catálogo:加排序(按品牌、最畅销、新品、价格从低到高 / 从高到低、名称 A–Z)、容量和浓度筛选,当前条件显示为可删除的标签;非按品牌排序时不分品牌标题。
    - 折叠:长列表默认显示前若干行,底部 Show all;菜单分组点标题可折叠,记住状态,当前页面所在分组不折叠。
    - Pedidos 每行标来源(B2B 平台 / App 里开的),可按来源筛选;Pedido 编辑页不再列草稿,改为来源标签和 All Pedidos 链接。
    - **Pedido 行、Tester、折扣分配(2026-11-26)**:每输入一次就是一行,同一款不再合并;每行有 "Tester" 勾选(卖开封样品瓶),勾上后 Disponibilidade 显示 Tester,PDF 在产品名下方小字写 "Tester";转到 Sell 时那一行就是 Sample 行,价格是报价。B2B 客户订单跟着报价带上 Tester(选款按行各自保留)。Vender 和 Apagar 按钮放在 Descarregar PDF 下方。Pedido 有整单折扣时,Sell 购物车顶部显示 "Pedido discount €X · allocated €Y",每行可以直接改每件折扣(默认仍按金额比例自动分),合计对不上时提示还差 / 多出多少(只提醒,不拦)。
    - Pedido 里的 Mix 和 Amostra:搜索到这类产品先打开选择面板,选好才加入一行。Mix 从自己的款式列表选数量;Amostra 搜索有货香水(包括只剩样品瓶)。数量是各款相加,不能直接改;选择显示在产品名下方,可以 Alterar escolha。没选的行不能生成 PDF。选择存在草稿行里,PDF 在产品下方小字列出。客户在 B2B 下的单,选择也放在 Pedido 对应行下方,不再写进 Observações;店主在 Pedido 改了选择,客户订单跟着更新。
  - **第二轮 B2B(2026-11-08,迁移 0092)**:
    - Amostra 选香水:只要有瓶在手(包括只剩样品瓶)就能选;选款面板加品牌、性别、排序(最畅销 / A–Z),选了品牌不用打字就列出。
    - 手机号加国家区号:新增客户、编辑客户、客户登录和激活页都能选区号(默认 +351);葡萄牙号码照旧保存,其他国家存成 `+区号 号码`。
    - 补货申请:员工用 Ver como 代客户申请也记在这个客户名下。到货后 Restock requests 顶部列出“Back in stock”,每个申请的客户一个 WhatsApp 按钮,点开是写好的葡语消息,点过就不再显示。
    - Pedidos:Order requests 和 Pedido 合成一个页面,网上订单和店里开的 Pedido 草稿一起列,按 To confirm / Stock confirmed / Shop drafts / Sold / Cancelled 分;点草稿直接打开 Pedido(自动切店),+ New Pedido 新开。菜单里不再单独有 Pedido。
    - 菜单:Stock(Sell、Inbound、Transfers、Suppliers;员工是 Sell、Deliveries)→ Products → B2B(Overview、Pedidos、Catalog View、Restock requests)→ Customers。
    - Products → Edit prices:一页改多个产品的批发价和零售价,可搜索、按品牌筛选,每页 50 个;改过的行自动勾 Locked(不被自动定价覆盖),一次保存所有改动;保存走正常的产品保存流程。
  - **B2B 一组(2026-11-08,迁移 0090)**:菜单新增 B2B 组,按流程排:Overview、Order requests、Pedido(选了店才显示)、Catalog View、Restock requests,其他组里不再重复。客户页面的名称叫 Scentory B2B,在 Shop settings → Wholesale orders 可改。B2B → Overview 每个批发客户一行:账号状态(邀请链接是否过期)、最近访问、30 天访问天数和浏览次数、网上订单(待确认、已确认、最近一张)、购物车未提交的件数和金额、本月和累计成交、90 天补货申请;点开看搜过的词、购物车明细、最近订单,可直接生成邀请链接。客户每天的浏览次数和搜索词记录在 `PortalVisit`。
  - **客户列表(2026-11-08)**:选了某家店时,列表显示在这家店买过的客户和所有还没下过单的新客户(之前新客户看不到);搜索不受店铺限制。按最近下单排序时,没下过单的排在后面,新加的在前。
  - **客户账号(2026-11-07,迁移 0088)**:经理在客户详情页 Catalogue access 生成一次性链接(72 小时,新链接作废旧链接,只存摘要),可直接用 WhatsApp 发。客户打开链接输入档案里的手机号、设密码后进入目录;之后在 `/b2b/login/` 用手机号 + 密码登录,保持 14 天。连续错 5 次锁 15 分钟。客户账号只能进目录、购物车、订单、选款和补货申请,其他页面一律转回目录或拒绝;看到的价格、规则和员工预览完全一样,只是没有内部菜单,页头是店名、客户名和退出。停用后下一次请求就退出。忘记密码由经理生成新链接。
  - **付款在入库时决定(2026-11-07)**:Admin 新建入库单必须选 Paid / Pay later / Instalments,没选不能保存;选 Paid 立即在 Finance 记一笔付款。Receive 打开时带着这个选择,可以改。已收货的单在入库记录编辑页改。Finance → Suppliers 只显示到期和记录实际付款,不再在那里改条件。经理建单不显示这部分,默认后付。
  - **Settings → Rules(2026-11-07,迁移 0087)**:Admin 可改批发起订额、免运费门槛、运费、两档阶梯优惠、客户折扣适用容量、供应商付款期、IVA、Pedido 有效天数、Catálogo 库存少门槛、低库存提醒门槛、每店样品数、自动定价的批发/零售加价和 PVP 加价。默认值就是原来写在代码里的数。保存后下一个页面生效;已提交的订单保留下单时的规则。自动定价只在下一次进货或重算价格时用新加价,不会立刻改现有价格。
  - **订单提醒数字(2026-11-07)**:菜单里 Order requests 显示待确认的申请数,Pedido 显示当前店铺里网上订单还没售出的草稿数;手机 More 上有红点。
  - **批发订单由哪家店处理(2026-11-07,迁移 0086)**:Settings → Shop settings → Wholesale orders 选店,空着用默认店。订单进这家店的 Pedido,客户订单页显示这家店 Print profile 的电话。Order requests 的 Open in Pedido 会自动切到草稿所在的店。命令 `test_account create/remove` 建测试账号并连同记录删除,`remove_order_request` 删一张申请,都默认只预览,加 `--apply` 才删。
  - **Transfers(2026-11-07,迁移 0085)**:两家店之间的欠款暂时和 Finance 断开(`finance.SHOPS_LINKED = False`):供应商付款不再让一家店欠另一家,结算不算 Finance 现金,进货分摊加价也不进单店利润。欠款行新增 Clear,把当前欠款清零,不记钱;在 Paid 里删掉这条就恢复。New transfer 改成按名称、品牌或 EAN 搜索,可以加多个产品,每个显示两家库存,一次移动算一张调货单;任何一个库存不够,整单都不动。扫码枪照样可用(回车取第一个结果)。
  - **按店铺导出(2026-11-07)**:选了某家店,单张入库单和无供应商入库只印这家店收到的部分(数量、单价、金额),这家店没收到的单打不开;选 All stores 每家一列。Inbound 报告每张单都列出产品明细(EAN、名称、数量、单价、金额),All stores 时每家一列。供应商欠款是公司的账,只在 All stores 下显示,Orders 页面也一样。销售单本来就属于一家店,收据不拆。
  - **Orders 导出(2026-11-06)**:Export PDF 跟着当前部分走,Sales、Purchases、Analysis 各有独立报告。每张入库单和无供应商入库可单独导出,销售单在面板里导出。付款信息只给 Admin,利润只给 superuser。
  - **Catálogo 完整客户流程(2026-11-06,迁移 0080)**:用现有登录当客户试用,账号系统还没做。
    - **选款(2026-11-06,迁移 0082)**:`is_mix` 且列了 2 款以上的产品,客户从自己的款式列表里选,全部显示,不查单款库存。类型勾了 Customer picks any perfume in stock(Amostra,Decante 产品迁到这个类型)的产品,客户搜索有货香水来选,排除样品瓶,自身库存不算。每款数量相加就是这一行的数量。选择写进订单;Pedido 里显示在对应产品行下方(2026-11-08 之前写在备注里)。
    - **状态(2026-11-06,迁移 0083)**:提交后生成 Khan(默认店)的 Pedido 草稿。A aguardar confirmação:客户可改可取消,改的时候订单回到购物车,保存后还是同一张单。下载 PDF 算确认库存(Stock confirmado),客户不能再改,店里改过的内容同步给客户;只点 Guardar 不算确认。用 Vender 售出后是 Concluído。店里在完成前随时能取消,删除 Pedido 草稿也算取消。
    - **在路上**:缺货但在 Inbound 待收货的显示 Brevemente em stock,可下单;少量库存且在路上的显示 Mais a caminho。
    - **Ver como**:选一个 Revenda 客户,价格按批发价 − 他的折扣计算,只对 60–120ml 的 Perfume 生效。折扣来源和 Pedido、PDF 导出相同:手动设置和上次成交差额,取较新的那个。标题旁显示当前折扣。
    - **购物车**:每个登录各自一份。可任意填数量(上限 999),不暴露库存;缺货和没有批发价的不能加。
    - **订单规则**:门槛按“客户价之后、阶梯优惠之前”的金额 S 计算。S ≥ €150 才能提交;送葡萄牙大陆 S < €300 运费 €5,S ≥ €300 显示 Portes grátis;海岛、其他欧盟国家和无法识别的邮编显示运费待确认;S ≥ €500 每件减 €1,S ≥ €1,000 每件减 €2(替代而不是叠加),与客户折扣相加。到店自提运费 €0。购物车有进度条和还差多少的提示。
    - **提交**:服务器重新计算,价格变了要重新确认,重复提交只算一次。申请保存价格明细和联系资料,之后改价不影响。清空购物车。不扣库存、不生成销售、不预留库存。
    - **Entrega**:三种方式。Entrega na morada 要填地址、邮编、城市;Ponto de recolha perto de ti 只填邮编和城市,运费规则和送货相同,具体取货点由店里决定;Levantamento em loja 运费 €0。
    - **Catálogo 排版**:类型 tab 带数量直接显示,下面品牌也直接显示(桌面换行,手机横滑),再下面是 Disponíveis/Todos 和性别。列表按品牌分组,一个品牌不再被库存状态拆开;缺货排最后。
    - **Os meus pedidos**:选了客户时显示这个客户的申请和过去的销售(Compras anteriores,只读,详情只有产品、数量、价格)。没选客户时只看自己的申请,可取消。后台 Customers → **Order requests** 看全部申请并可取消。还没有报价和转成销售的流程。
  - **Pedido 的 Guardar(2026-11-06)**:不用下载 PDF 也能保存草稿,校验和 PDF 相同。
  - **申请补货(2026-11-06,迁移 0079)**:Catálogo 里缺货的产品有 **Pedir reposição**(行上和详情里),点过显示 Reposição pedida。同一个人在一次缺货期间只算一次,产品到货后之前的申请不再计入。Purchasing → Restock requests 统计申请数、近 90 天销量、最后申请日期和库存状态,按申请数排序;标了不再补货的产品显示 Not restocking。
  - **导出文件名(2026-11-05)**:有批发折扣时文件名带代号,D25 表示 2.50,D30 表示 3.00,客人看不出是折扣;零售清单和没有折扣的清单不带。
  - **客户 PDF 内部跳转(2026-11-05)**:Mix 和其它有清单的产品行下方小字列出名称(`Fragrâncias:`,Coffret 用 `Contém:`),香水行下方显示 `Também em:`,点击跳到这份 PDF 里的对应行。对方不在这份 PDF 里时只显示文字。Excel 不变。
  - **Settings → Catalog(2026-11-05,迁移 0077)**:Types、Brands、Lines、Categories、Concentrations、Families 都能自己管理。品牌和系列可以改名、合并(产品上的文字一起更新,包括已删除的产品),有产品时不能删。Brands 可以上传 logo(JPG、PNG、WebP,2 MB 以内,自动缩到 256px),没有 logo 时显示首字母;logo 显示在 Brands、产品页、Products 的品牌筛选标签和客户 PDF 的品牌标题。有 logo 的品牌不会被自动删除。品牌改名不影响已上架的 Shopify 商品。
  - **添加产品先选 Type(2026-11-05,迁移 0076)**:Add product 先显示 Type 卡片,选中后表单只问这个 Type 需要的:浓度和容量按开关显示,Scent 只有 Perfume、Mini、Oil perfume 显示,分类由 Type 自动带上,所有品牌都可选。Description 所有 Type 都有。Coffret 不填容量,现有 Coffret 的容量已清空。
  - **批发折扣只用于 Perfume(2026-11-05)**:Mini、Oil perfume、Body spray、Air freshener、Coffret 都不再打折,Perfume 仍要求 60–120ml。
  - **Oil perfume 和 Body mist / splash(2026-11-04,迁移 0074)**:原来是浓度里的 Attar / Oil 和 Body Mist,现在是单独类型。**只有 Perfume 和 Mini 选浓度**,其它类型表单不显示,保存时清空。批发优惠的「body mist 不打折」改按类型判断。
  - 分组:Product(条码、品牌 + 新品牌、系列 / 型号 + 新系列、名称、类型、浓度、容量、适用性别)· Price(零售、批发、锁定价格)· Scent(香调家族、前中后调、灵感来源、描述);右侧"产品列表里会显示成"预览与照片(上传前可预览、移除;已有照片点 × 直接删除);底部常驻保存栏。新增与编辑共用一份(`_product_fields.html`)。编辑页另有:库存批次(超管修正剩余)与删除。
  - **大小写统一**:品牌、系列、名称每个词首字母大写(`services/names.py`:EDP / EDT / CDN / YSL / USB / II 等缩写保持大写,含数字的代码不动,容量写作 100ml,iPhone 这类本来就大小写混合的词照写)。新增 / 编辑时自动转换;新品牌、新系列与已有的不分大小写匹配(再输入 LATTAFA 就是已有的 Lattafa)。已有数据用 `manage.py tidy_product_names` 一次转换(默认只预览;转换后同名的品牌合并到产品最多的那个,系列同理;顺带按名称识别 Body spray / Air freshener / Coffret / Mini(只对在售的香水分类产品,配件里的 Mini 数据线、键盘套装不会被误判);按查询更新,不触发 Shopify / Cloudinary 信号,店铺标题在下次同步时跟上)。
  - 列表里的名称(`Product.list_name`):系列 + 名称(相同时只写一次)· 类型(香水写浓度如 EDP)· 容量,品牌单独显示。
- **F2.5.z 空品牌和系列自动删除(2026-11-05)**:品牌或系列(Line / model)没有在售产品时自动删除,触发时机是产品改品牌/系列、删除或归档。已删除(归档)产品的销售记录和名称不受影响。
- **F2.5.y 产品列表(2026-10-29)**:分类标签改为**类型标签**(All 加每种类型,带数量,只显示有产品的类型);Filters 面板增加**浓度**与**适用性别**(加上原有库存、排序、品牌);桌面表头 Product / Sales / Retail-Wholesale / Stock 点一下排序、再点反向(新增 Name Z-A、Stock low-high、Least sold);每行名称为 `list_name`(品牌在上方小标签,名称里已含的类型或容量不再重复),桌面行下只留条码。导出改为两张小卡片:For clients(PVP / Wholesale / Both 三选一、批发折扣、只导有货或在途、含照片、Excel / PDF)与 For Shopify(只导有货、CSV),**按列表当前的全部筛选导出**(含类型 / 浓度 / 性别,2026-11-21 起含 Missing scent info)。
- **F2.5.z 下拉框统一样式(2026-10-29)**:所有页面的下拉框(表单、筛选面板、弹窗)同一种外观:应用字体、40px 高、细箭头、右侧留白、与输入框相同的焦点框;顶栏和侧栏的店铺切换保留深色样式。
- **F2.5.w 产品详情页重排(2026-10-30)**:顶部:照片、品牌、列表名称、条码、类型 / 浓度 / 容量 / 性别标签、**补货铃铛**(Restocking / Not restocking,一点即切换,与列表同一开关)、Edit / Sync to Shopify / Full history。数字格:库存(在途)、零售、批发、FIFO 成本(经理)、销量(近 30 天与累计)。主栏:近 30 天销售(2026-11-01 起,原为 10 天)与进货(近 3 个月的显示,更早的收在 "N older purchases" 里展开;同一次进货拆到两家店的合并成一条),改为两行一条,不再截断(时间、单号、客户、店铺、数量 × 单价、金额与付款方式;日期、数量、剩余、供应商、单价)。侧栏:资料(系列、名称、香调家族与三层香调、描述可展开,2026-11-21 起灵感来源写在描述下方)、供应商与成本、多张照片。

### 模块 2.6 — 客户管理

入口：`/customers/`、`/customers/<id>/`、`/customers/<id>/edit/`、`/customers/delete/<pk>/`

- **F2.5.x 删除产品后不再出现在任何地方(2026-10-26)**:删除(归档)产品时它剩余的进货批次仍在库里,Dashboard 的库存值、资金占用、滞销品(Slow movers)直接按批次计算、没排除归档产品,所以已删除的 diffuser 还出现在 Slow movers。现在所有"当前库存"统计都排除已删除产品,只保留它们的销售记录。
- **F2.6.1** 客户档案字段：NIF（葡萄牙税号，9 位数字，唯一）、姓名、**客户类型**、邮箱、电话、**地址**、备注。
  - **F2.6.1.0 NIF 可选、电话必填(2026-10-25,迁移 0061)**:大部分客户没有有效 NIF,收银台以前只能编造占位号。现在 **NIF 可留空**(留空存 `NULL`,填了仍校验 9 位且唯一);**新建客户必须填电话**,且**同一号码不能建第二个客户**——比较时只看号码的后 9 位,`912 345 678`、`+351912345678`、`00351 912…` 视为同一个号码(编辑表单同样检查)。客户在下拉/标签里显示为「姓名 (NIF)」,没有 NIF 时显示「姓名 (电话)」。
  - **F2.6.1.3 新建客户对话框(2026-10-25)**:Sell、Customers、员工客户页**共用一个对话框**(`_add_customer_modal.html`,以前是三份各写各的)。顺序按柜台上真正问的:**姓名 → 电话(WhatsApp)→ 类型(Retail / Revenda 两个大按钮)→ NIF(可选)**,邮箱 / 地址 / 备注收进「Email, address, notes」折叠。手机上**全屏**,底部 Cancel + Save 大按钮;错误显示在顶部并标红对应输入框。在 Sell 新建后直接成为本单客户(并加载其上次售价),其他页面刷新列表。
  - **F2.6.1.4 电话 = WhatsApp(2026-10-25)**:客户电话不再是 `tel:` 拨号链接,而是打开 **WhatsApp**(`https://wa.me/<国家码+号码>`;没写国家码的 9 位号码按葡萄牙 `351` 处理)。客户列表(电脑行内、手机详情层底部绿色 WhatsApp 按钮)、客户详情、员工客户列表与订单页都一样。
  - **F2.6.1.1 客户类型（`Customer.kind`）**：`retail`（零售，默认）/ `revenda`（批发转售）。两者是不同的生意：Revenda 按批发价、按量拿货，并且是**未来批发目录唯一会给登录账号的客户类型**。
    - 这个区分原来靠往姓名里打「Revenda」，迁移 `0057_customer_kind` 据此回填（匹配词干 `revend`，同时覆盖 Revenda / REVENDA / revendedor），并在 migrate 时**逐条打印改动的姓名**供核对；**姓名一个字不改**，分类只由字段表达。
    - 姓名里没写 Revenda 的转售客户**一律保持 Retail**——按下单量猜会把真正的零售客户推到批发侧；由人在客户页逐个改。
    - **三个新增客户入口全部可选类型**：收银台（`outbound`）、客户页（经理）、客户页（员工）。收银台是绝大多数客户被创建的地方，那里问不到就等于填不上。
    - 新建客户默认 Retail。快速新增接口收到未知类型值时同样落 Retail。
  - **F2.6.1.2 地址（`Customer.address`）**：自由文本（多行），葡萄牙地址是整块写的（`Rua X, nº 12, 2º Esq / 2700-123 Amadora`），且 Revenda 的送货地址是要抄到单据上的，不用于检索。三个新增入口和编辑表单都能填，客户详情页与联系方式并列展示。空值存 `''` 而非 `NULL`。
- **F2.6.2** **客户列表页**（`customer_search_view`）：**表格**,不是卡片网格。一屏能看完整名单是这一页的全部目的,所以没有图表、没有头像、没有"资料是否完整"这类格子。统计压成**一条紧凑数据条**(显示数 / 近 60 天活跃 / 从未下单 / 未结欠款)。分页 40 条。
  - **列**：客户(姓名链接 + Revenda 标记 + NIF 小字) · 联系(电话 / 邮箱) · 订单数 · 最近下单(日期 + 活跃状态同列) · 累计消费 · 未结欠款(>0 标红) · 操作(Profile / New IOU)。活跃状态**并进"最近下单"列**,不单独占列。消费受 `show_sales_sensitive`、欠款与 NIF 受 `show_sensitive` 门控,**被隐藏时整列不渲染**,不留空列。
  - **F2.6.2.1 筛选**：搜索词(姓名 / NIF / 电话 / 邮箱) + **类型**(All / Retail / Revenda) + **状态**(All / Active 60天 / Quiet / No orders / Open balance)。三者互相保留并跟随分页。
    - **计数规则**:每一组计数都在**它自己那个筛选之前、其他筛选之后**统计。类型计数算的是"当前状态下各类型有多少",状态计数算的是"当前类型下各状态有多少"。反过来算的话,一点"Revenda"所有状态都会显示 0,那一排 chip 就成了死路。
  - **F2.6.2.2 排序**：`?sort=` + `?dir=`,**白名单**(`last` / `orders` / `spent` / `balance` / `name`),非白名单值回落到 `last` 而不是报错——order_by 直接吃 URL 参数是一道敞开的门。表头可点,点当前列切升降,点其他列用该列的默认方向(姓名升序,其余降序)。`nulls_last=True`,从未下单的客户不会浮到默认视图顶部。
  - **F2.6.2.3 手机(≤860px)——Orders 版式**:每客户**两行、整行可点**。第一行:头像 + 姓名 + Revenda 标记,右侧一个数字——**有欠款显示红色欠款额,否则显示累计消费**;第二行:电话 · 订单数 · 最近下单 · 状态。点行打开**全屏详情层**(电话可直拨、邮箱、地址、NIF、订单数、最近下单、消费、欠款;底部 Profile / Pedido(仅 Revenda)/ IOU),取代原来的 ⌄ 展开。Status 与 Sort 两组 chip 在手机上收进 "More filters"(正在使用时自动展开),宽屏不变。行内字号与 Orders 同一下限。
  - **F2.6.2.4 头像**：客户没有照片,所以用**首尾名首字母**生成(`Kapaika Perfumes` → KP;单个词取前两个字母,`Ravi` → RA,一个字母在 40 行里很难分辨)。底色从 6 种里按名字算出(`customer_avatar_tint`),**同一个客户永远同一个颜色**。
  - **F2.6.2.5 对比度**：颜色全部改用 `app.css` 的 `--app-*` token(此前页面自造了一套更浅的灰,次要文字太淡);字号收成三档(正文 / 次要 / 表头)。
  - **F2.6.2.6 Pedido 入口(为 Revenda 专页预留的接缝)**：Revenda 行多一个 **Pedido** 操作,打开 `/pedido/?customer=<id>` 并预填姓名 / 电话 / 地址。今天就有用,将来给 Revenda 开专门看货页时也从这个入口接进来。Retail 行不显示。
  - 列表统计仍走子查询——订单数、累计消费、AR 余额、近 60 天活跃判断。
  - **已移除**：活跃度环形图(Chart.js doughnut)。它画的三个数字上方的数据条已经写明,却要为此加载一个图表库。
- **F2.6.2.7 数据清理命令(dry-run 优先)**:
  - `clean_revenda_names`:把姓名里的 Revenda / revendedor(a) 等去掉,并报告该客户 `kind` 是否已是 Revenda;`--set-kind` 一并修正。**两种情况不改名**:名字就只是这个词(如占位用的 "Revenda"),或去掉后只剩 1 个字符——这名字是要印到单据上的。
  - `purge_customers_without_orders`:删除**既无订单、也无销售行**的客户。`Sale.customer`/`SaleOrder.customer` 是 SET_NULL,删了不会报错但会**悄悄把历史单据的客户抹空**,所以"有销售行"也算有历史;有 AR 发票的(`PROTECT`)列为保留而不是让它中途抛异常。dry-run 会**逐条列出**将删的名字,像占位的名字(Cliente / Tmp…)只提示不自动跳过;`--exclude-nif` 可指定保留。
- **F2.6.3** **客户详情页**（`customer_detail_view`）：
  - **F2.6.3.0 日期范围筛选**：页头提供预设（All time=整体 / This month / This year）+ 自定义起止日期；默认 `整体（all）`。该筛选**统一作用于**汇总 KPI、可视化图表、Top Products 与订单时间线（`created_at__date` 落入区间），后端用 `preset` 或 `start_date`/`end_date`（`parse_date`）解析为有效区间，并回传 `range_key`/`range_label`/`range_active` 与有效起止日期用于回填输入与高亮预设。AR 概览不随区间变化（反映当前未结清状态）。
  - 按月/按日分组展示该客户订单历史（受日期区间约束），含每日/每月小计（金额、数量、利润）与支付方式分布。**时间线优化**：①月份块改为可折叠 `<details>`，**默认折叠**（仅显示月度小计），点击展开当月按日/按单明细；②时间线标题旁展示**区间汇总头**（区间标签 · 订单数 · 件数 · 金额[敏感]）。
  - 汇总指标：累计消费、累计商品数、累计订单数、累计利润（仅超级管理员可见）、最大单笔订单金额、平均订单金额、最近下单时间。
  - **采购节奏 KPI**（始终展示）：Customer Since（首单年月）、Avg Days Between Orders（相邻订单平均间隔天数）、Orders / Month（按首末单跨月数估算的月均下单频次）。
  - **可视化区块**（仅经理及以上 / `has_sales_sensitive_access`，且有数据时）：①**Monthly Spend** 月度消费柱状图（Chart.js bar，数据 `spend_trend`，按月升序）；②**Payment Mix** 支付方式占比环形图（Chart.js doughnut，数据 `payment_mix`，按方式汇总金额与百分比）。
  - **Top Products**（始终展示，有数据时）：该客户购买最多的产品列表（按消费额排序，无销售敏感权限时按件数排序），含缩略图、单位数、消费额（敏感）与相对条形，链接到产品详情。
  - **AR 概览**：该客户名下应收发票汇总（应收总额、已付总额、欠款余额）、按状态（未付/部分/已付）分类统计、逾期发票数；仅经理及以上且存在未结清欠款时展示 AR 区块。
- **F2.6.4** **客户编辑/删除**：编辑表单与新建一致；删除前应校验关联数据（如 AR 发票为 `PROTECT` 外键，存在未删除发票时无法删除客户，由数据库约束保证）。
- **F2.6.5** **快捷新建/查询 API**：
  - `check_customer`：按 NIF/姓名模糊查询，用于 POS 页快速识别已存在客户。
  - `add_customer`（POST）：内联新建客户，校验 NIF 必须为 9 位数字、不可与现有客户重复。
  - `customers_autocomplete`：客户姓名/NIF 自动补全（最多 10 条）。

---

### 模块 2.7 — 供应商管理

入口：`/suppliers/`、`/suppliers/new/`、`/suppliers/<id>/`、`/suppliers/<id>/edit/`、`/suppliers/<id>/delete/`（均要求经理及以上）

- **F2.7.1** 供应商档案字段：名称、**联系人**、WhatsApp 电话、**邮箱**、**网站**、**税号/NIF**、国家、地址、供应品类（多对多关联 `Category`）。
- **F2.7.2 供应商列表按国家分组**：列表按国家分组展示（未填国家的组排在最后），并提供"国家"下拉筛选（含"No country"选项）+ 关键字搜索。
- **F2.7.3** **供应商详情页**展示：
  - **联系区**：联系人/电话（带 `wa.me` WhatsApp 一键聊天）/邮箱（mailto）/网站/税号/国家/地址。
  - **记分卡（Scorecard，全周期，不受历史筛选影响）**：终身采购额、本年/本月采购额、平均订单金额、订单数与月均下单频率、**平均交货周期**（下单 `created_at` → 收货 `received_at`，仅统计有 `received_at` 的 received 订单）、供应 SKU 数、终身件数、按采购额排序的 **Top 5 产品**。
  - 已关联的进货订单 + 散单采购历史（按关键字/日期筛选，**分页**，每页 20 条）。
  - （已移除）"Missing Supplier Links"散单归集功能——历史早期未关联供应商时的临时工具，现已无需，不再提供。

---

### 模块 2.8 — 订单（Orders:Sales | Purchases | Analysis）

入口:`/sales-records/`(侧栏顶部 **Orders**)。员工仍是自己的单日页(`_employee_sales_day_view`,不变);经理页由 `views.record_view` 转交 **`stock/orders_views.py::orders_page`**(2026-10-16 改版,从 `views.py` 移出约 500 行)。

**页面从上到下只有五层**:标题与当前店铺(+ Export PDF)→ 视图切换 → 一条查询栏 → 一条汇总 → 记录。

- **F2.8.0 三个视图,共用一个日期范围**:**Sales**(默认)· **Purchases** · **Analysis**。切换视图保留日期;搜索在 Sales / Purchases 间保留,Analysis 不带搜索。
- **F2.8.1 默认范围 = 近 7 天(含今天)**。快捷:Today / 7 days / 30 days(2026-11-02 加,含今天共 30 天)/ This month。范围颠倒会自动调正。
- **F2.8.2 列表 / 日历是明确的切换**(Sales 内 "Show as: List | Calendar")。以前由"网址有没有日期"决定布局,默认页和点 This month 会落在两种布局。日历格只放日期与一个主要指标(当天金额),**点一天 = 打开那天的列表**。
- **F2.8.3 一条查询栏**:一个搜索框 + 日期;低频条件(付款方式、最近用过的日期范围)收在 "More filters" 里;生效条件显示为可逐项 × 清除的 chip。
- **F2.8.3c 进货记录的付款状态(2026-11-27)**:录入日期以前被写成 "paid"(行内 "paid 3 Aug"、详情 "Paid 日期"、查询栏 "Paid"),先赊账的单因此在录入那天就显示已付,点进去才看到还没付。现在录入日期一律叫 **Ordered**(查询栏 "Date: Received | Ordered",旧链接 `?pdate=paid` 照样可用;行内 "ordered 3 Aug";详情 "Ordered")。真实付款状态只给 Admin 看(选 All stores 或单个店都看得到),来自 Finance 的付款记录:行上标签 "Paid 26 Nov"(最后一次付款日)、"Unpaid · due 27 Dec"、"Part paid · due 27 Dec" 或 "Overdue 17 Nov";没付清的整行淡红底;详情里 Paid 后写最后付款日。供应商名字太长时截断名字,标签不截。`payables_from` 之前的旧单没有付款记录,不显示状态。查询栏 **Payment: All | Unpaid**(`?pay=unpaid`):不管日期范围,列出所有还欠钱的进货单(含在途),按到期日排,分组标题写 "Due 日期",顶部数字换成 "Owing" 总额;导出 PDF 跟着这个过滤(抬头写 "All dates" 和 "Unpaid - soonest due first",文件名 `Inbound_unpaid.pdf`)。**选单个店时**(2026-11-27):标签、淡红底、到期日和 Unpaid 过滤都和整单一样(付款按各店收货成本的比例分摊,所以每家店的状态相同);Paid / Owing、顶部 Owing 总额、导出 PDF 和单张进货 PDF 的付款部分都按本店份额(本店收货成本 × 已付比例),和列表里本店的 Cost 对得上;只有别家店货的单不出现。Unpaid 模式下每行写收货日(在途的写下单日),因为分组标题已经是到期日。导出 PDF 的日期说明 "By day paid" 改为 "By day ordered"。
- **F2.8.3b 进货按哪天算(2026-11-02)**:Purchases 查询栏 "Date: Received | Paid"(`?pdate=paid`)。默认 **Received**:一张进货单算在货到的那天(它的批次日期,和 Today 页的入库一致),行内小字写付款日("paid 3 Aug")。**Paid**:按下单/付款日,还没到货的单子也列出并标 "On the way"(件数和金额来自待收货明细;在某一家店里时只算已分给这家店的部分),行内小字写到货日。详情里同时列出 Paid 和 Received 两个日期。直接入库两种方式相同。
- **F2.8.3a 渠道(2026-11-02)**:Sales 查询栏多一组 "Channel: All | Retail | Revenda"(`?ch=`,按订单客户的类型,无客户算 Retail),列表、汇总数字、日历和 Export PDF 都跟着它。选 All 时批发单在客户名后标 "Revenda",订单详情标题也标。Today 页的批发单同样标 "Revenda"。
- **F2.8.4 搜索返回完整订单**:可搜订单号(`#123` 或 `123`)、客户(姓名 / NIF / 电话)、商品(名称 / 品牌 / 型号 / 条码)。**修正了一个数据错误**:以前先筛销售行再拼订单,一单 A €10 + B €20 搜 A 时列表显示 €10、打印 €30;现在订单要么命中要么不命中,金额永远是整单,命中的商品在行内与详情里标出。订单号若在当前范围之外,提示它在哪天并给出直达链接。
- **F2.8.5 汇总 = 指标卡 + 付款色条**:销售额(深色主卡,附日期范围)、订单数、件数、客单价、(超管)Gross profit(附占销售额百分比);下方一条按比例分段的付款色条,图例给出 Cash / Card / MBWay 各收多少与占比。**手机上**订单数和件数并入主卡小字,只留客单价、毛利两张小卡,保证第一屏能看到订单。**付款统计与 Today 同口径**(`order_tender_amounts`,按订单级 `SaleOrderPayment` 拆分,一行刷卡+现金会分开计),两页可对账。
- **F2.8.6 记录列表**:按时间倒序,日期只作分组标题(带当天完整合计,跨页也正确)。
  - **电脑**:紧凑表格 — 时间、订单号、客户、(All stores 时)店铺、件数、金额、付款摘要、Print。
  - **手机**:每单两行 — 订单号·时间·金额 / 客户·件数·付款;点整行打开详情。
  - **分页**:每页 40 单,"Load N more · M left" 追加(`?fragment=rows` 只返回行),分组标题不重复。
- **F2.8.7 订单详情层**:一个共享的 Bootstrap 对话框(`modal-fullscreen-sm-down`)——**手机全屏**、电脑居中;内容来自每行自带的 `<template>`,所以页面本身不跳转,关闭后停在原位置。底部操作:Print、(超管)Correct。
- **F2.8.8 Purchases 视图**:进货单与直接采购,同样的行 / 详情层 / 搜索(供应商、发票号、商品)。**明确标注"库存各店共享,采购不分店铺"**——销售按店铺过滤、采购不按,以前没有说明,容易把采购额当成本店支出。
- **F2.8.9 Analysis 视图**:按日的销售 / 采购 /(超管)毛利图、付款占比(同 Tender 口径)、Top Products、年度对比(Sales by Month + 月度表 + 年份翻页,月份点开该月日历)。Chart.js 只在此视图加载。
- **F2.8.10 利润统一叫 Gross profit**:定义为销售额减去所售商品的 FIFO 成本。以前同一个数在年度视图叫 "Gross Profit"、在区间汇总叫 "Net Profit";"Daily Money Flow" 也改名为 "Sales by day"(它不是现金收支)。**利润仅超级管理员可见**(`show_profit`)。
- **F2.8.11 旧链接照常可用**:`?start_date&end_date` → 该范围列表;`?month=YYYY-MM` → 该月日历;`?view=year` → Analysis;`?product_q=` → 当作搜索框。`/sales-trend/` 仍 302 到本页。
- **F2.8.12 Export PDF = 销售报表**(`orders_views.export_report` → `services/sales_report_pdf.py`,英文,内部用):**与页面完全同一数据**——同一店铺范围、日期、搜索、付款筛选,链接自动带上。版面:店铺页眉 → 指标卡 → 付款占比表 → 按日汇总表(含 Cash/Card/MB WAY 列与合计行)→ 订单清单(每单一行,商品以小字列在客户名下、同一格内,翻页不会把一单拆开)。**修掉旧报表的错误**:不按店铺过滤(与页面对不上)、"Avg Ticket" 实为销售额 ÷ 件数(现为 ÷ 订单数)、按行日期分组(修正过的订单跑到别的日子)、付款按行统计(现与 Today 同口径)、标题里的 emoji 印成方块、每天强制分页、每单一个带网格的小表。未选日期时默认近 7 天,不再返回内容为 "No date selected" 的假 PDF。

---

### 模块 2.9 — 历史订单修正与审计中心

入口：`/sale-orders/manage/`（仅 Admin）、`/sale-orders/manage/new/`、`/sale-orders/manage/<id>/edit/`，核心实现 `services/order_corrections.py` + `views.py` 的修正相关视图

- **F2.9.1** **修正中心列表**（`sale_order_correction_center_view`，仅超级管理员）：支持搜索历史订单、分页浏览，并展示最近的修改日志（`recent_logs`）。历史订单列表**按日期分组展示**（`order_date_groups`：对当前页订单按 `created_at` 本地日期分组，最新在前，每组头显示日期 + 当日订单数/金额小计；行内仅显示时间 `H:i`）。列表按**活动店铺过滤**，选择 **All stores** 时新增 **Store 列**（每单所属店铺）。
  - **F2.9.1b 版式(2026-10-24,照 Orders 版式)**:页头只留标题、Admin only 标签、当前店铺、"Add missing order";一条查询栏(搜索 + 起止日期 + Apply/Clear)。电脑端每单一行紧凑行(时间 · 单号 · 客户[备注小字] · All stores 时的店铺 · 件数 · 金额),右侧窄列 Print;**手机端每单两行**(单号 · 时间 · 金额 / 客户 · 件数 · 店铺),**整行直接进入修正表单**(老板选择:不经过详情层),Print 在表单页顶部。日期分组标题给出**全天**合计——以前只合计当前页,一天跨两页时两页显示不同的部分数。修正记录在宽屏是右侧栏,手机上收成可展开的 "Recent corrections"。去掉卡片里的 Bootstrap `.row`——它的负外边距让整页在手机上横向溢出。
- **F2.9.2** **创建/编辑订单**（`_sale_order_correction_view` 共享逻辑）：
  - **与 POS 出货一致的购物车式编辑**（替代旧的行项目 formset）：产品自动补全搜索 → 行项目弹窗（数量、零售/批发价切换、每行 € 折扣、每行支付方式或行内拆分多方式），加入购物车后序列化为 `items_json=[{product_id, qty, price(折后), discount, payment}]` + `payments_json=[{method, amount}]`（按方式汇总）；编辑态把现有行项目预载入购物车（`initial_cart` 经 `json_script`）。订单头仍为客户、下单时间（可回填历史时间）、备注、修改原因。**拆分支付重载还原**：由于 `Sale.payment_method` 仅存主方式、拆分权威记录在订单级 `SaleOrderPayment`，`_build_correction_cart` 从 `SaleOrderPayment` 池按行贪心分摊重建各行 `isSplit`/`paymentSplit`，使拆分订单（如某行刷卡+现金）重开时完整还原、再次保存不丢失（此前重载会塌缩为单一方式）。
  - 后端 `_parse_correction_cart` 复用 POS 出货同一契约：校验行项目、按方式汇总支付、要求支付总额等于订单折后总额；`save_sale_order_correction` 在单个 `transaction.atomic()` 内重建 `Sale` 行 + `SaleOrderPayment`（订单级支付权威记录，与 POS 出货一致），`Sale.payment_method` 取该行主方式。
  - 保存前对该订单当前状态做快照（`snapshot_sale_order`，含 `payments`），保存后对比生成 `before_data`/`after_data`。
  - **库存联动 / 完整回滚**：编辑保存时先"归还"旧行项目对应的 FIFO 批次库存（`_restore_current_stock`），删除全部旧 `Sale` 与旧 `SaleOrderPayment`，再按新行项目重新"消耗"库存（`_consume_current_stock`）并重建。**因此移除某个产品行会真正回滚：其库存归还、销售记录删除**（修复了旧 formset 隐藏 `DELETE` 字段失效、删除行不生效的缺陷）。
  - 操作记录写入 `SaleOrderChangeLog`（含操作人 `changed_by`、操作类型 create/update/delete、修改原因 `reason`、变更前后 JSON 快照、时间戳）。
  - **手机版式**（≤760px，2026-10-24）：每个行项目两行——商品名（最多两行）+ 小计 / `数量 × 单价`、折扣、支付方式 + 删除 ×；**点整行打开编辑弹窗**（手机上不显示 Edit 按钮）。商品搜索结果标题最多两行，相近商品能分清。「总额 + Save + Cancel」固定在底部标签栏上方；**Delete entire order 单独放在最下方**、与 Save 分开。电脑端不变。
- **F2.9.3** **删除订单修正**（`delete_sale_order_correction`）：删除订单前归还其全部行项目对应的库存批次，并记录一条 `action='delete'` 的变更日志。
- **F2.9.4** 所有修正操作仅限超级管理员（Admin）执行（`@admin_required` 或等价校验）。
- **F2.9.5 修正时改店铺**：管理员在订单修正表单可选择本单归属店铺（仅活跃店铺），用于修复下错店铺的订单；保存后订单与其全部明细行改到所选店铺，审计日志记录 旧→新 店铺。库存不受影响，不涉及应收(AR)。
- **F2.9.6 补录订单可不影响库存**：新增历史订单时可取消「Affects inventory」，该单只记销售额/支付、不扣库存（用于货已出、库存已对账的遗漏订单），利润按销售额 50% 估算，且不参与 FIFO 成本；默认勾选＝正常扣库存。
- **F2.9.7 审计(Settings → Audit,2026-10-28,仅超管)**:`/settings/audit/` 进入后分 6 个页面,顶部下划线标签切换(手机可横向滑动),各页有搜索与时间段 7 / 30(默认)/ 90 天 / All,每页 50 条,按天分组。服务 `services/audit.py`。
  - **Orders**(`audit_orders`):`SaleOrderChangeLog` 补录 / 修改 / 删除,谁、原因、金额前后;修改时逐行列出 `数量 a → b`、`价格 a → b`、新增 `+`、删除 `−`,以及客户、店铺变更(超过 3 行折叠)。
  - **Stock**(`audit_stock`):`StockAdjustmentLog` 手动改库存,旧数 → 新数、±差(红减绿增)、整品 / 单批次、谁、EAN。
  - **Deliveries**(`audit_deliveries`):已收货入库单,供应商、发票、件数、金额、从下单到收货用了几天。
  - **Admin edits**(`audit_admin`):Django 后台自带的操作历史 `LogEntry`(/admin/ 里谁新增 / 修改 / 删除了什么,修改了哪些字段),可点回后台对应记录。
  - **Accounts**(`audit_accounts`):所有账号的角色、所属店铺、最后登录时间(从未登录也标出)、停用状态;下方**失败登录**:按尝试的用户名合并计次(`user_login_failed` 信号记录)。
  - **Errors**(`audit_errors`):`ErrorLog`(迁移 0065)。`settings.LOGGING` 把服务器 500 崩溃(含 traceback、页面、用户)、`django.security` 警告(过期表单、未知域名)和 `stock.*` 自身的警告 / 错误同时写入 stderr(PythonAnywhere 错误日志)和数据库(`stock/system_log.py`)。同一问题(同一异常同一行,或同一警告文本)只占一行,累计次数与首次 / 最近时间;90 天未再出现的自动清理。Open / Resolved / All 筛选,**Mark resolved** 后隐藏,再次发生自动重新打开;标签上红色数字为未解决的错误数。404 等 4xx 不记录。写日志本身失败绝不影响请求。
  - **未记录**:正常收银与入库由谁操作(`SaleOrder`、`InboundOrder` 没有用户字段)、取消待收货单、回滚已收货单。

---

### 模块 2.10 — 每日销售汇总（Daily Summary）

核心实现 `services/summaries.py` + `signals.py`，无独立页面入口（供仪表盘/报表/Admin 使用）

- **F2.10.1** `DailySalesSummary` 表按日期（唯一）预计算 `total_sales`、`total_profit`、`total_items_sold`。
- **F2.10.2** `recalc_summary_for_date(date)`：对指定日期做 FIFO 重放（replay）以重新计算该日的销售额/利润/销量。
- **F2.10.3** **自动重算触发**：`Sale` 模型的 `pre_save`/`post_save`/`post_delete` 信号会调度 `schedule_summary_recalc()`，通过 `transaction.on_commit` 在事务提交后异步重算受影响日期的汇总（创建/修改销售记录会同时影响修改前与修改后两个日期）。
- **F2.10.4** `rebuild_all_daily_summaries()`：全量重建所有历史日期的汇总，供数据修复/初始化使用；Django Admin 中 `DailySalesSummaryAdmin` 提供"重建所选汇总"批量操作。

---

### 模块 2.11 — 应收账款（Accounts Receivable, AR）

入口：`/ar/`、`/ar/new/`、`/ar/<id>/`、`/ar/<id>/add-payment/`、`/ar/<id>/add-items/`

- 创建发票（`ar_new_view`）、登记收款（`ar_add_payment_view`）、追加明细（`ar_add_items_view`）要求经理及以上（`@manager_required`）。
- **发票列表/详情页（`ar_list_view`/`ar_detail_view`）仅要求登录（`@login_required`，任意已登录角色可访问）**：页面内全部 € 金额字段均通过模板 `{% if show_sensitive %}` 条件对非经理角色隐藏，不构成敏感数据泄露。该权限设置为代码审查后确认维持现状的设计决策（见 STATUS.md 近期变更记录），非待修复项。

- **F2.11.1** **创建发票**（`ar_new_view`）：选择客户，填写到期日（可选）、备注，从表单提交的明细列表（商品名/数量/单价）创建 `ARInvoice` 及其 `ARItem` 列表；`total_amount` 按各行 `line_total` 之和自动计算；初始状态 `unpaid`。
- **F2.11.2** **发票列表**（`ar_list_view`）：
  - 支持按客户/关键字搜索、按状态（unpaid/partial/paid）筛选、按日期/到期日/金额排序。
  - 列表汇总指标：应收总额、已收总额、未结余额合计。
  - 标记逾期发票（`due_date` 已过且余额 > 0）。
- **F2.11.3** **发票详情**（`ar_detail_view`）：展示发票全部行项目、收款记录（`ARPayment`）历史、当前余额（`balance = total_amount - amount_paid`）。
- **F2.11.4** **登记收款**（`ar_add_payment_view`）：录入一笔 `ARPayment`（金额、支付方式、备注），累加 `amount_paid`；根据 `amount_paid` 与 `total_amount` 的关系自动更新发票状态：
  - `amount_paid == 0` → `unpaid`
  - `0 < amount_paid < total_amount` → `partial`
  - `amount_paid >= total_amount` → `paid`
- **F2.11.5** **追加明细**（`ar_add_items_view`）：向已有发票追加新的 `ARItem` 行项目，重新计算 `total_amount` 并按 F2.11.4 规则刷新状态。

---

### 模块 2.12 — 进货订单 / 散单编辑

入口：`/inbound-records/<order_id>/edit/`（`inbound_order_edit_view`）、`/direct-purchases/<purchase_id>/edit/`（`direct_purchase_edit_view`），均要求经理及以上

- **F2.12.1** **进货订单编辑**：编辑 `InboundOrder`（供应商、发票号、发票日期、备注）及其下属 `Purchase` 行项目（数量、进价）；使用 formset 校验——**不允许将某行数量降低到低于该批次已售出的数量**（即 `quantity - remaining` 已售出部分不可超过新的 `quantity`）。
- **F2.12.2** 保存后按行项目重新计算 `InboundOrder.total_amount`。
- **F2.12.3** **散单编辑**（`DirectPurchaseEditForm`）：编辑单条未关联进货订单的 `Purchase` 记录（供应商、数量、进价等），同样受"不可低于已售数量"约束。

---

### 模块 2.13 — 团队（员工）管理

入口：`/team/`、`/team/new/`、`/team/<id>/edit/`、`/team/<id>/toggle-active/`、`/team/<id>/delete/`，均要求 **Admin**

- **F2.13.1** **员工列表**（`employee_list_view`）：列出所有非超级管理员账号，支持按用户名/姓/名/邮箱搜索；展示角色标签（`is_staff` → "Manager"，否则 "Employee"）、最近一次打卡时间、当前是否正在打卡中（open shift）。
- **F2.13.2** 列表顶部汇总：活跃账号数、经理数、当前打卡中人数。
- **F2.13.3** **创建/编辑员工账号**（`EmployeeAccountForm`）：用户名、姓名、邮箱、角色（employee/manager，决定 `is_staff`）、是否激活、密码（创建时必填，编辑时可选修改）。
- **F2.13.4** **启用/停用账号**（`employee_toggle_active_view`，POST）：切换 `is_active`，不删除账号数据。
- **F2.13.5** **删除员工账号**（`employee_delete_view`，POST）：物理删除用户记录（不可删除超级管理员）。

---

### 模块 2.14 — 考勤管理（Attendance）

入口：`/attendance/`，核心实现 `views.py::attendance_view`

- **F2.14.1** **个人打卡**：当前登录用户可"打卡上班"（创建 `AttendanceRecord`，`clock_in_at=now`）与"打卡下班"（更新当前未结束记录的 `clock_out_at=now`）；同一时刻每个用户最多有一条"未结束"（`clock_out_at=null`）记录。
- **F2.14.2** **个人记录视图**：按月展示当前用户的考勤记录列表，每条记录展示上班/下班时间、工作时长（`worked_duration`，下班前以"当前时间"实时计算）、备注。
- **F2.14.3** 提供 `format_duration_hours` 将时长格式化为"X小时Y分钟"等可读格式；`append_attendance_note` 支持为记录追加备注文本。
- **F2.14.4** **团队视图**（经理及以上）：展示团队所有成员的考勤汇总——每人本月打卡次数（`shift_count`）、累计工时（`total_duration`）、当前是否处于打卡中状态（`open_shift`）。

---

### 模块 2.15 — 产品目录（对客展示，Catalog）

入口：`/catalog/`、`/catalog/export-excel/`，核心实现 `views.py::catalog_view` + `export_catalog_excel`

- **F2.15.1** 按品牌 → 型号（系列）分组展示在售产品，每个产品展示图片、名称、规格/颜色变体、零售价。
- **F2.15.2** **库存可用性徽章**：
  - 库存 ≥ 4 → "Available now"（有货）
  - 0 < 库存 < 4 → "Low stock"（库存紧张）
  - 库存 = 0 → "Currently unavailable"（无货）
- **F2.15.3** **热销榜**：按累计销量 Top 5 的产品单独展示（hot products）。
- **F2.15.4** 该页面面向客户展示，**不暴露成本/进价/利润等敏感信息**，仅展示零售价与库存可用性徽章（非精确数字，按区间分级）。
- **F2.15.5** **导出 Excel**（`export_catalog_excel`，经理及以上）：将当前目录数据导出为 Excel 文件，便于线下分享/打印。

---

### 模块 2.16 — 打印设置 / 小票打印

入口：`/print-profile/`（`print_profile_edit_view`），订单详情页 `/sale-orders/<order_id>/?print=1&layout=a4|pos`

- **F2.16.1** `PrintProfile` 为单例配置（`get_solo()`，固定 `pk=1`），字段：店铺名称、NIF 税号、电话、地址、邮箱、小票页脚备注语；经理及以上可编辑。
- **F2.16.2** **订单详情页打印模式**：
  - `print=1&layout=a4`：A4 纸张排版的订单/收据。
  - `print=1&layout=pos`：小票打印机宽度排版的收据。
  - 打印页展示店铺信息（来自 `PrintProfile`）、订单行项目、合计、支付方式分布。
- **F2.16.3** **金额展示权限**：`show_receipt_amounts` 基于 `has_order_reconciliation_access()`（任意登录用户），即所有登录用户打印的小票上都会显示金额（与"敏感成本数据"不同，金额本身不算敏感）。
- **F2.16.4** 任意已登录用户可打印收据（`can_print_receipt = request.user.is_authenticated`）。

---

### 模块 2.17 — 订单详情页

> **2026-10-16:Print A4 改为 PDF 收据**(`sale_order_receipt_pdf`,`/sale-orders/<id>/receipt.pdf`,在浏览器内打开),版式与 Pedido 同一套(`services/doc_pdf.py`),**欧洲葡萄牙语**:RECIBO、N.º、Data、Loja;Cliente / Telefone / NIF(**仅当 NIF 校验位通过才印**,`000000001`、`123123123` 这类收银台占位号不印);商品表 Produto / EAN / Qtd. / Preço unit. / Total;合计区列出 Artigos、各付款方式(Pago em Numerário / Cartão / Pago por MB WAY,**按订单级付款拆分**,与 Today 一致)和 TOTAL;页脚是 Print Header 的 footer note。权限沿用详情页:员工只能打开本店订单。旧的 `?print=1&layout=a4` 链接自动跳到 PDF;**POS 48mm 小票仍是 HTML 不变**;屏幕上的订单详情 HTML 也保留。

入口：`/sale-orders/<order_id>/`（`sale_order_detail_view`）

- **F2.17.1** 展示订单全部行项目（商品图片、展示名、数量、单价、小计）、订单总数量、订单总金额、按支付方式的金额分布。
- **F2.17.2** 提供两种打印链接（A4 / POS 小票，见模块 2.16）。
- **F2.17.3** 仅超级管理员可见"管理员修正"入口链接（`can_admin_correct`），跳转至模块 2.9 的修正编辑页。
- **F2.17.4** 敏感数据（成本、利润）按角色显隐，与产品列表/详情一致的权限规则。

---

### 模块 2.18 — 数据导出

| 导出项 | 入口 | 权限 | 格式/技术 |
|---|---|---|---|
| 产品列表导出 | `/products/export-excel/` | 经理及以上 | Excel（openpyxl） |
| Shopify 库存导出 | `/products/export-shopify-csv/` | 经理及以上 | CSV（Shopify 库存更新格式） |
| 销售/进货报表导出 | `/export-sales-purchases-pdf/` | 经理及以上 | PDF（reportlab） |
| 产品目录导出 | `/catalog/export-excel/` | 经理及以上 | Excel（openpyxl） |

- **F2.18.1** 各导出功能均基于当前页面的筛选条件（关键字/日期范围/分类等）生成对应数据集。
- **F2.18.2** 导出文件直接以 HTTP 响应下载，不在服务器持久化存储（不应在仓库中残留临时导出文件，如已发现的 `tmp_product_export.xlsx` 应被清理并加入 `.gitignore`，目前已通过 `tmp_*.xlsx` 规则覆盖）。
- **F2.18.3 Shopify CSV 导出图片用 Cloudinary URL**：Shopify 库存 CSV 的 `Product image URL`/`Variant image URL` 两列输出公开的 Cloudinary 交付 URL（`c_pad,b_white,w_1600,h_1600,q_auto/<条码>.jpg`），供 Shopify 导入时直接抓取，每个产品呈现统一的 1:1 白底方图。此前两列输出的是 `request.build_absolute_uri` 的本机局域网地址，Shopify 服务器无法访问，实为死链接。无图片的产品两列留空；未配置 Cloudinary 时回退到本机绝对 URL。

---

### 模块 2.19 — 多店铺（Multi-store）

- **F2.19.1 共享 vs 按店铺**：**库存按店铺分开（2026-11-01 起，见 F2.19.9）**；入库单、供应商、产品档案共享；**销售、AR、员工与相关报表按店铺区分**。客户档案全局共享（NIF 全局唯一），"本店客户"由销售归属派生。
- **F2.19.2 数据模型**：`Store`（name/code/is_active/is_default）、`StoreProfile`（用户 home store）。`SaleOrder`/`Sale`/`ARInvoice` 带 `store` 外键。数据迁移播种默认店铺并回填全部历史数据 + 为已有用户建 profile。
- **F2.19.3 活动店铺与权限**：员工**锁定**在其 home store（不可切换）；经理/管理员可在侧栏切换任意在营店铺或 **All stores**（跨店聚合），未选择时默认 All stores。切换写入会话（`set_active_store`，`stores/switch/`）。
- **F2.19.4 落账**：出货（`outbound_view`）、订单修正（`save_sale_order_correction`）、AR 新建按**当前活动店铺**写入 `store`（订单修正在编辑既有订单时保留其原店铺）；All stores 下回退到操作者 home store 或默认店。
- **F2.19.5 读侧过滤**：销售记录页销售侧、AR 列表、员工列表按活动店铺过滤（All stores 显示全部）；新建员工自动分配到当前店铺的 `StoreProfile`。
- **F2.19.5.1 店铺管理页**（Admin，`/stores/`）：列表展示各店铺（名称/代码/启用状态/默认标记/员工数/订单数），支持**新增、编辑**（名称、代码、启用、设为默认）与**删除**（仅当店铺无销售/发票/员工且非默认时可删）。始终保证有且仅有一个默认店铺（设为默认时自动取消其它、无默认时回落到当前店铺）。侧栏 Admin 分组新增 **Stores** 入口。店铺亦可在 Django Admin 管理。
- **F2.19.6 全量按店铺过滤**：以下页面均按活动店铺过滤（All stores 显示合计）——**仪表盘**（销售 KPI、支付占比、当日订单、月度图表、MoM 对比；库存/采购保持全店共享）、**销售趋势**、**订单修正中心**列表、**客户详情**（该客户订单与 AR）、**客户列表**（统计与"本店客户"）、**考勤**团队区。
- **F2.19.7 打印小票抬头按店铺**：每个店铺有独立的打印抬头（`PrintProfile.store`，店名/NIF/电话/地址/邮箱/页脚）。小票按**订单所属店铺**渲染抬头；抬头设置页编辑**当前活动店铺**的抬头（All stores 时编辑默认店铺，页面标注所编辑店铺）。数据迁移把原单例抬头挂到默认店铺，并为其余店铺各建一份（从默认抬头 + 店名播种）。
- **F2.19.9 店铺分开计算库存（2026-11-01）**：两家店楼上楼下，各自有库存，也能看到对方的库存。
  - **每批货属于一家店**（`Purchase.store`）。收银、改单按订单所在店先进先出扣库存；退货 / 删单把货加回卖出那家店。
  - **进货必须先分配**：没有供应商的直接入库，在购物车每行填各店数量（两家店时填一家，另一家自动补齐）；有供应商的暂定单，确认收货前在弹窗里每行分配，没分完拒绝收货（填过的数量会保存）。"Put everything in <店名>" 一键把所有行放进一家店。收货时每家店各建一批。
  - **本店不够直接卖，自动调货记账**：缺的件数从另一家店自动调过来（不动对方的样品），记一笔调货，欠款 = 进货成本 + 每件固定加价（Fees 页面设置，默认 €3；每笔调货保存当时的加价）。收银台显示"Here 5 (1 sample) · Khan Perfume 4 (1 sample)"。
  - **样品**（2026-11-26 起改为直接卖、只做标记，见 F2.4.10）：两家店每款各有 1 瓶开封样品（分装从样品里倒）。只要这家店有这款，就算有 1 瓶样品，所以正价能卖 = 本店库存 − 1。样品只能在实体店的 Sell 页面卖：价格选项选 "Sample"，数量固定 1，价格每次手填，记 `Sale.is_sample`；两家都只剩样品时正价卖会被拒绝，提示按样品卖。网店（Shopify）的库存规则不变：两店合计，有分装的 100ml 款显示合计 − 2。
  - **Sell 弹窗的数量上限（2026-11-02 修正）**：数量按钮的上限跟着价格类型——Sample 只能选 1；正价 = 可正价卖的件数（各店库存减各自的样品）减去购物车里已有的。两家店都只剩样品时正价一个数量都不能选（以前这时 1–5 和 + 全都能点）。
  - **两店往来页面**（侧栏 Purchasing → Transfers，经理）：顶部"X 欠 Y €金额"和结账（金额、日期）；新调拨（扫码、数量、方向、备注，可勾 "No charge (stock count)"）；调货与结账记录（期初那条只显示前 3 款，其余折叠）。
  - **撤销与免账**（2026-11-01）：手动调货、盘点调货、期初分货可 **Undo**——货从调入店退回调出店（先退这次调过去的那几批，不够再退调入店最新的批次），记录删除，欠款随之消失；调入店已经卖掉一部分、剩下的不够时整笔拒绝，提示用新调拨退回剩下的。收银自动调货的货已经卖出，不能退，只能 **Waive**：这笔调货欠款清零、标 "Waived"。结账记录可 **Delete**（欠款恢复）。每个操作先弹确认。
  - **产品编辑页免费调货**（经理）："Move between shops" 卡片显示两店数量，选方向和数量后 "Move, no charge"，记一笔 "Stock count" 调货（不记欠款、不算单店利润），完成后回到编辑页。用于库存还没点清楚的这段时间。
  - **显示**：产品列表的库存列（2026-11-02 重做）——在某一家店里：彩色数字是**本店**件数（颜色按本店：充足 / 偏少 / 无货），下面灰色小字是另一家（"Khan 3"）；选"全部店铺"：彩色数字是两店合计，下面写各店件数（电脑 "Khan 3 · Scentory 5"，手机为省位置写 "K 3 · S 5"）。在某一家店里时，库存筛选（In stock / Low / Out of stock）、"in stock" 计数和按库存排序也按本店件数；全部店铺时按合计；导出仍按合计。在途只显示 "🚚+6"。产品侧栏、详情页显示 "Khan 3 · Scentory 2"；编辑页的批次标出所属店；看板选了一家店时库存部分只算这家店；修正库存（`api_adjust_total_stock`）改的是当前店铺的库存。
  - **进货记录按"一次进货"显示**：一行收货按店存成几批、调货又会拆批，但在 Orders → Purchases、供应商页、产品详情页里，同一进货单（直接入库则同一时刻）同一款、同一成本合并成一行，显示总数和各店数量（"×8 · Khan 4 · Scentory 4"）。各店数量是**收货时分给这家店的数量**（`Purchase.received_store`，调货不改变它）。直接入库拆到两家店时，"Adjust" 按店各给一个链接。进货单编辑页仍按批次逐行编辑，每行标出店名。
  - **入库记录（2026-11-02）**：Inbound 页右上 "Inbound records" 打开 Orders → Purchases（本月）。在某一家店里只列这家店收到的货，数量和金额都是这家店的部分；选"全部店铺"列全部，每张单下面写各店"件数 · 金额"（没收到的店写 0），顶部每家店一个数字格（金额 + 件数）。
  - **产品编辑页 Stock batches（2026-11-02）**：一次进货一行（日期、共进几件、单价、供应商），右边每家店一列"剩余 / 原有"和一个 Correct；同一家店在这次进货里有几个小批次（多次调货产生）时合成一格，Correct 填这家店的总数，后台按先进先出从最早的批次扣、补回时补进最新且有空位的批次（`api_adjust_batch_group`，每个改动的批次照常记 Audit → Stock）。还有库存的行和最新 3 行显示，其余收进 "N older batches, sold out"。
  - **单店利润**：调货视为卖给另一家店（成本 + 加价），在调货当天记：调出店利润 + 加价，调入店利润 − 加价；两家合计抵消，公司总利润不变。看板选了一家店时，毛利（含环比、渠道卡片）和全年分月利润都包含这部分，毛利卡片显示 "transfers +/−EUR X"；"全部店铺" 的店铺对比里每家店的利润也包含。选了渠道时只算为该渠道销售自动调的货（手动调拨不属于任何渠道）。期初调拨没有加价。
  - **期初**：迁移把现有批次全部归默认店 Khan Perfume；`manage.py split_opening_stock --to Scentory --units 2` 预览，加 `--apply` 执行（每款给 Scentory 2 件，不足 2 件的全给；期初调拨不记欠款；只能执行一次）。之后点货差异用 Transfers 调整。
  - **网店订单**：手动录入时切到 Scentory 店，从 Scentory 扣；库存一变就照常推送 Shopify（两店合计）。
- **F2.19.8 仍待接入**：员工表单增加显式店铺选择（当前新建自动按当前/默认店铺分配）。

---

### 模块 2.20 — 当日汇总（Daily Summary）

入口：`/today/`（`daily_summary_view`，侧栏顶部 **Today**;**经理登录后的起点**）。面向收银/交班的当日速览，**按活动店铺过滤**（All stores 显示合计）。

- **F2.20.0 首屏先放常用操作(2026-10-16)**:最上方是 **Sell / Pedido / Inbound** 三个按钮。同日曾在其下放过一行待办(待收货进货单 / 未结 IOU / 低库存),老板看过后要求删掉——其中低库存沿用 Dashboard 的"库存 < 5",把从未进过货的商品也算进去,线上显示 336,没有参考意义。

- **F2.20.1** 默认展示当天；`?date=YYYY-MM-DD` 可查看历史某天（不超过今天），提供前一天/今天/后一天导航。
- **F2.20.2 KPI**：销售额、订单数、件数、客单价、净利润（仅超级管理员）、当日入库（Stock Received）。
  - **零售 / 批发（2026-11-02）**：Sales、Items Sold 后面两格 **Retail** 和 **Revenda**，各写金额（有金额权限时；否则件数）、单数和件数，按订单客户的类型分（无客户算零售），两格加起来等于 Sales；点一格打开当天 Orders 并筛到这个渠道。
  - **当日入库（2026-11-02 修正）**：按当天**入库的批次**算（批次日期 = 收货时间；编辑进货单改了记录时间，批次日期一起改），所以之前下单、今天确认收货的货算今天；今天建的暂定单还没收货不算。以前按进货单的创建日期算，今天收的前几天的单子不显示。
  - **按店**：在某一家店里只算这家店收到的（`received_store`，之后调货不影响）；全部店铺时显示合计，下面每家店一行"件数 · 金额"。显示单数（一张进货单 / 一次直接入库算一单）和成本合计（有金额权限时），"Records →" 打开当天的进货记录。
- **F2.20.3 支付占比**：环形图 + 逐方式金额与占比（读 `window.CHART_PALETTE`）。支付明细（当日 Payment mix 与每单 `summary_pay`）从订单级 `SaleOrderPayment`（`_order_tender_amounts`）聚合，正确反映行内拆分支付（刷卡+现金）；无 `SaleOrderPayment` 的旧单回退按行 `Sale.payment_method`。
- **F2.20.4 当日订单表**：时间、客户（链接客户详情）、件数、支付（拆分行上下堆叠）、金额、利润（超管）。每单两个操作——**Details**（打开订单详情弹窗：逐行商品缩略图/数量/单价/支付/小计/利润 + 合计 + 拆分支付汇总）与 **Print**（导航到发票/小票页 `sale_order_detail`）。**All stores 时新增 Store 列**（每单所属店铺 `summary_store`），单一店铺视图不显示该列。
- **F2.20.5 Top 产品**：当日按销售额排序的畅销榜（含相对条形，链接产品详情）。
- **F2.20.6** 提供跳转当日"Full records"（`sales_records?start=end=当天`）与**打印**（`@media print` 隐藏侧栏与操作按钮）。金额受 `has_order_reconciliation_access` 门控，利润受 `is_superuser` 门控。

### 模块 2.20a — 财务（Finance，2026-11-04）

入口：侧栏 **Finance**，只有管理员（`is_superuser`）能看到和访问。设计见 `docs/superpowers/specs/2026-11-04-expenses-design.md`。

- **F2.20a.1 Expenses**：一笔费用属于一家店、一个类别，有两个日期：`period`（算哪个月的利润）和 `paid_on`（钱哪天出去，空 = 未付）。付款方式：现金、银行、老板自己的钱。类别可增加、停用，用过的不能删。两家共同的费用自己拆成两笔。
- **F2.20a.2 Monthly costs**：固定月费和工资设成模板，每月出现在 To confirm，金额可改，Confirm 记账，Skip 略过这个月；过去的月份也能补。工资就是类别 Salaries 的费用，`payee` 写员工姓名。
- **F2.20a.3 Suppliers**：按供应商列出没付清的进货单（待收货的也能付款）；`payables_from` 之前的单子不算欠款。默认由 Scentory 付（Shop settings 可改）。一笔付款按这张单各店收到的成本比例分配，其它店欠付款店的部分进 Transfers 页的两店余额，用 Settle 结账。分配不存表，每次现算，收货、改单、撤销收货后自动跟着变。Purchase share markup 默认 €0，打开后付款时记下，只在两店之间移动利润。有付款的进货单不能取消或删除。
- **F2.20a.4 Overview**：净利润 = 毛利（所有分类、所有渠道，已扣刷卡手续费；单店含调货加价）+ 向客人收的运费杂费 − 费用。进货付款不扣利润。按类别和上月对比。现金流按实际日期分现金、银行，不显示余额；两店结账算现金，只在单店时显示；老板自己付的不进现金和银行。
- **F2.20a.5 Owner funds**：记录老板投入和取出的钱，可补录以前的；老板自己付的支出和进货款自动算投入。Overview 显示净投入、Finance 开始以来的累计净利润；选全部店铺时显示生意现值 = 库存成本 + 在途货物 + IOU 应收 − 欠供应商 − 未付费用，不含手上的现金和银行存款。
- **F2.20a.7 记录付款（2026-12-15）**：欠款显示在哪里，就能在哪里付：Finance 总览、Suppliers、Orders → Purchases（行内 Pay，详情 Record payment）、Inbound 待收货卡片、入库记录编辑页，都打开同一个侧边面板（只限管理员）。面板显示成本 / 已付 / 还欠、到期表、付款历史；金额默认填还欠的全部，分期的填下一期，可一键改成全部。保存后回到原来的页面，并提示还欠多少或已付清。差额不到 €1 是四舍五入，到处都算已付。
- **F2.20a.8 总览图表（2026-12-15）**：顶部六个数字（净利润、净现金、欠供应商、库存成本和够卖几个月、IOU、未付支出）；Suppliers to pay 列出逾期和 30 天内到期的单，旁边按月画出要付多少（供应商欠款是全公司的，选单店时标 All stores）；近 6 个月三张图：毛利对支出、现金进出、卖出对进货（都按成本）；Money in stock 按店显示库存占用和 90 天没卖动的货；Where the sales went 把销售额拆成货款、支出、净利。Finance 开始记录之前的月份没有支出和付款，只画销售和进货，净利和现金显示 –。末尾有 6 个月的数字表。
- **F2.20a.6** Today、客户页原来的 "Net Profit"（毛利减刷卡手续费）改名 **Profit**。Orders → Purchases 的面板对管理员显示 Paid、Owing。Settings → Audit 增加 Finance 页。

### 模块 2.21 — 报价单（Pedido）

入口：`/pedido/`(`pedido_views.pedido_view`,侧栏 **Sell → Pedido**),`@manager_required`。给批发客户快速出一张报价单 PDF。**定位(2026-10-25 老板确认):Sell 是零售,Pedido 专为 Revenda。**代码在 `stock/pedido_views.py` + `stock/services/pedido.py`(金额) + `stock/services/pedido_pdf.py`(渲染),不在 `views.py` 里。

- **F2.21.1 草稿(2026-10-25 起;此前刻意不落库)**:每次生成 PDF 同时保存为 **`PedidoDraft`**(迁移 `0060`),**属于当前店铺**。页面顶部列出本店的未完成草稿(客户、电话、产品数、更新时间、总额),每条三个操作:
  - **Editar**:`/pedido/?draft=<id>` 把表单原样还原(客户、各行数量和报价单价、运费、额外费用、折扣、有效期、备注);再次生成 PDF **更新同一份草稿**(响应头 `X-Pedido-Draft` 告诉页面草稿号,列表无刷新更新)。
  - **Vender**:打开 Sell(`/outbound/?pedido=<id>`)并把草稿装进购物车,见 F2.4.x;**卖出成功后草稿标记为已售**(`status=sold`、`sale_order` 指向订单)并从列表消失。标记用带状态条件的 `UPDATE`,同一草稿被并发卖两次时第二笔整单回滚。
  - **Apagar**:确认后删除。
  - 只有服务端接受的表单才会存草稿(被拒的不算报价);别家店的草稿看不到、打不开、删不了;选 **All stores** 时页面提示先选店,不能生成。
  - 客户选自列表时草稿关联该客户(`customer_id`);清空姓名即解除关联,改错字不解除。
- **F2.21.2 客户**:复用 `customers_autocomplete`,带 **`?kind=revenda`——只列 Revenda 客户**(2026-10-25;接口已扩展为**可按电话搜索**,并额外返回 `phone` / `address` / `kind`)。不在列表里的新客户可直接手填。选中只是**在浏览器里填好三个输入框**(姓名 / 电话 / 地址),服务端**不再回读客户记录**——否则在表单上补的送货地址会被存库的旧值静默覆盖,而地址恰恰是客户档案里最常缺失或过期的字段。**NIF 完全不出现在单据上**:这里多数客户从未提供有效 NIF,印出来十次有八次是空行,电话才是真正能联系上的字段。
- **F2.21.3 产品行**:复用 `products_autocomplete`,但带 **`?scope=stock`**(整个目录,含售罄)——批发客户会订在途的货,把售罄的藏起来会白白丢单。单价**默认取 `wholesale_price`**——**若该客户买过这个产品,则默认取他上次实际支付的单价**(F2.4.y);已在表单上的行不会被悄悄改价,只在单价下方提示"Último x,xx EUR · 日期",点「usar」才套用;**没有批发价的产品单价留空、整行标红、提交被拒**(前端禁用按钮 + 服务端 400),**绝不 fallback 到零售价**,否则会把零售价当批发价报给转售商。每行印可售状态,措辞复用目录的 `PT_AVAILABILITY`,**由服务端决定并经自动补全接口下发**,保证表单和 PDF 永远说同一句话。
- **F2.21.4 金额区**:小计 → 折扣 → 运费 → 任意多行自定义额外费用 → 总计。**不算 IVA**,录入的价就是最终价。
  - **运算顺序**:折扣只打在货上,运费和额外费用在折扣**之后**相加。**百分比折扣不触及运费和额外费用**——没人在给批发单打九折时是指"运费也打九折",而对代收性质的费用打折等于白送钱。
  - 边界:百分比夹在 0–100(否则变成加价);折扣不超过货值;额外费用可为负(抵扣),所以总计有 0 下限。空白的备用费用行不会出现在纸上。
  - 前端的实时合计和 `services/pedido.py` 用**同一套运算顺序**,金额以**分**为单位整数运算。
- **F2.21.5 有效期**:`Válido até` = 今天 + N 天(默认 7,0 表示不印)。
- **F2.21.6 PDF**:reportlab,全欧洲葡语,A4,版式来自共用的 `services/doc_pdf.py`(与订单收据、销售报表同一套);EAN 列加宽,13 位条码不再折成两行。抬头取 `PrintProfile`(按活动店铺),金额按葡萄牙写法 `1.234,56 EUR`。**付款方式印在页脚**,内容来自新字段 **`PrintProfile.payment_info`**(迁移 `0059`),所以换电话或 IBAN 是在 **Print Header** 页面改一行,不用发版。
  - **emoji 会被丢弃**:PDF 标准字体没有 emoji 字形,reportlab 不报错、只在纸上留空白或方块,所以 `pdf_safe()` 把编码外的字符一律剔除;`payment_info` 的默认值因此也存成无 emoji 的版本——**你在设置里看到的就是印出来的**。
- **F2.21.6b 页面字体(2026-10-16)**:老板反馈"灰色字太多、眼花"。改用 app 的颜色 token,标签用深一级的 `--app-primary`,**商品名、单价、行合计、总计用深色加粗**,分区标题改为深色正文标题(不再是灰色小号大写);去掉标题旁"Preço unitário por omissão…"的说明文字;手机上商品名独占一行。
- **F2.21.7 不做**:预留库存、IVA、Excel 版本。(历史列表和转销售已由 F2.21.1 草稿实现。)

- **F2.21.w 客人的批发优惠（2026-11-04）**：选了 Revenda 客人后，系统从他**上一次成交**算出比批发价便宜多少（`services/wholesale_discount.last_discount`：那一单里 60–120ml 香水的"批发价 − 成交价"，各行不同时取件数最多的差额，并列取较小的；按批发价或更高价买的算 0；样品不算；改单、删单后自动变）。**客人页面**（Revenda，经理）显示这个差额和来源（"From last sale 日期"），可以手动设置（`Customer.wholesale_discount`，迁移 0071）；手动值和上次成交**谁新用谁**：手动设置后一直生效，直到这位客人再次成交；"Use last sale" 或留空保存就清除手动值。这个差额用在两处：**Pedido** 客户卡片下显示 "Última venda …: X abaixo do grossista"，新加的产品从"批发价 − 差额"起（优先于这款的上次成交价，后者仍作为提示），已在表上的行只有点 "Aplicar a todos" 才变，差额可以改；**产品列表导出**加 Customer 搜索，选了客人自动填 Discount off wholesale 并切到 Wholesale，可以改。差额只作用于 `discount_applies` 的产品（60–120ml 香水，不含 body mist），和原来的导出折扣一样。批发价用的是今天的，因为销售不保存当时的批发价：批发价调过时差额可能不准，日期会显示出来，可手改。

---

## 3. 非功能性需求（NFR）

- **NFR-1 数据一致性**：所有涉及库存批次扣减/归还、订单与行项目联动修改的操作必须在 `transaction.atomic()` 中完成，避免部分写入导致库存与订单不一致。
- **NFR-2 幂等性**：进货（2.3）、出货（2.4）等高频表单提交接口必须具备幂等保护，防止网络重试/双击导致的重复记录。**2026-10-28 起**:表单每次打开带一个一次性令牌(`{% submit_token %}`),视图在创建记录的同一事务里写入 `FormSubmission`(唯一键);同一表单再次提交(刷新、手机浏览器重开后重发、连点)不会再记一次,失败的提交不占用令牌、可重试。成功后**重定向**(PRG),刷新不再提示「重新提交表单」;Sell / Inbound 页面 `never_cache`,手机浏览器重开时取新页面;过期表单(CSRF 失败)显示「This page had expired… nothing was recorded」而不是裸的 Forbidden。旧的 8 秒缓存守卫只留给没有令牌的旧页面——它在 PythonAnywhere 多进程下本就不共享,8 秒后的重发也拦不住,这正是线上出现两条记录的原因。
- **NFR-3 权限隔离**：成本价、FIFO 进价、利润等"销售敏感数据"在所有页面（产品列表/详情、客户详情、销售记录、订单详情、目录页）必须按 `has_manager_access` / `has_sales_sensitive_access` / `is_superuser` 规则统一控制可见性，不应在前端 HTML 中泄露给无权限角色（即使隐藏显示，也不应将原始数值输出到页面 DOM/JSON 中）。
- **NFR-4 审计可追溯**：历史订单修正必须保留修改前后快照（`SaleOrderChangeLog`），记录操作人与时间。
- **NFR-5 库存约束**：数据库层面通过 `CheckConstraint` 保证 `Purchase.remaining >= 0` 且 `Purchase.quantity >= Purchase.remaining`，任何业务逻辑不得绕过该约束产生非法数据。
- **NFR-6 性能**：`sale_profit_map_for_sale_ids` 当前对全量历史 Purchase+Sale 做 FIFO 重放，在当前数据规模（约 3744 条销售记录）下可接受；当数据量显著增长时需评估优化（增量缓存/物化）。
- **NFR-7 时区**：所有日期分组、统计、考勤计算均以 `Europe/Lisbon` 时区为准。
- **NFR-8 并发安全**：库存批次（`Purchase.remaining`）的扣减/归还/调整必须通过条件 `UPDATE`（`F()` 表达式 + 行数检查，见 `services/stock_ops.py`）实现乐观并发控制，而非"读取-修改-写入"；检测到冲突时整体操作失败并提示调用方重试（fail-fast），不得静默丢失更新。**不得依赖 `select_for_update()` 提供锁保护**——该方法在本项目使用的 SQLite 后端上是 no-op（`has_select_for_update = False`）。

---

# 第二部分：验收标准（Acceptance Criteria）

> 格式说明：每条标准采用 `Given / When / Then` 或勾选清单（Checklist）形式，编号对应上文 PRD 编号（如 AC-2.3 对应模块 2.3）。

## AC-2.2 经营仪表盘

- [ ] **AC-2.2.1** Given 当前自然月存在销售/采购/AR 数据，When 访问 `/dashboard/`，Then 页面展示的月度销售额/利润/采购额/AR 余额与数据库聚合结果一致（误差为 0）。
- [ ] **AC-2.2.2** Given 用户选择历史月份，When 切换月份，Then 页面数据切换为该月份快照，且不影响当月正在产生的新数据。
- [ ] **AC-2.2.3** Given 某产品本月库存数量 < 5，Then 该产品出现在"低库存预警"区块，并按品牌分组展示。
- [ ] **AC-2.2.4** Given 当前用户为 Employee（非经理），When 访问 Dashboard，Then 利润/成本类区块不可见或不在响应内容中出现。
- [ ] **AC-2.2.5** Given Dashboard 加载，Then 页面包含可正常解析的二维码图片（用于分享目录链接）。
- [ ] **AC-2.2.6** Given 本月销售额为 X、上月同期窗口销售额为 Y(>0)，When 访问 Dashboard，Then 销售额 KPI 旁展示 `(X-Y)/Y` 的增减幅徽标（方向箭头 + 绝对百分比）；Given 上月同期无销售(Y=0)，Then 展示"新增/无往期"提示而非除零错误。
- [ ] **AC-2.2.7** Given 为 "Perfumes" 配置 `SalesTarget=200`、为其它分类配置不同目标，When 以 Perfumes 筛选访问 Dashboard 且本月销售额为 100，Then 目标控件 `target_amount=200`、进度 50%（只计入所选分类目标）；Given 未配置任何目标，Then 不展示目标控件。
- [ ] **AC-2.2.8** Given 当日存在 cash 支付的销售合计 EUR 30，When 访问 Dashboard，Then "Payment methods today"区块出现 Cash = EUR 30 的统计卡片（含件数与当日占比）。
- [ ] **AC-2.2.9** Given 某年存在销售数据，When 访问 `/sales-trend/`，Then 返回 12 行逐月明细（`monthly_rows` 长度 12），年度合计 `year_sales_amount` 等于该年各月销售额之和；Given 当前用户为超管，Then 明细表与年度合计含利润列，否则不含。

## AC-2.3 进货管理

- [ ] **AC-2.3.1** Given 已登录用户填写进货购物车（含供应商、发票号、≥1 个商品行）并提交，When 提交成功，Then 创建一条 `InboundOrder(status='pending_receipt')` 且 `total_amount = Σ(quantity × cost_price)`，行项目存为 `InboundPendingItem`，**不创建任何 `Purchase`、产品库存不变**。
- [ ] **AC-2.3.2** Given 未选择供应商提交进货购物车，When 提交成功，Then 为每个商品立即创建 `Purchase`（`inbound_order` 与 `supplier` 均为空、`remaining==quantity`），不创建 `InboundOrder`。
- [ ] **AC-2.3.3** Given 一张暂定订单，When 在确认收货页提交 `action=receive`，Then 每条 `InboundPendingItem` 转为 `Purchase`（`remaining==quantity`），订单 `status` 变为 `received` 且 `received_at` 被设置，产品库存增加对应数量，pending 行被清空。
- [ ] **AC-2.3.4** Given 一张暂定订单，When 提交 `action=cancel`，Then 该 `InboundOrder` 及其 `InboundPendingItem` 被删除，且未产生任何库存。
- [ ] **AC-2.3.5** Given 同一份进货表单数据在 8 秒内被提交两次，When 第二次请求到达，Then 不创建第二份重复订单（幂等命中）。
- [ ] **AC-2.3.6** Given 访问 `/inbound/`，Then 页面列出全部 `pending_receipt` 订单，且 Invoice Date 输入默认填充为当天。

## AC-2.4 销售/收银（POS）

- [ ] **AC-2.4.1** Given 商品当前总库存为 N，When 提交销售购物车中该商品数量 > N，Then 整单提交被拒绝，不创建任何 `SaleOrder`/`Sale`/扣减任何 `Purchase.remaining`。
- [ ] **AC-2.4.2** Given 商品当前总库存充足且分布在多个批次，When 提交销售，Then 按批次 `date` 升序（最早批次优先）依次扣减 `remaining`，扣减总量等于销售数量，且任意批次 `remaining` 不会变为负数。
- [ ] **AC-2.4.3** Given 提交销售购物车成功，Then 创建 1 个 `SaleOrder` 与 N 个 `Sale`（N = 购物车行数），且 `SaleOrder.total_amount == Σ(item.quantity × item.unit_price)`。
- [ ] **AC-2.4.4** Given 同一份销售表单数据在 8 秒内重复提交，When 第二次请求到达，Then 不创建重复订单（幂等命中），库存不会被二次扣减。
- [ ] **AC-2.4.5** Given 销售创建成功，When 查询该日期对应的 `DailySalesSummary`，Then 其 `total_sales`/`total_items_sold`/`total_profit` 在事务提交后被异步重算为最新值。
- [ ] **AC-2.4.6** Given 一个订单含两行（A：2×€15 选 cash；B：1×€20 选 card），When 提交成功，Then 行 A 的 `Sale.payment_method=cash`、行 B `=card`，并创建按方式汇总的 `SaleOrderPayment`（cash €30、card €20）。（向后兼容：直接提交订单级 `payments_json` 时仍按其汇总并校验总额一致。）
- [ ] **AC-2.4.7** Given 支付拆分金额之和与订单折后总额不一致（差额 > €0.01），When 提交，Then 返回错误（"must add up …"）且不创建任何 `SaleOrder`/`Sale`/`SaleOrderPayment`。
- [ ] **AC-2.4.8** Given 同款商品被两次加入购物车，Then 购物车中表现为两行独立行项目（不合并），每行可独立编辑/删除。

## AC-2.5 产品管理

- [ ] **AC-2.5.1** Given Employee 角色访问产品列表，Then 成本价/利润相关列不可见（不在页面 HTML/响应数据中）。
- [ ] **AC-2.5.2** Given Manager 创建新产品并选择"新增品牌"/"新增系列"，When 保存成功，Then 新 `Brand`/`ProductSeries` 被创建，且产品的 `brand`/`model` 字段与所选系列保持一致。
- [ ] **AC-2.5.3** Given 一个产品没有任何 `Purchase` 与 `Sale` 记录，When Manager 执行删除，Then 产品及其图片被删除，操作成功。
- [ ] **AC-2.5.4** Given 一个产品存在 ≥1 条 `Purchase` 或 `Sale` 记录，When 非超级管理员的 Manager 尝试删除，Then 删除被拒绝，并提示存在的采购/销售记录数量。
- [ ] **AC-2.5.5** Given 同上场景，When 超级管理员勾选"强制删除"并提交，Then 产品及其全部 `Purchase`/`Sale`/`ProductImage` 被删除；因此变为空的 `SaleOrder`/`InboundOrder` 被自动清理，未变空的 `InboundOrder.total_amount` 被重新计算为剩余行项目之和。
- [ ] **AC-2.5.6** Given 扫码查询一个存在的条码，When 调用 `check_barcode`，Then 返回包含 `exists=true`、展示名、当前库存、最近进价、零售价等字段；条码不存在时返回 `exists=false`。
- [ ] **AC-2.5.7** Given 调用 `api_adjust_total_stock` 将某产品库存从 10 调整为 15，Then 新建一条 `cost_price=0, remaining=5` 的 `Purchase` 记录，且产品 `total_stock()` 变为 15。
- [ ] **AC-2.5.8** Given 调用 `api_adjust_total_stock` 将某产品库存从 10 调整为 4，Then 按 FIFO 顺序从最早批次开始扣减 `remaining`，合计扣减 6，且不产生负数 `remaining`。
- [ ] **AC-2.5.9** Given 调用 `api_adjust_total_stock` 传入负数目标值，Then 返回 `success=false` 且不修改任何数据。
- [ ] **AC-2.5.10** Given Employee（非经理）角色，When 调用 `api_adjust_purchase_stock` 或 `api_adjust_total_stock`，Then 返回 `success=false`、HTTP 403，且不修改任何数据。
- [ ] **AC-2.5.11** Given 调用 `api_adjust_purchase_stock`/`api_adjust_total_stock` 成功，Then 生成一条对应的 `StockAdjustmentLog` 记录（旧值/新值/操作人/调整类型与本次调整一致）。
- [ ] **AC-2.5.12** Given 两个并发请求同时调整同一 `Purchase.remaining`，When 其中一个请求先提交成功，Then 后提交的请求检测到 `remaining` 已发生变化并返回"please retry"错误，不产生丢失更新（lost update）。
- [ ] **AC-2.5.13** Given 同一产品分别从供应商 A（成本 8）与 B（成本 11）进货，When 经理访问产品详情页，Then "Suppliers & cost"区块 `cheapest_supplier_id` 为 A，并对 A 标记"Cheapest"。

## AC-2.6 客户管理

- [ ] **AC-2.6.1** Given 新建客户时 NIF 不是 9 位数字，When 提交，Then 返回错误"NIF must be exactly 9 digits."，不创建客户。
- [ ] **AC-2.6.2** Given NIF 已存在于系统中，When 再次以相同 NIF 创建客户，Then 返回错误"Customer with this NIF already exists."。
- [ ] **AC-2.6.3** Given 客户存在多笔订单，When 访问客户详情页，Then 按"年月 → 日期"两级分组展示订单，且每级小计（金额/数量/利润）之和等于该客户全部订单的总计。
- [ ] **AC-2.6.4** Given 客户存在未结清的 AR 发票（余额 > 0），且当前用户为 Manager 及以上，Then 客户详情页展示 AR 概览区块；Given 该客户无未结清发票或当前用户为 Employee，Then AR 概览区块不展示。
- [ ] **AC-2.6.5** Given 当前用户非超级管理员，When 访问客户详情页，Then `total_profit`/各订单 `line_profit` 不展示真实数值（为 0 或不渲染）。
- [ ] **AC-2.6.6** Given 客户有订单历史且当前用户为 Manager 及以上，When 访问客户详情页，Then `spend_trend`（按月升序）、`payment_mix`（按方式汇总）、`top_products`（按消费额聚合单位数与消费额）与 `cadence`（首单、平均间隔、月均频次）均被填充并渲染对应图表/区块；Given 当前用户为 Employee，Then 不输出 `spendTrendData`/`payMixData` 等销售敏感图表数据到页面。
- [ ] **AC-2.6.7** Given 目录存在客户记录，When 访问客户搜索页，Then 渲染活跃度环形图（`activity_breakdown` = Active/Quiet/No orders，三段之和等于可见客户数），且该统计来自汇总查询而非逐客户查询。
- [ ] **AC-2.6.8** Given 客户在某日期区间内只有部分订单，When 以该区间（`start_date`/`end_date` 或 `preset`）访问客户详情页，Then 汇总 KPI、`spend_trend`、`top_products` 与订单时间线仅统计区间内订单（`range_key='custom'`、`range_active=True`）；Given 不带任何区间参数访问，Then `range_key='all'` 且统计覆盖该客户全部订单。

## AC-2.7 供应商管理

- [ ] **AC-2.7.1** Given 存在国家为 France 的两个供应商与 Spain 的一个供应商，When 访问供应商列表，Then `supplier_groups` 按国家分组（France、Spain，未填国家组排最后），且各组内按名称排序。
- [ ] **AC-2.7.2** Given 列表附加 `?country=Spain`，Then 仅展示 Spain 分组。
- [ ] **AC-2.7.4** Given 当前用户为 Employee，When 访问供应商列表/详情/编辑/删除 URL，Then 被拒绝访问（权限不足）。
- [ ] **AC-2.7.5** Given 某供应商有一条 4 件 × €10 的进货（received，`created_at` 比 `received_at` 早 2 天），When 经理访问供应商详情，Then 记分卡 `lifetime_spend=€40`、`units=4`、`top_products[0]` 为该产品、`avg_lead_days≈2`。
- [ ] **AC-2.7.6** Given 新建供应商时填写联系人/邮箱/网站/税号，When 提交成功，Then 这些字段被正确保存。

## AC-2.8 销售记录与报表

- [ ] **AC-2.8.1** Given 选择某个日期范围，When 访问 `/sales-records/`，Then 返回的每日分组中，订单总数与该日 `SaleOrder` 实际数量一致，每个订单展示的行项目与 `Sale` 记录一致。
- [ ] **AC-2.8.2** Given 当前用户非超级管理员，When 访问 `/sales-records/`，Then 响应中不包含利润（profit）相关数值。
- [ ] **AC-2.8.3** Given 当前用户为超级管理员，Then 响应中每日/每单的利润数值等于通过 `sale_profit_map_for_sale_ids` 独立计算的结果。
- [ ] **AC-2.8.4** Given 当日存在进货记录，When 访问 `/sales-records/`，Then 当日区块展示对应进货订单，且链接可跳转到 `inbound_order_edit`。

## AC-2.9 历史订单修正与审计

- [ ] **AC-2.9.1** Given 当前用户非超级管理员，When 访问 `/sale-orders/manage/` 或其编辑/创建子路径，Then 返回权限拒绝（不可访问）。
- [ ] **AC-2.9.2** Given 超级管理员编辑一个订单，将某行项目商品 A 数量从 3 改为 1，When 保存成功，Then 商品 A 对应的 `Purchase.remaining` 总和增加 2（先归还旧数量再按新数量消耗），且整个过程在单一事务内完成（若中途失败应整体回滚）。
- [ ] **AC-2.9.3** Given 保存修正成功，Then 生成一条 `SaleOrderChangeLog`，`action='update'`，`before_data`/`after_data` 分别为修改前后的订单快照 JSON，`changed_by` 为当前操作用户。
- [ ] **AC-2.9.4** Given 超级管理员删除一个订单修正，Then 该订单全部行项目对应的库存被归还到相应 `Purchase.remaining`，并生成一条 `action='delete'` 的 `SaleOrderChangeLog`。
- [ ] **AC-2.9.5** Given 修正中心列表页，When 搜索关键字，Then 返回的订单列表与搜索条件匹配，并展示最近的变更日志。
- [ ] **AC-2.9.6** Given 一个含商品 A、B 两行的订单，When 编辑时仅提交 A（移除 B）并保存，Then B 的 `Sale` 行被删除、B 的库存被归还（`Purchase.remaining` 回升），A 保持不变。
- [ ] **AC-2.9.7** Given 通过修正中心创建/编辑订单并提交 `payments_json`（或按行支付聚合），When 保存成功，Then 重建出与该订单一致的 `SaleOrderPayment`（按方式汇总），且各 `Sale.payment_method` 取该行主方式——与 POS 出货生成的订单形态一致。

## AC-2.10 每日销售汇总

- [ ] **AC-2.10.1** Given 创建一条新的 `Sale` 记录（日期为 D），When 事务提交后，Then `DailySalesSummary(date=D)` 的 `total_sales`/`total_items_sold`/`total_profit` 被重新计算并与该日全部 `Sale` 数据一致。
- [ ] **AC-2.10.2** Given 修改一条已存在 `Sale` 的日期从 D1 改为 D2，When 事务提交后，Then `D1` 与 `D2` 两个日期的 `DailySalesSummary` 均被重算。
- [ ] **AC-2.10.3** Given 删除一条 `Sale` 记录（日期为 D），When 事务提交后，Then `D` 的 `DailySalesSummary` 被重算，且其总额相应减少。
- [ ] **AC-2.10.4** Given 在 Django Admin 中对某条 `DailySalesSummary` 执行"重建所选汇总"操作，Then 该记录的三个统计字段被重新计算为通过 FIFO 重放得到的值。

## AC-2.11 应收账款（AR）

- [ ] **AC-2.11.1** Given 创建一张包含 N 个明细行的 AR 发票，When 保存成功，Then `ARInvoice.total_amount == Σ(item.unit_price × item.quantity)`，状态为 `unpaid`，`amount_paid == 0`。
- [ ] **AC-2.11.2** Given 一张发票 `total_amount=100`，登记一笔 `amount=40` 的收款，When 保存成功，Then `amount_paid==40`，状态变为 `partial`，`balance==60`。
- [ ] **AC-2.11.3** Given 同上发票继续登记一笔 `amount=60` 的收款，When 累计 `amount_paid==100`，Then 状态变为 `paid`，`balance==0`。
- [ ] **AC-2.11.4** Given 向已有发票追加明细行，When 保存成功，Then `total_amount` 重新计算为全部行项目之和，并按 F2.11.4 规则刷新状态（如追加后 `amount_paid < total_amount` 则状态从 `paid` 退回 `partial`）。
- [ ] **AC-2.11.5** Given 某发票 `due_date` 已过且 `balance > 0`，When 访问 AR 列表，Then 该发票被标记为逾期（overdue）。
- [ ] **AC-2.11.6** Given Employee 角色，When 访问任意 `/ar/...` 路径，Then 被拒绝访问。

## AC-2.12 进货订单 / 散单编辑

- [ ] **AC-2.12.1** Given 某 `Purchase` 行 `quantity=10`，已售出（`quantity - remaining`）=6，When 编辑表单将 `quantity` 改为 5，Then 表单校验失败，提示不可将数量降低到低于已售数量（5 < 6）。
- [ ] **AC-2.12.2** Given 上述 `quantity` 改为 8（≥ 已售 6），When 提交成功，Then `Purchase.quantity=8` 且 `remaining` 相应调整（`remaining = quantity - 已售数量 = 2`），并通过数据库 CheckConstraint。
- [ ] **AC-2.12.3** Given 编辑某 `InboundOrder` 的行项目进价，When 保存成功，Then `InboundOrder.total_amount` 重新计算为全部行项目 `quantity × cost_price` 之和。

## AC-2.13 团队（员工）管理

- [ ] **AC-2.13.1** Given 当前用户非超级管理员，When 访问 `/team/` 或其子路径，Then 被拒绝访问。
- [ ] **AC-2.13.2** Given 超级管理员创建一个角色为 "manager" 的员工账号，When 保存成功，Then 新用户 `is_staff=True`；角色为 "employee" 时 `is_staff=False`。
- [ ] **AC-2.13.3** Given 对某员工执行"停用"，When 操作完成，Then 该用户 `is_active=False`，但用户记录与历史数据仍存在；该用户登录将被拒绝。
- [ ] **AC-2.13.4** Given 对某员工执行"删除"，When 操作完成，Then 该用户记录被物理删除；不可对 `is_superuser=True` 的账号执行此操作（应被拒绝或不可选）。
- [ ] **AC-2.13.5** Given 某员工当前处于"打卡中"状态，When 访问员工列表，Then 该员工行展示 `open_shift` 标记及对应的 `AttendanceRecord`。

## AC-2.14 考勤管理

- [ ] **AC-2.14.1** Given 当前用户没有未结束的打卡记录，When 执行"打卡上班"，Then 创建一条 `AttendanceRecord(clock_in_at=now, clock_out_at=null)`。
- [ ] **AC-2.14.2** Given 当前用户存在未结束的打卡记录，When 执行"打卡下班"，Then 该记录的 `clock_out_at` 被设置为当前时间，`worked_duration` 等于 `clock_out_at - clock_in_at`。
- [ ] **AC-2.14.3** Given 当前用户存在未结束的打卡记录，When 再次执行"打卡上班"，Then 系统不应创建第二条未结束记录（应阻止或先结束前一条 — 以代码实际行为为准并据此补充用例）。
- [ ] **AC-2.14.4** Given Manager 访问团队考勤视图，Then 每位团队成员展示本月 `shift_count`、`total_duration`（累计工时）与 `open_shift` 状态，且数值与各成员的 `AttendanceRecord` 汇总一致。

## AC-2.15 产品目录（Catalog）

- [ ] **AC-2.15.1** Given 某产品库存为 5，Then 目录页该产品展示"Available now"徽章；库存为 2 时展示"Low stock"；库存为 0 时展示"Currently unavailable"。
- [ ] **AC-2.15.2** Given 访问 `/catalog/`，Then 响应内容中不包含任何成本价/进价/利润字段或数值。
- [ ] **AC-2.15.3** Given 目录数据按品牌→型号分组，Then "热销榜"展示按累计销量排序的前 5 个产品，且与全量销售数据统计结果一致。
- [ ] **AC-2.15.4** Given Employee 角色，When 访问 `/catalog/export-excel/`，Then 被拒绝访问；Manager 及以上访问时返回可正常打开的 Excel 文件。

## AC-2.16 打印设置 / 小票打印

- [ ] **AC-2.16.1** Given 修改 `PrintProfile` 的店铺名称/地址等字段并保存，When 之后打开任意订单的打印页，Then 打印页头部信息与最新 `PrintProfile` 数据一致。
- [ ] **AC-2.16.2** Given 访问订单详情页并附加 `?print=1&layout=a4`，Then 返回 A4 排版的打印视图；附加 `&layout=pos` 时返回小票宽度排版视图。
- [ ] **AC-2.16.3** Given 任意已登录用户（含 Employee）访问打印视图，Then 金额信息可见（不受"销售敏感数据"权限限制隐藏）。
- [ ] **AC-2.16.4** Given Employee 角色，When 访问 `/print-profile/`，Then 被拒绝访问（仅经理及以上可编辑）。

## AC-2.17 订单详情页

- [ ] **AC-2.17.1** Given 访问某订单详情页，Then 页面展示的 `total_qty`/`total_amount`/`pay_break` 与该订单全部 `Sale` 行项目汇总结果一致。
- [ ] **AC-2.17.2** Given 当前用户为超级管理员，Then 页面包含指向 `sale_order_correction_edit` 的"管理员修正"链接；其他角色不展示该链接。

## AC-2.18 数据导出

- [ ] **AC-2.18.1** Given 在产品列表页设置筛选条件后点击"导出 Excel"，Then 导出文件中的记录集与当前筛选结果一致（行数相同）。
- [ ] **AC-2.18.2** Given 导出 Shopify CSV，Then 文件列结构符合 Shopify 库存更新所需的列名规范，可被直接导入。
- [ ] **AC-2.18.3** Given 导出操作完成，Then 服务器文件系统中不产生新的持久化临时文件（响应以流式/内存方式返回）。
- [ ] **AC-2.18.4** Given Employee 角色，When 访问任意导出端点，Then 被拒绝访问。

---

## Shopify 网店分装定价（2026-11-17）

- 10ml 分装按同款正装售价的 10% + €2.00；5ml 按 5% + €2.50；采用 HALF_UP，四舍五入到 €0.01。两个规格均较原规则增加 €2.00。
- 新建商品和后续同步共用此规则。正装售价 €40.00 时，10ml 为 €6.00、5ml 为 €4.50。
- 此次网店改价只写分装规格的售价，保留正装价格、库存和既有预售资格。

## 4. 已知技术债 / 后续建议

不在验收范围内。当前清单与优先级只维护在一处：[STATUS.md](./STATUS.md) 第 4、5 节。
