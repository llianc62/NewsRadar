# 热点新闻页切换层级自动清除新闻源筛选

日期：2026-12-04 · Item #31 · 状态：已与主人敲定

## 1. 背景与痛点

热点新闻页 `/hot-news` 有「层级 tier」和「新闻源 source」两级筛选。tier 是单选，source 是多选，且 source 在结构上严格归属于唯一一个 tier（`news/crawler.py:268 _build_source_tiers`：每个 source 在配置里固定一个 tier）。

现状：`control_deck.html` 的 `toggleTier` 只改 `tier` 参数，对已选的 `source` 参数不管。于是「Tier 1 → 选源 → 切 Tier 2」之后，URL 里仍残留 Tier 1 的 source，后端把 tier 和 source 做 AND 交集，新层级必然空结果，用户得手动去「当前筛选」逐个点掉旧源。

## 2. 目标与非目标

**目标**：切换层级时，自动清掉不再属于新层级的新闻源，消除「切层级后残留旧源导致空结果」。

**非目标**
- keyword（主题）不参与级联（主人已定）：keyword 与 tier 是软多对多（同一关键词可跨层级），非严格父子，残留交给空状态页 + 手动「清除全部」兜底。
- sentiment / search 不动：sentiment 值集合固定（利好/中性/利空）永不失效；search 独立于层级。
- source ↔ keyword 等平级维度之间的相互失效：软交叉，不做级联。
- 不做服务端交集 / URL 规范化：外部或历史 URL 直接带非法组合进来的防御，不在本次范围。

## 3. 总体技术结构

纯前端改动，只动 `web/templates/components/control_deck.html` 里的 `toggleTier` 一个函数。切换时读 URL 里当前的 tier，与新值比较，决定是否清 `source` 参数。

## 4. 备选与取舍

- **A（选定）**：切到具体层级即清空 source。最简单，且与「source 严格 1:1 归属 tier」一致——切到具体层级时旧源必然全部失效，所以「清空」与「只清失效的」结果完全等价，不需要维护 source→tier 映射。
- **B：只清失效 source、保留仍有效的**（「全部」下混选多个层级源、再收窄到某层级时保留属于该层级的源）。更精细，但前端需要知道 source→tier 映射（后端 source_options 目前只回传 source_name/cnt，不含 tier），改动更大。主人的场景用不上，放弃。
- keyword 是否参与级联：讨论后主人定「不参与」（见非目标），与「硬父子才清、软交叉不动」原则一致。

## 5. 技术上下文

- `web/templates/components/control_deck.html:200-207` `toggleTier`：现状只 set/delete `tier`。
- `web/news.py:242` `tier_filter = tier if tier and tier > 0 else None`：tier 缺席或 0 即「全部」。
- `news/crawler.py:268-277` `_build_source_tiers`：source → tier 的 1:1 归属来源。
- 仓库无 JS 测试基建（pytest），验证用 Node 自检脚本 + 读回确认。

## 6. 边界与错误处理

四种转移场景，都在 `toggleTier` 内用 `params.get('tier') || '0'` 与 `String(tierValue || '0')` 比较实现：

1. 切到不同具体层级 → 清 source。
2. 切到「全部」（tier 缺席/0）→ 保留 source。
3. 重复点击当前层级（层级没变）→ 不动（不加「层级是否真的变了」判断会误清，必须加）。
4. 「全部」→ 具体层级 → 清 source。

## 7. 风险与遗留

- 外部/历史 URL 直接带非法组合（`tier=2` + Tier 1 的 source）进来：前端级联拦不住，本次不做服务端交集；如将来需要再加（防御纵深）。
- 空状态页文案是日期专属（「该时间范围内暂无新闻」），当空结果由筛选导致时会误导，本次不修（单列）。
- keyword 不参与级联的后果已与主人确认接受：切层级后旧主题可能仍让新层级空结果，靠空状态页兜底。
