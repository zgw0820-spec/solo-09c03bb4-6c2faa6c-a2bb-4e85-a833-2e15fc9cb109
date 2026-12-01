# 单域名 GET 代理（多团队共享内网域名）

多个团队共用一个内网域名。本服务是该域名入口的 **GET 反向代理**：所有团队的规则
放在同一张路由表里，各团队通过发布 API **整组替换**自己的规则；发布会校验——只要
有其他团队原先接到的任一路径会被改投，整批退回。

## GET 转发的字节语义（制品下载）

代理对 GET 响应做**逐块流式中继**（`app/proxy.py`），关键保证：

- **源站字节原样转发，绝不解压/改写**。用 `httpx` 的 `aiter_raw()` 取原始
  （gzip）字节，因此 `Content-Encoding`、强校验 `ETag`、RFC 9530
  `Content-Digest`、`Content-Range` 全部按源站形态保留——ETag 描述的就是
  代理实际发出的字节，单段 `Range` 的合法 `206` 不会被误转成 502。
- **Range / If-Range 透传**。请求头只过滤 hop-by-hop 与 `Host`，条件请求头
  原样送源站：同版续取得到可拼回同版整包的 `206`；源站换版导致 `If-Range`
  不匹配时，源站回 `200` 新整包，代理照转，客户端收下新版本。
- **定长与分块都支持**。源站给 `Content-Length` 就走定长（头原样保留）；
  源站用 `Transfer-Encoding: chunked` 时，该头作为 hop-by-hop 被剥除，
  下游由 ASGI 服务器自动改用分块传输。
- **每路下载内存有固定上限**。中继块大小固定为 64 KiB（`CHUNK_SIZE`），
  边收边发，稳态内存约为块大小的常数倍，与制品总体积无关。
- **源站提前断开可被客户端识别**。定长响应收不满 `Content-Length`、或分块
  流缺少结束帧时，代理抛出 `UpstreamTruncatedError`；此时响应头已发出，
  ASGI 服务器中断下游连接（定长缺字节 / 分块无结束帧），客户端收到明确的
  传输错误，而不是一个看似完整的截断制品。

### 样例制品源站

`backends/sample_backend.py` 在普通 JSON 回显之外，于 `/artifacts/<name>`
提供 gzip 制品端点（仅标准库）：

| 用法 | 行为 |
|---|---|
| `GET /artifacts/x` | gzip 整包，带 `ETag`、`Content-Digest`、`Accept-Ranges` |
| `GET /artifacts/x?version=2` | 换版：压缩字节与 ETag 同时变化 |
| `Range: bytes=a-b` | 单段范围 → `206` + `Content-Range`（多段/非法回退整包 200） |
| `If-Range: <etag>` | 与当前 ETag 不符则忽略 Range，回 `200` 新整包 |
| `?chunked=1` | 分块传输，无 `Content-Length` |
| `?truncate=N` | 只发前 N 字节就断开（定长缺字节 / 分块缺结束帧），演示截断 |

## 快速开始

```bash
docker compose up --build     # 代理: http://localhost:8080，3 个样例后端不暴露端口
bash scripts/demo_requests.sh # 可试跑的 API 请求（发布/转发/冲突/复现全流程）
```

本地开发（不用 Docker）：

```bash
pip install -r requirements-dev.txt
BACKEND_NAME=alpha PORT=9001 python backends/sample_backend.py &
BACKEND_NAME=beta  PORT=9002 python backends/sample_backend.py &
BACKENDS='{"alpha":"http://127.0.0.1:9001","beta":"http://127.0.0.1:9002"}' \
  uvicorn app.main:app --port 8080
PYTHONPATH=. pytest tests/ -q
```

预置后端通过环境变量 `BACKENDS`（JSON：`{名字: 基础URL}`）配置，规则里只能引用
已预置的名字。

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| `PUT` | `/__admin__/teams/{team}/rules` | 整组替换该团队规则（空数组=清空）。成功 `200`；批次非法 `422`；跨团队冲突 `409` |
| `GET` | `/__admin__/rules` | 当前全部规则 |
| `GET` | `/__admin__/teams/{team}/rules` | 某团队规则 |
| `GET` | `/__admin__/healthz` | 健康检查 |
| `GET` | `/{任意路径}` | 代理转发（兜底路由）；无匹配 `404`，非 GET `405` |

规则格式：`{"path": "/api/v1", "match": "prefix"|"exact", "backend": "alpha"}`。

