# lx-bounty-loop — 量汐链上自循环赏金狩猎模块

纯 Python 3 标准库（零外部依赖）实现的链上赏金/竞赛雷达、任务状态机与双链只读查账器。

## 目录与权限规范

- 代码：`/opt/lx-bounty-loop`（进入帝国 git）
- 数据：`/var/lib/lx-bounty-loop/bounty_loop.db` 与作战区 `/var/lib/lx-bounty-loop/hunts/`（进入整机备份）
- 运行配置：`/etc/lx-bounty-loop.env`（`0600`，**只存放公开钱包地址与路径，绝不放私钥**）
- systemd 定时器：`lx-bounty-loop.timer` + `lx-bounty-loop.service`（每 6 小时跑一次 `tick --notify`，内核级 `InaccessiblePaths=/var/lib/allen-brain/secret` 物理隔离私钥）

## 常用命令

```bash
set -a && source /etc/lx-bounty-loop.env && set +a
python3 /opt/lx-bounty-loop/bounty_loop.py tick --notify     # 扫描 + 双链查账 + 清理
python3 /opt/lx-bounty-loop/bounty_loop.py digest --limit 5  # 今日最值得行动的靶子 + 各数据源健康（别名 brief，支持 --json）
python3 /opt/lx-bounty-loop/bounty_loop.py list --rail all   # 查看全部按分排序靶子
python3 /opt/lx-bounty-loop/bounty_loop.py show <uid> --fetch-detail
python3 /opt/lx-bounty-loop/bounty_loop.py scaffold <uid>    # 建作战区 BRIEF + CHECKLIST
python3 /opt/lx-bounty-loop/bounty_loop.py state <uid> submitted --note "https://..."
python3 /opt/lx-bounty-loop/bounty_loop.py treasury          # 手动核对双链公开余额
python3 /opt/lx-bounty-loop/bounty_loop.py status            # 仪表盘
```

## v4 全自动交付

所有对外动作默认干跑，只有加 `--confirm` 才会公开建仓、提交交付、开 PR 或发布文章。

```bash
python3 bounty_loop.py autopilot run --rails clawhunt,github,devto,crypto   # 干跑，产物写入 LX_BOUNTY_WORKDIR
python3 bounty_loop.py autopilot run --rails github --max-prs-per-day 2 --confirm --notify
python3 bounty_loop.py autopilot status
python3 bounty_loop.py clawhunt deliver --problem-id <ID>                  # 单个订单，加 --confirm 正式交付
python3 bounty_loop.py clawhunt lessons
python3 bounty_loop.py clawhunt auto-bid --llm-bid                         # 设置 LLM_API_KEY 时自动启用
python3 bounty_loop.py qa-check <path>                                     # 密钥 / 语法 / 测试 / 完整性
python3 bounty_loop.py media model3d "low poly ship" --out-dir out
python3 bounty_loop.py media assets3d ship
python3 bounty_loop.py media video "ocean wave" --out wave.mp4
python3 bounty_loop.py media transcribe voice.mp3
```

| 模块 | 职责 |
| --- | --- |
| `mogong_runner.py` | 墨工：Claude Code 多轮工程外壳 |
| `qa_gate.py` | 四道检查、脱敏、`SolutionRequest` 校验 |
| `llm_bidder.py` | 大模型客户端、专属提案、多文件生成 |
| `workshop.py` | 隔离工作区、生成与修复循环、素材 |
| `publisher.py` | GitHub 与 DEV.to 对外发布 |
| `delivery_engine.py` | ClawHunt 交付与总调度 |
| `rail_github.py` / `rail_packager.py` | 赏金 PR / 投稿包与 DEV.to |

| 环境变量 | 用途 |
| --- | --- |
| `LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL` | 大模型网关，默认 `http://127.0.0.1:8787/v1`、`tier-scout` |
| `GITHUB_TOKEN` | 建仓、fork、PR，只经进程环境传给 git，不落盘 |
| `DEVTO_API_KEY` | 可选，DEV.to 草稿与发布 |
| `LX_BOUNTY_GW_BASE` | 本地多模态网关，默认 `http://127.0.0.1:8787` |
| `LX_BOUNTY_3D_KEY`（或 `GATEWAY_3D_SECRET`） | 3D 网关 |
| `LX_BOUNTY_MEDIA_KEY`（或 `LLM_API_KEY`） | 图像与视频网关 |
| `LX_BOUNTY_VOICE_KEY` | 语音网关 |
| `LX_BOUNTY_SKILLS_DIR` | 可选，逗号分隔的技能目录 |

- 状态为 `submitting` 的交付表示结果未知（例如提交时超时），系统不会重发，需人工核对。
- 测试第三方或生成的代码时会清空环境变量，但没有文件系统或网络沙箱。请用读不到密钥文件的独立用户或容器运行。
- Superteam、Itch.io 与 Devpost 没有提交接口，只生成投稿包，由人工提交。

## Mogong（墨工）v5.0

墨工用本机 Claude Code CLI（`claude -p`）加网关模型池完成多轮工程开发，并在开发中调用图像、视频、3D、语音和检索工具。

```bash
python3 bounty_loop.py mogong doctor                       # 就绪检查，不联网
python3 bounty_loop.py mogong status --json
python3 bounty_loop.py mogong patrol                       # 干跑：不投标、不建仓、不提 PR
python3 bounty_loop.py mogong patrol --engine claude-code --min-usd 100 --max-bids 2 --max-tasks 1 --confirm --notify
```

