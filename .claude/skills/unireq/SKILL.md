---
name: unireq
description: unireq（项目根见 pyproject.toml）统一 HTTP 请求库的开发、使用、扩展与集成指南：Client/AsyncClient 统一入口、统一 Response/CookieStore、每线程 adapter 池与代际切换、Adapter v2 扩展契约与 entry_points 自动发现、requests/curl_cffi/tls_client/cycronet/safarier 内置后端（含 Safarier 浏览器型后端的协议、配置与限制）。在修改或使用 unireq、新增自定义 backend、把 unireq 接入 newcrawler 或其他 Python 项目、排查 Cookie/重定向/并发/指纹问题时使用。
---

# unireq 开发与使用指南

项目根：仓库根目录（含 `pyproject.toml`；包名 `unireq`，当前版本 0.3.0）。
完整 API 文档见项目根 `README.md`；速查与开发约束见本 SKILL。

## 1. 目录与职责

```
unireq/
├── __init__.py            # 公共导出（Client/AsyncClient/Response/CookieStore/Adapter/能力模型/异常）
├── exceptions.py          # 异常体系（只放通用异常，禁止放某后端专有异常）
├── _headers.py            # Headers：大小写不敏感、保留同名多值（多 Set-Cookie）
├── models.py              # ImpersonateMode / AdapterCapabilities / AdapterConfig /
│                          # PreparedRequest / ResponseHead / AdapterResponse
├── cookies.py             # Cookie + CookieStore（RFC 6265 域/路径/secure/过期删除，线程安全）
├── response.py            # Response 统一门面 + ResponseCookies + 编码回退
├── core/
│   ├── types.py           # BackendType = str；BuiltinBackend Literal
│   ├── state.py           # SessionState：headers/cookies/proxies/timeout/verify/extra/每 backend 指纹
│   ├── registry.py        # 显式注册 > entry_points > 内置；能力/契约校验
│   ├── runtime.py         # Generation 代际、每线程 lane adapter、switch/update/close 事务
│   ├── pipeline.py        # 请求序列化 + Cookie 注入 + 重定向状态机 + Set-Cookie 提交
│   └── client.py          # Client（同步）/ AsyncClient（异步，原生 async 或线程卸载）
└── adapters/              # Adapter v2 抽象 + 5 个内置 adapter
    ├── base.py            # Adapter 契约（唯一契约；无旧版 BaseAdapter 兼容层）
    ├── requests_adapter.py / curl_cffi_adapter.py / tls_client_adapter.py
    ├── cycronet_adapter.py / safarier_adapter.py
tests/                     # stdlib unittest（零新增运行依赖、本地回环服务器、fake adapter/CLI）
tests/support/             # http_server.py / fakes.py / fake_safarier_cli.py
```

## 2. 何时用哪条路径

| 场景 | 做法 |
|---|---|
| 发起 HTTP 请求（同步/异步、多后端可切换） | `unireq.Client` / `unireq.AsyncClient` |
| 某站点需要 TLS/浏览器指纹 | `backend="curl_cffi"` + `impersonate="chrome131"`（请求级永久）或 `backend="tls_client"`（构造期指纹） |
| macOS 真 Safari 网络栈 / profile 代理与登录态隔离 | `backend="safarier"` + `profile="<名称或UUID>"` |
| 接入第三方 HTTP 库或远程转发服务 | 继承 `Adapter`，`register_adapter(name, cls)` 或 `entry_points` |
| 给 unireq 新增内置 backend | 新建 `unireq/adapters/<name>_adapter.py` → `adapters/__init__.py` 导出 → `core/registry._BUILTIN_ADAPTERS` 注册 → 测试 + README 矩阵 |
| 验收改动 | `./check.sh`（Git Bash/macOS/Linux）或 `check.bat`（Windows cmd）：ruff check + format --check + compileall + unittest（在项目根执行） |

## 3. 统一入口速查

