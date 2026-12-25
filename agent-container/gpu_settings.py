#!/usr/bin/env python3
"""开了显卡的容器（主控按本机设置 configs/local.container.json 的 gpu_agents 用 --gpus all 建，并传 CELESTE_GPU=1）
由入口脚本以 root 调用：把托管配置里 Claude Code 的 Bash 沙箱关掉。

原因：Claude Code 的 Bash 沙箱固定用 bubblewrap 的 --dev /dev 建一个最小的 /dev，显卡设备（WSL2 的 /dev/dxg、
Linux 的 /dev/nvidia*）不在里面，也没有放行设备的设置项，沙箱里的程序看不到显卡。容器本身、出站防火墙、
托管配置的其余各项（拒绝联网工具、钩子门禁等）都不变；只改 sandbox.enabled 这一项。

用法：python3 gpu_settings.py <托管配置路径>
"""
import json
import os
import sys
import tempfile


def disable_bash_sandbox(path: str) -> bool:
    """把 sandbox.enabled 设为 false，其余原样保留；原子替换，权限 644。返回这次是否改动了文件。"""
    with open(path, encoding='utf-8') as f:
        settings = json.load(f)
    if not isinstance(settings, dict) or not isinstance(settings.get('sandbox'), dict):
        raise ValueError('托管配置里没有 sandbox 一节')
    if settings['sandbox'].get('enabled') is False:
        return False
    settings['sandbox']['enabled'] = False
    folder = os.path.dirname(os.path.abspath(path))
    fd, temp = tempfile.mkstemp(prefix='.managed-settings-', dir=folder)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(settings, f, ensure_ascii=False, indent=2)
            f.write('\n')
        os.chmod(temp, 0o644)
        os.replace(temp, path)
    except BaseException:
        if os.path.exists(temp):
            os.unlink(temp)
        raise
    return True


if __name__ == '__main__':
    if len(sys.argv) != 2:
        print('用法：gpu_settings.py <托管配置路径>', file=sys.stderr)
        sys.exit(2)
    changed = disable_bash_sandbox(sys.argv[1])
    print('[gpu] 显卡容器：已关掉 Claude Code 的 Bash 沙箱' if changed else '[gpu] Bash 沙箱已是关闭状态')
