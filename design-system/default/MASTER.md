# Design System Master File

> ⚠️ **本文件已被改写，仅作生成过程留档。**
> 生成器给出的 cyberpunk 深绿 + 霓虹红配色、Orbitron / JetBrains Mono 字体，
> 与 `uis/UI_BASELINE.md` 第四节（禁霓虹与饱和原色）和第二节（中文系统字体栈）冲突，
> **不得照此实现**。实际生效的设计系统是：
>
> - 令牌真源：`design-system/default/tokens.json`（已按基线改写）
> - 样式模板：`theme.qss`（占位符注入）
> - 设计系统说明：`docs/DESIGN.md`
>
> 改配色只改 tokens.json；`tokens.css` 由 `src/ifh/ui/theme.py::render_css()` 导出。

> **LOGIC:** When building a specific page, first check `design-system/pages/[page-name].md`.
> If that file exists, its rules **override** this Master file.
> If not, strictly follow the rules below.

---

**Project:** 接口故障处置系统
**Generated:** 2026-11-23 21:14:33
**Category:** Status Page / Incident Management
**Token files:** `tokens.json` (W3C Design Tokens Community Group JSON).
**CSS variables:** `tokens.css` (`:root` custom properties).
Token files are master-level only; `--page` overrides do not emit tokens.
**Design Dials:** Variance 5/10 (Balanced / Modern) | Motion 4/10 (Standard) | Density 7/10 (Standard)

---

## Global Rules

### Color Palette

| Role | Hex | CSS Variable |
|------|-----|--------------|
| Primary | `#16A34A` | `--color-primary` |
| On Primary | `#000000` | `--color-on-primary` |
| Secondary | `#22C55E` | `--color-secondary` |
| On Secondary | `#0F172A` | `--color-on-secondary` |
| Accent/CTA | `#DC2626` | `--color-accent` |
| On Accent/CTA | `#FFFFFF` | `--color-on-accent` |
| Background | `#0F172A` | `--color-background` |
| Foreground | `#F8FAFC` | `--color-foreground` |
| Card | `#111827` | `--color-card` |
| Card Foreground | `#F8FAFC` | `--color-card-foreground` |
| Muted | `#1E293B` | `--color-muted` |
| Muted Foreground | `#CBD5E1` | `--color-muted-foreground` |
| Border | `#334155` | `--color-border` |
| Destructive | `#DC2626` | `--color-destructive` |
| On Destructive | `#FFFFFF` | `--color-on-destructive` |
| Ring | `#16A34A` | `--color-ring` |

**Color Notes:** Operational green + incident red + maintenance amber

### Typography

- **Heading Font:** Orbitron
- **Body Font:** JetBrains Mono
- **Mood:** cyberpunk, neon, glitch, hud, sci-fi, dark, matrix green, magenta, chamfered, tactical
- **Google Fonts:** [Orbitron + JetBrains Mono](https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500&family=Orbitron:wght@700;900&display=swap)

**CSS Import:**
```css
@import url('https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500&family=Orbitron:wght@700;900&display=swap');
```

### Spacing Variables

*Density: 7/10 — Standard*

| Token | Value | Usage |
|-------|-------|-------|
| `--space-xs` | `4px` / `0.25rem` | Tight gaps |
| `--space-sm` | `8px` / `0.5rem` | Icon gaps, inline spacing |
| `--space-md` | `16px` / `1rem` | Standard padding |
| `--space-lg` | `24px` / `1.5rem` | Section padding |
| `--space-xl` | `32px` / `2rem` | Large gaps |
| `--space-2xl` | `48px` / `3rem` | Section margins |
| `--space-3xl` | `64px` / `4rem` | Hero padding |

### Shadow Depths

| Level | Value | Usage |
|-------|-------|-------|
| `--shadow-sm` | `0 1px 2px rgba(0,0,0,0.05)` | Subtle lift |
| `--shadow-md` | `0 4px 6px rgba(0,0,0,0.1)` | Cards, buttons |
| `--shadow-lg` | `0 10px 15px rgba(0,0,0,0.1)` | Modals, dropdowns |
| `--shadow-xl` | `0 20px 25px rgba(0,0,0,0.15)` | Hero images, featured cards |

---

## Component Specs

### Buttons

```css
/* Primary Button */
.btn-primary {
  background: #DC2626;
  color: #FFFFFF;
  padding: 12px 24px;
  border-radius: 8px;
  font-weight: 600;
  transition: all 200ms ease;
  cursor: pointer;
}

.btn-primary:hover {
  opacity: 0.9;
  transform: translateY(-1px);
}

/* Secondary Button */
.btn-secondary {
  background: transparent;
  color: #16A34A;
  border: 2px solid #16A34A;
  padding: 12px 24px;
  border-radius: 8px;
  font-weight: 600;
  transition: all 200ms ease;
  cursor: pointer;
}
```

### Cards

```css
.card {
  background: #0F172A;
  border-radius: 12px;
  padding: 24px;
  box-shadow: var(--shadow-md);
  transition: all 200ms ease;
  cursor: pointer;
}

.card:hover {
  box-shadow: var(--shadow-lg);
  transform: translateY(-2px);
}
```

### Inputs

```css
.input {
  padding: 12px 16px;
  border: 1px solid #E2E8F0;
  border-radius: 8px;
  font-size: 16px;
  transition: border-color 200ms ease;
}

.input:focus {
  border-color: #16A34A;
  outline: none;
  box-shadow: 0 0 0 3px #16A34A20;
}
```

### Modals

```css
.modal-overlay {
  background: rgba(0, 0, 0, 0.5);
  backdrop-filter: blur(4px);
}

.modal {
  background: white;
  border-radius: 16px;
  padding: 32px;
  box-shadow: var(--shadow-xl);
  max-width: 500px;
  width: 90%;
}
```