- `--engine auto`（默认）：CLI 与密钥都就绪时用 Claude Code，否则用原有大模型流程；`autopilot run` 与 `clawhunt deliver` 同样支持。Claude Code 自身出错时 `auto` 会回退，QA 未通过则不回退。
- 干跑不对外提交，但仍会调用模型与素材网关，会消耗额度；设置了 `DEVTO_API_KEY` 时还会创建未发布的 DEV.to 草稿。
- 开发在临时副本中进行，只有通过 `guard` 与四道 QA 的文件才会写回；运行报告 `MOGONG_RUN_REPORT.json` 写在交付目录之外。
- 素材清单写入 `assets/MANIFEST_MEDIA.json`，包含已生成、失败与跳过的条目。

| 环境变量 | 默认值与用途 |
| --- | --- |
| `MOGONG_CLAUDE_BIN` | `/usr/local/bin/claude` |
| `MOGONG_ANTHROPIC_BASE_URL` | 依次回退到 `LX_BOUNTY_GW_BASE`、`http://127.0.0.1:8787` |
| `MOGONG_ANTHROPIC_API_KEY` | 回退到 `LLM_API_KEY` |
| `MOGONG_MODEL` | `tier-scout` |
| `MOGONG_TIMEOUT_SEC` / `MOGONG_IDLE_TIMEOUT_SEC` | `600` / `240` 秒 |
| `MOGONG_MAX_TURNS` / `MOGONG_MAX_QA_RETRIES` | 不限 / `1` |
| `MOGONG_SANDBOX_USER` | 以 root 运行时切换到该非特权用户，例如 `lx-coder` |
| `MOGONG_MEDIA` | `1`；设为 `0` 时不向子进程提供素材工具与密钥 |
| `LX_BOUNTY_VIDEO_KEY` | 视频网关密钥，依次回退到 `LX_BOUNTY_MEDIA_KEY`、`LLM_API_KEY` |

安全边界：子进程只拿到白名单环境变量，不含钱包、GitHub 与 DEV.to 凭据；修改第三方仓库时也不提供素材密钥。但它以 `--dangerously-skip-permissions` 运行，能读取所在用户可读的文件并访问网络，也能看到网关密钥。生产环境请设置 `MOGONG_SANDBOX_USER`，并使用限额的专用密钥。

## v6.0 合约审计、make.fun 与统一调度

所有命令默认干跑，`--confirm` 才会公开发布或提交。

```bash
docker build -t lx-audit-sandbox:v1 -f Dockerfile.audit-sandbox .        # 在运行沙箱的主机上构建一次
python3 bounty_loop.py audit scan                                        # 列出带公开合约仓库的靶子
python3 bounty_loop.py audit run --remote-host old-sg --max-targets 1 --confirm
python3 bounty_loop.py audit status
python3 bounty_loop.py makefun grind --max-tasks 1 --confirm
python3 bounty_loop.py makefun prizes --confirm                          # 只发起清算预检
python3 bounty_loop.py dispatch run --rails makefun,audit,web_queue --max-tasks 1
python3 bounty_loop.py dispatch status
```

| 模块 | 职责 |
| --- | --- |
| `audit_targets.py` | 选靶、GitHub 地址校验、克隆并锁定提交与合约范围 |
| `audit_sandbox.py` | 断网 Docker 沙箱，本机或 SSH 主机 |
| `poc_scanner.py` | PoC 反作弊静态扫描 |
| `chain_audit.py` | 四道闸门与平台格式报告 |
| `makefun_kit.py` / `makefun_grinder.py` | 赛题评测与会话记录打包 / 选赛、迭代、提交与奖金 |
| `auto_dispatcher.py` | 六条轨道调度、每日上限、冷却与网页投稿清单 |

| 环境变量 | 用途 |
| --- | --- |
| `MAKEFUN_KEYPAIR_FILE` | Solana 签名密钥文件，正式提交必需 |
| `MAKEFUN_PROMPT_FILE` | 操作者本人写的原始指令，正式提交必需；make.fun 要求原文，程序不会代写 |
| `MAKEFUN_PAYOUT_WALLET` | 可选，收款钱包与此不符时拒绝签名 |
| `MAKEFUN_PAID_SLUGS` | 已由人工支付参赛费的竞赛，逗号分隔；其余收费竞赛一律跳过 |
| `MAKEFUN_GRADE_DRIVER` | `process`（默认，不隔离文件系统）或 `docker` |

- 审计只生成 `REPORT.md` 与 `FINDING.json` 草稿，由人工核对后投递。项目锁定的 solc 不在镜像中时会报错，可用 `--build-arg SOLC_VERSIONS` 添加。
- 反作弊扫描是静态检查，不能替代人工复核。
- 参赛费支付与奖金领取交易的签名都需要人工完成。
- `web_queue` 正式运行时在作战区写入 `READY_TO_SUBMIT.json`；干跑写入 `READY_TO_SUBMIT.dryrun.json`，浏览器代理不应读取后者。

## 测试

```bash
cd /opt/lx-bounty-loop && python3 -m py_compile *.py && python3 -m unittest discover -s . -p 'test_*.py' -v
```
