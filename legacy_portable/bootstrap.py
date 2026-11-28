# -*- coding: utf-8 -*-
"""
环境自检 + 依赖安装 + 启动引导

设计原则：**任何下载和安装动作，都先说明、再征求同意**，用户拒绝就干净退出。

用法：
    python bootstrap.py            # 正常启动（缺依赖会询问是否安装）
    python bootstrap.py --check    # 只体检，不安装、不启动
    python bootstrap.py --yes      # 无人值守，缺什么装什么（CI 用）
    python bootstrap.py --port 8600
"""

import argparse
import importlib.util
import os
import platform
import shutil
import socket
import subprocess
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MIRROR = "https://pypi.tuna.tsinghua.edu.cn/simple"

# (import 名, pip 包名, 用途说明)
REQUIRED = [
    ("streamlit", "streamlit", "界面框架"),
    ("pandas", "pandas", "数据处理"),
    ("numpy", "numpy", "数值计算"),
    ("altair", "altair", "图表渲染"),
    ("openpyxl", "openpyxl", "读取 Excel 排班表"),
]

DATA_FILES = ["daily_report.csv", "appointment.csv", "delivery.csv",
              "complaint.csv", "staff_roster.csv"]

# 代码文件完整性检查。
# 为什么要在启动前查：缺一个 py，报出来的是 app.py 里某行的 ModuleNotFoundError，
# 用户根本看不出「是解压不完整」，只会以为程序坏了。这里提前拦住并说人话。
CODE_FILES = [
    ("app.py", "界面主程序"),
    ("agent_logic.py", "指标计算与异常判定"),
    ("sentinel_db.py", "分库路由与持久化"),
    ("health.py", "数据体检"),
    ("privacy.py", "脱敏层"),
    ("llm_provider.py", "模型接入"),
    ("bootstrap.py", "启动器"),
]

# 防止"换解释器"逻辑无限递归
REEXEC_FLAG = "SENTINEL_BOOTSTRAP_REEXEC"


# ---------------------------------------------------------------- 输出工具

def say(msg: str = "") -> None:
    print(msg, flush=True)


def rule(char: str = "=", width: int = 58) -> None:
    say(char * width)


def ask(question: str, default_no: bool = True) -> bool:
    """征询同意。默认回答「否」，用户直接回车 = 拒绝。"""
    tip = " [y/N]: " if default_no else " [Y/n]: "
    try:
        ans = input(question + tip).strip().lower()
    except (EOFError, KeyboardInterrupt):
        say("\n已取消。")
        return False
    if not ans:
        return not default_no
    return ans in ("y", "yes", "是", "好", "1")


def human_mb(num_bytes: int) -> str:
    return f"{num_bytes / 1024 / 1024:.0f} MB"


# ---------------------------------------------------------------- 检查项

def missing_packages() -> list[tuple[str, str, str]]:
    """返回缺失的依赖列表。用 find_spec 而不是 import，速度快且不执行包代码。"""
    missing = []
    for mod, pip_name, desc in REQUIRED:
        if importlib.util.find_spec(mod) is None:
            missing.append((mod, pip_name, desc))
    return missing


def _interpreter_has_deps(exe: str) -> bool:
    """探测某个解释器是否已经装齐依赖（子进程探测，不影响当前进程）。"""
    mods = "[" + ",".join(f"'{m}'" for m, _, _ in REQUIRED) + "]"
    code = (
        "import importlib.util,sys;"
        f"sys.exit(0 if all(importlib.util.find_spec(m) for m in {mods}) else 1)"
    )
    try:
        return subprocess.call(
            [exe, "-c", code],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
        ) == 0
    except Exception:
        return False


def find_ready_interpreter(current: str) -> str | None:
    """
    当前解释器缺依赖时，找一个"已经装好"的别的解释器。

    真实场景：机器上装了多个 Python，PATH 里的那个是干净的，
    而项目用的是某个虚拟环境 —— 这时候直接复用现成的，比重新下载安装更合理。
    """
    home = os.path.expanduser("~")
    candidates: list[str] = [
        os.path.join(home, ".workbuddy-ai", "binaries", "python", "envs", "default",
                     "Scripts", "python.exe"),
    ]
    local = os.environ.get("LOCALAPPDATA", "")
    for ver in ("314", "313", "312", "311", "310"):
        candidates.append(os.path.join(local, "Programs", "Python", f"Python{ver}", "python.exe"))
    for name in ("python", "python3"):
        found = shutil.which(name)
        if found:
            candidates.append(found)

    for exe in candidates:
        if not exe or not os.path.exists(exe):
            continue
        if os.path.normcase(exe) == os.path.normcase(current):
            continue
        if _interpreter_has_deps(exe):
            return exe
    return None


