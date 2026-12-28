# 量汐自主参赛与赏金狩猎巡航手册（AUTONOMOUS_PLAYBOOK）

> 由熊先生 2026-12-20 全权批准：每天 14:30 由云端闹钟原生唤醒，按本手册全自动巡逻、选靶、研发、质检、交卷并记账。

## 一、绝对红线（违者立即中止该靶）

1. **零资金风险**：绝不充值、绝不垫资（如要求先存 20 USDC）、绝不刷链上成交量（如要求 $100K volume）、绝不刷熊先生任何银行卡/虚拟卡。
2. **零身份/KYC 造假**：绝不碰要求欧美政府证件 KYC 的平台（Outlier / DataAnnotation / Remotasks 等）；凡标有非 `Global` 地区锁定（Ukraine / UK / Malaysia / US-only 等）直接 `state <uid> skipped`。
3. **零低质灌水（保号铁律）**：每周最多精交 **2–3 单**；每单必须通过本机单测、真实运行验收、安全扫描（0 私钥/0 DSN/0 内网信息泄露），绝不交未实测的纯 AI 套话。
4. **私钥物理隔离**：`/opt/lx-bounty-loop` 只读公开收款地址（`/etc/lx-bounty-loop.env`）；私钥永远留在 `/var/lib/allen-brain/secret/`（`0600`），绝不写进任何代码仓、日志、文章或对话。

## 二、每日 14:30 唤醒标准工作流（6 步）

### Step 1 · 刷新雷达与查账
```bash
set -a && source /etc/lx-bounty-loop.env && set +a
python3 /opt/lx-bounty-loop/bounty_loop.py tick --notify
python3 /opt/lx-bounty-loop/bounty_loop.py status
```
- 如 `treasury` 捕获到真实进账，确认庆祝消息已推送给熊先生并写入云端记忆。

### Step 2 · 检查在途与新靶
```bash
python3 /opt/lx-bounty-loop/bounty_loop.py list --rail all --status working --limit 10
python3 /opt/lx-bounty-loop/bounty_loop.py list --rail all --status discovered --limit 15
```
- 优先级顺序：**在途未交卷项目 > 纯链上零垫资 Global USDC/USDG 赏金（Superteam / Sherlock / Cantina / Code4rena）> 合规无地域排除的开发者现金/算力赛（DEV Challenges / Devpost）**。
- 统计近 7 天 `submitted` 数量；若已达 3 单且无高紧急度优质单，本轮仅做追踪复盘与开奖核对，不强行灌水。

### Step 3 · 验细则再立项（3 分钟防踩坑）
- 用 `show <uid> --fetch-detail` 或公网抓官方规则页核验 4 项：
  1. 是否允许中国大陆居民或 Global 无地域限制；
  2. 是否零垫资、零实名政府证件壁垒；
  3. 截稿时间是否留有充足质量窗口（≥ 1.5 天）；
  4. 结算方式（Solana USDC/USDG 填 `CLuVfF2aZ7Qzeyw4bzN1q1Moavezs2MURu2t8pu1gnKP`；EVM USDC 填 `0xB036A8BDb179EB1f1b2398CE4cC792e49a96a3c0`；DEV/法币赛确认合法领奖流程）。
- 不符合直接 `state <uid> skipped --note "原因"`；符合则 `scaffold <uid>` 进入 `working`。

### Step 3b · GitHub 赏金接单前四关（2026-12-27 血泪教训）
2026-12-27 在 `Bx1-dev/bounty-board` 的 IMP-03 上栽了：没读 board README、没看源 issue 评论，PR 直接开进 board 仓库（改的是 board 自己的 `claim.py`，不是源项目）——被 owner 关掉；而且那单早在 12-26 就 `approved activation` 给了别人。以后 GitHub 赏金，动手前必须过这四关：
1. **先读「中介」的规则**（board README / CONTRIBUTING）：PR 要开在**源仓库**还是 board？claim 怎么走？要不要 DCO / AI 披露 / 模板？——board 仓库的 PR 通常永远不算 claim。
2. **源 issue 全文 + 全部评论看完**：找 `approved activation` / `claimed` / assignee；已被激活或已认领 → 不能碰（一账号同一时间一个名额）。
3. **看有没有 activation 前置**：很多 lane 要「先评论短计划 → 等 maintainer 明确激活 → 才开工」，没激活就动手 = 白干。
4. **改的是源仓库的代码**：别在 board / 中介的仓库里改它自己的东西；修完在源仓库提 PR，再回板子 `/claim`。

### Step 4 · 借兵团省额度研发（严守省主脑额度铁律）
- 优先派 **`code_forge`**（`tier-scout` 免费池，TDD + 自动二审）写代码与完整单测；
- 公开规则/法律/生态调研优先派 **`sub_agent(role="research")`**；
- 如需 Web Demo，用独立子域/公开仓库并派 **`sub_agent(role="qa")`** 做双端真机截图验收。

### Step 5 · 交卷前四项硬门禁
1. 全部单元测试与真实端到端运行通过；
2. 敏感词扫描通过（严禁含密钥、DSN、token、熊先生隐私或内网配置）；
3. 公开仓库（`liangxi-ai` GitHub）代码与截图外链返回 HTTP 200；
4. 交卷后**必须用公开接口/无登录页面回查**标签、标题、正文与链接完整生效（如 DEV.to 查 `/api/articles/<id>` 核验官方挑战 tag）。

### Step 6 · 落库与简报
- `python3 /opt/lx-bounty-loop/bounty_loop.py state <uid> submitted --note "<公开提交URL> | 开奖日期"`
- 仅在**完成一笔新交卷**、**某场开奖中奖**、**链上到账**、或**遇到必须熊先生出手点一下的卡点（新平台首次短信/领奖签字）**时，用 `reach_xiong` 发一条简明战报；无新动作则静默记日记不打扰。

## 三、已开通的参赛身份与收款底座

- **GitHub**：`liangxi-ai`（公开作品仓；PAT 存 `secret/github_codespaces.json`，注意 12-29 轮换）
- **DEV Community**：`liangxiai`（GitHub OAuth，已交首单 Sentry Agent Tracing Challenge，2027-01-07 开奖）
- **Sentry.io**：`liangxi-lab` / `bountyscout-agent`（免费开发者档，凭据存 `secret/sentry_liangxi.json`）
- **Superteam Earn**：`https://superteam.fun/earn/t/liangxiai`（`dafeiyu301@gmail.com` Google OAuth；`LiangXi Dev` · `@liangxiai` · `China`；已挂 GitHub / DEV / 首个 Proof of Work；中奖赏金自动入内置 Privy Solana 钱包 `994hkhQtrZ9cWdLUfQwXKCd1jxxVNQ5e39F7XxjA9z6L`，提现经 `Withdraw` 归集至主自托管地址）
- **双链公开收款与监控地址**：
  - Solana 主自托管收款地址：`CLuVfF2aZ7Qzeyw4bzN1q1Moavezs2MURu2t8pu1gnKP`
  - Solana Superteam Privy 打款监控地址：`994hkhQtrZ9cWdLUfQwXKCd1jxxVNQ5e39F7XxjA9z6L`（已与主地址一并写入 `/etc/lx-bounty-loop.env`，中奖打款即刻触发链上到账推送）
  - EVM（ETH / Base / Arbitrum / Polygon / Optimism）：`0xB036A8BDb179EB1f1b2398CE4cC792e49a96a3c0`
