"""路径配置后端：配置持久化、目录浏览、模型扫描与校验。

本轮只提供后端能力，由 webui 层通过 ``wb.config_api.router`` 挂载。
"""

__all__ = ["config", "config_api"]
