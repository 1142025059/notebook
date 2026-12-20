"""把桌面「笔记本」快捷方式的图标换成 tools/notebook.ico。"""
import os
import sys

import pythoncom
from win32com.shell import shell

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ICON = os.path.join(ROOT, "tools", "notebook.ico")
LNK = os.path.join(os.path.expanduser("~"), "Desktop", "笔记本.lnk")
if len(sys.argv) > 1:
    LNK = sys.argv[1]

link = pythoncom.CoCreateInstance(
    shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink
)
persist = link.QueryInterface(pythoncom.IID_IPersistFile)
persist.Load(LNK)
print("before:", link.GetPath(shell.SLGP_RAWPATH), "|", link.GetIconLocation())

link.SetIconLocation(ICON, 0)
link.SetDescription("笔记本 - 知识问答")
persist.Save(LNK, 0)

link2 = pythoncom.CoCreateInstance(
    shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink
)
persist2 = link2.QueryInterface(pythoncom.IID_IPersistFile)
persist2.Load(LNK)
print("after :", link2.GetPath(shell.SLGP_RAWPATH), "|", link2.GetIconLocation())
