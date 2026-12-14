"""Optional Explorer file drops. Attach to Tk's outer HWND, never replace its WndProc."""

import ctypes as c
import os
from collections.abc import Callable
from queue import SimpleQueue

# Hold a strong reference until the OS no longer has the function pointer, even
# when the caller loses its cleanup handle or RemoveWindowSubclass fails.
_installed: dict[int, object] = {}


def install(widget_id: int, inbox: SimpleQueue[tuple[str, ...]]) -> Callable[[], None]:
    if os.name != "nt":
        raise OSError("Explorer drops require Windows")
    user, shell, controls = c.windll.user32, c.windll.shell32, c.windll.comctl32
    hwnd, uint, word, signed = c.c_void_p, c.c_uint, c.c_size_t, c.c_ssize_t
    user.GetAncestor.argtypes = [hwnd, uint]
    user.GetAncestor.restype = hwnd
    window = user.GetAncestor(widget_id, 2)  # GA_ROOT
    if not window or window in _installed:
        raise OSError("Tk wrapper unavailable or already subclassed")

    shell.DragAcceptFiles.argtypes = [hwnd, c.c_int]
    shell.DragAcceptFiles.restype = None
    shell.DragQueryFileW.argtypes = [hwnd, uint, c.c_wchar_p, uint]
    shell.DragQueryFileW.restype = uint
    shell.DragFinish.argtypes = [hwnd]
    shell.DragFinish.restype = None
    proc = c.WINFUNCTYPE(signed, hwnd, uint, word, signed, word, word)
    controls.SetWindowSubclass.argtypes = [hwnd, proc, word, word]
    controls.RemoveWindowSubclass.argtypes = [hwnd, proc, word]
    controls.DefSubclassProc.argtypes = [hwnd, uint, word, signed]
    controls.DefSubclassProc.restype = signed

    def detach() -> None:
        if _installed.get(window) is callback:
            shell.DragAcceptFiles(window, False)
            if controls.RemoveWindowSubclass(window, callback, 1):
                del _installed[window]

    @proc
    def callback(wnd, message, wp, lp, _id, _data):
        if message == 0x0233:  # WM_DROPFILES; the receiver owns HDROP
            paths = []
            try:
                count = shell.DragQueryFileW(wp, 0xFFFFFFFF, None, 0)
                for i in range(count):
                    size = shell.DragQueryFileW(wp, i, None, 0) + 1
                    buf = c.create_unicode_buffer(size)
                    if shell.DragQueryFileW(wp, i, buf, size):
                        paths.append(buf.value)
            except (OSError, ValueError, OverflowError):
                paths.clear()
            finally:
                shell.DragFinish(wp)
            inbox.put(tuple(paths))
            return 0
        if message == 0x0082:  # WM_NCDESTROY, including destruction outside normal close
            detach()
            _installed.pop(wnd, None)
        return controls.DefSubclassProc(wnd, message, wp, lp)

    if not controls.SetWindowSubclass(window, callback, 1, 0):
        raise OSError("SetWindowSubclass failed")
    _installed[window] = callback
    shell.DragAcceptFiles(window, True)
    return detach
