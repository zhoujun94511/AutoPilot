"""UI 层错误文案：把驱动/Appium 长堆栈压成一行人话（检视、镜像、运行共用）。"""

from __future__ import annotations

from dataclasses import dataclass

from ..keywords.registry import DependencyUnavailable


@dataclass(frozen=True)
class SnapshotFailure:
    title: str
    detail: str

    @property
    def log_message(self) -> str:
        return f"{self.title}\n{self.detail}"


def mobile_dependency_error(exc: BaseException, platform: str) -> SnapshotFailure | None:
    from ..keywords.mobile.driver import missing_appium_driver

    name = missing_appium_driver(exc)
    msg = str(getattr(exc, "msg", None) or exc)
    if name in ("uiautomator2", "xcuitest"):
        label = {"uiautomator2": "Android UiAutomator2", "xcuitest": "iOS XCUITest"}[name]
        check = "在 Appium 所在电脑检查驱动：appium driver list --installed --json"
        if name == "uiautomator2":
            fix = ("如缺少该驱动，Node 22.17.0 / Appium 3.2.0 可执行 "
                   "appium driver install uiautomator2@8.7.3，其他版本见 docs/setup/android.md。")
        else:
            fix = "如缺少该驱动，在 Appium 所在的 Mac 安装匹配的 xcuitest，见 docs/setup/ios.md。"
        return SnapshotFailure(f"Appium 未加载 {label} 驱动",
                               f"{check}\n{fix}\n重启该 Appium 服务，再点击「刷新快照」。")
    if isinstance(exc, DependencyUnavailable) and "Appium Python 客户端" in msg:
        return SnapshotFailure("Appium Python 客户端不可用",
                               "在启动 IDE 的 Python 环境检查 Appium-Python-Client，修复后重启 IDE。")
    if platform == "Android" and "neither android_home nor android_sdk_root" in msg.lower():
        return SnapshotFailure("Appium 服务未找到 Android SDK", "在启动该服务的环境配置 ANDROID_HOME，"
                               "确认 SDK 包含 platform-tools 后重启 Appium 并刷新快照。")
    if platform == "iOS":
        if "未找到 go-ios 二进制" in msg:
            return SnapshotFailure("未找到 go-ios", "按 docs/setup/ios.md 恢复当前系统的 resources/re_go_ios 工具，再刷新快照。")
        if "上未找到 WDA 测试运行器" in msg:
            return SnapshotFailure("未检测到 WebDriverAgentRunner", "在目标设备安装并信任已签名的 WDA，解锁后刷新快照。")
        if "上存在多个 WDA 包" in msg:
            return SnapshotFailure("设备上有多个 WDA 运行器", "重新选择检视设备并指定已安装运行器的完整 wdaBundleId。")
        if "本地无匹配本机芯片的 DDI" in msg:
            return SnapshotFailure("缺少匹配设备的开发者镜像", "按 docs/setup/ios.md 补齐匹配的 DDI，确认镜像挂载后刷新快照。")
    if isinstance(exc, DependencyUnavailable):
        return SnapshotFailure("移动检视依赖不可用", "请运行项目环境预检，修复移动端依赖后刷新快照。")
    return None


