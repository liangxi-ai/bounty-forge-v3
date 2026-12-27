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

## 测试

```bash
cd /opt/lx-bounty-loop && python3 -m py_compile *.py && python3 -m unittest discover -s . -p 'test_*.py' -v
```
