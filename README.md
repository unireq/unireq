# unireq

统一 HTTP 客户端：屏蔽 `requests` / `curl_cffi` / `cycronet` / `tls_client` 的底层差异，
内置 macOS 原生浏览器型 backend `safarier`（真实 Safari/WebKit），
提供**一致的请求/响应接口**、**跨后端共享的域感知 Cookie 存储**、**线程安全的每线程连接池**，
并支持**同步 + 异步双栈**与**第三方自定义 backend**。

> 仓库：<https://github.com/unireq/unireq.git> ｜ 问题反馈：<https://github.com/unireq/unireq/issues> ｜
> 许可证：[MIT](LICENSE)

## 安装

```bash
pip install unireq                  # 仅 requests
pip install unireq[curl_cffi]       # + curl_cffi（支持 request 级 impersonate 与原生异步）
pip install unireq[tls_client]      # + tls_client（构造期指纹）
pip install unireq[cycronet]        # + cycronet（实验性）
pip install unireq[all]             # 全部
# 从源码安装：pip install .
```

## 快速上手

```python
from unireq import Client

with Client(
    backend="curl_cffi",
    headers={"User-Agent": "MyBot/1.0"},
    cookies={"locale": "en"},
    timeout=15,
    impersonate="chrome131",
) as c:
    r = c.get("https://httpbin.org/get", params={"a": "1"})
    print(r.status_code, r.ok, r.json())

    # 单次临时切到另一个 backend（cookies 自动经核心 CookieStore 共享）
    r2 = c.post("https://httpbin.org/post", json={"k": "v"}, via="requests")

    # 或永久切换 backend
    c.switch_backend("requests")
```

### 异步

```python
import asyncio
from unireq import AsyncClient


async def main():
    async with AsyncClient(backend="curl_cffi") as c:
        r = await c.get("https://httpbin.org/get")
        print(r.json())


asyncio.run(main())
```

- `curl_cffi` 使用原生异步（`AsyncSession` + 独占租约池）；
- `requests` / `tls_client` / `cycronet` 以及**第三方同步 adapter** 自动经线程卸载获得异步能力，
  无需编写任何异步代码；
- 一个 `AsyncClient` 绑定首次使用的事件循环，跨 loop 调用会抛 `LoopAffinityError`。

## 统一接口

### 请求参数

`Client.request(method, url, **kwargs)` 与 `AsyncClient.request` 支持统一的 kwargs：

| 参数 | 说明 |
|---|---|
| `params` | 查询参数（dict / list of tuples / str） |
| `headers` | 单次请求头（按 key 覆盖 Client 级 headers） |
| `cookies` | 单次 Cookie（dict / Cookie 字符串，优先于 CookieStore 中同名项） |
| `data` | 表单对象 / str / bytes / 文件对象（与 `json` 二选一） |
| `json` | JSON body（自动设置 `Content-Type: application/json`） |
| `files` | multipart 文件上传（dict，支持 `(filename, content, content_type)` 元组） |
| `timeout` | 单次超时（秒） |
| `verify` | 单次证书校验覆盖（`True` / `False` / CA 路径；后端不支持时抛 `UnsupportedOptionError`） |
| `proxies` | 单次代理覆盖（dict，如 `{"http": "...", "https": "..."}`） |
| `allow_redirects` | 是否跟随重定向（默认 `True`，由核心统一处理） |
| `impersonate` | 修改**当前 backend** 的指纹（永久生效） |
| `via` | 本次请求临时切换的 backend（请求结束自动恢复） |
| `via_impersonate` | 配合 `via` 使用，临时 backend 的指纹（无 `via` 时忽略） |
| `extra` / 后端私有参数 | 通过 capability 声明的后端私有选项（如 curl_cffi 的 `http_version`） |

不支持的选项会显式抛 `UnsupportedOptionError`，不会静默丢弃。
`stream=True` 尚未支持，会抛 `UnsupportedFeatureError`。

### 统一响应 `Response`

| 属性/方法 | 说明 |
|---|---|
| `status_code` | HTTP 状态码 |
| `ok` / `is_redirect` / `is_permanent_redirect` | 状态便捷判断 |
| `headers` | 大小写不敏感、支持多值（多个 `Set-Cookie` 不丢失） |
| `content` / `text` / `encoding` | 原始字节 / 解码文本（显式 encoding → Content-Type charset → BOM → UTF-8 → charset_normalizer 可选 → windows-1252 兜底） |
| `json(**kwargs)` | 解析 JSON |
| `cookies` | 本跳响应的 Set-Cookie 视图（支持 `get_dict()` / 映射读取） |
| `url` / `request` / `history` / `reason` / `elapsed` | 最终 URL / 对应 PreparedRequest / 重定向历史 / 原因短语 / 耗时 |
| `raise_for_status()` | 4xx/5xx 抛 `HTTPStatusError`（3xx 不抛） |
| `raw` | 底层库原生响应对象 |
| `close()` / `with response:` | 资源释放（幂等） |

