# DSRE-Python

[DSEE_HX_RE 1.1.3](https://github.com/x1aoqv/DSEE_HX_RE) 的 Python 移植版，通过 ctypes 调用原 C 语言 HEQ/DSX 内核。
使用 Windows 或 Linux x86-64（AVX、FMA）、64 位 Python 3.12+；图形界面需要 Tkinter/Tk。请将支持 soxr 的 FFmpeg 和 ffprobe 加入 PATH。

在仓库根目录执行，构建命令按目标平台二选一：

```sh
python scripts/build_native.py windows  # MinGW-w64 GCC（x64 UCRT、POSIX 线程、OpenMP）
python scripts/build_native.py linux    # GCC、OpenMP（libgomp）
python -m dsee                         # 图形界面
python -m dsee.cli --help              # 命令行帮助
```

研究 / 互操作学习用途。DSEE HX、Music Center 等商标归权利人所有。请自行确认当地法律与许可是否允许你的用途。
