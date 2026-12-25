# 设计系统：接口故障处置系统

> 渲染栈 **PySide6**（桌面常驻小工具）· 令牌真源 `design-system/default/tokens.json` · 样式模板 `theme.qss`
> 硬约束：`uis/UI_BASELINE.md` · 选型依据：`docs/ui-stack.md`（Phase 2 六项决策）

## 这套令牌怎么用

QSS 不支持 CSS 变量，所以本项目不写死颜色，也不写死字号：

```
design-system/default/tokens.json   ← 令牌真源（改这里）
            ↓  src/ifh/ui/theme.py::load_tokens() / render_qss()
theme.qss                            ← 模板，双花括号包住点号路径
            ↓  render_qss() 注入令牌
QApplication.setStyleSheet(...)     ← 最终样式表
```

- 模板里除 `0` / `1px` / `100%` 外不出现任何裸色值与裸字号（`tests/test_theme_tokens.py::test_theme_template_has_no_bare_color_literals` 把这条钉死）。
- 令牌缺项、路径写错 → `TokenError` 直接抛出，**不静默退回默认值**；界面退回 Qt 默认样式是本项目最不能出的事故。
- `design-system/default/tokens.css` 是对照导出（给 Web 端与评审看），由 `theme.py::render_css()` 生成，不手改；测试比对两者是否同步。

## 配色

### 中性层（先建这一层）

| 角色 | 浅色令牌 | 值 | 用途 |
|------|----------|----|------|
| 页面底 | `color.bg.canvas` | `#F7F8F8` | 主窗口底色，比纯白柔和，长时间看错误码不刺眼 |
| 卡片底 | `color.bg.surface` | `#FFFFFF` | 故障簇列表、依据卡 |
| 次级底 | `color.bg.surface_alt` | `#F1F4F6` | 表头、工具条、隔行底色 |
| 下沉底 | `color.bg.sunken` | `#EDF1F3` | 进度槽、输入槽 |
| 分隔线 | `color.border.default` | `#E3E7EA` | 1px hairline |
| 强分隔线 | `color.border.strong` | `#C9D2D8` | 控件描边 |
| 主文字 | `color.text.primary` | `#1A1F24` | 不用纯黑 |
| 次要文字 | `color.text.secondary` | `#5B6670` | 说明、时间、来源 |
| 占位文字 | `color.text.muted` | `#98A2AC` | 仅 placeholder 与禁用态 |

### 主色（一个）

| 角色 | 浅色令牌 | 值 | 用途 |
|------|----------|----|------|
| 主色 | `color.primary.base` | `#0891B2` | 选中态、进度、链接、焦点环 |
| 主色·深 | `color.primary.strong` | `#0E7490` | **填充主按钮底色** |
| 主色·浅 | `color.primary.soft` | `#E0F4F7` | 选中行底、检索命中底 |
| 主色上文字 | `color.primary.on` | `#FFFFFF` | 主按钮文字 |

> 为什么分两档：白字对 `#0891B2` 对比度只有 **3.68:1**（不足 4.5:1），对 `#0E7490` 是 **5.36:1**。
> 所以主色本体的亮青只用于描边与底纹，**填充按钮一律用深一档**，这一条由 `tests/test_theme_tokens.py::test_text_contrast_meets_wcag` 守着。

### 语义四色（状态专用，不得挪作装饰）

| 语义 | 浅色令牌 | 值 | 浅底令牌 | 徽标场景 |
|------|----------|----|----------|----------|
| 成功 | `color.semantic.success` | `#067647` | `#E6F4EE` | 已闭环、写回成功 |
| 警告 | `color.semantic.warning` | `#B54708` | `#FDF3E6` | 待确认、模型降级黄条 |
| 危险 | `color.semantic.danger` | `#B42318` | `#FCEDEB` | 采集失败、出处失效、破坏性动作 |
| 信息 | `color.semantic.info` | `#175CD3` | `#EAF1FD` | 提示、说明 |
| 中性 | `color.semantic.neutral` | `#5B6670` | `#EEF1F3` | 采集中断、无先例 |

