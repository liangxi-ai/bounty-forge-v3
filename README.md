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

## 测试

```bash
cd /opt/lx-bounty-loop && python3 -m py_compile *.py && python3 -m unittest discover -s . -p 'test_*.py' -v
```
