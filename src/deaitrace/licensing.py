# 净痕 Studio · PureTrace v4.0.0 开源版
# 授权验证（卡密）已移除：本模块保留原接口，全部恒返回已授权状态。
"""开源版授权层：所有功能永久免费开放，无需卡密。"""
from __future__ import annotations

import hashlib
import re
import socket


def machine_code():
    """开源版保留设备码展示（基于主机名，仅作信息展示）。"""
    h = hashlib.sha256(("PureTrace-OSS:" + socket.gethostname()).encode("utf-8")).hexdigest().upper()[:12]
    return f"PT-{h[0:4]}-{h[4:8]}-{h[8:12]}"


def parse_machine_code(code=None):
    """兼容原接口：标准化 PT-XXXX-XXXX-XXXX。"""
    s = re.sub("[^0-9A-Fa-f]", "", (code or "").strip().upper().removeprefix("PT"))
    if len(s) != 12:
        raise ValueError("设备码格式不正确（应为 PT-XXXX-XXXX-XXXX）")
    return bytes.fromhex(s)


def verify_key(key_str=None):
    """开源版：任意输入均视为有效（卡密已废弃，保留接口兼容）。"""
    return {
        "valid": True,
        "reason": "",
        "machine_code": machine_code(),
        "bound": False,
        "permanent": True,
        "expires_at": "开源版永久有效",
        "days_left": None,
        "serial": "OSS-4.0",
        "key_masked": "",
    }


def current_status():
    """开源版：恒为已授权。"""
    return verify_key("")


def activate(key_str=None):
    """开源版：激活操作恒成功（不再落盘任何卡密文件）。"""
    return verify_key(key_str)


def deactivate():
    """开源版：退出授权后仍保持可用。"""
    return current_status()


def license_path():
    """开源版：不再使用卡密文件。"""
    return ""
