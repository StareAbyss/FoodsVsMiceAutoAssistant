import base64
import datetime
from html import escape
import os
from uuid import uuid4

import cv2
import numpy
import numpy as np
from PyQt6 import QtWidgets, QtCore
from PyQt6.QtCore import pyqtSignal
from PyQt6.QtGui import (
    QColor, QDesktopServices, QFontMetricsF, QPixmap, QTextBlockFormat, QTextCharFormat, QTextCursor,
    QTextFormat, QTextFrameFormat, QTextLength,
)
from PyQt6.QtWidgets import QApplication

from function.common.run_log_context import current_log_route
from function.core.qmw_0_load_ui_file import QMainWindowLoadUI
from function.widget.run_log_panel import RunLogPanel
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

    def emit(self, text, color_level=9, color=None, time=True, *, task_heading=False,
             log_route=None, parallel_event="", shared=False):
        """
        打印文本到 日志 + 用户UI
        :param text: 正文文本
        :param color_level: int 1 to 9
        :param color: 支持直接使用颜色代码
        :param time: 是否显示打印时间
        :param task_heading: 任务序列事项或阶段标题，使用运行框标题色带
        :param log_route: 可显式传入批次及角色归属，省略则捕获当前业务线程上下文
        :param parallel_event: 并行批次的开始、角色完成或关闭事件
        :param shared: 公共同步提示不进入独立的角色日志区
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
        route = log_route if log_route is not None else current_log_route()
        if shared and route is not None:
            route = route.for_player(0)
        self.__signal_1.emit(text, color, time, task_heading, route, parallel_event)


class MidSignalImage:
    """普通图片直接显示，掉落汇总将同一次战斗的图片绑定到一条日志。"""

    def __init__(self, signal_1, detail_signal):
        super().__init__()
        self.__signal_1 = signal_1
        self.__detail_signal = detail_signal

    def emit(self, image, *, summary=None, player_id=0):
        """接收图片路径、图像数组或按玩家和掉落类型命名的汇总图。"""
        if not isinstance(image, (np.ndarray, dict)):
            image = cv2.imdecode(buf=np.fromfile(file=image, dtype=np.uint8), flags=-1)
        if summary is None:
            self.__signal_1.emit(image)
            return

        # 在业务线程保存每张图的快照，避免后续战斗覆盖历史链接。
        images = image if isinstance(image, dict) else {"": image}
        details = []
        for title, data in images.items():
            try:
                encoded_ok, encoded = cv2.imencode(".png", data)
                png = encoded.tobytes() if encoded_ok else b""
            except cv2.error:
                # 保留失败图片的位置，其他玩家的图片仍可查看。
                png = b""
            details.append((title, png))
        route = current_log_route()
        if route is not None and player_id in (1, 2):
            route = route.for_player(player_id)
        self.__detail_signal.emit(summary, tuple(details), route)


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
    signal_print_to_ui_and_info_log = pyqtSignal(str, str, bool, bool, object, str)
    signal_image_to_ui = pyqtSignal(numpy.ndarray)
    signal_drop_detail_to_ui = pyqtSignal(str, object, object)  # 汇总、带标题的图片、并行批次归属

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

        # 运行框中每个普通或角色日志区均由统一入口打开链接，保留历史。
        self.TextBrowser = RunLogPanel(self.TextBrowser)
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

    @QtCore.pyqtSlot(str, object, object)
    def drop_detail_to_ui(self, summary: str, details: tuple, route=None):
        """将一组掉落图绑定到同一条历史链接，仅在 GUI 线程处理。"""
        browser = self.TextBrowser.browser_for(route)
        if browser is None:
            CUS_LOGGER.info(summary)
            return
        content = escape(summary)
        if any(png for _, png in details):
            detail_id = uuid4().hex
            self._drop_details[detail_id] = (summary, details)
            link_color = EXTRA.get_user_text_color(5)
            content += f'<a href="faa:drop-detail/{detail_id}" style="color:#{link_color};">点击查看掉落详情</a>'
        color = EXTRA.USER_TEXT_COLOR_SCHEMES[EXTRA.THEME][9]
        self._append_log_html(f'<span style="color:#{color};">{content}</span>', browser=browser)
        browser.verticalScrollBar().setValue(browser.verticalScrollBar().maximum())
        self.TextBrowser.verticalScrollBar().setValue(self.TextBrowser.verticalScrollBar().maximum())
        CUS_LOGGER.info(summary)

    def show_drop_detail(self, summary: str, details: tuple):
        """按玩家展示战利品和宝箱，屏幕较窄时上下排列，保留原图尺寸。"""
        dialog = QtWidgets.QDialog(self)
        dialog.setAttribute(QtCore.Qt.WidgetAttribute.WA_DeleteOnClose)
        dialog.setWindowTitle(summary)
        layout = QtWidgets.QVBoxLayout(dialog)
        scroll = QtWidgets.QScrollArea(dialog)
        scroll.setAlignment(QtCore.Qt.AlignmentFlag.AlignLeft | QtCore.Qt.AlignmentFlag.AlignTop)
        content = QtWidgets.QWidget()
        grid = QtWidgets.QGridLayout(content)
        grid.setSizeConstraint(QtWidgets.QLayout.SizeConstraint.SetFixedSize)
        grid.setHorizontalSpacing(16)
        available = self.screen().availableGeometry()
        max_width = int(available.width() * 0.85)
        rows_per_column = 2
        for index, (title, png) in enumerate(details):
            # 汇总图宽度相同，第一组排好后即可判断两列是否放得下。
            if index == 2 and grid.sizeHint().width() * 2 + 48 > max_width:
                rows_per_column = len(details)
            column, row = divmod(index, rows_per_column)
            if title:
                grid.addWidget(QtWidgets.QLabel(title), row * 2, column)
            image = QtWidgets.QLabel()
            pixmap = QPixmap()
            if pixmap.loadFromData(png, "PNG"):
                image.setPixmap(pixmap)
                image.setFixedSize(pixmap.size())
            else:
                image.setText("图片加载失败")
            grid.addWidget(image, row * 2 + 1, column, QtCore.Qt.AlignmentFlag.AlignTop)
        scroll.setWidget(content)
        layout.addWidget(scroll)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Close, dialog)
        buttons.button(QtWidgets.QDialogButtonBox.StandardButton.Close).setText("关闭")
        buttons.rejected.connect(dialog.close)
        layout.addWidget(buttons)

        size = content.sizeHint()
        dialog.resize(min(max(320, size.width() + 48), max_width),
                      min(max(240, size.height() + 96), int(available.height() * 0.85)))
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

    def _append_log_html(self, content: str, *, task_heading: bool = False, browser=None):
        """在普通或角色日志区使用原生文本格式，标题自动适应可用宽度。"""
        if browser is None:
            browser = self.TextBrowser.public
        cursor = QTextCursor(browser.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        block = QTextBlockFormat()
        trailer_property = QTextFormat.Property.UserProperty.value
        if task_heading:
            if browser.document().isEmpty() or cursor.blockFormat().boolProperty(trailer_property):
                # 开头或连续标题之间的结构性空段落不应占据正常日志的一整行。
                spacer = QTextBlockFormat()
                spacer.setLineHeight(1, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
                cursor.setBlockFormat(spacer)
            # 段落背景只覆盖字形行高，无法随行距居中；文本框的实际内边距才会撑高色带。
            frame_format = QTextFrameFormat()
            frame_format.setWidth(QTextLength(QTextLength.Type.PercentageLength, 100))
            frame_format.setBorder(0)
            frame_format.setPadding(round(QFontMetricsF(browser.font()).height() * 0.2))
            frame_format.setBackground(QColor("#354354" if EXTRA.THEME == "dark" else "#e5edf6"))
            title_cursor = cursor.insertFrame(frame_format).firstCursorPosition()
            title_cursor.insertHtml(content)
            block.setAlignment(QtCore.Qt.AlignmentFlag.AlignLeft)
            title_cursor.setBlockFormat(block)

            # Qt 在文本框之后自动创建空段落，下一条日志直接复用，而不是额外插入空行。
            cursor.movePosition(QTextCursor.MoveOperation.End)
            trailer = QTextBlockFormat()
            trailer.setProperty(trailer_property, True)
            cursor.setBlockFormat(trailer)
        else:
            if browser.document().isEmpty() or cursor.blockFormat().boolProperty(trailer_property):
                cursor.setBlockFormat(block)
            else:
                cursor.insertBlock(block, QTextCharFormat())
            cursor.insertHtml(content)
            # 空文档首次插入 HTML 时 Qt 会覆盖初始段落格式，因此插入后再确认格式。
            cursor.setBlockFormat(block)
        browser.setTextCursor(cursor)

    @QtCore.pyqtSlot(str, str, bool, bool, object, str)
    def print_to_ui_and_info_log(self, text: str, color: str, time: bool,
                                 task_heading: bool = False, route=None, parallel_event: str = ""):
        """按发出信号时的批次与角色归属显示日志，文件日志保留统一时间线。"""
        panel = self.TextBrowser
        if parallel_event in ("end", "cancel"):
            panel.end_batch(route, cancelled=parallel_event == "cancel")
            return
        if parallel_event == "begin":
            browser = panel.public if panel.accepts_begin(route) else None
        else:
            browser = panel.browser_for(route)
        if browser is None:
            CUS_LOGGER.info(text)
            return
        if task_heading:
            title_color = "#eaf2fc" if EXTRA.THEME == "dark" else "#30465e"
            text_all = f'<span style="color:{title_color};font-weight:normal;">{escape(text)}</span>'
        else:
            time_format = "%H:%M:%S" if route is not None and route.player_id in (1, 2) else "%Y-%m-%d %H:%M:%S"
            text_time = "[{}] ".format(datetime.datetime.now().strftime(time_format)) if time else ""
            text_all = f'<span style="color:#{color};">{text_time}{text}</span>'

        self._append_log_html(text_all, task_heading=task_heading, browser=browser)
        if parallel_event == "begin":
            panel.begin_batch(route)
        elif parallel_event == "done":
            panel.mark_done(route)
        browser.verticalScrollBar().setValue(browser.verticalScrollBar().maximum())

        # 自动滚动到最新消息
        self.TextBrowser.verticalScrollBar().setValue(
            self.TextBrowser.verticalScrollBar().maximum()
        )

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
        self._append_log_html(image_html)

        # 实时输出
        self.TextBrowser.scroll_to_latest()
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
