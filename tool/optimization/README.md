# 肝帝宝箱刷关次数计算

`calculation_grind_chest.py` 使用 PuLP，在满足脚本设定的材料需求时，求出总刷关次数最少的方案。终端会列出各关卡次数、总次数，以及按每天 45 次估算的安排和天数。

这个脚本只保存在本地，由 `.gitignore` 排除。已有该文件时，从项目根目录运行。

```powershell
.\.venv\Scripts\python.exe -m tool.optimization.calculation_grind_chest
```

关卡、材料需求和掉落权重都写在脚本中，结果取决于这些预设数值。