### CookieStore（域/路径感知，全局共享）

Core 持有唯一的权威 `CookieStore`，所有 backend、线程、`via` 共用；`Set-Cookie` 由核心解析：

```python
c.cookies.set("NEXT_LOCALE", "en", domain="example.com", path="/", secure=True)
c.cookies.get_dict()  # 扁平视图（同名按 全局 < 域名 < 更长路径 覆盖）
c.cookies.get_dict(domain="example.com")  # 按域过滤
c.cookies.update({"a": "1"})  # 全局 Cookie（任意主机匹配）
c.cookies.delete("a", domain="example.com")
c.cookies.snapshot()  # 不可变 Cookie 元组（含 domain/path/secure/expires/...）
```

支持 RFC 6265 的 domain-match / host-only / path-match / secure 匹配；`Set-Cookie` 的
`Max-Age` 优先于 `Expires`，`Max-Age <= 0` 或已过期会**删除**对应 Cookie，
删除语义可跨 backend / 跨线程传播。

### 重定向

由核心统一处理（适配器必须禁止底层库自动重定向）：
- 301/302/303 将非 GET/HEAD 变为 GET 并丢弃 body；307/308 保留方法与 body；
- 相对 `Location` 正确解析；
- 跨源重定向剥离 `Authorization` / `Cookie` / `Proxy-Authorization` / `Host` 与显式 `cookies=`；
- 每一跳的 `Set-Cookie` 立即生效（下一跳即带上，删除也生效）；
- 超过 `max_redirects`（构造参数，默认 30）抛 `TooManyRedirectsError`。

## 并发模型

- **CookieStore / 配置状态**加锁共享，读取返回副本；
- **每个线程持有独立的底层 adapter/session**（`threading.local` 分配单调 lane id，
  不会因线程 id 复用串号）；同一线程重入同一代际时使用一次性 adapter；
- `switch_backend()` / 修改 `proxies` / `verify` / `extra` 走**代际（Generation）事务**：
  先构建新代际再发布，构建失败原样抛出异常且原状态不变；旧代际在最后一个活跃请求结束后
  才被关闭（关闭在锁外执行、幂等）；
- `close()` 后拒绝新请求（`ClientClosedError`），在途请求可正常完成并收尾；
- `via` 的临时 adapter 不进池，用后即关（成功/异常都会关闭）。

## backend 能力矩阵

| backend | impersonate 模式 | 原生异步 | verify | 备注 |
|---|---|---|---|---|
| `requests` | 不支持（显式设置抛 `ImpersonateNotSupportedError`） | 否（自动线程卸载） | 支持 | 默认依赖 |
| `curl_cffi` | 请求级（`request(impersonate=...)` 永久记录） | 是（`AsyncSession` + 独占租约池） | 支持 | 支持 `http_version` / `ja3` / `extra_fp` / `curl_options` |
| `tls_client` | 构造期（换指纹自动重建代际） | 否（线程卸载） | 不支持（`verify=False` 报错） | 需安装可选依赖后跑验证 |
| `cycronet` | 不支持 | 否（线程卸载） | 不支持 | 实验性，需安装可选依赖 |
| `safarier` | 不支持（指纹由真实 Safari profile 决定） | 否（线程卸载） | 不支持 | 浏览器型 backend（macOS Safarier），Cookie/重定向由浏览器管理，见下节 |

指纹按 backend 独立存储：从 `curl_cffi` 切到 `tls_client` 不会继承旧指纹。
`impersonate` 与 `via` 同时出现时，`impersonate` 只作用于原 backend，不会传给 `via` 临时 adapter。

## Safarier 浏览器型 backend（macOS）

