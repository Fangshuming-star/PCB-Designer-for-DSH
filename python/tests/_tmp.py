"""测试用的临时目录助手：绕开受限 Windows 环境里 ``mkdtemp`` 的权限陷阱。

背景
----
``tempfile.mkdtemp`` 内部用 ``os.mkdir(path, 0o700)`` 建目录。在部分受限
Windows 环境（例如带 ACL 沙箱的宿主）里，按 0o700 建出来的目录会带一条
拒绝 ACE，连**创建者自己**都进不去，紧接着往里写文件就是
``PermissionError: [Errno 13]``；而 ``os.makedirs(path)``（默认模式）
建的目录正常。事后 ``os.chmod`` 补权限也没问题——问题只出在创建那一刻的
显式 mode。

做法
----
用「默认模式 mkdir + 随机名重试」实现 ``mkdtemp`` 同样的语义：唯一目录、
路径返回给调用方、删除由调用方负责（与标准库一致，测试里一般配
``addCleanup(shutil.rmtree, dir, True)``）。POSIX 上行为不变。

用法
----
    from . import _tmp            # 或 import _tmp（discover -s tests 时）

    d = _tmp.mkdtemp(prefix="ir-")
    with _tmp.tempdir(prefix="metrics-") as tmp:
        ...
"""
from __future__ import annotations

import os
import random
import shutil
import string
import tempfile
from contextlib import contextmanager

_ALPHABET = string.ascii_lowercase + string.digits


def mkdtemp(prefix: str = "tmp", dir: str | None = None) -> str:
    """替代 ``tempfile.mkdtemp``：唯一目录，默认模式创建。"""
    base = os.path.abspath(dir or tempfile.gettempdir())
    for _ in range(500):
        name = prefix + "".join(random.choice(_ALPHABET) for _ in range(10))
        path = os.path.join(base, name)
        try:
            os.makedirs(path)
        except FileExistsError:  # 撞名就重试
            continue
        return path
    raise FileNotFoundError(f"无法在 {base} 下创建临时目录")


@contextmanager
def tempdir(prefix: str = "tmp", dir: str | None = None):
    """替代 ``tempfile.TemporaryDirectory``。"""
    path = mkdtemp(prefix=prefix, dir=dir)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)
