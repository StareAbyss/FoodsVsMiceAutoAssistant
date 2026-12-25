import base64
import datetime
import os
from html import escape
from uuid import uuid4

import cv2
import numpy
import numpy as np
from PyQt6 import QtWidgets, QtCore
from PyQt6.QtCore import pyqtSignal
from PyQt6.QtGui import QDesktopServices, QPixmap, QTextCursor
from PyQt6.QtWidgets import QApplication

from function.core.qmw_0_load_ui_file import QMainWindowLoadUI
from function.globals import SIGNAL, EXTRA
from function.globals.get_paths import PATHS
from function.globals.log import CUS_LOGGER


class MidSignalPrint:
    """
    模仿信号的类, 但其实本身完全不是信号, 是为了可以接受缺省参数而模仿的中间类,
    该类的emit方法是 一个可以输入 缺省的颜色 或 时间参数 来生成文本的方法
    并调用信号发送真正的信息
    """

    def __init__(self, signal_1):
        super().__init__()
        self.__signal_1 = signal_1
        # 色表放在 EXTRA 中供日志和其他用户界面共同使用，避免同一主题下
        # “普通说明”出现多套灰色。复制一份防止调用方意外修改全局配置。
        self.color_scheme = EXTRA.USER_TEXT_COLOR_SCHEMES.get(EXTRA.THEME).copy()

    def emit(self, text, color_level=9, color=None, time=True):
        """
        打印文本到 日志 + 用户UI
        :param text: 正文文本
        :param color_level: int 1 to 9
        :param color: 支持直接使用颜色代码
        :param time: 是否显示打印时间
        :return:
        """
        # 用户可在运行中切换亮暗主题，因此每次输出前同步一次色表；否则日志
        # 会一直沿用 FAA 启动瞬间的颜色，和刚切换的界面主题形成冲突。
        self.color_scheme = EXTRA.USER_TEXT_COLOR_SCHEMES.get(EXTRA.THEME).copy()
        if color_level in self.color_scheme:
            color = self.color_scheme[color_level]
        elif not color:
            color = self.color_scheme[9]
        # 处理缺省参数
        self.__signal_1.emit(text, color, time)


class MidSignalImage:
    """
    模仿信号的类, 但其实本身完全不是信号, 是为了可以接受缺省参数而模仿的中间类,
    该类的emit方法是 一个可以输入 numpy.ndarray 或 图片路径 并判断是否读取的方法
    并调用信号发送真正的图片
    """

    def __init__(self, signal_1, detail_signal):
        super().__init__()
        self.__signal_1 = signal_1
        self.__detail_signal = detail_signal

    def emit(self, image, *, summary=None, player_id=0):
        # 根据 路径 或者 numpy.ndarray 选择是否读取
        if type(image) is not np.ndarray:
            # 读取目标图像,中文路径兼容方案
            image_ndarray = cv2.imdecode(buf=np.fromfile(file=image, dtype=np.uint8), flags=-1)
        else:
            image_ndarray = image
        if summary is None:
            self.__signal_1.emit(image_ndarray)
            return

        # 同一条跨线程消息携带汇总与不可变 PNG 内容，避免后续生成的图片覆盖旧链接。
        try:
            encoded_ok, encoded = cv2.imencode('.png', image_ndarray)
            png = encoded.tobytes() if encoded_ok else b""
        except cv2.error:
            png = b""
        self.__detail_signal.emit(summary, png, player_id)


class MidSignalDialog:
    """
    模仿信号的类, 但其实本身完全不是信号, 是为了可以接受缺省参数而模仿的中间类,
    该类的emit方法是 一个可以输入 标题 正文 来生成弹窗的方法
    并调用信号发送真正信息
    """

    def __init__(self, signal_1):
        super().__init__()
        self.__signal_1 = signal_1

    def emit(self, title, text):
        # 处理缺省参数
        self.__signal_1.emit(title, text)


