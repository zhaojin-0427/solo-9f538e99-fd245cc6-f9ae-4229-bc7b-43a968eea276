# 信札遮挡阅览系统（Redacted Archive）

馆员逐页上传扫描信札的 RGB PNG 与词框 JSON，在页图上框选住址等敏感内容；
读者只能看到涂黑后的图像，并按整词检索可见文字。遮挡只要压住词框的任何一个
像素，该整词就同时从页内文字和搜索结果中移除。补遮受理的同一时刻旧图立即停供、
页面立即撤出搜索，重新出图成功后再开放；出图失败的页面保持停供，其他页不受影响。

## 1. 快速开始（docker compose）

```bash
# 建议先覆盖两个密钥
export LIBRARIAN_PASSWORD='你的馆员口令'
export SECRET_KEY='一段随机长字符串'

docker compose up --build
# 打开
#   读者端:   http://localhost:8000/
#   馆员入口: http://localhost:8000/librarian/login
```

所有持久数据（SQLite 数据库、涂黑图、临时目录）都在命名卷 `archive-data`
（容器内 `/data`）里。停止再启动会自动接着渲染未完成的页面。

本地不用 Docker 时：

```bash
python -m virtualenv .venv
.venv/bin/pip install -r requirements.txt
DATA_DIR=./data LIBRARIAN_PASSWORD=... SECRET_KEY=... \
  .venv/bin/gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 8 wsgi:app
```

> gunicorn 必须保持 **1 个 worker**（多线程可以）。渲染队列由进程内的后台线程
> 驱动，多 worker 会出现多个渲染者竞争同一份 SQLite/图像文件。

## 2. 上传数据格式

每页一次性提交一个 RGB PNG（边长 ≤ 4096）和一份 JSON：

```json
{
  "words": [
    {"text": "London", "box": {"x": 10, "y": 10, "w": 40, "h": 14}},
    {"text": "221B",   "box": {"x": 60, "y": 10, "w": 30, "h": 14}}
  ]
}
```

框坐标为像素整数，`w/h` 必须为正且整体落在图像范围内。可用
`scripts/make_sample.py` 生成一套演示数据：

```bash
.venv/bin/python scripts/make_sample.py /tmp/sample
# -> /tmp/sample/letter-1.png 与 /tmp/sample/letter-1.json
```

## 3. 页面状态机

```
draft ──发布──▶ pending ──领取──▶ rendering ──成功──▶ published
                                  └────失败────▶ failed ──重试──▶ pending
published / failed ──追加遮挡──▶ pending（受理瞬间删除旧涂黑图并撤出搜索）
```

- 只有 `published` 页面对读者可见、可检索。
- 启动时把残留的 `rendering` 一律复位为 `pending`，因此重启后可以接着出图。
- 每次重新排队 `render_generation + 1`；渲染结束时若世代已过期（排队期间又来
  了新遮挡），刚写好的图会被丢弃，不会把旧世代图像发布出去。

## 4. 关键设计

### 存储（SQLite + 每页一份图像）

| 表 | 内容 |
| --- | --- |
| `pages` | 页名、尺寸、状态、渲染世代/错误，**原始 PNG 以 BLOB 存库**（数据，不对外提供的图像文件） |
| `words` | 词文本、像素框、`visible` 标记 |
| `masks` | 馆员框选的遮挡矩形（只追加） |

磁盘上每页只有一个持久图像文件：`data/redacted/<page_id>.png`。渲染时先写
`data/tmp/` 临时文件，再用 `os.replace` 原子替换；临时文件在任何情况下都会清理。
因此任何时刻读者都拿不到半成品图，也不会出现一页多份图像。

### 补遮即时生效

`POST /librarian/api/pages/<id>/masks` 在同一个请求里：

1. 插入遮挡并把非草稿页状态改为 `pending`、世代 +1；
2. 立即删除已有的涂黑图。

读者端图像与页面路由都要求状态为 `published` **且**图像文件存在，搜索 SQL 只
联接 `published` 页面的 `visible` 词；图像响应带 `Cache-Control: no-store`。
所以用旧链接再请求立刻 404，搜索也立刻查不到这一页，无需等新图生成。

### 整词移除判定

矩形按像素相交判定（仅边界线相接、没有共享像素不算压住；压住哪怕 1 个像素也
算）。渲染时一次性算出与任一遮挡相交的词，把 `words.visible` 置 0；读者页文字
接口只输出 `visible=1` 的词，搜索同样过滤。遮挡不允许删除，只能追加（保留审计
轨迹）。

### 出图失败隔离与重试

后台渲染线程每轮领取一个 `pending` 页；单页渲染抛异常只把该页标记为 `failed`
并记录原因，线程继续处理队列里的其他页。失败页没有涂黑图、状态非 published，
因此持续停供；馆员在校阅页点“重试出图”即重新排队。`RENDER_FORCE_FAIL=1`
可人为制造失败用于演练。

### 权限

馆员口令经环境变量 `LIBRARIAN_PASSWORD` 配置，登录写签名 session cookie；
所有 `/librarian/*`（含原图 BLOB 下载）都要登录。读者端没有任何路由能触达原图。

## 5. 测试与实测

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests/ -q          # 26 个单元/集成测试
.venv/bin/python tests/smoke_live.py          # 真实 HTTP 进程端到端冒烟
```

`smoke_live.py` 覆盖：登录上传 → 框选发布 → 后台出图 → 读者图像含黑块且与原图
不同 → 整词检索/移除 → 补遮受理瞬间旧链接 404、撤出搜索 → 重启并强制出图失败
（本页停供、他页照常）→ 再重启并重试成功 → 磁盘上每页恰好一份涂黑图、无临时
文件残留。最近一次运行 26 项 pytest 与全部冒烟断言均通过（详见交付说明）。

## 6. 目录结构

```
app/
  __init__.py        应用工厂：装配存储/渲染器/后台线程、错误处理
  config.py          环境变量配置
  storage.py         SQLite schema、状态机事务、整词搜索
  validation.py      PNG(RGB/≤4096) 与词框/遮挡框校验
  renderer.py        涂黑渲染、原子换图、后台工作线程、失败隔离
  auth.py            口令登录与 @login_required
  blueprints/        reader（读者）/ librarian（馆员）路由
  templates/, static/  页面与框选 JS（坐标始终换算为图像像素）
tests/               pytest 套件 + 实时进程冒烟脚本
scripts/make_sample.py
Dockerfile, docker-compose.yml, wsgi.py
```

## 7. 已知余项与生产建议

- 本环境没有 Docker 守护进程，镜像构建/`docker compose up` 未在本机实际执行；
  Dockerfile 与 compose 已通过 YAML 校验，且其启动命令
  （gunicorn 单 worker + `wsgi:app`）已在本机等价验证可正常引导。
- 仅单进程部署（SQLite + 进程内渲染线程的前提）；要横向扩展需把渲染队列换成
  外部任务系统。
- 未启用 CSRF 令牌与登录限流/审计日志；对公网部署建议加反向代理层的限流、
  CSRF 防护及 HTTPS。
- 没有“删除页面/删除遮挡”的功能（遮挡刻意只追加）；如需销毁流程应另做权限分级。
