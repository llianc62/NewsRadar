# 实施计划：hot-news 切换层级自动清除新闻源筛选

**目标一句话**：`toggleTier` 在「切到具体层级且层级确实变了」时清空 `source` 参数；切「全部」或层级没变则不动。

**方案两三句**：只改 `web/templates/components/control_deck.html` 的 `toggleTier` 一个函数——读当前 tier 与新值比较，分支决定是否 `params.delete('source')`。纯前端，无后端改动。

**设计文档**：`docs/specs/2026-12-04-hot-news-tier-source-cascade.md`（与本计划同仓库，两份都要看）。

## 全局约束（主人已定 / 设计文档逐条抄录）

- 只做 tier → source 级联；keyword / sentiment / search 永不动。
- source 严格 1:1 归属 tier，切到具体层级时旧源全部失效，「清空」等价于「只清失效的」。
- 重复点击当前层级 = no-op，不得清 source。
- 切到「全部」（tier 缺席或 0）保留 source。
- 未经协调者（阿梁）验收，不得合并进 master。

## 任务 1：改 toggleTier

文件 `web/templates/components/control_deck.html`，当前函数在第 200-207 行。把整个函数（含其上注释行）替换为：

```js
// ── 层级 toggle：切到具体层级且层级变了 → 清掉该层级下已失效的新闻源 ──
function toggleTier(tierValue) {
  var params = new URLSearchParams(window.location.search);
  var current = params.get('tier') || '0';
  var next = String(tierValue || '0');
  if (next === '0') {
    params.delete('tier');           // 全部：保留已选新闻源
  } else {
    if (next !== current) params.delete('source');  // 切到别的具体层级 → 清源
    params.set('tier', next);
  }
  params.set('page', '1');
  window.location.search = params.toString();
}
```

只改这一个函数，其余（`toggleKeyword` / `toggleSource` / `toggleSentiment` / `clearAllFilters`）一律不动。

验证：`grep -n "function toggleTier" -A 12 web/templates/components/control_deck.html` 读回，确认函数体与上面逐字一致。

## 任务 2：Node 自检（验证意图）

Node v24 可用。用下面脚本把四种转移场景的 `source` 结果断言出来。脚本复刻 `toggleTier` 的决策逻辑：输入「当前 URL 的 query」和「点击的 tier 值」，输出操作后 query 里是否仍含 `source`：

```js
function apply(currentQuery, tierValue) {
  var params = new URLSearchParams(currentQuery);
  var current = params.get('tier') || '0';
  var next = String(tierValue || '0');
  if (next === '0') {
    params.delete('tier');
  } else {
    if (next !== current) params.delete('source');
    params.set('tier', next);
  }
  return params.getAll('source').length > 0;
}
const assert = require('assert');
assert.strictEqual(apply('tier=1&source=新华网', '2'), false); // 切不同具体层级 → 清
assert.strictEqual(apply('tier=1&source=新华网', '0'), true);  // 切「全部」 → 保留
assert.strictEqual(apply('tier=1&source=新华网', '1'), true);  // 重复点当前层级 → 保留
assert.strictEqual(apply('source=新华网', '2'), false);        // 「全部」→具体层级 → 清
assert.strictEqual(apply('tier=1', '2'), false);              // 无 source 切层级 → 仍无
console.log('ok');
```

把上面代码存成临时文件 `/tmp/toggle_tier_check.js`（**不要放进仓库**），运行 `node /tmp/toggle_tier_check.js`，期望输出 `ok`。跑完删除临时文件。

## 任务 3：提交与报告

1. `git add web/templates/components/control_deck.html`，提交信息 `fix(web): hot-news 切层级自动清新闻源（toggleTier 级联）`，按仓库署名规范加 Co-Authored-By 行。
2. **不合并 master、不开 PR**，报告以下内容回协调者（阿梁）：
   - 分支名、commit hash
   - Node 自检输出（应为 `ok`）
   - `git diff master...HEAD --stat`

## 执行时问协调者的情况

- 若 `grep` 读回发现 `toggleTier` 函数行号与文档所述（200-207）不符，或模板里还有别处引用 `toggleTier` / 手拼 tier URL，先报协调者再改。
- 若 Node 自检任何一条断言失败，说明逻辑与设计不符，停下报告，不要自行改逻辑。