**用法纪律**：

1. 语义色**不单独承载含义**——状态灯与徽标同时给图标或文字（`已采到` / `采集中断` / `尚未采集`），色盲用户读得出差别。
2. 徽标用「语义色文字 + 浅底 + pill 圆角」，对比度 ≥ 4.9:1，不用饱和色块。
3. 告警语境里红色一律表示危险，不与金融涨跌红绿混用。

### 深色模式（备用，默认关）

`palette.dark` 与浅色**路径一一对应**（`test_light_and_dark_palettes_expose_identical_paths` 保证），切换只改 mode，不改模板：

```python
from ifh.ui.theme import stylesheet
app.setStyleSheet(stylesheet(mode="dark"))
```

默认浅色的理由写在 `docs/ui-stack.md` 决策五：信息科机房常年明亮，浅底核对错误码与报文摘要更省眼。

## 字号、间距与控件尺寸

| 令牌 | 值 | 用途 |
|------|----|------|
| `font.size.2xs` | 11px | 图表轴标签、单位 |
| `font.size.xs` | 12px | 表头、辅助说明、徽标 |
| `font.size.sm` | 13px | **表格正文**（本产品一屏要放三块信息，密度提到 13px） |
| `font.size.base` | 14px | 正文、表单、按钮 |
| `font.size.lg` | 16px | 区块标题 |
| `font.size.xl` | 20px | 页面小节标题 |
| `font.size.2xl` / `3xl` | 26px / 32px | 页面主标题、概览数字 |

行高：标题 1.25，正文 1.5，表格 1.35，数字卡片 1.1。字重只用 400 / 500 / 600（700 以上中文会糊）。

**数字对齐**：错误码、归一错误码、报文摘要、回执号、耗时、条数一律等宽 + `tabular-nums`；Qt 侧用 `QFont::FixedPitch` + `QFont::PreferNoShaping`（等宽字体的每个字形等宽，天然逐字对齐）。

间距以 4 为基数、8 为主格：`4 / 8 / 12 / 16 / 20 / 24 / 32 / 40`。
控件尺寸：`28 / 32 / 44`（小 / 标准 / 大），表格行高 32px，可点击行 44px，表头 40px，侧栏 240px。

**字体栈**（不联网加载，院内网出不去）：

- 正文 / 标题：`PingFang SC → HarmonyOS Sans SC → Source Han Sans SC → Noto Sans CJK SC → Microsoft YaHei`
- 等宽：`SF Mono → JetBrains Mono → Cascadia Mono → Consolas → Menlo`

`theme.py::resolve_font_family()` 从栈里挑本机**确实装了**的字族，QSS 里只写这一个名字。

## 圆角、阴影、层级

- 圆角：控件 6px、卡片 10px、徽标 pill（999px）、输入内边距 4px。
- 分层靠 **hairline + 极轻阴影**，不靠大色块：卡片 `border: 1px solid color.border.default`。
- 阴影令牌（`shadow.sm/md/lg`）供代码层 `QGraphicsDropShadowEffect` 使用——**QSS 不支持 box-shadow**，所以样式表里不用它。

## 七态清单（基线第三条，缺一态即未完成）

| 态 | 落点 | 实现方式 |
|----|------|----------|
| 默认 | `QPushButton` / `QLineEdit` / `QTableView` / `QHeaderView::section` … | 基础规则 |
| 悬停 | `:hover` | 底色转 `color.state.hover`，边框转 `color.border.focus` |
| 按下 | `:pressed` | 底色转 `color.bg.surface_alt`，代码侧再位移 1px（QSS 无 transform） |
| 焦点可见 | `:focus` | 边框加粗到 `focus.ring_width`（2px）+ `color.state.focus_ring`；**禁止 `outline: none` 了事** |
| 禁用 | `:disabled` | 底 `color.state.disabled_bg`、字 `color.state.disabled_fg` |
| 加载 | `[state="loading"]` | 动态属性选择器，按钮转次级底色 + 文字转次要色，图标换转圈 |
| 空与错 | `[variant="empty"]` / `[variant="error"]` / `QFrame#errorBanner` / `QFrame#degradedBanner` | 空态给**下一步动作**（去投递目录放当日流水 / 立即采集一次），错态给**错误码 + 重试入口** |