```python
from unireq import Client, AsyncClient, Response, CookieStore

# 构造参数：backend, cookies, headers, proxies, timeout, verify, impersonate,
#          extra / **backend_options（后端私有配置项）, max_redirects=30
with Client(
    backend="curl_cffi", impersonate="chrome131", timeout=15, headers={"User-Agent": "..."}, cookies={"locale": "en"}
) as c:
    r: Response = c.get(url, params={"a": "1"})  # get/post/put/patch/delete/head/options/request
    r = c.post(url, json={"k": "v"}, via="requests")  # 单次临时切 backend
    r = c.post(url, via="curl_cffi", via_impersonate="chrome120")
    c.switch_backend("requests")  # 永久切换（失败回滚，不破坏客户端）
    c.get(url, impersonate="chrome124")  # 永久修改当前 backend 指纹
    print(r.status_code, r.ok, r.text, r.json(), r.headers, r.cookies.get_dict(), r.raw)

# CookieStore（域/路径感知；全局唯一权威来源）
c.cookies.set("k", "v", domain="example.com", path="/", secure=True)
c.cookies.get_dict(domain="example.com")
c.cookies.update({"a": "1"})  # domain=None 的全局 Cookie（任意主机匹配）
c.cookies.snapshot()  # 不可变 Cookie 元组（含元数据）

# 异步：curl_cffi 原生异步；其余后端与第三方同步 adapter 自动线程卸载
async with AsyncClient(backend="curl_cffi") as ac:
    r = await ac.get(url)
```

请求 kwargs：`params / headers / cookies / data / json / files / timeout / verify / proxies /
allow_redirects / impersonate / via / via_impersonate / extra`（与 capability 声明的私有参数）。
不支持选项抛 `UnsupportedOptionError`；`stream=True` 抛 `UnsupportedFeatureError`（暂不支持流式）。

Response 要点：`status_code/ok/is_redirect/headers（多值保留）/content/text/encoding（可写）/json()/
cookies/url/request/history/reason/elapsed/raw/raise_for_status()/close()/with`。
编码回退：显式 encoding → Content-Type charset → BOM → UTF-8 严格 → charset_normalizer(可选) → windows-1252。

## 4. 不可破坏的核心约定

1. **核心拥有 Cookie 与重定向**：Adapter 只做**单跳**传输，必须关闭底层库自动重定向、不得维护持久
   cookie jar；请求头由核心注入 `Cookie`，响应 `Set-Cookie` 由核心解析（`Max-Age` 优先于 `Expires`，
   `<=0`/过期即删除，可跨 backend/线程传播）。
   - 例外：声明 `manages_cookies=True` / `manages_redirects=True` 的浏览器型后端（safarier）由外部
     浏览器管理，核心让出这两项并拒绝冲突参数（`cookies=`/`Cookie` 头、`allow_redirects=False`）。
2. **适配器契约只有一种**：`Adapter`（`api_version = 2`）。旧五方法 `BaseAdapter` 兼容层已移除，
   `register_adapter` 只接受 `Adapter` 子类。
3. **异常只保留通用类型**：`UniReqError` 及子类（`UnsupportedBackendError` / `BackendSwitchError` /
   `ImpersonateNotSupportedError` / `UnsupportedOptionError` / `UnsupportedFeatureError` /
   `HTTPStatusError` / `TooManyRedirectsError` / `LoopAffinityError` / `ClientClosedError`）。
   **不要为单个后端新增并导出专有异常**（如 SafarierError）；CLI/传输失败抛 `UniReqError`，
   底层 HTTP 库异常原样抛出（不包装）。
4. **可选项必须有能力声明**：`verify=False`/`proxies`/未知 `extra` 等按 capability 校验，
   不支持时显式报错，不静默忽略。
5. **懒加载可选依赖**：`import unireq` 不得触发 `tls_client`/`cycronet`/`curl_cffi` 导入；
   底层库 import 写在 adapter 构造/首次使用时。
6. **每线程 adapter + 代际安全**：`threading.local` 分配单调 lane id（不用线程 id）；同一线程重入
   用一次性 ephemeral adapter；`switch_backend`/`proxies`/`verify`/`extra` 改配置走
   "先构建新代际再发布"，失败零影响；旧代际在 `active==0` 后关闭；`close()` 幂等并在途请求收尾。
7. **指纹按 backend 隔离**：`impersonate` 只作用于当前 backend，`impersonate + via` 不泄漏给临时
   adapter；`via_impersonate` 只在有 `via` 时生效、不持久化。
8. **测试跨平台**：用 stdlib `unittest`、本地回环服务器、fake adapter / fake CLI；真实库不可用时
   `skipUnless`；不访问公网。