def ensure_streamlit_credentials() -> bool:
    """
    写一个空的 ~/.streamlit/credentials.toml。
    否则 Streamlit 首次运行会卡在「Welcome to Streamlit! Email:」等输入，
    端口一直不监听 —— 对方会以为程序坏了。
    这是本地小配置文件，不涉及下载。
    """
    path = os.path.join(os.path.expanduser("~"), ".streamlit", "credentials.toml")
    if os.path.exists(path):
        return False
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write('[general]\nemail = ""\n')
        return True
    except Exception:
        return False


def install_deps(assume_yes: bool) -> bool:
    """安装依赖：先走国内镜像，失败自动回退官方源。"""
    req = os.path.join(BASE_DIR, "requirements.txt")
    if not os.path.exists(req):
        say("  [错误] 找不到 requirements.txt，无法自动安装。")
        return False

    attempts = [
        ("清华镜像", [sys.executable, "-m", "pip", "install", "-r", req, "-i", MIRROR]),
        ("官方源", [sys.executable, "-m", "pip", "install", "-r", req]),
    ]
    for idx, (name, cmd) in enumerate(attempts, 1):
        say(f"  正在从{name}安装…（第 {idx} 次尝试，请稍候）")
        try:
            code = subprocess.call(cmd)
        except KeyboardInterrupt:
            say("\n  已中断。")
            return False
        if code == 0:
            say("  安装完成 ✓")
            return True
        if idx < len(attempts):
            say("  这次没成功，换源重试…")

    say()
    say("  [失败] 自动安装未成功。可以手动执行：")
    say(f"         {sys.executable} -m pip install -r requirements.txt")
    return False


def ensure_data(assume_yes: bool) -> bool:
    """检查演示数据，缺了就本地生成（不联网）。"""
    data_dir = os.path.join(BASE_DIR, "data")
    absent = [f for f in DATA_FILES if not os.path.exists(os.path.join(data_dir, f))]
    if not absent:
        say(f"[2/4] 演示数据       : 齐全 ✓（{len(DATA_FILES)} 张表）")
        return True

    say(f"[2/4] 演示数据       : 缺少 {len(absent)} 个文件")
    say(f"      将运行 generate_mock_data.py 在本地生成（不联网、不下载）。")
    if not (assume_yes or ask("      现在生成吗？", default_no=False)):
        say("      已跳过。没有数据的话页面会是空的。")
        return True

    script = os.path.join(BASE_DIR, "generate_mock_data.py")
    code = subprocess.call([sys.executable, script], cwd=BASE_DIR)
    if code != 0:
        say("      [警告] 数据生成失败，页面可能为空。")
        return False
    say("      数据已生成 ✓")
    return True


# ---------------------------------------------------------------- 端口检测