class QMainWindowLog(QMainWindowLoadUI):
    signal_dialog = pyqtSignal(str, str)  # 标题, 正文
    signal_print_to_ui_and_info_log = pyqtSignal(str, str, bool)
    signal_image_to_ui = pyqtSignal(numpy.ndarray)
    signal_drop_detail_to_ui = pyqtSignal(str, bytes, int)  # 汇总、PNG、玩家

    def __init__(self):
        # 继承父类构造方法
        super().__init__()

        # 并不是直接输出, 其emit方法是 一个可以输入 缺省的颜色 或 时间参数 来生成文本 调用 signal_print_to_ui_1
        SIGNAL.PRINT_TO_UI = MidSignalPrint(signal_1=self.signal_print_to_ui_and_info_log)
        self.signal_print_to_ui_and_info_log.connect(self.print_to_ui_and_info_log)

        # 用于支持 输入 路径 或 numpy.ndarray
        SIGNAL.IMAGE_TO_UI = MidSignalImage(
            signal_1=self.signal_image_to_ui, detail_signal=self.signal_drop_detail_to_ui)
        self.signal_image_to_ui.connect(self.image_to_ui)
        self._drop_details = {}
        self.signal_drop_detail_to_ui.connect(self.drop_detail_to_ui)

        # 链接弹窗 仅用于获得代码提示
        SIGNAL.DIALOG = MidSignalDialog(signal_1=self.signal_dialog)
        self.signal_dialog.connect(self.show_dialog)

        # Open links externally so QTextBrowser does not replace the log output.
        self.TextBrowser.setOpenLinks(False)
        self.TextBrowser.anchorClicked.connect(self.open_text_browser_link)

        # 打印默认输出提示
        self.start_print()

    def open_text_browser_link(self, url):
        """掉落详情在 FAA 内打开，其余链接仍交给系统浏览器。"""
        prefix = "faa:drop-detail/"
        target = url.toString()
        if target.startswith(prefix):
            detail = self._drop_details.get(target[len(prefix):])
            if detail is not None:
                self.show_drop_detail(*detail)
            return
        QDesktopServices.openUrl(url)

    def clear_log_history(self):
        """运行框清屏时释放已不存在的掉落链接数据。"""
        self.TextBrowser.clear()
        self._drop_details.clear()

    @QtCore.pyqtSlot(str, bytes, int)
    def drop_detail_to_ui(self, summary: str, png: bytes, player_id: int):
        """将一次汇总与其 PNG 绑定到唯一的历史链接，仅在 GUI 线程处理。"""
        content = escape(summary)
        if png:
            detail_id = uuid4().hex
            self._drop_details[detail_id] = (summary, png)
            link_color = EXTRA.get_user_text_color(5)
            content += f' <a href="faa:drop-detail/{detail_id}" style="color:#{link_color};">「点击查看掉落详情」</a>'
        color = EXTRA.USER_TEXT_COLOR_SCHEMES[EXTRA.THEME][9]
        self.TextBrowser.append(f'<span style="color:#{color};">{content}</span>')
        self.TextBrowser.verticalScrollBar().setValue(self.TextBrowser.verticalScrollBar().maximum())
        CUS_LOGGER.info(summary)

    def show_drop_detail(self, summary: str, png: bytes):
        """在独立非模态窗口中按原始像素显示，可滚动查看长图。"""
        pixmap = QPixmap()
        if not pixmap.loadFromData(png, "PNG"):
            return

        dialog = QtWidgets.QDialog(self)
        dialog.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle(summary)
        layout = QtWidgets.QVBoxLayout(dialog)
        scroll = QtWidgets.QScrollArea(dialog)
        scroll.setAlignment(QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignTop)
        image = QtWidgets.QLabel()
        image.setPixmap(pixmap)
        image.setFixedSize(pixmap.size())
        scroll.setWidget(image)
        layout.addWidget(scroll)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Close, dialog)
        buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Close).setText("关闭")
        buttons.rejected.connect(dialog.close)
        layout.addWidget(buttons)

        available = self.screen().availableGeometry()
        dialog.resize(min(max(320, pixmap.width() + 48), int(available.width() * 0.85)),
                      min(max(240, pixmap.height() + 96), int(available.height() * 0.85)))
        dialog.show()

    @staticmethod
    def start_print():
        """打印默认输出提示"""

        SIGNAL.PRINT_TO_UI.emit(
            text="嗷呜, 欢迎使用FAA-美食大战老鼠自动放卡作战小助手~",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="♦ 使用安全说明 ♦",
            color_level=1,
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="① 务必有二级密码",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="② 有一定的礼卷防翻牌异常",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="③ 贵重不绑卡/大量多余肥料放储藏室",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="④ 鼠标不在游戏内, 不玩有反外挂的游戏",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="♦ 使用疑难解决 ♦",
            color_level=1,
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            "<a href='https://stareabyss.top/FAA-WebSite'>点 &hearts; 我 &hearts; 看 &hearts; 在 &hearts; 线 &hearts; 文 &hearts; 档 &hearts; 和 &hearts; 视 &hearts; 频 &hearts; 教 &hearts; 学</a>",
            color_level=2,
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="新手入门 / 除错 / 深入使用 / 开发者, 都可以在线文档找到相关内容，网站若证书过期请坚持访问",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="任务或定时器开始运行后, 将锁定点击按钮时的配置文件, 不应用实时更改",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="FAA会向服务器发送战利品掉落Log以做掉落统计, 不传输<任何>其他内容",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="♦ 支持FAA ♦",
            color_level=1,
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="应用程序的开发和维护不仅耗时, 还需投入资金, 但FAA免费开放供大家使用",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="如果使用满意, 支持后续版本完善, 那么您的鼓励就是是FAA 持(不)续(跑)开(路)发 的最大动力!",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="您可以选择以下任意方式捐赠 ~",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="【微信-赞赏码】  下方直接扫码即可 (推荐)",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="【QQ-红包】  加入讨论QQ群后直接发送即可, 以防高仿",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="【B站充电】  B站大会员每月白嫖5B币券, 用于给UP充电",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="* 点我领券  account.bilibili.com/account/big/myPackage",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="* 点我充电  space.bilibili.com/34158086",
            time=False)
        SIGNAL.IMAGE_TO_UI.emit(
            image=os.path.join(PATHS["logo"], '赞赏码.png'))

        SIGNAL.PRINT_TO_UI.emit(
            text="",
            time=False)

        SIGNAL.PRINT_TO_UI.emit(
            text="♦ Github ♦",
            time=False,
            color_level=1)
        SIGNAL.PRINT_TO_UI.emit(
            text="<a href=https://github.com/StareAbyss/FoodsVsMiceAutoAssistant>点击跳转, 女装乞讨Star ing</a>",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="开源不易, 为我点个Star吧! 发送Issues是最有效的问题反馈渠道",
            time=False)

        SIGNAL.PRINT_TO_UI.emit(
            text="",
            time=False)

        SIGNAL.PRINT_TO_UI.emit(
            text="♦ Bilibili ♦",
            color_level=1,
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="<a href=https://www.bilibili.com/video/BV1owUFYHEPq>点击跳转, 查看劲爆宣传物料(不)</a>",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="UP主 - 直视深淵, 非全职非专一美食~ 但关注支持一下总是不亏的",
            time=False)

        SIGNAL.PRINT_TO_UI.emit(
            text="",
            time=False)

        SIGNAL.PRINT_TO_UI.emit(
            text="♦ QQ群组 ♦",
            color_level=1,
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="1群: 786921130  2群: 142272678",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="交流游戏和自动化, 获取帮助, 资源分享, 参与开发",
            time=False)

        SIGNAL.PRINT_TO_UI.emit(
            text="",
            time=False)

        SIGNAL.PRINT_TO_UI.emit(
            text="♦ 美食数据站 ♦",
            color_level=1,
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="<a href=https://msdzls.cn>点击跳转, 进入米苏物流</a>",
            time=False)
        SIGNAL.PRINT_TO_UI.emit(
            text="FAA X 米苏物流  数据统计就挂靠在这呢~ By 夏夜浅酌",
            time=False)

    # 用于展示弹窗信息的方法

    def cleanup_dialog(self):
        """清理对话框资源"""
        if self.log_dialog:
            self.text_browser.clear()  # 清空内容
            self.log_dialog.deleteLater()
            self.log_dialog = None

    @QtCore.pyqtSlot(str, str, bool)
    def print_to_ui_and_info_log(self, text: str, color: str, time: bool):
        """
        打印文本到输出框和日志
        """

        # 时间文本
        text_time = "[{}] ".format(datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")) if time else ""

        # 颜色文本
        text_all = f'<span style="color:#{color};">{text_time}{text}</span>'

        # 输出到输出框
        self.TextBrowser.append(text_all)

        # 自动滚动到最新消息
        self.TextBrowser.verticalScrollBar().setValue(
            self.TextBrowser.verticalScrollBar().maximum()
        )

        # 输出到日志和运行框
        CUS_LOGGER.info(text)

    @QtCore.pyqtSlot(numpy.ndarray)
    def image_to_ui(self, image_ndarray: numpy.ndarray):
        """
        :param image_ndarray: 必须是 numpy.ndarray 对象
        :return:
        """

        # 編碼字節流
        _, img_encoded = cv2.imencode('.png', image_ndarray)

        # base64
        img_base64 = base64.b64encode(img_encoded).decode('utf-8')

        image_html = f"<img src='data:image/png;base64,{img_base64}'>"

        # self.TextBrowser.insertHtml(image_html)

        # 输出到输出框
        self.TextBrowser.append(image_html)

        # 实时输出
        cursor = self.TextBrowser.textCursor()
        cursor.setPosition(cursor.position(), QTextCursor.MoveMode.MoveAnchor)
        cursor.setPosition(cursor.position() + 1, QTextCursor.MoveMode.KeepAnchor)  # 移动到末尾
        self.TextBrowser.setTextCursor(cursor)
        QApplication.processEvents()

    @QtCore.pyqtSlot(str, str)
    def show_dialog(self, title, message):
        # 创建/获取对话框实例
        if not hasattr(self, 'log_dialog') or not self.log_dialog:
            self.log_dialog = QtWidgets.QDialog()
            self.log_dialog.setWindowTitle("问题通知")
            self.log_dialog.resize(800, 400)

            # 创建带滚动条的文本框
            self.text_browser = QtWidgets.QTextBrowser(self.log_dialog)
            layout = QtWidgets.QVBoxLayout(self.log_dialog)
            layout.addWidget(self.text_browser)

            # 添加关闭按钮
            btn_close = QtWidgets.QPushButton("关闭", self.log_dialog)
            btn_close.clicked.connect(self.cleanup_dialog)  # 修改连接方法

            layout.addWidget(btn_close)

            # 绑定关闭事件
            self.log_dialog.finished.connect(self.cleanup_dialog)

        # 格式化日志内容
        log_content = f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {title}: {message}\n"

        # 追加内容并自动滚动
        self.text_browser.append(log_content)
        self.text_browser.verticalScrollBar().setValue(
            self.text_browser.verticalScrollBar().maximum()
        )

        # 显示对话框
        if not self.log_dialog.isVisible():
            self.log_dialog.show()