## 匹配语义

- **前缀按完整路径段匹配**：`/api` 命中 `/api`、`/api/x`，不命中 `/apiary`；根前缀 `/` 命中一切。
- **最长匹配优先**；同长时**精确优先于前缀**（同一条路径可以同时存在一条精确和一条前缀规则）。
- **同类同路径全局唯一**：`(match, path)` 全表只能有一条规则。批内重复 → `422`；
  与其他团队重复 → `409`。

## 发布与冲突检测

`PUT .../rules` 把该团队的规则**整组原子替换**（校验通过才生效，失败则原表不动）。
对批次中每条新增规则做两类检查（删除本团队旧规则只影响本团队流量，无需检查）：

1. **点检查**：规则路径本身在新旧两张表中的解析结果。若旧结果属于其他团队且前后
   不同 → 冲突。
2. **区域检查**（仅前缀规则）：该前缀**下一层子树的默认归属**（忽略更深规则后，
   该区域归哪条前缀规则）。若旧归属是其他团队 → 冲突，并生成一个可复现的具体
   请求路径作为证据。

推论（由最长匹配语义保证，已有测试钉住）：

- 更浅的前缀**不会**抢走其他团队更深规则的子树（如对方有 `/api/v1`，你发 `/api`
  是允许的，只接管剩余空档）；
- 根前缀 `/` 可以在任何表上叠加，只接管未被认领的路径；
- 自己团队的路径可以随意改投、撤销——冲突检查只保护**其他团队原先接到的**路径。

`409` 响应体带有每条冲突的**可复现请求路径**和**前后去向**：

```json
{
  "detail": "publish rejected: 1 path(s) would be re-routed away from other teams",
  "team": "team-d",
  "conflicts": [
    {"path": "/cdn",
     "before": {"team": "team-c", "backend": "gamma", "rule_path": "/", "match": "prefix"},
     "after":  {"team": "team-d", "backend": "beta",  "rule_path": "/cdn", "match": "prefix"}}
  ]
}
```

## 并发模型

- 路由表是不可变快照，**转发路径只读快照、从不开锁**——校验期间按已生效规则照常转发。
- 发布（校验 + 替换）在同一把 `asyncio.Lock` 内串行完成，因此每次校验针对的就是
  **实际将被替换的那张规则表**；并发抢同一路径时恰好一个成功（有测试覆盖）。

## 实测

- `pytest tests/`：**85 passed**（匹配语义、发布校验、冲突检测、代理转发、
  并发，以及 gzip 字节透传、Range/If-Range、分块、截断与内存上限的端到端）。
  其中截断与线上压缩字节的校验跑在线程内真实 uvicorn + 真实样例后端上。
- `scripts/demo_requests.sh` 已对本机真实进程（uvicorn + 4 个样例后端）完整
  跑通（退出码 0），覆盖：发布/替换/冲突全流程；gzip 整包头透传与 `file(1)`
  识别；两段 `206` 续传拼接的 sha256 与整包一致；`If-Range` 同版 206 / 换版
  200；分块重组字节一致；定长截断与分块截断均被 curl 以退出码 18
  （CURLE_PARTIAL_FILE）识别为失败。
- 本环境无 Docker 守护进程，`docker compose` 未实际启动；compose 配置已做
  YAML 校验，Dockerfile 与本地运行命令一致（同一镜像跑代理和样例后端）。

## 限制与未完成项

- 规则表在**内存**中，重启即丢失（未做持久化/快照文件）。
- 仅支持 **GET**；非 GET 一律 405。
- 管理 API **无鉴权**（内网前提；如需可接网关或加 token）。
- 后端为静态预置（`BACKENDS` 环境变量），无健康检查、无负载均衡；后端
  超时由 `UPSTREAM_TIMEOUT`（默认 10s）控制，不可达返回 502、超时 504。
- 转发头做了 hop-by-hop 过滤，未透传 `Host`；不跟随重定向（3xx 原样转客户端）。
- 多段 `Range`（multipart/byteranges）不在代理内解析，源站如何响应就如何
  转发；样例源站对多段范围回退整包 200。
- 区域冲突的“可复现路径”用随机探针段生成并在新旧两表上验证后才返回；理论上
  极端构造的规则路径可能让探针需要多次尝试（实现里重试 8 次后兜底）。
- 请求路径按 FastAPI 解码后的字符串匹配，未对 `%2F` 等编码做额外归一化。
