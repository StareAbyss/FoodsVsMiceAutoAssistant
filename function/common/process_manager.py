import os
import subprocess
import time

import psutil
import pythoncom
import win32con
import win32gui
import win32process
import winerror
from win32com.client import VARIANT, dynamic


def close_all_software_by_name(software_name: str):
    """
    根据软件名称关闭所有相关进程
    该函数会遍历所有正在运行的进程，如果进程名称与指定的软件名称匹配，则终止该进程并记录关闭操作的日志信息
    如果在关闭过程中遇到进程不存在、访问被拒绝或僵尸进程的情况则记录错误日志
    :param software_name: 要关闭的软件名称
    :return: None
    """

    for proc in psutil.process_iter(['pid', 'name']):
        try:
            if proc.info['name'] == software_name:
                proc.terminate()
                print(f"[程序开关] 已关闭 {software_name} (PID: {proc.info['pid']})")
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess) as e:
            print(f"[程序开关] 关闭 {software_name} 时出错: {e}")
            pass


def close_software_by_title(window_title: str):
    """
    根据窗口标题关闭指定窗口。

    该函数会根据提供的窗口标题查找对应的窗口句柄，并发送关闭消息以关闭窗口。

    :param window_title: 要关闭的窗口标题
    :return: None
    """

    # 根据标题名获取窗口句柄
    hd = win32gui.FindWindow(None, window_title)

    # 根据句柄值关闭窗口
    close_hd = win32gui.SendMessage(hd, win32con.WM_CLOSE)


def start_software_with_args(executable_path: str, *args: str) -> bool:
    """由 Windows 桌面启动游戏大厅，避免 IDE 重启 FAA 时一并清理其子进程。

    Args:
        executable_path: 游戏大厅的可执行文件路径。
        *args: 分开传入的游戏和小号参数。

    Returns:
        是否已发出启动请求。实际窗口仍需通过游戏句柄确认。
    """
    def launch_from_desktop() -> None:
        """取得桌面所在的资源管理器实例，让它负责创建进程。"""
        swc_desktop = 8
        swfo_needdispatch = 1
        hwnd = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
        windows = dynamic.Dispatch("Shell.Application").Windows()
        desktop = windows.FindWindowSW(0, 0, swc_desktop, hwnd, swfo_needdispatch)
        desktop.Document.Application.ShellExecute(
            executable_path,
            subprocess.list2cmdline(args),
            os.path.dirname(executable_path),
            "open",
            win32con.SW_SHOWNORMAL,
        )

    # ShellExecute 也能打开文档和网址，登录设置在这里仅用于启动本地程序。
    if not executable_path or not executable_path.lower().endswith(".exe") or not os.path.isfile(executable_path):
        print(f"[程序开关] 无效的游戏大厅路径：{executable_path}")
        return False
    executable_path = os.path.abspath(executable_path)
    try:
        # 启动大厅的 Qt 工作线程需要单独初始化 COM。
        pythoncom.CoInitializeEx(pythoncom.COINIT_APARTMENTTHREADED)
        try:
            launch_from_desktop()
        finally:
            pythoncom.CoUninitialize()
        print(f"[程序开关] 已请求 Windows 桌面启动 {executable_path}")
        return True
    except (pythoncom.com_error, AttributeError) as error:
        # 无法访问桌面时保留直接启动能力，但 IDE 仍可能按父子关系关闭大厅。
        print(f"[程序开关] Windows 桌面不可用，改为直接启动，大厅可能随 FAA 退出：{error}")

    command = [executable_path, *args]
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        try:
            subprocess.Popen(command, creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB)
        except OSError as error:
            if getattr(error, "winerror", None) != winerror.ERROR_ACCESS_DENIED:
                raise
            # 旧启动器或外部 Job 可能未允许脱离，沿用普通启动以免大厅无法打开。
            subprocess.Popen(command, creationflags=flags)
        return True
    except OSError as error:
        print(f"[程序开关] 启动 {executable_path} 时出错：{error}")
        return False


def get_executable_path_by_name(process_name):
    """
    根据进程名获取可执行文件的文件系统路径
    :param process_name: 进程名
    :return: str or None: 如果找到匹配的进程，返回其可执行文件的路径；否则返回 None
    """

    for proc in psutil.process_iter(['pid', 'name', 'exe']):
        try:
            if proc.info['name'] == process_name:
                return proc.info['exe']
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass
    return None


def get_pid_by_name(process_name):
    process_pids = []
    for proc in psutil.process_iter(['pid', 'name']):
        if proc.info['name'] == process_name:
            process_pids.append(proc.info['pid'])
    return process_pids


def get_all_hwnd(hwnd, mouse, login_handle, window_title_list, exe_name):
    if not (win32gui.IsWindow(hwnd) and win32gui.IsWindowEnabled(hwnd) and win32gui.IsWindowVisible(hwnd)):
        return

    nID = win32process.GetWindowThreadProcessId(hwnd)
    # print(nID,win32gui.GetWindowText(hwnd))
    del nID[0]

    for abc in nID:

        try:
            pro = psutil.Process(abc).name()

        except psutil.NoSuchProcess:
            pass

        else:
            # print(abc,win32gui.GetWindowText(hwnd))
            if not pro == exe_name:
                continue
            # print(f"进程ID:{abc}, 窗口句柄:{hwnd}, 标题:{win32gui.GetWindowText(hwnd)}")
            login_handle[abc] = hwnd
            if win32gui.GetWindowText(hwnd):
                window_title_list.append(win32gui.GetWindowText(hwnd))


def get_path_and_sub_titles(exe_name: str = "360Game.exe"):
    """
    获取指定可执行文件的路径及其关联窗口的标题
    :param exe_name: 可执行文件的名称
    :return: tuple, 包含可执行文件路径和窗口标题列表的元组 按名称排序
    """

    login_handle = {}  # 进程id: 窗口句柄
    window_title_list = []

    # 获取名为 exe_name 的可执行文件路径
    path = get_executable_path_by_name(exe_name)

    # 枚举所有顶级窗口，并使用 get_all_hwnd 函数处理每个窗口
    win32gui.EnumWindows(lambda hwnd, mouse: get_all_hwnd(hwnd, mouse, login_handle, window_title_list, exe_name), 0)

    # 对 log_int_title 列表进行排序，以便按字母顺序返回窗口标题
    window_title_list.sort()

    print(f"[窗口操作] 根据软件名称{exe_name}, 获取其文件系统路径为:{path}, 窗口标题list为:{window_title_list}")
    return path, window_title_list


if __name__ == "__main__":
    def test_get_path_and_sub_titles():
        # # 启动 360Game.exe 并传递参数
        # executable_path = r"E:\360Game5\bin\360Game.exe"
        # args = create_start_args(1)
        # process = start_software_with_args(executable_path, *args)

        path, sub_window_titles = get_path_and_sub_titles(exe_name="360Game.exe")

        print(path, sub_window_titles)


    def test_close():

        # 关闭所有目标窗口
        for window_title in ["锑食-微端", "小号2 | 锑食-微端"]:
            close_software_by_title(window_title=window_title)
            time.sleep(1)

        _, sub_window_titles = get_path_and_sub_titles()

        if len(sub_window_titles) == 1 and sub_window_titles[0] == "360游戏大厅":
            # 只有一个360大厅主窗口, 鲨了它
            close_software_by_title("360游戏大厅")
            # 等待悄悄打开的360后台 准备一网打尽
            time.sleep(2)

        if len(sub_window_titles) == 0:
            # 不再有窗口了, 可以直接根据软件名称把后台杀干净
            close_all_software_by_name("360Game.exe")


    test_close()
