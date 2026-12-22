# -*- coding: utf-8 -*-
"""开源版授权模块（纯 Python 占位实现）。

原商业版通过本模块校验授权；开源分发版移除了授权校验逻辑，
保留同名接口以兼容 asset_manager / ui.layout 等已编译模块。
"""
import os


def verify_license(*args, **kwargs):
    """校验授权：开源版一律通过。返回 (ok, info)。"""
    return True, {"valid": True, "edition": "open-source"}


def license_info(*args, **kwargs):
    return {"valid": True, "edition": "open-source", "type": "open-source",
            "machine": "", "user": "open-source", "expire": ""}


def issue_license(*args, **kwargs):
    raise NotImplementedError("开源版不提供授权签发")


def load_public_key(*args, **kwargs):
    return None


def load_private_key(*args, **kwargs):
    return None


def get_license_path(*args, **kwargs):
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "config", "license.json")
