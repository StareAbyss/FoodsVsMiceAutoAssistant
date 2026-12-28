# 游戏窗口坐标查看器

`pointget.py` 打开一个置顶小窗，显示鼠标的屏幕坐标和经过 DPI 换算的游戏客户区坐标。可用它记录识图范围或点击位置。

在 Windows 上打开游戏微端并进入服务器，再从项目根目录运行。

```powershell
.\.venv\Scripts\python.exe -m tool.window_debug.pointget
```

工具默认查找 `channel="微端"` 的 `flash` 窗口。找不到时检查窗口是否已进入游戏，以及脚本里的 `channel` 是否与目标窗口匹配。刷新或重新登录后，重新打开查看器以取得新句柄。
