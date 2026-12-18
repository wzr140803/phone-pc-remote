import asyncio
import json
import os
import sys
import time
import threading
import pyautogui
import pyperclip
from aiohttp import web
from concurrent.futures import ThreadPoolExecutor

# 让 print 实时刷出来（后台运行时默认是块缓冲，看不到日志）
sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

# ============ Win32 窗口操作（ctypes 自带，0 额外体积） ============
# 注意：必须在 pyautogui/pyperclip 之前调 DPI Awareness！
import ctypes
import ctypes.wintypes as _wt

def _enable_dpi_awareness():
    """让 Win32 API 和 pyautogui 用同一套物理像素坐标系
    否则 150% 缩放下 GetWindowRect 返回虚拟化坐标，和 pyautogui 对不上
    """
    try:
        hr = ctypes.windll.shcore.SetProcessDpiAwareness(2)  # V2 = 每显示器独立
        if hr == 0:
            print("[DPI] Per-Monitor V2 ✓")
            return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
        print("[DPI] 系统级 DPI Aware ✓")
    except Exception:
        pass

_enable_dpi_awareness()

_user32 = ctypes.windll.user32
_dwmapi = ctypes.windll.dwmapi
_WNDENUMPROC = ctypes.WINFUNCTYPE(_wt.BOOL, _wt.HWND, _wt.LPARAM)

def _find_window_by_title(title_keyword):
    """ctypes 版按标题关键词找窗口，返回 (hwnd, title, class_name) 或 (None, None, None)

    重要：不过滤 IsWindowVisible —— 最小化到托盘的应用（微信等）窗口不可见，
    但 EnumWindows 本身能枚举到它们。找到后 _set_foreground_safe 里的 IsIconic
    检测会自动 ShowWindow(SW_RESTORE) 拉回来。
    """
    global _found
    _found = []
    @_WNDENUMPROC
    def cb(hwnd, _):
        # 只跳过无标题的系统窗口（桌面 Shell_WND 等）
        length = _user32.GetWindowTextLengthW(hwnd)
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            _user32.GetWindowTextW(hwnd, buf, length + 1)
            _found.append((int(hwnd), buf.value))
        return 1
    _user32.EnumWindows(cb, 0)
    for hwnd, title in _found:
        if title_keyword.lower() in title.lower():
            cls = ctypes.create_unicode_buffer(256)
            _user32.GetClassNameW(hwnd, cls, 256)
            visible = bool(_user32.IsWindowVisible(hwnd))
            iconic = bool(_user32.IsIconic(hwnd))
            print(f"[查窗口] 命中 '{title}' (hwnd=0x{hwnd:X}, visible={visible}, iconic={iconic}, cls={cls.value})")
            return hwnd, title, cls.value
    print(f"[查窗口] 未找到标题含 '{title_keyword}' 的窗口")
    return None, None, None

def _get_true_window_rect(hwnd):
    """返回排除阴影后的真实窗口矩形 (left, top, right, bottom)
    DWMWA_EXTENDED_FRAME_BOUNDS = 9 去掉 Windows 10/11 的窗口阴影
    """
    try:
        rect = _wt.RECT()
        if _dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(rect), ctypes.sizeof(rect)) == 0:
            if rect.right - rect.left > 100:  # 不是最小化（最小化坐标会很小或负）
                return (rect.left, rect.top, rect.right, rect.bottom)
    except Exception:
        pass
    # 降级
    rect2 = _wt.RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(rect2))
    return (rect2.left, rect2.top, rect2.right, rect2.bottom)

def _set_foreground_safe(hwnd):
    """安全激活窗口 + 确保最大化

    策略：
    1. SW_HIDE 托盘状态在 _do_activate 就拦了，不进到这里
    2. iconic=True 任务栏最小化 → SW_RESTORE
    3. 不管什么状态 → 只要还没最大化就 SW_MAXIMIZE（确保坐标百分比准确）
    4. SetForegroundWindow + ALT 键绕过前台锁定
    """
    try:
        visible = bool(_user32.IsWindowVisible(hwnd))
        iconic = bool(_user32.IsIconic(hwnd))
        zoomed = bool(_user32.IsZoomed(hwnd))
        print(f"[激活前] visible={visible}, iconic={iconic}, zoomed={zoomed}")

        # 任务栏最小化 → SW_RESTORE
        if iconic:
            print(f"[激活] SW_RESTORE(9) ...")
            _user32.ShowWindow(hwnd, 9)
            time.sleep(0.6)

        # SW_HIDE（理论上到不了这里，但保险）
        elif not visible:
            print(f"[激活] SW_SHOW(5) ...")
            _user32.ShowWindow(hwnd, 5)
            time.sleep(0.5)

        # 不管什么状态，只要还没最大化就最大化
        # 确保窗口永远最大化，用户手动拾取的绝对坐标永远有效
        if not _user32.IsZoomed(hwnd):
            print(f"[激活] SW_MAXIMIZE(3) ...")
            _user32.ShowWindow(hwnd, 3)
            time.sleep(0.3)

        # 经典技巧：ALT 键绕过 Win10/11 前台锁定
        _user32.keybd_event(0x012, 0, 0, 0)
        _user32.SetForegroundWindow(hwnd)
        _user32.keybd_event(0x012, 0, 2, 0)

        time.sleep(ACTIVATE_DELAY)
        fg = _user32.GetForegroundWindow()
        final_zoomed = bool(_user32.IsZoomed(hwnd))
        print(f"[激活后] zoomed={final_zoomed}, 前台匹配={fg == hwnd}")

        if not bool(_user32.IsWindowVisible(hwnd)):
            return False
        return True
    except Exception as e:
        print(f"[Win32激活] 异常: {e}")
        return False

# 策略：每次激活都 SW_MAXIMIZE → 用户手动拾取的绝对坐标永远有效
# 没拾取过坐标的应用 → 提示"请先拾取坐标"

# pygetwindow 单独延迟导入 — 某些 Win10 机器初始化就卡
gw = None

def _get_gw():
    """懒加载 pygetwindow，导入失败返回 None（不影响其他功能）"""
    global gw
    if gw is None:
        try:
            import pygetwindow as _gw
            gw = _gw
        except Exception as e:
            print(f"[初始化] pygetwindow 导入失败: {e}")
            gw = False  # False 表示试过但失败了
    return gw if gw is not False else None

# 关掉 pyautogui 操作间的自动暂停
# 键盘/文本操作需要一点间隔让系统响应，但高频鼠标移动会被 PAUSE 卡死
# 在 moveRel 调用前临时设为 0，其他操作仍用 0.03
pyautogui.PAUSE = 0.03
# 远程键鼠场景：电脑没人操作，FAILSAFE（鼠标到屏幕角落抛异常）纯属添乱
pyautogui.FAILSAFE = False

# ============ 配置区（按需修改） ============
# 访问密码——手机浏览器要带上 ?token=这里填的值 才能用
ACCESS_TOKEN = 'wxun888'

# pyautogui / pygetwindow 操作的独立线程池
# pygetwindow 在 Win10 上枚举窗口偶发卡死，用独立池隔离，主池不被阻塞
_PY_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix='pyop')
# 主线程池（HTTP handler 等）
_MAIN_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix='mainop')

# 预设目标应用（窗口标题关键词），前端下拉选择用
# 启动时会从 pos.json 的 "presets" 字段读取，这里是默认值（首次启动或 pos.json 没有 presets 时用）
DEFAULT_PRESETS = ['TRAE', '豆包', '微信', '钉钉', '飞书', '记事本', 'Notepad++']
PRESET_APPS = DEFAULT_PRESETS.copy()

# 当前激活的目标应用（会被 /set-app 接口动态修改）
CURRENT_APP = 'TRAE'

# 坐标文件（手机拾取坐标后会自动更新这个文件）
# 关键：不能用 sys.frozen 判断！Nuitka onefile 模式下 sys.frozen 可能是 False！
# Nuitka onefile 的硬特征：sys.executable 在 %TEMP%\onefile_xxx\python.exe
# 所以检测 sys.executable 是否在 Temp 目录来判断是否 onefile 模式
import tempfile as _tempfile
_temp_root = os.path.realpath(_tempfile.gettempdir())
_exe_dir = os.path.realpath(os.path.dirname(sys.executable))
_IS_NUITKA_ONEFILE = _exe_dir.startswith(_temp_root) and os.path.basename(_temp_root) != ''

if _IS_NUITKA_ONEFILE:
    # onefile 模式：sys.argv[0] 是原始 exe 路径，和 exe 同级找 pos.json
    _BASE = os.path.dirname(os.path.realpath(sys.argv[0]))
else:
    # 源码运行：__file__ 就是脚本本身
    _BASE = os.path.dirname(os.path.abspath(__file__))