状态灯三态（已采到 / 采集中断 / 尚未采集）落在 `QLabel[variant="badgeSuccess|Warning|Danger|Info"]`，颜色 + 文字双编码。

## 一屏一个主角

主屏主角是**中栏故障簇列表**（左栏接口目录、右栏处置依据卡都是配角）。因此：

- 每屏只允许一个 `QPushButton[variant="primary"]`（写回确认）；
- 其余动作走 `ghost`（无边框）或 `danger`（破坏性，二次确认）；
- 字号层级不超过四档同时竞争。

## 动效（只三处）

| 令牌 | 时长 | 用在哪 |
|------|------|--------|
| `motion.fast` | 120ms | 按钮、开关、勾选、故障簇行悬停高亮 |
| `motion.base` | 180ms | 悬停态过渡、输入框描边 |
| `motion.panel` | 240ms | 依据卡展开 / 收起（`QPropertyAnimation`） |
| `motion.route` | 320ms | 主窗口视图切换 |

**动效不在样式表里做**：Qt 的 QSS 不支持 `transition` 属性（本机 PySide6 加载时会打印
`Unknown property transition`），所以样式表里不写 transition，动效一律走代码内
`QPropertyAnimation`，时长从令牌取：

```python
from ifh.ui.theme import motion_plan

plan = motion_plan(enabled=True)
plan["panel"]        # 240（毫秒）
anim = QPropertyAnimation(self, b"maximumHeight", self)
anim.setDuration(plan["panel"])
```

缓动：QSS 侧只用 `ease-in-out`（Qt 不支持 `cubic-bezier()`），CSS 对照导出才用 `cubic-bezier(.2,.8,.2,1)`。
`tests/test_theme_tokens.py::test_theme_qss_uses_no_css_only_properties` 会把
`transition / transform / box-shadow / var() / calc()` 这些 Web 专有属性挡在样式表之外，
避免样式表「看着写了、其实被 Qt 忽略」。

### 减少动效降级

Web 端的等价写法是 `prefers-reduced-motion: reduce`；Qt 没有该媒体查询，本项目用**设置项「关闭动效」**（持久化到 `settings` 表）实现等价效果：

```python
from ifh.ui.theme import motion_plan

plan = motion_plan(enabled=False)   # 所有时长归 0
```

界面状态照常切换，只是不再有过渡动画。

## 实测样张

令牌层有没有真的生效，不靠文档说，靠真跑一张图：

```bash
QT_QPA_PLATFORM=offscreen python3 scripts/render_theme_gallery.py --out docs/screenshots
```

产出 `docs/screenshots/theme-gallery-light.png` 与 `theme-gallery-dark.png`：
真实 Qt 窗口离屏渲染，按钮七态、状态徽标、空态、降级黄条、错态横幅都在里面。
若渲染出来还是 Qt 默认皮（蓝底灰按钮），说明令牌没接上——这张图就是验收凭据。
**这两张是令牌层样张，不是主界面截图**；主屏三栏窗口的截图见下一节。

## 主屏骨架（三栏）

主窗口骨架在 `src/ifh/ui/app.py`，由 `scripts/render_ui_skeleton.py` 离屏渲染留证：

```bash
QT_QPA_PLATFORM=offscreen python3 scripts/render_ui_skeleton.py --out out/ui-skeleton
```

