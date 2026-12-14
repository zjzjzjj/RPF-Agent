"""证书核验 Provider 层（P1 自动查询）。

一家发证机构一个适配器（providers/），统一经 outguard 出网控制（白名单+
限速+磁盘缓存+熔断）。查不到/失败一律降级 unknown/pending，永不猜。
"""
