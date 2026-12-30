from __future__ import annotations

from typing import Literal

# 内置 backend 标识符（自定义 backend 可以是任意非空字符串）。
BuiltinBackend = Literal["requests", "curl_cffi", "cycronet", "tls_client"]
# 对外统一使用 str（放开第三方自定义 backend 名称）。
BackendType = str
