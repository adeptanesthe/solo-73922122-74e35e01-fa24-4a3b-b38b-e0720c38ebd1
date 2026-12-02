"""NFT 组合装备整包交割账本服务。

模块划分：
- config  : 运行路径等配置（全部可用环境变量覆盖）
- errors  : 领域错误 -> HTTP 状态码映射
- db      : SQLite 连接与建表脚本
- schemas : 请求体模型
- service : 全部领域规则与事务边界（装配/拆出/过户/历史核对）
- main    : FastAPI 路由与异常处理
"""

__version__ = "1.0.0"