## 5. Adapter 编写（v2 契约）

```python
from unireq import Adapter, AdapterConfig, AdapterResponse, Headers, register_adapter
from unireq.models import AdapterCapabilities, PreparedRequest, ResponseHead


class MyAdapter(Adapter):
    name = "my_backend"
    capabilities = AdapterCapabilities()  # 默认 impersonate=NONE, native_async=False

    def __init__(self, config: AdapterConfig):
        super().__init__(config)
        self.client = MyTransport(proxies=dict(config.proxies))

    def send(self, request: PreparedRequest, on_headers=None) -> AdapterResponse:
        raw = self.client.send(
            request.method,
            request.url,
            headers=request.headers.to_dict(),
            body=request.body,
            timeout=request.timeout,
        )
        head = ResponseHead(raw.status, Headers(raw.header_items), request.url)  # 保留重复 Set-Cookie
        if on_headers is not None:
            on_headers(head)  # 拿到响应头后、读 body 前调用（保证异常时 Cookie 已提交）
        return AdapterResponse(head=head, content=raw.body, raw=raw)

    def close(self) -> None:  # 幂等
        self.client.close()


register_adapter("my_backend", MyAdapter)  # 或 entry_points: [project.entry-points."unireq.adapters"]
```

Adapter 契约要点：
- 输入 `PreparedRequest`（method/url/headers（已含 Cookie）/body(bytes)/timeout/proxies/verify/
  impersonate/options），输出 `AdapterResponse`（eager body + 原生 raw）；
- 3xx 原样返回，由核心重定向状态机处理（301/302/303 非 GET/HEAD → GET 丢 body；307/308 保留；
  `urljoin` 相对 Location；跨源剥离 Authorization/Cookie/Proxy-Authorization/Host 与显式 cookies）；
- 原生异步：声明 `native_async=True` 并实现 `async def asend(...)` 与 `aclose()`（否则注册校验报错）；
  同步 adapter 无需 asend，AsyncClient 自动 `run_in_executor` 整请求单次卸载（不跨线程共享 adapter）；
- `AdapterCapabilities` 字段：
  `impersonate(none/request/constructor)`、`native_async`、`native_async_concurrent`、
  `supports_verify`、`supports_proxies`、`manages_cookies`、`manages_redirects`、
  `config_options`（构造期私有参数白名单，经 `Client(extra=...)`/kwargs）、
  `request_options`（请求级私有参数白名单，经 `request(extra=...)`/kwargs）；
- 响应封装：`Response` 字段见 README；核心负责 `history`/`elapsed`/`encoding`/`cookies` 等。

## 6. Safarier 浏览器型 backend（macOS）

上游：https://github.com/jasked/safarier（Swift 应用；CLI + 本地 Unix Socket 按行 JSON-RPC）。
项目内适配器：`unireq/adapters/safarier_adapter.py`。

```python
from unireq import Client

with Client(
    backend="safarier",
    profile="Test Space",  # 必填：Profile UUID 或名称
    # safarier_binary="/Applications/Safarier.app/Contents/MacOS/Safarier",  # 默认
    safarier_navigate="origin",
) as c:  # "origin"(默认) | "none"
    r = c.get("https://example.com/api")
```

工作方式：
1. 首次请求或目标 origin 变化：`<binary> agent open <profile> <scheme://host[:port]/> --background`
   （由 Safarier 启动/复用 profile，等待 socket 就绪并导航）；
2. `<binary> agent eval <profile> <js>` 在页面上下文执行 async `fetch(url, {method, headers,
   credentials:'include', redirect:'follow'})`，取 status/headers/base64 body 回传。

能力声明（核心因此让出管理权）：
`manages_cookies=True, manages_redirects=True, supports_verify=False, supports_proxies=False,
impersonate=NONE, native_async=False, config_options={profile, safarier_binary, safarier_navigate}`。

已知限制（写文档/改代码时必须保持一致）：
- Cookie（含 HttpOnly）由 Safarier profile 的 WebKit 数据存储管理，JS 读不到 `Set-Cookie`，
  不写入 unireq `CookieStore`；不支持 `cookies=` / 显式 `Cookie` 头；
