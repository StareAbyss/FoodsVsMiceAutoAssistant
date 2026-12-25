"""隔离 Qt 运行框真实类，验证路由、历史链接与滚动；不导入正式运行时。"""

if __name__ == "__main__":
    import ast,base64,datetime,html,math,threading,time,cv2,numpy as np,numpy,os,sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from types import SimpleNamespace as NS
    from unittest.mock import Mock
    from uuid import uuid4
    from html import escape
    from PyQt6 import QtCore,QtWidgets,uic
    from PyQt6.QtCore import pyqtSignal
    from PyQt6.QtGui import QColor,QDesktopServices,QFont,QFontDatabase,QFontMetricsF,QPixmap,QTextBlockFormat,QTextCharFormat,QTextCursor,QTextFormat,QTextFrameFormat,QTextLength
    from PyQt6.QtWidgets import QApplication
    from function.common.run_log_context import RunLogRoute,current_log_route,use_log_route
    app=QApplication([])
    fid=QFontDatabase.addApplicationFont(str(Path("resource/font/SmileySans-Oblique.ttf").resolve()));assert fid>=0
    app.setFont(QFont(QFontDatabase.applicationFontFamilies(fid)[0],11))
    colors=ast.literal_eval(next(n.value for n in ast.parse(Path("function/globals/EXTRA.py").read_bytes()).body if isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=="USER_TEXT_COLOR_SCHEMES" for t in n.targets)))
    EXTRA=NS(THEME="dark",USER_TEXT_COLOR_SCHEMES=colors,get_user_text_color=lambda level=9:colors["dark"][level])
    CUS_LOGGER=Mock();SIGNAL=NS()
    panel_tree=ast.parse(Path("function/widget/run_log_panel.py").read_bytes())
    exec(compile(ast.Module(body=[n for n in panel_tree.body if isinstance(n,ast.ClassDef)],type_ignores=[]),"run_log_panel.py","exec"))
    # Test replacement of the actual Designer layout without starting FAA.
    u=QtWidgets.QMainWindow();uic.loadUi("resource/ui/FAA_3.0.ui",u)
    designer=RunLogPanel(u.TextBrowser);assert designer.parentWidget() is not None
    print("PASS actual Designer TextBrowser replacement")
    # Test production GUI methods on a narrow QWidget, with logger replaced by a mock.
    class QMainWindowLoadUI(QtWidgets.QWidget):
     def __init__(self):
      super().__init__()
      layout=QtWidgets.QVBoxLayout(self);layout.setContentsMargins(0,0,0,0)
      self.TextBrowser=QtWidgets.QTextBrowser(self);layout.addWidget(self.TextBrowser)
    qtree=ast.parse(Path("function/core/qmw_1_log.py").read_bytes())
    classes=[n for n in qtree.body if isinstance(n,ast.ClassDef)]
    qmw=next(n for n in classes if n.name=="QMainWindowLog")
    start=next(n for n in qmw.body if isinstance(n,ast.FunctionDef) and n.name=="start_print")
    start.body=ast.parse("SIGNAL.PRINT_TO_UI.emit('startup',time=False)").body
    exec(compile(ast.fix_missing_locations(ast.Module(body=classes,type_ignores=[])),"qmw_1_log.py","exec"))
    w=QMainWindowLog();w.resize(555,650)
    w.setStyleSheet("QWidget {background:#292b2c;color:#ccc;}");w.show();app.processEvents()
    panel=w.TextBrowser
    panel.start_log_run("run")
    route=RunLogRoute("run","batch")
    SIGNAL.PRINT_TO_UI.emit("第3-6项：多角色单人战斗",time=False,task_heading=True,log_route=route,parallel_event="begin")
    other=RunLogRoute("run","batch2")
    def worker(pid):
     with use_log_route(route.for_player(pid)):
      SIGNAL.PRINT_TO_UI.emit(f"worker-{pid}",color_level=4)
      SIGNAL.PRINT_TO_UI.emit(f"shared-{pid}",shared=True)
      image=np.full((30,70,3), [20*pid,40*pid,60*pid],dtype=np.uint8)
      SIGNAL.IMAGE_TO_UI.emit(image,summary=f"[{pid}P] 战利品合计掉落, 识别有效场次:12",player_id=pid)
      SIGNAL.PRINT_TO_UI.emit(f"done-{pid}",parallel_event="done",color_level=3)
    threads=[threading.Thread(target=worker,args=(p,)) for p in (1,2)]
    for t in threads:t.start()
    for t in threads:t.join()
    app.processEvents()
    g=panel.groups[panel.key(route)]
    for p in (1,2):
     plain=g.browsers[p].toPlainText()
     assert f"worker-{p}" in plain and f"worker-{3-p}" not in plain,plain
     assert "点击查看掉落详情" in plain and f"[{p}P]" in plain,plain
     assert f"done-{p}" in plain,plain
     assert f"shared-{p}" not in plain
     assert g.labels[p].text().endswith("已完成")
    assert len(w._drop_details)==2
    from PyQt6.QtCore import QUrl
    for pid in (1,2):
     detail_id=next(key for key,(summary,png) in w._drop_details.items() if summary.startswith(f"[{pid}P]"))
     g.browsers[pid].anchorClicked.emit(QUrl("faa:drop-detail/"+detail_id));app.processEvents()
     dialog=next(d for d in w.findChildren(QtWidgets.QDialog) if d.isVisible())
     assert dialog.windowTitle().startswith(f"[{pid}P]")
     image=next(label for label in dialog.findChildren(QtWidgets.QLabel) if label.pixmap() and not label.pixmap().isNull())
     assert image.size()==QtCore.QSize(70,30)
     assert image.pixmap().toImage().pixelColor(0,0).red()==60*pid
     dialog.close();app.processEvents()
    assert all("shared" not in s for p in (1,2) for s in g.browsers[p].toPlainText().splitlines())
    SIGNAL.PRINT_TO_UI.emit("",time=False,log_route=route,parallel_event="end")
    SIGNAL.PRINT_TO_UI.emit("第7项：签到",time=False,task_heading=True)
    SIGNAL.PRINT_TO_UI.emit("root sibling")
    app.processEvents()
    assert g.closed and g.finished=={1,2}
    assert "root sibling" in panel.public.toPlainText() and "root sibling" not in g.browsers[1].toPlainText()
    assert "shared-1" in g.after.toPlainText()
    # Late historical logs retain old group, never enter newly opened batch.
    SIGNAL.PRINT_TO_UI.emit("new group",time=False,task_heading=True,log_route=other,parallel_event="begin")
    SIGNAL.PRINT_TO_UI.emit("old late",log_route=route.for_player(1))
    SIGNAL.PRINT_TO_UI.emit("new 2P",log_route=other.for_player(2))
    app.processEvents();gg=panel.groups[panel.key(other)]
    assert "old late" in g.browsers[1].toPlainText()
    assert "old late" not in gg.browsers[2].toPlainText() and "new 2P" in gg.browsers[2].toPlainText()
    panel.stop_log_run();assert gg.cancelled and gg.labels[1].text().endswith("已中止")
    # Stale begin after stop or between new runs must not create false group.
    SIGNAL.PRINT_TO_UI.emit("stale",time=False,task_heading=True,log_route=RunLogRoute("run","late"),parallel_event="begin")
    app.processEvents();assert len(panel.groups)==2
    # Clear releases both group and loot caches; subsequent normal log still renders.
    w.clear_log_history();app.processEvents();assert not panel.groups and not w._drop_details
    SIGNAL.PRINT_TO_UI.emit("stale log",log_route=route.for_player(1))
    SIGNAL.PRINT_TO_UI.emit("fresh welcome")
    app.processEvents();assert "fresh welcome" in panel.public.toPlainText() and "stale log" not in panel.public.toPlainText()
    for i in range(50): SIGNAL.PRINT_TO_UI.emit(f"normal #{i}")
    app.processEvents();bar=panel.verticalScrollBar()
    assert bar.maximum()>0,(bar.maximum(),panel.public.height(),panel.public.document().size())
    assert bar.value()==bar.maximum(),(bar.value(),bar.maximum())
    print("PASS worker routing, original detail links, independent completion, history, stale and clear, ordinary scroll")