def web_snapshot_error(exc: BaseException, engine: str, browser: str) -> SnapshotFailure:
    msg = str(getattr(exc, "msg", None) or exc).lower()
    if isinstance(exc, ModuleNotFoundError) and (exc.name or "").split(".")[0] == "selenium":
        return SnapshotFailure("IDE 环境缺少 Selenium", "在启动 IDE 的 Python 环境安装项目依赖后重启 IDE。")
    if engine == "playwright":
        if "需要安装 playwright" in msg or "无法加载 playwright python 包" in msg or (isinstance(exc, ModuleNotFoundError)
                                        and (exc.name or "").split(".")[0] == "playwright"):
            return SnapshotFailure("IDE 环境缺少 Playwright", "在项目目录用 IDE 的 Python 环境执行 python -m pip install -e \".[web_playwright]\"。")
        if "executable doesn't exist" in msg or "浏览器文件" in msg:
            target = "firefox" if browser == "firefox" else "chromium"
            return SnapshotFailure("Playwright 找不到浏览器",
                                   f"在启动 IDE 的 Python 环境执行 python -m playwright install {target}，完成后刷新快照。")
    if engine == "selenium" and ("unable to obtain driver" in msg or "selenium 无法获取" in msg or "cannot find chrome binary" in msg
                                 or "expected browser binary location" in msg):
        return SnapshotFailure("Selenium 找不到浏览器或驱动", "安装所选浏览器，让 Selenium Manager 下载匹配的驱动，或将匹配的驱动加入 PATH 后刷新快照。")
    return SnapshotFailure("Web 检视取快照失败", clean_driver_err(exc, "Web", engine))


def clean_driver_err(exc: BaseException, plat: str = "", backend: str = "") -> str:
    """驱动异常只用于识别故障类型，用户界面和普通日志使用固定文案。"""
    p = (plat or "").lower()
    b = (backend or "").lower()
    msg = getattr(exc, "msg", None) or str(exc)
    low = msg.lower()
    if b == "appium_startup":
        if "权限" in low or isinstance(exc, PermissionError):
            return "请检查当前账号执行 Appium 命令的权限后重试。"
        if "未就绪" in low or "超时" in low or isinstance(exc, TimeoutError):
            return "等待 Appium 启动超时，请在终端确认服务就绪后刷新快照。"
        if "启动后退出" in low:
            return "Appium 启动后退出，请在终端检查启动错误后刷新快照。"
        return "请在启动 IDE 的环境执行 appium --version，检查安装和 PATH 后重试。"
    if isinstance(exc, TimeoutError) or "timed out" in low or "timeout" in low or "超时" in low:
        return "等待服务响应超时，请检查服务状态后重试。"
    if p == "web" and "navigation failed" in low:
        return "打开目标页面失败，请确认页面可访问后刷新快照。"
    if "session is either terminated or not started" in low or "nosuchdriver" in low:
        if p == "ios":
            if b == "appium":
                return "iOS Appium 会话未建立或已断开（设备未解锁/未信任，或 XCUITest 会话未就绪）"
            return "WDA 会话未建立或已断开（设备未解锁/未信任，或 WebDriverAgent 未就绪）"
        if p == "android":
            return "设备自动化会话未建立或已断开（设备未授权 / uiautomator2 未就绪）"
        return "设备自动化会话未建立或已断开（设备未就绪）"
    if p == "android" and "could not find a connected android device" in low:
        return "未检测到已连接的 Android 设备（请确认 USB 调试已授权）"
    if "econnrefused" in low or "failed to establish" in low:
        if p == "ios":
            if b == "appium":
                return "连不上 Appium 服务或 iOS XCUITest 驱动未就绪"
            return "连不上 WDA，请检查设备连接和端口转发。"
        if p == "android":
            return "连不上 Appium 服务，请确认实际服务地址和运行状态"
        if p == "web":
            return "Web 连接失败，请检查目标网页和浏览器驱动的连接状态"
        return "服务连接失败，请检查服务是否已启动。"
    if ("10053" in low or "server disconnected" in low or "aborted" in low
            or "中止" in low or "remotedisconnected" in low):
        if p == "ios" and b == "appium":
            return "iOS Appium 连接被中止（Appium 服务、XCUITest 驱动或设备连接可能已断开）"
        if p == "ios":
            return "WDA 连接被中止（转发陈旧或 WDA 已退出，正在自动回收重建）"
        if p == "android":
            return "Android Appium 连接被中止，请检查服务与设备连接状态"
        return "服务连接已中断，请重新连接后重试。"
    return "驱动操作失败，请重新连接并重试。"