- 重定向由浏览器自动跟随，`Response.history` 为空；不支持 `allow_redirects=False`；
- `verify` / `proxies` / `impersonate` 由 Safarier profile 自身配置，unireq 侧设置会报错；
- `fetch` 遵循同源/CORS：adapter 导航页面到目标 origin 满足同源；origin 根跨域跳转时需直接请求最终 origin；
- 请求体经 CLI 参数传入脚本（macOS 参数长度限制）；响应走 `evalResultJSON`（Safarier 单条消息上限 8 MiB，
  base64 后约 6 MB 原始数据）；
- 同一 `(binary, profile)` 的「导航 + eval」进程内加锁串行化；不同 profile 可并发；多线程各有 adapter 实例，
  首次请求各自会 open 一次；
- Safarier CLI 失败/非法输出/解码失败统一抛 `UniReqError`；外部进程超时抛 `subprocess.TimeoutExpired`。

协议速查（排查真实 Safarier 联调时）：
- Socket：`<SafarierWorkspace root>/agent/<PROFILE_UUID>.sock`（默认 `~/Library/Application Support/Safarier`，
  `SAFARIER_HOME` 可覆盖）；帧=单行 JSON + `\n`，上限 8 MiB；`AgentRequest{action, tab?, url?, newTab?,
  target?, value?, script?, outputPath?, x?, y?, delayMs?, timeoutMs?}`；`AgentResponse{ok, error?, tabs?,
  snapshot?, evalResultJSON?, ...}`；CLI `agent eval` 直接打印 `evalResultJSON`（未转义 JSON 字符串）。
- CLI `agent open` 在 profile 未运行时自动启动并等待；`agent eval` 不自动启动 profile。

## 7. 测试与验收

代码风格统一由 ruff 管理（配置在 `pyproject.toml` 的 `[tool.ruff]`：
`line-length=120`、`target-version="py310"`、lint `E/F/W/I/B/UP`）：

```bash
./check.sh           # 一键验收（等价于下方手动命令；Windows cmd 用 check.bat）
python -m ruff check .
python -m ruff format .
python -m unittest discover -s tests -t . -v
```

- 当前基线：111 tests OK（tls_client/cycronet 未安装时 2 skipped）；
- 改动完成必须跑 `./check.sh` / `check.bat`（ruff check + format 检查 + compileall + 全量测试）；
- 新增 adapter 至少覆盖：注册/能力校验、单跳与 on_headers、Cookie/重定向语义（或 manages_* 行为）、
  错误传播、异步（原生或线程卸载）、`via`/`impersonate`；
- Safarier 用 `tests/support/fake_safarier_cli.py` + `safarier_binary=[sys.executable, fake_cli]`
  做跨平台协议测试（环境变量控制 log/state/故障注入）；真实联调需 macOS + Safarier。

## 8. 与其他项目集成（如 newcrawler）

- 现有 `curl_cffi.requests.Session(impersonate=..., verify=False, timeout=..., proxies=..., curl_options=...)`
  可直接映射为 `Client(backend="curl_cffi", impersonate=..., verify=False, timeout=..., proxies=...,
  curl_options=...)`；
- 现有 cookie 用法兼容：`c.cookies.get_dict()` / `c.cookies.set(name, value, domain=..., path=...)` /
  `c.cookies.update(dict)` / `r.cookies.get_dict()`；
- Client 可跨线程复用（每线程独立底层 session，CookieStore 加锁共享），适合作为任务注入的 `session` 对象；
- `via` 用于单次切换后端，`switch_backend` 用于永久切换；两者失败均不破坏原状态。

## 9. 改动检查清单

- [ ] 未新增后端专有异常导出；通用异常在 `unireq/exceptions.py`
- [ ] 未重新引入 BaseAdapter/legacy 执行路径
- [ ] 新 adapter 声明完整 capability，懒加载底层库，close 幂等
- [ ] 核心 Cookie/重定向约定未被破坏（除非用 `manages_*` 声明）
- [ ] 新增/修改 README（能力矩阵、配置、限制），新增后端同步 `_BUILTIN_ADAPTERS`
- [ ] `python -m ruff check .` 与 `python -m ruff format --check .` 通过
- [ ] 全量 `python -m unittest discover -s tests -t . -v` 通过
