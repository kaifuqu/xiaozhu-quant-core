"""xq 异常体系。"""


class XqError(Exception):
    """所有 xq 异常的基类。"""


class ConfigError(XqError):
    """配置非法（未知键、类型错误、取值越界）。"""


class DataError(XqError):
    """数据缺失、格式错误、尚未就绪。"""


class GateRejected(XqError):
    """放行门禁未通过：禁止实盘。"""


class BrokerError(XqError):
    """撮合/账户层面的非法操作。"""


class StrategyError(XqError):
    """策略注册或执行错误。"""
