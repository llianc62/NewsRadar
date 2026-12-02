# 修复失效 RSS 源：36氪 / 界面财经 / 市场监管总局

## 背景与痛点
2026-12-03 实测全量 28 个 RSS feed，3 个「开着但失效」：36氪（RSSHub 路由 bug）、界面财经（反爬 403）、市场监管总局（路由空），持续报失败、不产出内容。

## 目标 / 非目标
目标：36氪、界面财经换可用路由继续抓取；市场监管总局确认无替代后关闭；NewsRadar 不再对它们报失败。
非目标：不迁移 RSSHub 实例、不自建爬虫、不动 tier/priority 档位。

## 方案（主人已定）
| 源 | 处置 |
| 36kr-news | url 换 /36kr/hot-list（24小时热榜） |
| jiemian-finance | url 换 /jiemian/lists/800（财经频道） |
| samrdprc | enabled false（关闭） |

## 备选与取舍（已实测核验）
36氪：newsnow 无此源（id=36kr 报 Invalid source id）；官方 feed 被 Cloudflare 拦；/36kr/newsflashes（快讯）与 /36kr/hot-list（热榜）均可用，选 hot-list 最贴原「资讯长文」定位。
界面：换实例 rsshub.app 同样 403；实测 /jiemian/lists/800 返回 16 条正常财经内容，选 800，比原首页更贴财经定位。
市场监管：RSSHub 所有 samrdprc 路由均空（0 item），总局主站 samr.gov.cn 无 RSSHub 路由，无替代，关闭。

## 技术上下文
改动仅在 config/config.yaml 的 crawler.rss.sources 列表三处源条目，不涉及代码逻辑。源 id/name 不变，parser、黑名单等按 id 匹配的均不受影响。

## 边界与错误处理
samrdprc 关闭后仍在 notification.black_list，无需动该列表。验证：config 可加载、无其他文件硬编码旧 url、rss 相关测试不挂。

## 风险与遗留
公共实例固有风险：hot-list / lists/800 未来可能因站点改版或反爬再次失效。