[Safarier](https://github.com/jasked/safarier) 是 macOS 原生多环境 Safari 浏览器（WebKit 内核 +
sing-box 代理隔离）。`backend="safarier"` 通过其 CLI 自动化桥（`safarier agent open/eval`）
把请求交给指定 profile 的真实 Safari 页面执行：

- 首次使用/目标 origin 变化时，调用 `agent open <profile> <origin>/ --background` 启动或复用
  profile 并导航到目标 origin；
- 调用 `agent eval <profile> <js>` 在页面上下文执行异步 `fetch()`（`credentials: 'include'`），
  由 WebKit 网络栈/ping-box 代理发出请求，带回 status/headers/body。

```python
from unireq import Client

with Client(
    backend="safarier",
    profile="Test Space",  # 必填：Safarier profile UUID 或名称
    # safarier_binary="/Applications/Safarier.app/Contents/MacOS/Safarier",  # 默认值
) as c:
    r = c.get("https://example.com/api/user")
    print(r.status_code, r.json())
```

配置选项（构造参数或 `extra={...}`）：

| 选项 | 说明 |
|---|---|
| `profile` | **必填**，Safarier profile UUID 或名称 |
| `safarier_binary` | Safarier 可执行路径（默认 `/Applications/Safarier.app/Contents/MacOS/Safarier`），也可传命令前缀列表（测试/自定义封装） |
| `safarier_navigate` | `"origin"`（默认，自动导航到目标 origin）或 `"none"`（假定页面已手动打开到目标 origin） |

适用边界（由浏览器型传输决定，能力已通过 `manages_cookies` / `manages_redirects` 声明）：

- **Cookie**：由 Safarier profile 的 WebKit 数据存储管理（含 HttpOnly，`credentials: 'include'`
  自动携带、登录态隔离在 profile 内）；JS 无法读取 `Set-Cookie`，因此不写入 `CookieStore`，
  也不支持 `cookies=` 参数或显式 `Cookie` 请求头；
- **重定向**：由浏览器自动跟随，`Response.history` 为空；不支持 `allow_redirects=False`；
- **verify / proxies / impersonate**：均由 Safarier profile 自身配置（真实 Safari 网络栈），
  在 unireq 侧设置会抛 `UnsupportedOptionError` / `ImpersonateNotSupportedError`；
- **同源约束**：`fetch()` 遵循浏览器同源/CORS 规则，adapter 通过导航页面到目标 origin 满足同源；
  若 origin 根发生跨域跳转，请直接请求最终 origin；
- **请求/响应大小**：请求体经 CLI 参数传入脚本（受 macOS 参数长度限制），响应经
  `evalResultJSON` 回传（Safarier 单条消息上限 8 MiB，base64 后约 6 MB 原始数据）；
- **并发**：同一 profile 的「导航 + eval」在进程内按 `(binary, profile)` 加锁串行化；
  不同 profile 可并发；
- 运行需要在 macOS 且安装 Safarier；非 macOS 环境可用自定义 fake CLI（`safarier_binary` 传命令
  前缀列表）做协议级测试，见 `tests/test_safarier_backend.py`。

## 扩展自定义 backend

### 最小同步 adapter（约 15 行）

适配器只负责**单跳传输**：禁止自动重定向、不要维护持久 cookie jar（核心会在请求头里注入
`Cookie`），拿到响应头后、读取 body 前调用 `on_headers(head)`。

```python
from unireq import Adapter, AdapterConfig, AdapterResponse, Headers, register_adapter
from unireq.models import AdapterCapabilities, PreparedRequest, ResponseHead


class MyAdapter(Adapter):
    name = "my_backend"
    capabilities = AdapterCapabilities()  # 默认 impersonate=NONE，native_async=False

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
        head = ResponseHead(
            status_code=raw.status,
            headers=Headers(raw.header_items),  # 保留重复的 Set-Cookie
            url=request.url,
        )
        if on_headers is not None:
            on_headers(head)
        return AdapterResponse(head=head, content=raw.body, raw=raw)

    def close(self) -> None:
        self.client.close()


register_adapter("my_backend", MyAdapter)

from unireq import Client

with Client(backend="my_backend") as c:
    print(c.get("https://example.com/").status_code)
```

> 同步 adapter 无需实现 `asend`，`AsyncClient` 会自动线程卸载执行 `send()`。

### 原生异步 adapter

继承 `Adapter`，声明 `capabilities = AdapterCapabilities(native_async=True)`，实现
`async def asend(request, on_headers=None)` 与 `async def aclose()`（`send` 也需实现供同步
`Client` 使用）。默认按独占租约使用；确认底层客户端并发安全后才可声明
`native_async_concurrent=True`。

### 能力声明 `AdapterCapabilities`

| 字段 | 默认 | 说明 |
|---|---|---|
| `impersonate` | `NONE` | `NONE` / `REQUEST`（每次请求传）/ `CONSTRUCTOR`（构造期固定，换指纹重建） |
| `native_async` | `False` | 是否实现原生 `asend`（声明为 True 但未实现会被注册校验拒绝） |
| `native_async_concurrent` | `False` | 原生实例是否允许并发共享（默认独占） |
| `supports_verify` | `True` | `False` 时 `verify=True` 视为不干预后端默认，`verify=False`/路径会报错 |
| `supports_proxies` | `True` | 是否支持代理 |
| `manages_cookies` | `False` | `True` 表示 Cookie 由外部浏览器/会话管理：核心跳过 Cookie 注入与 Set-Cookie 解析，拒绝 `cookies=`/`Cookie` 头 |
| `manages_redirects` | `False` | `True` 表示重定向由后端/浏览器自动跟随：核心跳过重定向循环，拒绝 `allow_redirects=False` |
| `config_options` | 空 | 构造期私有参数白名单（通过 `Client(extra=...)` 或 `Client(**kv)` 传入） |
| `request_options` | 空 | 请求级私有参数白名单（通过 `request(extra=...)` 或直接 kwargs 传入） |

### 自动发现（entry_points）

第三方包可在自己的 `pyproject.toml` 声明：

```toml
[project.entry-points."unireq.adapters"]
my_backend = "my_pkg.adapter:MyAdapter"
```

`unireq` 会在首次解析未知 backend 时懒加载并缓存；优先级：
**显式 `register_adapter` > entry_points > 内置 backend**；单个 entry point 导入失败会原样
抛出 `ImportError`，不影响其他 backend。

### 远程转发型传输

适配器不要求本地 session 对象：`send()` 可以直接把 `PreparedRequest`（method/url/headers/body）
编成 JSON 发给转发服务，把服务返回的 status/headers/body 组装成 `AdapterResponse` 即可；
Cookie 与重定向仍由核心统一管理。

## 设计约定

- **适配器契约只有一种**：`Adapter`（`api_version = 2`）。旧的五方法 `BaseAdapter` 兼容层已移除，
  `register_adapter` 只接受 `Adapter` 子类（未实现/不符合契约会抛 `TypeError`）。
- 客户端提供的公共 API：`Client(backend=..., cookies=..., headers=..., proxies=..., timeout=...,
  verify=..., impersonate=..., extra=..., max_redirects=...)`、`with Client`、便捷方法
  `get/post/...`、`switch_backend`、`via` / `via_impersonate` / `impersonate`、
  属性 `current_backend / cookies / headers / proxies / timeout / verify / extra`、
  `register_adapter(name, cls)` / `unregister_adapter(name)` / `resolve_adapter(name)` /
  `list_backends()`。
- 统一 `Response`（`.raw` 保留原生响应）；`cookies` 属性为 `CookieStore`
  （兼容 `get_dict / set(domain, path) / update`）；属性 getter 返回副本，setter 为覆盖语义。
- `switch_backend` 先构建新代际再发布（失败不破坏现有客户端）；`impersonate + via` 不泄漏指纹
  给临时 adapter；不支持的 `impersonate` 显式抛 `ImpersonateNotSupportedError`；
  传输异常原样抛出，不包装成 `BackendSwitchError`。

## 限制（明确不做）

- 不支持流式响应：`stream=True` 显式抛 `UnsupportedFeatureError`（预留扩展点）；
- 不提供自动重试 / 熔断 / 代理池（交由调用方或上层框架）；
- `safarier` 为浏览器型 backend（macOS 运行），受同源/CORS、浏览器 Cookie/重定向管理、
  CLI 参数/消息大小等约束；Windows/Linux 上可用 fake CLI 测试协议，真实联调需 macOS + Safarier；
- `cycronet` adapter 为实验性实现；`tls_client` / `cycronet` 的本地真实库测试在未安装对应
  可选依赖时自动跳过，请在部署环境安装后运行 `tests/test_real_backends.py` 验证。

## 代码风格

代码风格由 [ruff](https://docs.astral.sh/ruff/) 统一管理，配置在 `pyproject.toml` 的
`[tool.ruff]`（`line-length = 120`、`target-version = "py310"`，lint 规则
`E / F / W / I / B / UP`）：

```bash
python -m pip install -e ".[dev]"    # 安装 ruff（或直接 pip install ruff）
python -m ruff check .               # 静态检查
python -m ruff check . --fix         # 自动修复可修复项
python -m ruff format .              # 代码格式化
python -m ruff format --check .      # 只检查格式
```

一键验收脚本（按顺序执行 ruff check、ruff format --check、compileall、unittest）：

```bash
./check.sh      # Git Bash / macOS / Linux
check.bat       # Windows cmd / PowerShell
```

## 测试

```bash
python -m unittest discover -s tests -t . -v
```

使用 stdlib `unittest`（零额外依赖）；本地回环 `ThreadingHTTPServer`，不访问公网；
`requests` / `curl_cffi` 真实库测试自动运行，`tls_client` / `cycronet` 未安装时自动跳过；
`safarier` 通过 fake CLI（`tests/support/fake_safarier_cli.py`）跨平台验证协议，真实联调需 macOS + Safarier。

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