```
┌── 顶栏：产品名 / 采集状态灯 / 立即采集 ──────────────────────┐
│ 左栏 240px        │ 中栏（主角）        │ 右栏                │
│ 采集批次 + 状态灯  │ 检索条 + 故障簇表格  │ 处置依据卡 + 写回    │
└──────────────────┴────────────────────┴─────────────────────┘
                 状态栏：批次 / 条数 / 耗时
```

- **中栏是主角**：伸缩权重 中 > 右 > 左；每屏只允许一个 `primary` 按钮
  （确认写回 ITSM），未勾选结论时禁用——模型与程序都不得自动推进状态。
- **三栏各有落点**：左栏 `QListView` + `BatchListModel`，中栏 `QTableView` +
  `ClusterTableModel`（`QAbstractTableModel`，不是 `QTableWidget`），右栏依据卡
  由 `QFrame#panel` 卡片拼成，每条结论都带 `(source_ref, source_line)`。
- **初始焦点给主角**：焦点落在故障簇表，不让工具栏里的次要动作抢走焦点环。
- **七态可单独触发**：`MainWindow.set_ui_state(UiState.X)` 切到默认 / 悬停 /
  按下 / 焦点可见 / 禁用 / 加载 / 空 / 错八种状态，每一态都能单独截出来核对。
- **采集中断不说「首次出现」**：错态与空态的依据卡改为「本次未采全，无法判断
  是不是首次出现」（R8：没采全不等于没发生过）。

### 交互态镜像（为什么截图里的悬停/按下是真的）

离屏渲染无法合成指针事件，所以状态画廊里的悬停与按下用**动态属性**
（`[state="hover"]` / `[state="pressed"]`）复刻同样的视觉处理，按下态额外位移
1px（基线第五节：按下去要有反应）。真实控件的 `:hover` / `:pressed` / `:focus`
规则同时存在，正常运行时以真实指针状态为准；焦点可见与禁用用的是**真实控件状态**，
不是复刻。

### 图标

`resources/icons/` 下 16 个 Lucide 线性 SVG（24×24，`stroke="currentColor"`）。
Qt 的 SVG 渲染器不认 CSS 的 `currentColor`，所以 `src/ifh/ui/icons.py` 在装载时
把它换成**从令牌取到的**颜色——代码里不出现任何裸色值，改配色只改 tokens.json。
图标缺失时抛 `IconError`，不允许退化成没有意义的方块。

### 骨架阶段留证

`out/ui-skeleton/` 下五张真实运行截图（非设计稿）：

| 文件 | 画面 |
|------|------|
| `01-main.png` | 主屏满数据（故障簇列表＝主角） |
| `02-empty.png` | 空态：给下一步动作，不是一句「暂无数据」 |
| `03-error.png` | 错态：错误码 + 重试入口 |
| `04-loading.png` | 加载态：进度条 + 采集中 |
| `05-states.png` | 交互态一览：默认 / 悬停 / 按下 / 焦点可见 / 禁用 |

> 这五张是**骨架阶段**证据，落在 `out/`（运行期目录，发布前清理任务会删）。
> 面向访客的主界面截图由任务 14 采集到 `docs/screenshots/`。

## 图标

用 **Lucide**（MIT）的 SVG，放在 `resources/icons/`，经 `QIcon` 渲染，尺寸跟字号走（14 / 16 / 20）。
**emoji 不得作图标**——`cf_ui_ref.py --audit` 会扫，命中即 error。
装载方式与颜色来源见上文「主屏骨架 → 图标」一节。

## 验收

```bash
# 令牌层自检（21 条）
python -m pytest tests/test_theme_tokens.py -q

# 主屏骨架自检（三栏 / 七态 / 图标 / 离屏渲染）
python -m pytest tests/test_ui_skeleton.py -q

# UI 体检：样式类检查 0 error
python3 ../cf_ui_ref.py --audit .
```

体检里 `NO_VISUAL_EVIDENCE` 一项要到任务 14 采集**真实运行截图**后才清零——本轮不拿设计稿充数。