POS_FILE = os.path.join(_BASE, 'pos.json')

# 激活窗口后等多久再继续（太快的话窗口还没稳定，操作会被吞）
ACTIVATE_DELAY = 0.25
# ===========================================

def _load_all_pos():
    """读取整个 pos.json 字典（兼容旧格式自动迁移）"""
    need_save = False
    try:
        with open(POS_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
            # 旧格式 {'x':960,'y':540} → 迁移
            if 'x' in data and 'y' in data and '_screen' not in data:
                old_x, old_y = data['x'], data['y']
                data = {'_screen': get_screen_info(), CURRENT_APP: {'x': old_x, 'y': old_y}}
                need_save = True
    except FileNotFoundError:
        data = {'_screen': get_screen_info()}
        need_save = True
    except (json.JSONDecodeError, Exception) as e:
        print(f"[配置加载] pos.json 异常: {e}")
        data = {'_screen': get_screen_info()}
        need_save = True

    if need_save:
        _save_all_pos(data)

    print(f"[配置加载] 成功: {POS_FILE}, keys={list(data.keys())}")
    return data

def _save_all_pos(data):
    with open(POS_FILE, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def save_pos(x, y, app=None):
    """保存手动拾取的坐标"""
    data = _load_all_pos()
    key = app or CURRENT_APP
    existing = data.get(key, {})
    existing['x'] = x
    existing['y'] = y
    data[key] = existing
    if '_screen' not in data:
        data['_screen'] = get_screen_info()
    _save_all_pos(data)

def get_input_xy(app_name, hwnd=None):
    """查找输入框坐标，返回 (x, y) 或 (None, None)

    只认用户手动拾取的绝对坐标 x,y
    每次激活都 SW_MAXIMIZE，窗口永远最大化，手动坐标永远有效。
    """
    data = _load_all_pos()
    app_config = data.get(app_name, {})

    mx, my = app_config.get('x'), app_config.get('y')
    if mx and my:
        print(f"[定位] {app_name}: 手动坐标 ({mx},{my})")
        return int(mx), int(my)

    print(f"[定位] {app_name}: 未拾取坐标！请去⚙️→🎯拾取坐标")
    return None, None

def get_screen_info():
    """读取当前屏幕分辨率和 DPI"""
    try:
        w, h = pyautogui.size()
        return {'width': int(w), 'height': int(h)}
    except Exception:
        return {'width': 0, 'height': 0}

def get_all_pos_with_meta():
    """返回 pos.json + 每个预设是否有手动坐标 x,y"""
    data = _load_all_pos()
    result = {'_screen': data.get('_screen', {}), 'apps': {}}
    for preset in PRESET_APPS:
        app_data = data.get(preset, {})
        has_pos = bool(app_data.get('x') and app_data.get('y'))
        result['apps'][preset] = {
            'x': app_data.get('x'),
            'y': app_data.get('y'),
            'has_pos': has_pos,
        }
    return result

def _init_config_from_pos_json():
    """启动时从 pos.json 加载 presets 和 CURRENT_APP，自动迁移旧格式"""
    global PRESET_APPS, CURRENT_APP
    data = _load_all_pos()

    # 确保有 presets 字段，没有就注入默认值
    if 'presets' not in data or not isinstance(data.get('presets'), list) or not data['presets']:
        data['presets'] = list(DEFAULT_PRESETS)
        _save_all_pos(data)
    PRESET_APPS = list(data['presets'])

    # 恢复上次选中的应用（如果在 presets 里）
    saved = data.get('_current_app')
    if saved and saved in PRESET_APPS:
        CURRENT_APP = saved
    else:
        CURRENT_APP = PRESET_APPS[0] if PRESET_APPS else 'TRAE'

html = '''
<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, user-scalable=no, viewport-fit=cover">
    <title>虚拟键盘</title>
    <style>
        * {
            box-sizing: border-box;
        }
        body {
            margin: 0;
            padding: 0;
            padding-top: calc(env(safe-area-inset-top) + 12px);
            padding-right: 12px;
            padding-bottom: 12px;
            padding-left: 12px;
            touch-action: manipulation;
            user-select: none;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Arial, sans-serif;
            background: linear-gradient(180deg, #f0f7f1 0%, #e8f0ea 100%);
            min-height: 100vh;
        }
        .container {
            max-width: 800px;
            margin: 0 auto;
            display: flex;
            flex-direction: column;
            min-height: calc(100vh - 24px);   /* body padding 减掉 */
        }

        .keyboard {
            display: grid;
            grid-template-columns: repeat(4, 1fr);
            gap: 8px;
            margin-top: 12px;
        }

        .key {
            background: #ffffff;
            border: 1px solid #e0e0e0;
            border-radius: 10px;
            padding: 15px 5px;
            font-size: 15px;
            font-weight: 500;
            color: #444;
            touch-action: manipulation;
            box-shadow: 0 2px 4px rgba(0,0,0,0.06);
            transition: all 0.1s ease;
        }

        .key:active {
            background: #f5f5f5;
            transform: translateY(1px);
            box-shadow: 0 1px 2px rgba(0,0,0,0.1);
        }

        .key.wide {
            grid-column: span 1;
        }

        #status {
            position: fixed;
            left: 12px;
            right: 12px;
            bottom: calc(env(safe-area-inset-bottom) + 10px);
            text-align: center;
            padding: 10px 12px;
            background: #f5f5f5;
            border-radius: 8px;
            z-index: 9999;
            font-size: 14px;
            opacity: 0;
            transform: translateY(10px);
            transition: opacity 0.3s, transform 0.3s;
            pointer-events: none;
            box-shadow: 0 2px 8px rgba(0,0,0,0.15);
        }
        #status.show {
            opacity: 1;
            transform: translateY(0);
        }

        .text-input-section {
            margin: 12px 0;
            padding: 16px;
            background: #ffffff;
            border-radius: 12px;
            box-shadow: 0 2px 8px rgba(0,0,0,0.06);
        }

        .text-input-section h3 {
            margin: 0 0 10px 0;
            font-size: 15px;
            font-weight: 600;
            color: #333;
            display: flex;
            align-items: center;
            gap: 6px;
        }
        .text-input-section h3::before {
            content: '';
            width: 4px;
            height: 16px;
            background: #4CAF50;
            border-radius: 2px;
        }

        .text-input-section textarea {
            width: 100%;
            height: 90px;
            margin: 8px 0;
            padding: 10px;
            border: 1px solid #e0e0e0;
            border-radius: 8px;
            resize: vertical;
            font-size: 15px;
            transition: border-color 0.2s, box-shadow 0.2s;
        }
        .text-input-section textarea:focus {
            outline: none;
            border-color: #4CAF50;
            box-shadow: 0 0 0 3px rgba(76,175,80,0.15);
        }

        .button-group {
            display: flex;
            gap: 8px;
            margin: 8px 0;
        }

        .button-group button {
            background: #4CAF50;
            color: white;
            border: none;
            padding: 12px 16px;
            border-radius: 8px;
            cursor: pointer;
            flex: 1;
            font-size: 15px;
            font-weight: 600;
            box-shadow: 0 2px 4px rgba(76,175,80,0.3);
            transition: all 0.15s ease;
        }

        .button-group button:active {
            background: #45a049;
            transform: translateY(1px);
            box-shadow: 0 1px 2px rgba(76,175,80,0.3);
        }
        .button-group button:disabled {
            background: #c8c8c8;
            cursor: not-allowed;
            opacity: 0.7;
            box-shadow: none;
            transform: none;
        }

        .button-group button.pick {
            background: #FF9800;
        }

        /* ===== 应用切换滑动区 ===== */
        .app-swiper {
            margin: 12px 0 6px 0;
            overflow: hidden;
            touch-action: pan-y;   /* 只让横向滑，纵向正常滚 */
            position: relative;
        }
        .app-swiper-track {
            display: flex;
            transition: transform 250ms ease-out;
            will-change: transform;
        }
        .app-swiper-slide {
            flex-shrink: 0;
            width: 33.3333%;
            padding: 5px;
            text-align: center;
        }
        .app-chip {
            width: 100%;
            padding: 11px 8px;
            border-radius: 12px;
            background: #ffffff;
            border: 1px solid #e0e0e0;
            font-size: 15px;
            font-weight: 500;
            color: #555;
            transition: all 0.2s;
        }
        .app-chip.active {
            background: linear-gradient(135deg, #4CAF50, #45a049);
            color: white;
            transform: scale(1.15);
            box-shadow: 0 4px 14px rgba(76,175,80,0.45);
            font-weight: 700;
            border: none;
        }
        .app-chip.prev, .app-chip.next {
            background: rgba(255,255,255,0.7);
            color: #999;
            transform: scale(0.88);
            border-color: transparent;
        }
        .app-dots {
            display: flex;
            justify-content: center;
            gap: 6px;
            margin-top: 5px;
        }
        .app-dots span {
            width: 6px; height: 6px;
            border-radius: 50%;
            background: #ccc;
            transition: all 0.2s;
        }
        .app-dots span.active {
            background: #4CAF50;
            width: 18px;
            border-radius: 3px;
        }
        /* 无坐标时的引导卡 */
        .app-guide {
            margin: 8px 0 4px 0;
            padding: 18px 16px;
            background: linear-gradient(135deg, #fff8e1, #fff3e0);
            border: 1px dashed #ffb74d;
            border-radius: 14px;
            text-align: center;
        }
        .app-guide .guide-icon {
            font-size: 28px;
            display: block;
            margin-bottom: 6px;
        }
        .app-guide .guide-text {
            font-size: 14px;
            color: #666;
            line-height: 1.6;
        }
        .app-guide .guide-text b {
            color: #e65100;
            font-weight: 600;
        }

        .key.pick-key {
            background: linear-gradient(135deg, #FF9800, #F57C00);
            color: white;
            font-size: 14px;
        }
        .key.pick-key:active {
            background: linear-gradient(135deg, #F57C00, #E65100);
        }
        .key.settings-key {
            background: linear-gradient(135deg, #666, #444);
            color: white;
            font-size: 20px;
        }
        .key.settings-key:active {
            background: linear-gradient(135deg, #555, #333);
        }

        /* ===== Tab 切换 ===== */
        .tab-bar {
            display: flex;
            background: #ffffff;
            border-radius: 10px;
            padding: 4px;
            margin-top: 12px;
            box-shadow: 0 2px 6px rgba(0,0,0,0.06);
        }
        .tab-bar button {
            flex: 1;
            background: transparent;
            border: none;
            padding: 10px;
            border-radius: 7px;
            font-size: 14px;
            font-weight: 600;
            color: #888;
            cursor: pointer;
            transition: all 0.2s;
        }
        .tab-bar button.active {
            background: #4CAF50;
            color: white;
            box-shadow: 0 2px 4px rgba(76,175,80,0.3);
        }
        .tab-panel { display: none; }
        .tab-panel.active {
            display: flex;
            flex-direction: column;
            flex: 1;
        }

        /* ===== 鼠标控制区 ===== */
        .mouse-area {
            margin-top: 10px;
            padding: 14px;
            background: #ffffff;
            border-radius: 12px;
            box-shadow: 0 2px 8px rgba(0,0,0,0.06);
            display: flex;
            flex-direction: column;
            flex: 1;                    /* 撑满父容器剩余空间 */
        }
        .mouse-drag {
            width: 100%;
            flex: 1;                    /* 在 mouse-area 内再撑满 */
            min-height: 150px;
            background: linear-gradient(135deg, #f8fdf9, #eef6f0);
            border: 2px dashed #4CAF50;
            border-radius: 10px;
            display: flex;
            align-items: center;
            justify-content: center;
            color: #4CAF50;
            font-size: 14px;
            font-weight: 500;
            user-select: none;
            touch-action: none;   /* 关键：阻止浏览器默认滚动，让 touchmove 全部用来控制鼠标 */
            -webkit-user-select: none;
        }
        .mouse-drag:active {
            background: linear-gradient(135deg, #e0f5e3, #d0ead4);
        }
        .mouse-btn-row {
            display: flex;
            gap: 8px;
            margin-top: 10px;
        }
        .mouse-btn {
            flex: 1;
            padding: 12px 8px;
            border: none;
            border-radius: 8px;
            font-size: 14px;
            font-weight: 600;
            color: white;
            cursor: pointer;
            box-shadow: 0 2px 4px rgba(0,0,0,0.1);
            transition: all 0.15s ease;
        }
        .mouse-btn:active { transform: translateY(1px); }
        .mouse-btn.left { background: linear-gradient(135deg, #4CAF50, #45a049); }
        .mouse-btn.double { background: linear-gradient(135deg, #2196F3, #1976D2); }
        .mouse-btn.right { background: linear-gradient(135deg, #FF9800, #F57C00); }

        .sensitivity-row {
            display: flex;
            align-items: center;
            gap: 10px;
            margin-top: 12px;
            padding: 8px 10px;
            background: #f9fafb;
            border-radius: 8px;
            font-size: 13px;
            color: #666;
        }
        .sensitivity-row input[type=range] {
            flex: 1;
        }
        .sensitivity-value {
            font-weight: 700;
            color: #4CAF50;
            min-width: 36px;
            text-align: right;
        }
    </style>
</head>
<body>
<div class="container">

    <div id="status">等待连接...</div>

    <!-- Tab 切换 -->
    <div class="tab-bar" id="tabBar">
        <button class="active" data-tab="keyboard">⌨️ 键盘</button>
        <button data-tab="mouse">🖱️ 鼠标</button>
    </div>

    <!-- Tab 1: 键盘 -->
    <div class="tab-panel active" data-panel="keyboard">
        <div class="keyboard" id="keyboard">
            <!-- 键盘布局将通过JavaScript生成 -->
        </div>

        <!-- 预设应用滑动切换区 -->
        <div class="app-swiper" id="appSwiper">
            <div class="app-swiper-track" id="appTrack"></div>
        </div>
        <div class="app-dots" id="appDots"></div>

        <!-- 无坐标引导卡（默认隐藏） -->
        <div class="app-guide" id="appGuide" style="display:none">
            <span class="guide-icon">🎯</span>
            <div class="guide-text">
                还没有应用设置坐标<br>
                点击 <b>⚙️ 设置</b> → <b>🎯拾取坐标</b> 开始使用
            </div>
        </div>

        <div class="text-input-section">
            <h3>文本输入</h3>
            <textarea id="customText" placeholder="在这里输入要发送的文本..." autofocus></textarea>
            <div class="button-group">
                <button id="sendBtn" onclick="sendCustomText()" disabled>发送文本</button>
                <button onclick="clearInput()">清空输入</button>
            </div>
        </div>
    </div>

    <!-- Tab 2: 鼠标 -->
    <div class="tab-panel" data-panel="mouse">
        <div class="mouse-area">
            <div class="mouse-drag" id="mouseDrag">👆 滑动移动 · 单击·双击·长按右键</div>
            <div class="sensitivity-row">
                <span>灵敏度</span>
                <input type="range" id="sensitivity" min="0.5" max="4" step="0.5" value="2">
                <span class="sensitivity-value" id="sensValue">2.0x</span>
            </div>
        </div>
    </div>

</div>

<!-- 设置弹窗 -->
<div id="settingsModal" style="display:none;position:fixed;top:0;left:0;width:100%;height:100%;background:rgba(0,0,0,0.5);z-index:1000;">
    <div style="position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);background:white;padding:24px;border-radius:10px;width:90%;max-width:400px;">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:16px;">
            <h2 style="margin:0;font-size:20px;">⚙️ 设置</h2>
            <button onclick="closeSettings()" style="background:none;border:none;font-size:24px;cursor:pointer;">✕</button>
        </div>

        <div style="margin-bottom:12px;">
            <h3 style="font-size:16px;margin:0 0 8px 0;">🎯 目标应用</h3>
            <select id="appSelect" style="width:100%;padding:10px;border-radius:5px;border:1px solid #ddd;font-size:16px;margin-bottom:8px;">
                <option value="">-- 选择预设 --</option>
            </select>
            <input id="appCustom" placeholder="或输入窗口标题关键词" style="width:100%;padding:10px;border-radius:5px;border:1px solid #ddd;font-size:16px;margin-bottom:8px;">
            <button onclick="applyApp()" style="width:100%;padding:10px;background:#2196F3;color:white;border:none;border-radius:5px;font-size:16px;">应用</button>
            <div id="appStatus" style="font-size:14px;color:#666;margin-top:8px;"></div>
        </div>

        <div style="margin-top:16px;padding-top:16px;border-top:1px solid #eee;">
            <h3 style="font-size:16px;margin:0 0 8px 0;">📍 输入框坐标</h3>
            <div style="font-size:14px;color:#666;margin-bottom:8px;">打开电脑上的目标应用，把鼠标移到输入框上，点下面的按钮：</div>
            <button onclick="closeSettings();pickPosition()" style="width:100%;padding:10px;background:#FF9800;color:white;border:none;border-radius:5px;font-size:16px;">🎯 拾取坐标</button>
        </div>
    </div>
</div>

<script>
    let ws = null;
    let _currentHasPos = false;   // 缓存当前应用是否有坐标
    let _currentAppName = '';     // 缓存当前应用名（WS 消息带这个消除竞态）
    let _syncPromise = null;      // in-flight 的 set-app 请求（发送前 await）
    let _statusTimer = null;
    const keyboard = document.getElementById('keyboard');
    const status = document.getElementById('status');
    const TOKEN = new URLSearchParams(location.search).get('token') || '';
    const TOKEN_Q = TOKEN ? '?token=' + TOKEN : '';       // WS 用（?开头）
    const TOKEN_A = TOKEN ? '&token=' + TOKEN : '';       // fetch 用（已有?）

    function showStatus(level, msg, autoHide = true) {
        status.textContent = msg;
        const colors = { success: '#c8e6c9', warn: '#ffe0b2', error: '#ffcdd2' };
        status.style.background = colors[level] || '#f5f5f5';
        status.classList.add('show');
        if (_statusTimer) clearTimeout(_statusTimer);
        if (autoHide) {
            _statusTimer = setTimeout(() => status.classList.remove('show'), 2500);
        }
    }

    const keys = [
        {label: '⎵ 空格', key: 'Space', cls: 'wide'},
        {label: '⌫ 删除', key: 'Backspace', cls: 'wide'},
        {label: '⏎ 回车', key: 'Enter', cls: 'wide'},
        {label: '⚙️', key: '__settings__', cls: 'wide settings-key'}
    ];

    // 生成键盘按钮
    keys.forEach(item => {
        const button = document.createElement('button');
        button.className = 'key ' + (item.cls || '');
        button.textContent = item.label;

        const handler = (e) => {
            e.preventDefault();
            e.stopPropagation();   // 阻止冒泡到 document，不触发全局 focus
            if (item.key === '__settings__') {
                openSettings();
            } else {
                sendKey(item.key);
            }
        };
        button.addEventListener('touchend', handler);
        button.addEventListener('click', handler);
        keyboard.appendChild(button);
    });

    // 连接WebSocket服务器
    let _retryDelay = 1000;   // 重连退避（初始 1s）
    function connect() {
        const protocol = location.protocol === 'https:' ? 'wss://' : 'ws://';
        ws = new WebSocket(protocol + location.host + '/ws' + TOKEN_Q);

        ws.onopen = () => { showStatus('success', '已连接', true); _retryDelay = 1000; };

        ws.onmessage = (evt) => {
            try {
                const data = JSON.parse(evt.data);
                if (data.type === 'status') {
                    showStatus(data.level, data.msg, data.level === 'success');
                }
            } catch(e) {}
        };

        ws.onclose = () => {
            showStatus('error', '连接断开，重连中...', false);
            const delay = _retryDelay;
            _retryDelay = Math.min(_retryDelay * 2, 5000);  // 指数退避，最多 5s
            setTimeout(connect, delay);
        };
    }

    // 发送按键信息（后端会回传执行结果）
    async function sendKey(key) {
        // 如果有 in-flight 的 set-app，等它完成再发（确保后端 CURRENT_APP 已同步）
        if (_syncPromise) await _syncPromise;
        if (!ws || ws.readyState !== WebSocket.OPEN) {
            connect();
            showStatus('warn', '重连中...', false);
            return;
        }
        ws.send(JSON.stringify({type: 'keypress', key: key, app: _currentAppName}));
    }

    // 发送自定义文本（后端会回传执行结果）
    async function sendCustomText() {
        // 如果有 in-flight 的 set-app，等它完成再发
        if (_syncPromise) await _syncPromise;
        const textarea = document.getElementById('customText');
        const text = textarea.value;
        if (!text) return;
        // 前端预检查：没坐标直接拦，不发请求
        if (!_currentHasPos) {
            showStatus('error', '⚠ 当前目标无坐标，请去⚙️设置里拾取');
            return;
        }
        if (!ws || ws.readyState !== WebSocket.OPEN) {
            connect();
            showStatus('warn', '重连中...', false);
            return;
        }
        ws.send(JSON.stringify({type: 'text', content: text, app: _currentAppName}));
        textarea.value = '';
        sendBtn.disabled = true;
        textarea.focus();
    }

    // 清空输入框
    function clearInput() {
        const t = document.getElementById('customText');
        t.value = '';
        sendBtn.disabled = true;
    }

    // 拾取坐标（绑定当前目标应用）
    async function pickPosition() {
        let countdown = 3;
        const appName = document.getElementById('appSelect').value || document.getElementById('appCustom').value.trim();
        showStatus('warn', `拾取"${appName || CURRENT_APP}"坐标: 倒计时 ${countdown}... 电脑上目标窗口会自动最大化`, false);
        const timer = setInterval(() => {
            countdown--;
            if (countdown > 0) {
                showStatus('warn', `拾取"${appName || CURRENT_APP}"坐标: 倒计时 ${countdown}... 把鼠标移到目标位置`, false);
            }
        }, 1000);
        try {
            const appParam = appName ? '&app=' + encodeURIComponent(appName) : '';
            const res = await fetch('/pick?seconds=3' + appParam + TOKEN_A);
            clearInterval(timer);
            if (!res.ok) {
                showStatus('error', `✗ 拾取失败 (HTTP ${res.status})，确认地址带了 ?token=密码`);
                return;
            }
            const data = await res.json();
            if (data.x !== undefined && data.y !== undefined) {
                showStatus('success', `✓ ${data.app || appName} 坐标已保存 (${data.x}, ${data.y})`);
                _currentHasPos = true;   // 拾取成功，更新缓存
            } else {
                showStatus('error', `✗ 返回数据异常`);
            }
        } catch (e) {
            clearInterval(timer);
            showStatus('error', '✗ 拾取失败，请检查服务器');
        }
    }

    // 弹窗控制
    function openSettings() {
        document.getElementById('settingsModal').style.display = 'block';
    }
    function closeSettings() {
        document.getElementById('settingsModal').style.display = 'none';
    }
    // 点击弹窗外部关闭
    document.getElementById('settingsModal').addEventListener('click', function(e) {
        if (e.target === this) closeSettings();
    });

    // 应用切换
    async function applyApp() {
        const select = document.getElementById('appSelect');
        const custom = document.getElementById('appCustom');
        const name = (custom.value || select.value).trim();
        if (!name) { document.getElementById('appStatus').textContent = '请选择或输入应用'; return; }
        try {
            const res = await fetch('/set-app?name=' + encodeURIComponent(name) + TOKEN_A);
            if (res.ok) {
                const data = await res.json();
                _currentHasPos = !!data.has_pos;   // 更新坐标缓存
                _currentAppName = name;              // 更新当前应用名
                if (data.has_pos) {
                    document.getElementById('appStatus').textContent = '✓ 当前目标: ' + name + ' (' + data.x + ', ' + data.y + ')';
                } else {
                    document.getElementById('appStatus').textContent = '⚠ 当前目标: ' + name + ' (未设置坐标，请拾取)';
                }
                custom.value = '';
            } else {
                document.getElementById('appStatus').textContent = '✗ 设置失败';
            }
        } catch(e) { document.getElementById('appStatus').textContent = '✗ 网络错误'; }
    }

    // 加载当前应用和预设列表
    async function loadAppInfo() {
        try {
            const res = await fetch('/app' + TOKEN_Q);
            if (!res.ok) return;
            const data = await res.json();
            _currentHasPos = !!data.has_pos;   // 初始化坐标缓存
            _currentAppName = data.app || '';   // 初始化应用名
            const sel = document.getElementById('appSelect');
            data.presets.forEach(p => {
                const opt = document.createElement('option');
                opt.value = p; opt.textContent = p;
                sel.appendChild(opt);
            });
            sel.value = data.app;
            if (data.has_pos) {
                document.getElementById('appStatus').textContent = '当前目标: ' + data.app + ' (' + data.x + ', ' + data.y + ')';
            } else {
                document.getElementById('appStatus').textContent = '⚠ 当前目标: ' + data.app + ' (未设置坐标)';
            }
        } catch(e) {}
    }

    // 初始化
    connect();

    // ===== 预设应用循环滑动 =====
    let _appPresets = [];
    let _appIndex = 0;     // 当前选中索引
    let _appWrapping = false;  // 是否在首尾无缝复制状态
    let _touchStartX = 0, _touchStartY = 0;
    let _touchMoving = false;
    let _touchStartTime = 0;
    let _touchStartTarget = null;  // touchstart 时点的 chip（用于 touchend 判断点击）
    let _justSwiped = false;       // 刚滑完，拦截浏览器补发的 click

    // 构建带首尾复制的 track（实现无缝循环）
    // wrapped = [最后一个的副本, ...全部真实元素..., 第一个的副本]
    function _buildWrappedTrack() {
        const presets = _appPresets;
        const wrapped = [presets[presets.length - 1], ...presets, presets[0]];
        const track = document.getElementById('appTrack');
        track.innerHTML = wrapped.map((name, i) => `
            <div class="app-swiper-slide"><button class="app-chip">${name}</button></div>
        `).join('');
        // translateX = -(_appIndex * 33%) 让 center = wrapped[_appIndex + 1] = 真实元素
        // 例：_appIndex=0(TRAE) → translateX=0 → center=wrapped[1]=TRAE ✓
        track.style.transition = 'none';
        track.style.transform = `translateX(-${(_appIndex) * 33.3333}%)`;
        requestAnimationFrame(() => { track.style.transition = ''; });
        _appWrapping = true;
    }

    function _updateChipStates() {
        const chips = document.querySelectorAll('#appTrack .app-chip');
        // translateX(-_appIndex*33%) 后，可见三个 slide: [_appIndex, _appIndex+1, _appIndex+2]
        // center = wrapped[_appIndex+1] = 真实元素（前面插了1个副本）
        chips.forEach((c, i) => {
            c.classList.remove('active', 'prev', 'next');
            if (i === _appIndex + 1) c.classList.add('active');   // center
            else if (i === _appIndex) c.classList.add('prev');     // left
            else if (i === _appIndex + 2) c.classList.add('next');// right
        });
        // 指示点
        const dots = document.getElementById('appDots');
        dots.innerHTML = _appPresets.map((_, i) => `<span class="${i === _appIndex ? 'active' : ''}"></span>`).join('');
    }

    function _snapTo() {
        const track = document.getElementById('appTrack');
        track.style.transition = 'transform 250ms ease-out';
        track.style.transform = `translateX(-${(_appIndex) * 33.3333}%)`;
        _updateChipStates();
    }

    function _onSwipeLeft() {
        const prev = _appIndex;
        _appIndex = (_appIndex + 1) % _appPresets.length;
        // 从最后一个左滑到第一个：先过渡到右副本位置，再瞬间跳回
        if (prev === _appPresets.length - 1 && _appIndex === 0) {
            const track = document.getElementById('appTrack');
            track.style.transition = 'transform 250ms ease-out';
            track.style.transform = `translateX(-${_appPresets.length * 33.3333}%)`;
            _updateChipStates();
            _syncBackend();
            setTimeout(() => {
                track.style.transition = 'none';
                track.style.transform = `translateX(0%)`;
                requestAnimationFrame(() => { track.style.transition = ''; });
            }, 260);
            return;
        }
        _snapTo();
        _syncBackend();
    }

    function _onSwipeRight() {
        const prev = _appIndex;
        _appIndex = (_appIndex - 1 + _appPresets.length) % _appPresets.length;
        // 从第一个右滑到最后一个：先过渡到左副本位置(translateX=-1*33%让center=wrapped[0]=左副本)，再跳回
        if (prev === 0 && _appIndex === _appPresets.length - 1) {
            const track = document.getElementById('appTrack');
            track.style.transition = 'transform 250ms ease-out';
            track.style.transform = `translateX(33.3333%)`;
            _updateChipStates();
            _syncBackend();
            setTimeout(() => {
                track.style.transition = 'none';
                track.style.transform = `translateX(-${(_appPresets.length - 1) * 33.3333}%)`;
                requestAnimationFrame(() => { track.style.transition = ''; });
            }, 260);
            return;
        }
        _snapTo();
        _syncBackend();
    }

    let _syncTimer = null;
    function _syncBackend() {
        // 节流：150ms 内只发最后一次（快速滑动不浪费请求）
        if (_syncTimer) clearTimeout(_syncTimer);
        _syncTimer = setTimeout(() => {
            const name = _appPresets[_appIndex];
            _syncPromise = fetch('/set-app?name=' + encodeURIComponent(name) + TOKEN_A)
                .then(r => r.json())
                .then(d => { _currentHasPos = !!d.has_pos; _currentAppName = name; })
                .catch(()=>{})
                .finally(() => { _syncPromise = null; });
        }, 150);
    }

    function initAppSwiper(data) {
        // 只保留有坐标的应用（has_pos=true）
        const apps = data.all && data.all.apps ? data.all.apps : {};
        _appPresets = (data.presets || ['TRAE']).filter(p => apps[p] && apps[p].has_pos);

        if (_appPresets.length === 0) {
            // 全没坐标 → 隐藏 swiper，显示引导卡
            document.getElementById('appSwiper').style.display = 'none';
            document.getElementById('appDots').style.display = 'none';
            document.getElementById('appGuide').style.display = 'block';
            // 发送按钮禁用
            _currentHasPos = false;
            document.getElementById('sendBtn').disabled = true;
            return;
        }
        // 有坐标 → 正常显示 swiper
        document.getElementById('appSwiper').style.display = '';
        document.getElementById('appDots').style.display = '';
        document.getElementById('appGuide').style.display = 'none';
        // 定位到后端当前 CURRENT_APP
        let idx = _appPresets.indexOf(data.app);
        if (idx < 0) { idx = 0; }  // 当前 app 被过滤掉了，选第一个
        _appIndex = idx;
        _buildWrappedTrack();
        _updateChipStates();

        // 触摸事件
        const swiper = document.getElementById('appSwiper');
        swiper.addEventListener('touchstart', function(e) {
            _touchStartX = e.touches[0].clientX;
            _touchStartY = e.touches[0].clientY;
            _touchMoving = false;
            _touchStartTime = Date.now();
            const chip = e.target.closest ? e.target.closest('.app-chip') : null;
            _touchStartTarget = chip || null;
        }, { passive: true });

        swiper.addEventListener('touchmove', function(e) {
            const dx = e.touches[0].clientX - _touchStartX;
            const dy = e.touches[0].clientY - _touchStartY;
            if (Math.abs(dx) > 10 && Math.abs(dx) > Math.abs(dy)) _touchMoving = true;
        }, { passive: true });

        swiper.addEventListener('touchend', function(e) {
            // 滑动 → 处理方向
            if (_touchMoving) {
                const dx = e.changedTouches[0].clientX - _touchStartX;
                if (Math.abs(dx) >= 50) {
                    _justSwiped = true;
                    setTimeout(() => { _justSwiped = false; }, 400);
                    if (dx < 0) _onSwipeLeft();
                    else _onSwipeRight();
                }
                _touchStartTarget = null;
                return;
            }
            // 轻触（tap）→ 切换到被点的 chip
            if (_touchStartTarget) {
                const chips = Array.from(document.querySelectorAll('#appTrack .app-chip'));
                const i = chips.indexOf(_touchStartTarget);
                if (i >= 0) {
                    let realIdx;
                    if (i === 0) realIdx = _appPresets.length - 1;
                    else if (i === _appPresets.length + 1) realIdx = 0;
                    else realIdx = i - 1;
                    if (realIdx !== _appIndex) {
                        _appIndex = realIdx;
                        _snapTo();
                        _syncBackend();
                    }
                }
            }
            _touchStartTarget = null;
        }, { passive: true });

        // click 监听：桌面鼠标点击 + 兜底（刚滑完时拦截浏览器补发的 click）
        document.getElementById('appTrack').addEventListener('click', function(e) {
            if (_justSwiped) return;
            const chip = e.target.closest('.app-chip');
            if (!chip) return;
            const chips = Array.from(document.querySelectorAll('#appTrack .app-chip'));
            const i = chips.indexOf(chip);
            if (i === -1) return;
            let realIdx;
            if (i === 0) realIdx = _appPresets.length - 1;
            else if (i === _appPresets.length + 1) realIdx = 0;
            else realIdx = i - 1;
            if (realIdx === _appIndex) return;
            _appIndex = realIdx;
            _snapTo();
            _syncBackend();
        });
    }

    // 重写 loadAppInfo，让它返回 data 供 swiper 初始化
    const _origLoadAppInfo = loadAppInfo;
    loadAppInfo = async function() {
        try {
            const res = await fetch('/app' + TOKEN_Q);
            if (!res.ok) return {};
            const data = await res.json();
            // 原版的缓存初始化（重写版不能漏！）
            _currentHasPos = !!data.has_pos;
            _currentAppName = data.app || '';
            // 原有的 select 填充逻辑保留
            const sel = document.getElementById('appSelect');
            data.presets.forEach(p => {
                if (!sel.querySelector(`option[value="${p}"]`)) {
                    const opt = document.createElement('option');
                    opt.value = p; opt.textContent = p;
                    sel.appendChild(opt);
                }
            });
            sel.value = data.app;
            if (data.has_pos) {
                document.getElementById('appStatus').textContent = '当前目标: ' + data.app + ' (' + data.x + ', ' + data.y + ')';
            } else {
                document.getElementById('appStatus').textContent = '⚠ 当前目标: ' + data.app + ' (未设置坐标)';
            }
            return data;
        } catch(e) { return {}; }
    };

    // 重写后再调用
    loadAppInfo().then(data => { initAppSwiper(data); });

    // 自动聚焦输入框（弹手机软键盘）
    const input = document.getElementById('customText');
    const sendBtn = document.getElementById('sendBtn');
    input.focus();

    // 实时更新发送按钮状态
    input.addEventListener('input', () => {
        sendBtn.disabled = !input.value.trim();
    });

    // iOS Safari 阻止首次自动聚焦，兜底：用户点击屏幕任意位置都 focus 输入框
    document.addEventListener('touchend', function() {
        input.focus();
    }, { passive: true });

    // ========== Tab 切换 ==========
    document.querySelectorAll('#tabBar button').forEach(btn => {
        btn.addEventListener('click', function() {
            document.querySelectorAll('#tabBar button').forEach(b => b.classList.remove('active'));
            document.querySelectorAll('.tab-panel').forEach(p => p.classList.remove('active'));
            this.classList.add('active');
            const name = this.dataset.tab;
            document.querySelector(`.tab-panel[data-panel="${name}"]`).classList.add('active');
            // 切回键盘 Tab 时自动 focus 输入框，保持软键盘弹出
            if (name === 'keyboard') {
                setTimeout(() => input.focus(), 100);
            }
        });
    });

    // ========== 鼠标控制 ==========
    let _mouseStartX = 0, _mouseStartY = 0;
    let _mouseLastSendTime = 0;
    const MOUSE_SEND_INTERVAL = 16;    // ~60fps，16ms 一次足够丝滑
    const _sensitivitySlider = document.getElementById('sensitivity');
    const _sensitivityValueEl = document.getElementById('sensValue');
    _sensitivitySlider.addEventListener('input', () => {
        _sensitivityValueEl.textContent = parseFloat(_sensitivitySlider.value).toFixed(1) + 'x';
    });

    function _sendMouseDelta(dx, dy) {
        if (!ws || ws.readyState !== WebSocket.OPEN) { connect(); return; }
        const sens = parseFloat(_sensitivitySlider.value) || 1;
        ws.send(JSON.stringify({type: 'mouse_move', dx: Math.round(dx * sens), dy: Math.round(dy * sens)}));
    }

    // ===== 拖动区手势识别 =====
    // 状态机：IDLE → PRESSING → DRAGGING / TAP / DOUBLE_TAP / LONG_PRESS
    const GESTURE_TAP_MAX_DIST = 10;       // 手指移动不超过这个像素算 tap
    const GESTURE_DOUBLE_TAP_DELAY = 280;  // 两次 tap 间隔判定双击
    const GESTURE_LONG_PRESS_DELAY = 500;  // 长按触发时间
    let _gestureStartX = 0, _gestureStartY = 0;
    let _gestureMoved = false;
    let _longPressTimer = null;
    let _pendingTapTimer = null;            // 等 280ms 确认是不是双击再发单击
    let _lastTapTime = 0;
    let _longPressTriggered = false;
    let _dragLastX = 0, _dragLastY = 0;     // 上次发送时的手指位置（直接算增量）

    function _clearGestureTimers() {
        if (_longPressTimer) { clearTimeout(_longPressTimer); _longPressTimer = null; }
        if (_pendingTapTimer) { clearTimeout(_pendingTapTimer); _pendingTapTimer = null; }
    }

    document.getElementById('mouseDrag').addEventListener('touchstart', function(e) {
        _clearGestureTimers();
        const t = e.touches[0];
        _gestureStartX = t.clientX;
        _gestureStartY = t.clientY;
        _gestureMoved = false;
        _longPressTriggered = false;
        _dragLastX = t.clientX;
        _dragLastY = t.clientY;
        _mouseLastSendTime = 0;

        // 启动长按计时器
        _longPressTimer = setTimeout(() => {
            if (!_gestureMoved) {
                _longPressTriggered = true;
                _sendMouseAction('right');
                showStatus('success', '长按 → 右键', true);
            }
        }, GESTURE_LONG_PRESS_DELAY);
    }, { passive: true });

    document.getElementById('mouseDrag').addEventListener('touchmove', function(e) {
        e.preventDefault();
        const t = e.touches[0];
        const dx = t.clientX - _gestureStartX;
        const dy = t.clientY - _gestureStartY;
        // 移动超过阈值 → 进入拖动模式
        if (!_gestureMoved && Math.hypot(dx, dy) > GESTURE_TAP_MAX_DIST) {
            _gestureMoved = true;
            _clearGestureTimers();
        }
        if (_gestureMoved) {
            // 直接发增量，按时间戳节流（每 16ms 最多一次）
            const now = performance.now();
            if (now - _mouseLastSendTime >= MOUSE_SEND_INTERVAL) {
                const ddx = t.clientX - _dragLastX;
                const ddy = t.clientY - _dragLastY;
                if (ddx !== 0 || ddy !== 0) {
                    _sendMouseDelta(ddx, ddy);
                }
                _dragLastX = t.clientX;
                _dragLastY = t.clientY;
                _mouseLastSendTime = now;
            }
        }
    });

    document.getElementById('mouseDrag').addEventListener('touchend', function() {
        _clearGestureTimers();
        // 把最后一点位移也发出去
        if (_gestureMoved) {
            const t = new Date(); // 没有 touch 对象了，但 _dragLast 已经在最后一次 touchmove 更新了
            // 这里无法再拿手指位置，因为已经 touchend
        }
        // 如果是长按触发了右键，就不再发 tap
        if (_longPressTriggered) {
            _longPressTriggered = false;
            return;
        }
        // 如果没移动 → 手势 tap 判定
        if (!_gestureMoved) {
            const now = Date.now();
            const isDoubleTap = (now - _lastTapTime) < GESTURE_DOUBLE_TAP_DELAY;
            if (isDoubleTap) {
                // 双击！取消待定的单击，发双击
                if (_pendingTapTimer) { clearTimeout(_pendingTapTimer); _pendingTapTimer = null; }
                _sendMouseAction('double');
                _lastTapTime = 0;
            } else {
                // 可能是单击，等 280ms 看会不会变成双击
                _lastTapTime = now;
                _pendingTapTimer = setTimeout(() => {
                    _sendMouseAction('left');
                    _pendingTapTimer = null;
                    _lastTapTime = 0;
                }, GESTURE_DOUBLE_TAP_DELAY);
            }
        }
    }, { passive: true });

    // 手指离开拖动区也算 touchend（比如滑到边缘出去了）
    document.getElementById('mouseDrag').addEventListener('touchcancel', function() {
        _clearGestureTimers();
        _gestureMoved = true;  // touchcancel 不再算 tap
    }, { passive: true });

    function _sendMouseAction(type) {
        if (!ws || ws.readyState !== WebSocket.OPEN) { showStatus('warn', '重连中...', false); connect(); return; }
        if (type === 'left' || type === 'right') {
            ws.send(JSON.stringify({type: 'mouse_click', button: type}));
        } else if (type === 'double') {
            ws.send(JSON.stringify({type: 'mouse_double'}));
        }
    }
</script>
</body>
</html>
'''

KEY_MAP = {
    'Space': 'space',
    'Backspace': 'backspace',
    'Enter': 'enter',
}

def _do_activate():
    """ctypes 版激活目标窗口（比 pygetwindow 更轻、不会卡死 EnumWindows）

    返回 (success: bool, hwnd: int 或 None)

    策略：
    - 找不到窗口 → (False, None)
    - SW_HIDE 托盘状态 (vis=False, iconic=False) → 不自动恢复，让用户手动点开 → (False, hwnd)
      原因：Qt 等自绘应用从 SW_HIDE 外部恢复会卡死，实测 N 种 ShowWindow/PostMessage 方案均无效
    - SW_MINIMIZE 任务栏最小化 (iconic=True) → 正常 SW_RESTORE 恢复 → (True, hwnd)
    - 本来就在桌面上 → 直接 SetForeground → (True, hwnd)
    """
    hwnd, title, cls = _find_window_by_title(CURRENT_APP)
    if not hwnd:
        print(f"[激活] ✗ 没找到标题含 '{CURRENT_APP}' 的窗口（程序可能没运行）")
        return False, None

    visible = bool(_user32.IsWindowVisible(hwnd))
    iconic = bool(_user32.IsIconic(hwnd))

    # SW_HIDE 托盘状态 — 放弃自动恢复，请用户手动点托盘图标
    if not visible and not iconic:
        print(f"[激活] ✗ '{CURRENT_APP}' 在托盘隐藏状态（SW_HIDE）。"
              f"外部 ShowWindow 恢复会导致 Qt 自绘应用卡死。"
              f"请手动点击托盘图标打开窗口后再发送。")
        return False, hwnd

    ok = _set_foreground_safe(hwnd)
    time.sleep(ACTIVATE_DELAY)
    if ok:
        print(f"[激活] {CURRENT_APP} 已激活 (hwnd=0x{hwnd:X})")
    return ok, hwnd


async def activate_target_window():
    """async 版：返回 (success, hwnd)
    就算 pygetwindow 卡死的问题也不会有了——ctypes EnumWindows 永不挂
    """
    loop = asyncio.get_event_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(_PY_EXECUTOR, _do_activate),
            timeout=5.0
        )
    except asyncio.TimeoutError:
        print("[激活] ⏱ 超时")
        return False, None
    except Exception as e:
        print(f"[激活] 异常: {e}")
        return False, None

def _do_press(key):
    """线程池里执行 pyautogui.press"""
    pyautogui.press(key)

def _do_click(x, y):
    """点击指定坐标（Win10 高 DPI 下 pyautogui 可能坐标偏移，但不会抛异常）"""
    try:
        pyautogui.click(x, y)
        time.sleep(0.12)  # 等点击后窗口/输入框稳定（UI 动画、焦点转移等）
    except Exception as e:
        print(f"[点击] 异常: {e}")
        raise


def _do_paste_and_enter(text):
    """线程池里执行粘贴+回车（避免阻塞 asyncio）

    稳定性保障（按重要性排序）：
    1. 剪贴板写入后必须确认内容确实更新了
       → pyperclip.copy() 只是发系统消息，可能因剪贴板被锁而失败
       → 读回来校验，失败最多重试 5 次
    2. Ctrl+V 不能在剪贴板写入后立刻发
       → Windows 内部需要广播 + 各应用处理，必须等一下
    3. 不能在 Ctrl+V 之后立刻恢复旧剪贴板
       → 之前就在这栽过：Ctrl+V 还没消费完就被覆盖回旧内容
    4. 按键要用 keyDown + keyUp 分开写
       → hotkey() 在某些应用里会被当成单键触发
    """
    try:
        # === 1. 写剪贴板 + 确认 ===
        pyperclip.copy(text)
        for attempt in range(6):
            current = pyperclip.paste()
            if current == text:
                break
            time.sleep(0.025)
        else:
            # 重试 5 次后还是不对，打印警告但继续（可能是剪贴板被别的程序抢了）
            print(f"[剪贴板] ⚠ 写入后校验失败: 期望{len(text)}字, 实际{len(current) if current else 0}字")

        time.sleep(0.05)  # 等系统剪贴板广播稳定

        # === 2. Ctrl+V 粘贴（keyDown+keyUp 分开，更可控） ===
        pyautogui.keyDown('ctrl')
        time.sleep(0.03)
        pyautogui.keyDown('v')
        time.sleep(0.03)
        pyautogui.keyUp('v')
        time.sleep(0.03)
        pyautogui.keyUp('ctrl')

        time.sleep(0.15)  # 等目标应用处理粘贴（大文本需要时间）

        # === 3. 回车 ===
        pyautogui.press('enter')
        time.sleep(0.05)

        print(f"[粘贴] 完成: {len(text)}字")

    except Exception as e:
        print(f"[粘贴] ✗ 异常: {e}")
        raise

# 全局执行锁：pyautogui/pygetwindow 不是线程安全的，所有操作必须串行
_exec_lock = asyncio.Lock()

async def websocket_handler(request):
    if not check_token(request):
        return web.Response(status=403, text='unauthorized')
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    print(f"[WS] 新连接来自: {request.remote}")

    async def send_status(level, msg):
        """给手机发回执行结果"""
        try:
            await ws.send_json({'type': 'status', 'level': level, 'msg': msg})
        except Exception:
            pass
        print(f"[{level.upper()}] {msg}")

    # 心跳保活：每 15s ping 一次，防止 NAPT 空闲断开
    async def _heartbeat():
        try:
            while True:
                await asyncio.sleep(15)
                await ws.ping()
        except Exception:
            pass

    hb_task = asyncio.create_task(_heartbeat())

    try:
        async for msg in ws:
            if msg.type != web.WSMsgType.TEXT:
                continue
            try:
                data = json.loads(msg.data)
            except Exception:
                print(f"[WS] JSON 解析失败: {msg.data[:80]}")
                continue
            t0 = time.time()
            print(f"[WS] 收到: {msg.data}")

            # ========== 锁外：前置准备 + APP 一致性校验 ==========
            # CURRENT_APP 只由 HTTP set-app 改（权威来源），WS 不回滚它！
            # 前端传的 app 仅作校验用——如果不一致说明前端缓存没同步好
            frontend_app = data.get('app', '')
            if frontend_app and frontend_app != CURRENT_APP:
                print(f"[WS] ⚠ APP 不一致: 前端={frontend_app} 后端={CURRENT_APP}（以后端为准）")

            msg_type = data.get('type')

            if msg_type == 'keypress':
                key = data.get('key')
                if not key:
                    continue
                mapped = KEY_MAP.get(key, key)

                # 锁内只做 pyautogui 操作
                loop = asyncio.get_event_loop()
                async with _exec_lock:
                    ok, hwnd = await activate_target_window()
                    if hwnd is None:
                        await send_status('error', f"✗ 未运行：找不到'{CURRENT_APP}'的窗口")
                        continue
                    if not ok:
                        await send_status('error',
                            f"✗ '{CURRENT_APP}'在托盘隐藏状态。请先手动打开窗口！")
                        continue
                    try:
                        await asyncio.wait_for(
                            loop.run_in_executor(_PY_EXECUTOR, _do_press, mapped), timeout=2.0)
                    except asyncio.TimeoutError:
                        await send_status('error', f"⏱ 按键 {key} 超时")
                        continue
                    except Exception as e:
                        await send_status('error', f"✗ 按键 {key} 失败: {e}")
                        continue

                # 锁外发状态
                t_done = time.time()
                print(f"[计时] keypress 总耗时: {(t_done-t0)*1000:.0f}ms")
                await send_status('success', f"✓ 按键 {key} 已发送")

            elif msg_type == 'text':
                text = data.get('content', '').strip()
                if not text:
                    continue

                # 第 1 步：激活窗口（同时拿到 hwnd）
                ok, hwnd = await activate_target_window()

                # hwnd=None → 应用没运行
                if hwnd is None:
                    await send_status('error',
                        f"✗ 未运行：找不到'{CURRENT_APP}'的窗口。请先打开该应用！")
                    continue

                # ok=False 但 hwnd 有值 → SW_HIDE 托盘状态，不自动恢复
                if not ok:
                    await send_status('error',
                        f"✗ '{CURRENT_APP}'在托盘隐藏状态。"
                        f"请手动点击托盘图标打开窗口后再发送！")
                    continue

                # 第 2 步：激活后算输入框坐标（有 hwnd 了就能读真实窗口矩形）
                loop = asyncio.get_event_loop()
                try:
                    pos = await asyncio.wait_for(
                        loop.run_in_executor(_PY_EXECUTOR, get_input_xy, CURRENT_APP, hwnd),
                        timeout=2.0
                    )
                except Exception as e:
                    print(f"[定位] 异常: {e}")
                    pos = None

                if not pos:
                    await send_status('error',
                        f"✗ '{CURRENT_APP}' 未拾取坐标。请去⚙️设置→🎯拾取坐标！")
                    continue

                click_x, click_y = pos

                # 边界检查：坐标超出当前屏幕（换电脑/DPI变了）→ 提示重新拾取
                sw, sh = pyautogui.size()
                if click_x >= sw or click_y >= sh:
                    print(f"[坐标] ⚠ ({click_x},{click_y}) 超出当前屏幕物理尺寸 {sw}x{sh}（换电脑/DPI变了？）")
                    await send_status('error',
                        f"✗ 坐标({click_x},{click_y})超出屏幕{sw}x{sh}！换电脑/DPI变了，请重新拾取")
                    continue

                # 第 3 步：锁内只做 pyautogui 操作（点击+粘贴+回车）
                async with _exec_lock:
                    await asyncio.wait_for(
                        loop.run_in_executor(_PY_EXECUTOR, _do_click, click_x, click_y), timeout=2.0)
                    await asyncio.sleep(0.05)
                    await asyncio.wait_for(
                        loop.run_in_executor(_PY_EXECUTOR, _do_paste_and_enter, text), timeout=3.0)

                # 锁外发状态（耗时记录）
                t_done = time.time()
                print(f"[计时] text 总耗时: {(t_done-t0)*1000:.0f}ms, len={len(text)}, app={CURRENT_APP}, pos=({click_x},{click_y})")
                await send_status('success', f"✓ 已发送 {len(text)} 字到{CURRENT_APP}")

            elif msg_type == 'mouse_move':
                # 相对移动鼠标（拖动控制）
                dx = data.get('dx', 0)
                dy = data.get('dy', 0)
                if dx == 0 and dy == 0:
                    continue
                loop = asyncio.get_event_loop()
                async with _exec_lock:
                    try:
                        # 临时关掉 PAUSE，让高频 moveRel 不被强制 sleep
                        pyautogui.PAUSE = 0
                        await loop.run_in_executor(_PY_EXECUTOR, pyautogui.moveRel, dx, dy)
                    finally:
                        pyautogui.PAUSE = 0.03

            elif msg_type == 'mouse_click':
                # 单击
                button = data.get('button', 'left')
                loop = asyncio.get_event_loop()
                async with _exec_lock:
                    try:
                        await asyncio.wait_for(
                            loop.run_in_executor(_PY_EXECUTOR, lambda: pyautogui.click(button=button)), timeout=2.0)
                    except asyncio.TimeoutError:
                        pass
                    except Exception:
                        pass

            elif msg_type == 'mouse_double':
                # 双击
                loop = asyncio.get_event_loop()
                async with _exec_lock:
                    try:
                        await asyncio.wait_for(
                            loop.run_in_executor(_PY_EXECUTOR, pyautogui.doubleClick), timeout=2.0)
                    except asyncio.TimeoutError:
                        pass

    except Exception as e:
        import traceback
        print(f"WebSocket error: {e!r}\n{traceback.format_exc()}")
    finally:
        hb_task.cancel()
        print(f"[WS] 连接关闭: {request.remote}")
        return ws

def check_token(request):
    """校验访问 Token，不对返回 False"""
    token = request.query.get('token', '')
    return token == ACCESS_TOKEN

async def index_handler(request):
    if not check_token(request):
        return web.Response(text='<h2>🔒 访问被拒绝</h2><p>密码错误，带上 <code>?token=你的密码</code> 重新访问</p>', status=403, content_type='text/html')
    return web.Response(text=html, content_type='text/html')

async def pick_pos_handler(request):
    """HTTP GET /pick?seconds=3&app=微信&token=xxx —— 拾取当前应用的坐标"""
    if not check_token(request):
        return web.json_response({'error': 'unauthorized'}, status=403)
    secs = int(request.query.get('seconds', '3'))
    app = request.query.get('app', '').strip() or CURRENT_APP
    await activate_target_window()
    await asyncio.sleep(secs)
    loop = asyncio.get_event_loop()
    try:
        x, y = await asyncio.wait_for(
            loop.run_in_executor(_PY_EXECUTOR, pyautogui.position), timeout=3.0)
    except asyncio.TimeoutError:
        return web.json_response({'error': 'position read timeout'}, status=500)
    except Exception as e:
        return web.json_response({'error': str(e)}, status=500)
    save_pos(x, y, app)
    print(f"[拾取] {app} 坐标已保存: ({x}, {y})")
    return web.json_response({'x': x, 'y': y, 'app': app, 'status': 'ok'})

async def get_pos_handler(request):
    """HTTP GET /pos?app=微信&token=xxx"""
    if not check_token(request):
        return web.json_response({'error': 'unauthorized'}, status=403)
    app = request.query.get('app', '').strip() or CURRENT_APP
    meta = get_all_pos_with_meta()
    info = meta['apps'].get(app, {'has_pos': False})
    return web.json_response({
        'app': app,
        'x': info.get('x'),
        'y': info.get('y'),
        'has_pos': info['has_pos'],
    })

async def set_app_handler(request):
    """HTTP GET /set-app?name=微信&token=xxx —— 切换当前目标应用"""
    global CURRENT_APP, PRESET_APPS
    if not check_token(request):
        return web.json_response({'error': 'unauthorized'}, status=403)
    name = request.query.get('name', '').strip()
    if not name:
        return web.json_response({'error': 'name required'}, status=400)
    CURRENT_APP = name
    # 如果自定义应用不在预设里，加进去并持久化
    if name not in PRESET_APPS:
        PRESET_APPS.append(name)
        data = _load_all_pos()
        data['presets'] = PRESET_APPS
        _save_all_pos(data)
    # 持久化当前选中
    data = _load_all_pos()
    data['_current_app'] = CURRENT_APP
    _save_all_pos(data)
    # 返回当前应用的坐标状态 + 全部预设元信息
    meta = get_all_pos_with_meta()
    app_info = meta['apps'].get(CURRENT_APP, {'has_pos': False})
    print(f"[目标应用] 切换为: {CURRENT_APP}, has_pos={app_info['has_pos']}")
    return web.json_response({'app': CURRENT_APP, 'presets': PRESET_APPS, 'has_pos': app_info['has_pos'], 'x': app_info.get('x'), 'y': app_info.get('y'), 'all': meta})

async def get_app_handler(request):
    """HTTP GET /app?token=xxx —— 查询当前目标应用 + 全部预设坐标状态"""
    if not check_token(request):
        return web.json_response({'error': 'unauthorized'}, status=403)
    meta = get_all_pos_with_meta()
    app_info = meta['apps'].get(CURRENT_APP, {'has_pos': False})
    return web.json_response({'app': CURRENT_APP, 'presets': PRESET_APPS, 'has_pos': app_info['has_pos'], 'x': app_info.get('x'), 'y': app_info.get('y'), 'all': meta})

def get_local_ip():
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('8.8.8.8', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return '127.0.0.1'

async def debug_handler(request):
    """HTTP GET /debug —— 返回所有路径诊断信息（排查 Nuitka onefile 路径问题用）"""
    import os as _os, sys as _sys
    check_token(request)
    pos_exists = _os.path.exists(POS_FILE)
    info = {
        'frozen': getattr(_sys, 'frozen', False),
        'argv0': _sys.argv[0],
        'executable': _sys.executable,
        'file': __file__,
        'cwd': _os.getcwd(),
        '_BASE': _BASE,
        'POS_FILE': POS_FILE,
        'POS_FILE_exists': pos_exists,
        'POS_FILE_size': _os.path.getsize(POS_FILE) if pos_exists else 0,
        'POS_FILE_dir': _os.path.dirname(POS_FILE),
    }
    if pos_exists:
        try:
            import json as _json
            with open(POS_FILE, 'r', encoding='utf-8') as f:
                data = _json.load(f)
            info['POS_FILE_keys'] = list(data.keys())
            info['CURRENT_APP'] = CURRENT_APP
            info['current_app_has_pos'] = data.get(CURRENT_APP) is not None
        except Exception as e:
            info['POS_FILE_error'] = str(e)
    return web.json_response(info)

async def _catch_all_errors_middleware(app, handler):
    """全局异常 handler：任何 HTTP handler 未捕获的异常都不会让服务器挂"""
    async def middleware(request):
        try:
            return await handler(request)
        except web.HTTPException:
            raise  # 正常的 404/403 不要拦截
        except Exception as e:
            import traceback
            print(f"[HTTP ERROR] {request.method} {request.path}: {e!r}\n{traceback.format_exc()}")
            return web.json_response({'error': 'internal', 'detail': str(e)}, status=500)
    return middleware

async def init_app():
    app = web.Application(middlewares=[_catch_all_errors_middleware])
    app.router.add_get('/', index_handler)
    app.router.add_get('/ws', websocket_handler)
    app.router.add_get('/pick', pick_pos_handler)
    app.router.add_get('/pos', get_pos_handler)
    app.router.add_get('/set-app', set_app_handler)
    app.router.add_get('/app', get_app_handler)
    app.router.add_get('/debug', debug_handler)
    return app

if __name__ == '__main__':
    # Windows 上 Ctrl+C 优雅关闭
    import signal
    try:
        signal.signal(signal.SIGINT, signal.SIG_DFL)
    except Exception:
        pass  # Windows 可能没有 SIGINT

    # 从 pos.json 加载 presets 和上次选中的应用
    _init_config_from_pos_json()

    ip = get_local_ip()
    port = 80

    print(f"正在启动服务器...", flush=True)
    print(f"请在手机浏览器访问: http://{ip}/?token={ACCESS_TOKEN}", flush=True)
    print(f"pyautogui 线程池: {_PY_EXECUTOR._max_workers} workers", flush=True)

    try:
        web.run_app(init_app(), host='0.0.0.0', port=port)
    except KeyboardInterrupt:
        print("\n[退出] Ctrl+C 收到，正在关闭...", flush=True)
    finally:
        _PY_EXECUTOR.shutdown(wait=False)
        _MAIN_EXECUTOR.shutdown(wait=False)
        print("[退出] 清理完成", flush=True)
