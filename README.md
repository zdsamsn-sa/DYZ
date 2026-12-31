# @yzaws_bot 农场每日任务（GitHub Actions 版）

在 GitHub Actions 上自动跑 @yzaws_bot（小姨子-蜜桃酱）的农场：签到、收菜、施肥、购种、播种、偷菜。

## 每轮做什么

1. Telethon（MTProto）登录，给机器人发 `/checkin` 签到（送 1-5GB 流量 + 1-3 袋肥料）
2. RequestWebView 现场生成 initData，再 GET `https://cd.sd/farm-game` 建会话（拿 Cookie 和 CSRF token）
3. `harvest-all` 一键收菜
4. 施肥：用签到送的肥料给生长中的地块减 2 小时，能催熟就立刻再收一次
5. 购种：有空地但没种子时，从小程序商店用流量兑换种子（只买“收获 GB > 单价 GB”的，受单轮预算和保底余额限制）
6. 播种：按 `FARM_CROP` 选作物种满空地
7. 偷菜：逛邻居，跳过保护中 / 已偷过 / 被偷光的地块，进一家偷光再换一家，直到 5 次用完
8. 算下次成熟时间；配了 `WORKFLOW_PAT` 时自动改写 workflow 的成熟定时

## 2026-12-31 修复了什么

- 后端加了 CSRF：不先建会话直接 POST 会报 `CSRF 校验失败`，现在先 GET 小程序页拿 Cookie 和 token，失败自动重建一次
- 签到从 12 月下旬起不再送种子，种子只能在商店用流量兑换；旧脚本不会购种，所以地一直空着。新增自动购种
- 播种接口现在必须传 `cropId`（露珠青莲 `dew_lotus` 8h 收 2.5GB / 月华宝莲 `lotus` 20h 收 5GB），种子数量改看 `seedBag`
- 新增自动施肥（`/farm/api/fertilize`），肥料不再闲置
- 偷菜跳过 🛡️ 保护中的地块，连续 6 家没菜才收工（旧版 2 家就停，导致 5 次偷菜一次没用）
- 后端返回非 2xx 时也读取 JSON 里的错误信息，不再直接抛 HTTP 异常
- workflow：加并发锁、超时、23:15 第二次兜底，actions 升级到 Node 24 版本

## 部署

Settings → Secrets and variables → Actions 里配：

| Secret | 必填 | 说明 |
| --- | --- | --- |
| `TG_API_ID` / `TG_API_HASH` | 是 | https://my.telegram.org/apps 创建应用得到 |
| `TG_SESSION_STRING` | 是 | 下面脚本导出的 Telethon 会话 |
| `WORKFLOW_PAT` | 否 | fine-grained token，只选本仓库，Contents + Workflows 读写；配了才会按成熟时间自动加跑 |

可调参数在 `.github/workflows/farm-daily.yml` 的 `env` 里：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `FARM_CROP` | `auto` | `auto`：有 WORKFLOW_PAT 时种露珠青莲，否则种月华宝莲；也可写死 `dew_lotus` / `lotus` |
| `FARM_FERTILIZE` | `1` | 自动施肥 |
| `FARM_BUY_SEEDS` | `1` | 自动购种（花可用流量） |
| `FARM_BUY_MAX_GB` | `10` | 每轮购种最多花多少 GB |
| `FARM_MIN_BALANCE_GB` | `20` | 购种后至少保留的可用流量 |
| `FARM_DEBUG` | 关 | 设 `1` 打印接口原始返回 |

### 导出 TG_SESSION_STRING（跑一次就行）

```python
import asyncio
from telethon import TelegramClient
from telethon.sessions import StringSession

API_ID = int(input("api_id: "))
API_HASH = input("api_hash: ").strip()

async def main():
    async with TelegramClient(StringSession(), API_ID, API_HASH) as c:
        await c.start()
        print(c.session.save())

asyncio.run(main())
```

**这几个值只放 Secrets，不要提交进仓库或贴到聊天里。**

## 运行时间

- 每天 11:15 和 23:15 北京时间各一轮（GitHub 定时经常晚几小时）
- 配了 WORKFLOW_PAT 时，每轮跑完把“下次成熟”那行 cron 改成成熟后 2 分钟
- 也可以在 Actions 页点 Run workflow 手动跑

## 常见问题

- `CSRF 校验失败`：会自动重建会话重试；还失败说明后端又改了，开 `FARM_DEBUG` 看返回
- `RequestWebView 返回里没有 tgWebAppData`：Telegram 会话失效，重新导出 `TG_SESSION_STRING`
- `购种：… 不划算，跳过`：种子涨价到超过收获量时自动停买
- `跳过更新成熟定时`：没配 `WORKFLOW_PAT`，只靠每日两轮兜底