def port_free(port: int) -> bool:
    """
    端口是否可用：既没有服务在监听，也能成功 bind。

    为什么要两步？
      只看 bind —— Windows 上别的进程监听 0.0.0.0:8501 时，绑 127.0.0.1:8501
      通常也会失败，但某些 SO_REUSEADDR 场景下能绑上，结果启动后还是冲突。
      只看 connect —— 端口可能被非监听方式占用（少见）。
      两个都过才算干净。
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        if s.connect_ex(("127.0.0.1", port)) == 0:
            return False
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False


def pick_port(preferred: int, span: int = 20) -> int | None:
    """从 preferred 开始往后找第一个可用端口；找不到返回 None。"""
    if port_free(preferred):
        return preferred
    for p in range(preferred + 1, preferred + span + 1):
        if port_free(p):
            return p
    return None


# ---------------------------------------------------------------- 主流程

def main() -> int:
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--check", action="store_true", help="只体检，不安装、不启动")
    ap.add_argument("--yes", action="store_true", help="全部自动同意（无人值守）")
    ap.add_argument("--port", type=int, default=8501, help="服务端口，默认 8501")
    args = ap.parse_args()

    if sys.version_info < (3, 10):
        say(f"[错误] 需要 Python 3.10 或更高版本，当前是 {platform.python_version()}。")
        say("       代码用了 PEP 604 类型标注（str | None），3.9 会直接报错。")
        say("       请安装新版 Python：https://www.python.org/downloads/")
        return 1

    rule()
    say("   门店经营异常哨兵 Agent  ·  环境自检")
    rule()
    say(f"Python    : {platform.python_version()}  ({platform.architecture()[0]})")
    say(f"解释器    : {sys.executable}")
    say(f"工作目录  : {BASE_DIR}")

    # ---------- 0/4 代码文件完整性 ----------
    _missing_code = [(f, d) for f, d in CODE_FILES
                     if not os.path.exists(os.path.join(BASE_DIR, f))]
    if _missing_code:
        say("代码文件  : 不完整 ✗")
        say()
        for _f, _d in _missing_code:
            say(f"      缺少 {_f}（{_d}）")
        say()
        say("      程序文件没有被完整解压/复制。请重新解压整个压缩包，")
        say("      解压到新目录后再双击「启动.bat」—— 不要只挑几个文件复制。")
        say()
        rule()
        return 1
    say(f"代码文件  : 齐全 ✓（{len(CODE_FILES)} 个）")
    say()

    # ---------- 1/4 依赖 ----------
    missing = missing_packages()
    if not missing:
        say("[1/4] 运行依赖       : 齐全 ✓（" + " / ".join(m for m, _, _ in REQUIRED) + "）")
    else:
        # 先看本机有没有别的 Python 已经装好了 —— 有就换过去，别浪费用户时间重装
        if not os.environ.get(REEXEC_FLAG):
            better = find_ready_interpreter(sys.executable)
            if better:
                say("[1/4] 运行依赖       : 当前解释器缺少依赖")
                say(f"      但发现另一个已装好的环境：{better}")
                say("      改用这个环境启动（无需安装任何东西）。")
                say()
                env = dict(os.environ, **{REEXEC_FLAG: "1"})
                return subprocess.call(
                    [better, os.path.abspath(__file__)] + sys.argv[1:], env=env
                )

        names = "、".join(f"{p}（{d}）" for _, p, d in missing)
        say(f"[1/4] 运行依赖       : 缺少 {names}")
        if args.check:
            say()
            say("体检结果：需要安装依赖。去掉 --check 后运行即可自动处理。")
            return 1

        say()
        say("      安装这几个包预计下载 40~80 MB，来源：")
        say(f"        {MIRROR}（失败会自动改用官方源）")
        say()
        if not (args.yes or ask("      现在安装吗？")):
            say()
            say("已取消，未做任何改动。需要时手动执行：")
            say(f"  {sys.executable} -m pip install -r requirements.txt")
            return 1
        if not install_deps(args.yes):
            return 1

    # ---------- 2/4 数据 ----------
    ensure_data(args.yes)

    # ---------- 3/4 首次运行引导 ----------
    if ensure_streamlit_credentials():
        say("[3/4] 首次运行配置   : 已写入跳过引导的配置 ✓")
    else:
        say("[3/4] 首次运行配置   : 已就绪 ✓")

    if args.check:
        say("[4/4] 启动           : 跳过（--check 模式）")
        say()
        say("体检结果：环境完好，可以直接启动。")
        return 0

    # ---------- 4/4 启动 ----------
    # 端口被占用（最常见原因：上次的窗口没关）时自动往后找，不再直接失败
    port = pick_port(args.port)
    if port is None:
        say("[4/4] 启动服务       : 失败")
        say()
        say(f"      端口 {args.port} ~ {args.port + 20} 全部被占用。")
        say("      请关闭占用的窗口，或手动指定其他端口：")
        say("        python bootstrap.py --port 9000")
        say()
        return 1

    if port != args.port:
        say(f"[4/4] 启动服务       : 端口 {args.port} 已被占用 → 自动改用 {port}")
        say(f"      访问地址：http://localhost:{port}")
        say("      （多半是上次的窗口没关。关掉它，下次就还用原端口）")
    else:
        say(f"[4/4] 启动服务       : http://localhost:{port}")
    say()
    rule("-")
    say("  按 Ctrl+C 可停止服务")
    rule("-")
    say()

    cmd = [
        sys.executable, "-m", "streamlit", "run", os.path.join(BASE_DIR, "app.py"),
        "--server.port", str(port),
        "--browser.gatherUsageStats", "false",
    ]
    try:
        return subprocess.call(cmd, cwd=BASE_DIR)
    except KeyboardInterrupt:
        say("\n已停止。")
        return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        say("\n已取消。")
        sys.exit(130)