---

## Style Guidelines

**Style:** Dark Mode (OLED)

**Keywords:** Dark theme, low light, high contrast, deep black, midnight blue, eye-friendly, OLED, night mode, power efficient

**Best For:** Night-mode apps, coding platforms, entertainment, eye-strain prevention, OLED devices, low-light

**Key Effects:** Minimal glow (text-shadow: 0 0 10px), dark-to-light transitions, low white emission, high readability, visible focus

### Page Pattern

**Pattern Name:** Real-Time / Operations Landing

- **Conversion Strategy:** Offer a demo or sandbox and show trust signals. Label telemetry as live only when backed by a current source, with update time and stale state. Provide pause/hide or update-frequency controls for tickers and previews, stop offscreen/hidden work, support keyboard controls, and render a static final snapshot under reduced motion.
- **CTA Placement:** Primary CTA in nav + After metrics
- **Section Order:** Hero (product + live preview or status) > Key metrics/indicators > How it works > CTA (Start trial / Contact)

---

## Motion

**Stagger List** (Standard) — Trigger: load or scroll | Duration: 300-450ms | Easing: `back.out(1.4)`

```js
gsap.from('.grid-item', { opacity: 0, scale: 0.92, y: 16, duration: 0.4, stagger: { each: 0.06, from: 'start', grid: 'auto' }, ease: 'back.out(1.4)' });
```

**Framework notes:** grid: 'auto' lets GSAP infer rows/columns from a CSS grid layout for a natural wave stagger; Use matchMedia('(prefers-reduced-motion: reduce)') to skip non-essential motion and render the final state immediately

- ✅ Combine with from: 'center' for a bento-grid layout to draw the eye inward first
- ❌ Don't use back.out on dense data tables; the overshoot reads as sloppy on informational UI
- ⚡ Group DOM writes; avoid interleaving layout reads (getBoundingClientRect) between staggered tweens

---

## Anti-Patterns (Do NOT Use)

- ❌ Slow dashboards
- ❌ decorative charts
- ❌ hidden error states

### Additional Forbidden Patterns

- ❌ **Emojis as icons** — Use SVG icons (Heroicons, Lucide, Simple Icons)
- ❌ **Missing cursor:pointer** — All clickable elements must have cursor:pointer
- ❌ **Layout-shifting hovers** — Avoid scale transforms that shift layout
- ❌ **Low contrast text** — Maintain 4.5:1 minimum contrast ratio
- ❌ **Instant state changes** — Always use transitions (150-300ms)
- ❌ **Invisible focus states** — Focus states must be visible for a11y

---

## Pre-Delivery Checklist

Before delivering any UI code, verify:

- [ ] No emojis used as icons (use SVG instead)
- [ ] All icons from consistent icon set (Heroicons/Lucide)
- [ ] `cursor-pointer` on all clickable elements
- [ ] Hover states with smooth transitions (150-300ms)
- [ ] Light mode: text contrast 4.5:1 minimum
- [ ] Focus states visible for keyboard navigation
- [ ] `prefers-reduced-motion` respected
- [ ] Responsive: 375px, 768px, 1024px, 1440px
- [ ] No content hidden behind fixed navbars
- [ ] No horizontal scroll on mobile

---

## 医院场景覆盖（`uis/UI_BASELINE.md` 优先，覆盖上方通用建议）

上面是通用生成结果，进入本项目前按以下条款改写。**逐条确认，不适用的写理由。**

### 必须改写的项

| 项 | 通用生成 | 本项目取值 |
|---|---|---|
| 主色 | 常为 `#2563EB` 这类通用蓝 | 取机构识别色；饱和度控制在 60% 以下；主色只用于主按钮、选中态、关键数据 |
| 强调色 | 常为亮橙 `#EA580C` | 至多保留一个，且不得用于装饰；告警一律走语义四色 |
| 背景 | `#F8FAFC` 冷白 | `#F7F8F8`；卡片 `#FFFFFF`，靠 hairline + 轻阴影分层 |
| 正文色 | `#1E293B` | `#1A1F24`；次要文字 `#5B6670`；占位 `#98A2AC` |
| 字体 | 常见 Fira Code 等技术感字体 | 中文落到 PingFang SC / HarmonyOS Sans / Source Han Sans / Microsoft YaHei；等宽只用于编码与数字列 |
| 语义色 | 单一 destructive | 四色齐全：danger `#B42318`、warning `#B54708`、success `#067647`、info `#175CD3` |
| 字号 | 常见 16px 起 | 界面基数 14px；阶梯 11/12/13/14/16/20/26/32；正文不小于 12px |
| 间距 | 4/8/16/24 | 保留，但表格行高按 36/32/44 三档 |

### 必须补齐的令牌（通用生成常为空）

- `--font-mono`：表格数字列与编码列
- `--radius-sm/md/lg`：4 / 6 / 10
- `--shadow-1/2/3`：卡片、弹层、模态三级，禁止超过三级
- `--dur-1..4` 与 `--ease-in/out/inout`：120/180/240/320ms
- `--ring`：焦点环颜色，与主色不同或加深一档

### 三条红线

1. 代码里除 `0`、`1px`、`100%` 外不得出现裸值，一律走令牌。
2. 每个可交互元素必须有焦点可见样式，`outline: none` 后必须补替代方案。
3. Web 端必须有 `prefers-reduced-motion` 降级；Qt 端必须有 `theme.qss` 覆盖十类以上控件。

### 验收

```bash
python3 cf_ui_ref.py --audit <项目根>
```

未通过项逐条修，不通过的交付视为未完成。
